from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping, Optional

from celery.exceptions import TimeoutError as CeleryTimeoutError
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from kombu.exceptions import OperationalError

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

CELERY_DISPATCH_INFRA_EXCEPTIONS = (
    OperationalError,
    ConnectionError,
    OSError,
    TimeoutError,
    CeleryTimeoutError,
)

DEFAULT_PERSISTENT_ETA_MAX_SECONDS = 300


def persistent_eta_max_seconds() -> int:
    """Return the maximum ETA kept in Celery for DB-backed state transitions.

    The setting is read lazily so this module remains importable from small
    command-line utilities and unit tests that do not initialize Django.
    """
    try:
        from django.conf import settings

        value = getattr(settings, "CELERY_PERSISTENT_ETA_MAX_SECONDS", DEFAULT_PERSISTENT_ETA_MAX_SECONDS)
    except (ImportError, ImproperlyConfigured):  # pragma: no cover - unconfigured utility/test process
        value = DEFAULT_PERSISTENT_ETA_MAX_SECONDS
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_PERSISTENT_ETA_MAX_SECONDS


def should_defer_long_eta(countdown: Optional[int], *, max_seconds: Optional[int] = None) -> bool:
    """Whether a persistent timer should be left for its database scanner."""
    if countdown is None:
        return False
    try:
        seconds = int(countdown)
    except (TypeError, ValueError):
        return False
    limit = persistent_eta_max_seconds() if max_seconds is None else max(0, int(max_seconds))
    return seconds > limit


def _rollback_dedup_gate(dedup_key: str, *, logger: Optional[logging.Logger]) -> None:
    try:
        cache.delete(dedup_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        if logger:
            logger.debug("celery dispatch dedup rollback failed: %s", dedup_key, exc_info=True)


def safe_apply_async(
    task: Any,
    *,
    args: Optional[Iterable[Any]] = None,
    kwargs: Optional[Mapping[str, Any]] = None,
    countdown: Optional[int] = None,
    logger: Optional[logging.Logger] = None,
    log_message: str = "celery task dispatch failed",
    log_extra: Optional[Mapping[str, Any]] = None,
    raise_on_failure: bool = False,
    defer_long_eta: bool = False,
) -> bool:
    """
    Best-effort Celery dispatch wrapper.

    Many callsites treat task dispatch as an optimization (fallback scanners/refresh loops exist),
    so we standardize the behavior: swallow dispatch exceptions but log them consistently.

    Semantics:
    - Returns True when the task is successfully enqueued into the broker.
    - Returns False when dispatch fails with an infrastructure exception covered by
      ``CELERY_DISPATCH_INFRA_EXCEPTIONS``.
      In this case ``celery_dispatch_failed`` degraded counter is incremented via
      ``core.utils.task_monitoring.increment_degraded_counter``.
    - Non-infrastructure dispatch errors continue to raise.
    - Does NOT raise on infrastructure failure by default (``raise_on_failure=False``).

    Caller responsibility:
    - Check the return value and decide whether synchronous fallback is needed.
    - For "best-effort" callsites (notifications, cache refreshes): silently skip on False.
    - For "must-execute" callsites (state machine transitions, resource mutations): provide
      a synchronous fallback path when False is returned.
    - Use ``log_extra`` to attach business context fields to the single dispatch failure log.

    When ``degraded=True`` appears in log records or the degraded counter increments,
    it indicates an infrastructure issue with the broker (Redis unavailable, network partition,
    etc.) rather than a bug in the task itself.
    """
    if defer_long_eta and should_defer_long_eta(countdown):
        if logger:
            extra = dict(log_extra or {})
            extra.update(
                {
                    "degraded": False,
                    "component": "celery_eta_policy",
                    "countdown": int(countdown or 0),
                    "eta_limit_seconds": persistent_eta_max_seconds(),
                }
            )
            logger.info("long persistent ETA deferred to database scanner", extra=extra)
        return True

    try:
        task.apply_async(args=list(args or []), kwargs=dict(kwargs or {}), countdown=countdown)
        return True
    except CELERY_DISPATCH_INFRA_EXCEPTIONS:
        if logger:
            extra = dict(log_extra or {})
            extra.update({"degraded": True, "component": "celery_dispatch"})
            logger.warning(log_message, exc_info=True, extra=extra)
        from core.utils.task_monitoring import increment_degraded_counter

        increment_degraded_counter("celery_dispatch_failed", cache_unavailable=True)
        if raise_on_failure:
            raise
        return False


def safe_apply_async_with_dedup(
    task: Any,
    *,
    dedup_key: str,
    dedup_timeout: int,
    args: Optional[Iterable[Any]] = None,
    kwargs: Optional[Mapping[str, Any]] = None,
    countdown: Optional[int] = None,
    logger: Optional[logging.Logger] = None,
    log_message: str = "celery task dispatch failed",
    log_extra: Optional[Mapping[str, Any]] = None,
    raise_on_failure: bool = False,
    defer_long_eta: bool = False,
) -> bool:
    """
    Best-effort Celery dispatch with cache-based dedup gate.

    Returns True when dispatch succeeded, or when another worker/request already dispatched
    the same dedup key in the dedup window. Returns False only when dispatch fails.

    Semantics (extends ``safe_apply_async``):
    - Dedup gate: ``cache.add(dedup_key, ...)`` is used as an atomic set-if-not-exists gate.
      If the key already exists (another dispatch won the race), returns True immediately
      without re-dispatching (idempotent skip).
    - On dispatch failure after acquiring the dedup gate: the gate key is automatically
      deleted (rolled back) so that subsequent retries within the dedup window are not
      incorrectly suppressed.
    - If the cache backend itself is unavailable when checking the dedup gate, a warning is
      logged and dispatch proceeds without dedup protection (fail-open for availability).

    Caller responsibility:
    - Same as ``safe_apply_async``: check the return value for "must-execute" scenarios.
    - Choose ``dedup_timeout`` to match the expected task execution window; a timeout that
      is too short allows duplicate dispatches, too long suppresses legitimate retries.

    When ``degraded=True`` appears in log records it indicates either the broker or the
    cache backend (used for dedup) is experiencing an infrastructure issue.
    """
    # Check before taking the dedup gate. A deferred timer must not reserve a
    # cache key that would suppress the periodic scanner's near-term dispatch.
    if defer_long_eta and should_defer_long_eta(countdown):
        return safe_apply_async(
            task,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            logger=logger,
            log_message=log_message,
            log_extra=log_extra,
            raise_on_failure=raise_on_failure,
            defer_long_eta=True,
        )

    dedup_gate_acquired = False
    if dedup_key and dedup_timeout > 0:
        try:
            dedup_gate_acquired = bool(cache.add(dedup_key, "1", timeout=dedup_timeout))
            if not dedup_gate_acquired:
                return True
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            if logger:
                extra = dict(log_extra or {})
                extra.update({"degraded": True, "component": "celery_dedup_cache"})
                logger.warning(
                    "celery dispatch dedup cache unavailable: %s",
                    dedup_key,
                    exc_info=True,
                    extra=extra,
                )

    ok: bool | None = None
    try:
        ok = safe_apply_async(
            task,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            logger=logger,
            log_message=log_message,
            log_extra=log_extra,
            raise_on_failure=raise_on_failure,
            defer_long_eta=defer_long_eta,
        )
        return ok
    finally:
        # Dispatch failures and unexpected errors should both release the dedup gate so retries are not suppressed.
        if dedup_gate_acquired and ok is not True:
            _rollback_dedup_gate(dedup_key, logger=logger)
