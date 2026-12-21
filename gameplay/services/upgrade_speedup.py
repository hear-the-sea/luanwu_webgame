"""建筑与科技升级加速卡服务。

规则：
- 单张建筑科技加速卡减少 1 小时（3600 秒）剩余升级时间；
- 建筑与科技升级共用同一庄园的每日使用上限（每日最多 8 张，按服务器自然日重置）；
- 若目标升级已到达完成时间，免费为其结算且不扣卡、不占今日次数；
- 若单次提交张数超过完成所需上限，自动按 ceil(剩余秒数 / 3600) 截断，避免多扣加速卡。
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.exceptions import GameError
from core.utils import safe_int
from core.utils.db_locks import self_lock_targets
from gameplay.models import Building, Manor, PlayerTechnology, UpgradeSpeedupDailyUsage
from gameplay.services.inventory.core import consume_inventory_item_for_manor_locked, get_item_quantity
from gameplay.services.manor.core import (
    _apply_building_upgrade_result_locked,
    schedule_building_completion,
    send_building_upgrade_completion_notification,
)
from gameplay.services.technology import calculate_upgrade_cost, get_technology_template, schedule_technology_completion
from gameplay.services.technology_helpers import resolve_technology_name, send_technology_completion_notification
from gameplay.services.technology_runtime import _apply_technology_upgrade_result_locked
from gameplay.services.utils.cache import invalidate_home_stats_cache
from gameplay.services.utils.notifications import notify_user
from gameplay.utils.datetime_format import format_local_eta

logger = logging.getLogger(__name__)

UPGRADE_SPEEDUP_CARD_KEY = "upgrade_speedup_card"
UPGRADE_SPEEDUP_SECONDS_PER_CARD = 3600
UPGRADE_SPEEDUP_DAILY_LIMIT = 8
UPGRADE_SPEEDUP_SHOP_PRICE = 150_000


def _normalize_requested_quantity(quantity: Any) -> int:
    if isinstance(quantity, (bool, float)):
        raise GameError("加速卡使用数量必须为正整数")
    parsed = safe_int(quantity, default=0)
    if parsed <= 0:
        raise GameError("加速卡使用数量必须为正整数")
    return parsed


def get_default_upgrade_speedup_state() -> dict[str, int]:
    """返回无升级任务时无需查库的加速卡默认展示态。"""
    return {
        "card_count": 0,
        "daily_limit": UPGRADE_SPEEDUP_DAILY_LIMIT,
        "daily_used": 0,
        "daily_remaining": UPGRADE_SPEEDUP_DAILY_LIMIT,
        "seconds_per_card": UPGRADE_SPEEDUP_SECONDS_PER_CARD,
        "shop_price": UPGRADE_SPEEDUP_SHOP_PRICE,
    }


def get_upgrade_speedup_daily_used(manor: Manor, *, now: datetime | None = None) -> int:
    """查询庄园当日已使用的建筑/科技加速卡张数。"""
    manor_id = getattr(manor, "pk", None)
    if not manor_id:
        return 0
    usage_date = timezone.localdate(now or timezone.now())
    used = (
        UpgradeSpeedupDailyUsage.objects.filter(manor_id=manor_id, usage_date=usage_date)
        .values_list("used_quantity", flat=True)
        .first()
    )
    return max(0, int(used or 0))


def get_upgrade_speedup_state(manor: Manor, *, now: datetime | None = None) -> dict[str, int]:
    """返回首页、建筑页、科技页通用的加速卡持有与当日额度状态。"""
    if not getattr(manor, "pk", None):
        return get_default_upgrade_speedup_state()
    card_count = max(0, int(get_item_quantity(manor, UPGRADE_SPEEDUP_CARD_KEY)))
    daily_used = get_upgrade_speedup_daily_used(manor, now=now)
    daily_remaining = max(0, UPGRADE_SPEEDUP_DAILY_LIMIT - daily_used)
    return {
        "card_count": card_count,
        "daily_limit": UPGRADE_SPEEDUP_DAILY_LIMIT,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "seconds_per_card": UPGRADE_SPEEDUP_SECONDS_PER_CARD,
        "shop_price": UPGRADE_SPEEDUP_SHOP_PRICE,
    }


def _consume_speedup_cards_locked(
    locked_manor: Manor,
    *,
    remaining_seconds: int,
    requested_quantity: int,
    free_only: bool = False,
    current_time: datetime,
) -> tuple[int, int, int]:
    """在已持有 Manor 行锁的事务中校验每日上限、扣卡并累计当日使用量。

    Returns:
        (effective_quantity, daily_used_after, daily_remaining_after)
    """
    usage_date = timezone.localdate(current_time)
    usage_row = (
        UpgradeSpeedupDailyUsage.objects.select_for_update().filter(manor=locked_manor, usage_date=usage_date).first()
    )
    used_today = int(usage_row.used_quantity) if usage_row is not None else 0
    daily_remaining = max(0, UPGRADE_SPEEDUP_DAILY_LIMIT - used_today)

    if remaining_seconds <= 0:
        return 0, used_today, daily_remaining

    if free_only:
        raise GameError(
            f"当前升级尚未到达完成时间（约剩 {remaining_seconds} 秒），请稍后刷新页面（未消耗建筑科技加速卡）"
        )

    if daily_remaining <= 0:
        raise GameError(f"今日建筑科技加速卡已达使用上限（每日限用 {UPGRADE_SPEEDUP_DAILY_LIMIT} 张），请明日再来")

    max_needed = max(1, math.ceil(remaining_seconds / UPGRADE_SPEEDUP_SECONDS_PER_CARD))
    effective_quantity = min(requested_quantity, max_needed)

    if effective_quantity > daily_remaining:
        raise GameError(
            f"今日最多还可再使用 {daily_remaining} 张建筑科技加速卡（每日限用 {UPGRADE_SPEEDUP_DAILY_LIMIT} 张）"
        )

    consume_inventory_item_for_manor_locked(locked_manor, UPGRADE_SPEEDUP_CARD_KEY, effective_quantity)

    if usage_row is None:
        UpgradeSpeedupDailyUsage.objects.create(
            manor=locked_manor,
            usage_date=usage_date,
            used_quantity=effective_quantity,
        )
    else:
        UpgradeSpeedupDailyUsage.objects.filter(pk=usage_row.pk).update(
            used_quantity=F("used_quantity") + effective_quantity,
            updated_at=current_time,
        )

    daily_used_after = used_today + effective_quantity
    daily_remaining_after = max(0, UPGRADE_SPEEDUP_DAILY_LIMIT - daily_used_after)
    return effective_quantity, daily_used_after, daily_remaining_after


def _build_speedup_message(
    *,
    target_name: str,
    effective_qty: int,
    completed: bool,
    free_settlement: bool,
    new_level: int,
    new_complete_at: datetime | None,
    daily_remaining: int,
) -> str:
    if free_settlement:
        return f"{target_name} 已到完成时间，已免费为你升至 {new_level} 级（未消耗建筑科技加速卡）"
    if completed:
        return (
            f"{target_name} 已使用 {effective_qty} 张建筑科技加速卡并立即升至 {new_level} 级"
            f"（今日剩余可用 {daily_remaining}/{UPGRADE_SPEEDUP_DAILY_LIMIT} 张）"
        )
    eta = format_local_eta(new_complete_at)
    return (
        f"{target_name} 已使用 {effective_qty} 张建筑科技加速卡，减少 {effective_qty} 小时，"
        f"预计完成时间 {eta}（今日剩余可用 {daily_remaining}/{UPGRADE_SPEEDUP_DAILY_LIMIT} 张）"
    )


def speedup_building_upgrade(
    manor: Manor,
    building_id: int,
    *,
    quantity: int | str = 1,
    free_only: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """使用建筑科技加速卡缩短建筑升级时间，或直接完成升级。"""
    requested_quantity = 0 if free_only else _normalize_requested_quantity(quantity)
    current_time = now or timezone.now()
    completed = False
    free_settlement = False
    completed_building: Building | None = None
    target_name = ""
    new_level = 0
    new_complete_at: datetime | None = None

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        locked_building = (
            Building.objects.select_for_update(of=self_lock_targets())
            .select_related("building_type")
            .filter(pk=building_id, manor_id=locked_manor.pk)
            .first()
        )
        if locked_building is None or not locked_building.is_upgrading or locked_building.upgrade_complete_at is None:
            raise GameError("该建筑当前未在升级中，无法使用加速卡")

        target_name = str(locked_building.building_type.name)
        remaining_seconds = math.ceil((locked_building.upgrade_complete_at - current_time).total_seconds())
        effective_qty, daily_used, daily_remaining = _consume_speedup_cards_locked(
            locked_manor,
            remaining_seconds=remaining_seconds,
            requested_quantity=requested_quantity,
            free_only=free_only,
            current_time=current_time,
        )

        if effective_qty == 0:
            free_settlement = True
            completed = True
            _, new_level, _ = _apply_building_upgrade_result_locked(
                locked_manor,
                locked_building,
                completed_at=current_time,
            )
            completed_building = locked_building
        else:
            candidate_complete_at = locked_building.upgrade_complete_at - timedelta(
                seconds=effective_qty * UPGRADE_SPEEDUP_SECONDS_PER_CARD
            )
            if candidate_complete_at <= current_time:
                completed = True
                _, new_level, _ = _apply_building_upgrade_result_locked(
                    locked_manor,
                    locked_building,
                    completed_at=current_time,
                )
                completed_building = locked_building
            else:
                locked_building.upgrade_complete_at = candidate_complete_at
                locked_building.save(update_fields=["upgrade_complete_at"])
                new_complete_at = candidate_complete_at
                new_level = int(locked_building.level)
                new_remaining = max(1, math.ceil((candidate_complete_at - current_time).total_seconds()))
                schedule_building_completion(locked_building, new_remaining)

    if completed and completed_building is not None:
        send_building_upgrade_completion_notification(completed_building)

    message = _build_speedup_message(
        target_name=target_name,
        effective_qty=effective_qty,
        completed=completed,
        free_settlement=free_settlement,
        new_level=new_level,
        new_complete_at=new_complete_at,
        daily_remaining=daily_remaining,
    )

    return {
        "target_type": "building",
        "building_id": int(building_id),
        "target_name": target_name,
        "cards_consumed": effective_qty,
        "reduced_hours": effective_qty,
        "completed": completed,
        "free_settlement": free_settlement,
        "new_level": new_level,
        "upgrade_complete_at": new_complete_at,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "daily_limit": UPGRADE_SPEEDUP_DAILY_LIMIT,
        "message": message,
    }


def speedup_technology_upgrade(
    manor: Manor,
    tech_key: str,
    *,
    quantity: int | str = 1,
    free_only: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """使用建筑科技加速卡缩短科技升级时间，或直接完成升级。"""
    requested_quantity = 0 if free_only else _normalize_requested_quantity(quantity)
    current_time = now or timezone.now()
    template = get_technology_template(tech_key)
    target_name = resolve_technology_name(template, tech_key)

    completed = False
    free_settlement = False
    completed_tech: PlayerTechnology | None = None
    new_level = 0
    new_complete_at: datetime | None = None

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        locked_tech = (
            PlayerTechnology.objects.select_for_update().filter(manor_id=locked_manor.pk, tech_key=tech_key).first()
        )
        if locked_tech is None or not locked_tech.is_upgrading or locked_tech.upgrade_complete_at is None:
            raise GameError("该科技当前未在升级中，无法使用加速卡")

        remaining_seconds = math.ceil((locked_tech.upgrade_complete_at - current_time).total_seconds())
        effective_qty, daily_used, daily_remaining = _consume_speedup_cards_locked(
            locked_manor,
            remaining_seconds=remaining_seconds,
            requested_quantity=requested_quantity,
            free_only=free_only,
            current_time=current_time,
        )

        if effective_qty == 0:
            free_settlement = True
            completed = True
            silver_cost = calculate_upgrade_cost(locked_tech.tech_key, int(locked_tech.level))
            _apply_technology_upgrade_result_locked(
                locked_manor,
                locked_tech,
                silver_cost=silver_cost,
                transaction_module=transaction,
                invalidate_home_stats_cache_func=invalidate_home_stats_cache,
            )
            new_level = int(locked_tech.level)
            completed_tech = locked_tech
        else:
            candidate_complete_at = locked_tech.upgrade_complete_at - timedelta(
                seconds=effective_qty * UPGRADE_SPEEDUP_SECONDS_PER_CARD
            )
            if candidate_complete_at <= current_time:
                completed = True
                silver_cost = calculate_upgrade_cost(locked_tech.tech_key, int(locked_tech.level))
                _apply_technology_upgrade_result_locked(
                    locked_manor,
                    locked_tech,
                    silver_cost=silver_cost,
                    transaction_module=transaction,
                    invalidate_home_stats_cache_func=invalidate_home_stats_cache,
                )
                new_level = int(locked_tech.level)
                completed_tech = locked_tech
            else:
                locked_tech.upgrade_complete_at = candidate_complete_at
                locked_tech.save(update_fields=["upgrade_complete_at", "updated_at"])
                new_complete_at = candidate_complete_at
                new_level = int(locked_tech.level)
                new_remaining = max(1, math.ceil((candidate_complete_at - current_time).total_seconds()))
                schedule_technology_completion(locked_tech, new_remaining)

    if completed and completed_tech is not None:
        from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

        if not is_bot_manor_id(completed_tech.manor_id):
            send_technology_completion_notification(
                tech=completed_tech,
                tech_name=target_name,
                logger=logger,
                notify_user_func=notify_user,
            )

    message = _build_speedup_message(
        target_name=target_name,
        effective_qty=effective_qty,
        completed=completed,
        free_settlement=free_settlement,
        new_level=new_level,
        new_complete_at=new_complete_at,
        daily_remaining=daily_remaining,
    )

    return {
        "target_type": "technology",
        "tech_key": tech_key,
        "target_name": target_name,
        "cards_consumed": effective_qty,
        "reduced_hours": effective_qty,
        "completed": completed,
        "free_settlement": free_settlement,
        "new_level": new_level,
        "upgrade_complete_at": new_complete_at,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "daily_limit": UPGRADE_SPEEDUP_DAILY_LIMIT,
        "message": message,
    }


__all__ = [
    "UPGRADE_SPEEDUP_CARD_KEY",
    "UPGRADE_SPEEDUP_DAILY_LIMIT",
    "UPGRADE_SPEEDUP_SECONDS_PER_CARD",
    "UPGRADE_SPEEDUP_SHOP_PRICE",
    "get_default_upgrade_speedup_state",
    "get_upgrade_speedup_daily_used",
    "get_upgrade_speedup_state",
    "speedup_building_upgrade",
    "speedup_technology_upgrade",
]
