"""
门客装备管理服务。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import QuerySet

from core.exceptions import (
    DuplicateEquipmentError,
    EquipmentAlreadyEquippedError,
    EquipmentError,
    EquipmentNotEquippedError,
    EquipmentSlotFullError,
    GuestNotIdleError,
    GuestOwnershipError,
    ItemNotFoundError,
)
from gameplay.models import InventoryItem, ItemTemplate, Manor
from gameplay.services.inventory import core as inventory_core
from gameplay.services.utils.cache_exceptions import CACHE_INFRASTRUCTURE_EXCEPTIONS

from ..models import GearItem, GearSlot, GearTemplate, Guest, GuestStatus
from ..utils.equipment_utils import EQUIP_SLOT_MAP
from .equipment_inventory import (
    consume_warehouse_item_for_gear,
    ensure_inventory_gears,
    list_available_equippable_gear_options,
    resolve_equippable_gear,
    resolve_inventory_equippable_gear_locked,
)
from .equipment_payloads import (
    GEAR_EXTRA_STAT_FIELDS,
    build_gear_template_defaults,
    build_gear_template_preview,
    normalize_extra_stats,
    same_base_equipment,
)
from .equipment_stats import apply_set_bonuses, apply_template_stats_to_guest, normalize_active_set_bonus, slot_capacity

_UNSIGNED_GUEST_STAT_FIELDS = frozenset({"force", "intellect", "defense_stat", "agility", "luck"})

logger = logging.getLogger(__name__)

__all__ = [
    "apply_set_bonuses",
    "build_gear_template_preview",
    "ensure_inventory_gears",
    "equip_guest",
    "equip_guest_from_inventory_locked",
    "equip_guest_from_virtual_template_locked",
    "gear_options_cache_key",
    "give_gear",
    "list_available_equippable_gear_options",
    "resolve_equippable_gear",
    "return_guest_gear_to_inventory_locked",
    "schedule_gear_options_cache_clear_for_effect_types",
    "unequip_guest_item",
]


def gear_options_cache_key(manor_id: int, slot: str) -> str:
    return f"gear_options:v2:{manor_id}:{slot}"


def _safe_cache_delete_many(keys: list[str]) -> None:
    try:
        cache.delete_many(keys)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning("Gear options cache.delete_many failed: keys_count=%s error=%s", len(keys), exc, exc_info=True)


def _clear_gear_options_cache(manor_id: int, *, slots: set[str] | None = None) -> None:
    slot_values = slots or {choice.value for choice in GearSlot}
    keys = [gear_options_cache_key(manor_id, value) for value in slot_values]
    _safe_cache_delete_many(keys)


def _best_effort_clear_gear_options_cache(manor_id: int, *, slots: set[str] | None = None) -> None:
    try:
        _clear_gear_options_cache(manor_id, slots=slots)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "Gear options cache invalidation skipped: manor_id=%s slots=%s error=%s",
            manor_id,
            sorted(slots) if slots else None,
            exc,
            exc_info=True,
        )


def _schedule_gear_options_cache_clear(manor_id: int, *, slots: set[str] | None = None) -> None:
    scheduled_slots = set(slots) if slots else None
    transaction.on_commit(lambda: _best_effort_clear_gear_options_cache(manor_id, slots=scheduled_slots))


def schedule_gear_options_cache_clear_for_effect_types(manor_id: int, effect_types: Iterable[str]) -> None:
    """按装备道具 effect_type 在事务提交后清理对应槽位的装备选项缓存。"""
    slots = {EQUIP_SLOT_MAP[effect_type] for effect_type in effect_types if effect_type in EQUIP_SLOT_MAP}
    if slots:
        _schedule_gear_options_cache_clear(manor_id, slots=slots)


@transaction.atomic
def give_gear(manor: Manor, template: GearTemplate, *, is_bound: bool = False) -> GearItem:
    """创建一个装备道具。"""
    from gameplay.services.equipment_affixes import (
        get_or_create_item_template_for_gear,
        roll_equipment_reward_items_locked,
    )

    Manor.objects.select_for_update().get(pk=manor.pk)
    item_template = get_or_create_item_template_for_gear(template)
    counts, templates = roll_equipment_reward_items_locked(
        {item_template.key: 1}, templates={item_template.key: item_template}
    )
    actual_item = templates[next(iter(counts))]
    if actual_item.key != template.key:
        template, _created = GearTemplate.objects.get_or_create(
            key=actual_item.key,
            defaults=build_gear_template_defaults(actual_item, slot=template.slot),
        )
    gear = GearItem.objects.create(manor=manor, template=template, is_bound=is_bound)
    _schedule_gear_options_cache_clear(manor.pk, slots={template.slot})
    return gear


def _lock_gear_items(queryset: QuerySet[GearItem]) -> QuerySet[GearItem]:
    # 模板只用于读取属性；锁住关联模板会与虚拟玩家初始化时的全目录锁形成死锁。
    if connection.features.has_select_for_update_of:
        return queryset.select_for_update(of=("self",))
    return queryset.select_for_update()


def return_guest_gear_to_inventory_locked(manor: Manor, guest: Guest) -> int:
    """在调用方已持有 Manor 锁时，将门客身上的装备完整归还仓库并剥离装备/套装加成。

    虚拟玩家庄园穿戴的装备属于虚拟投影装备，严禁回流真实仓库库存，
    仅剥离装备/套装属性加成并直接销毁 ``GearItem`` 记录，防止被真人反复掠夺刷装。
    """
    from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

    _require_atomic_block("return_guest_gear_to_inventory_locked")
    if guest.manor_id != manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于该庄园")

    is_virtual_manor = is_bot_manor_id(int(manor.pk))
    gear_items = list(
        _lock_gear_items(GearItem.objects.select_related("template").filter(manor_id=manor.pk, guest_id=guest.pk))
    )
    slots: set[str] = set()
    updates: set[str] = set()
    returned_count = 0
    for gear in gear_items:
        extra_stats = normalize_extra_stats(gear.template.extra_stats)
        for key, field in GEAR_EXTRA_STAT_FIELDS.items():
            value = extra_stats.get(key)
            if not value:
                continue
            current_value = int(getattr(guest, field, 0) or 0)
            new_value = current_value - value
            if field in _UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)

        slots.add(gear.template.slot)
        if is_virtual_manor:
            gear.delete()
            continue

        item_template = ItemTemplate.objects.filter(key=gear.template.key).first()
        if not item_template:
            raise ItemNotFoundError("找不到对应的装备模板，无法返还库存")

        gear.guest = None
        gear.inventory_backed = True
        gear.save(update_fields=["guest", "inventory_backed"])
        inventory_core.add_item_to_inventory_locked(
            manor,
            item_template.key,
            1,
            template=item_template,
            is_bound=gear.is_bound,
        )
        returned_count += 1

    previous_set_bonus = normalize_active_set_bonus(guest.gear_set_bonus)
    if previous_set_bonus:
        from ..utils.equipment_utils import SET_STAT_FIELD_MAP

        for stat, field in SET_STAT_FIELD_MAP.items():
            prev_value = previous_set_bonus.get(stat, 0)
            if not prev_value:
                continue
            current_value = int(getattr(guest, field, 0) or 0)
            new_value = current_value - prev_value
            if field in _UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)
        guest.gear_set_bonus = {}
        updates.add("gear_set_bonus")

    if gear_items or previous_set_bonus:
        for bonus_field in ("attack_bonus", "defense_bonus", "hp_bonus", "troop_capacity_bonus"):
            if int(getattr(guest, bonus_field, 0) or 0) != 0:
                setattr(guest, bonus_field, 0)
                updates.add(bonus_field)
        if guest.current_hp > guest.max_hp:
            guest.current_hp = guest.max_hp
            updates.add("current_hp")
        if updates:
            guest.save(update_fields=list(updates))

    if slots:
        _schedule_gear_options_cache_clear(manor.pk, slots=slots)
    return returned_count


def _clear_replaced_items(
    manor: Manor,
    guest: Guest,
    existing_items: list[GearItem],
    updates: set[str],
    *,
    allow_virtual_discard: bool = False,
) -> None:
    for item in existing_items:
        guest.attack_bonus -= item.template.attack_bonus
        guest.defense_bonus -= item.template.defense_bonus
        updates.update({"attack_bonus", "defense_bonus"})
        extra_stats = normalize_extra_stats(item.template.extra_stats)
        for key, field in GEAR_EXTRA_STAT_FIELDS.items():
            value = extra_stats.get(key)
            if value:
                new_value = int(getattr(guest, field, 0) or 0) - value
                if field in _UNSIGNED_GUEST_STAT_FIELDS:
                    new_value = max(0, new_value)
                setattr(guest, field, new_value)
                updates.add(field)
        item.guest = None
        item.save(update_fields=["guest"])

        if allow_virtual_discard:
            # 虚拟玩家替换装备统一销毁虚拟投影实例，严禁回流到真实仓库产生可被掠夺的免费装备。
            item.delete()
            continue

        item_template = ItemTemplate.objects.filter(key=item.template.key).first()
        if not item_template:
            raise ItemNotFoundError("找不到对应的装备模板，无法返还库存")

        inventory_core.add_item_to_inventory_locked(
            manor,
            item_template.key,
            1,
            template=item_template,
            is_bound=item.is_bound,
        )
        item.inventory_backed = True
        item.save(update_fields=["inventory_backed"])


def _require_atomic_block(name: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"{name} must be called inside transaction.atomic()")


def _apply_gear_to_locked_guest(
    manor: Manor,
    guest: Guest,
    gear: GearItem,
    *,
    inventory_item: InventoryItem | None = None,
    allow_virtual_discard: bool = False,
    replace_gear_item_id: int | None = None,
) -> GearItem:
    _require_atomic_block("_apply_gear_to_locked_guest")
    if not manor.pk or not guest.pk or guest.manor_id != manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于该庄园")
    if guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(guest)

    resolved_slot = gear.template.slot
    capacity = slot_capacity(resolved_slot)
    if gear.manor_id != manor.pk:
        raise EquipmentError("无法装备其他庄园的装备")
    if gear.guest_id and gear.guest_id != guest.id:
        raise EquipmentAlreadyEquippedError()
    if gear.guest_id == guest.id:
        return gear

    if guest.level < gear.template.required_level:
        raise EquipmentError(f"门客等级不足，穿戴此装备需要{gear.template.required_level}级")

    existing_items = list(
        _lock_gear_items(guest.gear_items.select_related("template").filter(template__slot=resolved_slot))
    )
    updates = {"attack_bonus", "defense_bonus"}
    for item in existing_items:
        if same_base_equipment(item.template, gear.template):
            raise DuplicateEquipmentError()
    if capacity > 1 and len(existing_items) >= capacity:
        if allow_virtual_discard and replace_gear_item_id is not None:
            replaced = next(
                (item for item in existing_items if int(item.id) == int(replace_gear_item_id)),
                None,
            )
            if replaced is None:
                raise EquipmentError("待替换的多槽位装备已发生变化")
            replaced_id = int(replaced.id)
            _clear_replaced_items(
                manor,
                guest,
                [replaced],
                updates,
                allow_virtual_discard=True,
            )
            existing_items = [item for item in existing_items if item is not replaced and item.id != replaced_id]
        else:
            raise EquipmentSlotFullError(resolved_slot)

    if inventory_item is not None:
        if (
            inventory_item.manor_id != manor.pk
            or inventory_item.storage_location != InventoryItem.StorageLocation.WAREHOUSE
            or inventory_item.template.key != gear.template.key
        ):
            raise EquipmentError("装备库存已发生变化，请刷新后重试")
        gear.is_bound = bool(inventory_core.consume_inventory_item_locked(inventory_item, 1))
    elif gear.inventory_backed:
        if not consume_warehouse_item_for_gear(guest, gear):
            raise EquipmentError("装备库存已发生变化，请刷新后重试")

    if capacity == 1 and existing_items:
        _clear_replaced_items(
            manor,
            guest,
            existing_items,
            updates,
            allow_virtual_discard=allow_virtual_discard,
        )

    gear.guest = guest
    gear.inventory_backed = False
    gear.save(update_fields=["guest", "inventory_backed", "is_bound"])

    apply_template_stats_to_guest(guest, gear.template, +1, updates)
    guest.save(update_fields=list(updates))
    apply_set_bonuses(guest)

    if guest.current_hp > guest.max_hp:
        guest.current_hp = guest.max_hp
        guest.save(update_fields=["current_hp"])

    _schedule_gear_options_cache_clear(guest.manor_id, slots={resolved_slot})
    return gear


def equip_guest_from_inventory_locked(
    manor: Manor,
    locked_guest: Guest,
    inventory_item_id: int,
    *,
    expected_template_key: str | None = None,
    expected_slot: str | None = None,
) -> GearItem:
    """在已锁 Manor -> Guest 的事务内，消费一件现有仓库装备并穿戴。"""
    _require_atomic_block("equip_guest_from_inventory_locked")
    if not manor.pk or not locked_guest.pk or locked_guest.manor_id != manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于该庄园")
    resolved = resolve_inventory_equippable_gear_locked(
        manor,
        inventory_item_id,
        expected_template_key=expected_template_key,
        expected_slot=expected_slot,
    )
    return _apply_gear_to_locked_guest(
        manor,
        locked_guest,
        resolved.gear,
        inventory_item=resolved.inventory_item,
    )


def equip_guest_from_virtual_template_locked(
    manor: Manor,
    locked_guest: Guest,
    template_id: int,
    *,
    expected_template_key: str | None = None,
    expected_slot: str | None = None,
    replace_gear_item_id: int | None = None,
) -> GearItem:
    """Create and equip one deterministic virtual gear item without inventory."""

    _require_atomic_block("equip_guest_from_virtual_template_locked")
    if not manor.pk or not locked_guest.pk or locked_guest.manor_id != manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于该庄园")
    template = GearTemplate.objects.filter(pk=int(template_id)).first()
    if template is None:
        raise EquipmentError("虚拟装备模板已不存在")
    if expected_template_key is not None and str(template.key) != str(expected_template_key):
        raise EquipmentError("虚拟装备模板已发生变化")
    if expected_slot is not None and str(template.slot) != str(expected_slot):
        raise EquipmentError("虚拟装备槽位已发生变化")
    gear = GearItem.objects.create(
        manor=manor,
        template=template,
        guest=None,
        inventory_backed=False,
    )
    return _apply_gear_to_locked_guest(
        manor,
        locked_guest,
        gear,
        allow_virtual_discard=True,
        replace_gear_item_id=replace_gear_item_id,
    )


def _warehouse_item_id_for_template_key(manor: Manor, template_key: str) -> int | None:
    return (
        InventoryItem.objects.filter(
            manor=manor,
            template__key=template_key,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity__gt=0,
        )
        .order_by("id")
        .values_list("id", flat=True)
        .first()
    )


@transaction.atomic
def equip_guest(gear: str | GearItem, guest: Guest, *, slot: str | None = None) -> GearItem:
    """为门客装备道具。"""
    from core.utils.db_locks import self_lock_targets

    lock_targets = self_lock_targets()
    locked_manor = Manor.objects.select_for_update().get(pk=guest.manor_id)
    locked_guest = Guest.objects.select_for_update(of=lock_targets).select_related("template").get(pk=guest.pk)
    if locked_guest.manor_id != locked_manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于该庄园")

    if isinstance(gear, GearItem):
        locked_gear = GearItem.objects.select_for_update(of=lock_targets).select_related("template").get(pk=gear.pk)
        return _apply_gear_to_locked_guest(locked_manor, locked_guest, locked_gear)

    if not isinstance(gear, str):
        raise AssertionError(f"invalid guest equipment choice: {gear!r}")
    raw_choice = gear.strip()
    if not raw_choice:
        raise EquipmentError("请选择可用装备")

    if raw_choice.isdigit():
        locked_numeric_gear = (
            locked_manor.gears.select_for_update(of=lock_targets)
            .select_related("template")
            .filter(pk=int(raw_choice), guest__isnull=True)
            .first()
        )
        if locked_numeric_gear is not None:
            if slot and locked_numeric_gear.template.slot != slot:
                raise EquipmentError("装备槽位不匹配")
            return _apply_gear_to_locked_guest(locked_manor, locked_guest, locked_numeric_gear)

    inventory_item_id = _warehouse_item_id_for_template_key(locked_manor, raw_choice)
    if inventory_item_id is None:
        raise ItemNotFoundError("未找到可用装备")
    return equip_guest_from_inventory_locked(
        locked_manor,
        locked_guest,
        inventory_item_id,
        expected_template_key=raw_choice,
        expected_slot=slot,
    )


@transaction.atomic
def unequip_guest_item(gear: GearItem, guest: Guest, *, allow_injured: bool = False) -> GearItem:
    """按 Manor -> Guest -> Gear 锁序卸装并返还库存。"""
    locked_manor = Manor.objects.select_for_update().get(pk=guest.manor_id)
    guest = Guest.objects.select_for_update().get(
        pk=guest.pk,
        manor_id=locked_manor.pk,
    )
    gear = GearItem.objects.select_for_update().get(pk=gear.pk)
    allowed_statuses = {GuestStatus.IDLE}
    if allow_injured:
        allowed_statuses.add(GuestStatus.INJURED)
    if guest.status not in allowed_statuses:
        raise GuestNotIdleError(guest)

    if gear.manor_id != locked_manor.pk:
        raise EquipmentError("无法卸下其他庄园的装备")
    if gear.guest_id != guest.id:
        raise EquipmentNotEquippedError()

    item_template = ItemTemplate.objects.filter(key=gear.template.key).first()
    if not item_template:
        raise ItemNotFoundError("找不到对应的装备模板，无法入库")

    extra_stats = normalize_extra_stats(gear.template.extra_stats)
    updates = {"attack_bonus", "defense_bonus"}
    guest.attack_bonus -= gear.template.attack_bonus
    guest.defense_bonus -= gear.template.defense_bonus
    for key, field in GEAR_EXTRA_STAT_FIELDS.items():
        value = extra_stats.get(key)
        if value:
            new_value = int(getattr(guest, field, 0) or 0) - value
            if field in _UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)
    gear.guest = None
    gear.inventory_backed = True
    gear.save(update_fields=["guest", "inventory_backed"])
    guest.save(update_fields=list(updates))
    apply_set_bonuses(guest)

    if guest.current_hp > guest.max_hp:
        guest.current_hp = guest.max_hp
        guest.save(update_fields=["current_hp"])

    inventory_core.add_item_to_inventory_locked(
        locked_manor,
        item_template.key,
        1,
        template=item_template,
        is_bound=gear.is_bound,
    )

    _schedule_gear_options_cache_clear(guest.manor_id, slots={gear.template.slot})
    return gear
