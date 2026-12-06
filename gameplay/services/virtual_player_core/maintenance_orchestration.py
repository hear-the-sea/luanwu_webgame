"""虚拟玩家 V2 单账号维护回执编排与主入口 maintain_virtual_player_v2。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import datetime
from uuid import UUID

from django.db import DatabaseError, transaction
from django.utils import timezone

from gameplay.models import BotMaintenanceCycle, BotPolicyRelease, BotProfile, ItemTemplate
from gameplay.services.runtime_configs import RuntimeRoutingSnapshot

from . import profile_store
from .archetype_pacing import ArchetypePacing, pacing_from_cycle_payload
from .contracts import (
    ArenaGrowthObjective,
    MaintenanceOutcome,
    MaintenanceResult,
    MaintenanceScheduleDisposition,
    MaintenanceTrigger,
    MaintenanceTriggerPolicy,
    maintenance_trigger_policy,
)
from .maintenance_action_specs import InventoryAcquisitionActionSpec
from .maintenance_arena_assignments import _persist_arena_training_assignment_from_plan, _uncommitted_maintenance_result
from .maintenance_cycle import candidate_pool_cooldown_entries
from .maintenance_executor import execute_virtual_player_v2_maintenance_plan
from .maintenance_models import (
    MAINTENANCE_LOGGER_NAME,
    V2_MAINTENANCE_ENGINE_VERSION,
    MaintenancePlan,
    V2MaintenanceError,
    _cycle_action_attempt_counts_from_payload,
    _cycle_action_kind_counts_from_payload,
    _MaintenanceExecutionReceiptContext,
    _MaintenancePlanningSnapshot,
    _normalize_cycle_action_kind_counts,
    _normalize_cycle_coverage_debt,
    _normalize_ordinary_guest_count_target,
    _V2MaintenanceCandidateRejected,
    _V2MaintenanceOutcomeError,
    resolve_maintenance_hook,
)
from .maintenance_planner import build_virtual_player_v2_maintenance_plan
from .maintenance_scheduled_cycles import (
    _create_maintenance_execution_receipt,
    _cycle_allows_post_commit_retry,
    _finish_or_defer_safety_attempt,
    _open_policy2_scheduled_cycle,
    _record_policy2_scheduled_cycle_result,
    _record_policy2_scheduled_cycle_retry,
)
from .recovery import is_transient_mysql_rollback_error
from .safety_metrics import (
    MaintenanceAttempt,
    MaintenanceAttemptResult,
    log_safety_metric_failure,
    start_maintenance_attempt,
)
from .safety_preflight import check_v2_development_write_preflight
from .safety_provider import SafetyProviderError

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


def _execute_virtual_player_v2_maintenance_with_receipt(
    plan: MaintenancePlan,
    *,
    context: _MaintenanceExecutionReceiptContext,
    policy_release: BotPolicyRelease | None = None,
    routing_snapshot: RuntimeRoutingSnapshot | None = None,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    scheduled_cycle_id: str | None = None,
    locked_scheduled_cycle: BotMaintenanceCycle | None = None,
    run_ordinary_preamble: bool = False,
    arena_member_id: int | None = None,
    arena_round_ordinal: int | None = None,
    arena_action_ordinal: int | None = None,
    arena_slot_attempt_ordinal: int | None = None,
    locked_profile: BotProfile | None = None,
) -> MaintenanceResult:
    entered_commit = False
    try:
        with transaction.atomic():
            result = (
                resolve_maintenance_hook(
                    "execute_virtual_player_v2_maintenance_plan", execute_virtual_player_v2_maintenance_plan
                )(
                    plan,
                    _routing_snapshot=routing_snapshot,
                    _grain_template=grain_template,
                    _grain_template_resolved=grain_template_resolved,
                    _scheduled_cycle_id=scheduled_cycle_id,
                    _locked_scheduled_cycle=locked_scheduled_cycle,
                    _run_ordinary_preamble=run_ordinary_preamble,
                    _locked_profile=locked_profile,
                    _manage_transaction=False,
                )
                if policy_release is None
                else resolve_maintenance_hook(
                    "execute_virtual_player_v2_maintenance_plan", execute_virtual_player_v2_maintenance_plan
                )(
                    plan,
                    _policy_release=policy_release,
                    _routing_snapshot=routing_snapshot,
                    _grain_template=grain_template,
                    _grain_template_resolved=grain_template_resolved,
                    _scheduled_cycle_id=scheduled_cycle_id,
                    _locked_scheduled_cycle=locked_scheduled_cycle,
                    _run_ordinary_preamble=run_ordinary_preamble,
                    _locked_profile=locked_profile,
                    _manage_transaction=False,
                )
            )
            if result.outcome not in {
                MaintenanceOutcome.APPLIED,
                MaintenanceOutcome.NO_ACTION,
            }:
                return result
            if result.next_growth_at_before is None or result.next_growth_at_after is None:
                raise V2MaintenanceError("committed maintenance receipt requires a complete growth schedule")
            receipt_shadow_cost = {
                **dict(result.shadow_cost),
                "control_snapshot_digest": plan.control_snapshot_digest,
            }
            if plan.action_kind == InventoryAcquisitionActionSpec.action_kind and isinstance(
                plan.action_spec, InventoryAcquisitionActionSpec
            ):
                receipt_shadow_cost["inventory_batch"] = plan.action_spec.to_payload()
            _create_maintenance_execution_receipt(
                context,
                profile_id=result.profile_id,
                trigger=result.trigger,
                outcome=result.outcome,
                schedule_disposition=result.schedule_disposition,
                sequence_before=result.sequence_before,
                sequence_after=result.sequence_after,
                next_growth_at_before=result.next_growth_at_before,
                next_growth_at_after=result.next_growth_at_after,
                action_kind=result.action_kind,
                reason=result.reason,
                shadow_cost=receipt_shadow_cost,
                cycle_id=(
                    ""
                    if arena_member_id is None or arena_round_ordinal is None
                    else f"arena-member-{int(arena_member_id)}-r{int(arena_round_ordinal)}"
                ),
                round_ordinal=arena_round_ordinal,
                action_ordinal_in_round=arena_action_ordinal,
                slot_attempt_ordinal=arena_slot_attempt_ordinal,
            )
            entered_commit = True
    except DatabaseError as exc:
        if not entered_commit:
            setattr(exc, "_vp_pre_commit_rollback", True)
        raise
    return result


def _run_v2_maintenance_attempt(
    *,
    profile_id: int,
    trigger_policy: MaintenanceTriggerPolicy,
    policy_version: int | None,
    request_operation_id: str | None,
    request_attempt_ordinal: int,
    now: datetime | None,
    policy_release: BotPolicyRelease | None,
    grain_template: ItemTemplate | None,
    grain_template_resolved: bool,
    receipt_context: _MaintenanceExecutionReceiptContext | None,
    admin_requires_due: bool | None,
    admin_schedule_disposition: MaintenanceScheduleDisposition | None,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    guest_rarity_cap: str | None,
    max_guest_level_step: int | None,
    arena_growth_objective: ArenaGrowthObjective | None,
    frozen_control_snapshot_digest: str | None,
    routing_snapshot: RuntimeRoutingSnapshot | None,
    external_reconciliation_prechecked: bool,
    planning_snapshot: _MaintenancePlanningSnapshot | None,
    scheduled_cycle_known_absent: bool,
    scheduled_cycle_open_known: bool,
    arena_excluded_training_guest_ids: tuple[int, ...],
    arena_member_id: int | None,
    arena_round_ordinal: int | None,
    arena_action_ordinal: int | None,
    arena_slot_attempt_ordinal: int | None,
) -> tuple[BotMaintenanceCycle | None, MaintenancePlan | None, MaintenanceResult]:
    """Open, plan and execute one maintenance attempt.

    Ordinary policy-2 cycles are opened by the caller inside one transaction
    that also contains this function.  Keeping the phase together prevents a
    failed domain write from publishing a cycle reservation that the next
    worker could mistake for a committed schedule advance.
    """

    scheduled_cycle: BotMaintenanceCycle | None = None
    scheduled_cycle_slot_due = False
    scheduled_cycle_pacing: ArchetypePacing | None = None
    scheduled_cycle_action_kind_counts: tuple[tuple[str, int], ...] = ()
    scheduled_cycle_action_attempt_counts: tuple[tuple[str, int], ...] = ()
    scheduled_cycle_coverage_debt: tuple[tuple[str, int], ...] = ()
    scheduled_cycle_candidate_pool_cooldown_kinds: tuple[str, ...] = ()
    scheduled_cycle_guest_count_target: int | None = None
    locked_profile: BotProfile | None = None
    if trigger_policy.trigger is MaintenanceTrigger.SCHEDULED and int(policy_version or 0) == 2:
        try:
            locked_profile, scheduled_cycle = profile_store.lock_maintained_profile_with_scheduled_cycle(
                profile_id,
                nowait=True,
                expected_v2_routing=routing_snapshot,
                include_arena_reserve_guard=True,
                # A normal scheduled profile has no Arena reserve.  The
                # reserve membership is enough to avoid the training probe;
                # _assert_locked_profile_matches_plan performs that second
                # check only for a profile that actually owns a reserve.
                include_arena_training_guard=False,
                cycle_known_absent=scheduled_cycle_known_absent,
                open_cycle_known=scheduled_cycle_open_known,
            )
        except profile_store.ProfileLockUnavailable:
            return (
                None,
                None,
                _uncommitted_maintenance_result(
                    profile_id=profile_id,
                    trigger_policy=trigger_policy,
                    outcome=MaintenanceOutcome.BUSY,
                    reason="profile_busy",
                ),
            )
        if locked_profile is None:
            still_eligible = BotProfile.objects.filter(
                pk=profile_id,
                engine_version=V2_MAINTENANCE_ENGINE_VERSION,
                state__in=[BotProfile.State.ACTIVE, BotProfile.State.SLOWING],
            ).exists()
            return (
                None,
                None,
                _uncommitted_maintenance_result(
                    profile_id=profile_id,
                    trigger_policy=trigger_policy,
                    outcome=(MaintenanceOutcome.BUSY if still_eligible else MaintenanceOutcome.INELIGIBLE),
                    reason="profile_busy" if still_eligible else "profile_ineligible",
                ),
            )
        try:
            scheduled_cycle = _open_policy2_scheduled_cycle(
                profile_id,
                now=(now or timezone.now()),
                _manage_transaction=False,
                _locked_profile=locked_profile,
                _locked_cycle=scheduled_cycle,
                _cycle_lookup_complete=True,
            )
        except (KeyError, TypeError, ValueError, V2MaintenanceError):
            logger.warning(
                "Virtual player V2 scheduled cycle payload could not be opened",
                extra={"profile_id": int(profile_id), "reason": "cycle_payload_invalid"},
                exc_info=True,
            )
            return (
                scheduled_cycle,
                None,
                _uncommitted_maintenance_result(
                    profile_id=profile_id,
                    trigger_policy=trigger_policy,
                    outcome=MaintenanceOutcome.PAUSED,
                    reason="cycle_payload_invalid",
                ),
            )
        scheduled_cycle_slot_due = bool(
            scheduled_cycle.next_slot_due_at is not None and scheduled_cycle.next_slot_due_at <= (now or timezone.now())
        )
        if not scheduled_cycle_slot_due and _cycle_allows_post_commit_retry(
            scheduled_cycle,
            operation_id=request_operation_id,
            attempt_ordinal=request_attempt_ordinal,
        ):
            recovery_now = now or timezone.now()
            scheduled_cycle.next_slot_due_at = recovery_now
            scheduled_cycle.next_decision_at = recovery_now
            scheduled_cycle.current_action_state = BotMaintenanceCycle.ActionState.PLANNING
            scheduled_cycle.save(
                update_fields=[
                    "next_slot_due_at",
                    "next_decision_at",
                    "current_action_state",
                    "updated_at",
                ]
            )
            scheduled_cycle_slot_due = True
    if scheduled_cycle is not None and not scheduled_cycle_slot_due:
        return (
            scheduled_cycle,
            None,
            _uncommitted_maintenance_result(
                profile_id=profile_id,
                trigger_policy=trigger_policy,
                outcome=MaintenanceOutcome.INELIGIBLE,
                reason="scheduled_cycle_slot_not_due",
            ),
        )

    candidate_exclusions: tuple[str, ...] = ()
    plan: MaintenancePlan | None = None
    try:
        if scheduled_cycle is not None:
            try:
                cycle_payload = scheduled_cycle.payload if isinstance(scheduled_cycle.payload, Mapping) else {}
                scheduled_cycle_pacing = pacing_from_cycle_payload(cycle_payload)
                scheduled_cycle_action_kind_counts = _cycle_action_kind_counts_from_payload(
                    cycle_payload,
                )
                scheduled_cycle_action_attempt_counts = _cycle_action_attempt_counts_from_payload(
                    cycle_payload,
                )
                if dict(scheduled_cycle_action_attempt_counts) != dict(
                    _normalize_cycle_action_kind_counts(cycle_payload.get("action_attempt_counts"))
                ):
                    raise V2MaintenanceError("cycle action attempt counts are below submitted action counts")
                scheduled_cycle_coverage_debt = _normalize_cycle_coverage_debt(cycle_payload.get("coverage_debt"))
                scheduled_cycle_candidate_pool_cooldown_kinds = tuple(
                    dict.fromkeys(
                        str(entry.get("action_kind"))
                        for entry in candidate_pool_cooldown_entries(
                            cycle_payload,
                            now=(now or timezone.now()),
                        )
                        if str(entry.get("action_kind") or "").strip()
                    )
                )
                scheduled_cycle_guest_count_target = _normalize_ordinary_guest_count_target(
                    cycle_payload.get("ordinary_guest_count_target")
                )
            except (V2MaintenanceError, ValueError) as exc:
                raise _V2MaintenanceOutcomeError(
                    MaintenanceOutcome.PAUSED,
                    "cycle_payload_invalid",
                ) from exc
        while True:
            try:
                plan = resolve_maintenance_hook(
                    "build_virtual_player_v2_maintenance_plan", build_virtual_player_v2_maintenance_plan
                )(
                    profile_id,
                    trigger=trigger_policy.trigger,
                    now=now,
                    admin_requires_due=admin_requires_due,
                    admin_schedule_disposition=admin_schedule_disposition,
                    minimum_guest_count=minimum_guest_count,
                    minimum_guest_level=minimum_guest_level,
                    guest_rarity_cap=guest_rarity_cap,
                    max_guest_level_step=max_guest_level_step,
                    arena_growth_objective=arena_growth_objective,
                    _arena_excluded_training_guest_ids=arena_excluded_training_guest_ids,
                    _cycle_covered_action_kinds=(
                        () if scheduled_cycle is None else tuple(scheduled_cycle.covered_action_kinds or [])
                    ),
                    _cycle_action_kind_counts=scheduled_cycle_action_kind_counts,
                    _cycle_action_attempt_counts=scheduled_cycle_action_attempt_counts,
                    _cycle_coverage_debt=scheduled_cycle_coverage_debt,
                    _candidate_pool_cooldown_kinds=scheduled_cycle_candidate_pool_cooldown_kinds,
                    _cycle_pacing=scheduled_cycle_pacing,
                    _cycle_guest_count_target=scheduled_cycle_guest_count_target,
                    _cycle_guest_count_target_frozen=(scheduled_cycle is not None),
                    _candidate_exclusions=candidate_exclusions,
                    _scheduled_cycle_slot_due=scheduled_cycle_slot_due,
                    _routing_snapshot=routing_snapshot,
                    _external_reconciliation_prechecked=external_reconciliation_prechecked,
                    _planning_snapshot=planning_snapshot,
                    _frozen_control_snapshot_digest=frozen_control_snapshot_digest,
                )
            except DatabaseError as exc:
                # 规划阶段纯只读，未进入任何业务写事务，明确未提交，不可误判 COMMIT_UNCERTAIN。
                setattr(exc, "_vp_pre_commit_rollback", True)
                raise
            if receipt_context is not None:
                try:
                    _persist_arena_training_assignment_from_plan(
                        plan,
                        operation_id=receipt_context.operation_id,
                        member_id=arena_member_id,
                        round_ordinal=arena_round_ordinal,
                        action_ordinal_in_round=arena_action_ordinal,
                    )
                except DatabaseError as exc:
                    setattr(exc, "_vp_pre_commit_rollback", True)
                    raise
            candidate_savepoint = (
                transaction.atomic()
                if scheduled_cycle is not None
                and plan.policy_version == 2
                and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
                else nullcontext()
            )
            try:
                # Resource settlement and the ordinary salary/healing preamble
                # happen before the domain write.  A rejected candidate must
                # roll back those preparatory writes as well; otherwise the
                # next candidate is evaluated against the old planning
                # snapshot and can be rejected forever as stale.
                with candidate_savepoint:
                    result = (
                        (
                            resolve_maintenance_hook(
                                "execute_virtual_player_v2_maintenance_plan", execute_virtual_player_v2_maintenance_plan
                            )(
                                plan,
                                _policy_release=policy_release,
                                _routing_snapshot=routing_snapshot,
                                _grain_template=grain_template,
                                _grain_template_resolved=grain_template_resolved,
                                _scheduled_cycle_id=(None if scheduled_cycle is None else scheduled_cycle.cycle_id),
                                _locked_scheduled_cycle=scheduled_cycle,
                                _locked_profile=locked_profile,
                                # Policy-2 scheduled cycles already own the outer
                                # profile/cycle transaction.  Other triggers must
                                # retain the executor's public atomic boundary.
                                _manage_transaction=(scheduled_cycle is None),
                                _run_ordinary_preamble=(
                                    scheduled_cycle is not None and int(scheduled_cycle.action_ordinal) == 0
                                ),
                            )
                        )
                        if receipt_context is None
                        else _execute_virtual_player_v2_maintenance_with_receipt(
                            plan,
                            context=receipt_context,
                            policy_release=policy_release,
                            routing_snapshot=routing_snapshot,
                            grain_template=grain_template,
                            grain_template_resolved=grain_template_resolved,
                            scheduled_cycle_id=(None if scheduled_cycle is None else scheduled_cycle.cycle_id),
                            locked_scheduled_cycle=scheduled_cycle,
                            locked_profile=locked_profile,
                            run_ordinary_preamble=(
                                scheduled_cycle is not None and int(scheduled_cycle.action_ordinal) == 0
                            ),
                            arena_member_id=arena_member_id,
                            arena_round_ordinal=arena_round_ordinal,
                            arena_action_ordinal=arena_action_ordinal,
                            arena_slot_attempt_ordinal=arena_slot_attempt_ordinal,
                        )
                    )
            except _V2MaintenanceCandidateRejected as exc:
                if not (
                    scheduled_cycle is not None
                    and plan.policy_version == 2
                    and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
                ):
                    raise
                next_exclusions = [*candidate_exclusions, exc.business_key]
                if len(next_exclusions) >= 6:
                    # The next planning pass produces a committed NO_ACTION
                    # from the same frozen snapshot without trying a seventh
                    # candidate.  Keep the rejected identities in the digest
                    # so revalidation cannot silently revive one.
                    next_exclusions.extend(assessment.intent.business_key for assessment in plan.candidate_assessments)
                candidate_exclusions = tuple(dict.fromkeys(next_exclusions))
                continue
            break
    except _V2MaintenanceOutcomeError as exc:
        result = _uncommitted_maintenance_result(
            profile_id=profile_id,
            trigger_policy=trigger_policy,
            outcome=exc.outcome,
            reason=exc.reason,
        )
    if (
        scheduled_cycle is not None
        and plan is not None
        and result.outcome in {MaintenanceOutcome.APPLIED, MaintenanceOutcome.NO_ACTION}
    ):
        # Keep the durable slot transition in the same transaction as the
        # domain write.  Releasing the profile lock before this update would
        # let a second worker observe the old due slot and repeat the action.
        resolve_maintenance_hook("_record_policy2_scheduled_cycle_result", _record_policy2_scheduled_cycle_result)(
            scheduled_cycle.cycle_id,
            result,
            plan=plan,
            now=(now or timezone.now()),
            request_operation_id=request_operation_id,
            request_attempt_ordinal=request_attempt_ordinal,
            _manage_transaction=False,
            _locked_cycle=scheduled_cycle,
        )
    elif scheduled_cycle is not None and result.outcome is MaintenanceOutcome.BUSY:
        _record_policy2_scheduled_cycle_retry(
            scheduled_cycle.cycle_id,
            result,
            now=(now or timezone.now()),
            _manage_transaction=False,
        )
    return scheduled_cycle, plan, result


def maintain_virtual_player_v2(
    profile_id: int,
    *,
    trigger: MaintenanceTrigger,
    operation_id: UUID | str | None = None,
    attempt_ordinal: int = 1,
    now: datetime | None = None,
    admin_requires_due: bool | None = None,
    admin_schedule_disposition: MaintenanceScheduleDisposition | None = None,
    minimum_guest_count: int | None = None,
    minimum_guest_level: int | None = None,
    guest_rarity_cap: str | None = None,
    max_guest_level_step: int | None = None,
    arena_growth_objective: ArenaGrowthObjective | None = None,
    _execution_request_digest: str | None = None,
    _execution_requested_at: datetime | None = None,
    _execution_request_digest_schema: int = 3,
    _frozen_control_snapshot_digest: str | None = None,
    _routing_snapshot: RuntimeRoutingSnapshot | None = None,
    _external_reconciliation_prechecked: bool = False,
    _planning_snapshot: _MaintenancePlanningSnapshot | None = None,
    _scheduled_cycle_known_absent: bool = False,
    _scheduled_cycle_open_known: bool = False,
    _arena_excluded_training_guest_ids: tuple[int, ...] = (),
    _arena_member_id: int | None = None,
    _arena_round_ordinal: int | None = None,
    _arena_action_ordinal: int | None = None,
    _arena_slot_attempt_ordinal: int | None = None,
    _safety_attempt: MaintenanceAttempt | None = None,
    _safety_started_at: datetime | None = None,
    _safety_terminal_batch: list[tuple[MaintenanceAttempt, MaintenanceResult | MaintenanceAttemptResult]] | None = None,
) -> MaintenanceResult:
    """Plan and execute one V2 cycle without falling back to V1."""
    if isinstance(profile_id, bool) or not isinstance(profile_id, int) or profile_id < 1:
        raise ValueError("profile_id must be a positive integer")
    trigger_policy = maintenance_trigger_policy(
        trigger,
        admin_requires_due=admin_requires_due,
        admin_schedule_disposition=admin_schedule_disposition,
    )
    if _safety_attempt is None:
        safety_preflight = resolve_maintenance_hook(
            "check_v2_development_write_preflight", check_v2_development_write_preflight
        )(now=(now or timezone.now()))
        if not safety_preflight.allowed:
            return _uncommitted_maintenance_result(
                profile_id=profile_id,
                trigger_policy=trigger_policy,
                outcome=MaintenanceOutcome.PAUSED,
                reason=safety_preflight.reason,
            )
        try:
            safety_attempt = resolve_maintenance_hook("start_maintenance_attempt", start_maintenance_attempt)(
                trigger=trigger_policy.trigger,
                operation_id=operation_id,
                attempt_ordinal=attempt_ordinal,
                started_at=(_safety_started_at or now or timezone.now()),
            )
        except (DatabaseError, SafetyProviderError) as exc:
            log_safety_metric_failure(
                operation="maintenance_attempt_started",
                exc=exc,
            )
            return _uncommitted_maintenance_result(
                profile_id=profile_id,
                trigger_policy=trigger_policy,
                outcome=MaintenanceOutcome.PAUSED,
                reason="safety_provider_unavailable",
            )
    else:
        safety_attempt = _safety_attempt
        if safety_attempt.trigger is not trigger_policy.trigger:
            raise V2MaintenanceError("prepared safety attempt trigger differs from maintenance trigger")
    policy_release = None if _planning_snapshot is None else _planning_snapshot.policy_release
    grain_template = None if _planning_snapshot is None else _planning_snapshot.grain_template
    grain_template_resolved = _planning_snapshot is not None
    receipt_context: _MaintenanceExecutionReceiptContext | None = None
    if _execution_request_digest is not None:
        if operation_id is None or _execution_requested_at is None:
            raise V2MaintenanceError("maintenance execution receipt requires operation_id and requested_at")
        if int(_execution_request_digest_schema) != 3:
            raise V2MaintenanceError("arena maintenance receipts require digest schema 3")
        receipt_context = _MaintenanceExecutionReceiptContext(
            operation_id=safety_attempt.operation_id,
            attempt_ordinal=safety_attempt.attempt_ordinal,
            request_digest=_execution_request_digest,
            requested_at=_execution_requested_at,
            request_digest_schema=int(_execution_request_digest_schema),
            safety_started_at=safety_attempt.started_at,
        )
    policy_version = (
        _planning_snapshot.profile.policy_version
        if _planning_snapshot is not None
        else (
            BotProfile.objects.filter(pk=profile_id).values_list("policy_version", flat=True).first()
            if trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
            else None
        )
    )
    manages_outer_transaction = trigger_policy.trigger is MaintenanceTrigger.SCHEDULED and int(policy_version or 0) == 2
    cycle_transaction = transaction.atomic() if manages_outer_transaction else nullcontext()
    entered_commit = False
    try:
        with cycle_transaction:
            scheduled_cycle, plan, result = resolve_maintenance_hook(
                "_run_v2_maintenance_attempt", _run_v2_maintenance_attempt
            )(
                profile_id=profile_id,
                trigger_policy=trigger_policy,
                policy_version=policy_version,
                request_operation_id=safety_attempt.operation_id,
                request_attempt_ordinal=safety_attempt.attempt_ordinal,
                now=now,
                policy_release=policy_release,
                grain_template=grain_template,
                grain_template_resolved=grain_template_resolved,
                receipt_context=receipt_context,
                admin_requires_due=admin_requires_due,
                admin_schedule_disposition=admin_schedule_disposition,
                minimum_guest_count=minimum_guest_count,
                minimum_guest_level=minimum_guest_level,
                guest_rarity_cap=guest_rarity_cap,
                max_guest_level_step=max_guest_level_step,
                arena_growth_objective=arena_growth_objective,
                frozen_control_snapshot_digest=_frozen_control_snapshot_digest,
                routing_snapshot=_routing_snapshot,
                external_reconciliation_prechecked=_external_reconciliation_prechecked,
                planning_snapshot=_planning_snapshot,
                scheduled_cycle_known_absent=_scheduled_cycle_known_absent,
                scheduled_cycle_open_known=_scheduled_cycle_open_known,
                arena_excluded_training_guest_ids=_arena_excluded_training_guest_ids,
                arena_member_id=_arena_member_id,
                arena_round_ordinal=_arena_round_ordinal,
                arena_action_ordinal=_arena_action_ordinal,
                arena_slot_attempt_ordinal=_arena_slot_attempt_ordinal,
            )
            if manages_outer_transaction:
                entered_commit = True
    except DatabaseError as exc:
        # 1205/1213/3572 由 MySQL 保证回滚；规划期或写事务尚未进入 COMMIT 阶段就抛错也必未提交。
        # 仅当 COMMIT 阶段发生未知数据库/断连异常时才记为 COMMIT_UNCERTAIN。
        commit_known_rolled_back = (
            is_transient_mysql_rollback_error(exc)
            or bool(getattr(exc, "_vp_pre_commit_rollback", False))
            or (manages_outer_transaction and not entered_commit)
        )
        _finish_or_defer_safety_attempt(
            safety_attempt,
            result=(
                MaintenanceAttemptResult.FAILED
                if commit_known_rolled_back
                else MaintenanceAttemptResult.COMMIT_UNCERTAIN
            ),
            terminal_batch=_safety_terminal_batch,
        )
        if commit_known_rolled_back:
            setattr(exc, "_vp_commit_known_rolled_back", True)
        raise
    except Exception:
        _finish_or_defer_safety_attempt(
            safety_attempt,
            result=MaintenanceAttemptResult.FAILED,
            terminal_batch=_safety_terminal_batch,
        )
        raise
    except BaseException:
        # Celery worker 优雅/强制停机时可能抛出 SystemExit / Terminated，
        # 必须补写 terminal(paused) 收口，避免留下落单 started 事件误触发永久停机。
        _finish_or_defer_safety_attempt(
            safety_attempt,
            result=MaintenanceAttemptResult.PAUSED,
            terminal_batch=_safety_terminal_batch,
        )
        raise
    _finish_or_defer_safety_attempt(
        safety_attempt,
        result=result,
        terminal_batch=_safety_terminal_batch,
    )
    return result
