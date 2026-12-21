"""
Item usage logic (warehouse-usable items + guest-target items).

This module orchestrates item locking, validation, and dispatch while delegating
specialized domains to `payload_validation.py`, `guest_summon.py`, and `loot_boxes.py`.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Mapping

from django.db import transaction
from django.db.models import F

from common.utils.random_utils import weighted_random_choice
from core.exceptions import (
    ItemNotConfiguredError,
    ItemNotFoundError,
    ItemNotUsableError,
    ItemResourceOverflowConfirmationRequired,
)
from gameplay.models import InventoryItem, ItemTemplate, Manor, ResourceEvent, ResourceType
from gameplay.services.resources import grant_resources, grant_resources_locked, preview_resource_grant
from guests.constants import SUPER_GUEST_SUMMON_ACTION

from ..action_points import ACTION_POINTS_MAX, get_current_action_points, restore_action_points
from ..equipment_affixes import roll_equipment_reward_items_locked
from .core import (
    add_item_to_inventory_locked,
    add_items_to_inventory_locked,
    consume_inventory_item_for_manor_locked,
    consume_inventory_item_locked,
    validate_inventory_item_group,
)
from .guest_summon import apply_guest_summon, apply_super_guest_summon
from .loot_boxes import apply_loot_box_batch
from .payload_validation import (
    RESOURCE_LABELS,
    ItemUseContext,
    build_resource_overflow_confirmation_message,
    build_resource_overflow_confirmation_snapshot,
    format_resource_grant_message,
)
from .payload_validation import format_resource_parts as _format_resource_parts  # noqa: F401
from .payload_validation import (
    normalize_granted_resource_mapping,
    normalize_non_empty_string,
    normalize_optional_tool_action,
    normalize_positive_config_int,
)
from .payload_validation import normalize_random_item_groups as _normalize_random_item_groups  # noqa: F401
from .payload_validation import (
    normalize_required_item_pool_config,
    normalize_resource_reward_mapping,
    require_effect_payload_dict,
)
from .random_source import inventory_random

logger = logging.getLogger(__name__)


def resolve_required_item_pool_auto_priority(
    *,
    rarity: str,
    unique_status: Mapping[str, Any] | None,
) -> int:
    """返回召唤材料池自动扣除优先级（数值越小越优先消耗）。"""
    if unique_status is not None:
        return 2 if unique_status.get("is_available") else 1
    if rarity == "orange":
        return 3
    return 2


def order_required_item_pool_keys(
    allowed_keys: list[str] | tuple[str, ...],
    *,
    available_by_key: Mapping[str, int],
    rarity_by_key: Mapping[str, str],
    unique_statuses: Mapping[str, Mapping[str, Any]],
    unique_template_key_map: Mapping[str, str],
) -> list[str]:
    """按前端 auto_priority 相同规则排序：优先级升序 → 可用数量降序 → 原配置顺序。"""
    return [
        key
        for _index, key in sorted(
            enumerate(allowed_keys),
            key=lambda pair: (
                resolve_required_item_pool_auto_priority(
                    rarity=rarity_by_key.get(pair[1], "purple"),
                    unique_status=unique_statuses.get(unique_template_key_map.get(pair[1], "")),
                ),
                -int(available_by_key.get(pair[1], 0) or 0),
                pair[0],
            ),
        )
    ]


ItemEffectHandler = Callable[[InventoryItem, ItemUseContext], dict[str, Any]]

MAX_LOOT_BOX_BATCH_OPEN = 10
BATCH_USABLE_EFFECT_TYPES = frozenset(
    {
        ItemTemplate.EffectType.LOOT_BOX,
        ItemTemplate.EffectType.RESOURCE_PACK,
    }
)

# 不在仓库使用的物品提示信息
NON_WAREHOUSE_MESSAGES: dict[str, str] = {
    ItemTemplate.EffectType.SKILL_BOOK: "技能书请在门客详情页为指定门客使用",
    ItemTemplate.EffectType.EXPERIENCE_ITEM: "经验道具请在门客详情页为指定门客使用",
    ItemTemplate.EffectType.MEDICINE: "药品道具请在门客详情页为指定门客使用",
}


def _consume_single_required_item_locked(
    manor: Manor,
    normalized_key: str,
    amount: int,
    *,
    source_item: InventoryItem | None = None,
    source_is_bound: bool = False,
) -> int:
    if (
        source_item is not None
        and normalized_key == source_item.template.key
        and source_item.storage_location == InventoryItem.StorageLocation.WAREHOUSE
    ):
        # 同库存行的配方成本必须保留玩家选中的那一份使用物品。
        # 否则绑定优先扣材料会先耗掉最后一个绑定源，导致外层无法扣所选组。
        from core.exceptions import InsufficientStockError

        source_item.refresh_from_db(fields=["quantity", "bound_quantity"])
        if source_item.quantity < amount + 1:
            raise InsufficientStockError(source_item.template.name, amount + 1, source_item.quantity)
        reserved_bound = int(source_is_bound)
        bound_amount = min(max(0, source_item.bound_quantity - reserved_bound), amount)
        bound_used = 0
        if bound_amount:
            bound_used = consume_inventory_item_locked(source_item, bound_amount, binding_mode="bound")
        if amount > bound_amount:
            consume_inventory_item_locked(source_item, amount - bound_amount, binding_mode="unbound")
        return bound_used
    return consume_inventory_item_for_manor_locked(manor, normalized_key, amount)


def _consume_required_item_pool_locked(
    manor: Manor,
    payload: dict[str, Any],
    *,
    bound_counts: dict[str, int] | None = None,
    source_item: InventoryItem | None = None,
    context: ItemUseContext | None = None,
) -> bool:
    pool_config = normalize_required_item_pool_config(payload)
    if pool_config is None:
        return False

    from core.exceptions import InsufficientStockError
    from core.utils.db_locks import self_lock_targets

    total_quantity, allowed_keys = pool_config
    allowed_set = set(allowed_keys)
    item_name = source_item.template.name if source_item is not None else "召唤道具"
    raw_selection = context.required_item_pool_consumption if context is not None else None
    source_is_bound = context.source_is_bound if context is not None else False

    consumption_plan: dict[str, int] = {}
    if raw_selection is not None:
        if not isinstance(raw_selection, dict):
            raise ItemNotUsableError(item_name, message="材料消耗配比格式无效")
        selected_total = 0
        for raw_key, raw_amount in raw_selection.items():
            if not isinstance(raw_key, str) or raw_key not in allowed_set:
                raise ItemNotUsableError(item_name, message="包含不支持的材料类型")
            if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount < 0:
                raise ItemNotUsableError(item_name, message="材料消耗数量必须为非负整数")
            if raw_amount == 0:
                continue
            consumption_plan[raw_key] = raw_amount
            selected_total += raw_amount
        if selected_total != total_quantity:
            raise ItemNotUsableError(
                item_name,
                message=f"所选材料合计须为 {total_quantity} 张，当前选择了 {selected_total} 张",
            )
    else:
        locked_pool_items = {
            row.template.key: row
            for row in (
                InventoryItem.objects.select_for_update(of=self_lock_targets())
                .select_related("template")
                .filter(
                    manor=manor,
                    template__key__in=allowed_keys,
                    storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                )
                .order_by("template__key")
            )
        }
        available_by_key: dict[str, int] = {}
        available_total = 0
        for key in allowed_keys:
            row = locked_pool_items.get(key)
            qty = int(row.quantity or 0) if row is not None else 0
            if (
                source_item is not None
                and key == source_item.template.key
                and source_item.storage_location == InventoryItem.StorageLocation.WAREHOUSE
            ):
                qty = max(0, qty - 1)
            available_by_key[key] = qty
            available_total += qty
        if available_total < total_quantity:
            raise InsufficientStockError("指定人物卡合计", total_quantity, available_total)
        from guests.services.world_unique import (
            SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS,
            get_world_unique_guest_statuses,
        )

        rarity_by_key = {
            key: (row.template.rarity if (row := locked_pool_items.get(key)) is not None else "purple")
            for key in allowed_keys
        }
        related_unique_template_keys = {
            SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS[key]
            for key in allowed_keys
            if key in SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS
        }
        unique_statuses = (
            get_world_unique_guest_statuses(related_unique_template_keys) if related_unique_template_keys else {}
        )
        ordered_keys = order_required_item_pool_keys(
            allowed_keys,
            available_by_key=available_by_key,
            rarity_by_key=rarity_by_key,
            unique_statuses=unique_statuses,
            unique_template_key_map=SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS,
        )
        remaining = total_quantity
        for key in ordered_keys:
            take = min(available_by_key.get(key, 0), remaining)
            if take > 0:
                consumption_plan[key] = take
                remaining -= take
            if remaining <= 0:
                break

    used_bound_material = False
    for item_key in sorted(consumption_plan):
        amount = consumption_plan[item_key]
        bound_used = _consume_single_required_item_locked(
            manor,
            item_key,
            amount,
            source_item=source_item,
            source_is_bound=source_is_bound,
        )
        if bound_counts is not None:
            bound_counts[item_key] = bound_counts.get(item_key, 0) + bound_used
        used_bound_material = bool(bound_used) or used_bound_material
    return used_bound_material


def _consume_required_items_locked(
    manor: Manor,
    payload: dict[str, Any],
    *,
    bound_counts: dict[str, int] | None = None,
    source_item: InventoryItem | None = None,
    context: ItemUseContext | None = None,
) -> bool:
    required_items = payload.get("required_items")
    source_is_bound = context.source_is_bound if context is not None else False
    used_bound_material = False
    if required_items is not None:
        if not isinstance(required_items, dict):
            # Don't allow misconfigured costs to degrade to "free use".
            raise ItemNotConfiguredError("required_items 配置异常")

        normalized_items: list[tuple[str, int]] = []
        for item_key, raw_amount in required_items.items():
            normalized_key = normalize_non_empty_string(item_key, field_name="required_items")
            amount = normalize_positive_config_int(raw_amount, field_name="required_items")
            normalized_items.append((normalized_key, amount))
        for normalized_key, amount in sorted(normalized_items, key=lambda pair: pair[0]):
            bound_used = _consume_single_required_item_locked(
                manor,
                normalized_key,
                amount,
                source_item=source_item,
                source_is_bound=source_is_bound,
            )
            if bound_counts is not None:
                bound_counts[normalized_key] = bound_used
            used_bound_material = bool(bound_used) or used_bound_material

    used_pool_bound = _consume_required_item_pool_locked(
        manor,
        payload,
        bound_counts=bound_counts,
        source_item=source_item,
        context=context,
    )
    return used_bound_material or used_pool_bound


def _grant_item_resources(
    manor: Manor,
    payload: dict[str, int],
    note: str,
    *,
    is_bound: bool = False,
) -> tuple[dict[str, int], dict[str, int]]:
    if transaction.get_connection().in_atomic_block:
        credited_raw, overflow_raw = grant_resources_locked(
            manor,
            payload,
            note,
            ResourceEvent.Reason.ITEM_USE,
            sync_production=False,
        )
        credited = normalize_granted_resource_mapping(credited_raw, contract_name="inventory resource grant result")
        overflow = normalize_granted_resource_mapping(overflow_raw, contract_name="inventory resource overflow result")
        # 粮食也有可交易的库存行；绑定资源包的实际入账数量必须继承绑定，
        # 容量溢出的部分没有进入库存，不能增加绑定数量。
        if is_bound and credited.get("grain", 0):
            updated = InventoryItem.objects.filter(
                manor=manor,
                template__key="grain",
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            ).update(bound_quantity=F("bound_quantity") + credited["grain"])
            if updated != 1:
                raise ItemNotConfiguredError("绑定粮食奖励缺少库存模板，物品已保留")
        return credited, overflow
    if is_bound:
        raise RuntimeError("bound item resource grants require transaction.atomic() and a Manor lock")
    credited_raw = grant_resources(
        manor,
        payload,
        note,
        ResourceEvent.Reason.ITEM_USE,
        sync_production=False,
    )
    credited = normalize_granted_resource_mapping(credited_raw, contract_name="inventory resource grant result")
    overflow = {
        resource: amount - credited.get(resource, 0)
        for resource, amount in payload.items()
        if amount > credited.get(resource, 0)
    }
    return credited, overflow


def _scale_resource_mapping(resources: Mapping[str, int], quantity: int) -> dict[str, int]:
    return {resource: amount * quantity for resource, amount in resources.items()}


def _merge_resource_totals(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for resource, amount in delta.items():
        if amount > 0:
            target[resource] = target.get(resource, 0) + amount


def _apply_resource_pack_batch(
    item: InventoryItem,
    context: ItemUseContext,
    *,
    quantity: int = 1,
) -> Dict[str, Any]:
    """使用一个或多个资源包，发放资源奖励。"""
    normalized_payload = normalize_resource_reward_mapping(
        require_effect_payload_dict(item),
        field_name="effect_payload",
    )
    if not normalized_payload:
        raise ItemNotConfiguredError()

    if quantity > 1 and context.binding_mode is None:
        bound_count = min(int(item.bound_quantity), quantity)
        unbound_count = quantity - bound_count
    elif context.source_is_bound:
        bound_count = quantity
        unbound_count = 0
    else:
        bound_count = 0
        unbound_count = quantity

    note = item.template.name if quantity == 1 else f"{item.template.name} ×{quantity}"
    granted_resources: dict[str, int] = {}
    overflow_resources: dict[str, int] = {}
    for batch_count, batch_is_bound in ((bound_count, True), (unbound_count, False)):
        if batch_count <= 0:
            continue
        batch_payload = (
            normalized_payload if batch_count == 1 else _scale_resource_mapping(normalized_payload, batch_count)
        )
        batch_note = note if batch_count == quantity else f"{item.template.name} ×{batch_count}"
        batch_credited, batch_overflow = _grant_item_resources(
            item.manor,
            batch_payload,
            batch_note,
            is_bound=batch_is_bound,
        )
        _merge_resource_totals(granted_resources, batch_credited)
        _merge_resource_totals(overflow_resources, batch_overflow)

    message = format_resource_grant_message(granted_resources, overflow_resources)
    result: Dict[str, Any] = {
        **granted_resources,
        "credited_resources": granted_resources,
        "overflow_resources": overflow_resources,
        "_message": message if quantity == 1 else f"使用 {quantity} 个，{message}",
    }
    if quantity > 1:
        result["used_count"] = quantity
    return result


def _apply_resource_pack(item: InventoryItem, context: ItemUseContext) -> Dict[str, Any]:
    """使用单个资源包，发放资源奖励。"""
    return _apply_resource_pack_batch(item, context, quantity=1)


def _apply_peace_shield(item: InventoryItem) -> Dict[str, Any]:
    """使用免战牌，激活保护状态。"""
    from gameplay.services.raid import activate_peace_shield

    payload = require_effect_payload_dict(item)
    duration = normalize_positive_config_int(payload.get("duration"), field_name="duration")

    activate_peace_shield(item.manor, duration)
    hours = duration // 3600
    duration_text = f"{hours}小时" if duration >= 3600 and duration % 3600 == 0 else f"{max(1, duration // 60)}分钟"
    return {
        "duration_seconds": duration,
        "duration_hours": hours,
        "_message": f"获得 {duration_text} 免战保护",
    }


def _apply_march_order(item: InventoryItem) -> Dict[str, Any]:
    """使用行军令，刷新 24 小时内所有个人出征时间减少 20%。"""
    from gameplay.services.march_order import MARCH_ORDER_DEFAULT_REDUCTION_PERCENT, activate_march_order

    payload = require_effect_payload_dict(item)
    duration = normalize_positive_config_int(payload.get("duration"), field_name="duration")
    reduction_percent = normalize_positive_config_int(
        payload.get("reduction_percent", MARCH_ORDER_DEFAULT_REDUCTION_PERCENT),
        field_name="reduction_percent",
    )
    expires_at = activate_march_order(item.manor, duration_seconds=duration)
    hours = duration // 3600
    duration_text = f"{hours}小时" if duration >= 3600 and duration % 3600 == 0 else f"{max(1, duration // 60)}分钟"
    return {
        "duration_seconds": duration,
        "duration_hours": hours,
        "reduction_percent": reduction_percent,
        "expires_at": expires_at.isoformat(),
        "_message": f"行军令已生效：{duration_text}内个人出征时间 -{reduction_percent}%（再次使用将刷新持续时间）",
    }


def _apply_restore_action_points(item: InventoryItem) -> Dict[str, Any]:
    """Restore the manor's action points, capped at the configured maximum."""
    payload = require_effect_payload_dict(item)
    amount = normalize_positive_config_int(payload.get("amount"), field_name="amount")
    before = get_current_action_points(item.manor)
    after = restore_action_points(item.manor, amount)
    gained = max(0, after - before)
    return {
        "action_points": after,
        "action_points_gained": gained,
        "action_points_max": ACTION_POINTS_MAX,
        "_message": f"行动力 +{gained}（当前 {after}/{ACTION_POINTS_MAX}）",
    }


def _apply_item_synthesis(item: InventoryItem, context: ItemUseContext) -> Dict[str, Any]:
    """Consume the configured recipe inputs and grant the configured item output."""
    payload = require_effect_payload_dict(item)
    result_key = normalize_non_empty_string(payload.get("result_item_key"), field_name="result_item_key")
    result_quantity = normalize_positive_config_int(
        payload.get("result_quantity", 1),
        field_name="result_quantity",
    )
    result_template = ItemTemplate.objects.filter(key=result_key).only("key", "name", "effect_type").first()
    if result_template is None:
        raise ItemNotConfiguredError("result_item_key 配置异常")

    # 使用物品本身还会在外层扣1；同一种碎片作合成输入时先保留这一份，
    # 避免不足一份也先扣完库存，最终refresh失败而返回服务器错误。
    required_items = payload.get("required_items")
    if (
        isinstance(required_items, dict)
        and item.template.key in required_items
        and item.storage_location == InventoryItem.StorageLocation.WAREHOUSE
    ):
        from core.exceptions import InsufficientStockError

        same_item_cost = normalize_positive_config_int(required_items[item.template.key], field_name="required_items")
        if item.quantity < same_item_cost + 1:
            raise InsufficientStockError(item.template.name, same_item_cost + 1, item.quantity)
    source_is_bound = context.source_is_bound
    bound_counts: dict[str, int] = {}
    used_bound_material = _consume_required_items_locked(
        item.manor, payload, bound_counts=bound_counts, source_item=item, context=context
    )
    output_is_bound = source_is_bound or used_bound_material
    if str(result_template.effect_type).startswith("equip_"):
        # 装备图纸目录强制使用 blueprint_ 键；任意合成工具与材料不算图纸。
        output_is_bound = (source_is_bound and item.template.key.startswith("blueprint_")) or any(
            count for key, count in bound_counts.items() if key.startswith("blueprint_")
        )
    actual_items, actual_templates = roll_equipment_reward_items_locked(
        {result_key: result_quantity}, templates={result_key: result_template}, rng=inventory_random
    )
    add_items_to_inventory_locked(item.manor, actual_items, templates=actual_templates, is_bound=output_is_bound)
    return {
        "items": actual_items,
        "result_item_key": result_key,
        "result_quantity": result_quantity,
        "_message": "获得 "
        + "、".join(f"{actual_templates[key].name} ×{amount}" for key, amount in actual_items.items()),
    }


def _apply_tool(item: InventoryItem, context: ItemUseContext) -> Dict[str, Any]:
    """使用道具类物品（统一 effect_type=tool）。"""
    payload = require_effect_payload_dict(item)
    normalized_action = normalize_optional_tool_action(payload)
    if normalized_action == "heal_all_guests":
        from .manor_healing import heal_manor_guests_locked

        return heal_manor_guests_locked(item, payload.get("hp"))
    if normalized_action == "temporary_resource_production_boost":
        resource_type = normalize_non_empty_string(payload.get("resource_type"), field_name="resource_type")
        if resource_type not in {ResourceType.GRAIN, ResourceType.SILVER}:
            raise ItemNotConfiguredError("resource_type 配置异常")
        bonus_percent = normalize_positive_config_int(payload.get("bonus_percent"), field_name="bonus_percent")
        if bonus_percent > 100:
            raise ItemNotConfiguredError("bonus_percent 配置异常")
        duration_hours = normalize_positive_config_int(payload.get("duration_hours"), field_name="duration_hours")
        from gameplay.services.resources import activate_resource_production_boost_locked

        buff = activate_resource_production_boost_locked(
            item.manor,
            resource_type=resource_type,
            bonus_percent=bonus_percent,
            duration_hours=duration_hours,
        )
        resource_name = RESOURCE_LABELS.get(resource_type, resource_type)
        return {
            "resource_type": resource_type,
            "bonus_percent": bonus_percent,
            "starts_at": buff.starts_at.isoformat(),
            "expires_at": buff.expires_at.isoformat(),
            "_message": f"{resource_name}建筑产出 +{bonus_percent}%，持续{duration_hours}小时；再次使用将刷新持续时间",
        }
    if normalized_action in {
        "occupy_target_guest",
        "steal_target_item",
        "injure_target_guest",
        "transfer_target_grain",
        "transfer_target_silver",
        "sheep_wrath_target",
    }:
        from .target_items import (
            use_grain_transfer_card,
            use_injury_card,
            use_sheep_wrath_card,
            use_silver_transfer_card,
            use_slave_card,
            use_steal_card,
        )

        target_handlers = {
            "occupy_target_guest": use_slave_card,
            "steal_target_item": use_steal_card,
            "injure_target_guest": use_injury_card,
            "transfer_target_grain": use_grain_transfer_card,
            "transfer_target_silver": use_silver_transfer_card,
            "sheep_wrath_target": use_sheep_wrath_card,
        }
        return target_handlers[normalized_action](item, target_manor=context.target_manor)
    if normalized_action == "summon_guest":
        return apply_guest_summon(
            item,
            context=context,
            rng=inventory_random,
            consume_required_items_fn=_consume_required_items_locked,
        )
    if normalized_action == SUPER_GUEST_SUMMON_ACTION:
        return apply_super_guest_summon(item, rng=inventory_random)
    if normalized_action == "synthesize_item":
        return _apply_item_synthesis(item, context)
    if normalized_action == "restore_action_points":
        return _apply_restore_action_points(item)
    if normalized_action == "march_order_boost":
        return _apply_march_order(item)
    if normalized_action == "aladdin_wish_lamp":
        from .aladdin_lamp import apply_aladdin_wish_lamp

        return apply_aladdin_wish_lamp(item, context=context, rng=inventory_random)
    if normalized_action == "exchange_item":
        from .item_exchange import apply_item_exchange

        return apply_item_exchange(
            item,
            context=context,
            rng=inventory_random,
            consume_required_items_fn=consume_inventory_item_locked,
            add_item_to_inventory_fn=add_item_to_inventory_locked,
        )
    if normalized_action == "complete_recruitment":
        raise ItemNotUsableError(item.template.name, message="招募加速卡请在聚贤庄中使用")
    if normalized_action == "speedup_upgrade":
        raise ItemNotUsableError(item.template.name, message="建筑科技加速卡请在建筑或科技升级页面中使用")
    if normalized_action == "upgrade_xiaoyao_shanzhuang":
        raise ItemNotUsableError(item.template.name, message="逍遥卡请在建筑列表或逍遥山庄页面中使用")
    if normalized_action == "rebirth_guest":
        raise ItemNotUsableError(item.template.name, message="请选择要重生的门客")
    if normalized_action == "upgrade_guest_rarity":
        raise ItemNotUsableError(item.template.name, message="请选择要升阶的门客")
    if normalized_action == "soul_fusion":
        raise ItemNotUsableError(item.template.name, message="请选择要融合的门客")
    if normalized_action == "disguise_guest":
        raise ItemNotUsableError(item.template.name, message="请选择要易容的门客")
    if normalized_action == "disguise_guest_avatar":
        raise ItemNotUsableError(item.template.name, message="请选择要易容的门客和新形象")
    key = item.template.key or ""
    if key.startswith("peace_shield_"):
        return _apply_peace_shield(item)
    raise ItemNotUsableError(item.template.name, message="未知的道具效果")


def _apply_loot_box(item: InventoryItem, context: ItemUseContext | None = None) -> Dict[str, Any]:
    effective_context = (
        context if context is not None else ItemUseContext(source_is_bound=bool(getattr(item, "bound_quantity", 0)))
    )
    return apply_loot_box_batch(
        item,
        quantity=1,
        context=effective_context,
        rng=inventory_random,
        grant_item_resources_fn=_grant_item_resources,
        roll_equipment_reward_items_fn=roll_equipment_reward_items_locked,
        add_items_to_inventory_fn=add_items_to_inventory_locked,
        add_item_to_inventory_fn=add_item_to_inventory_locked,
        weighted_random_choice_fn=weighted_random_choice,
    )


ITEM_EFFECT_HANDLERS: dict[str, ItemEffectHandler] = {
    ItemTemplate.EffectType.RESOURCE_PACK: _apply_resource_pack,
    ItemTemplate.EffectType.TOOL: _apply_tool,
    ItemTemplate.EffectType.LOOT_BOX: _apply_loot_box,
}


@transaction.atomic
def use_inventory_item(
    item: InventoryItem,
    manor: Manor | None = None,
    *,
    quantity: int = 1,
    resource_overflow_confirmation: dict[str, object] | None = None,
    binding_mode: str | None = None,
    target_manor_id: int | None = None,
    guest_template_key: str | None = None,
    wish_option: str | None = None,
    exchange_option: str | None = None,
    required_item_pool_consumption: dict[str, int] | None = None,
) -> Dict[str, Any]:
    """使用背包物品（仓库可用）。"""
    from core.exceptions import InsufficientStockError

    if not item.pk:
        raise ItemNotFoundError()
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise ItemNotUsableError(item.template.name, message="使用数量必须为正整数")
    normalized_quantity = quantity

    # 对目标卡按庄园 ID 稳定顺序同时加锁，避免双方互相使用目标卡时反向加锁。
    # 普通背包物品仍保持 Manor -> InventoryItem 的原有顺序。
    source_manor_id = manor.pk if manor else item.manor_id
    if not source_manor_id:
        raise ItemNotFoundError()
    normalized_target_manor_id: int | None = None
    if target_manor_id is not None:
        if isinstance(target_manor_id, bool):
            raise ItemNotUsableError(item.template.name, message="目标庄园参数无效")
        try:
            normalized_target_manor_id = int(target_manor_id)
        except (TypeError, ValueError) as exc:
            raise ItemNotUsableError(item.template.name, message="目标庄园参数无效") from exc
        if normalized_target_manor_id <= 0:
            raise ItemNotUsableError(item.template.name, message="目标庄园参数无效")
        from .target_items import is_target_item_action

        template_payload = item.template.effect_payload
        target_action = template_payload.get("action") if isinstance(template_payload, dict) else None
        if not is_target_item_action(target_action):
            raise ItemNotUsableError(item.template.name, message="此物品不支持选择目标庄园")

    manor_ids = {int(source_manor_id)}
    if normalized_target_manor_id is not None:
        manor_ids.add(normalized_target_manor_id)
    locked_manors = {
        locked_manor.pk: locked_manor
        for locked_manor in Manor.objects.select_for_update().filter(pk__in=manor_ids).order_by("pk")
    }
    locked_source_manor = locked_manors.get(int(source_manor_id))
    if locked_source_manor is None:
        raise ItemNotFoundError("庄园不存在")
    locked_target_manor = (
        locked_manors.get(normalized_target_manor_id) if normalized_target_manor_id is not None else None
    )
    if normalized_target_manor_id is not None and locked_target_manor is None:
        raise ItemNotUsableError(item.template.name, message="目标庄园不存在")

    # 构建查询条件（仅允许使用仓库中的物品，防服务层被误传入藏宝阁物品）
    query_filter: dict[str, object] = {
        "pk": item.pk,
        "storage_location": InventoryItem.StorageLocation.WAREHOUSE,
    }
    if manor is not None:
        query_filter["manor"] = locked_source_manor

    from core.utils.db_locks import self_lock_targets

    locked_item = (
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template", "manor")
        .filter(**query_filter)
        .first()
    )
    if not locked_item:
        if manor is not None:
            raise ItemNotFoundError("物品不存在或不属于你的庄园")
        raise InsufficientStockError(item.template.name, normalized_quantity, 0)

    # 回填已持行锁的 Manor 实例，防止 RR 下 select_related 读取旧快照导致后续计数更新丢增。
    locked_item.manor = locked_source_manor

    template = locked_item.template
    if not template.is_usable:
        raise ItemNotUsableError(template.name, "not_warehouse_usable")
    if normalized_quantity > 1:
        if template.effect_type not in BATCH_USABLE_EFFECT_TYPES:
            raise ItemNotUsableError(template.name, message="该物品不支持批量使用")
        if normalized_quantity > MAX_LOOT_BOX_BATCH_OPEN:
            item_label = "宝箱" if template.effect_type == ItemTemplate.EffectType.LOOT_BOX else "资源包"
            raise ItemNotUsableError(
                template.name,
                message=f"单次最多同时开启 {MAX_LOOT_BOX_BATCH_OPEN} 个{item_label}",
            )

    if locked_item.quantity < normalized_quantity:
        raise InsufficientStockError(locked_item.template.name, normalized_quantity, locked_item.quantity)

    validate_inventory_item_group(locked_item, normalized_quantity, binding_mode)
    use_context = ItemUseContext(
        source_is_bound=binding_mode == "bound" if binding_mode is not None else locked_item.bound_quantity > 0,
        binding_mode=binding_mode,
        target_manor=locked_target_manor,
        selected_guest_template_key=guest_template_key,
        selected_wish_option=wish_option,
        selected_exchange_option=exchange_option,
        required_item_pool_consumption=required_item_pool_consumption,
    )
    if required_item_pool_consumption is not None:
        locked_payload = template.effect_payload
        if not isinstance(locked_payload, dict) or "required_item_pool" not in locked_payload:
            raise ItemNotUsableError(template.name, message="此物品不支持自定义材料配比")
    if normalized_target_manor_id is not None:
        locked_payload = template.effect_payload
        locked_action = locked_payload.get("action") if isinstance(locked_payload, dict) else None
        if not is_target_item_action(locked_action):
            raise ItemNotUsableError(template.name, message="此物品不支持选择目标庄园")

    handler = ITEM_EFFECT_HANDLERS.get(template.effect_type)
    if handler:
        if template.effect_type == ItemTemplate.EffectType.RESOURCE_PACK:
            per_pack_resources = normalize_resource_reward_mapping(
                require_effect_payload_dict(locked_item),
                field_name="effect_payload",
            )
            if not per_pack_resources:
                raise ItemNotConfiguredError()
            requested_resources = (
                per_pack_resources
                if normalized_quantity == 1
                else _scale_resource_mapping(per_pack_resources, normalized_quantity)
            )
            credited_resources, overflow_resources = preview_resource_grant(
                locked_item.manor,
                requested_resources,
            )
            if overflow_resources:
                confirmation_snapshot = build_resource_overflow_confirmation_snapshot(
                    locked_item,
                    requested_resources,
                    credited_resources,
                    overflow_resources,
                    binding_mode=use_context.binding_mode,
                    quantity=normalized_quantity,
                )
                if resource_overflow_confirmation != confirmation_snapshot:
                    raise ItemResourceOverflowConfirmationRequired(
                        template.name,
                        requested_resources,
                        credited_resources,
                        overflow_resources,
                        confirmation_snapshot,
                        message=build_resource_overflow_confirmation_message(
                            item_name=template.name,
                            requested=requested_resources,
                            credited=credited_resources,
                            overflow=overflow_resources,
                            quantity=normalized_quantity,
                        ),
                    )
        if template.effect_type == ItemTemplate.EffectType.LOOT_BOX:
            effect_summary = apply_loot_box_batch(
                locked_item,
                quantity=normalized_quantity,
                context=use_context,
                rng=inventory_random,
                grant_item_resources_fn=_grant_item_resources,
                roll_equipment_reward_items_fn=roll_equipment_reward_items_locked,
                add_items_to_inventory_fn=add_items_to_inventory_locked,
                add_item_to_inventory_fn=add_item_to_inventory_locked,
                weighted_random_choice_fn=weighted_random_choice,
            )
        elif template.effect_type == ItemTemplate.EffectType.RESOURCE_PACK:
            effect_summary = _apply_resource_pack_batch(
                locked_item,
                use_context,
                quantity=normalized_quantity,
            )
        else:
            effect_summary = handler(locked_item, use_context)
    else:
        effect_type = template.effect_type or ""
        if effect_type.startswith("equip_"):
            raise ItemNotUsableError(template.name, "equip_in_guest_detail")
        message = NON_WAREHOUSE_MESSAGES.get(effect_type)
        if message:
            raise ItemNotUsableError(template.name, effect_type)
        raise ItemNotUsableError(template.name, "unknown_effect")

    locked_item.refresh_from_db(fields=["quantity", "bound_quantity"])
    consume_inventory_item_locked(locked_item, normalized_quantity, binding_mode=binding_mode)
    return effect_summary
