"""虚拟玩家 V2 维护计划锁内复核、常规工资/治疗清扫与动作执行器。"""

from __future__ import annotations

import logging
import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import Exists, IntegerField, Max, OuterRef, Subquery, Sum
from django.utils import timezone

from common.constants.virtual_players import VIRTUAL_TROOP_MAX_RECRUITMENTS_PER_CYCLE
from core.exceptions import (
    BuildingConcurrentUpgradeLimitError,
    BuildingMaxLevelError,
    BuildingUpgradingError,
    EquipmentError,
    EquipmentSlotFullError,
    GuestCapacityFullError,
    GuestFullHpError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestMaxLevelError,
    GuestNotIdleError,
    GuestNotRequirementError,
    GuestOwnershipError,
    GuestSkillAlreadyLearnedError,
    GuestTrainingInProgressError,
    InsufficientResourceError,
    InsufficientSpaceError,
    InsufficientStockError,
    InvalidHealAmountError,
    ItemNotFoundError,
    NoGuestsError,
    SalaryAlreadyPaidError,
    SkillSlotFullError,
    TechnologyConcurrentUpgradeLimitError,
    TechnologyMaxLevelError,
    TechnologyNotFoundError,
    TechnologyUpgradeInProgressError,
    TroopCapacityFullError,
    TroopRecruitmentError,
)
from core.utils.db_locks import self_lock_targets
from gameplay.constants import BuildingKeys
from gameplay.models import (
    BotExternalStrengthReconciliation,
    BotMaintenanceAttempt,
    BotMaintenanceCycle,
    BotPolicyRelease,
    BotProfile,
    Building,
    InventoryItem,
    ItemTemplate,
    Manor,
    PlayerTechnology,
    PlayerTroop,
    ResourceEvent,
    ResourceType,
)
from gameplay.services.arena.virtual_protection import is_virtual_profile_arena_training
from gameplay.services.inventory.core import GRAIN_ITEM_KEY
from gameplay.services.manor.core import (
    BuildingUpgradeQuoteStaleError,
    apply_building_upgrade_free_locked,
    apply_building_upgrade_locked,
    quote_building_upgrade,
    start_building_upgrade_locked,
)
from gameplay.services.manor.troop_capacity import get_manor_troop_remaining_space
from gameplay.services.recruitment.recruitment import recruit_troops_locked
from gameplay.services.resources import load_resource_production_basis, spend_resources_locked
from gameplay.services.runtime_configs import RuntimeRoutingError, RuntimeRoutingSnapshot, read_virtual_player_routing
from gameplay.services.technology import (
    TechnologyUpgradeQuoteStaleError,
    apply_technology_upgrade_locked,
    quote_technology_upgrade,
    start_technology_upgrade_locked,
)
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate, SalaryPayment
from guests.services.equipment import equip_guest_from_inventory_locked, equip_guest_from_virtual_template_locked
from guests.services.health import apply_medicine_item_for_guest_locked
from guests.services.recruitment_finalize_helpers import remaining_guest_capacity
from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
from guests.services.salary import SalaryBatchQuote, get_guest_salary, pay_all_salaries_locked
from guests.services.skills import learn_guest_skill_from_virtual_book_locked, learn_guest_skill_locked
from guests.services.training import (
    apply_training_locked,
    ensure_auto_training,
    quote_training,
    reduce_training_time_for_guest,
)

from . import profile_store
from .asset_policy import VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS
from .config import MaintenanceMode, VirtualPlayerConfigError
from .contracts import InvalidStrengthBudgetError, MaintenanceOutcome, MaintenanceResult, MaintenanceTrigger
from .maintenance_action_specs import (
    BuildingUpgradeActionSpec,
    EquipmentEquipActionSpec,
    GuestRecruitmentActionSpec,
    InventoryAcquisitionActionSpec,
    MaintenanceActionSpecError,
    SkillLearningActionSpec,
    TechnologyUpgradeActionSpec,
)
from .maintenance_candidate_assessment import CandidateAssessmentError
from .maintenance_candidate_helpers import (
    _apply_inventory_acquisition_locked,
    _available_warehouse_items,
    _building_quote_matches_spec,
    _equipped_gear_items,
    _guest_skills_for_guests,
    _healable_guests,
    _load_virtual_projection_pools,
    _refresh_virtual_projection_pools_for_plan,
    _salary_fallback_action_allowed,
    _skills_for_warehouse_items,
    _technology_quote_matches_spec,
)
from .maintenance_candidates import MaintenanceCandidateError
from .maintenance_cycle import CycleTrigger, record_durable_attempts_locked
from .maintenance_lifecycle import _apply_due_resource_production_settlement_locked
from .maintenance_models import (
    _GUEST_RARITY_RANK,
    MAINTENANCE_LOGGER_NAME,
    V2_MAINTENANCE_ENGINE_VERSION,
    GuestRecruitmentTemplateChangedError,
    InventoryAcquisitionUnavailable,
    MaintenancePlan,
    V2MaintenanceError,
    _atomic_if_requested,
    _cycle_action_kind_counts_from_payload,
    _MaintenancePlanningSnapshot,
    _remaining_virtual_troop_grain_budget,
    _troop_recruitment_cycle_count,
    _V2MaintenanceCandidateRejected,
    _V2MaintenanceOutcomeError,
    _virtual_troop_grain_rate_budget,
    resolve_maintenance_hook,
)
from .maintenance_planner import _build_v2_maintenance_plan_from_profile
from .maintenance_preconditions import _manor_precondition_payload, _profile_precondition_payload, _troop_counts_by_key
from .maintenance_read_models import build_locked_snapshot_strength as _build_locked_snapshot_strength
from .maintenance_read_models import (
    build_strength_summary_from_locked_values as _build_strength_summary_from_locked_values,
)
from .maintenance_read_models import guest_skill_keys_by_guest_id as _guest_skill_keys_by_guest_id
from .maintenance_resources import ResourcePlanningError, ResourcePlanningSnapshot
from .maintenance_rules import MaintenanceNoActionReason, MaintenanceRuleError, evaluate_controlled_action
from .maintenance_scheduled_cycles import _cycle_preamble_operation_id
from .maintenance_upgrade_candidates import MaintenanceUpgradeCandidateError
from .oath_policy import sync_virtual_player_oath_bonds_locked
from .policy_registry import PolicyRegistryError, get_policy_release
from .power_version import arena_power_formula_version
from .prestige_targets import VirtualPrestigeTargetPolicyError
from .projection import ProjectionRuleError
from .random_context import UnsupportedRandomDomainError, UnsupportedRngVersionError
from .recruitment import load_virtual_recruitment_pool_silver_costs
from .reference_snapshots import CORE_BUILDING_KEYS, ReferenceSnapshotError, load_manor_strength_summary
from .selectors import unresolved_external_reconciliation_profile_ids
from .stage_metrics import STAGE_ACTION_DOMAIN_WRITES, record_maintenance_stage
from .strategy import DevelopmentPlanError
from .troop_capacity import (
    ensure_virtual_troop_capacity_locked,
    get_virtual_troop_remaining_space,
    virtual_troop_capacity_for_prestige_band,
)
from .virtual_assets import free_arena_shadow_cost
from .virtual_candidate_pools import VIRTUAL_TROOP_BATCH_MIN_QUANTITY

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


def _raise_if_external_reconciliation_unresolved(profile_id: int) -> None:
    if profile_id in unresolved_external_reconciliation_profile_ids({profile_id}):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "external_reconciliation_unresolved",
        )


def _assert_locked_profile_matches_plan(
    profile: BotProfile,
    plan: MaintenancePlan,
    *,
    scheduled_cycle_id: str | None = None,
    locked_scheduled_cycle: BotMaintenanceCycle | None = None,
) -> BotMaintenanceCycle | None:
    scheduled_cycle: BotMaintenanceCycle | None = None
    if profile.engine_version != V2_MAINTENANCE_ENGINE_VERSION:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_engine_ineligible",
        )
    if profile.state not in {BotProfile.State.ACTIVE, BotProfile.State.SLOWING}:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_state_ineligible",
        )
    if plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
        has_arena_reserve = getattr(profile, "maintenance_has_arena_reserve", None)
        if has_arena_reserve is None:
            has_arena_reserve = BotProfile.objects.filter(
                pk=profile.id,
                arena_virtual_reserve__isnull=False,
            ).exists()
        if has_arena_reserve:
            has_arena_training = getattr(profile, "maintenance_has_arena_training", None)
            if has_arena_training is None:
                has_arena_training = resolve_maintenance_hook(
                    "is_virtual_profile_arena_training", is_virtual_profile_arena_training
                )(profile_id=int(profile.id))
            if has_arena_training:
                raise _V2MaintenanceOutcomeError(
                    MaintenanceOutcome.INELIGIBLE,
                    "arena_training_active",
                )
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.INELIGIBLE,
                "arena_reserve_owned",
            )
    if plan.scheduled_cycle_slot_due:
        if not scheduled_cycle_id:
            raise V2MaintenanceError("scheduled cycle due plan requires a durable cycle identity")
        if locked_scheduled_cycle is not None:
            # The scheduled path already locked this exact cycle while
            # opening it. Reusing that instance keeps the lock boundary and
            # avoids a second SELECT ... FOR UPDATE in the same transaction.
            if (
                str(locked_scheduled_cycle.cycle_id) != str(scheduled_cycle_id)
                or int(locked_scheduled_cycle.profile_id) != int(profile.id)
                or locked_scheduled_cycle.trigger != BotMaintenanceCycle.Trigger.SCHEDULED
                or locked_scheduled_cycle.status != BotMaintenanceCycle.Status.OPEN
            ):
                scheduled_cycle = None
            else:
                scheduled_cycle = locked_scheduled_cycle
        else:
            scheduled_cycle = (
                BotMaintenanceCycle.objects.select_for_update()
                .filter(
                    cycle_id=str(scheduled_cycle_id),
                    profile_id=profile.id,
                    trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
                    status=BotMaintenanceCycle.Status.OPEN,
                )
                .first()
            )
        if scheduled_cycle is None or scheduled_cycle.next_slot_due_at is None:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.INELIGIBLE,
                "scheduled_cycle_missing_or_closed",
            )
        if scheduled_cycle.next_slot_due_at > plan.planned_at:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.INELIGIBLE,
                "scheduled_cycle_slot_not_due",
            )
    elif not plan.trigger_policy.is_due(
        next_growth_at=profile.next_growth_at,
        now=plan.planned_at,
        arena_bypass_due=(
            plan.growth_policy.arena_acceleration_bypass.due
            if plan.trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION
            else None
        ),
    ):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_not_due",
        )
    if int(profile.maintenance_sequence) != plan.expected_sequence:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.BUSY,
            "maintenance_sequence_conflict",
        )
    identity = (
        int(profile.manor_id),
        int(profile.engine_version),
        int(profile.rng_version),
        int(profile.plan_schema_version),
        int(profile.policy_version),
        str(profile.policy_checksum),
    )
    expected_identity = (
        plan.manor_id,
        plan.engine_version,
        plan.rng_version,
        plan.plan_schema_version,
        plan.policy_version,
        plan.policy_checksum,
    )
    if identity != expected_identity:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.BUSY,
            "maintenance_identity_conflict",
        )
    return scheduled_cycle


def _record_ordinary_salary_batch_locked(
    *,
    profile: BotProfile,
    cycle: BotMaintenanceCycle,
    salary_quote: SalaryBatchQuote,
    guests: tuple[Guest, ...],
    salary_result: Mapping[str, Any] | None,
    reason: str,
    now: datetime,
) -> bool:
    """Persist one idempotent salary parent and one child per roster member."""

    if cycle.salary_operation_id:
        return False
    unpaid_ids = tuple(int(value) for value in salary_quote.unpaid_guest_ids)
    paid = salary_result is not None
    paid_ids = unpaid_ids if paid else ()
    total_amount = int(salary_quote.total_amount) if paid else 0
    parent_operation_id = _cycle_preamble_operation_id(cycle.cycle_id, "salary")
    parent_reason = "" if paid else (str(reason or "salary_no_action")[:64])
    attempt_specs: list[dict[str, Any]] = [
        {
            "operation_id": parent_operation_id,
            "trigger": CycleTrigger.SCHEDULED,
            "attempt_ordinal": 1,
            "outcome": (BotMaintenanceAttempt.Outcome.APPLIED if paid else BotMaintenanceAttempt.Outcome.NO_ACTION),
            "reason": parent_reason,
            "cycle": cycle,
            "receipt_operation_id": parent_operation_id,
            "shadow_cost": {
                "kind": "salary_batch",
                "guest_ids": list(unpaid_ids),
                "paid_guest_ids": list(paid_ids),
                "quoted_silver": int(salary_quote.total_amount),
                "real_silver": total_amount,
            },
            "started_at": now,
        },
    ]
    guests_by_id = {int(guest.id): guest for guest in guests}
    for guest_id in unpaid_ids:
        guest = guests_by_id.get(guest_id)
        guest_salary = (
            0 if not paid or guest is None else int(get_guest_salary(guest, salary_scale=salary_quote.salary_scale))
        )
        child_paid = guest_id in paid_ids
        attempt_specs.append(
            {
                "operation_id": _cycle_preamble_operation_id(cycle.cycle_id, "salary", guest_id),
                "trigger": CycleTrigger.SCHEDULED,
                "attempt_ordinal": 1,
                "outcome": (
                    BotMaintenanceAttempt.Outcome.APPLIED if child_paid else BotMaintenanceAttempt.Outcome.NO_ACTION
                ),
                "reason": ("" if child_paid else parent_reason),
                "cycle": cycle,
                "receipt_operation_id": parent_operation_id,
                "shadow_cost": {
                    "kind": "salary_child",
                    "guest_id": guest_id,
                    "quoted_silver": guest_salary,
                    "real_silver": guest_salary if child_paid else 0,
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
    cycle.salary_operation_id = parent_operation_id
    cycle.last_reason = parent_reason or "salary_applied"
    payload = dict(cycle.payload or {})
    payload["salary_batch"] = {
        "operation_id": parent_operation_id,
        "guest_ids": list(unpaid_ids),
        "paid_guest_ids": list(paid_ids),
        "quoted_silver": int(salary_quote.total_amount),
        "real_silver": total_amount,
    }
    cycle.payload = payload
    return True


def _run_ordinary_guest_healing_sweep_locked(
    *,
    profile: BotProfile,
    manor: Manor,
    guests: tuple[Guest, ...],
    resource_snapshot: ResourcePlanningSnapshot,
    cycle: BotMaintenanceCycle,
    now: datetime,
    reserved_silver: int = 0,
) -> bool:
    """Apply the one-per-cycle 1000-silver roster healing preamble."""

    if cycle.healing_operation_id:
        return False
    operation_id = f"{str(cycle.cycle_id)[:57]}-h"
    healable = tuple(
        sorted(
            (
                guest
                for guest in guests
                if guest.status in {GuestStatus.IDLE, GuestStatus.INJURED} and int(guest.current_hp) < int(guest.max_hp)
            ),
            key=lambda g: (-int(g.level), -int(g.max_hp), int(g.id)),
        )
    )
    total_cost = 1000 * len(healable)
    raw_available_silver = max(0, int(dict(resource_snapshot.spendable_resources).get(ResourceType.SILVER, 0)))
    # 优先预留本轮主动作所需银两，避免部分治疗占用资金导致主动作缺银回滚整事务形成死循环。
    available_silver = max(0, raw_available_silver - max(0, int(reserved_silver)))
    max_affordable_count = min(len(healable), available_silver // 1000)
    outcome = BotMaintenanceAttempt.Outcome.NO_ACTION
    reason = "no_guests_to_heal"
    healed_ids: list[int] = []
    actual_cost = 0
    if max_affordable_count > 0:
        targets_to_heal = healable[:max_affordable_count]
        actual_cost = 1000 * len(targets_to_heal)
        try:
            resolve_maintenance_hook("spend_resources_locked", spend_resources_locked)(
                manor,
                {ResourceType.SILVER: actual_cost},
                note="虚拟玩家培养前治疗",
                reason=ResourceEvent.Reason.ITEM_USE,
                sync_production=False,
            )
            for guest in targets_to_heal:
                guest.restore_full_hp()
                healed_ids.append(int(guest.id))
            outcome = BotMaintenanceAttempt.Outcome.APPLIED
            reason = ""
        except InsufficientResourceError:
            actual_cost = 0
            outcome = BotMaintenanceAttempt.Outcome.NO_ACTION
            reason = "healing_insufficient_resource"
    elif healable:
        reason = "healing_insufficient_resource"
    payload = {
        "kind": "guest_healing_sweep",
        "silver": actual_cost if healed_ids else 0,
        "requested_silver": total_cost,
        "guest_ids": [int(guest.id) for guest in healable],
        "healed_guest_ids": healed_ids,
        "real_silver": actual_cost if healed_ids else 0,
    }
    attempt_specs: list[dict[str, Any]] = [
        {
            "operation_id": operation_id,
            "trigger": CycleTrigger.SCHEDULED,
            "attempt_ordinal": 1,
            "outcome": outcome,
            "reason": reason,
            "cycle": cycle,
            "receipt_operation_id": operation_id,
            "shadow_cost": payload,
            "started_at": now,
        },
    ]
    for guest in healable:
        guest_healed = int(guest.id) in healed_ids
        attempt_specs.append(
            {
                "operation_id": _cycle_preamble_operation_id(cycle.cycle_id, "healing", int(guest.id)),
                "trigger": CycleTrigger.SCHEDULED,
                "attempt_ordinal": 1,
                "outcome": (
                    BotMaintenanceAttempt.Outcome.APPLIED if guest_healed else BotMaintenanceAttempt.Outcome.NO_ACTION
                ),
                "reason": ("" if guest_healed else reason),
                "cycle": cycle,
                "receipt_operation_id": operation_id,
                "shadow_cost": {
                    "kind": "guest_healing_child",
                    "guest_id": int(guest.id),
                    "quoted_silver": 1000,
                    "real_silver": 1000 if guest_healed else 0,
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
    cycle.healing_operation_id = operation_id
    cycle.last_reason = reason or "healing_applied"
    cycle_payload = dict(cycle.payload or {})
    cycle_payload["healing_sweep"] = {
        "operation_id": operation_id,
        "guest_ids": [int(guest.id) for guest in healable],
        "healed_guest_ids": healed_ids,
        "quoted_silver": total_cost,
        "real_silver": actual_cost if healed_ids else 0,
    }
    cycle.payload = cycle_payload
    return True


@dataclass(frozen=True, slots=True)
class _ControlledActionExecutionState:
    guests: tuple[Guest, ...]
    buildings: tuple[Building, ...]
    troop_total: int
    guest_skill_keys: dict[int, tuple[str, ...]] | None
    inventory_grants: dict[str, int] | None = None


_CONTROLLED_ACTION_LABELS: dict[str, str] = {
    BuildingUpgradeActionSpec.action_kind: "building upgrade",
    EquipmentEquipActionSpec.action_kind: "equipment equip",
    GuestRecruitmentActionSpec.action_kind: "guest recruitment",
    "training": "training",
    "troop_recruitment": "troop recruitment",
    SkillLearningActionSpec.action_kind: "skill learning",
    InventoryAcquisitionActionSpec.action_kind: "inventory acquisition",
    TechnologyUpgradeActionSpec.action_kind: "technology upgrade",
}

_CONTROLLED_ACTION_DOMAIN_ERRORS: tuple[type[Exception], ...] = (
    BuildingConcurrentUpgradeLimitError,
    BuildingMaxLevelError,
    BuildingUpgradeQuoteStaleError,
    BuildingUpgradingError,
    EquipmentError,
    EquipmentSlotFullError,
    GuestCapacityFullError,
    GuestRecruitmentTemplateChangedError,
    GuestMaxLevelError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestNotIdleError,
    GuestNotRequirementError,
    GuestSkillAlreadyLearnedError,
    GuestTrainingInProgressError,
    InsufficientSpaceError,
    InventoryAcquisitionUnavailable,
    ItemNotFoundError,
    SkillSlotFullError,
    TechnologyConcurrentUpgradeLimitError,
    TechnologyMaxLevelError,
    TechnologyNotFoundError,
    TechnologyUpgradeInProgressError,
    TechnologyUpgradeQuoteStaleError,
    TroopRecruitmentError,
)


def _execute_guest_healing_action_locked(
    manor: Manor,
    plan: MaintenancePlan,
    *,
    revalidation_strength: Any,
) -> tuple[MaintenanceOutcome, str, str]:
    """执行已冻结的门客治疗动作并校验战力不变式。"""
    try:
        with transaction.atomic():
            assert plan.target_id is not None
            assert plan.medicine_quote is not None
            apply_medicine_item_for_guest_locked(
                manor,
                plan.target_id,
                plan.medicine_quote.item_id,
                expected_quote=plan.medicine_quote,
            )
            assert plan.intent is not None
            if revalidation_strength != plan.intent.strength_after:
                raise V2MaintenanceError("committed guest healing strength differs from its frozen intent")
    except (InsufficientResourceError, InsufficientStockError) as exc:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.BUSY,
            "resource_snapshot_changed",
        ) from exc
    except (
        GuestFullHpError,
        GuestItemConfigurationError,
        GuestItemOwnershipError,
        GuestNotIdleError,
        GuestOwnershipError,
        InvalidHealAmountError,
    ):
        return MaintenanceOutcome.NO_ACTION, plan.action_kind or "", MaintenanceNoActionReason.DOMAIN_CONSTRAINT.value
    return MaintenanceOutcome.APPLIED, plan.action_kind or "", ""


def _execute_training_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    locked_guest: Guest | None,
    arena_free_subsidy: bool,
    grain_template: ItemTemplate | None,
    grain_template_resolved: bool,
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert plan.target_id is not None
    assert plan.rng_seed is not None
    assert locked_guest is not None
    if arena_free_subsidy:
        applied_guest = apply_training_locked(
            manor,
            plan.target_id,
            levels=plan.training_levels,
            rng=random.Random(plan.rng_seed),
            sync_production=False,
            free_subsidy=True,
            auto_allocate_points=True,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
            _locked_guest=locked_guest,
        )
    elif plan.policy_version == 2:
        # V2 training starts or accelerates the formal timer. The level is
        # changed only by the normal training completion worker, so this action
        # cannot create a high-level direct jump.
        training_quote = quote_training(locked_guest, levels=1, allow_active_training=True)
        resolve_maintenance_hook("spend_resources_locked", spend_resources_locked)(
            manor,
            training_quote.resource_cost,
            note=f"培养 {locked_guest.template.name}",
            reason=ResourceEvent.Reason.TRAINING_COST,
            sync_production=False,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )
        if locked_guest.training_complete_at is None:
            resolve_maintenance_hook("ensure_auto_training", ensure_auto_training)(locked_guest, now=plan.planned_at)
            locked_guest.refresh_from_db()
        if locked_guest.training_complete_at is None:
            raise GuestTrainingInProgressError(locked_guest)
        remaining_seconds = max(
            1,
            int((locked_guest.training_complete_at - plan.planned_at).total_seconds()),
        )
        resolve_maintenance_hook("reduce_training_time_for_guest", reduce_training_time_for_guest)(
            locked_guest,
            max(60, min(remaining_seconds, remaining_seconds // 4 or 1)),
            now=plan.planned_at,
        )
        locked_guest.refresh_from_db()
        applied_guest = locked_guest
    else:
        applied_guest = apply_training_locked(
            manor,
            plan.target_id,
            levels=plan.training_levels,
            rng=random.Random(plan.rng_seed),
            sync_production=False,
            auto_allocate_points=True,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
            _locked_guest=locked_guest,
        )
    updated_guests = tuple(applied_guest if int(guest.id) == int(applied_guest.id) else guest for guest in state.guests)
    return _ControlledActionExecutionState(
        guests=updated_guests,
        buildings=state.buildings,
        troop_total=state.troop_total,
        guest_skill_keys=state.guest_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_troop_recruitment_action_locked(
    *,
    profile: BotProfile,
    manor: Manor,
    plan: MaintenancePlan,
    locked_scheduled_cycle: BotMaintenanceCycle | None = None,
    policy_release: BotPolicyRelease | None,
    production_basis: Any,
    grain_template: ItemTemplate | None,
    grain_template_resolved: bool,
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert plan.troop_recruitment_quote is not None
    assert plan.intent is not None
    if plan.policy_version == 2 and plan.troop_recruitment_quote.troop_key in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
        raise TroopRecruitmentError("虚拟玩家不支持招募探子")
    if plan.policy_version == 2 and plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
        cycle_troop_count = _troop_recruitment_cycle_count(
            covered_action_kinds=plan.cycle_covered_action_kinds,
            action_kind_counts=plan.cycle_action_kind_counts,
        )
        effective_cycle = locked_scheduled_cycle
        if effective_cycle is None:
            effective_cycle = (
                BotMaintenanceCycle.objects.filter(
                    profile_id=profile.id,
                    trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
                    status=BotMaintenanceCycle.Status.OPEN,
                )
                .only("covered_action_kinds", "payload")
                .first()
            )
        if effective_cycle is not None:
            locked_cycle_payload = effective_cycle.payload if isinstance(effective_cycle.payload, Mapping) else {}
            cycle_troop_count = max(
                cycle_troop_count,
                _troop_recruitment_cycle_count(
                    covered_action_kinds=tuple(effective_cycle.covered_action_kinds or ()),
                    action_kind_counts=_cycle_action_kind_counts_from_payload(locked_cycle_payload),
                ),
            )
        if cycle_troop_count >= VIRTUAL_TROOP_MAX_RECRUITMENTS_PER_CYCLE:
            raise _V2MaintenanceCandidateRejected(
                business_key=plan.intent.business_key,
                reason="troop_cycle_limit_reached",
            )
    if getattr(plan.troop_recruitment_quote, "source", "recruitment") == "virtual":
        from battle.models import TroopTemplate

        virtual_quote = plan.troop_recruitment_quote
        troop_template = TroopTemplate.objects.select_for_update().filter(key=virtual_quote.troop_key).first()
        if troop_template is None:
            raise TroopRecruitmentError("虚拟护院模板缺失")
        policy_payload = (
            policy_release.payload
            if policy_release is not None
            else get_policy_release(
                version=plan.policy_version,
                expected_checksum=plan.policy_checksum,
            ).payload
        )
        virtual_capacity = virtual_troop_capacity_for_prestige_band(
            policy_payload=policy_payload,
            prestige_band=plan.current_prestige_band,
        )
        try:
            ensure_virtual_troop_capacity_locked(
                manor,
                virtual_quote.quantity,
                virtual_capacity=virtual_capacity,
            )
        except TroopCapacityFullError as exc:
            if plan.policy_version == 2 and plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
                physical_remaining = get_manor_troop_remaining_space(manor)
                virtual_remaining = get_virtual_troop_remaining_space(
                    manor,
                    virtual_capacity=virtual_capacity,
                )
                raise _V2MaintenanceCandidateRejected(
                    business_key=plan.intent.business_key,
                    reason=(
                        "troop_prestige_cap_reached"
                        if virtual_remaining < VIRTUAL_TROOP_BATCH_MIN_QUANTITY
                        else (
                            "troop_capacity_full"
                            if physical_remaining < VIRTUAL_TROOP_BATCH_MIN_QUANTITY
                            else "troop_capacity_changed"
                        )
                    ),
                ) from exc
            raise TroopRecruitmentError(str(exc)) from exc
        hourly_grain_rate = float(dict(production_basis.hourly_rates).get(ResourceType.GRAIN.value, 0.0))
        net_hourly_grain_rate = hourly_grain_rate - float(production_basis.personnel_grain_cost_per_hour)
        if net_hourly_grain_rate < float(virtual_quote.quantity) or int(
            virtual_quote.virtual_grain_cost
        ) > resolve_maintenance_hook("_remaining_virtual_troop_grain_budget", _remaining_virtual_troop_grain_budget)(
            profile_id=int(profile.id),
            production_budget=_virtual_troop_grain_rate_budget(production_basis),
            now=plan.planned_at,
        ):
            if plan.policy_version == 2 and plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
                raise _V2MaintenanceCandidateRejected(
                    business_key=plan.intent.business_key,
                    reason="troop_grain_rate_limited",
                )
            raise TroopRecruitmentError("虚拟护院招募粮食消耗超过当前净产粮速率")
        resolve_maintenance_hook("spend_resources_locked", spend_resources_locked)(
            manor,
            {
                ResourceType.SILVER: int(virtual_quote.virtual_silver_cost),
                ResourceType.GRAIN: int(virtual_quote.virtual_grain_cost),
            },
            note=f"虚拟培养护院 {virtual_quote.troop_name}",
            reason=ResourceEvent.Reason.RECRUIT_COST,
            sync_production=False,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )
        troop_row = (
            PlayerTroop.objects.select_for_update()
            .filter(manor_id=manor.id, troop_template_id=troop_template.id)
            .first()
        )
        if troop_row is None:
            PlayerTroop.objects.create(
                manor=manor,
                troop_template=troop_template,
                count=virtual_quote.quantity,
            )
        else:
            troop_row.count = int(troop_row.count) + int(virtual_quote.quantity)
            troop_row.save(update_fields=["count", "updated_at"])
    else:
        recruit_troops_locked(
            manor,
            plan.troop_recruitment_quote,
            now=plan.planned_at,
        )
    return _ControlledActionExecutionState(
        guests=state.guests,
        buildings=state.buildings,
        troop_total=state.troop_total + int(plan.troop_recruitment_quote.quantity),
        guest_skill_keys=state.guest_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_guest_recruitment_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert isinstance(plan.action_spec, GuestRecruitmentActionSpec)
    if plan.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION:
        raise V2MaintenanceError("instant guest recruitment is reserved for arena acceleration")
    recruitment_spec = plan.action_spec
    if (
        resolve_maintenance_hook("remaining_guest_capacity", remaining_guest_capacity)(manor)
        < recruitment_spec.quantity
    ):
        raise GuestCapacityFullError()
    template = (
        GuestTemplate.objects.select_for_update()
        .filter(
            pk=recruitment_spec.template_id,
            key=recruitment_spec.template_key,
            recruitable=True,
            is_hermit=False,
            is_world_unique=False,
        )
        .exclude(rarity=GuestRarity.ORANGE)
        .first()
    )
    if template is None:
        raise GuestRecruitmentTemplateChangedError()
    if str(template.rarity) != recruitment_spec.rarity or str(template.archetype) != recruitment_spec.archetype:
        raise GuestRecruitmentTemplateChangedError()
    if (
        plan.recruitment_rarity_cap is not None
        and _GUEST_RARITY_RANK.get(str(template.rarity), len(_GUEST_RARITY_RANK))
        > _GUEST_RARITY_RANK[plan.recruitment_rarity_cap]
    ):
        raise GuestRecruitmentTemplateChangedError()
    created_guest_rows: list[Guest] = []
    for ordinal in range(recruitment_spec.quantity):
        rng = random.Random(recruitment_spec.rng_seed + ordinal)
        created_guest_rows.append(
            create_guest_from_template(
                manor=manor,
                template=template,
                rarity=recruitment_spec.rarity,
                archetype=recruitment_spec.archetype,
                custom_name=build_recruitment_custom_name(template, rng),
                rng=rng,
                grant_skills=False,
                assign_fallback_avatar=True,
                save=True,
            )
        )
    created_guests = tuple(created_guest_rows)
    from guests.models import GuestSkill
    from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

    mandatory_skills = list(template.initial_skills.filter(key__in=UNFORGETTABLE_SKILL_KEYS).order_by("id"))
    updated_guest_skill_keys: dict[int, tuple[str, ...]] | None = (
        dict(state.guest_skill_keys) if state.guest_skill_keys is not None else None
    )
    if mandatory_skills and created_guests:
        GuestSkill.objects.bulk_create(
            [
                GuestSkill(guest=created_guest, skill=mandatory_skill, source=GuestSkill.Source.TEMPLATE)
                for created_guest in created_guests
                for mandatory_skill in mandatory_skills
            ],
            ignore_conflicts=True,
        )
        if updated_guest_skill_keys is not None:
            mandatory_skill_keys = tuple(str(skill.key) for skill in mandatory_skills)
            for created_guest in created_guests:
                updated_guest_skill_keys[int(created_guest.id)] = mandatory_skill_keys
    sync_virtual_player_oath_bonds_locked(manor, guests=(*state.guests, *created_guests))
    for created_guest in created_guests:
        resolve_maintenance_hook("ensure_auto_training", ensure_auto_training)(created_guest, now=plan.planned_at)
    return _ControlledActionExecutionState(
        guests=(*state.guests, *created_guests),
        buildings=state.buildings,
        troop_total=state.troop_total,
        guest_skill_keys=updated_guest_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_building_upgrade_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    arena_free_subsidy: bool,
    revalidation_buildings: tuple[Building, ...],
    revalidation_technology_levels: dict[str, int],
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert isinstance(plan.action_spec, BuildingUpgradeActionSpec)
    from core.utils.db_locks import self_lock_targets

    locked_building = (
        Building.objects.select_for_update(of=self_lock_targets())
        .select_related("building_type")
        .filter(pk=plan.action_spec.building_id, manor_id=manor.id)
        .first()
    )
    if locked_building is None:
        raise BuildingUpgradeQuoteStaleError("building upgrade target no longer exists")
    building_quote = quote_building_upgrade(
        manor,
        locked_building,
        buildings=revalidation_buildings,
        technology_levels=revalidation_technology_levels,
    )
    if not _building_quote_matches_spec(building_quote, plan.action_spec):
        raise BuildingUpgradeQuoteStaleError("building upgrade inputs changed")
    if arena_free_subsidy:
        if plan.action_spec.building_key != BuildingKeys.JUXIAN_ZHUANG:
            raise V2MaintenanceError("arena free building action must target Juxianzhuang")
        apply_building_upgrade_free_locked(
            manor,
            locked_building,
            building_quote,
            buildings=revalidation_buildings,
            technology_levels=revalidation_technology_levels,
        )
    elif plan.policy_version == 2:
        resolve_maintenance_hook("start_building_upgrade_locked", start_building_upgrade_locked)(
            manor,
            locked_building,
            building_quote,
            sync_production=False,
            buildings=revalidation_buildings,
            technology_levels=revalidation_technology_levels,
            now=plan.planned_at,
        )
    else:
        apply_building_upgrade_locked(
            manor,
            locked_building,
            building_quote,
            sync_production=False,
            buildings=revalidation_buildings,
            technology_levels=revalidation_technology_levels,
        )
    updated_buildings = tuple(
        locked_building if int(building.id) == int(locked_building.id) else building
        for building in revalidation_buildings
    )
    if plan.action_spec.building_key == BuildingKeys.OATH_GROVE and not locked_building.is_upgrading:
        manor.invalidate_building_cache()
        sync_virtual_player_oath_bonds_locked(manor, guests=state.guests)
    return _ControlledActionExecutionState(
        guests=state.guests,
        buildings=updated_buildings,
        troop_total=state.troop_total,
        guest_skill_keys=state.guest_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_equipment_equip_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    locked_guest: Guest | None,
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert locked_guest is not None
    assert isinstance(plan.action_spec, EquipmentEquipActionSpec)
    if plan.action_spec.source == "virtual":
        equip_kwargs: dict[str, Any] = {
            "expected_template_key": plan.action_spec.item_key,
            "expected_slot": plan.action_spec.slot,
        }
        if plan.action_spec.replace_gear_item_id is not None:
            equip_kwargs["replace_gear_item_id"] = plan.action_spec.replace_gear_item_id
        resolve_maintenance_hook("equip_guest_from_virtual_template_locked", equip_guest_from_virtual_template_locked)(
            manor,
            locked_guest,
            plan.action_spec.item_template_id,
            **equip_kwargs,
        )
    else:
        equip_guest_from_inventory_locked(
            manor,
            locked_guest,
            plan.action_spec.inventory_item_id,
            expected_template_key=plan.action_spec.item_key,
            expected_slot=plan.action_spec.slot,
        )
    updated_guests = tuple(locked_guest if int(guest.id) == int(locked_guest.id) else guest for guest in state.guests)
    return _ControlledActionExecutionState(
        guests=updated_guests,
        buildings=state.buildings,
        troop_total=state.troop_total,
        guest_skill_keys=state.guest_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_skill_learning_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    locked_guest: Guest | None,
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert locked_guest is not None
    assert isinstance(plan.action_spec, SkillLearningActionSpec)
    if plan.action_spec.source == "virtual":
        skill_kwargs: dict[str, Any] = {
            "expected_skill_id": plan.action_spec.skill_id,
            "expected_item_key": plan.action_spec.item_key,
        }
        if plan.action_spec.replace_guest_skill_id is not None:
            skill_kwargs["replace_guest_skill_id"] = plan.action_spec.replace_guest_skill_id
        learn_guest_skill_from_virtual_book_locked(
            manor,
            locked_guest,
            plan.action_spec.item_template_id,
            **skill_kwargs,
        )
    else:
        learn_guest_skill_locked(
            manor,
            locked_guest,
            plan.action_spec.inventory_item_id,
            expected_skill_id=plan.action_spec.skill_id,
        )
    updated_skill_keys = state.guest_skill_keys
    if updated_skill_keys is not None:
        copied = dict(updated_skill_keys)
        existing_keys = tuple(
            key
            for key in copied.get(int(locked_guest.id), ())
            if plan.action_spec.replace_skill_key is None or key != plan.action_spec.replace_skill_key
        )
        if plan.action_spec.skill_key not in existing_keys:
            copied[int(locked_guest.id)] = (*existing_keys, plan.action_spec.skill_key)
        else:
            copied[int(locked_guest.id)] = existing_keys
        updated_skill_keys = copied
    return _ControlledActionExecutionState(
        guests=state.guests,
        buildings=state.buildings,
        troop_total=state.troop_total,
        guest_skill_keys=updated_skill_keys,
        inventory_grants=state.inventory_grants,
    )


def _execute_technology_upgrade_action_locked(
    *,
    manor: Manor,
    plan: MaintenancePlan,
    revalidation_technologies: tuple[Any, ...],
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    assert isinstance(plan.action_spec, TechnologyUpgradeActionSpec)
    technology_quote = resolve_maintenance_hook("quote_technology_upgrade", quote_technology_upgrade)(
        manor,
        plan.action_spec.technology_key,
        technologies=revalidation_technologies,
    )
    if not _technology_quote_matches_spec(technology_quote, plan.action_spec):
        raise TechnologyUpgradeQuoteStaleError("technology upgrade inputs changed")
    if plan.policy_version == 2:
        start_technology_upgrade_locked(
            manor,
            technology_quote,
            sync_production=False,
            technologies=revalidation_technologies,
            technologies_locked=True,
            now=plan.planned_at,
        )
    else:
        apply_technology_upgrade_locked(
            manor,
            technology_quote,
            sync_production=False,
            technologies=revalidation_technologies,
            technologies_locked=True,
        )
    return state


def _dispatch_controlled_action_locked(
    *,
    profile: BotProfile,
    manor: Manor,
    plan: MaintenancePlan,
    locked_guest: Guest | None,
    locked_scheduled_cycle: BotMaintenanceCycle | None = None,
    arena_free_subsidy: bool,
    policy_release: BotPolicyRelease | None,
    production_basis: Any,
    grain_template: ItemTemplate | None,
    grain_template_resolved: bool,
    revalidation_buildings: tuple[Building, ...],
    revalidation_technologies: tuple[Any, ...],
    revalidation_technology_levels: dict[str, int],
    state: _ControlledActionExecutionState,
) -> _ControlledActionExecutionState:
    """按动作类型分发受控维护写操作，返回更新后的战力重算状态。"""
    action_kind = plan.action_kind
    if action_kind == "training":
        return _execute_training_action_locked(
            manor=manor,
            plan=plan,
            locked_guest=locked_guest,
            arena_free_subsidy=arena_free_subsidy,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
            state=state,
        )
    if action_kind == "troop_recruitment":
        return _execute_troop_recruitment_action_locked(
            profile=profile,
            manor=manor,
            plan=plan,
            locked_scheduled_cycle=locked_scheduled_cycle,
            policy_release=policy_release,
            production_basis=production_basis,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
            state=state,
        )
    if action_kind == GuestRecruitmentActionSpec.action_kind:
        return _execute_guest_recruitment_action_locked(manor=manor, plan=plan, state=state)
    if action_kind == BuildingUpgradeActionSpec.action_kind:
        return _execute_building_upgrade_action_locked(
            manor=manor,
            plan=plan,
            arena_free_subsidy=arena_free_subsidy,
            revalidation_buildings=revalidation_buildings,
            revalidation_technology_levels=revalidation_technology_levels,
            state=state,
        )
    if action_kind == EquipmentEquipActionSpec.action_kind:
        return _execute_equipment_equip_action_locked(manor=manor, plan=plan, locked_guest=locked_guest, state=state)
    if action_kind == SkillLearningActionSpec.action_kind:
        return _execute_skill_learning_action_locked(manor=manor, plan=plan, locked_guest=locked_guest, state=state)
    if action_kind == InventoryAcquisitionActionSpec.action_kind:
        assert isinstance(plan.action_spec, InventoryAcquisitionActionSpec)
        grants = resolve_maintenance_hook("_apply_inventory_acquisition_locked", _apply_inventory_acquisition_locked)(
            manor,
            plan.action_spec,
            now=plan.planned_at,
        )
        return _ControlledActionExecutionState(
            guests=state.guests,
            buildings=state.buildings,
            troop_total=state.troop_total,
            guest_skill_keys=state.guest_skill_keys,
            inventory_grants=grants,
        )
    if action_kind == TechnologyUpgradeActionSpec.action_kind:
        return _execute_technology_upgrade_action_locked(
            manor=manor,
            plan=plan,
            revalidation_technologies=revalidation_technologies,
            state=state,
        )
    raise V2MaintenanceError(f"unsupported V2 maintenance action: {action_kind}")


@_atomic_if_requested
@record_maintenance_stage(STAGE_ACTION_DOMAIN_WRITES)
def execute_virtual_player_v2_maintenance_plan(
    plan: MaintenancePlan,
    *,
    _policy_release: BotPolicyRelease | None = None,
    _routing_snapshot: RuntimeRoutingSnapshot | None = None,
    _grain_template: ItemTemplate | None = None,
    _grain_template_resolved: bool = False,
    _scheduled_cycle_id: str | None = None,
    _locked_scheduled_cycle: BotMaintenanceCycle | None = None,
    _run_ordinary_preamble: bool = False,
    _locked_profile: BotProfile | None = None,
    _manage_transaction: bool = True,
) -> MaintenanceResult:
    """Revalidate and atomically execute one frozen V2 maintenance plan."""
    if not isinstance(plan, MaintenancePlan):
        raise V2MaintenanceError("plan must be a MaintenancePlan")
    if _locked_profile is None:
        try:
            profile = profile_store.lock_maintained_profile(
                plan.profile_id,
                nowait=True,
                expected_v2_routing=_routing_snapshot,
                include_arena_reserve_guard=(plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED),
            )
        except profile_store.ProfileLockUnavailable as exc:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "profile_busy",
            ) from exc
        if profile is None:
            still_eligible = BotProfile.objects.filter(
                pk=plan.profile_id,
                engine_version=V2_MAINTENANCE_ENGINE_VERSION,
                state__in=[BotProfile.State.ACTIVE, BotProfile.State.SLOWING],
            ).exists()
            raise _V2MaintenanceOutcomeError(
                (MaintenanceOutcome.BUSY if still_eligible else MaintenanceOutcome.INELIGIBLE),
                "profile_busy" if still_eligible else "profile_ineligible",
            )
    else:
        profile = _locked_profile
        if int(profile.id) != int(plan.profile_id):
            raise V2MaintenanceError("locked profile does not match maintenance plan")
    locked_scheduled_cycle = _assert_locked_profile_matches_plan(
        profile,
        plan,
        scheduled_cycle_id=_scheduled_cycle_id,
        locked_scheduled_cycle=_locked_scheduled_cycle,
    )
    routing_guard_matches = bool(getattr(profile, "maintenance_routing_matches", False))
    if _routing_snapshot is None or not routing_guard_matches:
        try:
            routing = resolve_maintenance_hook("read_virtual_player_routing", read_virtual_player_routing)()
        except RuntimeRoutingError as exc:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.PAUSED,
                "routing_unavailable",
            ) from exc
    else:
        routing = _routing_snapshot
    if (
        routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE
        or not routing.persisted
        or routing.revision != plan.routing_revision
    ):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "maintenance_routing_changed",
        )

    planning_snapshot = plan.planning_snapshot
    fast_batch_revalidation_candidate = bool(
        planning_snapshot is not None
        and _policy_release is not None
        and not plan.resource_production_deltas
        and plan.forced_settlement_decision.combined_units == 0
    )
    unresolved_reconciliation = BotExternalStrengthReconciliation.objects.filter(
        profile_id=profile.id,
    ).exclude(status=BotExternalStrengthReconciliation.Status.APPLIED)
    current_grain_item = (
        InventoryItem.objects.filter(
            manor_id=OuterRef("pk"),
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__key=GRAIN_ITEM_KEY,
        )
        .order_by("id")
        .values("quantity")[:1]
    )
    manor_queryset = Manor.objects.annotate(
        maintenance_current_grain=Subquery(current_grain_item),
        maintenance_has_unresolved_reconciliation=Exists(unresolved_reconciliation),
    )
    if fast_batch_revalidation_candidate:
        current_core_building_level = (
            Building.objects.filter(
                manor_id=OuterRef("pk"),
                building_type__key__in=CORE_BUILDING_KEYS,
            )
            .order_by()
            .values("manor_id")
            .annotate(value=Max("level"))
            .values("value")[:1]
        )
        current_troop_total = (
            PlayerTroop.objects.filter(manor_id=OuterRef("pk"))
            .order_by()
            .values("manor_id")
            .annotate(value=Sum("count"))
            .values("value")[:1]
        )
        manor_queryset = manor_queryset.annotate(
            maintenance_core_building_level=Subquery(
                current_core_building_level,
                output_field=IntegerField(),
            ),
            maintenance_troop_total=Subquery(
                current_troop_total,
                output_field=IntegerField(),
            ),
        )
    manor = manor_queryset.select_for_update().filter(pk=plan.manor_id).first()
    if manor is None or int(profile.manor_id) != int(manor.id):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_manor_ineligible",
        )
    if bool(getattr(manor, "maintenance_has_unresolved_reconciliation", False)):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "external_reconciliation_unresolved",
        )

    revalidation_guest_query = Guest.objects.filter(manor_id=manor.id).select_related("template")
    if plan.policy_version != 2:
        salary_paid = SalaryPayment.objects.filter(
            guest_id=OuterRef("pk"),
            for_date=timezone.localdate(plan.planned_at),
        )
        revalidation_guest_query = revalidation_guest_query.annotate(maintenance_salary_paid=Exists(salary_paid))
    revalidation_guest_query = revalidation_guest_query.select_for_update(of=self_lock_targets())
    revalidation_guests = tuple(revalidation_guest_query.order_by("id"))
    locked_guest = None
    if plan.target_id is not None and plan.action_kind != "guest_healing":
        locked_guest = next(
            (guest for guest in revalidation_guests if int(guest.id) == int(plan.target_id)),
            None,
        )
        if locked_guest is None:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_target_changed",
            )
    paid_guest_ids = (
        frozenset()
        if plan.policy_version == 2
        else frozenset(
            int(guest.id) for guest in revalidation_guests if bool(getattr(guest, "maintenance_salary_paid", False))
        )
    )
    fast_batch_revalidation = bool(fast_batch_revalidation_candidate and manor.resource_updated_at == plan.planned_at)
    if fast_batch_revalidation:
        assert planning_snapshot is not None
        source_profile = planning_snapshot.profile
        source_manor = source_profile.manor
        if _profile_precondition_payload(profile) != _profile_precondition_payload(source_profile):
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        if _manor_precondition_payload(manor) != _manor_precondition_payload(source_manor):
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        current_guest_ids = tuple(int(guest.id) for guest in revalidation_guests)
        if current_guest_ids != plan.salary_quote.guest_ids:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        current_unpaid_guest_ids = (
            ()
            if plan.policy_version == 2
            else tuple(guest_id for guest_id in current_guest_ids if guest_id not in paid_guest_ids)
        )
        if current_unpaid_guest_ids != plan.salary_quote.unpaid_guest_ids:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        current_grain = getattr(manor, "maintenance_current_grain", None)
        expected_resources = dict(plan.resource_planning_snapshot.current_resources)
        if int(manor.silver or 0) != int(expected_resources.get(ResourceType.SILVER, 0)) or int(
            current_grain if current_grain is not None else manor.grain or 0
        ) != int(expected_resources.get(ResourceType.GRAIN, 0)):
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "resource_snapshot_changed",
            )
        revalidation_guest_skill_keys: dict[int, tuple[str, ...]] | None = _guest_skill_keys_by_guest_id(
            planning_snapshot.guest_skills
        )
        revalidation_strength = _build_strength_summary_from_locked_values(
            manor=manor,
            guests=revalidation_guests,
            core_building_level=int(getattr(manor, "maintenance_core_building_level", 0) or 0),
            troop_total=int(getattr(manor, "maintenance_troop_total", 0) or 0),
            guest_skill_keys_by_guest=revalidation_guest_skill_keys,
        )
        if revalidation_strength != plan.strength_before:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        revalidation_buildings = planning_snapshot.buildings
        revalidation_technologies = planning_snapshot.technologies
        if plan.action_kind == BuildingUpgradeActionSpec.action_kind:
            revalidation_buildings = tuple(
                Building.objects.filter(manor_id=manor.id)
                .select_related("building_type")
                .order_by("building_type__key", "id")
            )
        elif plan.action_kind == TechnologyUpgradeActionSpec.action_kind:
            revalidation_technologies = tuple(
                PlayerTechnology.objects.select_for_update().filter(manor_id=manor.id).order_by("tech_key", "id")
            )
        revalidation_technology_levels = {
            str(technology.tech_key): int(technology.level) for technology in revalidation_technologies
        }
        revalidation_troop_counts = planning_snapshot.troop_counts
        if plan.policy_version != 2 and plan.action_kind == "troop_recruitment" and int(manor.retainer_count or 0) > 0:
            revalidation_troop_counts = _troop_counts_by_key(int(manor.id))
        revalidation_warehouse_items = planning_snapshot.warehouse_items
        revalidation_grain_template = planning_snapshot.grain_template
        revalidation_medicine_items: tuple[InventoryItem, ...] = ()
        production_basis = planning_snapshot.production_basis
        skip_resource_settlement = True
        revalidated = plan
    else:
        revalidation_buildings = tuple(
            Building.objects.filter(manor_id=manor.id)
            .select_related("building_type")
            .order_by("building_type__key", "id")
        )
        revalidation_technologies = tuple(
            PlayerTechnology.objects.select_for_update().filter(manor_id=manor.id).order_by("tech_key", "id")
        )
        revalidation_technology_levels = {
            str(technology.tech_key): int(technology.level) for technology in revalidation_technologies
        }
        revalidation_guest_skill_keys = (
            _guest_skill_keys_by_guest_id(_guest_skills_for_guests(revalidation_guests))
            if arena_power_formula_version() >= 2
            else None
        )
        revalidation_strength = resolve_maintenance_hook("load_manor_strength_summary", load_manor_strength_summary)(
            manor_id=manor.id,
            guests=revalidation_guests,
            guest_skill_keys_by_guest=revalidation_guest_skill_keys,
        )
        production_basis = (
            load_resource_production_basis(
                manor,
                retainer_count=(0 if plan.policy_version == 2 else None),
            )
            if _policy_release is None
            else load_resource_production_basis(
                manor,
                guest_count=len(revalidation_guests),
                troop_count=int(revalidation_strength.components.get("troop_total", 0)),
                retainer_count=(0 if plan.policy_version == 2 else int(manor.retainer_count or 0)),
                buildings=revalidation_buildings,
                technology_levels=revalidation_technology_levels,
            )
        )
        revalidation_troop_counts = (
            ()
            if plan.policy_version == 2 or int(manor.retainer_count or 0) <= 0
            else _troop_counts_by_key(int(manor.id))
        )
        revalidation_warehouse_items = _available_warehouse_items(int(manor.id))
        revalidation_grain_template = next(
            (item.template for item in revalidation_warehouse_items if item.template.key == GRAIN_ITEM_KEY),
            None,
        )
        revalidation_medicine_items = (
            tuple(
                item
                for item in revalidation_warehouse_items
                if item.template.effect_type == ItemTemplate.EffectType.MEDICINE
            )
            if _healable_guests(revalidation_guests)
            else ()
        )
        virtual_pools = _refresh_virtual_projection_pools_for_plan(
            plan,
            plan.virtual_projection_pools
            or resolve_maintenance_hook("_load_virtual_projection_pools", _load_virtual_projection_pools)(
                planned_at=plan.planned_at
            ),
        )
        revalidation_snapshot = _MaintenancePlanningSnapshot(
            profile=profile,
            guests=revalidation_guests,
            buildings=revalidation_buildings,
            technologies=revalidation_technologies,
            gear_items=_equipped_gear_items(
                int(manor.id),
                guest_ids=tuple(int(guest.id) for guest in revalidation_guests),
            ),
            strength=revalidation_strength,
            paid_guest_ids=paid_guest_ids,
            troop_counts=revalidation_troop_counts,
            medicine_items=revalidation_medicine_items,
            guest_skills=_guest_skills_for_guests(revalidation_guests),
            skills=_skills_for_warehouse_items(revalidation_warehouse_items),
            warehouse_items=revalidation_warehouse_items,
            # Policy 2 uses the batch-loaded virtual inventory pool below; the
            # legacy profile allowlist is not part of its candidate source.
            inventory_templates=(),
            production_basis=production_basis,
            policy_release=_policy_release,
            virtual_skill_books=virtual_pools.skill_books,
            virtual_skills=virtual_pools.skills,
            virtual_gear_templates=virtual_pools.gear_templates,
            virtual_inventory_templates=virtual_pools.inventory_templates,
            rare_inventory_quantity_today=virtual_pools.rare_inventory_quantity_today,
            recruitment_pool_silver_costs=(
                plan.planning_snapshot.recruitment_pool_silver_costs
                if plan.planning_snapshot is not None
                else load_virtual_recruitment_pool_silver_costs()
            ),
        )
        skip_resource_settlement = False

        try:
            revalidated = _build_v2_maintenance_plan_from_profile(
                profile=profile,
                manor=manor,
                routing=routing,
                trigger_policy=plan.trigger_policy,
                planned_at=plan.planned_at,
                minimum_guest_count=plan.minimum_guest_count,
                minimum_guest_level=plan.minimum_guest_level,
                guest_rarity_cap=plan.guest_rarity_cap,
                max_guest_level_step=plan.max_guest_level_step,
                arena_growth_objective=plan.arena_growth_objective,
                arena_excluded_training_guest_ids=plan.arena_excluded_training_guest_ids,
                cycle_covered_action_kinds=plan.cycle_covered_action_kinds,
                cycle_action_kind_counts=plan.cycle_action_kind_counts,
                cycle_action_attempt_counts=plan.cycle_action_attempt_counts,
                cycle_coverage_debt=plan.cycle_coverage_debt,
                cycle_pacing=plan.cycle_pacing,
                cycle_guest_count_target=plan.ordinary_guest_count_target,
                cycle_guest_count_target_frozen=(
                    plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED and plan.scheduled_cycle_slot_due
                ),
                candidate_exclusions=plan.candidate_exclusions,
                candidate_pool_cooldown_kinds=plan.candidate_pool_cooldown_kinds,
                scheduled_cycle_slot_due=plan.scheduled_cycle_slot_due,
                planning_snapshot=revalidation_snapshot,
                frozen_control_snapshot_digest=plan.control_snapshot_digest,
            )
        except _V2MaintenanceOutcomeError:
            raise
        except (
            DevelopmentPlanError,
            InvalidStrengthBudgetError,
            MaintenanceActionSpecError,
            CandidateAssessmentError,
            MaintenanceCandidateError,
            MaintenanceUpgradeCandidateError,
            ResourcePlanningError,
            MaintenanceRuleError,
            PolicyRegistryError,
            ProjectionRuleError,
            ReferenceSnapshotError,
            UnsupportedRandomDomainError,
            UnsupportedRngVersionError,
            VirtualPrestigeTargetPolicyError,
            V2MaintenanceError,
            VirtualPlayerConfigError,
        ) as exc:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.PAUSED,
                "v2_profile_or_policy_invalid",
            ) from exc
        if revalidated.precondition_digest != plan.precondition_digest:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_precondition_changed",
            )
        if revalidated != plan:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_plan_changed",
            )

    arena_free_subsidy = bool(
        plan.policy_version == 2
        and plan.trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION
        and plan.arena_growth_objective is not None
    )
    upkeep_attrition_occurred = False
    if not arena_free_subsidy and not skip_resource_settlement:
        _apply_due_resource_production_settlement_locked(
            profile,
            manor,
            now=plan.planned_at,
            expected_production_deltas=plan.resource_production_deltas,
            expected_decision=plan.forced_settlement_decision,
            production_basis=production_basis,
            grain_template=(
                revalidation_grain_template if revalidation_grain_template is not None else _grain_template
            ),
            grain_template_resolved=(revalidation_grain_template is not None or _grain_template_resolved),
        )
        # 若资源结算期间触发护院欠费裁减导致兵力变化，绝不抛 BUSY 回滚已落库的裁兵与结算，
        # 而是优雅跳过本轮主动作提交 NO_ACTION，确保下一轮基于最新兵力与净产粮规划。
        if int(manor.grain or 0) <= 0 or int(manor.silver or 0) <= 0:
            post_settlement_troop_total = int(
                PlayerTroop.objects.filter(manor_id=manor.id).aggregate(total=Sum("count"))["total"] or 0
            )
            if post_settlement_troop_total != int(revalidation_strength.components.get("troop_total", 0)):
                upkeep_attrition_occurred = True
    salary_payment_failed = False
    salary_result: Mapping[str, Any] | None = None
    salary_failure_reason = ""
    if plan.policy_version != 2 and plan.salary_quote.unpaid_guest_ids and not arena_free_subsidy:
        try:
            salary_result = pay_all_salaries_locked(
                manor,
                for_date=plan.salary_quote.for_date,
                _quote=revalidated.salary_quote,
                _locked_guests=revalidation_guests,
            )
        except InsufficientResourceError:
            if plan.resource_planning_snapshot.current_salary_payable:
                raise _V2MaintenanceOutcomeError(
                    MaintenanceOutcome.BUSY,
                    "resource_snapshot_changed",
                )
            salary_payment_failed = True
            salary_failure_reason = "salary_shortfall"
        except (NoGuestsError, SalaryAlreadyPaidError) as exc:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.BUSY,
                "maintenance_salary_changed",
            ) from exc
        else:
            if (
                int(salary_result["paid_count"]) != len(plan.salary_quote.unpaid_guest_ids)
                or int(salary_result["total_amount"]) != plan.salary_quote.total_amount
            ):
                raise V2MaintenanceError("committed salaries differ from the frozen salary quote")

    preamble_cycle: BotMaintenanceCycle | None = None
    if (
        _run_ordinary_preamble
        and _scheduled_cycle_id is not None
        and plan.policy_version == 2
        and plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
        and not arena_free_subsidy
    ):
        preamble_cycle = locked_scheduled_cycle
        if preamble_cycle is None:
            raise V2MaintenanceError("ordinary cycle preamble requires a locked scheduled cycle")
        salary_preamble_changed = False
        if plan.resource_planning_snapshot.salary_enabled:
            salary_preamble_changed = _record_ordinary_salary_batch_locked(
                profile=profile,
                cycle=preamble_cycle,
                salary_quote=revalidated.salary_quote,
                guests=revalidation_guests,
                salary_result=salary_result,
                reason=salary_failure_reason
                or ("salary_already_paid" if not revalidated.salary_quote.unpaid_guest_ids else ""),
                now=plan.planned_at,
            )
        reserved_main_silver = (
            max(0, int(dict(plan.selected_candidate_assessment.resource_costs).get(ResourceType.SILVER, 0)))
            if (
                plan.selected_candidate_assessment is not None
                and plan.selected_candidate_assessment.allowed
                and not upkeep_attrition_occurred
            )
            else 0
        )
        healing_preamble_changed = _run_ordinary_guest_healing_sweep_locked(
            profile=profile,
            manor=manor,
            guests=revalidation_guests,
            resource_snapshot=revalidated.resource_planning_snapshot,
            cycle=preamble_cycle,
            now=plan.planned_at,
            reserved_silver=reserved_main_silver,
        )
        if salary_preamble_changed or healing_preamble_changed:
            preamble_cycle.save(
                update_fields=[
                    "salary_operation_id",
                    "healing_operation_id",
                    "last_reason",
                    "payload",
                    "updated_at",
                ]
            )

    # The legacy strength-budget column is deliberately drained on the next
    # profile commit.  It no longer participates in growth authorization.
    budget_entries_after = ()
    last_strength_increase_at_after = plan.last_strength_increase_at_before
    selected_assessment = plan.selected_candidate_assessment
    planning_rejection_reason = (
        ""
        if selected_assessment is None or selected_assessment.allowed
        else selected_assessment.primary_rejection_reason
    )
    outcome = MaintenanceOutcome.NO_ACTION
    inventory_grants: dict[str, int] = {}
    committed_buildings = revalidation_buildings
    action_kind = plan.action_kind if plan.intent is not None else ""
    reason = planning_rejection_reason or (
        "arena_action_unavailable"
        if plan.trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION
        else "no_eligible_candidate"
    )
    if upkeep_attrition_occurred and not planning_rejection_reason:
        reason = "upkeep_attrition_settled"
    if (
        plan.intent is not None
        and not upkeep_attrition_occurred
        and (
            not planning_rejection_reason
            and (
                plan.policy_version == 2
                or arena_free_subsidy
                or not salary_payment_failed
                or _salary_fallback_action_allowed(plan)
            )
        )
    ):
        if plan.action_kind == "guest_healing":
            outcome, action_kind, reason = _execute_guest_healing_action_locked(
                manor,
                plan,
                revalidation_strength=revalidation_strength,
            )
        else:
            decision = evaluate_controlled_action(
                policy=plan.growth_policy,
                intent=plan.intent,
                now=plan.planned_at,
                last_strength_increase_at=plan.last_strength_increase_at_before,
            )
            budget_entries_after = ()
            if not decision.allowed:
                reason = (
                    decision.reason.value
                    if decision.reason is not None
                    else MaintenanceNoActionReason.DOMAIN_CONSTRAINT.value
                )
            else:
                effective_grain_template = (
                    revalidation_grain_template if revalidation_grain_template is not None else _grain_template
                )
                effective_grain_resolved = revalidation_grain_template is not None or _grain_template_resolved
                initial_state = _ControlledActionExecutionState(
                    guests=revalidation_guests,
                    buildings=revalidation_buildings,
                    troop_total=int(revalidation_strength.components.get("troop_total", 0)),
                    guest_skill_keys=revalidation_guest_skill_keys,
                )
                try:
                    with transaction.atomic():
                        final_state = _dispatch_controlled_action_locked(
                            profile=profile,
                            manor=manor,
                            plan=plan,
                            locked_guest=locked_guest,
                            locked_scheduled_cycle=locked_scheduled_cycle,
                            arena_free_subsidy=arena_free_subsidy,
                            policy_release=_policy_release,
                            production_basis=production_basis,
                            grain_template=effective_grain_template,
                            grain_template_resolved=effective_grain_resolved,
                            revalidation_buildings=revalidation_buildings,
                            revalidation_technologies=revalidation_technologies,
                            revalidation_technology_levels=revalidation_technology_levels,
                            state=initial_state,
                        )
                        inventory_grants = final_state.inventory_grants or {}
                        final_strength = resolve_maintenance_hook(
                            "_build_locked_snapshot_strength", _build_locked_snapshot_strength
                        )(
                            manor=manor,
                            guests=final_state.guests,
                            buildings=final_state.buildings,
                            troop_total=final_state.troop_total,
                            guest_skill_keys_by_guest=final_state.guest_skill_keys,
                        )
                        if final_strength != plan.intent.strength_after:
                            action_label = _CONTROLLED_ACTION_LABELS[plan.action_kind or ""]
                            raise V2MaintenanceError(
                                f"committed {action_label} strength differs from its frozen intent"
                            )
                except (InsufficientResourceError, InsufficientStockError) as exc:
                    raise _V2MaintenanceOutcomeError(
                        MaintenanceOutcome.BUSY,
                        "resource_snapshot_changed",
                    ) from exc
                except _CONTROLLED_ACTION_DOMAIN_ERRORS as exc:
                    if plan.policy_version == 2 and plan.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
                        raise _V2MaintenanceCandidateRejected(
                            business_key=plan.intent.business_key,
                            reason="candidate_domain_constraint",
                        ) from exc
                    budget_entries_after = ()
                    reason = MaintenanceNoActionReason.DOMAIN_CONSTRAINT.value
                else:
                    outcome = MaintenanceOutcome.APPLIED
                    committed_buildings = final_state.buildings
                    action_kind = plan.action_kind
                    reason = ""
                    if (
                        plan.intent.target_prestige_band != plan.current_prestige_band
                        and final_strength.components["prestige"] != plan.strength_before.components["prestige"]
                    ):
                        profile_store.set_current_prestige_band(
                            profile,
                            prestige_band=plan.intent.target_prestige_band,
                        )
                    last_strength_increase_at_after = decision.last_strength_increase_at_after

    committed_next_growth_at = (
        plan.next_growth_at_after if outcome is MaintenanceOutcome.APPLIED else plan.next_growth_at_after_no_action
    )
    committed_shadow_cost: Mapping[str, Any] = {}
    if outcome is MaintenanceOutcome.APPLIED and inventory_grants:
        # Persist actual grants with the receipt; subsequent audit/retry code
        # must not infer successful writes from the planned batch.
        committed_shadow_cost = {f"inventory_granted:{key}": quantity for key, quantity in inventory_grants.items()}
    if arena_free_subsidy and outcome is MaintenanceOutcome.APPLIED:
        committed_shadow_cost = free_arena_shadow_cost()
    if arena_free_subsidy and plan.target_id is not None:
        committed_shadow_cost = {
            **committed_shadow_cost,
            "target_guest_id": int(plan.target_id),
        }
    if plan.action_kind == "troop_recruitment" and plan.troop_recruitment_quote is not None:
        # Keep the clipped batch quantity and its virtual resource costs in
        # the durable attempt receipt so simulation reports can verify the
        # 80-120 batch rule against the real committed action.  The receipt
        # contract intentionally accepts flat non-negative integer values.
        committed_shadow_cost = {
            **committed_shadow_cost,
            "troop_batch_quantity": int(plan.troop_recruitment_quote.quantity),
            "troop_batch_grain_cost": int(plan.troop_recruitment_quote.virtual_grain_cost),
            "troop_batch_silver_cost": int(plan.troop_recruitment_quote.virtual_silver_cost),
        }
    result = profile_store.commit_maintenance_cycle(
        profile,
        trigger_policy=plan.trigger_policy,
        expected_sequence=plan.expected_sequence,
        now=plan.planned_at,
        outcome=outcome,
        expected_strength_budget_entries=plan.strength_budget_entries_before,
        strength_budget_entries_after=budget_entries_after,
        expected_last_strength_increase_at=(plan.last_strength_increase_at_before),
        last_strength_increase_at_after=last_strength_increase_at_after,
        next_growth_at_after=committed_next_growth_at,
        action_kind=action_kind,
        reason=reason,
        shadow_cost=committed_shadow_cost,
        target_id=plan.target_id,
        scheduled_cycle_slot_due=plan.scheduled_cycle_slot_due,
        completed_building_level=max((int(building.level or 0) for building in committed_buildings), default=0),
    )

    def _log_committed_maintenance() -> None:
        logger.info(
            "Virtual player V2 maintenance committed: profile_id=%s outcome=%s action=%s reason=%s",
            plan.profile_id,
            result.outcome.value,
            result.action_kind,
            result.reason,
            extra={
                "event": "virtual_player_v2_maintenance_committed",
                "profile_id": plan.profile_id,
                "manor_id": plan.manor_id,
                "maintenance_sequence": result.sequence_after,
                "outcome": result.outcome.value,
                "action_kind": result.action_kind,
                "reason": result.reason,
                "trigger": result.trigger.value,
                "candidate_rejections": [
                    assessment.summary_payload() for assessment in plan.candidate_assessments if not assessment.allowed
                ][:8],
            },
        )

    transaction.on_commit(_log_committed_maintenance)
    return result
