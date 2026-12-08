"""
Degradation tracking utilities.

Provides lightweight counters and structured logging for code paths that
degrade gracefully instead of failing hard.  These counters live in-process
and are designed to be scraped by a future metrics exporter (Prometheus,
StatsD, etc.) or simply inspected via the health endpoint.

Usage::

    from core.utils.degradation import record_degradation

    record_degradation(
        "cache_fallback",
        component="context_processors",
        detail="total_user_count cache read failed",
    )
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from datetime import date, timedelta

logger = logging.getLogger("degradation")

_counters: dict[str, int] = defaultdict(int)
_counters_lock = threading.Lock()
_LOCAL_DEGRADED_COUNTERS: dict[str, int] = defaultdict(int)
_LOCAL_DEGRADED_COUNTERS_LOCK = threading.Lock()
_LOCAL_DEGRADED_RETENTION_DAYS = 7

# Well-known degradation categories.
CACHE_FALLBACK = "cache_fallback"
REDIS_FAILURE = "redis_failure"
CHAT_HISTORY_DEGRADED = "chat_history_degraded"
WORLD_CHAT_REFUND = "world_chat_refund"
SESSION_SYNC_FAILURE = "session_sync_failure"
CELERY_TASK_RETRY = "celery_task_retry"


def record_degradation(
    category: str,
    *,
    component: str = "",
    detail: str = "",
    user_id: int | None = None,
    manor_id: int | None = None,
    task_name: str = "",
) -> None:
    """Increment the counter for *category* and emit a structured log line."""
    with _counters_lock:
        _counters[category] += 1

    extra: dict[str, object] = {
        "degraded": True,
        "degradation_category": category,
    }
    if component:
        extra["component"] = component
    if user_id is not None:
        extra["user_id"] = user_id
    if manor_id is not None:
        extra["manor_id"] = manor_id
    if task_name:
        extra["task_name"] = task_name

    msg = f"[{category}] {detail}" if detail else f"[{category}]"
    if component:
        msg = f"{component}: {msg}"

    logger.warning(msg, extra=extra)


def get_degradation_counts() -> dict[str, int]:
    """Return a snapshot of all degradation counters (for health/metrics)."""
    with _counters_lock:
        return dict(_counters)


def reset_degradation_counts() -> None:
    """Reset all counters (useful in tests)."""
    with _counters_lock:
        _counters.clear()


def _prune_local_degraded_counters_locked(today: date) -> None:
    cutoff = today - timedelta(days=_LOCAL_DEGRADED_RETENTION_DAYS - 1)
    stale_keys: list[str] = []
    for counter_key in _LOCAL_DEGRADED_COUNTERS:
        raw_date = counter_key.rsplit(":", 1)[-1]
        try:
            entry_date = date.fromisoformat(raw_date)
        except ValueError:
            stale_keys.append(counter_key)
            continue
        if entry_date < cutoff:
            stale_keys.append(counter_key)
    for stale_key in stale_keys:
        _LOCAL_DEGRADED_COUNTERS.pop(stale_key, None)


def record_local_degraded_counter(component: str) -> None:
    """Increment the in-process daily degraded counter without touching cache."""
    from django.utils import timezone

    today_date = timezone.localdate()
    key = f"degraded:{component}:{today_date.isoformat()}"
    with _LOCAL_DEGRADED_COUNTERS_LOCK:
        _prune_local_degraded_counters_locked(today_date)
        _LOCAL_DEGRADED_COUNTERS[key] += 1


def get_local_degraded_counter(component: str, *, date_str: str | None = None) -> int:
    """Read only the in-process daily degraded counter for *component*."""
    from django.utils import timezone

    if date_str is None:
        date_str = timezone.localdate().isoformat()
    key = f"degraded:{component}:{date_str}"
    with _LOCAL_DEGRADED_COUNTERS_LOCK:
        return _LOCAL_DEGRADED_COUNTERS.get(key, 0)
