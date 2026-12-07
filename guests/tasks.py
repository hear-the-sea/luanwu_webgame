from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta
from typing import Callable

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from common.utils.celery import safe_apply_async_with_dedup
from core.config import GUEST, GUEST_LOYALTY, RECRUITMENT
from core.exceptions import MessageError
from core.exceptions.task import TaskRescheduleError
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from gameplay.models import BotMaintenanceRecovery
from gameplay.services.virtual_player_core.maintenance_completion import record_virtual_player_maintenance_completion
from gameplay.services.virtual_player_core.recovery import (
    classify_failure,
    clear_recovery_failure,
    record_recovery_failure,
    record_scope_circuit_success,
    recovery_circuit_is_open,
)
from guests.query_utils import guest_max_hp_expression
from guests.services.custom_guest import CUSTOM_GUEST_TEMPLATE_KEYS, is_custom_guest
from guests.services.world_unique import is_world_unique_guest, release_world_unique_guest_after_defection
from guests.utils.training_timer import guest_training_eta_max_seconds, training_completion_dedup_key

logger = logging.getLogger(__name__)

# 向后兼容导出：供测试与外部调用方使用
DEFECTION_PROBABILITY = GUEST_LOYALTY.DEFECTION_PROBABILITY
DEFECTION_BATCH_SIZE = GUEST_LOYALTY.DEFECTION_BATCH_SIZE
DEFECTION_QUERY_CHUNK_SIZE = GUEST_LOYALTY.DEFECTION_QUERY_CHUNK_SIZE
GUEST_TASK_RETRY_EXCEPTIONS: InfrastructureExceptions = DATABASE_INFRASTRUCTURE_EXCEPTIONS
GUEST_DEFECTION_MESSAGE_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    MessageError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)
CANDIDATE_CLEANUP_BATCH_SIZE = 200
CANDIDATE_CLEANUP_MAX_BATCH_SIZE = 1_000


def _dedup_timeout_for_remaining(remaining: int) -> int:
    return max(int(remaining) + 60, 60)


def _guest_recovery_key(guest_id: int) -> str:
    return f"guest:{int(guest_id)}"


def _parse_guest_recovery_id(entity_key: str) -> int | None:
    raw = str(entity_key).strip()
    if raw.startswith("guest:"):
        raw = raw.removeprefix("guest:")
    if not raw or not raw.isascii() or not raw.isdigit():
        return None
    return int(raw)


def _load_guest_recovery_state(*, now: datetime) -> tuple[set[int], set[int], bool]:
    """一次读取门客恢复表，拆出阻塞 ID、需清理恢复记录 ID 及是否存在半开电路。"""
    rows = BotMaintenanceRecovery.objects.filter(scope=BotMaintenanceRecovery.Scope.GUEST).values_list(
        "entity_key", "status", "next_retry_at"
    )
    blocked_ids: set[int] = set()
    clearable_ids: set[int] = set()
    has_requeued_circuit = False
    for entity_key, status, next_retry_at in rows:
        key_str = str(entity_key)
        if key_str.startswith("circuit:"):
            if status == BotMaintenanceRecovery.Status.REQUEUED:
                has_requeued_circuit = True
            continue
        guest_id = _parse_guest_recovery_id(key_str)
        if guest_id is None:
            continue
        clearable_ids.add(guest_id)
        if status == BotMaintenanceRecovery.Status.QUARANTINED or (next_retry_at is not None and next_retry_at > now):
            blocked_ids.add(guest_id)
    return blocked_ids, clearable_ids, has_requeued_circuit


def _load_blocked_guest_ids(*, now: datetime) -> set[int]:
    """兼容既有测试入口：返回当前隔离或未到重试时间的门客 ID。"""
    blocked_ids, _clearable_ids, _has_requeued_circuit = _load_guest_recovery_state(now=now)
    return blocked_ids


def _guest_does_not_exist_exceptions(guest_model: object) -> tuple[type[BaseException], ...]:
    exc_type = getattr(guest_model, "DoesNotExist", None)
    if isinstance(exc_type, type) and issubclass(exc_type, BaseException):
        return (exc_type,)
    return ()


def _record_guest_training_failure(
    *,
    guest_id: int,
    error: BaseException,
    now,
    phase: str,
) -> None:
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=_guest_recovery_key(guest_id),
        failure_code=classify_failure(error),
        error=error,
        operation_id=f"guest-training-{int(guest_id)}-{int(now.timestamp())}"[:64],
        payload={"guest_id": int(guest_id), "phase": str(phase)},
        now=now,
    )


@shared_task(name="guests.complete_training", bind=True, max_retries=2, default_retry_delay=30)
def complete_guest_training(self, guest_id: int) -> str:
    from guests.models import Guest
    from guests.services.training import finalize_guest_training

    guest_missing_errors = _guest_does_not_exist_exceptions(Guest)
    try:
        guest = Guest.objects.select_related("manor").filter(pk=guest_id).first()
        if not guest:
            logger.warning("Guest %d not found", guest_id)
            return "not_found"
        now = timezone.now()
        if recovery_circuit_is_open(path="guest", now=now):
            return "recovery_required"
        if guest.training_complete_at and guest.training_complete_at > now:
            remaining = math.ceil((guest.training_complete_at - now).total_seconds())
            if remaining > 0:
                if remaining > guest_training_eta_max_seconds():
                    logger.debug(
                        "Guest training completion deferred to timer scan",
                        extra={"guest_id": int(guest_id), "countdown": remaining},
                    )
                    return "deferred_to_scan"
                dispatched = safe_apply_async_with_dedup(
                    complete_guest_training,
                    dedup_key=training_completion_dedup_key(guest_id, guest.training_complete_at),
                    dedup_timeout=_dedup_timeout_for_remaining(remaining),
                    args=[guest_id],
                    countdown=remaining,
                    logger=logger,
                    log_message=f"guest training reschedule failed: guest_id={guest_id}",
                )
                if not dispatched:
                    logger.warning(
                        "guest training reschedule dispatch returned False: guest_id=%d — "
                        "scan_guest_training fallback will handle completion",
                        guest_id,
                    )
                    raise TaskRescheduleError("complete_guest_training调度失败")
                return "rescheduled"
        origin_completed_at = guest.training_complete_at
        finalized = finalize_guest_training(guest, now=now)
        if finalized:
            record_virtual_player_maintenance_completion(
                manor_id=getattr(guest, "manor_id", None),
                domain_event_kind="guest_training",
                domain_object_id=int(guest_id),
                origin_completed_at=origin_completed_at,
            )
        return "completed" if finalized else "skipped"
    except GUEST_TASK_RETRY_EXCEPTIONS as exc:
        logger.exception("Failed to complete guest training %d: %s", guest_id, exc)
        raise self.retry(exc=exc)
    except TaskRescheduleError:
        raise
    except guest_missing_errors:
        logger.info("Guest %d no longer exists during training completion; skipping", guest_id)
        return "not_found"
    except Exception as exc:
        now = timezone.now()
        _record_guest_training_failure(
            guest_id=int(guest_id),
            error=exc,
            now=now,
            phase="complete_task",
        )
        logger.exception("Guest training completion was quarantined for guest %d", guest_id)
        return "recovery_required"


@shared_task(name="guests.scan_training")
def scan_guest_training(limit: int = 1000) -> int:
    """
    Scan-fallback: finalize overdue guest training sessions.

    Primary path: each training session schedules a dedicated
    ``complete_guest_training`` task at ``training_complete_at`` time.

    This periodic scan compensates for tasks that were lost, delayed, or failed
    due to broker restarts, worker crashes, or transient infrastructure errors.
    It prioritizes overdue timers, then uses the remaining batch capacity to
    restart eligible real-player guests whose timer is missing.
    """
    from core.utils.cache_lock import acquire_best_effort_lock, release_best_effort_lock
    from guests.models import Guest, GuestStatus
    from guests.services.training import ensure_auto_training, ensure_auto_training_batch, finalize_guest_training

    now = timezone.now()
    batch_limit = max(0, int(limit))
    if recovery_circuit_is_open(path="guest", now=now):
        logger.warning("Guest training recovery circuit is open; preserving due training rows")
        return 0
    lock_key = "guests:scan_training:lock"
    acquired, from_cache, lock_token = acquire_best_effort_lock(
        lock_key,
        timeout_seconds=120,
        logger=logger,
        log_context="scan_guest_training",
    )
    if not acquired:
        return 0
    try:
        guest_missing_errors = _guest_does_not_exist_exceptions(Guest)
        blocked_guest_ids, clearable_guest_ids, has_requeued_circuit = _load_guest_recovery_state(now=now)
        due_query = (
            Guest.objects.only("id", "manor_id", "training_complete_at")
            .filter(training_complete_at__isnull=False, training_complete_at__lte=now)
            .order_by("training_complete_at", "id")
        )
        if blocked_guest_ids:
            due_query = due_query.exclude(id__in=blocked_guest_ids)
        due_guests = list(due_query[:batch_limit])
        count = 0
        circuit_refreshed = False
        for guest in due_guests:
            try:
                origin_completed_at = guest.training_complete_at
                finalized = finalize_guest_training(guest, now=now)
                if finalized:
                    count += 1
                    record_virtual_player_maintenance_completion(
                        manor_id=getattr(guest, "manor_id", None),
                        domain_event_kind="guest_training",
                        domain_object_id=int(guest.id),
                        origin_completed_at=origin_completed_at,
                    )
                if int(guest.id) in clearable_guest_ids:
                    clear_recovery_failure(
                        scope=BotMaintenanceRecovery.Scope.GUEST,
                        entity_key=_guest_recovery_key(int(guest.id)),
                        now=now,
                    )
                    clearable_guest_ids.discard(int(guest.id))
                    circuit_refreshed = True
            except GUEST_TASK_RETRY_EXCEPTIONS:
                # A database/broker outage is a scan-level infrastructure failure,
                # not a poisoned Guest.  Let Celery retry the task; successful
                # guests before this point are already committed and the
                # finalize operation is idempotent.
                logger.exception("Failed to finalize guest training %d", guest.id)
                raise
            except guest_missing_errors:
                logger.info("Guest %d no longer exists during training finalization; skipping", guest.id)
            except Exception as exc:
                _record_guest_training_failure(
                    guest_id=int(guest.id),
                    error=exc,
                    now=now,
                    phase="finalize_scan",
                )
                blocked_guest_ids.add(int(guest.id))
                logger.exception("Guest training finalize was isolated for guest %d", guest.id)

        remaining = batch_limit - len(due_guests)
        if remaining > 0:
            from gameplay.services.virtual_player_core.selectors import (
                auto_training_excluded_virtual_guest_expression,
                virtual_guest_owner_expression,
            )
            from gameplay.services.virtual_player_core.training_gate import virtual_auto_training_write_guard

            orphan_query = (
                Guest.objects.select_related("template")
                .filter(~virtual_guest_owner_expression() | virtual_auto_training_write_guard(now=now))
                .filter(~auto_training_excluded_virtual_guest_expression())
                .filter(
                    status=GuestStatus.IDLE,
                    level__lt=int(GUEST.MAX_LEVEL),
                    training_complete_at__isnull=True,
                )
                .order_by("id")
            )
            if blocked_guest_ids:
                orphan_query = orphan_query.exclude(id__in=blocked_guest_ids)
            orphan_guests = list(orphan_query[:remaining])
            orphan_chunk_size = 100
            for start in range(0, len(orphan_guests), orphan_chunk_size):
                chunk = orphan_guests[start : start + orphan_chunk_size]
                try:
                    batch_started = ensure_auto_training_batch(chunk, now=now)
                    count += int(batch_started)
                    for guest in chunk:
                        if int(guest.id) in clearable_guest_ids:
                            clear_recovery_failure(
                                scope=BotMaintenanceRecovery.Scope.GUEST,
                                entity_key=_guest_recovery_key(int(guest.id)),
                                now=now,
                            )
                            clearable_guest_ids.discard(int(guest.id))
                            circuit_refreshed = True
                except GUEST_TASK_RETRY_EXCEPTIONS:
                    logger.exception("Failed to reconcile guest training batch of %d guests", len(chunk))
                    raise
                except Exception:
                    # 单批中若出现并发删除或单个毒丸异常，回退逐条隔离以保留其余健康门客进度。
                    for guest in chunk:
                        try:
                            if ensure_auto_training(guest, now=now):
                                count += 1
                            if int(guest.id) in clearable_guest_ids:
                                clear_recovery_failure(
                                    scope=BotMaintenanceRecovery.Scope.GUEST,
                                    entity_key=_guest_recovery_key(int(guest.id)),
                                    now=now,
                                )
                                clearable_guest_ids.discard(int(guest.id))
                                circuit_refreshed = True
                        except GUEST_TASK_RETRY_EXCEPTIONS:
                            logger.exception("Failed to reconcile guest training %d", guest.id)
                            raise
                        except guest_missing_errors:
                            logger.info("Guest %d no longer exists during training reconciliation; skipping", guest.id)
                        except Exception as exc:
                            _record_guest_training_failure(
                                guest_id=int(guest.id),
                                error=exc,
                                now=now,
                                phase="orphan_scan",
                            )
                            logger.exception("Guest training reconciliation was isolated for guest %d", guest.id)

        if has_requeued_circuit and not circuit_refreshed and (count > 0 or due_guests):
            record_scope_circuit_success(scope=BotMaintenanceRecovery.Scope.GUEST, now=now)
        return count
    finally:
        release_best_effort_lock(
            lock_key,
            from_cache=from_cache,
            lock_token=lock_token,
            logger=logger,
            log_context="scan_guest_training",
        )


@shared_task(name="guests.complete_recruitment", bind=True, max_retries=2, default_retry_delay=30)
def complete_guest_recruitment(self, recruitment_id: int) -> str:
    from guests.models import GuestRecruitment
    from guests.services.recruitment import finalize_guest_recruitment

    try:
        recruitment = (
            GuestRecruitment.objects.select_related("manor", "manor__user", "pool").filter(pk=recruitment_id).first()
        )
        if not recruitment:
            logger.warning("GuestRecruitment %d not found", recruitment_id)
            return "not_found"

        now = timezone.now()
        # Immediate virtual-player recruitment is persisted as COMPLETED with
        # a zero-duration timestamp.  Status is the durable source of truth;
        # do not reschedule a completion task merely because a caller supplied
        # a future logical timestamp while settling the batch.
        if getattr(recruitment, "source", None) == "virtual" and getattr(recruitment, "status", None) == "completed":
            return "skipped"
        if recruitment.complete_at and recruitment.complete_at > now:
            remaining = math.ceil((recruitment.complete_at - now).total_seconds())
            if remaining > 0:
                dispatched = safe_apply_async_with_dedup(
                    complete_guest_recruitment,
                    dedup_key=f"guest:recruitment:{recruitment_id}",
                    dedup_timeout=_dedup_timeout_for_remaining(remaining),
                    args=[recruitment_id],
                    countdown=remaining,
                    defer_long_eta=True,
                    logger=logger,
                    log_message=f"guest recruitment reschedule failed: recruitment_id={recruitment_id}",
                )
                if not dispatched:
                    logger.warning(
                        "guest recruitment reschedule dispatch returned False: recruitment_id=%d — "
                        "scan_guest_recruitments fallback will handle completion",
                        recruitment_id,
                    )
                    raise TaskRescheduleError("complete_guest_recruitment调度失败")
                return "rescheduled"

        origin_completed_at = getattr(recruitment, "complete_at", None)
        finalized = finalize_guest_recruitment(recruitment, now=now, send_notification=True)
        if finalized:
            record_virtual_player_maintenance_completion(
                manor_id=getattr(recruitment, "manor_id", None),
                domain_event_kind="guest_recruitment",
                domain_object_id=int(recruitment_id),
                origin_completed_at=origin_completed_at,
            )
        return "completed" if finalized else "skipped"
    except GUEST_TASK_RETRY_EXCEPTIONS as exc:
        logger.exception("Failed to complete guest recruitment %d: %s", recruitment_id, exc)
        raise self.retry(exc=exc)


@shared_task(name="guests.scan_recruitments")
def scan_guest_recruitments(limit: int = 200) -> int:
    """
    Scan-fallback: finalize overdue guest recruitment processes.

    Primary path: each recruitment schedules a dedicated
    ``complete_guest_recruitment`` task at ``complete_at`` time.

    This periodic scan compensates for tasks that were lost, delayed, or failed
    due to broker restarts, worker crashes, or transient infrastructure errors.
    It queries for all recruitments in PENDING status whose ``complete_at`` has
    passed, processing up to *limit* recruitments per invocation.
    """
    from guests.models import GuestRecruitment
    from guests.services.recruitment import finalize_guest_recruitment

    now = timezone.now()
    qs = (
        GuestRecruitment.objects.select_related("manor", "manor__user", "pool")
        .filter(status=GuestRecruitment.Status.PENDING, complete_at__lte=now)
        .order_by("complete_at")[:limit]
    )
    count = 0
    for recruitment in qs:
        try:
            origin_completed_at = getattr(recruitment, "complete_at", None)
            finalized = finalize_guest_recruitment(recruitment, now=now, send_notification=True)
            if finalized:
                count += 1
                record_virtual_player_maintenance_completion(
                    manor_id=getattr(recruitment, "manor_id", None),
                    domain_event_kind="guest_recruitment",
                    domain_object_id=int(recruitment.id),
                    origin_completed_at=origin_completed_at,
                )
        except GUEST_TASK_RETRY_EXCEPTIONS:
            # Per-recruitment failure should not abort the scan; the next cycle
            # will retry any recruitments that were skipped.
            logger.exception("Failed to finalize guest recruitment %d", recruitment.id)
    return count


@shared_task(name="guests.cleanup_expired_recruitment_candidates")
def cleanup_expired_recruitment_candidates(limit: int = CANDIDATE_CLEANUP_BATCH_SIZE) -> int:
    """删除生成时间超过候选有效期的聚贤庄候选门客。"""
    from guests.models import RecruitmentCandidate
    from guests.services.recruitment_shared import invalidate_recruitment_hall_cache

    batch_limit = max(0, min(int(limit), CANDIDATE_CLEANUP_MAX_BATCH_SIZE))
    if batch_limit <= 0:
        return 0

    now = timezone.now()
    expire_hours = int(RECRUITMENT.CANDIDATE_EXPIRE_HOURS)
    if expire_hours <= 0:
        raise ValueError("RECRUITMENT.CANDIDATE_EXPIRE_HOURS must be positive")
    cutoff = now - timedelta(hours=expire_hours)

    expired_candidates = list(
        RecruitmentCandidate.objects.filter(created_at__lte=cutoff)
        .order_by("created_at", "id")
        .values_list("id", "manor_id")[:batch_limit]
    )
    if not expired_candidates:
        return 0

    candidate_ids = [int(candidate_id) for candidate_id, _manor_id in expired_candidates]
    manor_ids = {int(manor_id) for _candidate_id, manor_id in expired_candidates}
    deleted_count, _ = RecruitmentCandidate.objects.filter(
        id__in=candidate_ids,
        created_at__lte=cutoff,
    ).delete()

    if deleted_count:
        for manor_id in manor_ids:
            invalidate_recruitment_hall_cache(manor_id)
    return int(deleted_count)


@shared_task(name="guests.scan_passive_hp_recovery")
def scan_passive_hp_recovery(limit: int = 200) -> int:
    """
    Scan-fallback: recover HP for injured or idle guests.

    There is no per-guest primary task for passive HP recovery; this periodic
    scan is the sole mechanism.  It acts as a fallback in the sense that HP
    recovery is intentionally batched and tolerant of missed cycles -- if a
    scan cycle is skipped, guests simply wait longer and the next cycle catches
    up.  The ``last_hp_recovery_at`` timestamp ensures idempotent recovery
    regardless of scan frequency.
    """
    from gameplay.models import Building
    from guests.constants import TimeConstants
    from guests.models import Guest, GuestStatus
    from guests.services.health import recover_guest_hp_for_guest

    now = timezone.now()
    batch_limit = max(0, int(limit))
    if batch_limit <= 0:
        return 0
    cutoff = now - timedelta(seconds=TimeConstants.HP_RECOVERY_INTERVAL)
    max_hp_expr = guest_max_hp_expression()
    # 拆分为 status=INJURED 与 status=IDLE 两条等值扫描，命中 guest_hp_recovery_scan_idx 有序索引消除 filesort。
    injured_rows = list(
        Guest.objects.filter(
            status=GuestStatus.INJURED,
            last_hp_recovery_at__lte=cutoff,
        )
        .order_by("last_hp_recovery_at", "id")
        .values_list("id", "manor_id")[:batch_limit]
    )
    remaining = batch_limit - len(injured_rows)
    idle_rows: list[tuple[int, int]] = []
    if remaining > 0:
        idle_rows = list(
            Guest.objects.filter(
                status=GuestStatus.IDLE,
                last_hp_recovery_at__lte=cutoff,
                current_hp__lt=max_hp_expr,
            )
            .order_by("last_hp_recovery_at", "id")
            .values_list("id", "manor_id")[:remaining]
        )
    candidate_rows = injured_rows + idle_rows
    if not candidate_rows:
        return 0
    manor_ids = {int(manor_id) for _guest_id, manor_id in candidate_rows if manor_id is not None}
    from core.config import BuildingKeys

    bathhouse_levels = dict(
        Building.objects.filter(
            manor_id__in=manor_ids,
            building_type__key=BuildingKeys.BATHHOUSE,
        ).values_list("manor_id", "level")
    )
    import inspect

    accepts_hp_multiplier = "hp_multiplier" in inspect.signature(recover_guest_hp_for_guest).parameters
    hp_multipliers = {manor_id: 1.0 + int(bathhouse_levels.get(manor_id, 0) or 0) * 0.10 for manor_id in manor_ids}
    count = 0
    for guest_id, manor_id in candidate_rows:
        try:
            recovered = (
                recover_guest_hp_for_guest(
                    int(guest_id),
                    now=now,
                    hp_multiplier=hp_multipliers.get(int(manor_id)) if manor_id is not None else None,
                )
                if accepts_hp_multiplier
                else recover_guest_hp_for_guest(int(guest_id), now=now)
            )
            if recovered:
                count += 1
        except GUEST_TASK_RETRY_EXCEPTIONS:
            # Per-guest HP recovery failure should not abort the scan.
            logger.exception("Failed to recover passive HP for guest %d", guest_id)
    return count


@shared_task(name="guests.scan_injury_loyalty_decay")
def scan_injury_loyalty_decay(limit: int = 200) -> int:
    """结算战斗重伤门客每满三小时产生的忠诚度损失。"""
    from guests.models import Guest, GuestStatus
    from guests.services.loyalty import INJURY_LOYALTY_DECAY_INTERVAL, process_injury_loyalty_decay_for_guest

    now = timezone.now()
    cutoff = now - INJURY_LOYALTY_DECAY_INTERVAL
    guest_ids = list(
        Guest.objects.filter(
            status=GuestStatus.INJURED,
            injury_loyalty_processed_at__lte=cutoff,
            manor__bot_profile__isnull=True,
        )
        .order_by("injury_loyalty_processed_at", "id")
        .values_list("id", flat=True)[: max(0, int(limit))]
    )

    processed_count = 0
    for guest_id in guest_ids:
        try:
            if process_injury_loyalty_decay_for_guest(int(guest_id), now=now) > 0:
                processed_count += 1
        except GUEST_TASK_RETRY_EXCEPTIONS:
            logger.exception("Failed to process injury loyalty decay for guest %d", guest_id)
    return processed_count


@shared_task(name="guests.process_daily_loyalty", bind=True, max_retries=2, default_retry_delay=60)
def process_daily_loyalty(self) -> str:
    """
    处理每日门客忠诚度变化
    建议每日凌晨执行一次
    """
    import hashlib

    from django.db.models import Exists, F, OuterRef, Q
    from django.db.models.functions import Greatest, Least

    from gameplay.services.utils.messages import create_message
    from guests.models import Guest, SalaryPayment
    from guests.services.loyalty import VIRTUAL_PLAYER_GUEST_LOYALTY

    def _chunked_guest_update(
        queryset,
        *,
        chunk_size: int = 500,
        idempotency_filter: Q | None = None,
        **update_kwargs,
    ) -> int:
        total_updated = 0
        last_id = 0
        while True:
            chunk_ids = list(queryset.filter(id__gt=last_id).order_by("id").values_list("id", flat=True)[:chunk_size])
            if not chunk_ids:
                break
            update_qs = Guest.objects.filter(id__in=chunk_ids)
            if idempotency_filter is not None:
                update_qs = update_qs.filter(idempotency_filter)
            total_updated += update_qs.update(**update_kwargs)
            last_id = int(chunk_ids[-1])
            if len(chunk_ids) < chunk_size:
                break
        return total_updated

    try:
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        yesterday_start = timezone.make_aware(datetime.combine(yesterday, time.min))

        paid_yesterday_exists = Exists(SalaryPayment.objects.filter(for_date=yesterday, guest_id=OuterRef("pk")))
        virtual_normalized_count = _chunked_guest_update(
            Guest.objects.filter(manor__bot_profile__isnull=False).exclude(
                loyalty=VIRTUAL_PLAYER_GUEST_LOYALTY,
                injury_loyalty_processed_at__isnull=True,
            ),
            loyalty=VIRTUAL_PLAYER_GUEST_LOYALTY,
            loyalty_processed_for_date=today,
            injury_loyalty_processed_at=None,
        )
        unprocessed_today_filter = Q(loyalty_processed_for_date__lt=today) | Q(loyalty_processed_for_date__isnull=True)
        base_qs = Guest.objects.filter(
            unprocessed_today_filter,
            manor__bot_profile__isnull=True,
        )

        # A guest owes no salary on its creation date. The first loyalty
        # settlement after recruitment therefore records processing without a
        # gain or loss; normal salary-based settlement starts the next day.
        creation_day_exempt_qs = base_qs.filter(created_at__gte=yesterday_start)
        salary_eligible_qs = base_qs.filter(created_at__lt=yesterday_start)

        paid_qs = salary_eligible_qs.filter(paid_yesterday_exists)
        unpaid_qs = salary_eligible_qs.filter(~paid_yesterday_exists)

        increased_count = _chunked_guest_update(
            paid_qs,
            idempotency_filter=unprocessed_today_filter,
            loyalty=Least(100, F("loyalty") + 1),
            loyalty_processed_for_date=today,
        )
        decreased_count = _chunked_guest_update(
            unpaid_qs,
            idempotency_filter=unprocessed_today_filter,
            loyalty=Greatest(0, F("loyalty") - 1),
            loyalty_processed_for_date=today,
        )
        exempt_count = _chunked_guest_update(
            creation_day_exempt_qs,
            idempotency_filter=unprocessed_today_filter,
            loyalty_processed_for_date=today,
        )

        # 处理叛逃：仅对未支付工资且 loyalty < 30 的候选做抽样，再对命中者逐个处理。
        # 说明：概率逻辑必须在 Python 侧执行，避免 DB 随机函数带来不可控性能和可重复性问题。
        defection_count = 0
        batch: list[int] = []

        # NOTE: `paid_qs`/`unpaid_qs` are derived from `base_qs` which filters by
        # `loyalty_processed_for_date < today`. After the bulk updates above,
        # those querysets would become empty if evaluated again.
        # So for defections we re-select candidates by `loyalty_processed_for_date=today`.
        defection_candidate_ids = (
            Guest.objects.filter(
                created_at__lt=yesterday_start,
                loyalty_processed_for_date=today,
                loyalty__lt=30,
                manor__bot_profile__isnull=True,
            )
            .filter(~paid_yesterday_exists)
            .exclude(template__key__in=CUSTOM_GUEST_TEMPLATE_KEYS)
            .values_list("id", flat=True)
        )

        for guest_id in defection_candidate_ids.iterator(chunk_size=DEFECTION_QUERY_CHUNK_SIZE):
            guest_id_int = int(guest_id)
            if _should_defect(guest_id_int, today, probability=DEFECTION_PROBABILITY, hasher=hashlib.sha256):
                batch.append(guest_id_int)
                if len(batch) >= DEFECTION_BATCH_SIZE:
                    defection_count += _process_defection_batch(batch, create_message=create_message)
                    batch = []

        if batch:
            defection_count += _process_defection_batch(batch, create_message=create_message)

        updated_count = virtual_normalized_count + increased_count + decreased_count + exempt_count
        return f"处理了 {updated_count} 个门客的忠诚度，{defection_count} 个门客叛逃"
    except GUEST_TASK_RETRY_EXCEPTIONS as exc:
        logger.exception("Failed to process daily loyalty: %s", exc)
        raise self.retry(exc=exc)


def _should_defect(guest_id: int, date_value, *, probability: float, hasher) -> bool:
    payload = f"{date_value.isoformat()}:{int(guest_id)}".encode("utf-8")
    digest = hasher(payload).digest()
    value = int.from_bytes(digest[:8], "big") / 2**64
    return value < float(probability)


def _build_defection_message_payload(guest, *, returned_to_wild: bool = False) -> dict:
    rarity_display = guest.template.get_rarity_display()
    unique_note = "\n- 去向：全服唯一门客已重归在野" if returned_to_wild else ""
    return {
        "manor": guest.manor,
        "kind": "system",
        "title": "【门客叛逃】门客离开了庄园",
        "body": (
            f"由于长期未支付工资，您的门客 {guest.display_name}（等级{guest.level}）"
            f"对您失去了信任，已经离开了庄园。\n\n"
            f"门客信息：\n"
            f"- 名称：{guest.display_name}\n"
            f"- 等级：{guest.level}\n"
            f"- 稀有度：{rarity_display}\n"
            f"- 叛逃时忠诚度：{guest.loyalty}"
            f"{unique_note}\n\n"
            f"提示：请及时支付门客工资以保持他们的忠诚。"
        ),
    }


def _process_defection_batch(guest_ids: list[int], *, create_message: Callable) -> int:
    from core.utils.db_locks import self_lock_targets
    from gameplay.models import Manor, SeasonExpedition
    from guests.models import GearItem, Guest, GuestDefection, WorldUniqueGuest

    lock_targets = self_lock_targets()
    defection_count = 0
    for guest_id in guest_ids:
        try:
            message_payload = None
            processed = False

            with transaction.atomic():
                # 先只读定位父行，严格遵守 Manor -> WorldUniqueGuest -> Guest 锁序。
                meta = (
                    Guest.objects.filter(id=guest_id)
                    .values("manor_id", "template_id", "template__is_world_unique")
                    .first()
                )
                if meta is None or meta["manor_id"] is None:
                    continue
                locked_manor = Manor.objects.select_for_update().filter(pk=meta["manor_id"]).first()
                if locked_manor is None:
                    continue

                is_unique_candidate = bool(meta["template__is_world_unique"]) or (
                    WorldUniqueGuest.objects.filter(owner_guest_id=guest_id).exists()
                )
                if is_unique_candidate:
                    WorldUniqueGuest.objects.select_for_update(of=lock_targets).filter(
                        template_id=meta["template_id"]
                    ).first()

                guest = (
                    Guest.objects.select_for_update(of=lock_targets)
                    .select_related("template")
                    .filter(id=guest_id, manor_id=locked_manor.pk)
                    .first()
                )
                if guest is None:
                    continue
                if is_custom_guest(guest):
                    continue
                # 处于出征/打工/竞技或活跃任务/踢馆/赛季占用中的门客延迟叛逃至归队后处理。
                from guests.models import GuestStatus
                from guests.services.status import collect_injury_recovery_occupied_guest_ids

                if guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED, GuestStatus.VACATION}:
                    continue
                if collect_injury_recovery_occupied_guest_ids(locked_manor.pk, [guest.pk]):
                    continue
                if SeasonExpedition.objects.filter(guests=guest).exclude(status="completed").exists():
                    continue
                guest.manor = locked_manor
                unique_defection = is_world_unique_guest(guest) or is_unique_candidate

                defection, created = GuestDefection.objects.get_or_create(
                    guest_id=guest.id,
                    defaults={
                        "manor": locked_manor,
                        "guest_name": guest.display_name,
                        "guest_level": guest.level,
                        "guest_rarity": guest.rarity,
                        "loyalty_at_defection": guest.loyalty,
                    },
                )
                if not created:
                    logger.warning(
                        "Guest defection already recorded; deleting lingering guest record: "
                        "guest_id=%d defection_id=%d",
                        guest.id,
                        defection.id,
                    )

                returned_to_wild = False
                if unique_defection:
                    released = release_world_unique_guest_after_defection(
                        locked_manor,
                        guest_id=guest.pk,
                        template_key=guest.template.key,
                    )
                    if released is not None:
                        returned_to_wild = True
                    else:
                        # 兜底清理没有对应 SERVING 唯一状态行的孤立记录，避免阻塞叛逃。
                        GearItem.objects.filter(guest_id=guest.pk).delete()
                        guest.delete()
                else:
                    # 门客叛逃时销毁其身上穿戴的装备，避免触发 SET_NULL 留下仓库不可见的孤儿装备。
                    GearItem.objects.filter(guest_id=guest.pk).delete()
                    guest.delete()

                if created:
                    # 根据实际唯一释放结果构建邮件，避免孤立记录兜底删除时误报“已重归在野”。
                    message_payload = _build_defection_message_payload(
                        guest,
                        returned_to_wild=returned_to_wild,
                    )
                processed = True

            if message_payload is not None:
                try:
                    create_message(**message_payload)
                except GUEST_DEFECTION_MESSAGE_EXCEPTIONS:
                    logger.exception("Failed to send defection message for guest %d", guest_id)

            if processed:
                defection_count += 1
        except GUEST_TASK_RETRY_EXCEPTIONS:
            # Per-guest defection failure should not abort the batch; the guest
            # will remain with low loyalty and be retried on the next daily run.
            logger.exception("Failed to process defection for guest %d", guest_id)

    return defection_count
