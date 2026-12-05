"""Virtual-player Oath Grove (结义林) policy mirroring normal player protection."""

from __future__ import annotations

from collections.abc import Sequence

from django.db import transaction

from core.utils.db_locks import self_lock_targets
from gameplay.models import Manor, OathBond
from guests.models import Guest, GuestStatus
from guests.services.custom_guest import is_custom_guest
from guests.services.world_unique import is_world_unique_guest

from .power_version import arena_power_formula_version
from .projection import calculate_guest_arena_power

# 与正常玩家习惯一致：仅把隐士与绿/蓝/红/紫珍贵门客放入结义林防俘，普通黑/灰不浪费名额。
VIRTUAL_OATH_PROTECTED_RARITIES: frozenset[str] = frozenset({"green", "blue", "red", "purple"})
_OATH_RARITY_PRIORITY: dict[str, int] = {
    "green": 1,
    "red": 2,
    "blue": 3,
    "purple": 4,
}
_OATH_HERMIT_PRIORITY = 3


def _require_atomic_block(name: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"{name} must be called inside transaction.atomic()")


def _guest_oath_sort_key(guest: Guest) -> tuple[int, int, int, int]:
    # 仅用作同稀有度/同等级的稳定排序基准，不加载 GuestSkill 以免在批量扫描热路径引入额外查询。
    rarity = str(getattr(guest, "rarity", "") or "")
    template = getattr(guest, "template", None)
    is_hermit = bool(getattr(template, "is_hermit", False))
    rarity_priority = _OATH_HERMIT_PRIORITY if is_hermit else _OATH_RARITY_PRIORITY.get(rarity, 0)
    level = int(getattr(guest, "level", 1) or 1)
    power = calculate_guest_arena_power(
        force=int(getattr(guest, "force", 0) or 0),
        intellect=int(getattr(guest, "intellect", 0) or 0),
        defense=int(getattr(guest, "defense_stat", 0) or 0) + int(getattr(guest, "defense_bonus", 0) or 0),
        defense_stat=int(getattr(guest, "defense_stat", 0) or 0),
        agility=int(getattr(guest, "agility", 0) or 0),
        hp_bonus=int(getattr(guest, "hp_bonus", 0) or 0),
        archetype=str(getattr(template, "archetype", "military") or "military"),
        base_hp=int(getattr(template, "base_hp", 100) or 100),
        level=level,
        luck=int(getattr(guest, "luck", 0) or 0),
        attack_bonus=int(getattr(guest, "attack_bonus", 0) or 0),
        troop_capacity=int(getattr(guest, "troop_capacity", 0) or 0),
        formula_version=arena_power_formula_version(),
    )
    return (-rarity_priority, -level, -power, int(guest.pk or 0))


def _is_oath_eligible(guest: Guest) -> bool:
    if not guest.pk:
        return False
    if is_custom_guest(guest) or is_world_unique_guest(guest):
        return False
    template = getattr(guest, "template", None)
    if bool(getattr(template, "is_hermit", False)):
        return True
    return str(getattr(guest, "rarity", "") or "") in VIRTUAL_OATH_PROTECTED_RARITIES


def select_virtual_oath_guests(guests: Sequence[Guest], *, capacity: int) -> list[Guest]:
    """按真实玩家优先级选出最值得进入结义林防俘的前 capacity 名门客。"""
    resolved_capacity = max(0, int(capacity))
    if resolved_capacity <= 0:
        return []
    eligible = [guest for guest in guests if _is_oath_eligible(guest)]
    if not eligible:
        return []
    eligible.sort(key=_guest_oath_sort_key)
    return eligible[:resolved_capacity]


def seed_virtual_player_oath_bonds_locked(
    *,
    manor: Manor,
    guests: Sequence[Guest],
    oath_capacity: int,
) -> int:
    """建号物化阶段单次批量写入结义林记录，严格遵守结义林等级容量。"""
    _require_atomic_block("seed_virtual_player_oath_bonds_locked")
    chosen = select_virtual_oath_guests(guests, capacity=oath_capacity)
    if not chosen:
        return 0
    OathBond.objects.bulk_create(
        [OathBond(manor=manor, guest=guest) for guest in chosen],
        ignore_conflicts=True,
    )
    return len(chosen)


def sync_virtual_player_oath_bonds_locked(
    manor: Manor,
    *,
    guests: Sequence[Guest] | None = None,
) -> int:
    """在已锁庄园事务内同步结义林保护名额，完全遵守真实结义林容量与空闲状态规则。"""
    _require_atomic_block("sync_virtual_player_oath_bonds_locked")
    capacity = int(getattr(manor, "oath_capacity", 0) or 0)
    if capacity <= 0:
        return 0

    roster = (
        list(guests)
        if guests is not None
        else list(
            Guest.objects.select_for_update(of=self_lock_targets())
            .filter(manor=manor)
            .select_related("template")
            .order_by("id")
        )
    )
    if not roster:
        return 0

    existing_bonds = list(
        OathBond.objects.select_for_update(of=self_lock_targets())
        .filter(manor=manor)
        .select_related("guest", "guest__template")
        .order_by("id")
    )
    existing_ids = {int(bond.guest_id) for bond in existing_bonds}

    # 1. 先清理不再满足白名单条件（例如历史脏数据里的普通黑/灰或已升唯门客）且处于 IDLE 的结义。
    invalid_bond_ids = [
        int(bond.pk)
        for bond in existing_bonds
        if getattr(bond.guest, "status", None) == GuestStatus.IDLE and not _is_oath_eligible(bond.guest)
    ]
    if invalid_bond_ids:
        invalid_set = set(invalid_bond_ids)
        OathBond.objects.filter(pk__in=invalid_bond_ids).delete()
        existing_bonds = [bond for bond in existing_bonds if int(bond.pk) not in invalid_set]
        existing_ids = {int(bond.guest_id) for bond in existing_bonds}

    desired = select_virtual_oath_guests(roster, capacity=capacity)
    desired_ids = {int(guest.pk) for guest in desired if guest.pk}
    if not desired_ids:
        return 0
    if existing_ids == desired_ids and len(existing_bonds) <= capacity:
        return 0

    # 2. 只有当前处于 IDLE 且真正可入林的高优门客，才允许触发 1-for-1 腾退；
    #    若更高优门客暂处 INJURED/ARENA/WORKING，绝不提前踢掉现有 IDLE 结义以免净丢保护名额。
    addable = [
        guest
        for guest in desired
        if int(guest.pk) not in existing_ids and getattr(guest, "status", None) == GuestStatus.IDLE
    ]
    if not addable:
        return 0

    free_slots = max(0, capacity - len(existing_bonds))
    evict_needed = max(0, len(addable) - free_slots)
    if evict_needed > 0:
        evictable = [
            bond
            for bond in existing_bonds
            if int(bond.guest_id) not in desired_ids and getattr(bond.guest, "status", None) == GuestStatus.IDLE
        ]
        # 优先腾退优先级最低的既有结义（sort_key 最大者优先级最低）。
        evictable.sort(key=lambda bond: _guest_oath_sort_key(bond.guest), reverse=True)
        to_remove = evictable[:evict_needed]
        if to_remove:
            remove_ids = {int(bond.pk) for bond in to_remove}
            OathBond.objects.filter(pk__in=remove_ids).delete()
            existing_bonds = [bond for bond in existing_bonds if int(bond.pk) not in remove_ids]
            existing_ids = {int(bond.guest_id) for bond in existing_bonds}

    available_slots = max(0, capacity - len(existing_bonds))
    if available_slots <= 0:
        return 0

    to_add = [guest for guest in addable if int(guest.pk) not in existing_ids][:available_slots]
    if not to_add:
        return 0

    OathBond.objects.bulk_create(
        [OathBond(manor=manor, guest=guest) for guest in to_add],
        ignore_conflicts=True,
    )
    return len(to_add)


__all__ = [
    "VIRTUAL_OATH_PROTECTED_RARITIES",
    "seed_virtual_player_oath_bonds_locked",
    "select_virtual_oath_guests",
    "sync_virtual_player_oath_bonds_locked",
]
