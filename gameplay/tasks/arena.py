from __future__ import annotations

import logging
from datetime import datetime
from time import monotonic

from celery import shared_task
from django.conf import settings
from django.utils import timezone

import gameplay.services.arena.coop_core as arena_coop_core
import gameplay.services.arena.trial_core as arena_trial_core
import gameplay.services.arena.wheel_core as arena_wheel_core
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.services.arena.core import cleanup_expired_tournaments, run_due_arena_rounds, start_ready_tournaments
from gameplay.services.arena.virtual_fill_service import collect_fill_service_outcomes, observe_fill_service
from gameplay.services.arena.virtual_reserve_demand import wake_active_arena_demands_for_population_region
from gameplay.services.arena.virtual_reserve_observability import (
    ARENA_SHORTAGE_METRIC_RETRY_MAX_ATTEMPTS,
    is_retryable_arena_shortage_metric_error,
    prepare_arena_shortage_observation_snapshot,
    queue_arena_shortage_metric_retry,
    record_arena_shortage_metric_failure,
    record_arena_shortage_observation,
)
from gameplay.services.arena.virtual_reserve_pool import grow_due_virtual_reserves, replenish_virtual_reserve
from gameplay.services.arena.virtual_reserve_reconcile import reconcile_coop_demand, reconcile_tournament_demand
from gameplay.services.arena.virtual_reserve_scan import scan_virtual_reserve_demands

logger = logging.getLogger(__name__)


@shared_task(name="gameplay.scan_arena_rings")
def scan_arena_rings() -> dict[str, int]:
    from gameplay.services.arena.ring import refresh_due_rings

    return {"expired_tenures": refresh_due_rings()}


@shared_task(name="gameplay.settle_arena_trial_cycles")
def settle_arena_trial_cycles_task() -> dict[str, int]:
    """结算已到期的单人演武秘境双周周期。"""
    return {"settled_cycles": arena_trial_core.settle_due_arena_trial_cycles()}


@shared_task(name="gameplay.settle_arena_ladder_daily")
def settle_arena_ladder_daily_task() -> dict[str, object]:
    """每日 0 点及周期补偿结算群雄逐鹿上一自然日段位奖励。"""
    from gameplay.services.arena.ladder_settlement import settle_arena_ladder_daily

    return settle_arena_ladder_daily()


@shared_task(name="gameplay.settle_arena_ladder_seasons")
def settle_arena_ladder_seasons_task() -> dict[str, int]:
    """结算已到期的 45 天群雄逐鹿赛季并软重置开启新赛季。"""
    from gameplay.services.arena.ladder_settlement import settle_expired_ladder_seasons

    return settle_expired_ladder_seasons()


@shared_task(name="gameplay.sync_arena_ladder_virtual_players")
def sync_arena_ladder_virtual_players_task() -> dict[str, int]:
    """同步群雄逐鹿 500 名虚拟玩家池、真人分位成长进度与轻量 Bot 间对决。"""
    from gameplay.services.arena.ladder_virtual import sync_arena_ladder_virtual_pool

    return sync_arena_ladder_virtual_pool()


@shared_task(name="gameplay.scan_arena_tournaments")
def scan_arena_tournaments(limit: int = 20) -> dict[str, int]:
    started = 0
    processed = 0
    cleaned = 0
    failed_stages: list[str] = []

    try:
        started = start_ready_tournaments(limit=limit)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena tournament start scan failed")
        failed_stages.append("start_ready_tournaments")

    try:
        processed = run_due_arena_rounds(limit=limit)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena tournament round scan failed")
        failed_stages.append("run_due_arena_rounds")

    try:
        cleaned = cleanup_expired_tournaments(limit=max(20, int(limit)))
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena tournament cleanup failed")
        failed_stages.append("cleanup_expired_tournaments")

    if failed_stages:
        raise RuntimeError(f"arena scan failed stages: {', '.join(failed_stages)}")

    return {
        "started": int(started),
        "processed_rounds": int(processed),
        "cleaned_tournaments": int(cleaned),
    }


@shared_task(name="gameplay.scan_arena_coop_events")
def scan_arena_coop_events(limit: int = 20) -> dict[str, int]:
    processed_coop = 0
    cleaned_coop = 0
    failed_stages: list[str] = []

    try:
        processed_coop = arena_coop_core.run_due_arena_coop_events(limit=limit)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena coop scan failed")
        failed_stages.append("run_due_arena_coop_events")

    try:
        cleaned_coop = arena_coop_core.cleanup_expired_arena_coop_events(
            now=timezone.now(),
            grace_seconds=arena_coop_core.ARENA_COOP_COMPLETED_RETENTION_SECONDS,
            limit=max(20, int(limit)),
        )
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena coop cleanup failed")
        failed_stages.append("cleanup_expired_arena_coop_events")

    if failed_stages:
        raise RuntimeError(f"arena coop scan failed stages: {', '.join(failed_stages)}")

    return {
        "processed_coop_events": int(processed_coop),
        "cleaned_coop_events": int(cleaned_coop),
    }


@shared_task(name="gameplay.scan_arena_wheel_events")
def scan_arena_wheel_events(limit: int = 20) -> dict[str, int]:
    processed = 0
    try:
        processed = arena_wheel_core.run_due_arena_wheel_events(limit=limit)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena wheel scan failed")
        raise RuntimeError("arena wheel scan failed")
    return {"processed_wheel_events": int(processed)}


@shared_task(name="gameplay.cleanup_arena_wheel_events")
def cleanup_arena_wheel_events(limit: int = 50) -> dict[str, int]:
    try:
        cleaned = arena_wheel_core.cleanup_expired_arena_wheel_events(
            now=timezone.now(),
            grace_seconds=arena_wheel_core.ARENA_WHEEL_COMPLETED_RETENTION_SECONDS,
            limit=max(1, int(limit)),
        )
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena wheel cleanup failed")
        raise RuntimeError("arena wheel cleanup failed")

    return {"cleaned_wheel_events": int(cleaned)}


@shared_task(name="gameplay.reconcile_arena_virtual_reserve")
def reconcile_arena_virtual_reserve(mode: str, event_id: int) -> dict[str, int]:
    if mode == "tournament":
        demand = reconcile_tournament_demand(event_id)
    elif mode == "coop":
        demand = reconcile_coop_demand(event_id)
    else:
        raise ValueError(f"unsupported arena virtual reserve mode: {mode}")
    observe_fill_service(mode=mode, event_id=event_id, phase="reconcile")
    if demand is None:
        return {"reconciled": 0, "ready": 0, "training": 0}
    result = replenish_virtual_reserve(demand.id)
    return {
        "reconciled": 1,
        "ready": int(result.ready_count),
        "training": int(result.training_count),
    }


@shared_task(name="gameplay.wake_active_arena_demands_for_population_region")
def wake_active_arena_demands_for_population_region_task(region: str) -> dict[str, int]:
    return {
        "woken": int(wake_active_arena_demands_for_population_region(region=str(region))),
    }


@shared_task(name="gameplay.scan_arena_virtual_reserves")
def scan_arena_virtual_reserves(limit: int = 20) -> dict[str, int]:
    try:
        return scan_virtual_reserve_demands(limit=limit)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena virtual reserve scan failed")
        raise RuntimeError("arena virtual reserve scan failed")


@shared_task(name="gameplay.retry_arena_shortage_metric")
def retry_arena_shortage_metric(
    demand_id: int,
    mode: str,
    event_id: int,
    capacity: int,
    missing_count: int,
    population_prestige: int,
    operation_id: str,
    observed_at: str,
    retry_attempt: int = 1,
    real_entry_count: int | None = None,
    virtual_entry_count: int | None = None,
    reserve_ready_count: int | None = None,
    reserve_training_count: int | None = None,
    prestige_band: str | None = None,
) -> dict[str, int]:
    parsed_observed_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    if timezone.is_naive(parsed_observed_at):
        raise ValueError("observed_at must be timezone-aware")
    snapshot = None
    try:
        snapshot = prepare_arena_shortage_observation_snapshot(
            demand_id=int(demand_id),
            mode=mode,
            event_id=int(event_id),
            population_prestige=int(population_prestige),
            prestige_band=prestige_band,
            real_entry_count=real_entry_count,
            virtual_entry_count=virtual_entry_count,
            reserve_ready_count=reserve_ready_count,
            reserve_training_count=reserve_training_count,
        )
        record_arena_shortage_observation(
            mode=mode,
            capacity=int(capacity),
            missing_count=int(missing_count),
            operation_id=operation_id,
            observed_at=parsed_observed_at,
            snapshot=snapshot,
        )
    except Exception as exc:
        logger.exception(
            "arena shortage metric retry failed",
            extra={
                "event": "arena_shortage_metric_retry_failed",
                "operation_id": operation_id,
                "retry_attempt": int(retry_attempt),
            },
        )
        try:
            record_arena_shortage_metric_failure(
                operation_id=operation_id,
                observed_at=parsed_observed_at,
                exc=exc,
            )
        except Exception:
            logger.exception(
                "arena shortage metric failure marker could not be persisted",
                extra={
                    "event": "arena_shortage_metric_failure_marker_error",
                    "operation_id": operation_id,
                    "retry_attempt": int(retry_attempt),
                },
            )
        if int(
            retry_attempt
        ) < ARENA_SHORTAGE_METRIC_RETRY_MAX_ATTEMPTS - 1 and is_retryable_arena_shortage_metric_error(exc):
            queued = queue_arena_shortage_metric_retry(
                demand_id=int(demand_id),
                mode=mode,
                event_id=int(event_id),
                capacity=int(capacity),
                missing_count=int(missing_count),
                population_prestige=int(population_prestige),
                operation_id=operation_id,
                observed_at=parsed_observed_at,
                retry_attempt=int(retry_attempt) + 1,
                real_entry_count=(snapshot.real_entry_count if snapshot else real_entry_count),
                virtual_entry_count=(snapshot.virtual_entry_count if snapshot else virtual_entry_count),
                reserve_ready_count=(snapshot.reserve_ready_count if snapshot else reserve_ready_count),
                reserve_training_count=(snapshot.reserve_training_count if snapshot else reserve_training_count),
                prestige_band=(snapshot.prestige_band if snapshot else prestige_band),
            )
            if queued:
                return {"recorded": 0, "retry_scheduled": 1}
        raise RuntimeError("arena shortage metric retry exhausted") from exc
    return {"recorded": 1, "retry_scheduled": 0}


@shared_task(name="gameplay.collect_arena_fill_service_outcomes")
def collect_arena_fill_service_outcomes(limit: int = 100) -> dict[str, int]:
    return collect_fill_service_outcomes(limit=limit)


@shared_task(name="gameplay.grow_arena_virtual_reserves")
def grow_arena_virtual_reserves(limit: int = 100) -> dict[str, int]:
    started_at = monotonic()
    grown = 0
    budget_seconds = float(getattr(settings, "ARENA_RESERVE_GROWTH_TASK_BUDGET_SECONDS", 20))

    try:
        grown = grow_due_virtual_reserves(
            limit=limit,
            max_duration_seconds=budget_seconds,
        )
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception("arena virtual reserve growth stage failed")
        raise RuntimeError("arena virtual reserve growth failed: grow_due_virtual_reserves")

    logger.info(
        "Completed arena virtual reserve growth task: grown=%d budget_seconds=%.3f duration_seconds=%.3f",
        int(grown),
        budget_seconds,
        max(0.0, monotonic() - started_at),
        extra={
            "event": "arena_virtual_growth_task_completed",
            "requested_limit": int(limit),
            "grown_count": int(grown),
            "budget_seconds": budget_seconds,
            "task_duration_seconds": max(0.0, monotonic() - started_at),
        },
    )
    return {"grown": int(grown)}
