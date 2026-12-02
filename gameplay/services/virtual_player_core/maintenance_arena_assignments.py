"""虚拟玩家 V2 竞技场训练占用分配的提交栅栏、持久化与回收。"""

from __future__ import annotations

import logging
from datetime import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from gameplay.models import (
    ArenaReserveTrainingAssignment,
    ArenaVirtualReserveMember,
    BotMaintenanceAttempt,
    BotMaintenanceExecution,
    BotMaintenanceRecovery,
    BotProfile,
)
from guests.models import Guest

from .contracts import MaintenanceOutcome, MaintenanceResult, MaintenanceTrigger, MaintenanceTriggerPolicy
from .maintenance_models import (
    _ARENA_TRAINING_ASSIGNMENT_STALE_AFTER,
    MAINTENANCE_LOGGER_NAME,
    MaintenancePlan,
    V2MaintenanceError,
)
from .recovery import RecoveryFailureClass

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


def _uncommitted_maintenance_result(
    *,
    profile_id: int,
    trigger_policy: MaintenanceTriggerPolicy,
    outcome: MaintenanceOutcome,
    reason: str,
) -> MaintenanceResult:
    snapshot = BotProfile.objects.filter(pk=profile_id).values("maintenance_sequence", "next_growth_at").first()
    sequence = int(snapshot["maintenance_sequence"]) if snapshot else 0
    next_growth_at = snapshot["next_growth_at"] if snapshot else None
    return MaintenanceResult(
        outcome=outcome,
        trigger=trigger_policy.trigger,
        profile_id=profile_id,
        sequence_before=sequence,
        sequence_after=sequence,
        schedule_disposition=trigger_policy.schedule_disposition,
        next_growth_at_before=next_growth_at,
        next_growth_at_after=(next_growth_at if outcome is MaintenanceOutcome.BUSY else None),
        reason=reason,
    )


def _arena_training_assignment_has_commit_fence(*, member_id: int, operation_id: str) -> bool:
    """Keep an assignment when its execution may have committed or is uncertain."""

    normalized_operation_id = str(operation_id or "").strip()
    if not normalized_operation_id:
        return True
    if BotMaintenanceExecution.objects.filter(operation_id=normalized_operation_id).exists():
        return True
    recovery = BotMaintenanceRecovery.objects.filter(
        scope=BotMaintenanceRecovery.Scope.ARENA_MEMBER,
        entity_key=f"member:{int(member_id)}",
        failure_code=RecoveryFailureClass.COMMIT_UNCERTAIN.value,
        last_operation_id=normalized_operation_id,
    ).first()
    if recovery is not None:
        # REQUEUED is the explicit durable signal that the old uncertainty
        # fence has been released for a fresh operation.
        return recovery.status != BotMaintenanceRecovery.Status.REQUEUED
    if (
        BotMaintenanceAttempt.objects.filter(
            outcome=BotMaintenanceAttempt.Outcome.COMMIT_UNCERTAIN,
        )
        .filter(Q(operation_id=normalized_operation_id) | Q(receipt_operation_id=normalized_operation_id))
        .exists()
    ):
        return True
    return False


def completed_busy_arena_training_assignments() -> QuerySet[ArenaReserveTrainingAssignment]:
    """Select known rolled-back reservations, never infer completion from age.

    The arena finalizer writes the BUSY audit only after the domain call has
    returned. Receipts and uncertainty records remain stronger fences. This
    selector is only an admission filter; deletion must recheck under locks.
    """

    busy_attempts = BotMaintenanceAttempt.objects.filter(
        profile_id=OuterRef("member__profile_id"),
        receipt_operation_id=OuterRef("operation_id"),
        trigger=BotMaintenanceExecution.Trigger.ARENA_ACCELERATION,
        outcome=BotMaintenanceAttempt.Outcome.BUSY,
        round_ordinal=OuterRef("round_ordinal"),
        action_ordinal_in_round=OuterRef("action_ordinal_in_round"),
    )
    uncertain_attempts = BotMaintenanceAttempt.objects.filter(
        Q(operation_id=OuterRef("operation_id")) | Q(receipt_operation_id=OuterRef("operation_id")),
        outcome=BotMaintenanceAttempt.Outcome.COMMIT_UNCERTAIN,
    )
    uncertain_recoveries = BotMaintenanceRecovery.objects.filter(
        scope=BotMaintenanceRecovery.Scope.ARENA_MEMBER,
        failure_code=RecoveryFailureClass.COMMIT_UNCERTAIN.value,
        last_operation_id=OuterRef("operation_id"),
    ).exclude(status=BotMaintenanceRecovery.Status.REQUEUED)
    return (
        ArenaReserveTrainingAssignment.objects.filter(status=ArenaReserveTrainingAssignment.Status.ASSIGNED)
        .exclude(operation_id="")
        .filter(Exists(busy_attempts))
        .filter(~Exists(BotMaintenanceExecution.objects.filter(operation_id=OuterRef("operation_id"))))
        .filter(~Exists(uncertain_attempts), ~Exists(uncertain_recoveries))
    )


@transaction.atomic
def discard_uncommitted_arena_training_assignment(
    *,
    member_id: int,
    round_ordinal: int,
    action_ordinal_in_round: int,
    operation_id: str,
) -> bool:
    """Remove a reservation made by a known rolled-back arena operation.

    This is intentionally narrower than stale-assignment reclamation in the
    planner: callers use it after a recoverable business error, or under the
    profile lock with a durable BUSY audit proving the call has returned.
    Infrastructure/commit-uncertain paths keep the row as a reconciliation fence.
    """

    normalized_operation_id = str(operation_id or "").strip()
    if not normalized_operation_id:
        return False
    member = ArenaVirtualReserveMember.objects.select_for_update().filter(pk=int(member_id)).first()
    if member is None:
        return False
    member_operation_id = str(member.growth_operation_id or "").strip()
    if member_operation_id and member_operation_id != normalized_operation_id:
        return False
    if _arena_training_assignment_has_commit_fence(
        member_id=int(member_id),
        operation_id=normalized_operation_id,
    ):
        return False
    assignment = (
        ArenaReserveTrainingAssignment.objects.select_for_update()
        .filter(
            member_id=int(member_id),
            round_ordinal=int(round_ordinal),
            action_ordinal_in_round=int(action_ordinal_in_round),
            operation_id=normalized_operation_id,
            status=ArenaReserveTrainingAssignment.Status.ASSIGNED,
        )
        .first()
    )
    if assignment is None:
        return False
    assignment.delete()
    logger.warning(
        "Reclaimed uncommitted arena training assignment: member_id=%s round=%s slot=%s operation_id=%s",
        int(member_id),
        int(round_ordinal),
        int(action_ordinal_in_round),
        normalized_operation_id,
        extra={
            "event": "arena_training_assignment_reclaimed",
            "member_id": int(member_id),
            "round_ordinal": int(round_ordinal),
            "action_ordinal_in_round": int(action_ordinal_in_round),
            "operation_id": normalized_operation_id,
            "reason": "known_business_error_without_receipt",
        },
    )
    return True


def _arena_training_assignment_is_reclaimable_stale(
    assignment: ArenaReserveTrainingAssignment,
    *,
    member: ArenaVirtualReserveMember | None,
    current_operation_id: str,
    now: datetime,
) -> bool:
    if assignment.status != ArenaReserveTrainingAssignment.Status.ASSIGNED:
        return False
    if assignment.updated_at > now - _ARENA_TRAINING_ASSIGNMENT_STALE_AFTER:
        return False
    assignment_operation_id = str(assignment.operation_id or "").strip()
    if not assignment_operation_id or assignment_operation_id == current_operation_id:
        return False
    if member is not None:
        member_operation_id = str(member.growth_operation_id or "").strip()
        if member_operation_id and member_operation_id != current_operation_id:
            return False
    return not _arena_training_assignment_has_commit_fence(
        member_id=int(assignment.member_id),
        operation_id=assignment_operation_id,
    )


@transaction.atomic
def _persist_arena_training_assignment_from_plan(
    plan: MaintenancePlan,
    *,
    operation_id: str,
    member_id: int | None,
    round_ordinal: int | None,
    action_ordinal_in_round: int | None,
) -> None:
    """Reserve a training guest before dispatching a retryable slot.

    A planning result is the first durable knowledge of the selected guest.
    Persisting it before execution makes BUSY, retryable NO_ACTION and
    commit-uncertain paths occupy the same-round guest identity just like a
    committed receipt does.  The receipt finalizer only changes the status.
    """

    if (
        plan.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION
        or plan.action_kind != "training"
        or plan.target_id is None
        or member_id is None
        or round_ordinal is None
        or action_ordinal_in_round is None
    ):
        return
    normalized_operation_id = str(operation_id).strip()
    if not normalized_operation_id:
        raise V2MaintenanceError("arena training assignment requires an operation_id")
    target_guest_id = int(plan.target_id)
    normalized_round = int(round_ordinal)
    normalized_action = int(action_ordinal_in_round)
    if not Guest.objects.filter(pk=target_guest_id, manor_id=int(plan.manor_id)).exists():
        raise V2MaintenanceError("arena training assignment target is not owned by the profile Manor")

    # Serialize reclaim against claim takeover/finalization.  A different
    # active operation owns the member until its result is reconciled.
    member = ArenaVirtualReserveMember.objects.select_for_update().filter(pk=int(member_id)).first()
    if member is None:
        raise V2MaintenanceError("arena training member no longer exists")
    now = timezone.now()

    def load_conflicts() -> tuple[
        ArenaReserveTrainingAssignment | None,
        ArenaReserveTrainingAssignment | None,
    ]:
        by_slot = (
            ArenaReserveTrainingAssignment.objects.select_for_update()
            .filter(
                member_id=int(member_id),
                round_ordinal=normalized_round,
                action_ordinal_in_round=normalized_action,
            )
            .first()
        )
        by_guest = (
            ArenaReserveTrainingAssignment.objects.select_for_update()
            .filter(
                member_id=int(member_id),
                round_ordinal=normalized_round,
                guest_id=target_guest_id,
            )
            .first()
        )
        return by_slot, by_guest

    by_slot, by_guest = load_conflicts()
    stale_assignments = {
        candidate.id: candidate
        for candidate in (by_slot, by_guest)
        if candidate is not None
        and _arena_training_assignment_is_reclaimable_stale(
            candidate,
            member=member,
            current_operation_id=normalized_operation_id,
            now=now,
        )
    }
    for stale_assignment in stale_assignments.values():
        stale_assignment.delete()
        logger.warning(
            "Reclaimed stale arena training assignment before retry: "
            "member_id=%s round=%s slot=%s guest_id=%s operation_id=%s",
            int(member_id),
            int(stale_assignment.round_ordinal),
            int(stale_assignment.action_ordinal_in_round),
            int(stale_assignment.guest_id),
            str(stale_assignment.operation_id),
            extra={
                "event": "arena_training_assignment_stale_reclaimed",
                "member_id": int(member_id),
                "round_ordinal": int(stale_assignment.round_ordinal),
                "action_ordinal_in_round": int(stale_assignment.action_ordinal_in_round),
                "guest_id": int(stale_assignment.guest_id),
                "previous_operation_id": str(stale_assignment.operation_id),
                "operation_id": normalized_operation_id,
            },
        )
    if stale_assignments:
        by_slot, by_guest = load_conflicts()
    if by_slot is not None and int(by_slot.guest_id) != target_guest_id:
        raise V2MaintenanceError("arena training slot already belongs to another guest")
    if by_guest is not None and int(by_guest.action_ordinal_in_round) != normalized_action:
        raise V2MaintenanceError("arena training guest was assigned to multiple slots in one round")
    assignment: ArenaReserveTrainingAssignment | None = by_guest if by_guest is not None else by_slot
    if assignment is None:
        ArenaReserveTrainingAssignment.objects.create(
            member_id=int(member_id),
            guest_id=target_guest_id,
            round_ordinal=normalized_round,
            action_ordinal_in_round=normalized_action,
            operation_id=normalized_operation_id,
            status=ArenaReserveTrainingAssignment.Status.ASSIGNED,
        )
        return
    if assignment.operation_id != normalized_operation_id:
        raise V2MaintenanceError("arena training slot was claimed by another operation")
    if assignment.status == ArenaReserveTrainingAssignment.Status.RELEASED:
        raise V2MaintenanceError("released arena training assignment cannot be reused in the same round")
