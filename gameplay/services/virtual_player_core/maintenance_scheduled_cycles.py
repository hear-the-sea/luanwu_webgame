"""虚拟玩家 V2 安全尝试收尾、执行回执与 Policy-2 定时周期状态机。"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import sleep
from typing import Any
from uuid import uuid4

from django.db import OperationalError
from django.utils import timezone

from gameplay.models import (
    BotMaintenanceAttempt,
    BotMaintenanceCycle,
    BotMaintenanceExecution,
    BotProfile,
    Building,
    PlayerTechnology,
)
from guests.models import Guest

from .archetype_pacing import pacing_from_cycle_payload, resolve_archetype_pacing
from .config import load_virtual_player_config
from .contracts import MaintenanceOutcome, MaintenanceResult, MaintenanceScheduleDisposition, MaintenanceTrigger
from .maintenance_action_specs import (
    BuildingUpgradeActionSpec,
    InventoryAcquisitionActionSpec,
    TechnologyUpgradeActionSpec,
)
from .maintenance_candidate_assessment import CandidateAssessment
from .maintenance_cycle import (
    ACTION_COMPLETION_SOURCE_CANDIDATE_EXHAUSTED,
    ACTION_COMPLETION_SOURCE_MAINTENANCE_COMMIT,
    CANDIDATE_POOL_COOLDOWN_PAYLOAD_KEY,
    ORDINARY_CYCLE_NEXT_START_MAX_DELAY,
    CycleTrigger,
    append_durable_cycle_action_locked,
    candidate_pool_cooldown_entries,
    candidate_pool_cooldown_until,
    classify_maintenance_reason,
    close_durable_cycle_locked,
    cycle_retry_due_at,
    merge_candidate_pool_cooldowns,
    next_ordinary_slot_due_at,
    record_durable_attempts_locked,
)
from .maintenance_models import (
    _CYCLE_COVERAGE_DEBT_MAX,
    _CYCLE_PAYLOAD_SCHEMA_VERSION,
    _CYCLE_RESULT_COMMIT_MAX_ATTEMPTS,
    _CYCLE_RESULT_COMMIT_RETRY_DELAYS_SECONDS,
    _ORDINARY_CYCLE_COVERAGE_KINDS,
    _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND,
    _RESOURCE_WAIT_MAX_RETRIES,
    _RESOURCE_WAIT_REASONS,
    MAINTENANCE_LOGGER_NAME,
    MaintenancePlan,
    V2MaintenanceError,
    _atomic_if_requested,
    _cycle_action_attempt_counts_from_payload,
    _cycle_action_kind_counts_from_payload,
    _cycle_coverage_debt_for_existing_payload,
    _cycle_coverage_debt_for_new_cycle,
    _decrement_cycle_coverage_debt,
    _MaintenanceExecutionReceiptContext,
    _minimum_priority_action_kinds,
    _normalize_ordinary_guest_count_target,
    _ordinary_cycle_coverage_kind,
    resolve_maintenance_hook,
)
from .maintenance_preconditions import (
    _current_domain_availability_for_profile,
    _datetime_payload,
    _domain_availability_payload,
)
from .safety_metrics import (
    MaintenanceAttempt,
    MaintenanceAttemptResult,
    finish_maintenance_attempt,
    finish_maintenance_attempts,
    log_safety_metric_failure,
)
from .stage_metrics import (
    STAGE_CYCLE_ATTEMPT_RECEIPT,
    STAGE_SAFETY_ATTEMPT_FINISH,
    STAGE_SAFETY_TASK_WRAPUP,
    record_maintenance_stage,
)

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


def _cycle_preamble_operation_id(cycle_id: str, label: str, guest_id: int | None = None) -> str:
    digest = sha256(f"{cycle_id}:{label}:{'' if guest_id is None else int(guest_id)}".encode("utf-8")).hexdigest()[:20]
    return f"vp-pre-{str(cycle_id)[:28]}-{str(label)[:8]}-{digest}"[:64]


def _cycle_child_operation_id(parent_operation_id: str, *, kind: str, ordinal: int) -> str:
    """Build a stable, bounded id for a child audit of one cycle operation."""

    digest = sha256(f"{str(parent_operation_id)}:{str(kind)}:{int(ordinal)}".encode("utf-8")).hexdigest()[:48]
    return f"vp-child-{digest}"


def _cycle_request_marker(
    *,
    operation_id: str | None,
    attempt_ordinal: int,
    outcome: MaintenanceOutcome,
) -> dict[str, Any] | None:
    """Describe the caller request that produced the latest committed slot.

    Ordinary policy-2 cycles intentionally do not use the Arena execution
    receipt. Keeping this small marker in the cycle payload still lets a
    caller recover from a response lost after the business transaction
    committed, without treating an unrelated request as a replay.
    """

    normalized_operation_id = str(operation_id or "").strip()
    if not normalized_operation_id:
        return None
    normalized_attempt_ordinal = int(attempt_ordinal)
    if normalized_attempt_ordinal < 1:
        raise V2MaintenanceError("cycle request attempt ordinal must be positive")
    return {
        "operation_id": normalized_operation_id[:64],
        "attempt_ordinal": normalized_attempt_ordinal,
        "outcome": outcome.value,
    }


def _cycle_allows_post_commit_retry(
    cycle: BotMaintenanceCycle,
    *,
    operation_id: str | None,
    attempt_ordinal: int,
) -> bool:
    """Return whether this request may recover a committed ordinary slot.

    The retry must carry the same operation identity and a strictly newer
    attempt ordinal than the last committed APPLIED request. This keeps the
    normal slot pacing intact for unrelated workers and prevents a repeated
    first attempt from silently consuming another slot.
    """

    if cycle.status != BotMaintenanceCycle.Status.OPEN or int(cycle.action_ordinal) < 1:
        return False
    marker = (cycle.payload or {}).get("last_request") if isinstance(cycle.payload, Mapping) else None
    if not isinstance(marker, Mapping):
        return False
    normalized_operation_id = str(operation_id or "").strip()
    if not normalized_operation_id or marker.get("operation_id") != normalized_operation_id:
        return False
    if marker.get("outcome") != MaintenanceOutcome.APPLIED.value:
        return False
    recorded_attempt_ordinal = marker.get("attempt_ordinal")
    if isinstance(recorded_attempt_ordinal, bool) or not isinstance(recorded_attempt_ordinal, int):
        return False
    return int(attempt_ordinal) > recorded_attempt_ordinal


@record_maintenance_stage(STAGE_SAFETY_TASK_WRAPUP)
def _finish_safety_attempt_best_effort(
    attempt: MaintenanceAttempt,
    *,
    result: MaintenanceResult | MaintenanceAttemptResult,
) -> None:
    from django.db import DatabaseError, close_old_connections

    with record_maintenance_stage(STAGE_SAFETY_ATTEMPT_FINISH):
        try:
            finish_maintenance_attempt(attempt, result=result)
        except DatabaseError:
            # 业务阶段若遭遇 MySQL 断连，先回收旧连接再补写一次 :terminal，避免留下孤儿 :started 误触永久停机。
            close_old_connections()
            try:
                finish_maintenance_attempt(attempt, result=result)
            except Exception as retry_exc:
                log_safety_metric_failure(
                    operation="maintenance_attempt_terminal",
                    exc=retry_exc,
                )
        except Exception as exc:
            log_safety_metric_failure(
                operation="maintenance_attempt_terminal",
                exc=exc,
            )


@record_maintenance_stage(STAGE_SAFETY_TASK_WRAPUP)
def _finish_safety_attempts_best_effort(
    attempts: list[tuple[MaintenanceAttempt, MaintenanceResult | MaintenanceAttemptResult]],
) -> None:
    from django.db import DatabaseError, close_old_connections

    with record_maintenance_stage(STAGE_SAFETY_ATTEMPT_FINISH):
        try:
            finish_maintenance_attempts(attempts)
        except DatabaseError:
            close_old_connections()
            try:
                finish_maintenance_attempts(attempts)
            except Exception as retry_exc:
                log_safety_metric_failure(
                    operation="maintenance_attempt_terminal_batch",
                    exc=retry_exc,
                )
        except Exception as exc:
            log_safety_metric_failure(
                operation="maintenance_attempt_terminal_batch",
                exc=exc,
            )


def _finish_or_defer_safety_attempt(
    attempt: MaintenanceAttempt,
    *,
    result: MaintenanceResult | MaintenanceAttemptResult,
    terminal_batch: list[tuple[MaintenanceAttempt, MaintenanceResult | MaintenanceAttemptResult]] | None,
) -> None:
    if terminal_batch is None:
        resolve_maintenance_hook("_finish_safety_attempt_best_effort", _finish_safety_attempt_best_effort)(
            attempt, result=result
        )
        return
    terminal_batch.append((attempt, result))


@record_maintenance_stage(STAGE_CYCLE_ATTEMPT_RECEIPT)
def _create_maintenance_execution_receipt(
    context: _MaintenanceExecutionReceiptContext,
    *,
    profile_id: int,
    trigger: MaintenanceTrigger,
    outcome: MaintenanceOutcome,
    schedule_disposition: MaintenanceScheduleDisposition,
    sequence_before: int,
    sequence_after: int,
    next_growth_at_before: datetime,
    next_growth_at_after: datetime,
    action_kind: str = "",
    reason: str = "",
    shadow_cost: Mapping[str, Any] | None = None,
    cycle_id: str = "",
    round_ordinal: int | None = None,
    action_ordinal_in_round: int | None = None,
    slot_attempt_ordinal: int | None = None,
) -> BotMaintenanceExecution:
    if outcome not in {MaintenanceOutcome.APPLIED, MaintenanceOutcome.NO_ACTION}:
        raise V2MaintenanceError("only committed maintenance outcomes may create an execution receipt")
    return BotMaintenanceExecution.objects.create(
        operation_id=context.operation_id,
        profile_id=profile_id,
        attempt_ordinal=context.attempt_ordinal,
        trigger=trigger.value,
        outcome=outcome.value,
        schedule_disposition=schedule_disposition.value,
        maintenance_sequence_before=sequence_before,
        maintenance_sequence_after=sequence_after,
        next_growth_at_before=next_growth_at_before,
        next_growth_at_after=next_growth_at_after,
        action_kind=action_kind,
        reason=reason,
        cycle_id=str(cycle_id or "")[:64],
        round_ordinal=round_ordinal,
        action_ordinal_in_round=action_ordinal_in_round,
        slot_attempt_ordinal=slot_attempt_ordinal,
        shadow_cost=dict(shadow_cost or {}),
        request_digest=context.request_digest,
        requested_at=context.requested_at,
        safety_started_at=context.safety_started_at,
    )


@_atomic_if_requested
@record_maintenance_stage(STAGE_CYCLE_ATTEMPT_RECEIPT)
def _open_policy2_scheduled_cycle(
    profile_id: int,
    *,
    now: datetime,
    _manage_transaction: bool = True,
    _locked_profile: BotProfile | None = None,
    _locked_cycle: BotMaintenanceCycle | None = None,
    _cycle_lookup_complete: bool = False,
) -> BotMaintenanceCycle:
    """Return the one open ordinary policy-2 cycle for a profile."""

    cycle = (
        _locked_cycle
        if _cycle_lookup_complete
        else (
            BotMaintenanceCycle.objects.select_for_update()
            .select_related("profile")
            .filter(
                profile_id=profile_id,
                trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
            )
            .order_by("-cycle_ordinal", "-id")
            .first()
        )
    )
    # A profile without a cycle still needs the profile lock to serialize the
    # first-cycle insert.  Once a cycle exists, the joined FOR UPDATE query
    # locks the cycle and its profile in one round trip.
    profile = (
        cycle.profile
        if cycle is not None
        else (_locked_profile or BotProfile.objects.select_for_update().get(pk=profile_id))
    )
    ordinary_guest_count_target = _normalize_ordinary_guest_count_target(
        int(getattr(profile, "guest_count_target", 0) or 0)
    )
    initial_due_at = profile.next_growth_at
    if initial_due_at is not None and initial_due_at < now:
        initial_due_at = now
    cycle_pacing = None
    if cycle is not None and isinstance(cycle.payload, Mapping) and cycle.payload.get("archetype_pacing"):
        cycle_pacing = pacing_from_cycle_payload(cycle.payload)
    else:
        cycle_pacing = resolve_archetype_pacing(load_virtual_player_config(), str(profile.archetype))
    if (
        cycle is not None
        and cycle.status == BotMaintenanceCycle.Status.OPEN
        and int(cycle.action_ordinal) < int(cycle.max_actions)
    ):
        update_fields = []
        if not cycle.interval_seed:
            cycle.interval_seed = cycle.cycle_id
            update_fields.append("interval_seed")
        cycle_payload = dict(cycle.payload or {})
        if not cycle_payload.get("archetype_pacing"):
            cycle_payload["archetype_pacing"] = cycle_pacing.to_payload()
            update_fields.append("payload")
        if cycle_payload.get("state_schema_version") != _CYCLE_PAYLOAD_SCHEMA_VERSION:
            cycle_payload["state_schema_version"] = _CYCLE_PAYLOAD_SCHEMA_VERSION
            update_fields.append("payload")
        if "ordinary_guest_count_target" not in cycle_payload:
            cycle_payload["ordinary_guest_count_target"] = ordinary_guest_count_target
            update_fields.append("payload")
        else:
            cycle_payload["ordinary_guest_count_target"] = _normalize_ordinary_guest_count_target(
                cycle_payload.get("ordinary_guest_count_target")
            )
        coverage_debt = _cycle_coverage_debt_for_existing_payload(cycle_payload)
        if cycle_payload.get("coverage_debt") != coverage_debt:
            cycle_payload["coverage_debt"] = coverage_debt
            update_fields.append("payload")
        action_attempt_counts = dict(_cycle_action_attempt_counts_from_payload(cycle_payload))
        if cycle_payload.get("action_attempt_counts") != action_attempt_counts:
            cycle_payload["action_attempt_counts"] = action_attempt_counts
            update_fields.append("payload")
        cycle.payload = cycle_payload
        if cycle.next_slot_due_at is None:
            cycle.next_slot_due_at = initial_due_at
            cycle.next_decision_at = initial_due_at
            update_fields.extend(["next_slot_due_at", "next_decision_at"])
        cycle_is_due = cycle.next_slot_due_at is not None and cycle.next_slot_due_at <= now
        if cycle_is_due:
            cycle.current_action_state = BotMaintenanceCycle.ActionState.PLANNING
            cycle.next_decision_at = now
            update_fields.extend(["current_action_state", "next_decision_at"])
        if update_fields:
            cycle.save(update_fields=[*dict.fromkeys([*update_fields, "updated_at"])])
        return cycle
    previous_payload = dict(cycle.payload or {}) if cycle is not None and isinstance(cycle.payload, Mapping) else None
    previous_candidate_cooldowns = candidate_pool_cooldown_entries(
        previous_payload,
        now=now,
    )
    previous_candidate_cooldown_until = candidate_pool_cooldown_until(previous_payload, now=now)
    if previous_candidate_cooldown_until is not None and (
        initial_due_at is None or initial_due_at < previous_candidate_cooldown_until
    ):
        initial_due_at = previous_candidate_cooldown_until
    if cycle is not None and cycle.status == BotMaintenanceCycle.Status.OPEN:
        close_durable_cycle_locked(
            cycle,
            reason="cycle_budget_recovered",
            completed_at=now,
        )
    cycle_ordinal = int(cycle.cycle_ordinal) + 1 if cycle is not None else 1
    cycle_id = f"vp-cycle-{int(profile.id)}-{cycle_ordinal}-{uuid4().hex[:20]}"
    cycle = BotMaintenanceCycle.objects.create(
        cycle_id=cycle_id,
        interval_seed=cycle_id,
        profile=profile,
        cycle_ordinal=cycle_ordinal,
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
        max_actions=16,
        started_at=now,
        current_action_state=BotMaintenanceCycle.ActionState.READY,
        next_slot_due_at=initial_due_at,
        next_decision_at=initial_due_at,
        payload={
            "state_schema_version": _CYCLE_PAYLOAD_SCHEMA_VERSION,
            "archetype_pacing": cycle_pacing.to_payload(),
            "ordinary_guest_count_target": ordinary_guest_count_target,
            "action_attempt_counts": {},
            "coverage_debt": _cycle_coverage_debt_for_new_cycle(previous_payload),
            CANDIDATE_POOL_COOLDOWN_PAYLOAD_KEY: [dict(entry) for entry in previous_candidate_cooldowns],
        },
    )
    if cycle.next_slot_due_at is not None and cycle.next_slot_due_at <= now:
        cycle.current_action_state = BotMaintenanceCycle.ActionState.PLANNING
        cycle.next_decision_at = now
        cycle.save(update_fields=["current_action_state", "next_decision_at", "updated_at"])
    return cycle


def _cap_policy2_cycle_restart_schedule(profile: BotProfile, *, now: datetime) -> None:
    """Keep the next cycle start within the ordinary 23-hour restart bound."""

    if profile.next_growth_at is None:
        return
    capped_next_growth_at = min(
        profile.next_growth_at,
        now + ORDINARY_CYCLE_NEXT_START_MAX_DELAY,
    )
    if capped_next_growth_at == profile.next_growth_at:
        return
    profile.next_growth_at = capped_next_growth_at
    profile.save(update_fields=["next_growth_at", "updated_at"])


@_atomic_if_requested
@record_maintenance_stage(STAGE_CYCLE_ATTEMPT_RECEIPT)
def _record_policy2_scheduled_cycle_retry(
    cycle_id: str,
    result: MaintenanceResult,
    *,
    now: datetime,
) -> None:
    """Back off a busy cycle without consuming its next action slot."""

    if result.outcome is not MaintenanceOutcome.BUSY:
        return
    profile = BotProfile.objects.select_for_update().get(pk=int(result.profile_id))
    cycle = (
        BotMaintenanceCycle.objects.select_for_update()
        .filter(
            cycle_id=str(cycle_id),
            profile_id=profile.id,
            trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
            status=BotMaintenanceCycle.Status.OPEN,
        )
        .first()
    )
    if cycle is None:
        return
    normalized_reason = str(result.reason or "busy")[:64]
    reason_category = classify_maintenance_reason(normalized_reason).value
    retry_at = cycle_retry_due_at(
        cycle.interval_seed or cycle.cycle_id,
        now=now,
        reason=normalized_reason,
    )
    if normalized_reason in {"maintenance_precondition_changed", "maintenance_plan_changed"}:
        # These conflicts are not equivalent to a short-lived profile lock.
        # A cycle that already submitted a building/training action must wait
        # for the real domain timer (or the next growth window); retrying every
        # 1–3 minutes only replays the same stale snapshot and can create a
        # virtual-clock hot loop.
        wake_times: list[datetime] = []
        payload = cycle.payload if isinstance(cycle.payload, Mapping) else {}
        for pending_action in payload.get("pending_domain_actions", ()):
            if not isinstance(pending_action, Mapping):
                continue
            raw_completion_at = pending_action.get("expected_completion_at")
            if not isinstance(raw_completion_at, str) or not raw_completion_at.strip():
                continue
            try:
                completion_at = datetime.fromisoformat(raw_completion_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if timezone.is_naive(completion_at):
                continue
            if completion_at > now:
                wake_times.append(completion_at.astimezone(UTC))
        if wake_times:
            retry_at = min(wake_times)
        elif profile.next_growth_at is not None and profile.next_growth_at > now:
            retry_at = profile.next_growth_at
        else:
            retry_at = now + timedelta(hours=1)
    payload = dict(cycle.payload or {})
    retry_history = list(payload.get("retry_history") or [])
    retry_history.append(
        {
            "recorded_at": _datetime_payload(now),
            "reason": normalized_reason,
            "reason_category": reason_category,
            "retry_at": _datetime_payload(retry_at),
            "action_ordinal": int(cycle.action_ordinal),
        }
    )
    payload["retry_history"] = retry_history[-16:]
    payload["last_reason_category"] = reason_category
    cycle.payload = payload
    cycle.current_action_state = BotMaintenanceCycle.ActionState.READY
    cycle.last_action_completion_source = "retry_backoff"
    cycle.last_reason = normalized_reason
    cycle.next_slot_due_at = retry_at
    cycle.next_decision_at = retry_at
    cycle.save(
        update_fields=[
            "payload",
            "current_action_state",
            "last_action_completion_source",
            "last_reason",
            "next_slot_due_at",
            "next_decision_at",
            "updated_at",
        ]
    )


def _coverage_gap_identity(gap: Mapping[str, Any]) -> tuple[Any, ...]:
    rejection_details = gap.get("candidate_rejections")
    normalized_rejections = (
        tuple(sorted((str(key), str(value)) for key, value in rejection_details.items()))
        if isinstance(rejection_details, Mapping)
        else ()
    )
    excluded_candidates = gap.get("excluded_candidates")
    normalized_exclusions = (
        tuple(sorted(str(value) for value in excluded_candidates))
        if isinstance(excluded_candidates, (list, tuple, set, frozenset))
        else ()
    )
    return (
        str(gap.get("action_kind") or ""),
        str(gap.get("reason") or ""),
        normalized_rejections,
        normalized_exclusions,
    )


def _merge_coverage_gaps(
    existing: Sequence[object],
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the latest state for one logical gap instead of appending noise."""

    merged: list[dict[str, Any]] = []
    indexes: dict[tuple[Any, ...], int] = {}
    for raw_gap in (*existing, *incoming):
        if not isinstance(raw_gap, Mapping):
            continue
        gap = dict(raw_gap)
        identity = _coverage_gap_identity(gap)
        if identity in indexes:
            merged[indexes[identity]] = gap
            continue
        indexes[identity] = len(merged)
        merged.append(gap)
    return merged[-32:]


def _gap_has_future_domain_completion(
    gap: Mapping[str, Any],
    *,
    domain_availability: Sequence[tuple[str, Sequence[datetime]]],
    now: datetime,
) -> bool:
    action_kind = str(gap.get("action_kind") or "")
    domain_name = {
        BuildingUpgradeActionSpec.action_kind: "building_upgrade",
        TechnologyUpgradeActionSpec.action_kind: "technology_upgrade",
        "guest": "guest_training",
    }.get(action_kind)
    if domain_name is None:
        return False
    reason = str(gap.get("reason") or "")
    if reason == "technology_candidate_exhausted":
        return False
    if reason == "technology_cost_exceeds_capacity":
        return False
    if reason == "technology_candidate_blocked":
        rejection_details = gap.get("candidate_rejections")
        if isinstance(rejection_details, Mapping) and not any(
            str(value)
            in {
                "technology_concurrent_limit",
                "technology_upgrade_in_progress",
            }
            for value in rejection_details.values()
        ):
            return False
    return any(
        completion_at > now
        for current_domain_name, completion_times in domain_availability
        if current_domain_name == domain_name
        for completion_at in completion_times
    )


@_atomic_if_requested
@record_maintenance_stage(STAGE_CYCLE_ATTEMPT_RECEIPT)
def _record_policy2_scheduled_cycle_result(
    cycle_id: str,
    result: MaintenanceResult,
    *,
    plan: MaintenancePlan,
    now: datetime,
    request_operation_id: str | None = None,
    request_attempt_ordinal: int = 1,
    _locked_cycle: BotMaintenanceCycle | None = None,
) -> None:
    """Persist a committed slot and keep the profile due until slot 16.

    A deterministic NO_ACTION is an audited cycle termination, not a fake
    successful slot.  Only an APPLIED action advances the 16-slot counter.
    """

    if result.outcome not in {MaintenanceOutcome.APPLIED, MaintenanceOutcome.NO_ACTION}:
        return
    if _locked_cycle is not None:
        # _run_v2_maintenance_attempt owns the same row lock from cycle open
        # through this commit. Reuse the locked object instead of re-reading
        # it; direct callers keep the original SELECT ... FOR UPDATE path.
        if str(_locked_cycle.cycle_id) != str(cycle_id):
            raise V2MaintenanceError("locked scheduled cycle differs from the committed cycle")
        cycle = _locked_cycle
    else:
        cycle = BotMaintenanceCycle.objects.select_for_update().select_related("profile").get(cycle_id=str(cycle_id))
    profile = cycle.profile
    if int(profile.id) != int(result.profile_id):
        raise V2MaintenanceError("scheduled cycle profile differs from the committed maintenance result")
    payload = dict(cycle.payload or {})
    minimum_evaluation_kinds = _minimum_priority_action_kinds(
        attempt_counts=dict(plan.cycle_action_attempt_counts),
        coverage_debt=dict(plan.cycle_coverage_debt),
    )
    attempted_coverage_kind = minimum_evaluation_kinds[0] if minimum_evaluation_kinds else ""
    if attempted_coverage_kind in _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND:
        action_attempt_counts = dict(_cycle_action_attempt_counts_from_payload(payload))
        action_attempt_counts[attempted_coverage_kind] = action_attempt_counts.get(attempted_coverage_kind, 0) + 1
        payload["action_attempt_counts"] = action_attempt_counts
        payload["last_minimum_evaluation_kind"] = attempted_coverage_kind
    payload["state_schema_version"] = _CYCLE_PAYLOAD_SCHEMA_VERSION
    request_marker = _cycle_request_marker(
        operation_id=request_operation_id,
        attempt_ordinal=request_attempt_ordinal,
        outcome=result.outcome,
    )
    if request_marker is not None:
        payload["last_request"] = request_marker
    if result.outcome is MaintenanceOutcome.APPLIED:
        action_kind_counts = dict(
            _cycle_action_kind_counts_from_payload(
                payload,
            )
        )
        action_kind = str(result.action_kind or "").strip()
        if action_kind:
            action_kind_counts[action_kind] = action_kind_counts.get(action_kind, 0) + 1
        payload["action_kind_counts"] = action_kind_counts
        payload["coverage_debt"] = _decrement_cycle_coverage_debt(payload, action_kind)
        for resource_wait_key in (
            "resource_wait_count",
            "resource_wait_started_at",
            "next_resource_check_at",
            "resource_wait_status",
        ):
            payload.pop(resource_wait_key, None)
    cycle.payload = payload
    current_domain_availability = _current_domain_availability_for_profile(profile)
    coverage_kinds = _ORDINARY_CYCLE_COVERAGE_KINDS

    def _record_domain_snapshot(current_cycle: BotMaintenanceCycle) -> None:
        payload = dict(current_cycle.payload or {})
        history = list(payload.get("domain_availability_history") or [])
        history.append(
            {
                "recorded_at": _datetime_payload(now),
                "action_kind": str(result.action_kind or ""),
                "outcome": result.outcome.value,
                "domains": _domain_availability_payload(current_domain_availability),
            }
        )
        payload["domain_availability"] = _domain_availability_payload(current_domain_availability)
        payload["domain_availability_history"] = history[-16:]
        current_cycle.payload = payload

    completion_source_by_action = {
        BuildingUpgradeActionSpec.action_kind: "building.upgrade_complete_at",
        TechnologyUpgradeActionSpec.action_kind: "technology.upgrade_complete_at",
        "training": "guest.training_complete_at",
    }

    def _pending_domain_action(slot_ordinal: int) -> dict[str, Any] | None:
        action_kind = str(result.action_kind or "")
        completion_source = completion_source_by_action.get(action_kind)
        if completion_source is None:
            return None
        domain_event_kind: str
        domain_object_id: int | None
        completion_at: datetime | None
        if action_kind == BuildingUpgradeActionSpec.action_kind and isinstance(
            plan.action_spec,
            BuildingUpgradeActionSpec,
        ):
            domain_event_kind = "building_upgrade"
            domain_object_id = int(plan.action_spec.building_id)
            completion_at = (
                Building.objects.filter(
                    pk=domain_object_id,
                    manor_id=profile.manor_id,
                    is_upgrading=True,
                )
                .values_list("upgrade_complete_at", flat=True)
                .first()
            )
        elif action_kind == TechnologyUpgradeActionSpec.action_kind and isinstance(
            plan.action_spec,
            TechnologyUpgradeActionSpec,
        ):
            domain_event_kind = "technology_upgrade"
            technology = (
                PlayerTechnology.objects.filter(
                    manor_id=profile.manor_id,
                    tech_key=plan.action_spec.technology_key,
                    is_upgrading=True,
                )
                .order_by("upgrade_complete_at", "id")
                .values("id", "upgrade_complete_at")
                .first()
            )
            domain_object_id = None if technology is None else int(technology["id"])
            completion_at = None if technology is None else technology["upgrade_complete_at"]
        elif action_kind == "training" and plan.target_id is not None:
            domain_event_kind = "guest_training"
            domain_object_id = int(plan.target_id)
            completion_at = (
                Guest.objects.filter(
                    pk=domain_object_id,
                    manor_id=profile.manor_id,
                    training_complete_at__isnull=False,
                )
                .values_list("training_complete_at", flat=True)
                .first()
            )
        else:
            return None
        if domain_object_id is None or completion_at is None:
            return None
        return {
            "action_kind": action_kind,
            "action_ordinal": int(slot_ordinal),
            "completion_source": completion_source,
            "domain_event_kind": domain_event_kind,
            "domain_object_id": domain_object_id,
            "expected_completion_at": _datetime_payload(completion_at),
        }

    def _coverage_gaps(current_cycle: BotMaintenanceCycle) -> list[dict[str, Any]]:
        action_kind_counts = dict(
            _cycle_action_kind_counts_from_payload(
                current_cycle.payload if isinstance(current_cycle.payload, Mapping) else {},
            )
        )
        action_attempt_counts = dict(
            _cycle_action_attempt_counts_from_payload(
                current_cycle.payload if isinstance(current_cycle.payload, Mapping) else {},
            )
        )
        assessments_by_kind: dict[str, list[CandidateAssessment]] = defaultdict(list)
        for assessment in plan.candidate_assessments:
            assessments_by_kind[_ordinary_cycle_coverage_kind(assessment.intent.action_kind)].append(assessment)
        generated_kinds = frozenset(plan.candidate_generation_coverage_kinds)
        gaps: list[dict[str, Any]] = []
        for kind in coverage_kinds:
            # Deferred stages that were never reached are intentionally not
            # coverage failures.  Their builders did not run, so reporting
            # ``no_candidate`` here would turn the lazy planner's performance
            # optimization into false cycle debt and noisy no_action metrics.
            if kind not in generated_kinds:
                continue
            required_count = _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND.get(kind, 1)
            completed_count = int(action_kind_counts.get(kind, 0))
            evaluated_count = int(action_attempt_counts.get(kind, 0))
            if completed_count >= required_count:
                continue
            candidates = assessments_by_kind.get(kind, [])
            if any(assessment.allowed for assessment in candidates):
                continue
            gap: dict[str, Any] = {
                "action_kind": kind,
                "completed_count": completed_count,
                "evaluated_count": evaluated_count,
                "required_count": required_count,
            }
            if candidates:
                rejection_counts: dict[str, int] = {}
                candidate_rejections: dict[str, str] = {}
                for assessment in candidates:
                    rejection_reason = str(assessment.primary_rejection_reason or "no_eligible_candidate")
                    rejection_counts[rejection_reason] = rejection_counts.get(rejection_reason, 0) + 1
                    candidate_rejections[str(assessment.intent.business_key)] = rejection_reason
                gap["reason"] = next(
                    (
                        assessment.primary_rejection_reason
                        for assessment in candidates
                        if assessment.primary_rejection_reason
                    ),
                    "no_eligible_candidate",
                )
                gap["reason_source"] = "candidate_assessment"
                gap["candidate_count"] = len(candidates)
                gap["candidate_rejection_counts"] = dict(sorted(rejection_counts.items()))
                gap["candidate_rejections"] = dict(sorted(candidate_rejections.items()))
            elif kind == TechnologyUpgradeActionSpec.action_kind and plan.technology_candidate_rejections:
                gap["reason"] = "technology_candidate_blocked"
                gap["reason_source"] = "technology_quote_rejection"
                gap["candidate_count"] = 0
                gap["candidate_rejections"] = dict(plan.technology_candidate_rejections)
            elif kind == TechnologyUpgradeActionSpec.action_kind and any(
                str(value).startswith("technology_upgrade:") for value in plan.candidate_exclusions
            ):
                gap["reason"] = "technology_candidate_exhausted"
                gap["reason_source"] = "candidate_exclusion"
                gap["candidate_count"] = 0
                gap["excluded_candidates"] = [
                    str(value) for value in plan.candidate_exclusions if str(value).startswith("technology_upgrade:")
                ]
            else:
                gap["reason"] = "no_candidate"
                gap["reason_source"] = "empty_candidate_pool"
                gap["candidate_count"] = 0
            gaps.append(gap)
        return gaps

    if result.outcome is MaintenanceOutcome.NO_ACTION:
        operation_id = _cycle_preamble_operation_id(
            cycle.cycle_id,
            "no-action",
            int(result.sequence_before),
        )
        normalized_reason = str(result.reason or "no_eligible_candidate")[:64]
        reason_category = classify_maintenance_reason(normalized_reason).value
        gaps = _coverage_gaps(cycle)
        candidate_pool_cooldowns = merge_candidate_pool_cooldowns(
            cycle.payload if isinstance(cycle.payload, Mapping) else {},
            gaps=gaps,
            now=now,
        )
        record_durable_attempts_locked(
            profile,
            attempts=(
                {
                    "operation_id": operation_id,
                    "trigger": CycleTrigger.SCHEDULED,
                    "attempt_ordinal": 1,
                    "outcome": BotMaintenanceAttempt.Outcome.NO_ACTION,
                    "reason": (result.reason or "no_eligible_candidate")[:64],
                    "cycle": cycle,
                    "receipt_operation_id": operation_id,
                    "shadow_cost": {
                        "kind": "cycle_no_action",
                        "coverage_gaps": gaps,
                        "candidate_pool_cooldowns": candidate_pool_cooldowns,
                        "candidate_generation_coverage_kinds": list(plan.candidate_generation_coverage_kinds),
                        "technology_candidate_rejections": dict(plan.technology_candidate_rejections),
                        "troop_candidate_rejections": dict(plan.troop_candidate_rejections),
                        "control_snapshot_digest": plan.control_snapshot_digest,
                        "reason_category": reason_category,
                    },
                    "started_at": now,
                },
            ),
            return_objects=False,
            assume_new=True,
        )
        payload = dict(cycle.payload or {})
        existing_gaps = list(payload.get("coverage_gaps") or [])
        payload["coverage_gaps"] = _merge_coverage_gaps(existing_gaps, gaps)
        payload["last_reason_category"] = reason_category
        payload["state_schema_version"] = _CYCLE_PAYLOAD_SCHEMA_VERSION
        coverage_debt = dict(_cycle_coverage_debt_for_existing_payload(payload))
        for gap in gaps:
            coverage_kind = _ordinary_cycle_coverage_kind(str(gap.get("action_kind") or ""))
            if coverage_kind not in _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND:
                continue
            required_count = int(
                gap.get(
                    "required_count",
                    _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND[coverage_kind],
                )
                or 0
            )
            completed_count = int(gap.get("completed_count", 0) or 0)
            deficit = max(0, required_count - completed_count)
            if deficit:
                coverage_debt[coverage_kind] = min(
                    _CYCLE_COVERAGE_DEBT_MAX,
                    max(int(coverage_debt.get(coverage_kind, 0)), deficit),
                )
        payload["coverage_debt"] = coverage_debt
        if candidate_pool_cooldowns:
            payload[CANDIDATE_POOL_COOLDOWN_PAYLOAD_KEY] = candidate_pool_cooldowns
        else:
            payload.pop(CANDIDATE_POOL_COOLDOWN_PAYLOAD_KEY, None)
        cycle.payload = payload
        _record_domain_snapshot(cycle)
        # The domain snapshot helper adds its own fields to a fresh payload
        # mapping.  Re-read it before appending resource-wait diagnostics so
        # the two audit dimensions are merged instead of overwriting each
        # other.
        payload = dict(cycle.payload or {})
        cycle.last_reason = normalized_reason
        selected_assessment = (
            next(
                (
                    assessment
                    for assessment in plan.candidate_assessments
                    if plan.intent is not None and assessment.intent.business_key == plan.intent.business_key
                ),
                None,
            )
            if plan.intent is not None
            else None
        )
        resource_wait = reason_category == "resource" or any(
            str(gap.get("reason")) in _RESOURCE_WAIT_REASONS for gap in gaps
        )
        blocked_candidate_payload: dict[str, Any] = (
            {}
            if selected_assessment is None
            else {
                "action_kind": selected_assessment.intent.action_kind,
                "business_key": selected_assessment.intent.business_key,
                "resource_costs": dict(selected_assessment.resource_costs),
                "resources_before_action": dict(selected_assessment.resources_before_action),
                "next_affordable_at": (
                    None
                    if selected_assessment.next_affordable_at is None
                    else _datetime_payload(selected_assessment.next_affordable_at)
                ),
            }
        )
        if resource_wait:
            blocked_candidate_payload.update(
                {
                    "silver_liquidity_state": plan.resource_planning_snapshot.silver_liquidity_state,
                    "silver_forecast_24h": plan.resource_planning_snapshot.silver_forecast_24h,
                    "silver_forecast_72h": plan.resource_planning_snapshot.silver_forecast_72h,
                }
            )
        if blocked_candidate_payload:
            payload["blocked_candidate"] = blocked_candidate_payload
        else:
            payload.pop("blocked_candidate", None)
        retryable_reason = normalized_reason in {
            "candidate_domain_constraint",
            "domain_constraint",
            "insufficient_resource",
            "technology_insufficient_resource",
            "resource_snapshot_changed",
            "archetype_parallel_training_cap",
        }
        resource_retry_at = None if selected_assessment is None else selected_assessment.next_affordable_at
        minimum_gap_retryable = any(
            gap.get("action_kind")
            in {
                BuildingUpgradeActionSpec.action_kind,
                TechnologyUpgradeActionSpec.action_kind,
            }
            and gap.get("reason")
            in {
                "candidate_domain_constraint",
                "domain_constraint",
                "insufficient_resource",
                "technology_insufficient_resource",
                "resource_snapshot_changed",
            }
            for gap in gaps
        )
        has_future_domain_completion = any(
            _gap_has_future_domain_completion(
                gap,
                domain_availability=current_domain_availability,
                now=now,
            )
            for gap in gaps
        )
        if (
            retryable_reason
            or minimum_gap_retryable
            or (normalized_reason == "no_eligible_candidate" and has_future_domain_completion)
        ):
            resource_fallback_retry_at = (
                plan.next_growth_at_after_no_action
                if plan.next_growth_at_after_no_action is not None and plan.next_growth_at_after_no_action > now
                else now + timedelta(hours=1)
            )
            retry_at = (
                resource_retry_at
                if resource_retry_at is not None and resource_retry_at > now
                else (
                    resource_fallback_retry_at
                    if resource_wait
                    else (
                        plan.next_growth_at_after_no_action
                        if has_future_domain_completion
                        else cycle_retry_due_at(
                            cycle.interval_seed or cycle.cycle_id,
                            now=now,
                            reason=normalized_reason,
                        )
                    )
                )
            )
            if retry_at is None or retry_at <= now:
                retry_at = cycle_retry_due_at(
                    cycle.interval_seed or cycle.cycle_id,
                    now=now,
                    reason=normalized_reason,
                )
            retry_history = list(payload.get("retry_history") or [])
            retry_history.append(
                {
                    "recorded_at": _datetime_payload(now),
                    "reason": normalized_reason,
                    "reason_category": reason_category,
                    "retry_at": _datetime_payload(retry_at),
                    "action_ordinal": int(cycle.action_ordinal),
                }
            )
            payload["retry_history"] = retry_history[-16:]
            if resource_wait:
                resource_wait_count = int(payload.get("resource_wait_count", 0) or 0) + 1
                payload["resource_wait_count"] = resource_wait_count
                payload.setdefault("resource_wait_started_at", _datetime_payload(now))
                payload["next_resource_check_at"] = _datetime_payload(retry_at)
                if resource_wait_count >= _RESOURCE_WAIT_MAX_RETRIES:
                    next_cycle_at = profile.next_growth_at
                    if next_cycle_at is None or next_cycle_at <= now:
                        next_cycle_at = now + ORDINARY_CYCLE_NEXT_START_MAX_DELAY
                    payload["resource_wait_status"] = "deferred_to_next_cycle"
                    payload["next_resource_check_at"] = _datetime_payload(next_cycle_at)
                    cycle.payload = payload
                    close_durable_cycle_locked(
                        cycle,
                        reason="deferred_to_next_cycle",
                        action_state=BotMaintenanceCycle.ActionState.NO_ACTION,
                        completion_source=ACTION_COMPLETION_SOURCE_CANDIDATE_EXHAUSTED,
                        extra_update_fields=("payload",),
                    )
                    _cap_policy2_cycle_restart_schedule(profile, now=now)
                    return
            else:
                for resource_wait_key in (
                    "resource_wait_count",
                    "resource_wait_started_at",
                    "next_resource_check_at",
                    "resource_wait_status",
                ):
                    payload.pop(resource_wait_key, None)
            cycle.payload = payload
            cycle.current_action_state = BotMaintenanceCycle.ActionState.READY
            cycle.last_action_completion_source = "retry_backoff"
            cycle.next_slot_due_at = retry_at
            cycle.next_decision_at = retry_at
            cycle.save(
                update_fields=[
                    "payload",
                    "current_action_state",
                    "last_action_completion_source",
                    "last_reason",
                    "next_slot_due_at",
                    "next_decision_at",
                    "updated_at",
                ]
            )
            return
        close_durable_cycle_locked(
            cycle,
            reason=("coverage_unavailable" if gaps else "candidate_exhausted"),
            action_state=BotMaintenanceCycle.ActionState.NO_ACTION,
            completion_source=ACTION_COMPLETION_SOURCE_CANDIDATE_EXHAUSTED,
            extra_update_fields=("payload",),
        )
        _cap_policy2_cycle_restart_schedule(profile, now=now)
        return

    cycle, slot_ordinal = append_durable_cycle_action_locked(
        cycle,
        action_kind=(result.action_kind or "no_action"),
        business_key=(f"{result.action_kind or 'no_action'}:{result.sequence_before}:{result.reason or 'committed'}")[
            :128
        ],
        reason=(result.reason or result.action_kind or "committed"),
        persist=False,
    )
    selected_assessment = (
        next(
            (
                assessment
                for assessment in plan.candidate_assessments
                if plan.intent is not None and assessment.intent.business_key == plan.intent.business_key
            ),
            None,
        )
        if plan.intent is not None
        else None
    )
    attempt_operation_id = f"vp-cycle-{int(profile.id)}-{int(cycle.cycle_ordinal)}-{int(slot_ordinal)}"
    attempt_shadow_cost = {
        **dict(result.shadow_cost),
        "control_snapshot_digest": plan.control_snapshot_digest,
    }
    if plan.action_kind == InventoryAcquisitionActionSpec.action_kind and isinstance(
        plan.action_spec, InventoryAcquisitionActionSpec
    ):
        attempt_shadow_cost["inventory_batch"] = plan.action_spec.to_payload()
    if selected_assessment is not None:
        attempt_shadow_cost["resource_costs"] = dict(selected_assessment.resource_costs)
    child_outcome = (
        BotMaintenanceAttempt.Outcome.APPLIED
        if result.outcome is MaintenanceOutcome.APPLIED
        else BotMaintenanceAttempt.Outcome.NO_ACTION
    )
    attempt_specs: list[dict[str, Any]] = [
        {
            "operation_id": attempt_operation_id,
            "trigger": CycleTrigger.SCHEDULED,
            "attempt_ordinal": 1,
            "outcome": child_outcome,
            "reason": result.reason,
            "cycle": cycle,
            "action_kind": result.action_kind,
            "action_ordinal_in_round": slot_ordinal,
            "receipt_operation_id": attempt_operation_id,
            "shadow_cost": attempt_shadow_cost,
            "started_at": now,
        }
    ]
    if plan.action_kind == InventoryAcquisitionActionSpec.action_kind and isinstance(
        plan.action_spec, InventoryAcquisitionActionSpec
    ):
        remaining_grants = dict(result.shadow_cost)
        for draw_ordinal, color, item_key, weight in plan.action_spec.batch_draws:
            granted_quantity = int(remaining_grants.pop(f"inventory_granted:{item_key}", 0))
            draw_applied = result.outcome is MaintenanceOutcome.APPLIED and granted_quantity > 0
            attempt_specs.append(
                {
                    "operation_id": _cycle_child_operation_id(
                        attempt_operation_id,
                        kind="inventory-draw",
                        ordinal=draw_ordinal,
                    ),
                    "trigger": CycleTrigger.SCHEDULED,
                    "attempt_ordinal": draw_ordinal,
                    "outcome": (
                        BotMaintenanceAttempt.Outcome.APPLIED
                        if draw_applied
                        else BotMaintenanceAttempt.Outcome.NO_ACTION
                    ),
                    "reason": "" if draw_applied else (result.reason or "inventory_item_not_granted"),
                    "cycle": cycle,
                    "action_ordinal_in_round": slot_ordinal,
                    "receipt_operation_id": attempt_operation_id,
                    "shadow_cost": {
                        "kind": "inventory_draw",
                        "draw_ordinal": int(draw_ordinal),
                        "color": str(color),
                        "item_key": str(item_key),
                        "weight": float(weight),
                        "granted_quantity": granted_quantity if draw_applied else 0,
                    },
                    "started_at": now,
                }
            )
    record_durable_attempts_locked(
        profile,
        attempts=tuple(attempt_specs),
        return_objects=False,
        assume_new=True,
    )
    _record_domain_snapshot(cycle)
    pending_domain_action = _pending_domain_action(slot_ordinal)
    if pending_domain_action is not None:
        payload = dict(cycle.payload or {})
        pending_actions = list(payload.get("pending_domain_actions") or [])
        pending_actions.append(pending_domain_action)
        payload["pending_domain_actions"] = pending_actions[-16:]
        cycle.payload = payload
    cycle.last_action_completion_source = completion_source_by_action.get(
        str(result.action_kind),
        ACTION_COMPLETION_SOURCE_MAINTENANCE_COMMIT,
    )
    cycle.current_action_state = (
        BotMaintenanceCycle.ActionState.SUBMITTED
        if str(result.action_kind) in completion_source_by_action
        else BotMaintenanceCycle.ActionState.COMPLETED
    )
    gaps = _coverage_gaps(cycle)
    if gaps:
        payload = dict(cycle.payload or {})
        existing_gaps = list(payload.get("coverage_gaps") or [])
        payload["coverage_gaps"] = _merge_coverage_gaps(existing_gaps, gaps)
        cycle.payload = payload
    if int(cycle.action_ordinal) >= int(cycle.max_actions):
        close_durable_cycle_locked(
            cycle,
            reason="cycle_budget_exhausted",
            action_state=(
                BotMaintenanceCycle.ActionState.SUBMITTED
                if str(result.action_kind) in completion_source_by_action
                else BotMaintenanceCycle.ActionState.COMPLETED
            ),
            completion_source=cycle.last_action_completion_source,
            completed_at=now,
            extra_update_fields=(
                "action_ordinal",
                "high_cost_actions_used",
                "covered_action_kinds",
                "used_business_keys",
                "payload",
            ),
        )
        _cap_policy2_cycle_restart_schedule(profile, now=now)
        return
    next_due_at = next_ordinary_slot_due_at(
        cycle.interval_seed or cycle.cycle_id,
        completed_at=now,
        next_slot_ordinal=slot_ordinal + 1,
        interval_minutes=pacing_from_cycle_payload(cycle.payload).slot_interval_minutes,
    )
    cycle.next_slot_due_at = next_due_at
    cycle.next_decision_at = next_due_at
    cycle.save(
        update_fields=[
            "action_ordinal",
            "high_cost_actions_used",
            "covered_action_kinds",
            "used_business_keys",
            "last_reason",
            "current_action_state",
            "last_action_completion_source",
            "payload",
            "next_slot_due_at",
            "next_decision_at",
            "updated_at",
        ]
    )


def _is_retryable_cycle_result_lock_error(error: OperationalError) -> bool:
    """Return whether MySQL classified the failed transaction as transient."""

    error_candidates = (error, getattr(error, "__cause__", None), getattr(error, "__context__", None))
    for candidate in error_candidates:
        error_args = getattr(candidate, "args", ())
        if error_args and isinstance(error_args[0], int) and int(error_args[0]) in {1205, 1213}:
            return True
    return False


def _record_policy2_scheduled_cycle_result_with_retry(
    cycle_id: str,
    result: MaintenanceResult,
    *,
    plan: MaintenancePlan,
    now: datetime,
    request_operation_id: str | None = None,
    request_attempt_ordinal: int = 1,
) -> None:
    """Retry only a rolled-back MySQL lock transaction at the receipt boundary.

    The decorated recorder owns one transaction per invocation.  Calling it
    again only after an exception has escaped that wrapper guarantees that a
    retry never reuses a transaction marked for rollback.  The durable attempt
    and execution records are idempotent, so a retry cannot create a second
    business action if the first transaction had already committed.
    """

    for attempt in range(_CYCLE_RESULT_COMMIT_MAX_ATTEMPTS):
        try:
            resolve_maintenance_hook("_record_policy2_scheduled_cycle_result", _record_policy2_scheduled_cycle_result)(
                cycle_id,
                result,
                plan=plan,
                now=now,
                request_operation_id=request_operation_id,
                request_attempt_ordinal=request_attempt_ordinal,
            )
            return
        except OperationalError as exc:
            if not _is_retryable_cycle_result_lock_error(exc):
                raise
            if attempt + 1 >= _CYCLE_RESULT_COMMIT_MAX_ATTEMPTS:
                raise
            retry_delay = _CYCLE_RESULT_COMMIT_RETRY_DELAYS_SECONDS[attempt]
            logger.warning(
                "Virtual player cycle result hit a transient database lock; retrying",
                extra={
                    "event": "virtual_player_cycle_result_lock_retry",
                    "cycle_id": str(cycle_id),
                    "attempt": attempt + 1,
                    "error_code": int(exc.args[0]) if exc.args and isinstance(exc.args[0], int) else None,
                    "retry_delay_seconds": retry_delay,
                },
            )
            resolve_maintenance_hook("sleep", sleep)(retry_delay)
