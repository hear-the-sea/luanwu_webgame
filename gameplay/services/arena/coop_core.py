from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import DatabaseError, transaction
from django.utils import timezone

from battle.replay_audit import audit_battle_replay_metadata
from core.exceptions import (
    ArenaCancellationError,
    ArenaEntryStateError,
    ArenaParticipationLimitError,
    GameError,
    InvalidBattleSnapshotError,
)
from core.utils.db_locks import self_lock_targets
from gameplay.models import ArenaCoopEntry, ArenaCoopEvent, Manor
from gameplay.services.utils.messages import create_message

from . import helpers as _arena_helpers
from .coop_battle import resolve_boss_initial_hp
from .coop_battle import run_coop_battle_locked as _run_coop_battle_locked
from .coop_battle import simulate_coop_battle_off_lock
from .coop_lifecycle import (
    deduct_registration_silver_locked,
    get_or_create_recruiting_event_locked,
    load_selected_guests_locked,
    release_entry_guest_statuses,
    sync_daily_counter_locked,
    update_daily_counter_locked,
    upsert_entry_with_snapshots_locked,
)
from .coop_rules import load_arena_coop_rules
from .coop_settlement import settle_coop_event_locked
from .lifecycle_helpers import move_coop_event_to_preparing_locked
from .low_population_policy import new_event_wait_seconds
from .replay import ensure_coop_event_replay_metadata
from .snapshots import load_entry_guests
from .virtual_fill_service import observe_fill_service_locked
from .virtual_reserve_demand import delete_virtual_demands_for_coop_events, queue_virtual_reserve_reconcile
from .virtual_reserve_pool import release_virtual_reserve_member_for_manor
from .virtual_reserve_reconcile import reconcile_coop_demand_locked

logger = logging.getLogger(__name__)
_DEFAULT_RUN_COOP_BATTLE_LOCKED = _run_coop_battle_locked

_load_positive_int_setting = _arena_helpers.load_positive_int_setting
_normalize_guest_ids = _arena_helpers.normalize_guest_ids
_today_bounds = _arena_helpers.today_bounds
_today_local_date = _arena_helpers.today_local_date


ARENA_COOP_RULES = load_arena_coop_rules()
ARENA_COOP_PLAYER_LIMIT = _load_positive_int_setting(
    "ARENA_COOP_PLAYER_LIMIT",
    ARENA_COOP_RULES["registration"]["player_limit"],
    minimum=2,
)
ARENA_COOP_MAX_GUESTS_PER_ENTRY = _load_positive_int_setting(
    "ARENA_COOP_MAX_GUESTS_PER_ENTRY",
    ARENA_COOP_RULES["registration"]["guest_limit_per_entry"],
    minimum=1,
)
ARENA_COOP_DAILY_PARTICIPATION_LIMIT = _load_positive_int_setting(
    "ARENA_COOP_DAILY_PARTICIPATION_LIMIT",
    ARENA_COOP_RULES["registration"]["daily_participation_limit"],
    minimum=1,
)
ARENA_COOP_PREPARE_DURATION_SECONDS = _load_positive_int_setting(
    "ARENA_COOP_PREPARE_DURATION_SECONDS",
    ARENA_COOP_RULES["registration"]["prepare_duration_seconds"],
    minimum=1,
)
ARENA_COOP_VIRTUAL_FILL_WAIT_SECONDS = int(ARENA_COOP_RULES["runtime"]["virtual_fill_wait_seconds"])
ARENA_COOP_COMPLETED_RETENTION_SECONDS = int(ARENA_COOP_RULES["runtime"]["completed_retention_seconds"])
ARENA_COOP_MINIMUM_SHARE_BPS = int(ARENA_COOP_RULES["contribution"]["minimum_share_bps"])
ARENA_COOP_REGISTRATION_SILVER_COST = int(ARENA_COOP_RULES["registration"]["registration_silver_cost"])
ARENA_COOP_RECRUITING_LOCK_KEY = str(ARENA_COOP_RULES["registration"]["recruiting_lock_key"])
ARENA_COOP_RECRUITING_LOCK_TIMEOUT = _load_positive_int_setting(
    "ARENA_COOP_RECRUITING_LOCK_TIMEOUT",
    ARENA_COOP_RULES["registration"]["recruiting_lock_timeout"],
    minimum=1,
)


def refresh_arena_coop_constants() -> None:
    global ARENA_COOP_RULES
    global ARENA_COOP_PLAYER_LIMIT
    global ARENA_COOP_MAX_GUESTS_PER_ENTRY
    global ARENA_COOP_DAILY_PARTICIPATION_LIMIT
    global ARENA_COOP_PREPARE_DURATION_SECONDS
    global ARENA_COOP_VIRTUAL_FILL_WAIT_SECONDS
    global ARENA_COOP_COMPLETED_RETENTION_SECONDS
    global ARENA_COOP_MINIMUM_SHARE_BPS
    global ARENA_COOP_REGISTRATION_SILVER_COST
    global ARENA_COOP_RECRUITING_LOCK_KEY
    global ARENA_COOP_RECRUITING_LOCK_TIMEOUT

    ARENA_COOP_RULES = load_arena_coop_rules()
    ARENA_COOP_PLAYER_LIMIT = _load_positive_int_setting(
        "ARENA_COOP_PLAYER_LIMIT",
        ARENA_COOP_RULES["registration"]["player_limit"],
        minimum=2,
    )
    ARENA_COOP_MAX_GUESTS_PER_ENTRY = _load_positive_int_setting(
        "ARENA_COOP_MAX_GUESTS_PER_ENTRY",
        ARENA_COOP_RULES["registration"]["guest_limit_per_entry"],
        minimum=1,
    )
    ARENA_COOP_DAILY_PARTICIPATION_LIMIT = _load_positive_int_setting(
        "ARENA_COOP_DAILY_PARTICIPATION_LIMIT",
        ARENA_COOP_RULES["registration"]["daily_participation_limit"],
        minimum=1,
    )
    ARENA_COOP_PREPARE_DURATION_SECONDS = _load_positive_int_setting(
        "ARENA_COOP_PREPARE_DURATION_SECONDS",
        ARENA_COOP_RULES["registration"]["prepare_duration_seconds"],
        minimum=1,
    )
    ARENA_COOP_VIRTUAL_FILL_WAIT_SECONDS = int(ARENA_COOP_RULES["runtime"]["virtual_fill_wait_seconds"])
    ARENA_COOP_COMPLETED_RETENTION_SECONDS = int(ARENA_COOP_RULES["runtime"]["completed_retention_seconds"])
    ARENA_COOP_MINIMUM_SHARE_BPS = int(ARENA_COOP_RULES["contribution"]["minimum_share_bps"])
    ARENA_COOP_REGISTRATION_SILVER_COST = int(ARENA_COOP_RULES["registration"]["registration_silver_cost"])
    ARENA_COOP_RECRUITING_LOCK_KEY = str(ARENA_COOP_RULES["registration"]["recruiting_lock_key"])
    ARENA_COOP_RECRUITING_LOCK_TIMEOUT = _load_positive_int_setting(
        "ARENA_COOP_RECRUITING_LOCK_TIMEOUT",
        ARENA_COOP_RULES["registration"]["recruiting_lock_timeout"],
        minimum=1,
    )


@dataclass(frozen=True)
class ArenaCoopRegistrationResult:
    entry: ArenaCoopEntry
    event: ArenaCoopEvent
    moved_to_preparing: bool
    entry_count: int


def register_arena_coop_entry(manor: Manor, guest_ids: Iterable[int]) -> ArenaCoopRegistrationResult:
    error_cleanup_callbacks: list[Callable[[], None]] = []
    try:
        with transaction.atomic():
            return _register_arena_coop_entry_locked(
                manor,
                guest_ids,
                error_cleanup_callbacks=error_cleanup_callbacks,
            )
    except BaseException:
        for cleanup in error_cleanup_callbacks:
            cleanup()
        raise


def _register_arena_coop_entry_locked(
    manor: Manor,
    guest_ids: Iterable[int],
    *,
    error_cleanup_callbacks: list[Callable[[], None]],
) -> ArenaCoopRegistrationResult:
    selected_guest_ids = _normalize_guest_ids(guest_ids, max_guests_per_entry=ARENA_COOP_MAX_GUESTS_PER_ENTRY)
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)

    if (
        sync_daily_counter_locked(
            locked_manor,
            today_local_date_fn=_today_local_date,
            today_bounds_fn=_today_bounds,
        )
        >= ARENA_COOP_DAILY_PARTICIPATION_LIMIT
    ):
        raise ArenaParticipationLimitError(
            ARENA_COOP_DAILY_PARTICIPATION_LIMIT,
            message=f"每日最多参加 {ARENA_COOP_DAILY_PARTICIPATION_LIMIT} 次围攻光明顶",
        )

    if ArenaCoopEntry.objects.filter(
        manor=locked_manor,
        status=ArenaCoopEntry.Status.REGISTERED,
        event__status__in=[
            ArenaCoopEvent.Status.RECRUITING,
            ArenaCoopEvent.Status.PREPARING,
            ArenaCoopEvent.Status.RUNNING,
        ],
    ).exists():
        raise ArenaEntryStateError("你已有进行中的围攻光明顶报名，请等待本场结束")

    selected_guests = load_selected_guests_locked(locked_manor, selected_guest_ids)
    deduct_registration_silver_locked(locked_manor, silver_cost=ARENA_COOP_REGISTRATION_SILVER_COST)
    event = get_or_create_recruiting_event_locked(
        player_limit=ARENA_COOP_PLAYER_LIMIT,
        guest_limit_per_entry=ARENA_COOP_MAX_GUESTS_PER_ENTRY,
        prepare_duration_seconds=ARENA_COOP_PREPARE_DURATION_SECONDS,
        base_rules=ARENA_COOP_RULES,
        recruiting_lock_key=ARENA_COOP_RECRUITING_LOCK_KEY,
        recruiting_lock_timeout=ARENA_COOP_RECRUITING_LOCK_TIMEOUT,
        resolve_boss_initial_hp_fn=resolve_boss_initial_hp,
        virtual_fill_wait_seconds=new_event_wait_seconds("coop", ARENA_COOP_VIRTUAL_FILL_WAIT_SECONDS),
        error_cleanup_callbacks=error_cleanup_callbacks,
    )
    observe_fill_service_locked(event=event, mode="coop", phase="before_registration")
    entry = upsert_entry_with_snapshots_locked(event, locked_manor, selected_guests)
    entry_count = event.entries.filter(status=ArenaCoopEntry.Status.REGISTERED).count()
    current_time = timezone.now()
    demand = reconcile_coop_demand_locked(
        event,
        now=current_time,
        reevaluate_members=False,
    )
    observe_fill_service_locked(event=event, mode="coop", now=current_time, phase="registration")
    moved_to_preparing = False
    if entry_count >= event.player_limit:
        moved_to_preparing = move_coop_event_to_preparing_locked(event, now=current_time)
    if demand is not None and event.status == ArenaCoopEvent.Status.RECRUITING:
        transaction.on_commit(lambda: queue_virtual_reserve_reconcile("coop", event.id))
    update_daily_counter_locked(
        locked_manor,
        delta=1,
        today_local_date_fn=_today_local_date,
        today_bounds_fn=_today_bounds,
    )
    return ArenaCoopRegistrationResult(
        entry=entry,
        event=event,
        moved_to_preparing=moved_to_preparing,
        entry_count=entry_count,
    )


def _lock_coop_cancellation_context(
    manor_id: int,
) -> tuple[Manor, ArenaCoopEntry, ArenaCoopEvent]:
    locked_manor = Manor.objects.select_for_update().get(pk=manor_id)
    identity = (
        ArenaCoopEntry.objects.filter(
            manor=locked_manor,
            status=ArenaCoopEntry.Status.REGISTERED,
            event__status__in=[
                ArenaCoopEvent.Status.RECRUITING,
                ArenaCoopEvent.Status.PREPARING,
                ArenaCoopEvent.Status.RUNNING,
            ],
        )
        .order_by("-joined_at", "-id")
        .values_list("id", "event_id")
        .first()
    )
    if identity is None:
        raise ArenaCancellationError("当前没有可撤销的围攻光明顶报名")

    entry_id, event_id = identity
    event = ArenaCoopEvent.objects.select_for_update().get(pk=event_id)
    entry = (
        ArenaCoopEntry.objects.select_for_update()
        .filter(
            pk=entry_id,
            manor=locked_manor,
            status=ArenaCoopEntry.Status.REGISTERED,
        )
        .first()
    )
    if entry is None:
        raise ArenaCancellationError("当前没有可撤销的围攻光明顶报名")
    return locked_manor, entry, event


@transaction.atomic
def cancel_arena_coop_entry(manor: Manor) -> int:
    locked_manor, entry, event = _lock_coop_cancellation_context(manor.pk)
    if event.status != ArenaCoopEvent.Status.RECRUITING:
        raise ArenaCancellationError("活动已开战，当前不可撤销报名")

    current_time = timezone.now()
    entry.status = ArenaCoopEntry.Status.CANCELLED
    entry.cancelled_at = current_time
    entry.save(update_fields=["status", "cancelled_at"])
    release_entry_guest_statuses(entry)
    if entry.source == ArenaCoopEntry.Source.VIRTUAL:
        release_virtual_reserve_member_for_manor(entry.manor_id)
    update_daily_counter_locked(
        locked_manor,
        delta=-1,
        today_local_date_fn=_today_local_date,
        today_bounds_fn=_today_bounds,
    )
    reconcile_coop_demand_locked(event, now=current_time, reevaluate_members=False)
    observe_fill_service_locked(event=event, mode="coop", now=current_time, phase="cancellation")
    transaction.on_commit(lambda: queue_virtual_reserve_reconcile("coop", event.id))
    return 1


def _cancel_invalid_coop_entry_locked(
    entry: ArenaCoopEntry,
    *,
    event: ArenaCoopEvent,
    now: datetime,
    error: InvalidBattleSnapshotError,
) -> None:
    entry.status = ArenaCoopEntry.Status.CANCELLED
    entry.cancelled_at = now
    entry.save(update_fields=["status", "cancelled_at"])
    release_entry_guest_statuses(entry)
    if entry.source == ArenaCoopEntry.Source.VIRTUAL:
        release_virtual_reserve_member_for_manor(entry.manor_id)
    if entry.source == ArenaCoopEntry.Source.PLAYER:
        update_daily_counter_locked(
            entry.manor,
            delta=-1,
            today_local_date_fn=_today_local_date,
            today_bounds_fn=_today_bounds,
        )
    logger.warning(
        "arena_coop_entry_cancelled_invalid_snapshot: event_id=%s entry_id=%s error=%s",
        event.pk,
        entry.pk,
        error,
        extra={
            "event": "arena_coop_entry_cancelled_invalid_snapshot",
            "event_id": event.pk,
            "entry_id": entry.pk,
            "entry_source": entry.source,
            "failure_reason": "invalid_guest_snapshot",
            "source_status": ArenaCoopEntry.Status.REGISTERED,
            "target_status": ArenaCoopEntry.Status.CANCELLED,
            "base_seed": event.base_seed,
            "rng_version": event.rng_version,
            "battle_engine_version": event.battle_engine_version,
        },
    )


def _validate_coop_entries_locked(
    event: ArenaCoopEvent,
    entries: list[ArenaCoopEntry],
    *,
    now: datetime,
) -> list[ArenaCoopEntry]:
    valid_entries: list[ArenaCoopEntry] = []
    for entry in entries:
        try:
            guests = load_entry_guests(
                entry,
                max_guests_per_entry=event.guest_limit_per_entry,
            )
            if not guests:
                raise InvalidBattleSnapshotError(
                    "共斗报名缺少有效门客快照",
                    snapshot_kind="arena_guest_snapshot",
                    field_name="entry_guests",
                )
        except InvalidBattleSnapshotError as exc:
            _cancel_invalid_coop_entry_locked(entry, event=event, now=now, error=exc)
            continue
        valid_entries.append(entry)
    return valid_entries


def _handle_insufficient_coop_entries_locked(
    event: ArenaCoopEvent,
    entries: list[ArenaCoopEntry],
    *,
    now: datetime,
) -> None:
    recruiting_conflict = (
        ArenaCoopEvent.objects.filter(status=ArenaCoopEvent.Status.RECRUITING).exclude(pk=event.pk).exists()
    )
    if recruiting_conflict or not entries:
        for entry in entries:
            entry.status = ArenaCoopEntry.Status.CANCELLED
            entry.cancelled_at = now
            entry.save(update_fields=["status", "cancelled_at"])
            release_entry_guest_statuses(entry)
            if entry.source == ArenaCoopEntry.Source.VIRTUAL:
                release_virtual_reserve_member_for_manor(entry.manor_id)
            if entry.source == ArenaCoopEntry.Source.PLAYER:
                update_daily_counter_locked(
                    entry.manor,
                    delta=-1,
                    today_local_date_fn=_today_local_date,
                    today_bounds_fn=_today_bounds,
                )
        event.status = ArenaCoopEvent.Status.CANCELLED
        event.prepare_ends_at = None
        event.ended_at = now
        event.save(update_fields=["status", "prepare_ends_at", "ended_at", "updated_at"])
        observe_fill_service_locked(event=event, mode="coop", now=now, phase="cancellation")
        return

    event.status = ArenaCoopEvent.Status.RECRUITING
    event.prepare_ends_at = None
    event.virtual_fill_completed = False
    event.virtual_fill_at = now + timedelta(
        seconds=max(1, new_event_wait_seconds("coop", ARENA_COOP_VIRTUAL_FILL_WAIT_SECONDS))
    )
    event.save(
        update_fields=[
            "status",
            "prepare_ends_at",
            "virtual_fill_completed",
            "virtual_fill_at",
            "updated_at",
        ]
    )
    reconcile_coop_demand_locked(event, now=now)
    observe_fill_service_locked(event=event, mode="coop", now=now, phase="reopening")
    transaction.on_commit(lambda: queue_virtual_reserve_reconcile("coop", event.pk))


def run_due_arena_coop_events(*, now: datetime | None = None, limit: int = 20) -> int:
    current_time = now or timezone.now()
    candidate_ids = list(
        ArenaCoopEvent.objects.filter(
            status=ArenaCoopEvent.Status.PREPARING,
            prepare_ends_at__lte=current_time,
        )
        .order_by("prepare_ends_at", "id")
        .values_list("id", flat=True)[: max(1, int(limit))]
    )
    processed = 0
    can_presimulate = _run_coop_battle_locked is _DEFAULT_RUN_COOP_BATTLE_LOCKED

    for event_id in candidate_ids:
        if not ensure_coop_event_replay_metadata(event_id):
            continue

        # 锁外预模拟：利用已冻结的报名快照与已持久化的 base_seed 跑完战斗，
        # 避免持 5 名玩家 Manor 行锁执行完整模拟。
        pre_simulated_report = None
        expected_entry_ids: list[int] | None = None
        if can_presimulate:
            pre_event = ArenaCoopEvent.objects.filter(pk=event_id).first()
            if (
                pre_event is not None
                and pre_event.status == ArenaCoopEvent.Status.PREPARING
                and pre_event.prepare_ends_at
                and pre_event.prepare_ends_at <= current_time
            ):
                pre_entries = list(
                    pre_event.entries.filter(status=ArenaCoopEntry.Status.REGISTERED)
                    .select_related("manor")
                    .order_by("joined_at", "id")
                )
                if len(pre_entries) >= pre_event.player_limit:
                    try:
                        pre_simulated_report = simulate_coop_battle_off_lock(pre_event, pre_entries)
                        if hasattr(pre_simulated_report, "prepare_rounds_for_storage"):
                            pre_simulated_report.prepare_rounds_for_storage()
                        expected_entry_ids = [entry.pk for entry in pre_entries]
                    except (InvalidBattleSnapshotError, GameError, DatabaseError):
                        logger.debug(
                            "arena coop off-lock presimulation skipped for event_id=%s", event_id, exc_info=True
                        )
                        pre_simulated_report = None
                        expected_entry_ids = None

        with transaction.atomic():
            manor_ids = list(
                ArenaCoopEntry.objects.filter(
                    event_id=event_id,
                    status=ArenaCoopEntry.Status.REGISTERED,
                )
                .order_by("manor_id")
                .values_list("manor_id", flat=True)
            )
            list(Manor.objects.select_for_update().filter(pk__in=manor_ids).order_by("pk"))
            locked_event = ArenaCoopEvent.objects.select_for_update().filter(pk=event_id).first()
            if not locked_event:
                continue
            if locked_event.status != ArenaCoopEvent.Status.PREPARING:
                continue
            if not locked_event.prepare_ends_at or locked_event.prepare_ends_at > current_time:
                continue

            registered_entries = list(
                locked_event.entries.select_for_update(of=self_lock_targets())
                .filter(status=ArenaCoopEntry.Status.REGISTERED)
                .select_related("manor")
                .order_by("joined_at", "id")
            )
            registered_entries = _validate_coop_entries_locked(
                locked_event,
                registered_entries,
                now=current_time,
            )
            if len(registered_entries) < locked_event.player_limit:
                _handle_insufficient_coop_entries_locked(
                    locked_event,
                    registered_entries,
                    now=current_time,
                )
                continue

            locked_event.status = ArenaCoopEvent.Status.RUNNING
            locked_event.started_at = current_time
            locked_event.save(update_fields=["status", "started_at", "updated_at"])

            if (
                pre_simulated_report is not None
                and expected_entry_ids is not None
                and [entry.pk for entry in registered_entries] == expected_entry_ids
            ):
                pre_simulated_report.manor = registered_entries[0].manor
                pre_simulated_report.save(force_insert=True)
                report = pre_simulated_report
            else:
                report = _run_coop_battle_locked(locked_event, current_time)
            audit_battle_replay_metadata(
                locked_event,
                report,
                logger=logger,
                activity_kind="arena_coop_event",
            )
            from gameplay.services.qixi_magpie import record_qixi_magpie_progress_from_report

            record_qixi_magpie_progress_from_report(
                report,
                source_key=(
                    f"battle_report:{report.pk}" if getattr(report, "pk", None) else f"arena_coop:{locked_event.pk}"
                ),
                owner_entry_manor_map={int(entry.pk): int(entry.manor_id) for entry in registered_entries},
                allowed_sides=("attacker",),
            )
            settle_coop_event_locked(
                locked_event,
                report,
                registered_entries,
                current_time,
                base_rules=ARENA_COOP_RULES,
                logger=logger,
                create_message_fn=create_message,
            )
            processed += 1

    return processed


def cleanup_expired_arena_coop_events(*, now: datetime, grace_seconds: int, limit: int = 50) -> int:
    retention_seconds = max(0, int(grace_seconds))
    cutoff_time = now - timedelta(seconds=retention_seconds)
    with transaction.atomic():
        stale_ids = list(
            ArenaCoopEvent.objects.select_for_update()
            .filter(
                status__in=[
                    ArenaCoopEvent.Status.COMPLETED,
                    ArenaCoopEvent.Status.CANCELLED,
                ],
                ended_at__isnull=False,
                ended_at__lte=cutoff_time,
            )
            .order_by("ended_at", "id")
            .values_list("id", flat=True)[: max(1, int(limit))]
        )
        if not stale_ids:
            return 0

        delete_virtual_demands_for_coop_events(stale_ids)
        ArenaCoopEvent.objects.filter(id__in=stale_ids).delete()
    return len(stale_ids)
