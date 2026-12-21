"""
冶炼坊服务模块

提供金属冶炼与药品制作相关功能。
"""

from __future__ import annotations

import logging
from datetime import timedelta
from functools import lru_cache
from typing import Any, Dict, List

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.exceptions import InsufficientResourceError, ProductionStartError
from core.utils.db_locks import self_lock_targets
from core.utils.yaml_loader import load_yaml_data

from ...constants import BuildingKeys
from ...models import ItemTemplate, Manor, SmeltingProduction
from ..utils.notifications import notify_user
from .basic_production import PRODUCTION_MESSAGE_BEST_EFFORT_EXCEPTIONS as SMITHY_MESSAGE_BEST_EFFORT_EXCEPTIONS
from .basic_production import (
    calculate_building_speed_bonus,
    calculate_scaled_production_duration,
    calculate_tech_max_quantity,
    finalize_basic_production,
    get_active_basic_productions,
    get_item_name_map,
    normalize_production_item_key,
    normalize_production_non_empty_string,
    normalize_production_positive_int,
    refresh_basic_productions,
    schedule_production_completion,
)
from .production_cancel import cancel_active_production
from .production_queue import get_production_queue_capacity

logger = logging.getLogger(__name__)

# 制作配置（向后兼容沿用 METAL_CONFIG 名称）
DEFAULT_SMITHY_PRODUCTION_CONFIG: Dict[str, Dict[str, Any]] = {}


def _normalize_smithy_entry(raw_item: object, *, contract_name: str) -> Dict[str, Any]:
    if not isinstance(raw_item, dict):
        raise AssertionError(f"invalid {contract_name}: {raw_item!r}")
    normalized: Dict[str, Any] = {
        "cost_type": normalize_production_non_empty_string(
            raw_item.get("cost_type"), domain="smithy", field_name="cost_type"
        ),
        "cost_amount": normalize_production_positive_int(
            raw_item.get("cost_amount"), domain="smithy", field_name="cost_amount"
        ),
        "base_duration": normalize_production_positive_int(
            raw_item.get("base_duration"), domain="smithy", field_name="base_duration"
        ),
        "category": normalize_production_non_empty_string(
            raw_item.get("category"), domain="smithy", field_name="category"
        ),
    }
    if raw_item.get("required_smelting") is not None:
        normalized["required_smelting"] = normalize_production_positive_int(
            raw_item.get("required_smelting"), domain="smithy", field_name="required_smelting"
        )
    if raw_item.get("required_smithy") is not None:
        normalized["required_smithy"] = normalize_production_positive_int(
            raw_item.get("required_smithy"), domain="smithy", field_name="required_smithy"
        )
    return normalized


def _normalize_smithy_production_config(raw: Any) -> Dict[str, Dict[str, Any]]:
    root = raw
    if isinstance(raw, dict) and "production" in raw:
        root = raw.get("production")
    if not isinstance(root, dict):
        raise AssertionError(f"invalid smithy production config root: {raw!r}")

    config: Dict[str, Dict[str, Any]] = {}
    for raw_key, raw_item in root.items():
        item_key = normalize_production_item_key(raw_key, domain="smithy")
        config[item_key] = _normalize_smithy_entry(raw_item, contract_name="smithy production item payload")
    return config


@lru_cache(maxsize=1)
def load_smithy_production_config() -> Dict[str, Dict[str, Any]]:
    path = settings.BASE_DIR / "data" / "smithy_production.yaml"
    raw = load_yaml_data(
        path,
        logger=logger,
        context="smithy production config",
        default={"production": DEFAULT_SMITHY_PRODUCTION_CONFIG},
    )
    return _normalize_smithy_production_config(raw)


def clear_smithy_production_cache() -> None:
    global METAL_CONFIG
    load_smithy_production_config.cache_clear()
    METAL_CONFIG = load_smithy_production_config()


METAL_CONFIG: Dict[str, Dict[str, Any]] = load_smithy_production_config()


def _get_unlock_requirement(config: Dict[str, Any], smelting_level: int, smithy_level: int) -> tuple[bool, int, str]:
    """返回解锁状态、需求等级、需求类型标签。"""
    required_smithy_raw = config.get("required_smithy")
    required_smithy = required_smithy_raw if isinstance(required_smithy_raw, int) else None
    if required_smithy is not None and required_smithy > 0:
        return smithy_level >= required_smithy, required_smithy, "冶炼坊"

    required_smelting_raw = config.get("required_smelting")
    required_smelting = required_smelting_raw if isinstance(required_smelting_raw, int) else None
    if required_smelting is not None and required_smelting > 0:
        return smelting_level >= required_smelting, required_smelting, "冶炼技"

    return True, 0, ""


def get_smithy_speed_bonus(manor: Manor, *, guild_tech_level: int | None = None) -> float:
    """获取冶炼坊速度加成（10级满级提升50%，每级5%）。"""
    return calculate_building_speed_bonus(
        manor,
        building_key=BuildingKeys.SMITHY,
        guild_tech_key="sheep_metallurgy",
        guild_tech_level=guild_tech_level,
    )


def get_smelting_queue_capacity(manor: Manor) -> int:
    """获取冶炼坊当前可同时进行的制作队列数。"""
    return get_production_queue_capacity(manor, BuildingKeys.SMITHY)


def get_max_smelting_quantity(manor: Manor, *, guild_tech_level: int | None = None) -> int:
    """获取单次冶炼金属的最大数量（冶炼技每级+100个，最少1个）。"""
    return calculate_tech_max_quantity(
        manor,
        player_tech_key="smelting",
        guild_tech_key="sheep_metallurgy",
        per_level_quantity=100,
        guild_tech_level=guild_tech_level,
    )


def get_max_smithy_medicine_quantity(manor: Manor, *, guild_tech_level: int | None = None) -> int:
    """获取单次药品制作的最大数量（按冶炼坊等级解锁与计算上限）。"""
    from ..technology import apply_guild_production_quantity_bonus, get_guild_production_technology_level

    smithy_level = manor.get_building_level(BuildingKeys.SMITHY)
    if guild_tech_level is None:
        guild_tech_level = get_guild_production_technology_level(manor, "sheep_metallurgy")
    base_quantity = max(1, smithy_level * 100)
    return apply_guild_production_quantity_bonus(base_quantity, guild_tech_level)


def _get_max_quantity_for_config(
    manor: Manor,
    config: Dict[str, Any],
    *,
    guild_tech_level: int | None = None,
) -> int:
    if config.get("category") == "medicine":
        return get_max_smithy_medicine_quantity(manor, guild_tech_level=guild_tech_level)
    return get_max_smelting_quantity(manor, guild_tech_level=guild_tech_level)


def _get_quantity_limit_label(config: Dict[str, Any]) -> str:
    return "冶炼坊等级" if config.get("category") == "medicine" else "冶炼技等级"


def calculate_smelting_duration(
    base_duration: int,
    manor: Manor,
    *,
    guild_tech_level: int | None = None,
) -> int:
    """计算实际冶炼时间（秒）。"""
    return calculate_scaled_production_duration(
        base_duration,
        get_smithy_speed_bonus(manor, guild_tech_level=guild_tech_level),
    )


def has_active_smelting_production(manor: Manor) -> bool:
    """检查是否有正在进行的冶炼坊制作。"""
    return manor.smelting_productions.filter(status=SmeltingProduction.Status.PRODUCING).exists()


def get_metal_options(manor: Manor, *, guild_tech_level: int | None = None) -> List[Dict[str, Any]]:
    """获取冶炼坊制作选项列表。"""
    from ..inventory.core import get_item_quantity
    from ..technology import (
        apply_guild_production_cost_discount,
        get_guild_production_technology_level,
        get_player_technology_level,
    )

    smelting_level = get_player_technology_level(manor, "smelting")
    if guild_tech_level is None:
        guild_tech_level = get_guild_production_technology_level(manor, "sheep_metallurgy")
    smithy_level = manor.get_building_level(BuildingKeys.SMITHY)
    active_productions = get_active_smelting_productions(manor)
    is_producing = bool(active_productions)
    queue_full = len(active_productions) >= get_smelting_queue_capacity(manor)

    normalized_configs = {
        metal_key: _normalize_smithy_entry(
            raw_config,
            contract_name=f"smithy runtime production config {metal_key}",
        )
        for metal_key, raw_config in METAL_CONFIG.items()
    }
    cost_types = {cfg["cost_type"] for cfg in normalized_configs.values()}
    name_keys = set(METAL_CONFIG.keys()) | {key for key in cost_types if key and key != "silver"}
    item_templates = {
        template.key: template
        for template in ItemTemplate.objects.filter(key__in=name_keys).only("key", "name", "image")
    }
    item_name_map = {key: template.name for key, template in item_templates.items()}

    options = []
    for metal_key, config in normalized_configs.items():
        actual_duration = calculate_smelting_duration(config["base_duration"], manor, guild_tech_level=guild_tech_level)
        is_unlocked, required_level, required_type_label = _get_unlock_requirement(config, smelting_level, smithy_level)
        max_quantity = _get_max_quantity_for_config(manor, config, guild_tech_level=guild_tech_level)
        cost_type = config["cost_type"]
        cost_amount = config["cost_amount"]
        category = config["category"]
        metal_name = item_name_map.get(metal_key, "未知物品")
        item_template = item_templates.get(metal_key)
        image_url = item_template.image.url if item_template and item_template.image else ""
        cost_type_name = "银两" if cost_type == "silver" else item_name_map.get(cost_type, "未知材料")

        current_amount = manor.silver if cost_type == "silver" else get_item_quantity(manor, cost_type)
        effective_cost_amount = apply_guild_production_cost_discount(cost_amount, guild_tech_level)

        options.append(
            {
                "key": metal_key,
                "name": metal_name,
                "image_url": image_url,
                "cost_type": cost_type,
                "cost_type_name": cost_type_name,
                "cost_amount": cost_amount,
                "effective_cost_amount": effective_cost_amount,
                "category": category,
                "category_label": "药品" if category == "medicine" else "金属",
                "base_duration": config["base_duration"],
                "actual_duration": actual_duration,
                "can_afford": current_amount >= effective_cost_amount,
                "cost_discount_percent": min(15, guild_tech_level * 5),
                "current_amount": current_amount,
                "required_level": required_level,
                "required_type_label": required_type_label,
                "is_unlocked": is_unlocked,
                "max_quantity": max_quantity,
                "is_producing": is_producing,
                "is_queue_full": queue_full,
            }
        )
    return options


def start_smelting_production(manor: Manor, metal_key: str, quantity: int = 1) -> SmeltingProduction:
    """开始冶炼坊制作。"""
    if metal_key not in METAL_CONFIG:
        raise ProductionStartError("无效的制作类型")

    config = _normalize_smithy_entry(
        METAL_CONFIG[metal_key],
        contract_name=f"smithy runtime production config {metal_key}",
    )

    from ..technology import (
        apply_guild_production_cost_discount,
        get_guild_production_technology_level,
        get_player_technology_level,
    )

    smelting_level = get_player_technology_level(manor, "smelting")
    guild_tech_level = get_guild_production_technology_level(manor, "sheep_metallurgy")
    smithy_level = manor.get_building_level(BuildingKeys.SMITHY)
    is_unlocked, required_level, required_type_label = _get_unlock_requirement(config, smelting_level, smithy_level)
    if not is_unlocked:
        metal_name_for_level = get_item_name_map({metal_key}).get(metal_key, "未知物品")
        raise ProductionStartError(f"需要{required_type_label}{required_level}级才能制作{metal_name_for_level}")

    max_quantity = _get_max_quantity_for_config(manor, config, guild_tech_level=guild_tech_level)
    if quantity < 1:
        raise ProductionStartError("制作数量至少为1")
    if quantity > max_quantity:
        limit_label = _get_quantity_limit_label(config)
        raise ProductionStartError(f"受当前{limit_label}与帮会科技加成限制，单次最多制作{max_quantity}个")

    cost_type = config["cost_type"]
    cost_amount = config["cost_amount"]
    total_cost = apply_guild_production_cost_discount(cost_amount * quantity, guild_tech_level)

    item_name_map = get_item_name_map({metal_key, cost_type} - {"silver"})
    metal_name = item_name_map.get(metal_key, "未知物品")
    cost_name = "银两" if cost_type == "silver" else item_name_map.get(cost_type, "未知材料")

    with transaction.atomic():
        from ...models import InventoryItem, ResourceEvent
        from ..inventory.core import consume_inventory_item_locked
        from ..resources import spend_resources_locked

        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        queue_capacity = get_smelting_queue_capacity(locked_manor)
        active_queue_count = locked_manor.smelting_productions.filter(
            status=SmeltingProduction.Status.PRODUCING
        ).count()
        if active_queue_count >= queue_capacity:
            raise ProductionStartError(f"冶炼坊制作队列已满，当前最多同时制作{queue_capacity}项")

        output_is_bound = False
        if cost_type == "silver":
            try:
                spend_resources_locked(
                    locked_manor,
                    {"silver": total_cost},
                    note=f"制作{metal_name}×{quantity}",
                    reason=ResourceEvent.Reason.UPGRADE_COST,
                )
            except InsufficientResourceError as exc:
                raise InsufficientResourceError(
                    "silver",
                    total_cost,
                    int(locked_manor.silver),
                    message=f"{cost_name}不足，需要 {total_cost:,} {cost_name}（当前拥有 {int(locked_manor.silver):,}）",
                ) from exc
        else:
            item = (
                InventoryItem.objects.select_for_update(of=self_lock_targets())
                .select_related("template", "manor")
                .filter(
                    manor=locked_manor,
                    template__key=cost_type,
                    storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                )
                .first()
            )
            if not item or item.quantity < total_cost:
                have = int(item.quantity) if item else 0
                raise ProductionStartError(f"{cost_name}不足，需要 {total_cost} 个（当前拥有 {have} 个）")
            output_is_bound = bool(consume_inventory_item_locked(item, total_cost))

        unit_duration = calculate_smelting_duration(
            config["base_duration"], locked_manor, guild_tech_level=guild_tech_level
        )
        actual_duration = unit_duration * quantity

        production = SmeltingProduction.objects.create(
            manor=locked_manor,
            metal_key=metal_key,
            metal_name=metal_name,
            quantity=quantity,
            cost_type=cost_type,
            cost_amount=total_cost,
            output_is_bound=output_is_bound,
            base_duration=config["base_duration"],
            actual_duration=actual_duration,
            complete_at=timezone.now() + timedelta(seconds=actual_duration),
        )
        _schedule_smelting_completion(production, actual_duration)

    return production


def cancel_smelting_production(manor: Manor, production_id: int) -> SmeltingProduction:
    """取消仍在进行的冶炼坊制作，按 80%（向下取整）退还已消耗的银两或材料。"""
    return cancel_active_production(
        production_model=SmeltingProduction,
        manor=manor,
        production_id=production_id,
        active_status=SmeltingProduction.Status.PRODUCING,
        cancelled_status=SmeltingProduction.Status.CANCELLED,
    )


def _schedule_smelting_completion(production: SmeltingProduction, eta_seconds: int) -> None:
    """调度制作完成任务。"""
    schedule_production_completion(
        production,
        eta_seconds,
        task_name="complete_smelting_production",
        logger=logger,
    )


def _grant_smelting_output_locked(locked_manor: Manor, locked_production: SmeltingProduction) -> None:
    from ..inventory.core import add_item_to_inventory_locked

    add_item_to_inventory_locked(
        locked_manor,
        locked_production.metal_key,
        locked_production.quantity,
        is_bound=locked_production.output_is_bound,
    )


def finalize_smelting_production(production: SmeltingProduction, send_notification: bool = False) -> bool:
    """完成冶炼坊制作，将物品添加到玩家仓库。"""
    return finalize_basic_production(
        production,
        model_cls=SmeltingProduction,
        item_key_attr="metal_key",
        item_name_attr="metal_name",
        grant_output_locked=_grant_smelting_output_locked,
        action_verb="制作",
        log_prefix="smelting production",
        send_notification=send_notification,
        notify_user_fn=notify_user,
        logger=logger,
    )


def refresh_smelting_productions(manor: Manor) -> int:
    """刷新冶炼坊制作状态，完成所有到期制作。"""
    return refresh_basic_productions(
        manor,
        related_attr="smelting_productions",
        model_cls=SmeltingProduction,
        finalize_fn=finalize_smelting_production,
    )


def get_active_smelting_productions(manor: Manor) -> List[SmeltingProduction]:
    """获取正在进行的制作列表。"""
    return get_active_basic_productions(
        manor,
        related_attr="smelting_productions",
        model_cls=SmeltingProduction,
    )


__all__ = [
    "DEFAULT_SMITHY_PRODUCTION_CONFIG",
    "METAL_CONFIG",
    "SMITHY_MESSAGE_BEST_EFFORT_EXCEPTIONS",
    "calculate_smelting_duration",
    "cancel_smelting_production",
    "clear_smithy_production_cache",
    "finalize_smelting_production",
    "get_active_smelting_productions",
    "get_max_smelting_quantity",
    "get_max_smithy_medicine_quantity",
    "get_metal_options",
    "get_smelting_queue_capacity",
    "get_smithy_speed_bonus",
    "has_active_smelting_production",
    "load_smithy_production_config",
    "refresh_smelting_productions",
    "start_smelting_production",
]
