"""
Item usage logic (warehouse-usable items + guest-target items).

This module depends on the core inventory operations in `core.py`.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable, Dict, List

from django.db import transaction
from django.db.models import F

from common.utils.random_utils import weighted_random_choice
from core.exceptions import (
    GuestAlreadyOwnedError,
    GuestCapacityFullError,
    ItemNotConfiguredError,
    ItemNotFoundError,
    ItemNotUsableError,
    ItemResourceOverflowConfirmationRequired,
    NoTemplateAvailableError,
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
    inventory_use_source_is_bound,
    validate_inventory_item_group,
)
from .guest_items import (  # noqa: F401
    use_guest_disguise_card,
    use_guest_rarity_upgrade_item,
    use_guest_rebirth_card,
    use_soul_container,
    use_super_guest_disguise_card,
    use_xidianka,
    use_xisuidan,
)
from .random_source import inventory_random

logger = logging.getLogger(__name__)

ItemEffectHandler = Callable[[InventoryItem], dict[str, Any]]

MAX_LOOT_BOX_BATCH_OPEN = 10

RESOURCE_LABELS = dict(ResourceType.choices)

# 不在仓库使用的物品提示信息
NON_WAREHOUSE_MESSAGES: dict[str, str] = {
    ItemTemplate.EffectType.SKILL_BOOK: "技能书请在门客详情页为指定门客使用",
    ItemTemplate.EffectType.EXPERIENCE_ITEM: "经验道具请在门客详情页为指定门客使用",
    ItemTemplate.EffectType.MEDICINE: "药品道具请在门客详情页为指定门客使用",
}


def _require_effect_payload_dict(item: InventoryItem) -> dict[str, Any]:
    payload = item.template.effect_payload
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise ItemNotConfiguredError("effect_payload 配置异常")
    return payload


def _normalize_non_empty_string(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return raw.strip()


def _normalize_positive_config_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ItemNotConfiguredError(f"{field_name} 配置异常") from exc
    if value <= 0:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return value


def _normalize_non_empty_string_list(raw: Any, *, field_name: str) -> list[str]:
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    normalized: list[str] = []
    for entry in raw:
        normalized.append(_normalize_non_empty_string(entry, field_name=field_name))
    return normalized


def _normalize_weighted_item_choices(
    raw: Any, *, field_name: str, allow_quantity: bool = False
) -> list[dict[str, int | str]]:
    if not isinstance(raw, list) or not raw:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    normalized: list[dict[str, int | str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        normalized.append(
            {
                "item_key": _normalize_non_empty_string(entry.get("item_key"), field_name=field_name),
                "weight": _normalize_positive_config_int(entry.get("weight"), field_name=field_name),
            }
        )
        if allow_quantity and "quantity" in entry:
            quantity = entry["quantity"]
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ItemNotConfiguredError(f"{field_name} 配置异常")
            normalized[-1]["quantity"] = quantity
    return normalized


def _normalize_non_negative_config_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ItemNotConfiguredError(f"{field_name} 配置异常") from exc
    if value < 0:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return value


def _normalize_optional_tool_action(payload: dict[str, Any]) -> str | None:
    action = payload.get("action")
    if action is None:
        return None
    return _normalize_non_empty_string(action, field_name="action")


def _normalize_resource_reward_mapping(raw: Any, *, field_name: str) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    normalized: dict[str, int] = {}
    for resource_key, raw_amount in raw.items():
        normalized_key = _normalize_non_empty_string(resource_key, field_name=field_name)
        normalized[normalized_key] = _normalize_non_negative_config_int(raw_amount, field_name=field_name)
    return normalized


def _normalize_item_reward_entries(raw: Any, *, field_name: str) -> list[dict[str, int | str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    normalized: list[dict[str, int | str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        item_key = _normalize_non_empty_string(entry.get("item_key"), field_name=field_name)
        min_quantity = _normalize_non_negative_config_int(entry.get("min_quantity", 1), field_name=field_name)
        max_quantity = _normalize_non_negative_config_int(
            entry.get("max_quantity", min_quantity), field_name=field_name
        )
        if max_quantity < min_quantity:
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        normalized.append(
            {
                "item_key": item_key,
                "min_quantity": min_quantity,
                "max_quantity": max_quantity,
            }
        )
    return normalized


def _normalize_granted_resource_mapping(raw: Any, *, contract_name: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise AssertionError(f"invalid {contract_name}: {raw!r}")
    normalized: dict[str, int] = {}
    for resource_key, raw_amount in raw.items():
        if not isinstance(resource_key, str) or not resource_key.strip():
            raise AssertionError(f"invalid {contract_name} resource key: {resource_key!r}")
        if raw_amount is None or isinstance(raw_amount, bool) or not isinstance(raw_amount, int):
            raise AssertionError(f"invalid {contract_name} amount: {raw_amount!r}")
        if raw_amount < 0:
            raise AssertionError(f"invalid {contract_name} amount: {raw_amount!r}")
        normalized[resource_key.strip()] = raw_amount
    return normalized


def _collect_weighted_template_choices(choices: list) -> tuple[list[str], list[int]]:
    template_keys: List[str] = []
    weights: List[int] = []
    for entry in choices:
        if not isinstance(entry, dict):
            # Payload is developer-controlled; misconfig should not silently change behavior.
            raise ItemNotConfiguredError("门客召唤卡 choices 配置异常")
        template_key = _normalize_non_empty_string(entry.get("template_key"), field_name="choices")
        weight = _normalize_positive_config_int(entry.get("weight"), field_name="choices")
        template_keys.append(template_key)
        weights.append(weight)
    return template_keys, weights


def _weighted_choose_template_key(template_keys: List[str], weights: List[int]) -> str:
    total_weight = sum(weights)
    roll = inventory_random.random() * total_weight
    chosen_key = template_keys[-1]
    cumulative = 0
    for template_key, weight in zip(template_keys, weights):
        cumulative += weight
        if roll < cumulative:
            chosen_key = template_key
            break
    return chosen_key


def _ensure_guest_capacity(manor: Manor) -> None:
    if manor.active_guest_count >= manor.guest_capacity:
        raise GuestCapacityFullError()


def _consume_single_required_item_locked(
    manor: Manor,
    normalized_key: str,
    amount: int,
    *,
    source_item: InventoryItem | None = None,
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
        reserved_bound = int(inventory_use_source_is_bound(source_item))
        bound_amount = min(max(0, source_item.bound_quantity - reserved_bound), amount)
        bound_used = 0
        if bound_amount:
            bound_used = consume_inventory_item_locked(source_item, bound_amount, binding_mode="bound")
        if amount > bound_amount:
            consume_inventory_item_locked(source_item, amount - bound_amount, binding_mode="unbound")
        return bound_used
    return consume_inventory_item_for_manor_locked(manor, normalized_key, amount)


def _normalize_required_item_pool_config(payload: dict[str, Any]) -> tuple[int, list[str]] | None:
    pool = payload.get("required_item_pool")
    if pool is None:
        return None
    if not isinstance(pool, dict):
        raise ItemNotConfiguredError("required_item_pool 配置异常")
    total_quantity = _normalize_positive_config_int(pool.get("total_quantity"), field_name="required_item_pool")
    raw_keys = _normalize_non_empty_string_list(pool.get("item_keys"), field_name="required_item_pool")
    item_keys = list(dict.fromkeys(raw_keys))
    if not item_keys or len(item_keys) != len(raw_keys):
        raise ItemNotConfiguredError("required_item_pool 配置异常")
    return total_quantity, item_keys


def _consume_required_item_pool_locked(
    manor: Manor,
    payload: dict[str, Any],
    *,
    bound_counts: dict[str, int] | None = None,
    source_item: InventoryItem | None = None,
) -> bool:
    pool_config = _normalize_required_item_pool_config(payload)
    if pool_config is None:
        return False

    from core.exceptions import InsufficientStockError
    from core.utils.db_locks import self_lock_targets

    total_quantity, allowed_keys = pool_config
    allowed_set = set(allowed_keys)
    item_name = source_item.template.name if source_item is not None else "召唤道具"
    raw_selection = getattr(source_item, "_required_item_pool_consumption", None) if source_item is not None else None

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
        remaining = total_quantity
        for key in allowed_keys:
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
) -> bool:
    required_items = payload.get("required_items")
    used_bound_material = False
    if required_items is not None:
        if not isinstance(required_items, dict):
            # Don't allow misconfigured costs to degrade to "free use".
            raise ItemNotConfiguredError("required_items 配置异常")

        normalized_items: list[tuple[str, int]] = []
        for item_key, raw_amount in required_items.items():
            normalized_key = _normalize_non_empty_string(item_key, field_name="required_items")
            amount = _normalize_positive_config_int(raw_amount, field_name="required_items")
            normalized_items.append((normalized_key, amount))
        for normalized_key, amount in sorted(normalized_items, key=lambda pair: pair[0]):
            bound_used = _consume_single_required_item_locked(
                manor,
                normalized_key,
                amount,
                source_item=source_item,
            )
            if bound_counts is not None:
                bound_counts[normalized_key] = bound_used
            used_bound_material = bool(bound_used) or used_bound_material

    used_pool_bound = _consume_required_item_pool_locked(
        manor,
        payload,
        bound_counts=bound_counts,
        source_item=source_item,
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
        credited = _normalize_granted_resource_mapping(credited_raw, contract_name="inventory resource grant result")
        overflow = _normalize_granted_resource_mapping(overflow_raw, contract_name="inventory resource overflow result")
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
    credited = _normalize_granted_resource_mapping(credited_raw, contract_name="inventory resource grant result")
    overflow = {
        resource: amount - credited.get(resource, 0)
        for resource, amount in payload.items()
        if amount > credited.get(resource, 0)
    }
    return credited, overflow


def _format_resource_parts(resources: dict[str, int]) -> list[str]:
    return [f"{RESOURCE_LABELS.get(key, '未知资源')}+{value}" for key, value in resources.items()]


def _format_resource_grant_message(credited: dict[str, int], overflow: dict[str, int]) -> str:
    credited_text = "、".join(_format_resource_parts(credited)) if credited else "无"
    message = f"实际获得：{credited_text}"
    if overflow:
        message += f"；因容量上限未获得：{'、'.join(_format_resource_parts(overflow))}"
    return message


def _build_resource_overflow_confirmation_message(
    *,
    item_name: str,
    requested: dict[str, int],
    credited: dict[str, int],
    overflow: dict[str, int],
) -> str:
    requested_text = "、".join(_format_resource_parts(requested))
    credited_text = "、".join(_format_resource_parts(credited)) if credited else "无"
    overflow_text = "、".join(_format_resource_parts(overflow))
    return (
        f"「{item_name}」包含：{requested_text}。"
        f"当前可实际获得：{credited_text}；因容量上限将无法获得：{overflow_text}。"
        "道具仍会消耗1个，是否继续使用？"
    )


def _build_resource_overflow_confirmation_snapshot(
    item: InventoryItem,
    requested: dict[str, int],
    credited: dict[str, int],
    overflow: dict[str, int],
) -> dict[str, object]:
    return {
        "item_id": item.pk,
        "manor_id": item.manor_id,
        "item_quantity": item.quantity,
        "source_binding_mode": getattr(item, "_use_binding_mode", None),
        "requested_resources": requested,
        "credited_resources": credited,
        "overflow_resources": overflow,
    }


def _normalize_probability(value: Any, *, field_name: str) -> float:
    """Normalize probability config to [0, 1]. Supports 0.1 or 10 (percent)."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    try:
        prob = float(value)
    except (TypeError, ValueError):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    if not math.isfinite(prob):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    if prob < 0:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    if prob > 1:
        if prob <= 100:
            prob = prob / 100.0
        else:
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return prob


def _normalize_random_item_groups(raw: Any, *, field_name: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    normalized: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict) or "chance" not in entry:
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        try:
            chance = _normalize_probability(entry.get("chance"), field_name=field_name)
            min_quantity = _normalize_non_negative_config_int(
                entry.get("min_quantity", 1),
                field_name=field_name,
            )
            max_quantity = _normalize_non_negative_config_int(
                entry.get("max_quantity", min_quantity),
                field_name=field_name,
            )
            choices = _normalize_weighted_item_choices(entry.get("choices"), field_name=field_name, allow_quantity=True)
        except ItemNotConfiguredError as exc:
            raise ItemNotConfiguredError(f"{field_name} 配置异常") from exc
        if max_quantity < min_quantity:
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        normalized.append(
            {
                "chance": chance,
                "min_quantity": min_quantity,
                "max_quantity": max_quantity,
                "choices": choices,
            }
        )
    return normalized


def _apply_resource_pack(item: InventoryItem) -> Dict[str, Any]:
    """使用资源包，发放资源奖励。"""
    normalized_payload = _normalize_resource_reward_mapping(
        _require_effect_payload_dict(item),
        field_name="effect_payload",
    )
    if not normalized_payload:
        raise ItemNotConfiguredError()
    granted_resources, overflow_resources = _grant_item_resources(
        item.manor,
        normalized_payload,
        item.template.name,
        is_bound=inventory_use_source_is_bound(item),
    )
    return {
        **granted_resources,
        "credited_resources": granted_resources,
        "overflow_resources": overflow_resources,
        "_message": _format_resource_grant_message(granted_resources, overflow_resources),
    }


def _apply_peace_shield(item: InventoryItem) -> Dict[str, Any]:
    """使用免战牌，激活保护状态。"""
    from gameplay.services.raid import activate_peace_shield

    payload = _require_effect_payload_dict(item)
    duration = _normalize_positive_config_int(payload.get("duration"), field_name="duration")

    manor = item.manor
    activate_peace_shield(manor, duration)
    hours = duration // 3600
    return {
        "duration_seconds": duration,
        "duration_hours": hours,
        "_message": f"获得 {hours}小时 免战保护",
    }


def _apply_restore_action_points(item: InventoryItem) -> Dict[str, Any]:
    """Restore the manor's action points, capped at the configured maximum."""
    payload = _require_effect_payload_dict(item)
    amount = _normalize_positive_config_int(payload.get("amount"), field_name="amount")
    before = get_current_action_points(item.manor)
    after = restore_action_points(item.manor, amount)
    gained = max(0, after - before)
    return {
        "action_points": after,
        "action_points_gained": gained,
        "action_points_max": ACTION_POINTS_MAX,
        "_message": f"行动力 +{gained}（当前 {after}/{ACTION_POINTS_MAX}）",
    }


def _apply_item_synthesis(item: InventoryItem) -> Dict[str, Any]:
    """Consume the configured recipe inputs and grant the configured item output."""
    payload = _require_effect_payload_dict(item)
    result_key = _normalize_non_empty_string(payload.get("result_item_key"), field_name="result_item_key")
    result_quantity = _normalize_positive_config_int(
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

        same_item_cost = _normalize_positive_config_int(required_items[item.template.key], field_name="required_items")
        if item.quantity < same_item_cost + 1:
            raise InsufficientStockError(item.template.name, same_item_cost + 1, item.quantity)
    source_is_bound = inventory_use_source_is_bound(item)
    bound_counts: dict[str, int] = {}
    used_bound_material = _consume_required_items_locked(
        item.manor, payload, bound_counts=bound_counts, source_item=item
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
        "_message": "合成 "
        + "、".join(f"{actual_templates[key].name} ×{amount}" for key, amount in actual_items.items()),
    }


def _apply_guest_summon(item: InventoryItem) -> Dict[str, Any]:
    """
    使用门客召唤卡：按权重随机获得一个门客模板并直接加入聚贤庄。
    """
    payload = _require_effect_payload_dict(item)
    choices = payload.get("choices")
    if not isinstance(choices, list):
        raise ItemNotConfiguredError("choices 配置异常")

    template_keys, weights = _collect_weighted_template_choices(choices)
    if not template_keys:
        raise ItemNotConfiguredError("choices 配置异常")

    player_choice = payload.get("player_choice", False)
    if not isinstance(player_choice, bool):
        raise ItemNotConfiguredError("player_choice 配置异常")
    selected_key = getattr(item, "_selected_guest_template_key", None)
    if player_choice:
        if not isinstance(selected_key, str) or selected_key not in template_keys:
            raise ItemNotUsableError(item.template.name, message="请选择有效的兑换门客")
        chosen_key = selected_key
    else:
        if selected_key is not None:
            raise ItemNotUsableError(item.template.name, message="此物品不支持选择兑换门客")
        chosen_key = _weighted_choose_template_key(template_keys, weights)

    manor = item.manor
    _ensure_guest_capacity(manor)

    from guests.models import GuestTemplate
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.template_identity import get_owned_non_repeatable_template_ids
    from guests.services.training import ensure_auto_training
    from guests.services.world_unique import (
        claim_world_unique_guest_from_scroll,
        is_world_unique_summon_source,
        is_world_unique_template,
    )

    template = GuestTemplate.objects.filter(key=chosen_key).first()
    if not template:
        raise ItemNotConfiguredError(f"门客模板不存在: {chosen_key}")

    if is_world_unique_template(template) and not is_world_unique_summon_source(item.template.key, template.key):
        raise ItemNotUsableError(
            template.name,
            message="全服唯一门客只能通过专属召唤卷轴获得",
        )

    exclusive_template_keys_raw = payload.get("exclusive_template_keys")
    normalized_exclusive_keys: list[str] = []
    if exclusive_template_keys_raw is not None:
        normalized_exclusive_keys = _normalize_non_empty_string_list(
            exclusive_template_keys_raw,
            field_name="exclusive_template_keys",
        )
        if normalized_exclusive_keys:
            exclusive_template_ids = set(
                GuestTemplate.objects.filter(key__in=normalized_exclusive_keys).values_list("id", flat=True)
            )
            if manor.guests.filter(
                template__key__in=normalized_exclusive_keys
            ).exists() or exclusive_template_ids & get_owned_non_repeatable_template_ids(manor.id):
                raise GuestAlreadyOwnedError(template)

    _consume_required_items_locked(manor, payload, source_item=item)

    summon_rng = inventory_random.Random()
    custom_name = build_recruitment_custom_name(template, summon_rng)
    if is_world_unique_template(template):
        guest = claim_world_unique_guest_from_scroll(
            manor,
            item.template.key,
            template,
            custom_name=custom_name,
            rng=summon_rng,
        )
    else:
        guest = create_guest_from_template(
            manor=manor,
            template=template,
            custom_name=custom_name,
            rng=summon_rng,
            assign_fallback_avatar=True,
        )
        ensure_auto_training(guest)

    rarity_display = template.get_rarity_display()
    return {
        "获得门客": guest.display_name,
        "稀有度": rarity_display,
        "全服唯一": is_world_unique_template(template),
        "_message": f"获得门客 {guest.display_name}（{rarity_display}）",
    }


def _apply_super_guest_summon(item: InventoryItem) -> Dict[str, Any]:
    """从当前在野且本庄园尚未拥有的可招募橙色门客中随机召唤一名。"""
    from guests.models import GuestRarity
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.recruitment_templates import _get_recruitable_templates_by_rarity
    from guests.services.template_identity import get_owned_non_repeatable_template_ids
    from guests.services.training import ensure_auto_training
    from guests.services.world_unique import (
        claim_recruitable_world_unique_guest_locked,
        get_occupied_world_unique_template_ids,
        is_world_unique_template,
    )

    manor = item.manor
    _ensure_guest_capacity(manor)

    templates_by_rarity = _get_recruitable_templates_by_rarity(include_world_unique=True)
    recruitable_orange_templates = [
        template
        for template in templates_by_rarity.get(GuestRarity.ORANGE, [])
        if template.recruitable and not template.is_hermit
    ]
    owned_template_ids = get_owned_non_repeatable_template_ids(manor.id)
    occupied_unique_ids = get_occupied_world_unique_template_ids()
    available_templates = [
        template
        for template in recruitable_orange_templates
        if template.id not in owned_template_ids and template.id not in occupied_unique_ids
    ]
    if not available_templates:
        raise NoTemplateAvailableError("当前全服已无在野的可招募橙色门客")

    summon_rng = inventory_random.Random()
    remaining_templates = list(available_templates)
    skipped_unique_templates: list[Any] = []
    guest = None
    chosen_template = None
    # 首轮随机探测使用 skip_locked=True，避免并发随机顺序探测 WorldUniqueGuest 行产生 AB-BA 死锁。
    while remaining_templates:
        template = inventory_random.choice(remaining_templates)
        if is_world_unique_template(template):
            claimed = claim_recruitable_world_unique_guest_locked(
                manor,
                template,
                custom_name=build_recruitment_custom_name(template, summon_rng),
                rng=summon_rng,
                grant_skills=True,
                assign_fallback_avatar=True,
                skip_locked=True,
            )
            if claimed is not None:
                guest = claimed
                chosen_template = template
                break
            skipped_unique_templates.append(template)
            remaining_templates = [candidate for candidate in remaining_templates if candidate.id != template.id]
            continue

        guest = create_guest_from_template(
            manor=manor,
            template=template,
            custom_name=build_recruitment_custom_name(template, summon_rng),
            rng=summon_rng,
            assign_fallback_avatar=True,
        )
        chosen_template = template
        break

    # 若首轮因并发锁跳过而未命中，按 template_id 升序做一次稳定阻塞兜底，杜绝锁序交叉与误报空池。
    if guest is None and skipped_unique_templates:
        for template in sorted(skipped_unique_templates, key=lambda item_tpl: int(item_tpl.id)):
            claimed = claim_recruitable_world_unique_guest_locked(
                manor,
                template,
                custom_name=build_recruitment_custom_name(template, summon_rng),
                rng=summon_rng,
                grant_skills=True,
                assign_fallback_avatar=True,
                skip_locked=False,
            )
            if claimed is not None:
                guest = claimed
                chosen_template = template
                break

    if guest is None or chosen_template is None:
        raise NoTemplateAvailableError("当前全服已无在野的可招募橙色门客")

    ensure_auto_training(guest)

    rarity_display = chosen_template.get_rarity_display()
    result: Dict[str, Any] = {
        "获得门客": guest.display_name,
        "稀有度": rarity_display,
        "_message": f"获得门客 {guest.display_name}（{rarity_display}）",
    }
    if is_world_unique_template(chosen_template):
        result["全服唯一"] = True
    return result


def _apply_tool(item: InventoryItem) -> Dict[str, Any]:
    """
    使用道具类物品（统一 effect_type=tool）。
    """
    payload = _require_effect_payload_dict(item)
    normalized_action = _normalize_optional_tool_action(payload)
    if normalized_action == "heal_all_guests":
        from .manor_healing import heal_manor_guests_locked

        return heal_manor_guests_locked(item, payload.get("hp"))
    if normalized_action == "temporary_resource_production_boost":
        resource_type = _normalize_non_empty_string(payload.get("resource_type"), field_name="resource_type")
        if resource_type not in {ResourceType.GRAIN, ResourceType.SILVER}:
            raise ItemNotConfiguredError("resource_type 配置异常")
        bonus_percent = _normalize_positive_config_int(payload.get("bonus_percent"), field_name="bonus_percent")
        if bonus_percent > 100:
            raise ItemNotConfiguredError("bonus_percent 配置异常")
        duration_hours = _normalize_positive_config_int(payload.get("duration_hours"), field_name="duration_hours")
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
        return target_handlers[normalized_action](item)
    if normalized_action == "summon_guest":
        return _apply_guest_summon(item)
    if normalized_action == SUPER_GUEST_SUMMON_ACTION:
        return _apply_super_guest_summon(item)
    if normalized_action == "synthesize_item":
        return _apply_item_synthesis(item)
    if normalized_action == "restore_action_points":
        return _apply_restore_action_points(item)
    if normalized_action == "complete_recruitment":
        raise ItemNotUsableError(item.template.name, message="招募加速卡请在聚贤庄中使用")
    if normalized_action == "rebirth_guest":
        # 门客重生卡需要选择目标门客，抛出提示让前端引导选择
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


def _normalize_blueprint_material_support(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    raw = payload.get("blueprint_material_support", {})
    if not isinstance(raw, dict):
        raise ItemNotConfiguredError("blueprint_material_support 配置异常")
    support = {}
    for key, entries in raw.items():
        blueprint_key = _normalize_non_empty_string(key, field_name="blueprint_material_support")
        normalized = _normalize_item_reward_entries(entries, field_name="blueprint_material_support")
        if any(entry["min_quantity"] != entry["max_quantity"] for entry in normalized):
            raise ItemNotConfiguredError("图纸配套材料必须为固定数量")
        support[blueprint_key] = normalized
    return support


def _grant_blueprint_material_support(
    item: InventoryItem,
    reward_key: str,
    quantity: int,
    support: dict[str, list[dict[str, Any]]],
    templates: dict[str, ItemTemplate],
    rewards: list[str] | None,
) -> dict[str, int]:
    entries = support.get(reward_key, [])
    grants: dict[str, int] = {}
    for entry in entries:
        amount = int(entry["min_quantity"]) * quantity
        if amount > 0:
            key = str(entry["item_key"])
            grants[key] = grants.get(key, 0) + amount
    if grants:
        add_items_to_inventory_locked(
            item.manor,
            grants,
            templates=templates,
            is_bound=inventory_use_source_is_bound(item),
        )
        if rewards is not None:
            rewards.append(
                "图纸配套材料：" + "、".join(f"{templates[key].name}×{amount}" for key, amount in grants.items())
            )
    return {templates[key].name: amount for key, amount in grants.items()}


def _parse_loot_box_config(item: InventoryItem) -> dict[str, Any]:
    """解析并校验宝箱配置，批量开启时仅校验和预加载模板一次。"""
    payload = _require_effect_payload_dict(item)
    if not payload:
        raise ItemNotConfiguredError()

    blueprint_support = _normalize_blueprint_material_support(payload)
    strict_rewards = payload.get("mission_reward_version") == 1 or bool(blueprint_support)
    resources = _normalize_resource_reward_mapping(payload.get("resources"), field_name="resources")
    item_rewards = _normalize_item_reward_entries(payload.get("item_rewards"), field_name="item_rewards")
    random_item_groups = _normalize_random_item_groups(
        payload.get("random_item_groups"),
        field_name="random_item_groups",
    )

    reward_templates: dict[str, ItemTemplate] = {}
    # 专属任务宝箱不可静默丢失奖励。先校验全部候选，缺模板时
    # 保留整箱等待配置修复；普通历史宝箱维持原有兼容策略。
    if strict_rewards:
        configured_keys = {str(reward["item_key"]) for reward in item_rewards}
        for group in random_item_groups:
            configured_keys.update(str(choice["item_key"]) for choice in group["choices"])
        configured_keys.update(blueprint_support)
        configured_keys.update(str(entry["item_key"]) for entries in blueprint_support.values() for entry in entries)
        reward_templates = {template.key: template for template in ItemTemplate.objects.filter(key__in=configured_keys)}
        available_keys = set(reward_templates)
        if not configured_keys or configured_keys - available_keys:
            raise ItemNotConfiguredError("宝箱奖励配置尚未完整同步，宝箱已保留，请稍后再试")

    silver_min: int | None = None
    silver_max: int | None = None
    silver_min_raw = payload.get("silver_min")
    silver_max_raw = payload.get("silver_max")
    if silver_min_raw is not None or silver_max_raw is not None:
        if isinstance(silver_min_raw, bool) or isinstance(silver_max_raw, bool):
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")
        try:
            silver_min = int(silver_min_raw if silver_min_raw is not None else 0)
            silver_max = int(silver_max_raw if silver_max_raw is not None else silver_min)
        except (TypeError, ValueError):
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")

        if silver_min < 0 or silver_max < 0 or silver_max < silver_min:
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")

    gear_keys_raw = payload.get("gear_keys")
    gear_keys = (
        _normalize_non_empty_string_list(gear_keys_raw, field_name="gear_keys") if gear_keys_raw is not None else []
    )
    gear_choices_raw = payload.get("gear_choices")
    gear_choices = (
        _normalize_weighted_item_choices(gear_choices_raw, field_name="gear_choices")
        if gear_choices_raw is not None
        else []
    )
    gear_chance = _normalize_probability(payload.get("gear_chance"), field_name="gear_chance")

    skill_book_chance = _normalize_probability(payload.get("skill_book_chance"), field_name="skill_book_chance")
    skill_book_keys_raw = payload.get("skill_book_keys")
    skill_book_keys = (
        _normalize_non_empty_string_list(skill_book_keys_raw, field_name="skill_book_keys")
        if skill_book_keys_raw is not None
        else []
    )
    skill_book_choices_raw = payload.get("skill_book_choices")
    skill_book_choices = (
        _normalize_weighted_item_choices(skill_book_choices_raw, field_name="skill_book_choices")
        if skill_book_choices_raw is not None
        else []
    )

    return {
        "blueprint_support": blueprint_support,
        "strict_rewards": strict_rewards,
        "reward_templates": reward_templates,
        "resources": resources,
        "item_rewards": item_rewards,
        "random_item_groups": random_item_groups,
        "silver_min": silver_min,
        "silver_max": silver_max,
        "gear_keys": gear_keys,
        "gear_choices": gear_choices,
        "gear_chance": gear_chance,
        "skill_book_chance": skill_book_chance,
        "skill_book_keys": skill_book_keys,
        "skill_book_choices": skill_book_choices,
    }


def _roll_and_grant_single_loot_box(
    item: InventoryItem,
    config: dict[str, Any],
    *,
    single_rewards: list[str] | None,
    skipped_bonus_items: list[str],
    total_resources: dict[str, int],
    total_items: dict[str, int],
    total_blueprint_materials: dict[str, int],
    total_gears: dict[str, int],
    total_skill_books: dict[str, int],
) -> int:
    """执行单次宝箱掷骰与发放，返回本次随机银两实际入账值。"""
    manor = item.manor
    strict_rewards: bool = config["strict_rewards"]
    blueprint_support: dict[str, list[dict[str, Any]]] = config["blueprint_support"]
    reward_templates: dict[str, ItemTemplate] = config["reward_templates"]
    source_is_bound = inventory_use_source_is_bound(item)
    granted_random_silver = 0

    # 1. 固定资源掉落（可选）
    resources: dict[str, int] = config["resources"]
    if resources:
        result, _overflow = _grant_item_resources(
            manor,
            resources,
            item.template.name,
            is_bound=source_is_bound,
        )
        for res_key, amount in result.items():
            if amount > 0:
                total_resources[res_key] = total_resources.get(res_key, 0) + amount
        if single_rewards is not None:
            parts = _format_resource_parts(result)
            single_rewards.append("资源：" + "、".join(parts))

    # 2. 普通物品掉落（随机数量，可选）
    for reward in config["item_rewards"]:
        item_key = str(reward["item_key"])
        quantity = inventory_random.randint(int(reward["min_quantity"]), int(reward["max_quantity"]))
        if quantity <= 0:
            continue
        try:
            actual_items, actual_templates = roll_equipment_reward_items_locked(
                {item_key: quantity}, rng=inventory_random
            )
            add_items_to_inventory_locked(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_items[name] = total_items.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"物品【{name}】×{amount}")
            support_grants = _grant_blueprint_material_support(
                item, item_key, quantity, blueprint_support, reward_templates, single_rewards
            )
            for name, amount in support_grants.items():
                total_blueprint_materials[name] = total_blueprint_materials.get(name, 0) + amount
        except ItemNotFoundError as exc:
            if strict_rewards:
                raise ItemNotConfiguredError("宝箱奖励配置异常，宝箱已保留") from exc
            logger.warning(
                "loot box item reward grant skipped: manor_id=%s loot_box_item_id=%s reward_item_key=%s error=%s",
                manor.id,
                item.id,
                item_key,
                exc,
            )
            skipped_bonus_items.append(item_key)

    # 3. 独立概率物品组（每组命中后按权重选择一种物品）
    for group in config["random_item_groups"]:
        if inventory_random.random() >= float(group["chance"]):
            continue
        choices = group["choices"]
        weights = [float(choice["weight"]) for choice in choices]
        if any("quantity" in choice for choice in choices):
            selected_choice = weighted_random_choice(choices, weights, inventory_random)
            item_key = str(selected_choice["item_key"])
        else:
            # 保留历史宝箱传入物品 key 的调用约定及随机序列。
            item_key = weighted_random_choice(
                [str(choice["item_key"]) for choice in choices], weights, inventory_random
            )
            selected_choice = {}
        quantity = (
            int(selected_choice["quantity"])
            if "quantity" in selected_choice
            else inventory_random.randint(int(group["min_quantity"]), int(group["max_quantity"]))
        )
        if quantity <= 0:
            continue
        try:
            actual_items, actual_templates = roll_equipment_reward_items_locked(
                {item_key: quantity}, rng=inventory_random
            )
            add_items_to_inventory_locked(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_items[name] = total_items.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"物品【{name}】×{amount}")
            support_grants = _grant_blueprint_material_support(
                item, item_key, quantity, blueprint_support, reward_templates, single_rewards
            )
            for name, amount in support_grants.items():
                total_blueprint_materials[name] = total_blueprint_materials.get(name, 0) + amount
        except ItemNotFoundError as exc:
            if strict_rewards:
                raise ItemNotConfiguredError("宝箱奖励配置异常，宝箱已保留") from exc
            logger.warning(
                "loot box random item group grant skipped: manor_id=%s loot_box_item_id=%s reward_item_key=%s error=%s",
                manor.id,
                item.id,
                item_key,
                exc,
            )
            skipped_bonus_items.append(item_key)

    # 4. 随机银两（可选）
    silver_min = config["silver_min"]
    silver_max = config["silver_max"]
    if silver_min is not None and silver_max is not None:
        rolled_silver = inventory_random.randint(silver_min, silver_max)
        if rolled_silver > 0:
            silver_result, _overflow = _grant_item_resources(
                manor,
                {"silver": rolled_silver},
                item.template.name,
            )
            granted_random_silver = silver_result.get("silver", 0)
            if granted_random_silver > 0 and single_rewards is not None:
                single_rewards.append(f"银两+{granted_random_silver}")

    # 5. 装备掉落（概率，随机一件）
    gear_chance: float = config["gear_chance"]
    gear_choices: list[dict[str, int | str]] = config["gear_choices"]
    gear_keys: list[str] = config["gear_keys"]
    if gear_chance > 0 and (gear_choices or gear_keys) and inventory_random.random() < gear_chance:
        from guests.models import GearTemplate
        from guests.services.equipment import give_gear
        from guests.utils.equipment_utils import EQUIP_SLOT_MAP

        if gear_choices:
            choice_keys = [str(entry["item_key"]) for entry in gear_choices]
            choice_weights = [float(entry["weight"]) for entry in gear_choices]
            gear_key = weighted_random_choice(choice_keys, choice_weights, inventory_random)
        else:
            gear_key = inventory_random.choice(gear_keys)

        item_template = ItemTemplate.objects.filter(key=gear_key).first()
        if item_template and item_template.effect_type in EQUIP_SLOT_MAP:
            actual_items, actual_templates = roll_equipment_reward_items_locked(
                {gear_key: 1}, templates={gear_key: item_template}, rng=inventory_random
            )
            add_items_to_inventory_locked(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_gears[name] = total_gears.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"装备【{name}】")
        else:
            gear_template = GearTemplate.objects.filter(key=gear_key).first()
            if gear_template:
                # Keep supporting legacy gear-only keys that do not have an
                # ItemTemplate representation in the warehouse.
                gear = give_gear(manor, gear_template, is_bound=source_is_bound)
                name = gear.template.name
                total_gears[name] = total_gears.get(name, 0) + 1
                if single_rewards is not None:
                    single_rewards.append(f"装备【{name}】")
            else:
                skipped_bonus_items.append(gear_key)

    # 6. 技能书掉落（概率，随机一本）
    skill_book_chance: float = config["skill_book_chance"]
    skill_book_choices: list[dict[str, int | str]] = config["skill_book_choices"]
    skill_book_keys: list[str] = config["skill_book_keys"]
    if (
        skill_book_chance > 0
        and (skill_book_choices or skill_book_keys)
        and inventory_random.random() < skill_book_chance
    ):
        if skill_book_choices:
            choice_keys = [str(entry["item_key"]) for entry in skill_book_choices]
            choice_weights = [float(entry["weight"]) for entry in skill_book_choices]
            book_key = weighted_random_choice(choice_keys, choice_weights, inventory_random)
        else:
            book_key = inventory_random.choice(skill_book_keys)
        try:
            book_template = ItemTemplate.objects.filter(key=book_key).first()
            if book_template is None:
                raise ItemNotFoundError(book_key)
            add_item_to_inventory_locked(
                manor,
                book_key,
                1,
                template=book_template,
                is_bound=source_is_bound,
            )
            book_name = book_template.name or "未知技能书"
            total_skill_books[book_name] = total_skill_books.get(book_name, 0) + 1
            if single_rewards is not None:
                single_rewards.append(f"技能书【{book_name}】")
        except ItemNotFoundError as exc:
            logger.warning(
                "loot box bonus item grant skipped: manor_id=%s loot_box_item_id=%s bonus_item_key=%s error=%s",
                manor.id,
                item.id,
                book_key,
                exc,
            )
            skipped_bonus_items.append(book_key)

    return granted_random_silver


def _apply_loot_box_batch(item: InventoryItem, quantity: int = 1) -> Dict[str, Any]:
    """使用一个或多个宝箱类物品，批量开启时聚合展示总奖励。"""
    config = _parse_loot_box_config(item)
    single_rewards: list[str] | None = [] if quantity == 1 else None
    skipped_bonus_items: list[str] = []
    total_resources: dict[str, int] = {}
    total_items: dict[str, int] = {}
    total_blueprint_materials: dict[str, int] = {}
    total_gears: dict[str, int] = {}
    total_skill_books: dict[str, int] = {}
    total_random_silver = 0

    binding_mode = getattr(item, "_use_binding_mode", None)
    initial_bound_quantity = int(item.bound_quantity)
    initial_source_is_bound = inventory_use_source_is_bound(item)
    try:
        for roll_index in range(quantity):
            if quantity > 1 and binding_mode is None:
                setattr(item, "_use_source_is_bound", roll_index < initial_bound_quantity)
            total_random_silver += _roll_and_grant_single_loot_box(
                item,
                config,
                single_rewards=single_rewards,
                skipped_bonus_items=skipped_bonus_items,
                total_resources=total_resources,
                total_items=total_items,
                total_blueprint_materials=total_blueprint_materials,
                total_gears=total_gears,
                total_skill_books=total_skill_books,
            )
    finally:
        setattr(item, "_use_source_is_bound", initial_source_is_bound)

    if quantity == 1:
        rewards = single_rewards if single_rewards is not None else []
        reward_text = "、".join(rewards) if rewards else "空"
        return {
            "rewards": rewards,
            "skipped_bonus_items": skipped_bonus_items,
            "_message": f"打开宝箱获得：{reward_text}",
        }

    aggregated_rewards: list[str] = []
    if total_resources:
        merged_resources = dict(total_resources)
        if total_random_silver > 0:
            merged_resources["silver"] = merged_resources.get("silver", 0) + total_random_silver
        aggregated_rewards.append("资源：" + "、".join(_format_resource_parts(merged_resources)))
    elif total_random_silver > 0:
        aggregated_rewards.append(f"银两+{total_random_silver}")

    for name, amount in total_items.items():
        aggregated_rewards.append(f"物品【{name}】×{amount}")
    if total_blueprint_materials:
        aggregated_rewards.append(
            "图纸配套材料：" + "、".join(f"{name}×{amount}" for name, amount in total_blueprint_materials.items())
        )
    for name, amount in total_gears.items():
        aggregated_rewards.append(f"装备【{name}】" if amount == 1 else f"装备【{name}】×{amount}")
    for name, amount in total_skill_books.items():
        aggregated_rewards.append(f"技能书【{name}】" if amount == 1 else f"技能书【{name}】×{amount}")

    reward_text = "、".join(aggregated_rewards) if aggregated_rewards else "空"
    return {
        "rewards": aggregated_rewards,
        "skipped_bonus_items": skipped_bonus_items,
        "opened_count": quantity,
        "_message": f"开启 {quantity} 个宝箱获得：{reward_text}",
    }


def _apply_loot_box(item: InventoryItem) -> Dict[str, Any]:
    """使用单个宝箱类物品，按配置发放多种奖励。"""
    return _apply_loot_box_batch(item, quantity=1)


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
    required_item_pool_consumption: dict[str, int] | None = None,
) -> Dict[str, Any]:
    """
    使用背包物品（仓库可用）。

    Args:
        item: 要使用的物品实例
        manor: 庄园实例（可选，用于安全校验）
        quantity: 使用数量（仅宝箱支持大于 1 的批量开启）
        resource_overflow_confirmation: 已确认的资源发放快照

    Returns:
        使用效果摘要字典

    Raises:
        ItemNotFoundError: 物品不存在或不属于指定庄园
        InsufficientStockError: 物品数量不足
        ItemNotUsableError: 物品不可用
    """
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
        # 如果提供了manor，校验物品归属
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
            raise ItemNotFoundError("物品不存在或不属于您的庄园")
        raise InsufficientStockError(item.template.name, normalized_quantity, 0)
    setattr(locked_item, "_use_target_manor", locked_target_manor)

    template = locked_item.template
    if not template.is_usable:
        raise ItemNotUsableError(template.name, "not_warehouse_usable")
    if normalized_quantity > 1:
        if template.effect_type != ItemTemplate.EffectType.LOOT_BOX:
            raise ItemNotUsableError(template.name, message="该物品不支持批量使用")
        if normalized_quantity > MAX_LOOT_BOX_BATCH_OPEN:
            raise ItemNotUsableError(template.name, message=f"单次最多同时开启 {MAX_LOOT_BOX_BATCH_OPEN} 个宝箱")

    if locked_item.quantity < normalized_quantity:
        raise InsufficientStockError(locked_item.template.name, normalized_quantity, locked_item.quantity)

    validate_inventory_item_group(locked_item, normalized_quantity, binding_mode)
    setattr(locked_item, "_use_binding_mode", binding_mode)
    setattr(locked_item, "_selected_guest_template_key", guest_template_key)
    setattr(locked_item, "_required_item_pool_consumption", required_item_pool_consumption)
    setattr(
        locked_item,
        "_use_source_is_bound",
        binding_mode == "bound" if binding_mode is not None else locked_item.bound_quantity > 0,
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
            requested_resources = _normalize_resource_reward_mapping(
                _require_effect_payload_dict(locked_item),
                field_name="effect_payload",
            )
            if not requested_resources:
                raise ItemNotConfiguredError()
            credited_resources, overflow_resources = preview_resource_grant(
                locked_item.manor,
                requested_resources,
            )
            if overflow_resources:
                confirmation_snapshot = _build_resource_overflow_confirmation_snapshot(
                    locked_item,
                    requested_resources,
                    credited_resources,
                    overflow_resources,
                )
                if resource_overflow_confirmation != confirmation_snapshot:
                    raise ItemResourceOverflowConfirmationRequired(
                        template.name,
                        requested_resources,
                        credited_resources,
                        overflow_resources,
                        confirmation_snapshot,
                        message=_build_resource_overflow_confirmation_message(
                            item_name=template.name,
                            requested=requested_resources,
                            credited=credited_resources,
                            overflow=overflow_resources,
                        ),
                    )
        if template.effect_type == ItemTemplate.EffectType.LOOT_BOX:
            effect_summary = _apply_loot_box_batch(locked_item, quantity=normalized_quantity)
        else:
            effect_summary = handler(locked_item)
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
