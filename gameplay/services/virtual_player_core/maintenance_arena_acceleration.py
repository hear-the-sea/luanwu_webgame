"""虚拟玩家 V2 竞技场备选池加速成长与伤势清扫入口。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from django.db import DatabaseError, transaction
from django.utils import timezone

from gameplay.models import ArenaReserveTrainingAssignment, BotMaintenanceExecution, BotProfile
from gameplay.services.runtime_configs import (
    RuntimeRoutingError,
    lock_virtual_player_routing,
    read_virtual_player_routing,
)

from .arena_healing import run_arena_guest_healing_sweep
from .config import MaintenanceMode
from .contracts import (
    AcceleratedGrowthOutcome,
    ArenaGrowthObjective,
    MaintenanceOutcome,
    MaintenanceResult,
    MaintenanceScheduleDisposition,
    MaintenanceTrigger,
)
from .maintenance_candidate_helpers import _growth_parameters_from_objective, _normalize_recruitment_rarity_cap
from .maintenance_models import (
    MaintenanceExecutionConflict,
    _MaintenanceExecutionReceiptContext,
    _V2MaintenanceOutcomeError,
    resolve_maintenance_hook,
)
from .maintenance_orchestration import maintain_virtual_player_v2
from .maintenance_scheduled_cycles import _finish_safety_attempt_best_effort
from .random_context import canonical_json_bytes
from .safety_metrics import (
    MaintenanceAttempt,
    normalize_maintenance_attempt_ordinal,
    normalize_maintenance_operation_id,
)


def _growth_execution_request_digest(
    *,
    profile_id: int,
    requested_at: datetime,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    guest_rarity_cap: str | None,
    max_guest_level_step: int | None,
    arena_growth_objective: ArenaGrowthObjective | None,
    control_snapshot_digest: str | None = None,
    policy_checksum: str | None = None,
    schema_version: int = 3,
) -> str:
    if timezone.is_naive(requested_at):
        raise ValueError("arena growth requested_at must be timezone-aware")
    if schema_version != 3:
        raise ValueError("arena growth requires request digest schema 3")
    payload = {
        "schema_version": schema_version,
        "profile_id": int(profile_id),
        "requested_at": requested_at.astimezone(UTC).isoformat(),
        "minimum_guest_count": minimum_guest_count,
        "minimum_guest_level": minimum_guest_level,
        "guest_rarity_cap": guest_rarity_cap,
        "max_guest_level_step": max_guest_level_step,
    }
    if schema_version >= 2:
        payload["arena_growth_objective"] = (
            None if arena_growth_objective is None else arena_growth_objective.to_payload()
        )
        payload["control_snapshot_digest"] = control_snapshot_digest
    if schema_version >= 3:
        payload["policy_checksum"] = policy_checksum
    return sha256(canonical_json_bytes(payload)).hexdigest()


def _committed_growth_outcome(
    *,
    operation_id: str,
    profile_id: int,
    request_digest: str,
) -> AcceleratedGrowthOutcome | None:
    receipt = BotMaintenanceExecution.objects.filter(operation_id=operation_id).first()
    if receipt is None:
        return None
    if (
        int(receipt.profile_id) != int(profile_id)
        or receipt.request_digest != request_digest
        or receipt.trigger != BotMaintenanceExecution.Trigger.ARENA_ACCELERATION
    ):
        raise MaintenanceExecutionConflict("maintenance operation_id already belongs to a different request")
    if receipt.outcome == BotMaintenanceExecution.Outcome.APPLIED:
        growth_outcome = AcceleratedGrowthOutcome.GROWN
    elif receipt.outcome == BotMaintenanceExecution.Outcome.NO_ACTION:
        growth_outcome = AcceleratedGrowthOutcome.NO_ACTION
    else:
        raise MaintenanceExecutionConflict("maintenance execution receipt has an unsupported outcome")
    if receipt.safety_started_at is not None:
        from gameplay.models import BotSafetyMetricEvent

        from .safety_metrics import MAINTENANCE_ATTEMPT_METRIC

        terminal_event_id = f"maintenance:{receipt.operation_id}:{int(receipt.attempt_ordinal)}:terminal"
        # 若此前尝试已落库终态（例如 commit_uncertain），幂等回放时不覆盖写入，避免触发 SafetyMetricEventConflict。
        if not BotSafetyMetricEvent.objects.filter(
            metric_name=MAINTENANCE_ATTEMPT_METRIC,
            event_id=terminal_event_id,
        ).exists():
            # Rebuild the original structured result so the safety terminal event
            # uses the same canonical payload as the committed execution. Passing
            # only the enum outcome would drop fields such as ``reason`` and make
            # an otherwise idempotent replay look like an event-id conflict.
            result_shadow_cost = {
                str(key): int(value)
                for key, value in (receipt.shadow_cost or {}).items()
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
            }
            target_guest_id = (receipt.shadow_cost or {}).get("target_guest_id")
            terminal_result = MaintenanceResult(
                outcome=MaintenanceOutcome(receipt.outcome),
                trigger=MaintenanceTrigger(receipt.trigger),
                profile_id=int(receipt.profile_id),
                sequence_before=int(receipt.maintenance_sequence_before),
                sequence_after=int(receipt.maintenance_sequence_after),
                schedule_disposition=MaintenanceScheduleDisposition(receipt.schedule_disposition),
                next_growth_at_before=receipt.next_growth_at_before,
                next_growth_at_after=receipt.next_growth_at_after,
                action_kind=str(receipt.action_kind or ""),
                reason=str(receipt.reason or ""),
                shadow_cost=result_shadow_cost,
                target_id=(
                    int(target_guest_id)
                    if isinstance(target_guest_id, int) and not isinstance(target_guest_id, bool)
                    else None
                ),
            )
            attempt = MaintenanceAttempt(
                operation_id=receipt.operation_id,
                attempt_ordinal=int(receipt.attempt_ordinal),
                started_at=receipt.safety_started_at,
                trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            )
            resolve_maintenance_hook("_finish_safety_attempt_best_effort", _finish_safety_attempt_best_effort)(
                attempt, result=terminal_result
            )
    return growth_outcome


def _run_arena_v2_healing_sweep(
    profile_id: int,
    *,
    now: datetime | None,
    arena_member_id: int,
    arena_round_ordinal: int,
    routing_revision: int | None = None,
) -> None:
    """Run one non-budgeted arena preamble for a durable arena round.

    The healing sweep is deliberately keyed to the durable arena round, not
    to an action operation.  A retry, claim takeover, or another slot in the
    same round therefore replays the same parent/child audit instead of
    starting another roster-wide sweep.
    """

    round_key = f"arena-member-{int(arena_member_id)}-r{int(arena_round_ordinal)}-healing"
    sweep_operation_id = (
        round_key if len(round_key) <= 64 else f"arena-healing-{sha256(round_key.encode('utf-8')).hexdigest()[:51]}"
    )
    policy_version = BotProfile.objects.filter(pk=profile_id).values_list("policy_version", flat=True).first()
    if int(policy_version or 0) != 2:
        return
    # Serialize this free roster write with the persisted routing transition.
    # The main maintenance plan rechecks routing later, but that check cannot
    # protect a preamble which writes before the plan is executed.
    try:
        with transaction.atomic():
            routing = lock_virtual_player_routing()
            if routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE or (
                routing_revision is not None and routing.revision != int(routing_revision)
            ):
                return
            run_arena_guest_healing_sweep(
                profile_id,
                operation_id=sweep_operation_id,
                now=now,
            )
    except RuntimeRoutingError:
        return


def accelerate_virtual_player_growth(
    profile_id: int,
    *,
    now=None,
    minimum_guest_count: int | None = None,
    minimum_guest_level: int | None = None,
    guest_rarity_cap: str | None = None,
    max_guest_level_step: int | None = None,
    arena_growth_objective: ArenaGrowthObjective | None = None,
    operation_id: UUID | str | None = None,
    attempt_ordinal: int = 1,
    request_digest_schema: int = 3,
    _arena_member_id: int | None = None,
    _arena_round_ordinal: int | None = None,
    _arena_action_ordinal: int | None = None,
    _arena_slot_attempt_ordinal: int | None = None,
    _control_snapshot_digest: str | None = None,
    _expected_policy_checksum: str | None = None,
    _safety_started_at: datetime | None = None,
) -> AcceleratedGrowthOutcome:
    """Route one V2 arena-growth request through persisted maintenance mode."""
    (
        minimum_guest_count,
        minimum_guest_level,
        guest_rarity_cap,
        max_guest_level_step,
    ) = _growth_parameters_from_objective(
        arena_growth_objective,
        minimum_guest_count=minimum_guest_count,
        minimum_guest_level=minimum_guest_level,
        guest_rarity_cap=guest_rarity_cap,
        max_guest_level_step=max_guest_level_step,
    )
    if int(request_digest_schema) != 3:
        raise ValueError("arena growth requires request digest schema 3")
    try:
        normalized_rarity_cap = _normalize_recruitment_rarity_cap(guest_rarity_cap)
    except _V2MaintenanceOutcomeError as exc:
        if exc.outcome is not MaintenanceOutcome.PAUSED:
            raise
        try:
            routing = resolve_maintenance_hook("read_virtual_player_routing", read_virtual_player_routing)()
        except RuntimeRoutingError:
            return AcceleratedGrowthOutcome.PAUSED
        if routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE:
            return AcceleratedGrowthOutcome.PAUSED
        result = resolve_maintenance_hook("maintain_virtual_player_v2", maintain_virtual_player_v2)(
            profile_id,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            operation_id=operation_id,
            attempt_ordinal=attempt_ordinal,
            now=now,
            minimum_guest_count=minimum_guest_count,
            minimum_guest_level=minimum_guest_level,
            guest_rarity_cap=guest_rarity_cap,
            max_guest_level_step=max_guest_level_step,
            arena_growth_objective=arena_growth_objective,
            _routing_snapshot=routing,
            _arena_member_id=_arena_member_id,
            _arena_round_ordinal=_arena_round_ordinal,
            _arena_action_ordinal=_arena_action_ordinal,
            _arena_slot_attempt_ordinal=_arena_slot_attempt_ordinal,
            _frozen_control_snapshot_digest=_control_snapshot_digest,
            _safety_started_at=_safety_started_at,
        )
        return _accelerated_growth_outcome_from_maintenance(result)
    guest_rarity_cap = normalized_rarity_cap
    if arena_growth_objective is not None and normalized_rarity_cap != arena_growth_objective.recruitment_rarity_cap:
        arena_growth_objective = replace(
            arena_growth_objective,
            recruitment_rarity_cap=normalized_rarity_cap,
        )
    execution_context: _MaintenanceExecutionReceiptContext | None = None
    resolved_now = now
    arena_excluded_training_guest_ids: tuple[int, ...] = ()
    if _arena_member_id is not None and _arena_round_ordinal is not None:
        assigned = ArenaReserveTrainingAssignment.objects.filter(
            member_id=int(_arena_member_id),
            round_ordinal=int(_arena_round_ordinal),
        ).exclude(status=ArenaReserveTrainingAssignment.Status.RELEASED)
        if _arena_action_ordinal is not None:
            assigned = assigned.exclude(
                status=ArenaReserveTrainingAssignment.Status.ASSIGNED,
                action_ordinal_in_round=int(_arena_action_ordinal),
            )
        arena_excluded_training_guest_ids = tuple(int(value) for value in assigned.values_list("guest_id", flat=True))
    if operation_id is not None:
        normalized_operation_id = normalize_maintenance_operation_id(operation_id)
        normalized_attempt_ordinal = normalize_maintenance_attempt_ordinal(attempt_ordinal)
        resolved_now = timezone.now() if now is None else now
        request_digest = _growth_execution_request_digest(
            profile_id=profile_id,
            requested_at=resolved_now,
            minimum_guest_count=minimum_guest_count,
            minimum_guest_level=minimum_guest_level,
            guest_rarity_cap=guest_rarity_cap,
            max_guest_level_step=max_guest_level_step,
            arena_growth_objective=(arena_growth_objective if int(request_digest_schema) >= 2 else None),
            control_snapshot_digest=(_control_snapshot_digest if int(request_digest_schema) >= 2 else None),
            policy_checksum=(_expected_policy_checksum if int(request_digest_schema) >= 3 else None),
            schema_version=int(request_digest_schema),
        )
        committed = _committed_growth_outcome(
            operation_id=normalized_operation_id,
            profile_id=profile_id,
            request_digest=request_digest,
        )
        if committed is not None:
            return committed
        execution_context = _MaintenanceExecutionReceiptContext(
            operation_id=normalized_operation_id,
            attempt_ordinal=normalized_attempt_ordinal,
            request_digest=request_digest,
            requested_at=resolved_now,
            request_digest_schema=int(request_digest_schema),
        )
    try:
        routing = resolve_maintenance_hook("read_virtual_player_routing", read_virtual_player_routing)()
    except RuntimeRoutingError:
        # A missing or malformed routing row is an operational pause, not a
        # profile-qualification failure. Keep the lease and let the next
        # scheduled scan retry after routing recovers.
        return AcceleratedGrowthOutcome.PAUSED
    if routing.maintenance_mode is MaintenanceMode.LEGACY_BEFORE_GATE:
        # Arena acceleration is V2-only.  A stale pre-gate routing row must
        # pause the member rather than dispatching the retired V1 writer.
        return AcceleratedGrowthOutcome.PAUSED
    if routing.maintenance_mode in {
        MaintenanceMode.V2_CUTOVER,
        MaintenanceMode.V2_PAUSED,
    }:
        return AcceleratedGrowthOutcome.PAUSED
    if _arena_member_id is not None and _arena_round_ordinal is not None:
        resolve_maintenance_hook("_run_arena_v2_healing_sweep", _run_arena_v2_healing_sweep)(
            profile_id,
            now=resolved_now,
            arena_member_id=int(_arena_member_id),
            arena_round_ordinal=int(_arena_round_ordinal),
            routing_revision=getattr(routing, "revision", None),
        )
    try:
        result = resolve_maintenance_hook("maintain_virtual_player_v2", maintain_virtual_player_v2)(
            profile_id,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            operation_id=(execution_context.operation_id if execution_context is not None else None),
            attempt_ordinal=(execution_context.attempt_ordinal if execution_context is not None else 1),
            now=resolved_now,
            minimum_guest_count=minimum_guest_count,
            minimum_guest_level=minimum_guest_level,
            guest_rarity_cap=guest_rarity_cap,
            max_guest_level_step=max_guest_level_step,
            arena_growth_objective=arena_growth_objective,
            _arena_excluded_training_guest_ids=arena_excluded_training_guest_ids,
            _arena_member_id=_arena_member_id,
            _arena_round_ordinal=_arena_round_ordinal,
            _arena_action_ordinal=_arena_action_ordinal,
            _arena_slot_attempt_ordinal=(
                max(1, int(_arena_slot_attempt_ordinal)) if _arena_slot_attempt_ordinal is not None else None
            ),
            _execution_request_digest=(execution_context.request_digest if execution_context is not None else None),
            _execution_requested_at=(execution_context.requested_at if execution_context is not None else None),
            _execution_request_digest_schema=(
                execution_context.request_digest_schema if execution_context is not None else 3
            ),
            _frozen_control_snapshot_digest=_control_snapshot_digest,
            _safety_started_at=_safety_started_at,
        )
    except DatabaseError:
        if execution_context is not None:
            from django.db import close_old_connections

            close_old_connections()
            committed = _committed_growth_outcome(
                operation_id=execution_context.operation_id,
                profile_id=profile_id,
                request_digest=execution_context.request_digest,
            )
            if committed is not None:
                return committed
        raise
    if execution_context is not None:
        committed = _committed_growth_outcome(
            operation_id=execution_context.operation_id,
            profile_id=profile_id,
            request_digest=execution_context.request_digest,
        )
        if committed is not None:
            return committed
    return _accelerated_growth_outcome_from_maintenance(result)


def _accelerated_growth_outcome_from_maintenance(
    result: MaintenanceResult,
) -> AcceleratedGrowthOutcome:
    return {
        MaintenanceOutcome.APPLIED: AcceleratedGrowthOutcome.GROWN,
        MaintenanceOutcome.NO_ACTION: AcceleratedGrowthOutcome.NO_ACTION,
        MaintenanceOutcome.BUSY: AcceleratedGrowthOutcome.BUSY,
        MaintenanceOutcome.PAUSED: AcceleratedGrowthOutcome.PAUSED,
        MaintenanceOutcome.INELIGIBLE: AcceleratedGrowthOutcome.INELIGIBLE,
    }[result.outcome]
