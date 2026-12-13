"""Durable email-verification outbox and provider failover orchestration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from .email_providers import alternate_email_provider
from .email_quota import (
    EmailSendReservation,
    reserve_additional_provider_daily_slot,
    reserve_existing_delivery_provider_slot,
)
from .email_verification import EmailVerificationDeliveryError, send_email_verification_message
from .models import EmailVerificationDelivery, User
from .password_reset import is_password_reset_url_valid_for_user, send_password_reset_message

logger = logging.getLogger(__name__)

EMAIL_DELIVERY_LEASE_SECONDS = 120
EMAIL_DELIVERY_MAX_ATTEMPTS = 4
EMAIL_DELIVERY_PENDING_GRACE_SECONDS = 60
EMAIL_DELIVERY_RETRY_BASE_SECONDS = 60
EMAIL_DELIVERY_SCAN_BATCH_SIZE = 100


@dataclass(frozen=True)
class _DeliverySnapshot:
    delivery_id: int
    user_id: int
    email: str
    purpose: str
    provider: str
    verification_url: str
    fallback_used: bool
    attempts: int


def create_email_verification_delivery(
    *,
    user: User,
    reservation: EmailSendReservation,
    verification_url: str,
    purpose: str = EmailVerificationDelivery.Purpose.EMAIL_VERIFICATION,
) -> EmailVerificationDelivery:
    """Persist one logical transactional email inside the caller's transaction."""

    return EmailVerificationDelivery.objects.create(
        user=user,
        purpose=purpose,
        provider=reservation.provider,
        verification_url=verification_url,
        quota_month=reservation.month,
        quota_day=reservation.day,
    )


def get_due_email_verification_delivery_ids(*, limit: int = EMAIL_DELIVERY_SCAN_BATCH_SIZE) -> list[int]:
    """Return due and lease-expired outbox row IDs for recovery scheduling."""
    now = timezone.now()
    pending_before = now - timedelta(seconds=EMAIL_DELIVERY_PENDING_GRACE_SECONDS)
    normalized_limit = max(1, min(int(limit), 1000))
    # 拆分为 3 条分别走 (status, created_at)/(status, next_attempt_at)/(status, lease_until) 索引的小查询再归并。
    pending_rows = list(
        EmailVerificationDelivery.objects.filter(
            status=EmailVerificationDelivery.Status.PENDING,
            next_attempt_at__isnull=True,
            created_at__lte=pending_before,
        )
        .order_by("created_at", "id")
        .values_list("created_at", "id")[:normalized_limit]
    )
    retry_rows = list(
        EmailVerificationDelivery.objects.filter(
            status=EmailVerificationDelivery.Status.RETRY,
            next_attempt_at__lte=now,
        )
        .order_by("created_at", "id")
        .values_list("created_at", "id")[:normalized_limit]
    )
    expired_processing_rows = list(
        EmailVerificationDelivery.objects.filter(
            status=EmailVerificationDelivery.Status.PROCESSING,
            lease_until__lte=now,
        )
        .order_by("created_at", "id")
        .values_list("created_at", "id")[:normalized_limit]
    )
    merged = sorted({*pending_rows, *retry_rows, *expired_processing_rows}, key=lambda row: (row[0], row[1]))
    return [int(row[1]) for row in merged[:normalized_limit]]


def _next_local_day_start(now: datetime) -> datetime:
    local_now = timezone.localtime(now)
    return (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _retry_at(now: datetime, attempts: int, *, next_day: bool = False) -> datetime:
    if next_day:
        return _next_local_day_start(now)
    delay = EMAIL_DELIVERY_RETRY_BASE_SECONDS * (2 ** max(0, min(attempts - 1, 3)))
    return now + timedelta(seconds=delay)


def _claim_delivery(delivery_id: int, *, now: datetime) -> _DeliverySnapshot | None:
    from core.utils.db_locks import self_lock_targets

    with transaction.atomic():
        delivery = (
            EmailVerificationDelivery.objects.select_for_update(of=self_lock_targets())
            .select_related("user")
            .filter(pk=delivery_id)
            .first()
        )
        if delivery is None:
            return None
        if delivery.status in {
            EmailVerificationDelivery.Status.SENT,
            EmailVerificationDelivery.Status.UNKNOWN,
            EmailVerificationDelivery.Status.FAILED,
        }:
            return None
        if delivery.status == EmailVerificationDelivery.Status.PROCESSING and delivery.lease_until:
            if delivery.lease_until > now:
                return None
        if delivery.next_attempt_at and delivery.next_attempt_at > now:
            return None

        today = timezone.localdate(now)
        provider = delivery.provider
        fallback_used = delivery.fallback_used
        if delivery.quota_day != today:
            next_provider = reserve_existing_delivery_provider_slot(
                preferred_provider=delivery.provider,
                day=today,
            )
            if next_provider is None:
                delivery.status = EmailVerificationDelivery.Status.RETRY
                delivery.next_attempt_at = _next_local_day_start(now)
                delivery.lease_until = None
                delivery.last_error_code = "daily_quota"
                delivery.last_error = "all configured provider daily quotas are exhausted"
                delivery.save(
                    update_fields=(
                        "status",
                        "next_attempt_at",
                        "lease_until",
                        "last_error_code",
                        "last_error",
                        "updated_at",
                    )
                )
                return None
            provider = next_provider
            delivery.provider = provider
            delivery.quota_day = today
            fallback_used = False
            delivery.fallback_used = False

        delivery.status = EmailVerificationDelivery.Status.PROCESSING
        delivery.attempts += 1
        delivery.last_attempt_at = now
        delivery.lease_until = now + timedelta(seconds=EMAIL_DELIVERY_LEASE_SECONDS)
        delivery.next_attempt_at = None
        delivery.save(
            update_fields=(
                "provider",
                "quota_day",
                "fallback_used",
                "status",
                "attempts",
                "last_attempt_at",
                "lease_until",
                "next_attempt_at",
                "updated_at",
            )
        )
        return _DeliverySnapshot(
            delivery_id=delivery.id,
            user_id=delivery.user_id,
            email=str(delivery.user.email or ""),
            purpose=delivery.purpose,
            provider=provider,
            verification_url=delivery.verification_url,
            fallback_used=fallback_used,
            attempts=delivery.attempts,
        )


def _switch_to_fallback_provider(
    delivery_id: int,
    *,
    current_provider: str,
    expected_attempts: int,
    now: datetime,
) -> tuple[str, int] | None:
    fallback_provider = alternate_email_provider(current_provider)
    with transaction.atomic():
        delivery = EmailVerificationDelivery.objects.select_for_update().filter(pk=delivery_id).first()
        if (
            delivery is None
            or delivery.status != EmailVerificationDelivery.Status.PROCESSING
            or delivery.attempts != expected_attempts
        ):
            return None
        if delivery.fallback_used:
            return None
        if delivery.quota_day != timezone.localdate(now):
            return None
        if not reserve_additional_provider_daily_slot(provider=fallback_provider, day=delivery.quota_day):
            return None
        delivery.provider = fallback_provider
        delivery.fallback_used = True
        # The fallback is a second provider attempt for the same logical
        # delivery. Keep the durable attempt count aligned with the snapshot
        # used by retry/failure decisions.
        delivery.attempts += 1
        delivery.save(update_fields=("provider", "fallback_used", "attempts", "updated_at"))
        return fallback_provider, delivery.attempts


def _mark_sent(snapshot: _DeliverySnapshot, *, now: datetime) -> bool:
    with transaction.atomic():
        updated = EmailVerificationDelivery.objects.filter(
            pk=snapshot.delivery_id,
            status=EmailVerificationDelivery.Status.PROCESSING,
            attempts=snapshot.attempts,
        ).update(
            status=EmailVerificationDelivery.Status.SENT,
            sent_at=now,
            lease_until=None,
            next_attempt_at=None,
            last_error_code="",
            last_error="",
            updated_at=now,
        )
        if updated:
            User.objects.filter(pk=snapshot.user_id).update(email_verification_last_provider=snapshot.provider)
        return bool(updated)


def _mark_delivery_error(
    snapshot: _DeliverySnapshot,
    error: EmailVerificationDeliveryError,
    *,
    now: datetime,
) -> bool:
    if error.handoff_unknown:
        status = EmailVerificationDelivery.Status.UNKNOWN
        next_attempt_at = None
    elif error.code == "provider_configuration":
        status = EmailVerificationDelivery.Status.FAILED
        next_attempt_at = None
    elif error.retryable and snapshot.attempts < EMAIL_DELIVERY_MAX_ATTEMPTS:
        status = EmailVerificationDelivery.Status.RETRY
        next_attempt_at = _retry_at(now, snapshot.attempts)
    elif snapshot.attempts < EMAIL_DELIVERY_MAX_ATTEMPTS and error.can_failover:
        status = EmailVerificationDelivery.Status.RETRY
        next_attempt_at = _retry_at(now, snapshot.attempts, next_day=True)
    else:
        status = EmailVerificationDelivery.Status.FAILED
        next_attempt_at = None

    error_text = f"{type(error).__name__}: {error}"
    updated = EmailVerificationDelivery.objects.filter(
        pk=snapshot.delivery_id,
        status=EmailVerificationDelivery.Status.PROCESSING,
        attempts=snapshot.attempts,
    ).update(
        status=status,
        next_attempt_at=next_attempt_at,
        lease_until=None,
        last_error_code=error.code,
        last_error=error_text[:4000],
        updated_at=now,
    )
    return bool(updated)


def _mark_abandoned(
    snapshot: _DeliverySnapshot,
    *,
    error_code: str,
    error_message: str,
    now: datetime,
) -> None:
    EmailVerificationDelivery.objects.filter(
        pk=snapshot.delivery_id,
        status=EmailVerificationDelivery.Status.PROCESSING,
        attempts=snapshot.attempts,
    ).update(
        status=EmailVerificationDelivery.Status.FAILED,
        lease_until=None,
        next_attempt_at=None,
        last_error_code=error_code,
        last_error=error_message[:4000],
        updated_at=now,
    )


def process_email_verification_delivery(delivery_id: int) -> bool:
    """Deliver one outbox row, with one safe provider failover opportunity."""

    now = timezone.now()
    snapshot = _claim_delivery(int(delivery_id), now=now)
    if snapshot is None:
        return False

    while True:
        user = User.objects.filter(pk=snapshot.user_id).first()
        if snapshot.purpose == EmailVerificationDelivery.Purpose.EMAIL_VERIFICATION:
            if user is None or user.email_verified or user.is_active:
                # A verified/activated account no longer needs this message. Marking it
                # failed avoids endless retries while retaining the audit record.
                _mark_abandoned(
                    snapshot,
                    error_code="user_no_longer_pending",
                    error_message="user is already active or email-verified",
                    now=timezone.now(),
                )
                return False
        elif snapshot.purpose == EmailVerificationDelivery.Purpose.PASSWORD_RESET:
            if user is None or not is_password_reset_url_valid_for_user(snapshot.verification_url, user):
                _mark_abandoned(
                    snapshot,
                    error_code="password_reset_no_longer_valid",
                    error_message="password reset link or user state is no longer valid",
                    now=timezone.now(),
                )
                return False
        else:
            _mark_abandoned(
                snapshot,
                error_code="unsupported_purpose",
                error_message=f"unsupported email delivery purpose: {snapshot.purpose}",
                now=timezone.now(),
            )
            return False

        try:
            if snapshot.purpose == EmailVerificationDelivery.Purpose.PASSWORD_RESET:
                send_password_reset_message(
                    user=user,
                    reset_url_value=snapshot.verification_url,
                    provider=snapshot.provider,
                )
            else:
                send_email_verification_message(
                    user=user,
                    verification_url_value=snapshot.verification_url,
                    provider=snapshot.provider,
                )
        except EmailVerificationDeliveryError as exc:
            if exc.can_failover and not snapshot.fallback_used:
                fallback_result = _switch_to_fallback_provider(
                    snapshot.delivery_id,
                    current_provider=snapshot.provider,
                    expected_attempts=snapshot.attempts,
                    now=timezone.now(),
                )
                if fallback_result:
                    fallback_provider, fallback_attempts = fallback_result
                    snapshot = _DeliverySnapshot(
                        delivery_id=snapshot.delivery_id,
                        user_id=snapshot.user_id,
                        email=snapshot.email,
                        purpose=snapshot.purpose,
                        provider=fallback_provider,
                        verification_url=snapshot.verification_url,
                        fallback_used=True,
                        attempts=fallback_attempts,
                    )
                    continue
            _mark_delivery_error(snapshot, exc, now=timezone.now())
            logger.warning(
                "Account email delivery did not complete: delivery_id=%s purpose=%s provider=%s code=%s",
                snapshot.delivery_id,
                snapshot.purpose,
                snapshot.provider,
                exc.code,
                exc_info=True,
            )
            return False

        if not _mark_sent(snapshot, now=timezone.now()):
            logger.warning(
                "Account email delivery completion ignored because claim was superseded: "
                "delivery_id=%s purpose=%s provider=%s attempts=%s",
                snapshot.delivery_id,
                snapshot.purpose,
                snapshot.provider,
                snapshot.attempts,
            )
            return False
        logger.info(
            "Account email delivery completed: delivery_id=%s purpose=%s provider=%s attempts=%s",
            snapshot.delivery_id,
            snapshot.purpose,
            snapshot.provider,
            snapshot.attempts,
        )
        return True


__all__ = [
    "EMAIL_DELIVERY_LEASE_SECONDS",
    "EMAIL_DELIVERY_MAX_ATTEMPTS",
    "EMAIL_DELIVERY_PENDING_GRACE_SECONDS",
    "EMAIL_DELIVERY_RETRY_BASE_SECONDS",
    "EMAIL_DELIVERY_SCAN_BATCH_SIZE",
    "create_email_verification_delivery",
    "get_due_email_verification_delivery_ids",
    "process_email_verification_delivery",
]
