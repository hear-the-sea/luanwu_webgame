"""
Celery task monitoring utilities.

Provides lightweight cache-backed counters for tracking task success, failure,
and retry events. Cache-backed snapshots are visible across Django/Celery
processes when the configured cache backend is shared (for example Redis).
In-process counters remain as a fallback when cache access fails.

Each metric field is stored under its own cache key so that increments map to
atomic ``cache.incr()`` calls (Redis INCR), eliminating the read-modify-write
race condition present in multi-worker deployments.

Key layout::

    metrics:celery:task_monitoring:index  → Redis set of known task names
    task_name_registry:{task_name}        → per-task presence marker
    metrics:celery:{task}:success         → int counter
    metrics:celery:{task}:failure         → int counter
    metrics:celery:{task}:retry           → int counter
    metrics:celery:{task}:runtime_lt_* / runtime_gte_10s → int counters

Usage::

    from core.utils.task_monitoring import record_task_success, get_task_metrics

    record_task_success("trade.refresh_shop_stock")
    metrics = get_task_metrics()
    # => {"trade.refresh_shop_stock": {"success": 1, "failure": 0, "retry": 0}}
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from datetime import date, timedelta
from time import monotonic
from typing import Any

from django.core.cache import cache

from core.utils import task_monitoring_registry
from core.utils.atomic_cache import increment_counter
from core.utils.degradation import CELERY_TASK_RETRY, record_degradation
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

logger = logging.getLogger(__name__)

# Legacy/non-Redis registry key: stores a set of known task names.
TASK_METRICS_CACHE_KEY = "metrics:celery:task_monitoring"
_TASK_METRICS_REDIS_REGISTRY_KEY = "metrics:celery:task_monitoring:index"
_TASK_NAME_REGISTRY_KEY_PREFIX = "task_name_registry:"

# Prefix for per-metric atomic counter keys.
_TASK_METRIC_KEY_PREFIX = "metrics:celery:"
TASK_MONITORING_RETENTION_SECONDS = 14 * 86400
_REGISTERED_TASKS_MAX_SIZE = 1024
_REGISTERED_TASKS_REFRESH_SECONDS = TASK_MONITORING_RETENTION_SECONDS // 2

_RUNTIME_BUCKETS = (
    (10, "runtime_lt_10ms"),
    (50, "runtime_lt_50ms"),
    (100, "runtime_lt_100ms"),
    (250, "runtime_lt_250ms"),
    (500, "runtime_lt_500ms"),
    (1000, "runtime_lt_1s"),
    (5000, "runtime_lt_5s"),
    (10000, "runtime_lt_10s"),
)
_RUNTIME_FIELDS = tuple(field for _upper_bound_ms, field in _RUNTIME_BUCKETS) + ("runtime_gte_10s",)
_FIELDS = ("success", "failure", "retry", *_RUNTIME_FIELDS)

# In-process fallback state (used only when cache is unavailable).
_metrics: dict[str, dict[str, int]] = defaultdict(lambda: {field: 0 for field in _FIELDS})
_metrics_lock = threading.Lock()
_registry_lock = threading.Lock()
_registered_tasks: dict[str, float] = {}
_LOCAL_DEGRADED_COUNTERS: dict[str, int] = defaultdict(int)
_LOCAL_DEGRADED_COUNTERS_LOCK = threading.Lock()
_LOCAL_DEGRADED_RETENTION_DAYS = 7


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _ensure_task_entry(task_name: str) -> dict[str, int]:
    """Return the in-process counter dict for *task_name*, creating it if needed."""
    return _metrics[task_name]


def _empty_counts() -> dict[str, int]:
    return {field: 0 for field in _FIELDS}


def _metric_key(task_name: str, field: str) -> str:
    return task_monitoring_registry.build_metric_key(_TASK_METRIC_KEY_PREFIX, task_name, field)


def _registry_member_key(task_name: str) -> str:
    return task_monitoring_registry.build_registry_member_key(_TASK_NAME_REGISTRY_KEY_PREFIX, task_name)


def _coerce_registry(value: object) -> set[str]:
    return task_monitoring_registry.coerce_registry(value)


def _get_redis_registry_client() -> Any | None:
    # django-redis may return different backend client types; keep the wrapper untyped here.
    return task_monitoring_registry.get_redis_registry_client(logger)


def _decode_redis_value(value: object) -> str:
    return task_monitoring_registry.decode_redis_value(value)


def _get_redis_registry_key() -> str:
    return task_monitoring_registry.get_redis_registry_key(cache, _TASK_METRICS_REDIS_REGISTRY_KEY)


def _get_redis_registry_member_prefix() -> str:
    return task_monitoring_registry.get_redis_registry_member_prefix(cache, _TASK_NAME_REGISTRY_KEY_PREFIX)


def _get_registry_from_redis() -> set[str] | None:
    return task_monitoring_registry.get_registry_from_redis(
        cache_backend=cache,
        logger=logger,
        registry_key=_TASK_METRICS_REDIS_REGISTRY_KEY,
        marker_prefix=_TASK_NAME_REGISTRY_KEY_PREFIX,
        get_client=_get_redis_registry_client,
        decode_value=_decode_redis_value,
    )


def _is_task_registered_locally(task_name: str, now_mono: float) -> bool:
    with _registry_lock:
        registered_at = _registered_tasks.get(task_name)
        return registered_at is not None and (now_mono - registered_at) < _REGISTERED_TASKS_REFRESH_SECONDS


def _mark_task_registered_locally_locked(task_name: str, now_mono: float) -> None:
    max_size = max(1, _REGISTERED_TASKS_MAX_SIZE)
    if task_name in _registered_tasks:
        _registered_tasks.pop(task_name, None)
    else:
        while len(_registered_tasks) >= max_size:
            _registered_tasks.pop(next(iter(_registered_tasks)), None)
    _registered_tasks[task_name] = now_mono


def _register_task_name(task_name: str, *, force: bool = False) -> None:
    """Add *task_name* to the shared task-name registry."""
    now_mono = monotonic()
    if not force and _is_task_registered_locally(task_name, now_mono):
        return

    marker_key = _registry_member_key(task_name)
    try:
        cache.add(marker_key, 1, timeout=TASK_MONITORING_RETENTION_SECONDS)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to write task metrics registry marker for %s", task_name, exc_info=True)

    redis_client = _get_redis_registry_client()
    if redis_client is not None:
        try:
            concrete_key = _get_redis_registry_key()
            redis_client.sadd(concrete_key, task_name)
            redis_client.expire(concrete_key, TASK_MONITORING_RETENTION_SECONDS)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning("Failed to update Redis task metrics registry index", exc_info=True)
            return
        with _registry_lock:
            _mark_task_registered_locally_locked(task_name, now_mono)
        return

    try:
        with _registry_lock:
            registry = _coerce_registry(cache.get(TASK_METRICS_CACHE_KEY))
            if task_name not in registry:
                registry.add(task_name)
                cache.set(TASK_METRICS_CACHE_KEY, registry, timeout=TASK_MONITORING_RETENTION_SECONDS)
            _mark_task_registered_locally_locked(task_name, now_mono)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to update task metrics registry", exc_info=True)


def _get_registry() -> set[str] | None:
    """Return the set of known task names, or None on cache error."""
    redis_registry = _get_registry_from_redis()
    if redis_registry is not None:
        return redis_registry

    try:
        return _coerce_registry(cache.get(TASK_METRICS_CACHE_KEY))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to read task metrics registry", exc_info=True)
        return None


def _increment_metric_atomic(task_name: str, field: str, *, register: bool = True) -> None:
    """Atomically increment the cache counter for *task_name*/*field*.

    ``cache.incr()`` maps to Redis INCR (atomic) and is also lock-protected in
    Django's LocMemCache, making this safe for both backends.  Falls back to
    the in-process counter when cache access fails.
    """
    key = _metric_key(task_name, field)
    created = False
    try:
        cache.incr(key, delta=1)
    except ValueError:
        created = True
        # Key does not exist yet; initialise it with add() to avoid
        # a first-write lost-update race across workers.
        try:
            if not cache.add(key, 1, timeout=TASK_MONITORING_RETENTION_SECONDS):
                try:
                    cache.incr(key, delta=1)
                except ValueError:
                    cache.set(key, 1, timeout=TASK_MONITORING_RETENTION_SECONDS)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning("Failed to initialise task metric %s.%s", task_name, field, exc_info=True)
            with _metrics_lock:
                _ensure_task_entry(task_name)[field] += 1
            return
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to increment task metric %s.%s", task_name, field, exc_info=True)
        with _metrics_lock:
            _ensure_task_entry(task_name)[field] += 1
        return

    # Persist the task name so get_task_metrics() can enumerate all tasks.
    # When the counter key had to be recreated (e.g. after TTL expiry or test
    # cache.clear()), bypass the process-local cache so registration stays synced.
    if register:
        _register_task_name(task_name, force=created)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def record_task_success(task_name: str) -> None:
    """Increment the success counter for *task_name*."""
    _increment_metric_atomic(task_name, "success")


def record_task_failure(task_name: str) -> None:
    """Increment the failure counter for *task_name*."""
    _increment_metric_atomic(task_name, "failure")


def record_task_retry(task_name: str) -> None:
    """Increment the retry counter for *task_name* and record a degradation event."""
    _increment_metric_atomic(task_name, "retry")

    record_degradation(
        CELERY_TASK_RETRY,
        component="task_monitoring",
        detail=f"task {task_name} retried",
        task_name=task_name,
    )


def record_task_runtime(task_name: str, runtime_seconds: float, *, ensure_registered: bool = True) -> None:
    """Record task runtime in one bounded latency bucket."""
    runtime_ms = max(0, int(round(float(runtime_seconds) * 1000)))
    field = "runtime_gte_10s"
    for upper_bound_ms, bucket_field in _RUNTIME_BUCKETS:
        if runtime_ms < upper_bound_ms:
            field = bucket_field
            break
    _increment_metric_atomic(task_name, field, register=ensure_registered)


def get_task_metrics() -> dict[str, dict[str, int]]:
    """Return a snapshot of task metrics, preferring the shared cache view."""
    registry = _get_registry()

    if registry is None:
        # Cache unavailable; fall back to in-process counters.
        with _metrics_lock:
            return {name: dict(counts) for name, counts in _metrics.items()}

    if not registry:
        return {}

    task_names = tuple(registry)
    all_keys = [_metric_key(task_name, field) for task_name in task_names for field in _FIELDS]
    try:
        values = cache.get_many(all_keys)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to read task metric keys", exc_info=True)
        with _metrics_lock:
            return {task_name: dict(_ensure_task_entry(task_name)) for task_name in task_names}

    return {
        task_name: {field: int(values.get(_metric_key(task_name, field), 0) or 0) for field in _FIELDS}
        for task_name in task_names
    }


def reset_task_metrics() -> None:
    """Reset all task metrics (useful in tests)."""
    with _metrics_lock:
        _metrics.clear()
    with _registry_lock:
        _registered_tasks.clear()

    registry = _get_registry() or set()
    keys_to_delete = [TASK_METRICS_CACHE_KEY, _TASK_METRICS_REDIS_REGISTRY_KEY]
    for task_name in registry:
        keys_to_delete.append(_registry_member_key(task_name))
        for field in _FIELDS:
            keys_to_delete.append(_metric_key(task_name, field))

    try:
        cache.delete_many(keys_to_delete)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to clear task metrics cache", exc_info=True)
        # Best-effort fallback: delete keys one by one.
        for key in keys_to_delete:
            try:
                cache.delete(key)
            except CACHE_INFRASTRUCTURE_EXCEPTIONS:
                pass


# --- Degraded path counters ---

_DEGRADED_COUNTER_TTL = 86400  # 24 hours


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


def increment_degraded_counter(component: str, *, cache_unavailable: bool = False) -> None:
    """
    Increment the degraded-path counter for a named component.

    Counters are keyed by component name and reset daily.
    Safe to call from any context; cache failures are silently ignored.

    ``cache_unavailable`` is used by callers that have already observed a
    cache outage.  Retrying the same backend just to record the outage can
    block the request or WebSocket worker, so those events stay in a small
    process-local counter until the cache is available again.
    """
    from django.utils import timezone

    today_date = timezone.localdate()
    key = f"degraded:{component}:{today_date.isoformat()}"
    if cache_unavailable:
        with _LOCAL_DEGRADED_COUNTERS_LOCK:
            _prune_local_degraded_counters_locked(today_date)
            _LOCAL_DEGRADED_COUNTERS[key] += 1
        return
    try:
        increment_counter(key, ttl=_DEGRADED_COUNTER_TTL)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        return


def get_degraded_counter(component: str, *, date_str: str | None = None) -> int:
    """
    Read the degraded-path counter for a named component.
    Returns 0 if counter is missing or cache is unavailable.
    """
    from django.utils import timezone

    if date_str is None:
        date_str = timezone.localdate().isoformat()
    key = f"degraded:{component}:{date_str}"
    with _LOCAL_DEGRADED_COUNTERS_LOCK:
        local_count = _LOCAL_DEGRADED_COUNTERS.get(key, 0)
    try:
        value = cache.get(key)
        return int(value or 0) + local_count
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        return local_count
