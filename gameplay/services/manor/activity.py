from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.models import Manor

logger = logging.getLogger(__name__)

MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS = 600
_LOCAL_THROTTLE_MAX_ENTRIES = 8192

_touch_lock = threading.Lock()
_last_touched_at: dict[int, datetime] = {}


def _reset_activity_touch_cache() -> None:
    """清空进程内节流缓存（仅用于隔离测试）。"""
    with _touch_lock:
        _last_touched_at.clear()


def _should_skip_throttled_touch(user_id: int, current_time: datetime) -> bool:
    cutoff = current_time - timedelta(seconds=MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS)
    with _touch_lock:
        previous = _last_touched_at.get(user_id)
        if previous is not None and previous > cutoff and previous <= current_time:
            return True
    return False


def _record_touch(user_id: int, current_time: datetime) -> None:
    with _touch_lock:
        if len(_last_touched_at) >= _LOCAL_THROTTLE_MAX_ENTRIES:
            cutoff = current_time - timedelta(seconds=MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS)
            stale_ids = [uid for uid, ts in _last_touched_at.items() if ts <= cutoff]
            for uid in stale_ids:
                _last_touched_at.pop(uid, None)
            if len(_last_touched_at) >= _LOCAL_THROTTLE_MAX_ENTRIES:
                _last_touched_at.clear()
        _last_touched_at[user_id] = current_time


def touch_real_manor_activity(
    user,
    *,
    throttled: bool = True,
    now: datetime | None = None,
) -> bool:
    """刷新真实玩家庄园的最后活跃时间，供虚拟玩家人口与成长控制准确感知活跃人群。

    - 自动跳过未认证用户、管理员与虚拟玩家庄园（``bot_profile__isnull=True``）。
    - HTTP 请求路径使用 ``throttled=True``，通过进程内节流表 + 数据库时间门槛双层防抖，
      不额外依赖 Redis，每 10 分钟最多写一次库。
    - 仅单向推进 ``last_active_at``，不回退更晚的时间戳。
    - 数据库瞬时基础设施异常降级为告警日志，绝不阻塞玩家正常请求。
    """
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return False

    user_id = getattr(user, "id", None)
    if not user_id:
        return False
    normalized_user_id = int(user_id)

    current_time = now or timezone.now()
    if throttled and _should_skip_throttled_touch(normalized_user_id, current_time):
        return False

    if throttled:
        cutoff = current_time - timedelta(seconds=MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS)
        stale_filter = Q(last_active_at__isnull=True) | Q(last_active_at__lte=cutoff)
    else:
        stale_filter = Q(last_active_at__isnull=True) | Q(last_active_at__lt=current_time)

    try:
        updated = (
            Manor.objects.filter(
                user_id=normalized_user_id,
                bot_profile__isnull=True,
            )
            .filter(stale_filter)
            .update(last_active_at=current_time)
        )
        _record_touch(normalized_user_id, current_time)
        return bool(updated)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to touch Manor.last_active_at for user %s",
            normalized_user_id,
            exc_info=True,
        )
        return False
