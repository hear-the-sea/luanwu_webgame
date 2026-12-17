"""集市与拍卖行统一的复合准入门槛（消费声望 + 账号注册时长）。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from core.config import TRADE
from core.exceptions import TradeValidationError
from gameplay.services.manor.prestige import get_spending_prestige

TRADE_MIN_ACCOUNT_AGE_DAYS = TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS


@dataclass(frozen=True)
class TradeAccessStatus:
    """玩家交易准入状态。"""

    allowed: bool
    spending_prestige: int
    min_prestige: int
    account_age_seconds: int
    min_account_age_seconds: int
    account_age_remaining_seconds: int
    reason: str = ""


def format_account_age_remaining(seconds: int) -> str:
    """将剩余账龄秒数格式化为玩家友好的中文时长。"""
    normalized = max(0, int(seconds))
    if normalized <= 0:
        return "0分钟"
    total_minutes = math.ceil(normalized / 60)
    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)
    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}天")
    if hours > 0:
        parts.append(f"{hours}小时")
    if (days == 0 or hours == 0) and minutes > 0:
        parts.append(f"{minutes}分钟")
    return "".join(parts) or "1分钟"


def _resolve_user_date_joined(manor: Any) -> datetime | None:
    user = getattr(manor, "user", None)
    date_joined = getattr(user, "date_joined", None) if user is not None else None
    if isinstance(date_joined, datetime):
        return date_joined
    return None


def _align_datetime_awareness(dt: datetime, reference: datetime) -> datetime:
    if timezone.is_aware(reference) and timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    if timezone.is_naive(reference) and timezone.is_aware(dt):
        return timezone.make_naive(dt, timezone.get_current_timezone())
    return dt


def evaluate_trade_access(
    manor: Any,
    *,
    min_prestige: int,
    scene_label: str,
    min_account_age_days: int | None = None,
    now: datetime | None = None,
) -> TradeAccessStatus:
    """统一评估消费声望与账号注册时长门槛。"""
    required_prestige = max(0, int(min_prestige))
    required_days = (
        max(0, int(TRADE_MIN_ACCOUNT_AGE_DAYS)) if min_account_age_days is None else max(0, int(min_account_age_days))
    )
    required_age_seconds = required_days * 86400

    spending_prestige = get_spending_prestige(manor)
    current_time = now or timezone.now()
    date_joined = _resolve_user_date_joined(manor)

    if required_age_seconds <= 0:
        age_seconds = 0
        age_remaining = 0
    elif date_joined is None:
        age_seconds = 0
        age_remaining = required_age_seconds
    else:
        normalized_joined = _align_datetime_awareness(date_joined, current_time)
        age_seconds = max(0, int((current_time - normalized_joined).total_seconds()))
        remaining_raw = (normalized_joined + timedelta(seconds=required_age_seconds) - current_time).total_seconds()
        age_remaining = math.ceil(remaining_raw) if remaining_raw > 0 else 0

    missing_parts: list[str] = []
    if spending_prestige < required_prestige:
        missing_parts.append(f"消费声望达到 {required_prestige}（当前消费声望为 {spending_prestige}）")
    if age_remaining > 0:
        missing_parts.append(f"账号注册满 {required_days} 天（还需等待 {format_account_age_remaining(age_remaining)}）")

    if missing_parts:
        return TradeAccessStatus(
            allowed=False,
            spending_prestige=spending_prestige,
            min_prestige=required_prestige,
            account_age_seconds=age_seconds,
            min_account_age_seconds=required_age_seconds,
            account_age_remaining_seconds=age_remaining,
            reason=f"{scene_label}需要" + "，且".join(missing_parts),
        )

    return TradeAccessStatus(
        allowed=True,
        spending_prestige=spending_prestige,
        min_prestige=required_prestige,
        account_age_seconds=age_seconds,
        min_account_age_seconds=required_age_seconds,
        account_age_remaining_seconds=0,
        reason="",
    )


def require_trade_access(
    manor: Any,
    *,
    min_prestige: int,
    scene_label: str,
    min_account_age_days: int | None = None,
    now: datetime | None = None,
) -> TradeAccessStatus:
    """校验交易准入，未满足时抛出 TradeValidationError。"""
    status = evaluate_trade_access(
        manor,
        min_prestige=min_prestige,
        scene_label=scene_label,
        min_account_age_days=min_account_age_days,
        now=now,
    )
    if not status.allowed:
        raise TradeValidationError(status.reason)
    return status
