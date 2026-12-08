"""
马房服务模块

提供马匹生产相关功能。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Dict, List

from django.conf import settings

from core.utils.yaml_loader import load_yaml_data

from ...constants import BuildingKeys
from ...models import HorseProduction, Manor
from ..utils import notifications as _notifications
from .basic_production import PRODUCTION_MESSAGE_BEST_EFFORT_EXCEPTIONS as STABLE_MESSAGE_BEST_EFFORT_EXCEPTIONS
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

# 马匹配置
DEFAULT_HORSE_CONFIG: Dict[str, Dict[str, Any]] = {}


def _grant_horse_output_locked(locked_manor: Manor, locked_production: HorseProduction) -> None:
    from ..equipment_affixes import grant_item_with_equipment_affixes_locked

    grant_item_with_equipment_affixes_locked(
        locked_manor,
        locked_production.horse_key,
        locked_production.quantity,
    )


STABLE_SPEC = GrainProductionSpec(
    domain="stable",
    building_key=BuildingKeys.STABLE,
    building_label="马房",
    model_cls=HorseProduction,
    related_attr="horse_productions",
    item_key_attr="horse_key",
    item_name_attr="horse_name",
    required_tech_field="required_horsemanship",
    player_tech_key="horsemanship",
    player_tech_label="驯马术",
    guild_tech_key="sheep_horsemanship",
    per_level_quantity=100,
    unknown_item_name="未知马匹",
    invalid_item_error="无效的马匹类型",
    action_verb="生产",
    quantity_unit="匹",
    task_name="complete_horse_production",
    log_prefix="horse production",
    grant_output_locked=_grant_horse_output_locked,
)


@lru_cache(maxsize=1)
def load_stable_production_config() -> Dict[str, Dict[str, Any]]:
    path = settings.BASE_DIR / "data" / "stable_production.yaml"
    raw = load_yaml_data(
        path,
        logger=logger,
        context="horse_config config",
        default={"production": DEFAULT_HORSE_CONFIG},
    )
    return normalize_grain_production_config(
        raw,
        domain=STABLE_SPEC.domain,
        required_tech_field=STABLE_SPEC.required_tech_field,
    )


def clear_stable_production_cache() -> None:
    global HORSE_CONFIG
    load_stable_production_config.cache_clear()
    HORSE_CONFIG = load_stable_production_config()


HORSE_CONFIG: Dict[str, Dict[str, Any]] = load_stable_production_config()


def get_stable_speed_bonus(manor: Manor, *, guild_tech_level: int | None = None) -> float:
    """获取马房速度加成（10级满级提升50%，每级5%）。"""
    return calculate_building_speed_bonus(
        manor,
        building_key=STABLE_SPEC.building_key,
        guild_tech_key=STABLE_SPEC.guild_tech_key,
        guild_tech_level=guild_tech_level,
    )


def get_horse_queue_capacity(manor: Manor) -> int:
    """获取马房当前可同时进行的生产队列数。"""
    return get_production_queue_capacity(manor, BuildingKeys.STABLE)


def get_max_production_quantity(manor: Manor, *, guild_tech_level: int | None = None) -> int:
    """获取单次生产马匹的最大数量（驯马术每级+100匹，最少1匹）。"""
    return calculate_tech_max_quantity(
        manor,
        player_tech_key=STABLE_SPEC.player_tech_key,
        guild_tech_key=STABLE_SPEC.guild_tech_key,
        per_level_quantity=STABLE_SPEC.per_level_quantity,
        guild_tech_level=guild_tech_level,
    )


def calculate_production_duration(
    base_duration: int,
    manor: Manor,
    *,
    guild_tech_level: int | None = None,
) -> int:
    """计算实际生产时间（秒）。"""
    return calculate_scaled_production_duration(
        base_duration,
        get_stable_speed_bonus(manor, guild_tech_level=guild_tech_level),
    )


def has_active_production(manor: Manor) -> bool:
    """检查是否有正在进行的马匹生产。"""
    return manor.horse_productions.filter(status=HorseProduction.Status.PRODUCING).exists()


def get_horse_options(manor: Manor, *, guild_tech_level: int | None = None) -> List[Dict[str, Any]]:
    """获取马匹生产选项列表。"""
    return get_grain_production_options(
        STABLE_SPEC,
        manor,
        config_map=HORSE_CONFIG,
        calculate_duration_fn=calculate_production_duration,
        guild_tech_level=guild_tech_level,
    )


def start_horse_production(manor: Manor, horse_key: str, quantity: int = 1) -> HorseProduction:
    """开始生产马匹。"""
    return start_grain_production(
        STABLE_SPEC,
        manor,
        horse_key,
        quantity,
        config_map=HORSE_CONFIG,
        calculate_duration_fn=calculate_production_duration,
        schedule_completion_fn=_schedule_production_completion,
    )


def cancel_horse_production(manor: Manor, production_id: int) -> HorseProduction:
    """取消仍在进行的马匹生产，已消耗的粮食不返还。"""
    return cancel_active_production(
        production_model=HorseProduction,
        manor=manor,
        production_id=production_id,
        active_status=HorseProduction.Status.PRODUCING,
        cancelled_status=HorseProduction.Status.CANCELLED,
    )


def _schedule_production_completion(production: HorseProduction, eta_seconds: int) -> None:
    """调度生产完成任务。"""
    schedule_production_completion(
        production,
        eta_seconds,
        task_name=STABLE_SPEC.task_name,
        logger=logger,
    )


def finalize_horse_production(production: HorseProduction, send_notification: bool = False) -> bool:
    """完成马匹生产，将马匹添加到玩家仓库。"""
    return finalize_basic_production(
        production,
        model_cls=HorseProduction,
        item_key_attr=STABLE_SPEC.item_key_attr,
        item_name_attr=STABLE_SPEC.item_name_attr,
        grant_output_locked=STABLE_SPEC.grant_output_locked,
        action_verb=STABLE_SPEC.action_verb,
        log_prefix=STABLE_SPEC.log_prefix,
        send_notification=send_notification,
        notify_user_fn=_notifications.notify_user,
        logger=logger,
    )


def refresh_horse_productions(manor: Manor) -> int:
    """刷新马匹生产状态，完成所有到期的生产。"""
    return refresh_basic_productions(
        manor,
        related_attr=STABLE_SPEC.related_attr,
        model_cls=HorseProduction,
        finalize_fn=finalize_horse_production,
    )


def get_active_productions(manor: Manor) -> List[HorseProduction]:
    """获取正在进行的生产列表。"""
    return get_active_basic_productions(
        manor,
        related_attr=STABLE_SPEC.related_attr,
        model_cls=HorseProduction,
    )


__all__ = [
    "DEFAULT_HORSE_CONFIG",
    "HORSE_CONFIG",
    "STABLE_MESSAGE_BEST_EFFORT_EXCEPTIONS",
    "calculate_production_duration",
    "cancel_horse_production",
    "clear_stable_production_cache",
    "finalize_horse_production",
    "get_active_productions",
    "get_horse_options",
    "get_horse_queue_capacity",
    "get_max_production_quantity",
    "get_stable_speed_bonus",
    "has_active_production",
    "load_stable_production_config",
    "refresh_horse_productions",
    "start_horse_production",
]
