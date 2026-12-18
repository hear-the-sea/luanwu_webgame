from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings
from django.db import transaction

from core.utils.celery import safe_apply_async
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS

from .email_delivery import (
    EMAIL_DELIVERY_SCAN_BATCH_SIZE,
    get_due_email_verification_delivery_ids,
    process_email_verification_delivery,
)

logger = logging.getLogger(__name__)


@shared_task(
    name="accounts.send_email_verification_delivery",
    autoretry_for=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
)
def send_email_verification_delivery_task(delivery_id: int) -> bool:
    """Send one durable email-verification outbox row."""

    return process_email_verification_delivery(int(delivery_id))


def schedule_email_verification_delivery_after_commit(delivery_id: int) -> None:
    """Dispatch the outbox after commit without making SMTP part of the request."""

    def _dispatch() -> None:
        try:
            if getattr(settings, "EMAIL_BACKEND", "") != "django.core.mail.backends.smtp.EmailBackend":
                # LocMem/console backends are deterministic, local transports. Running
                # them inline keeps hermetic tests and local development observable while
                # real SMTP always stays outside the web request.
                process_email_verification_delivery(delivery_id)
                return

            safe_apply_async(
                send_email_verification_delivery_task,
                args=[int(delivery_id)],
                logger=logger,
                log_message="email verification outbox dispatch failed",
                log_extra={"delivery_id": int(delivery_id), "degraded": True},
            )
        except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning(
                "Email verification outbox remains pending after dispatch infrastructure failure: delivery_id=%s",
                delivery_id,
                exc_info=True,
            )
        except Exception:
            # The row is the durable source of truth. A scheduler scan can recover
            # any callback or broker failure without turning a successful signup into
            # a 500 response.
            logger.exception(
                "Unexpected email verification outbox dispatch failure: delivery_id=%s",
                delivery_id,
            )

    transaction.on_commit(_dispatch)


def schedule_due_email_verification_deliveries(*, limit: int = EMAIL_DELIVERY_SCAN_BATCH_SIZE) -> int:
    """Enqueue due and lease-expired outbox rows for recovery."""
    delivery_ids = get_due_email_verification_delivery_ids(limit=limit)
    if not delivery_ids:
        return 0

    dispatched = 0
    for delivery_id in delivery_ids:
        if safe_apply_async(
            send_email_verification_delivery_task,
            args=[int(delivery_id)],
            logger=logger,
            log_message="email verification recovery dispatch failed",
            log_extra={"delivery_id": int(delivery_id), "degraded": True},
        ):
            dispatched += 1
    return dispatched


@shared_task(
    name="accounts.scan_email_verification_deliveries",
    autoretry_for=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
)
def scan_email_verification_deliveries_task(limit: int = 100) -> int:
    """Recover outbox rows whose broker dispatch or worker lease was interrupted."""

    return schedule_due_email_verification_deliveries(limit=int(limit))


@shared_task(
    name="accounts.scan_anti_alt_clusters",
    autoretry_for=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def scan_anti_alt_clusters_task(dry_run: bool = False) -> dict[str, int | bool]:
    """Run periodic multi-signal anti-alt detection, auto-enforcement, and ban expiration."""
    import uuid
    from dataclasses import asdict

    from django.core.cache import cache

    from accounts.anti_alt.enforcer import run_anti_alt_monitor_scan
    from core.utils.cache_lock import release_cache_key_if_owner
    from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

    lock_key = "anti_alt:scan_lock"
    lock_token = uuid.uuid4().hex
    lock_acquired = False
    try:
        lock_acquired = bool(cache.add(lock_key, lock_token, timeout=600))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Anti-alt scan lock cache unavailable; skipping overlapping run", exc_info=True)
        return {"skipped_lock_unavailable": True}

    if not lock_acquired:
        return {"skipped_locked": True}

    try:
        summary = run_anti_alt_monitor_scan(dry_run=bool(dry_run))
        result: dict[str, int | bool] = asdict(summary)
        if summary.alts_banned or summary.mains_temp_banned or summary.clusters_detected:
            logger.info("Anti-alt monitor scan finished: %s", result)
        return result
    finally:
        release_cache_key_if_owner(
            lock_key,
            lock_token=lock_token,
            logger=logger,
            log_context="anti-alt scan lock release",
        )
