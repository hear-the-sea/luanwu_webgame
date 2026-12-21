"""
门客装备管理服务。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence

from django.core.cache import cache
from django.db import transaction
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
from core.utils.cache_resilience import best_effort_cache_delete_many
from core.utils.db_locks import self_lock_targets
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.models import InventoryItem, ItemTemplate, Manor
from gameplay.services.inventory import core as inventory_core

from ..models import GearItem, GearSlot, GearTemplate, Guest, GuestStatus
from ..utils.equipment_utils import EQUIP_SLOT_MAP
from .equipment_inventory import (
    consume_warehouse_item_for_gear,
    ensure_inventory_gears,
    list_available_equippable_gear_options,
    resolve_equippable_gear,
    resolve_inventory_equippable_gear_locked,
)
from .equipment_payloads import build_gear_template_defaults, build_gear_template_preview, same_base_equipment
from .equipment_stats import (
    UNSIGNED_GUEST_STAT_FIELDS,
    apply_set_bonuses,
    apply_template_stats_to_guest,
    normalize_active_set_bonus,
    remove_extra_stats_from_guest,
    slot_capacity,
)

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
    best_effort_cache_delete_many(cache, keys, logger=logger, component="gear_options")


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
    return queryset.select_for_update(of=self_lock_targets())


def return_guest_gear_to_inventory_locked(manor: Manor, guest: Guest) -> int:
    """在调用方已持有 Manor 锁时，将门客身上的装备完整归还仓库并剥离装备/套装加成。

    虚拟玩家庄园穿戴的装备属于虚拟投影装备，严禁回流真实仓库库存，
    仅剥离装备/套装属性加成并直接销毁 ``GearItem`` 记录，防止被真人反复掠夺刷装。
    """
    from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

    _require_atomic_block("return_guest_gear_to_inventory_locked")
    if guest.manor_id != manor.pk:
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

    is_virtual_manor = is_bot_manor_id(int(manor.pk))
    gear_items = list(_lock_gear_items(GearItem.objects.select_related("template").filter(guest_id=guest.pk)))
    if any(gear.manor_id != manor.pk for gear in gear_items):
        raise EquipmentError("无法卸下其他庄园的装备")
    slots: set[str] = set()
    updates: set[str] = set()
    returned_count = 0
    if gear_items and is_virtual_manor:
        for gear in gear_items:
            remove_extra_stats_from_guest(guest, gear.template, updates)
            slots.add(gear.template.slot)
        GearItem.objects.filter(pk__in=[gear.pk for gear in gear_items]).delete()
    elif gear_items:
        gear_keys = {gear.template.key for gear in gear_items}
        templates_by_key = ItemTemplate.objects.in_bulk(gear_keys, field_name="key")
        returned_gears: list[GearItem] = []
        for gear in gear_items:
            remove_extra_stats_from_guest(guest, gear.template, updates)
            slots.add(gear.template.slot)
            item_template = templates_by_key.get(gear.template.key)
            if not item_template:
                raise ItemNotFoundError("该装备数据异常，暂时无法退回仓库，请联系管理员")
            gear.guest = None
            gear.inventory_backed = True
            returned_gears.append(gear)
            inventory_core.add_item_to_inventory_locked(
                manor,
                item_template.key,
                1,
                template=item_template,
                is_bound=gear.is_bound,
            )
            returned_count += 1
        if returned_gears:
            GearItem.objects.bulk_update(returned_gears, ["guest", "inventory_backed"])

    previous_set_bonus = normalize_active_set_bonus(guest.gear_set_bonus)
    if previous_set_bonus:
        from ..utils.equipment_utils import SET_STAT_FIELD_MAP

        for stat, field in SET_STAT_FIELD_MAP.items():
            prev_value = previous_set_bonus.get(stat, 0)
            if not prev_value:
                continue
            current_value = int(getattr(guest, field, 0) or 0)
            new_value = current_value - prev_value
            if field in UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)
        guest.gear_set_bonus = {}
        updates.add("gear_set_bonus")

    if gear_items or previous_set_bonus:
        # 装备与套装提供的 hp 已在上方逐件/套装回滚中精确扣除；
        # hp_bonus 还承载超级门客易容卡的永久生命加成，不可在此盲目清零。
        for bonus_field in ("attack_bonus", "defense_bonus", "troop_capacity_bonus"):
            if int(getattr(guest, bonus_field, 0) or 0) != 0:
                setattr(guest, bonus_field, 0)
                updates.add(bonus_field)
        if int(getattr(guest, "hp_bonus", 0) or 0) < 0:
            guest.hp_bonus = 0
            updates.add("hp_bonus")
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
    if not existing_items:
        return
    if allow_virtual_discard:
        # 虚拟玩家替换装备统一销毁虚拟投影实例，严禁回流到真实仓库产生可被掠夺的免费装备。
        for item in existing_items:
            apply_template_stats_to_guest(guest, item.template, -1, updates)
            updates.update({"attack_bonus", "defense_bonus"})
        GearItem.objects.filter(pk__in=[item.pk for item in existing_items]).delete()
        return

    templates_by_key = ItemTemplate.objects.in_bulk(
        {item.template.key for item in existing_items},
        field_name="key",
    )
    for item in existing_items:
        apply_template_stats_to_guest(guest, item.template, -1, updates)
        updates.update({"attack_bonus", "defense_bonus"})
        item_template = templates_by_key.get(item.template.key)
        if not item_template:
            raise ItemNotFoundError("该装备数据异常，暂时无法退回仓库，请联系管理员")
        inventory_core.add_item_to_inventory_locked(
            manor,
            item_template.key,
            1,
            template=item_template,
            is_bound=item.is_bound,
        )
        item.guest = None
        item.inventory_backed = True
    GearItem.objects.bulk_update(existing_items, ["guest", "inventory_backed"])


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
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")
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
        raise EquipmentError(f"门客等级不足（当前{guest.level}级），穿戴此装备需达到{gear.template.required_level}级")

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
                raise EquipmentError("待替换的装备已发生变化，请刷新后重试")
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
    apply_set_bonuses(guest, persist=False, updates_out=updates)

    if guest.current_hp > guest.max_hp:
        guest.current_hp = guest.max_hp
        updates.add("current_hp")
    guest.save(update_fields=list(updates))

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
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")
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
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")
    template = GearTemplate.objects.filter(pk=int(template_id)).first()
    if template is None:
        raise EquipmentError("装备信息已失效或发生变化，请刷新后重试")
    if expected_template_key is not None and str(template.key) != str(expected_template_key):
        raise EquipmentError("装备信息已失效或发生变化，请刷新后重试")
    if expected_slot is not None and str(template.slot) != str(expected_slot):
        raise EquipmentError("装备信息已失效或发生变化，请刷新后重试")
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
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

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
    gear = GearItem.objects.select_for_update(of=self_lock_targets()).select_related("template").get(pk=gear.pk)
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
        raise ItemNotFoundError("该装备数据异常，暂时无法退回仓库，请联系管理员")

    updates = {"attack_bonus", "defense_bonus"}
    apply_template_stats_to_guest(guest, gear.template, -1, updates)
    gear.guest = None
    gear.inventory_backed = True
    gear.save(update_fields=["guest", "inventory_backed"])
    apply_set_bonuses(guest, persist=False, updates_out=updates)

    if guest.current_hp > guest.max_hp:
        guest.current_hp = guest.max_hp
        updates.add("current_hp")
    guest.save(update_fields=list(updates))

    inventory_core.add_item_to_inventory_locked(
        locked_manor,
        item_template.key,
        1,
        template=item_template,
        is_bound=gear.is_bound,
    )

    _schedule_gear_options_cache_clear(guest.manor_id, slots={gear.template.slot})
    return gear


def unequip_guest_items(guest: Guest, gears: Sequence[GearItem]) -> int:
    """在单一事务中为门客批量卸下多件装备，避免视图层自持事务。"""
    with transaction.atomic():
        removed = 0
        for gear in gears:
            unequip_guest_item(gear, guest)
            removed += 1
        return removed
