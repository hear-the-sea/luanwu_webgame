"""Payload normalization, validation, and use-context primitives for warehouse items."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, List

from core.exceptions import ItemNotConfiguredError
from gameplay.models import InventoryItem, ResourceType

if TYPE_CHECKING:
    from gameplay.models import Manor

RESOURCE_LABELS = dict(ResourceType.choices)


@dataclass(frozen=True)
class ItemUseContext:
    """Explicit immutable context passed through item-usage handlers (no ORM setattr side channels)."""

    source_is_bound: bool
    binding_mode: str | None = None
    target_manor: Manor | None = None
    selected_guest_template_key: str | None = None
    selected_wish_option: str | None = None
    selected_exchange_option: str | None = None
    required_item_pool_consumption: dict[str, int] | None = None


def require_effect_payload_dict(item: InventoryItem) -> dict[str, Any]:
    payload = item.template.effect_payload
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise ItemNotConfiguredError("effect_payload 配置异常")
    return payload


def normalize_non_empty_string(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return raw.strip()


def normalize_positive_config_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ItemNotConfiguredError(f"{field_name} 配置异常") from exc
    if value <= 0:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return value


def normalize_non_negative_config_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ItemNotConfiguredError(f"{field_name} 配置异常") from exc
    if value < 0:
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    return value


def normalize_non_empty_string_list(raw: Any, *, field_name: str) -> list[str]:
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    normalized: list[str] = []
    for entry in raw:
        normalized.append(normalize_non_empty_string(entry, field_name=field_name))
    return normalized


def normalize_weighted_item_choices(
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
                "item_key": normalize_non_empty_string(entry.get("item_key"), field_name=field_name),
                "weight": normalize_positive_config_int(entry.get("weight"), field_name=field_name),
            }
        )
        if allow_quantity and "quantity" in entry:
            quantity = entry["quantity"]
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ItemNotConfiguredError(f"{field_name} 配置异常")
            normalized[-1]["quantity"] = quantity
    return normalized


def normalize_optional_tool_action(payload: dict[str, Any]) -> str | None:
    action = payload.get("action")
    if action is None:
        return None
    return normalize_non_empty_string(action, field_name="action")


def normalize_resource_reward_mapping(raw: Any, *, field_name: str) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")
    normalized: dict[str, int] = {}
    for resource_key, raw_amount in raw.items():
        normalized_key = normalize_non_empty_string(resource_key, field_name=field_name)
        normalized[normalized_key] = normalize_non_negative_config_int(raw_amount, field_name=field_name)
    return normalized


def normalize_item_reward_entries(raw: Any, *, field_name: str) -> list[dict[str, int | str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    normalized: list[dict[str, int | str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        item_key = normalize_non_empty_string(entry.get("item_key"), field_name=field_name)
        min_quantity = normalize_non_negative_config_int(entry.get("min_quantity", 1), field_name=field_name)
        max_quantity = normalize_non_negative_config_int(entry.get("max_quantity", min_quantity), field_name=field_name)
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


def normalize_granted_resource_mapping(raw: Any, *, contract_name: str) -> dict[str, int]:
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


def collect_weighted_template_choices(choices: list) -> tuple[list[str], list[int]]:
    template_keys: List[str] = []
    weights: List[int] = []
    for entry in choices:
        if not isinstance(entry, dict):
            # Payload is developer-controlled; misconfig should not silently change behavior.
            raise ItemNotConfiguredError("门客召唤卡 choices 配置异常")
        template_key = normalize_non_empty_string(entry.get("template_key"), field_name="choices")
        weight = normalize_positive_config_int(entry.get("weight"), field_name="choices")
        template_keys.append(template_key)
        weights.append(weight)
    return template_keys, weights


def normalize_required_item_pool_config(payload: dict[str, Any]) -> tuple[int, list[str]] | None:
    pool = payload.get("required_item_pool")
    if pool is None:
        return None
    if not isinstance(pool, dict):
        raise ItemNotConfiguredError("required_item_pool 配置异常")
    total_quantity = normalize_positive_config_int(pool.get("total_quantity"), field_name="required_item_pool")
    raw_keys = normalize_non_empty_string_list(pool.get("item_keys"), field_name="required_item_pool")
    item_keys = list(dict.fromkeys(raw_keys))
    if not item_keys or len(item_keys) != len(raw_keys):
        raise ItemNotConfiguredError("required_item_pool 配置异常")
    return total_quantity, item_keys


def normalize_probability(value: Any, *, field_name: str) -> float:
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


def normalize_random_item_groups(raw: Any, *, field_name: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ItemNotConfiguredError(f"{field_name} 配置异常")

    normalized: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict) or "chance" not in entry:
            raise ItemNotConfiguredError(f"{field_name} 配置异常")
        try:
            chance = normalize_probability(entry.get("chance"), field_name=field_name)
            min_quantity = normalize_non_negative_config_int(
                entry.get("min_quantity", 1),
                field_name=field_name,
            )
            max_quantity = normalize_non_negative_config_int(
                entry.get("max_quantity", min_quantity),
                field_name=field_name,
            )
            choices = normalize_weighted_item_choices(entry.get("choices"), field_name=field_name, allow_quantity=True)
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


def format_resource_parts(resources: dict[str, int]) -> list[str]:
    return [f"{RESOURCE_LABELS.get(key, '未知资源')}+{value}" for key, value in resources.items()]


def format_resource_grant_message(credited: dict[str, int], overflow: dict[str, int]) -> str:
    credited_text = "、".join(format_resource_parts(credited)) if credited else "无"
    message = f"实际获得：{credited_text}"
    if overflow:
        message += f"；因容量上限未获得：{'、'.join(format_resource_parts(overflow))}"
    return message


def build_resource_overflow_confirmation_message(
    *,
    item_name: str,
    requested: dict[str, int],
    credited: dict[str, int],
    overflow: dict[str, int],
    quantity: int = 1,
) -> str:
    requested_text = "、".join(format_resource_parts(requested))
    credited_text = "、".join(format_resource_parts(credited)) if credited else "无"
    overflow_text = "、".join(format_resource_parts(overflow))
    if quantity > 1:
        return (
            f"使用 {quantity} 个「{item_name}」共包含：{requested_text}。"
            f"当前可实际获得：{credited_text}；因容量上限将无法获得：{overflow_text}。"
            f"道具仍会消耗{quantity}个，是否继续使用？"
        )
    return (
        f"「{item_name}」包含：{requested_text}。"
        f"当前可实际获得：{credited_text}；因容量上限将无法获得：{overflow_text}。"
        "道具仍会消耗1个，是否继续使用？"
    )


def build_resource_overflow_confirmation_snapshot(
    item: InventoryItem,
    requested: dict[str, int],
    credited: dict[str, int],
    overflow: dict[str, int],
    *,
    binding_mode: str | None = None,
    quantity: int = 1,
) -> dict[str, object]:
    return {
        "item_id": item.pk,
        "manor_id": item.manor_id,
        "item_quantity": item.quantity,
        "use_quantity": quantity,
        "source_binding_mode": binding_mode,
        "requested_resources": requested,
        "credited_resources": credited,
        "overflow_resources": overflow,
    }
