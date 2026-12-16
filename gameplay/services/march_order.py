"""行军令限时加速服务。

设计要点：
- 使用行军令后将庄园 ``march_order_until`` 刷新为 ``now + duration_seconds``（默认 24 小时），
  与限时资源产出卡保持一致的“再次使用刷新持续时间”口径。
- 在生效期内，所有个人出征（个人踢馆、侦察、个人进攻任务、赛季个人出征）单程时长乘以 0.80（减少 20%）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from ..models import Manor

MARCH_ORDER_ITEM_KEY = "march_order"
MARCH_ORDER_DEFAULT_DURATION_SECONDS = 24 * 3600
MARCH_ORDER_DEFAULT_REDUCTION_PERCENT = 20
MARCH_ORDER_TIME_MULTIPLIER = 1.0 - MARCH_ORDER_DEFAULT_REDUCTION_PERCENT / 100.0


def get_active_march_order_expires_at(
    manor: Any,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """若庄园行军令处于有效期内，返回截止时间；否则返回 None。"""
    expires_at = getattr(manor, "march_order_until", None)
    if not isinstance(expires_at, datetime):
        return None
    current_time = now or timezone.now()
    if expires_at <= current_time:
        return None
    return expires_at


def get_march_order_time_multiplier(
    manor: Any,
    *,
    now: datetime | None = None,
) -> float:
    """获取行军令生效时的出征时长倍率（生效中为 0.80，未生效为 1.0）。"""
    if get_active_march_order_expires_at(manor, now=now) is not None:
        return MARCH_ORDER_TIME_MULTIPLIER
    return 1.0


def get_home_march_order_event(
    manor: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """构造首页「=事件=」面板使用的行军令倒计时条目。"""
    expires_at = get_active_march_order_expires_at(manor, now=now)
    if expires_at is None:
        return None
    return {
        "expires_at": expires_at,
        "reduction_percent": MARCH_ORDER_DEFAULT_REDUCTION_PERCENT,
    }


def activate_march_order(
    manor: Manor,
    *,
    duration_seconds: int = MARCH_ORDER_DEFAULT_DURATION_SECONDS,
    now: datetime | None = None,
) -> datetime:
    """激活或刷新行军令加速状态（重置为当前时间起算的持续时长）。"""
    if isinstance(duration_seconds, bool) or int(duration_seconds) <= 0:
        raise AssertionError(f"invalid march order duration_seconds: {duration_seconds!r}")

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        current_time = now or timezone.now()
        expires_at = current_time + timedelta(seconds=int(duration_seconds))
        locked_manor.march_order_until = expires_at
        locked_manor.save(update_fields=["march_order_until"])
        manor.march_order_until = expires_at
        return expires_at
