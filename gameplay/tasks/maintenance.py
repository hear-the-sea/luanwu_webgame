from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.db.models import Case, F, Value, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.config import MESSAGE
from gameplay.record_retention import (
    MAX_RECORD_RETENTION_DAYS,
    bounded_retention_days,
    delete_eligible_record_batch,
    eligible_arena_exchange_records,
    eligible_record_queryset,
)
from gameplay.services.jail import (
    JAIL_CLEANUP_DEFAULT_BATCH_SIZE,
    JAIL_CLEANUP_DEFAULT_MAX_BATCHES,
    cleanup_expired_jail_prisoners,
)
from gameplay.services.jail_return import cleanup_expired_pending_return_prisoners

logger = logging.getLogger(__name__)

RESOURCE_EVENT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "RESOURCE_EVENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
ARENA_EXCHANGE_RETENTION_DAYS = MAX_RECORD_RETENTION_DAYS
BATTLE_REPORT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "BATTLE_REPORT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
MISSION_RUN_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "MISSION_RUN_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
GUEST_RECRUITMENT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "GUEST_RECRUITMENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
BOT_COMPLETION_EVENT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "BOT_COMPLETION_EVENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
BOT_MAINTENANCE_CYCLE_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "BOT_MAINTENANCE_CYCLE_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
WORLD_CHAT_ATTEMPT_RETENTION_DAYS = MAX_RECORD_RETENTION_DAYS
EMAIL_DELIVERY_RETENTION_DAYS = 30
ARENA_FILL_SERVICE_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "ARENA_FILL_SERVICE_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS = bounded_retention_days(
    getattr(settings, "VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
)
CLEANUP_TASK_BATCH_SIZE = 500
CLEANUP_HISTORY_BATCH_SIZE = max(1, int(getattr(settings, "CLEANUP_HISTORY_BATCH_SIZE", 1000)))
CLEANUP_BATTLE_REPORT_BATCH_SIZE = max(1, int(getattr(settings, "CLEANUP_BATTLE_REPORT_BATCH_SIZE", 50)))


def _jail_cleanup_as_of(value: str | datetime | None) -> datetime:
    if value is None:
        return timezone.now()
    if isinstance(value, datetime):
        return value
    parsed = parse_datetime(value)
    if parsed is None or timezone.is_naive(parsed):
        raise ValueError("as_of must be an ISO-8601 timezone-aware datetime")
    return parsed


def _batched_delete_before(
    model: type[Any],
    *,
    time_field: str,
    cutoff,
    batch_size: int | None = None,
    base_queryset=None,
) -> int:
    """Drain expired rows in small transactions within a per-table work budget."""
    effective_batch_size = CLEANUP_HISTORY_BATCH_SIZE if batch_size is None else batch_size
    max_batches = max(1, int(getattr(settings, "CLEANUP_TASK_MAX_BATCHES", 240)))
    deadline = time.monotonic() + max(0.01, float(getattr(settings, "CLEANUP_TASK_BUDGET_SECONDS", 5.0)))
    filter_kwargs = {f"{time_field}__lt": cutoff}
    queryset = base_queryset if base_queryset is not None else model.objects.filter(**filter_kwargs)
    total_deleted = 0
    for _ in range(max_batches):
        ids_to_delete = list(queryset.order_by(time_field, "pk").values_list("pk", flat=True)[:effective_batch_size])
        if not ids_to_delete:
            return total_deleted
        deleted, _ = queryset.filter(pk__in=ids_to_delete).only("pk").delete()
        total_deleted += int(deleted)
        if not deleted or len(ids_to_delete) < effective_batch_size:
            return total_deleted
        if time.monotonic() >= deadline:
            break
    oldest_remaining = queryset.order_by(time_field, "pk").values_list(time_field, flat=True).first()
    if oldest_remaining is not None:
        logger.warning(
            "Retention work budget reached: model=%s deleted=%s oldest_expired=%s",
            model._meta.label,
            total_deleted,
            oldest_remaining.isoformat(),
        )
    return total_deleted


@shared_task(name="gameplay.cleanup_old_data")
def cleanup_old_data_task():
    """
    Clean up expired transaction records to save database space.

    Runs hourly and drains historical tables within bounded batches and time:
    - Historical transaction records: keep no more than 15 days
    - Message: keep MESSAGE.RETENTION_DAYS days, except unclaimed attachments
    - Terminal guest, mission, and virtual-player records: keep no more than 15 days
    - Open work, unpublished evidence, and uncertain commits remain protected
    """
    from django.contrib.sessions.models import Session

    from accounts.models import EmailVerificationDelivery
    from battle.models import BattleReport
    from gameplay.models import ArenaExchangeRecord, BotSafetyDecisionAudit, ResourceEvent, WorldChatSendAttempt
    from gameplay.services.arena.fill_service_retention import cleanup_fill_service_rows
    from gameplay.services.arena.ring_retention import cleanup_ring_history
    from gameplay.services.utils.messages import delete_expired_messages

    now = timezone.now()

    resource_cutoff = now - timedelta(days=RESOURCE_EVENT_RETENTION_DAYS)
    arena_exchange_cutoff = now - timedelta(days=ARENA_EXCHANGE_RETENTION_DAYS)
    battle_report_cutoff = now - timedelta(days=BATTLE_REPORT_RETENTION_DAYS)
    fill_service_cutoff = now - timedelta(days=ARENA_FILL_SERVICE_RETENTION_DAYS)
    safety_audit_cutoff = now - timedelta(days=VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS)
    world_chat_attempt_cutoff = now - timedelta(days=WORLD_CHAT_ATTEMPT_RETENTION_DAYS)
    email_delivery_cutoff = now - timedelta(days=EMAIL_DELIVERY_RETENTION_DAYS)
    message_retention_days = min(MAX_RECORD_RETENTION_DAYS, int(MESSAGE.RETENTION_DAYS))
    message_cutoff = now - timedelta(days=message_retention_days)

    resource_deleted = _batched_delete_before(ResourceEvent, time_field="created_at", cutoff=resource_cutoff)
    arena_exchange_deleted = _batched_delete_before(
        ArenaExchangeRecord,
        time_field="created_at",
        cutoff=arena_exchange_cutoff,
        base_queryset=eligible_arena_exchange_records(cutoff=arena_exchange_cutoff, now=now),
    )
    max_batches = max(1, int(getattr(settings, "CLEANUP_TASK_MAX_BATCHES", 240)))
    budget_seconds = max(0.01, float(getattr(settings, "CLEANUP_TASK_BUDGET_SECONDS", 5.0)))
    message_result = delete_expired_messages(
        message_cutoff,
        batch_size=CLEANUP_TASK_BATCH_SIZE,
        max_batches=max_batches,
        budget_seconds=budget_seconds,
    )
    message_deleted = message_result.deleted_count
    fill_service_deleted = 0
    fill_service_episodes_deleted = 0
    fill_service_outcomes_deleted = 0
    fill_deadline = time.monotonic() + budget_seconds
    for _ in range(max_batches):
        fill_batch = cleanup_fill_service_rows(
            cutoff=fill_service_cutoff,
            batch_size=CLEANUP_TASK_BATCH_SIZE,
        )
        fill_service_deleted += fill_batch.deleted
        fill_service_episodes_deleted += fill_batch.episodes
        fill_service_outcomes_deleted += fill_batch.outcomes
        if (
            fill_batch.deleted == 0
            or (fill_batch.episodes < CLEANUP_TASK_BATCH_SIZE and fill_batch.outcomes < CLEANUP_TASK_BATCH_SIZE)
            or time.monotonic() >= fill_deadline
        ):
            break
    safety_audit_deleted = _batched_delete_before(
        BotSafetyDecisionAudit,
        time_field="created_at",
        cutoff=safety_audit_cutoff,
    )
    ring_history_deleted = {"inspections": 0, "actions": 0, "matches": 0, "tenures": 0, "daily": 0}
    ring_deadline = time.monotonic() + budget_seconds
    for _ in range(max_batches):
        ring_batch = cleanup_ring_history(now=now, batch_size=CLEANUP_TASK_BATCH_SIZE)
        for category, deleted in ring_batch.items():
            ring_history_deleted[category] += deleted
        if max(ring_batch.values(), default=0) < CLEANUP_TASK_BATCH_SIZE or time.monotonic() >= ring_deadline:
            break

    terminal_deleted: dict[str, int] = {}
    terminal_retention_days = {
        "guests.GuestRecruitment": GUEST_RECRUITMENT_RETENTION_DAYS,
        "gameplay.MissionRun": MISSION_RUN_RETENTION_DAYS,
        "gameplay.BotMaintenanceCompletionEvent": BOT_COMPLETION_EVENT_RETENTION_DAYS,
        "gameplay.BotMaintenanceCycle": BOT_MAINTENANCE_CYCLE_RETENTION_DAYS,
        "gameplay.BotMaintenanceAttempt": BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS,
    }
    for model_path, time_field in (
        ("guests.GuestRecruitment", "finished_at"),
        ("gameplay.MissionRun", "completed_at"),
        ("gameplay.BotMaintenanceCompletionEvent", "processed_at"),
        ("gameplay.BotMaintenanceCycle", "completed_at"),
        ("gameplay.BotMaintenanceAttempt", "completed_at"),
    ):
        retention_days = terminal_retention_days.get(model_path, MAX_RECORD_RETENTION_DAYS)
        terminal_cutoff = now - timedelta(days=retention_days)
        queryset = eligible_record_queryset(model_path, cutoff=terminal_cutoff)
        model_deleted = 0
        terminal_deadline = time.monotonic() + budget_seconds
        for _ in range(max_batches):
            ids = list(queryset.order_by(time_field, "pk").values_list("pk", flat=True)[:CLEANUP_TASK_BATCH_SIZE])
            if not ids:
                break
            deleted = delete_eligible_record_batch(
                model_path,
                cutoff=terminal_cutoff,
                record_ids=ids,
            )
            model_deleted += deleted
            if deleted == 0 or len(ids) < CLEANUP_TASK_BATCH_SIZE or time.monotonic() >= terminal_deadline:
                break
        terminal_deleted[model_path] = model_deleted

    # 在过期 Message / Ring / MissionRun 清理完毕后再按小批次清理大体积战报，
    # 避免对即将删除的子表白做 SET NULL 更新，也避免单批删除 1000 条大 JSON 战报导致长事务卡顿。
    battle_report_deleted = _batched_delete_before(
        BattleReport,
        time_field="created_at",
        cutoff=battle_report_cutoff,
        batch_size=CLEANUP_BATTLE_REPORT_BATCH_SIZE,
    )

    expired_sessions_deleted = _batched_delete_before(
        Session,
        time_field="expire_date",
        cutoff=now,
    )
    email_deliveries_deleted = _batched_delete_before(
        EmailVerificationDelivery,
        time_field="created_at",
        cutoff=email_delivery_cutoff,
        base_queryset=EmailVerificationDelivery.objects.filter(
            created_at__lt=email_delivery_cutoff,
            status__in=(
                EmailVerificationDelivery.Status.SENT,
                EmailVerificationDelivery.Status.FAILED,
                EmailVerificationDelivery.Status.UNKNOWN,
            ),
        ),
    )
    world_chat_attempts_deleted = _batched_delete_before(
        WorldChatSendAttempt,
        time_field="created_at",
        cutoff=world_chat_attempt_cutoff,
        base_queryset=WorldChatSendAttempt.objects.filter(
            created_at__lt=world_chat_attempt_cutoff,
            status__in=(
                WorldChatSendAttempt.Status.PUBLISHED,
                WorldChatSendAttempt.Status.REFUNDED,
            ),
        ),
    )

    total_deleted = (
        resource_deleted
        + arena_exchange_deleted
        + battle_report_deleted
        + message_deleted
        + fill_service_deleted
        + safety_audit_deleted
        + expired_sessions_deleted
        + email_deliveries_deleted
        + world_chat_attempts_deleted
        + sum(ring_history_deleted.values())
        + sum(terminal_deleted.values())
    )
    logger.info(
        "Cleaned old data: total=%d (resource_events=%d, arena_exchange_records=%d, battle_reports=%d, "
        "messages=%d, protected_messages=%d, fill_service_episodes=%d, fill_service_outcomes=%d, "
        "safety_audits=%d, expired_sessions=%d, email_deliveries=%d, world_chat_attempts=%d, "
        "ring_history=%s, terminal_records=%s, scheduled_batch_sizes=(history=%d, related=%d))",
        total_deleted,
        resource_deleted,
        arena_exchange_deleted,
        battle_report_deleted,
        message_deleted,
        message_result.protected_count,
        fill_service_episodes_deleted,
        fill_service_outcomes_deleted,
        safety_audit_deleted,
        expired_sessions_deleted,
        email_deliveries_deleted,
        world_chat_attempts_deleted,
        ring_history_deleted,
        terminal_deleted,
        CLEANUP_HISTORY_BATCH_SIZE,
        CLEANUP_TASK_BATCH_SIZE,
    )
    return total_deleted


@shared_task(name="gameplay.decay_prisoner_loyalty")
def decay_prisoner_loyalty_task():
    """
    Daily decay of prisoner loyalty.

    Runs daily, reduces loyalty of held prisoners above the configured decay floor
    by specified amount (default 5), clamping at the decay floor (default 35) so
    passive waiting alone cannot bypass active persuasion while preserving lower
    values reached via player actions.
    """
    from gameplay.constants import PVPConstants
    from gameplay.models import JailPrisoner
    from gameplay.services.jail_expiration import jail_expiration_cutoff

    decay_amount = int(getattr(PVPConstants, "JAIL_LOYALTY_DAILY_DECAY", 5) or 5)
    decay_floor = max(0, int(getattr(PVPConstants, "JAIL_LOYALTY_DECAY_FLOOR", 35)))
    expiration_cutoff = jail_expiration_cutoff()

    # Keep the subtraction strictly above the floor so MySQL unsigned arithmetic
    # never underflows and prisoners already pushed below the floor stay untouched.
    updated = JailPrisoner.objects.filter(
        status=JailPrisoner.Status.HELD,
        captured_at__gt=expiration_cutoff,
        loyalty__gt=decay_floor,
    ).update(
        loyalty=Case(
            When(loyalty__lte=decay_floor + decay_amount, then=Value(decay_floor)),
            default=F("loyalty") - decay_amount,
        )
    )

    logger.info(
        "Prisoner loyalty daily decay: updated %d prisoners (decay=%d, floor=%d)",
        updated,
        decay_amount,
        decay_floor,
    )
    return updated


@shared_task(name="gameplay.cleanup_expired_jail_prisoners")
def cleanup_expired_jail_prisoners_task(
    as_of: str | datetime | None = None,
    batch_size: int = JAIL_CLEANUP_DEFAULT_BATCH_SIZE,
    max_batches: int = JAIL_CLEANUP_DEFAULT_MAX_BATCHES,
) -> dict[str, object]:
    """Release 30-day-expired held prisoners and 24-hour-expired pending-return mail prisoners."""
    frozen_as_of = _jail_cleanup_as_of(as_of)
    result = cleanup_expired_jail_prisoners(
        as_of=frozen_as_of,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    pending_return_released = cleanup_expired_pending_return_prisoners(
        as_of=frozen_as_of,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    payload = result.to_payload()
    payload["pending_return_released"] = pending_return_released
    logger.info(
        "Cleaned expired jail prisoners: as_of=%s cutoff=%s released=%d pending_return_released=%d skipped=%d failed=%d",
        frozen_as_of.isoformat(),
        payload["cutoff"],
        payload["released"],
        pending_return_released,
        payload["skipped"],
        payload["failed"],
    )
    return payload
