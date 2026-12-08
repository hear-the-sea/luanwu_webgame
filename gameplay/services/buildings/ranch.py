"""
畜牧场服务模块

提供家畜养殖相关功能。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Dict, List

from django.conf import settings

from core.utils.yaml_loader import load_yaml_data

from ...constants import BuildingKeys
from ...models import LivestockProduction, Manor
from ..utils.notifications import notify_user
from .basic_production import PRODUCTION_MESSAGE_BEST_EFFORT_EXCEPTIONS as RANCH_MESSAGE_BEST_EFFORT_EXCEPTIONS
from .basic_production import (
    GrainProductionSpec,
    calculate_building_speed_bonus,
    calculate_scaled_production_duration,
    calculate_tech_max_quantity,
    finalize_basic_production,
    get_active_basic_productions,
    get_grain_production_options,
    normalize_grain_production_config,
    refresh_basic_productions,
    schedule_production_completion,
    start_grain_production,
)
from .production_cancel import cancel_active_production
from .production_queue import get_production_queue_capacity

logger = logging.getLogger(__name__)

# 家畜配置：养殖术等级需求：1级鸡，3级鸭，5级鹅，7级猪，9级牛
DEFAULT_LIVESTOCK_CONFIG: Dict[str, Dict[str, Any]] = {}


def _grant_livestock_output_locked(locked_manor: Manor, locked_production: LivestockProduction) -> None:
    from ..inventory.core import add_item_to_inventory_locked

    add_item_to_inventory_locked(
        locked_manor,
        locked_production.livestock_key,
        locked_production.quantity,
    )


RANCH_SPEC = GrainProductionSpec(
    domain="ranch",
    building_key=BuildingKeys.RANCH,
    building_label="畜牧场",
    model_cls=LivestockProduction,
    related_attr="livestock_productions",
    item_key_attr="livestock_key",
    item_name_attr="livestock_name",
    required_tech_field="required_animal_husbandry",
    player_tech_key="animal_husbandry",
    player_tech_label="养殖术",
    guild_tech_key="sheep_breeding",
    per_level_quantity=50,
    unknown_item_name="未知家畜",
    invalid_item_error="无效的家畜类型",
    action_verb="养殖",
    quantity_unit="只",
    task_name="complete_livestock_production",
    log_prefix="livestock production",
    grant_output_locked=_grant_livestock_output_locked,
)


@lru_cache(maxsize=1)
def load_ranch_production_config() -> Dict[str, Dict[str, Any]]:
    path = settings.BASE_DIR / "data" / "ranch_production.yaml"
    raw = load_yaml_data(
        path,
        logger=logger,
        context="livestock_config config",
        default={"production": DEFAULT_LIVESTOCK_CONFIG},
    )
    return normalize_grain_production_config(
        raw,
        domain=RANCH_SPEC.domain,
        required_tech_field=RANCH_SPEC.required_tech_field,
    )


def clear_ranch_production_cache() -> None:
    global LIVESTOCK_CONFIG
    load_ranch_production_config.cache_clear()
    LIVESTOCK_CONFIG = load_ranch_production_config()


LIVESTOCK_CONFIG: Dict[str, Dict[str, Any]] = load_ranch_production_config()


def get_ranch_speed_bonus(manor: Manor, *, guild_tech_level: int | None = None) -> float:
    """获取畜牧场速度加成（10级满级提升50%，每级5%）。"""
    return calculate_building_speed_bonus(
        manor,
        building_key=RANCH_SPEC.building_key,
        guild_tech_key=RANCH_SPEC.guild_tech_key,
        guild_tech_level=guild_tech_level,
    )


def get_max_livestock_quantity(manor: Manor, *, guild_tech_level: int | None = None) -> int:
    """获取单次养殖家畜的最大数量（养殖术每级+50只，最少1只）。"""
    return calculate_tech_max_quantity(
        manor,
        player_tech_key=RANCH_SPEC.player_tech_key,
        guild_tech_key=RANCH_SPEC.guild_tech_key,
        per_level_quantity=RANCH_SPEC.per_level_quantity,
        guild_tech_level=guild_tech_level,
    )


def get_livestock_queue_capacity(manor: Manor) -> int:
    """获取畜牧场当前可同时进行的养殖队列数。"""
    return get_production_queue_capacity(manor, BuildingKeys.RANCH)


def calculate_livestock_duration(
    base_duration: int,
    manor: Manor,
    *,
    guild_tech_level: int | None = None,
) -> int:
    """计算实际养殖时间（秒）。"""
    return calculate_scaled_production_duration(
        base_duration,
        get_ranch_speed_bonus(manor, guild_tech_level=guild_tech_level),
    )


def has_active_livestock_production(manor: Manor) -> bool:
    """检查是否有正在进行的家畜养殖。"""
    return manor.livestock_productions.filter(status=LivestockProduction.Status.PRODUCING).exists()


def get_livestock_options(manor: Manor, *, guild_tech_level: int | None = None) -> List[Dict[str, Any]]:
    """获取家畜养殖选项列表。"""
    return get_grain_production_options(
        RANCH_SPEC,
        manor,
        config_map=LIVESTOCK_CONFIG,
        calculate_duration_fn=calculate_livestock_duration,
        guild_tech_level=guild_tech_level,
    )


def start_livestock_production(manor: Manor, livestock_key: str, quantity: int = 1) -> LivestockProduction:
    """开始养殖家畜。"""
    return start_grain_production(
        RANCH_SPEC,
        manor,
        livestock_key,
        quantity,
        config_map=LIVESTOCK_CONFIG,
        calculate_duration_fn=calculate_livestock_duration,
        schedule_completion_fn=_schedule_livestock_completion,
    )


def cancel_livestock_production(manor: Manor, production_id: int) -> LivestockProduction:
    """取消仍在进行的家畜养殖，已消耗的粮食不返还。"""
    return cancel_active_production(
        production_model=LivestockProduction,
        manor=manor,
        production_id=production_id,
        active_status=LivestockProduction.Status.PRODUCING,
        cancelled_status=LivestockProduction.Status.CANCELLED,
    )


def _schedule_livestock_completion(production: LivestockProduction, eta_seconds: int) -> None:
    """调度养殖完成任务。"""
    schedule_production_completion(
        production,
        eta_seconds,
        task_name=RANCH_SPEC.task_name,
        logger=logger,
    )


def finalize_livestock_production(production: LivestockProduction, send_notification: bool = False) -> bool:
    """完成家畜养殖，将家畜添加到玩家仓库。"""
    return finalize_basic_production(
        production,
        model_cls=LivestockProduction,
        item_key_attr=RANCH_SPEC.item_key_attr,
        item_name_attr=RANCH_SPEC.item_name_attr,
        grant_output_locked=RANCH_SPEC.grant_output_locked,
        action_verb=RANCH_SPEC.action_verb,
        log_prefix=RANCH_SPEC.log_prefix,
        send_notification=send_notification,
        notify_user_fn=notify_user,
        logger=logger,
    )


def refresh_livestock_productions(manor: Manor) -> int:
    """刷新家畜养殖状态，完成所有到期的养殖。"""
    return refresh_basic_productions(
        manor,
        related_attr=RANCH_SPEC.related_attr,
        model_cls=LivestockProduction,
        finalize_fn=finalize_livestock_production,
    )


def get_active_livestock_productions(manor: Manor) -> List[LivestockProduction]:
    """获取正在进行的养殖列表。"""
    return get_active_basic_productions(
        manor,
        related_attr=RANCH_SPEC.related_attr,
        model_cls=LivestockProduction,
    )


__all__ = [
    "DEFAULT_LIVESTOCK_CONFIG",
    "LIVESTOCK_CONFIG",
    "RANCH_MESSAGE_BEST_EFFORT_EXCEPTIONS",
    "calculate_livestock_duration",
    "cancel_livestock_production",
    "clear_ranch_production_cache",
    "finalize_livestock_production",
    "get_active_livestock_productions",
    "get_livestock_options",
    "get_livestock_queue_capacity",
    "get_max_livestock_quantity",
    "get_ranch_speed_bonus",
    "has_active_livestock_production",
    "load_ranch_production_config",
    "refresh_livestock_productions",
    "start_livestock_production",
]
