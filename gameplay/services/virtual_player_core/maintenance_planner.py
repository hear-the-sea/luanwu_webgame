"""虚拟玩家 V2 单账号维护规划构建器。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from django.utils import timezone

from common.constants.virtual_players import VIRTUAL_TROOP_MAX_RECRUITMENTS_PER_CYCLE
from gameplay.constants import BUILDING_MAX_LEVELS, BuildingKeys
from gameplay.models import BotProfile, Building, ItemTemplate, Manor, PlayerTechnology, ResourceType
from gameplay.services.manor.core import BuildingUpgradeQuote
from gameplay.services.manor.troop_capacity import MANOR_TROOP_CAPACITY
from gameplay.services.recruitment.recruitment import TroopRecruitmentQuote
from gameplay.services.resources import load_resource_production_basis
from gameplay.services.runtime_configs import (
    CalibrationRoute,
    RuntimeRoutingError,
    RuntimeRoutingSnapshot,
    read_virtual_player_routing,
)
from gameplay.services.technology import TechnologyUpgradeQuote, get_troop_classes
from guests.models import GearTemplate, Guest, GuestStatus, Skill
from guests.utils.training_calculator import get_training_duration

from .archetype_pacing import ArchetypePacing, resolve_archetype_pacing
from .asset_policy import (
    VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS,
    filter_virtual_building_focuses,
    resolve_virtual_technology_focuses,
)
from .config import MaintenanceMode, VirtualPlayerConfigError, load_virtual_player_config, load_virtual_player_v2_config
from .contracts import (
    ArenaGrowthObjective,
    InvalidStrengthBudgetError,
    MaintenanceOutcome,
    MaintenanceScheduleDisposition,
    MaintenanceTrigger,
    MaintenanceTriggerPolicy,
    maintenance_trigger_policy,
    parse_strength_budget_entries,
)
from .economy import parse_forced_settlement_budget
from .maintenance_action_specs import (
    BuildingUpgradeActionSpec,
    EquipmentEquipActionSpec,
    GuestRecruitmentActionSpec,
    InventoryAcquisitionActionSpec,
    MaintenanceActionSpec,
    MaintenanceActionSpecError,
    SkillLearningActionSpec,
    TechnologyUpgradeActionSpec,
)
from .maintenance_arena_projection import ArenaSelectedPowerProjection, project_arena_candidate_selected_power
from .maintenance_candidate_assessment import CandidateAssessment, CandidateAssessmentError, select_candidate_assessment
from .maintenance_candidate_helpers import (
    _available_warehouse_items,
    _building_upgrade_quotes,
    _capacity_expansion_building_focuses,
    _equipped_gear_items,
    _growth_parameters_from_objective,
    _guest_healing_candidate,
    _guest_recruitment_candidate,
    _guest_skills_for_guests,
    _healable_guests,
    _inventory_templates_for_profile,
    _load_virtual_projection_pools,
    _next_v2_growth_at,
    _normalize_recruitment_rarity_cap,
    _technology_upgrade_quotes,
    _training_candidates,
    _troop_recruitment_candidates,
    _warehouse_grain_quantity_from_snapshot,
)
from .maintenance_candidate_stages import DeferredCandidateStage
from .maintenance_candidates import (
    MaintenanceCandidateError,
    build_equipment_equip_candidates,
    build_inventory_acquisition_candidates,
    build_skill_learning_candidates,
)
from .maintenance_models import (
    _ARENA_V2_ACTION_KINDS,
    _GUEST_RARITY_RANK,
    _ORDINARY_CYCLE_COVERAGE_KINDS,
    _SALARY_SAFE_ACTION_KINDS,
    V2_MAINTENANCE_ENGINE_VERSION,
    MaintenancePlan,
    V2MaintenanceError,
    _arena_action_is_allowed,
    _CandidateGenerationState,
    _DeferredCandidateGroup,
    _economic_recovery_building_focuses,
    _MaintenancePlanningSnapshot,
    _minimum_priority_action_kinds,
    _normalize_cycle_action_kind_counts,
    _normalize_cycle_coverage_debt,
    _normalize_ordinary_guest_count_target,
    _ordinary_cycle_coverage_kind,
    _preloaded_growth_control_snapshot,
    _prioritize_economic_recovery_candidates,
    _remaining_virtual_troop_grain_budget,
    _resource_aware_building_focuses,
    _troop_recruitment_cycle_count,
    _V2MaintenanceOutcomeError,
    _VirtualProjectionPools,
    resolve_maintenance_hook,
)
from .maintenance_preconditions import (
    _domain_availability_snapshot,
    _domain_retry_at,
    _maintenance_context,
    _maintenance_precondition_digest,
    _maintenance_reference_for_band,
    _normalize_optional_non_negative_int,
    _normalize_optional_positive_int,
    _resolve_maintenance_policy,
    _troop_counts_by_key,
)
from .maintenance_read_models import arena_growth_priority_guests as _arena_growth_priority_guests
from .maintenance_read_models import guest_arena_power as _guest_arena_power
from .maintenance_read_models import guest_skill_keys_by_guest_id as _guest_skill_keys_by_guest_id
from .maintenance_resources import VIRTUAL_PLAYER_SALARY_SCALE, ResourcePlanningError, build_resource_planning_snapshot
from .maintenance_rules import MaintenanceRuleError, evaluate_controlled_action
from .maintenance_scoring import candidate_efficiency_score
from .maintenance_upgrade_candidates import (
    MaintenanceUpgradeCandidateError,
    build_building_upgrade_candidates,
    build_technology_upgrade_candidates,
)
from .policy_registry import PolicyRegistryError
from .prestige_targets import VirtualPrestigeTargetPolicyError, virtual_juxianzhuang_level_for_prestige_band
from .projection import PRESTIGE_BANDS, DevelopmentIntent, ProjectionRuleError, ReferenceSelection
from .random_context import UnsupportedRandomDomainError, UnsupportedRngVersionError
from .recruitment import (
    load_virtual_recruitment_pool_silver_costs,
    resolve_virtual_recruitment_schedule_snapshot,
    virtual_recruitment_daily_silver_cost_for_snapshot,
)
from .reference_snapshots import ReferenceSnapshotError, load_manor_strength_summary
from .selectors import prestige_band_for_value, unresolved_external_reconciliation_profile_ids
from .stage_metrics import STAGE_PROFILE_PLAN_REVALIDATION, record_maintenance_stage
from .strategy import DevelopmentPlanError
from .troop_capacity import get_virtual_troop_remaining_space, virtual_troop_capacity_for_prestige_band
from .virtual_candidate_pools import (
    VIRTUAL_TROOP_BATCH_MAX_QUANTITY,
    VIRTUAL_TROOP_BATCH_MIN_QUANTITY,
    VirtualCandidatePoolError,
    build_virtual_equipment_candidates,
    build_virtual_inventory_batch_candidate,
    build_virtual_skill_learning_candidates,
    build_virtual_troop_candidates,
)

_ALL_CANDIDATE_STAGE_NAMES: tuple[str, ...] = (
    "training",
    "skill",
    "equipment",
    "building",
    "technology",
    "inventory",
    "troop",
)
_QUALITY_STAGE_ORDER: tuple[str, ...] = (
    "training",
    "building",
    "technology",
    "equipment",
    "skill",
    "troop",
    "inventory",
)
_CANDIDATE_STAGE_COVERAGE_KINDS: dict[str, tuple[str, ...]] = {
    "training": ("guest",),
    "skill": (SkillLearningActionSpec.action_kind,),
    "equipment": (EquipmentEquipActionSpec.action_kind,),
    "building": (BuildingUpgradeActionSpec.action_kind,),
    "technology": (TechnologyUpgradeActionSpec.action_kind,),
    "inventory": (InventoryAcquisitionActionSpec.action_kind,),
    "troop": (),
}
_STAGE_BY_COVERAGE_KIND: dict[str, tuple[str, ...]] = {
    BuildingUpgradeActionSpec.action_kind: ("building",),
    TechnologyUpgradeActionSpec.action_kind: ("technology",),
    "guest": ("training",),
    EquipmentEquipActionSpec.action_kind: ("equipment",),
    SkillLearningActionSpec.action_kind: ("skill",),
    InventoryAcquisitionActionSpec.action_kind: ("inventory",),
}
_RESOURCE_BARRIER_REASONS = frozenset({"insufficient_resource", "salary_runway_protected"})
_RETRYABLE_REASONS = frozenset(
    {
        "insufficient_resource",
        "salary_runway_protected",
        "archetype_parallel_training_cap",
        "archetype_budget_silver",
        "archetype_budget_grain",
    }
)


def _merge_action_specs(
    target: dict[str, MaintenanceActionSpec],
    incoming: Mapping[str, MaintenanceActionSpec],
    *,
    stage_name: str,
) -> None:
    duplicate_keys = set(target).intersection(incoming)
    if duplicate_keys:
        raise V2MaintenanceError(
            f"candidate stage {stage_name} produced duplicate action specs: " + ", ".join(sorted(duplicate_keys))
        )
    target.update(incoming)


class _V2MaintenancePlanner:
    """Single-use stateful planner decomposing V2 maintenance plan construction into explicit phases."""

    def __init__(
        self,
        *,
        profile: BotProfile,
        manor: Manor,
        routing: RuntimeRoutingSnapshot,
        trigger_policy: MaintenanceTriggerPolicy,
        planned_at: datetime,
        minimum_guest_count: int | None,
        minimum_guest_level: int | None,
        guest_rarity_cap: str | None,
        max_guest_level_step: int | None,
        arena_growth_objective: ArenaGrowthObjective | None,
        arena_excluded_training_guest_ids: tuple[int, ...] = (),
        cycle_covered_action_kinds: tuple[str, ...] = (),
        cycle_action_kind_counts: tuple[tuple[str, int], ...] = (),
        cycle_action_attempt_counts: tuple[tuple[str, int], ...] = (),
        cycle_coverage_debt: tuple[tuple[str, int], ...] = (),
        cycle_pacing: ArchetypePacing | None = None,
        cycle_guest_count_target: int | None = None,
        cycle_guest_count_target_frozen: bool = False,
        candidate_exclusions: tuple[str, ...] = (),
        candidate_pool_cooldown_kinds: tuple[str, ...] = (),
        scheduled_cycle_slot_due: bool = False,
        planning_snapshot: _MaintenancePlanningSnapshot | None = None,
        frozen_control_snapshot_digest: str | None = None,
    ) -> None:
        self.profile = profile
        self.manor = manor
        self.routing = routing
        self.trigger_policy = trigger_policy
        self.planned_at = planned_at
        self.minimum_guest_count = minimum_guest_count
        self.minimum_guest_level = minimum_guest_level
        self.guest_rarity_cap = guest_rarity_cap
        self.max_guest_level_step = max_guest_level_step
        self.arena_growth_objective = arena_growth_objective
        self.arena_excluded_training_guest_ids = arena_excluded_training_guest_ids
        self.excluded_training_guest_ids = frozenset(int(value) for value in arena_excluded_training_guest_ids)
        self.cycle_covered_action_kinds = cycle_covered_action_kinds
        self.cycle_action_kind_counts = cycle_action_kind_counts
        self.cycle_action_attempt_counts = cycle_action_attempt_counts
        self.cycle_coverage_debt = cycle_coverage_debt
        self.cycle_pacing = cycle_pacing
        self.cycle_guest_count_target = cycle_guest_count_target
        self.cycle_guest_count_target_frozen = cycle_guest_count_target_frozen
        self.candidate_exclusions = candidate_exclusions
        self.candidate_pool_cooldown_kinds = candidate_pool_cooldown_kinds
        self.scheduled_cycle_slot_due = scheduled_cycle_slot_due
        self.planning_snapshot = planning_snapshot
        self.frozen_control_snapshot_digest = frozen_control_snapshot_digest

        # Populated progressively across planning phases.
        self.profile_due = False
        self.ordinary_guest_count_target: int | None = None
        self.context: Any = None
        self.development_plan: Any = None
        self.growth_policy: Any = None
        self.reference_snapshot_version: Any = None
        self.reference_selection: Any = None
        self.calibration_route: CalibrationRoute | None = None
        self.control_snapshot_digest: str = ""
        self.v2_config: Any = None
        self.resolved_policy_release: Any = None
        self.virtual_asset_policy = False
        self.virtual_troop_capacity: int | None = None
        self.virtual_juxianzhuang_target: int | None = None
        self.maintenance_config: dict[str, Any] = {}
        self.v2_policy_config: Any = None
        self.archetype_pacing: ArchetypePacing | None = None

        self.virtual_skill_books: tuple[ItemTemplate, ...] = ()
        self.virtual_skills: tuple[Skill, ...] = ()
        self.virtual_gear_templates: tuple[GearTemplate, ...] = ()
        self.virtual_inventory_templates: tuple[ItemTemplate, ...] = ()
        self.rare_inventory_quantity_today = 0
        self.guests: tuple[Guest, ...] = ()
        self.guest_skills: tuple[Any, ...] = ()
        self.guest_skill_keys_by_guest: dict[int, tuple[str, ...]] = {}
        self.strength_before: Any = None
        self.gear_items: tuple[Any, ...] = ()
        self.buildings: tuple[Building, ...] = ()
        self.technologies: tuple[PlayerTechnology, ...] = ()
        self.technology_levels: dict[str, int] = {}
        self.technology_by_key: dict[str, PlayerTechnology] = {}
        self.production_basis: Any = None
        self.paid_guest_ids: set[int] | None = None
        self.warehouse_items: tuple[Any, ...] = ()
        self.medicine_items: tuple[Any, ...] = ()
        self.skills: Any = None
        self.inventory_templates: tuple[Any, ...] = ()
        self.recruitment_pool_silver_costs: tuple[Any, ...] = ()
        self.effective_growth_stage = 1
        self.domain_availability: Any = None
        self.budget_entries: tuple[Any, ...] = ()
        self.resource_planning_snapshot: Any = None
        self.forced_settlement_decision: Any = None
        self.resource_production_deltas: Any = None
        self.salary_quote: Any = None
        self.salary_shortfall = False
        self.arena_acceleration = False
        self.current_juxian_level = 0
        self.prestige_building_priority_required = False

        self.healing_intent: DevelopmentIntent | None = None
        self.healing_guest: Guest | None = None
        self.medicine_quote: Any = None
        self.arena_replenishment = False
        self.guest_recruitment_intent: DevelopmentIntent | None = None
        self.guest_recruitment_spec: MaintenanceActionSpec | None = None
        self.recruited_guest_powers: tuple[int, ...] = ()
        self.quantity_target_pending = False
        self.arena_roster_recruitment_pending = False
        self.quantity_phase = False
        self.resolved_technology_focuses: tuple[str, ...] = ()
        self.technology_candidate_rejections: dict[str, str] = {}
        self.troop_candidate_rejections: dict[str, str] = {}
        self.technology_capacity_required = False
        self.growth_guests: tuple[Guest, ...] = ()
        self.net_grain_rate_per_hour = 0.0
        self.economic_recovery_mode = False
        self.economic_recovery_focuses: tuple[str, ...] = ()
        self.resolved_recovery_focuses: set[str] = set()
        self.ordinary_capacity_expansion_required = False
        self.ordinary_capacity_focus_set: frozenset[str] = frozenset()
        self.arena_capacity_expansion_required = False
        self.resolved_building_focuses: tuple[str, ...] = ()
        self.troop_counts: tuple[tuple[str, int], ...] = ()
        self.projection_config: dict[str, Any] = {}

        self.virtual_pool_stage: DeferredCandidateStage[_VirtualProjectionPools] | None = None
        self.candidate_state = _CandidateGenerationState()
        self.typed_action_specs: dict[str, MaintenanceActionSpec] = {}
        self.building_quote_by_id: dict[int, BuildingUpgradeQuote] = {}
        self.candidate_stages: dict[str, DeferredCandidateStage[Any]] = {}
        self.candidate_generation_coverage_kinds: set[str] = set()
        self.lazy_scheduled_v2 = False

        self.quality_bias: Mapping[str, Any] = {}
        self.covered: set[str] = set()
        self.minimum_priority_kinds: tuple[str, ...] = ()
        self.healing_candidates: tuple[DevelopmentIntent, ...] = ()
        self.recruitment_candidates: tuple[DevelopmentIntent, ...] = ()
        self.ordinary_capacity_candidates: tuple[DevelopmentIntent, ...] = ()
        self.prestige_building_priority_candidates: tuple[DevelopmentIntent, ...] = ()
        self.economic_recovery_candidates: tuple[DevelopmentIntent, ...] = ()
        self.scheduled_quality_candidates: tuple[DevelopmentIntent, ...] = ()
        self.scheduled_quality_groups: tuple[tuple[DevelopmentIntent, ...], ...] = ()
        self.all_generated_candidates: tuple[DevelopmentIntent, ...] = ()
        self.candidate_groups: tuple[tuple[DevelopmentIntent, ...], ...] = ()
        self.resource_barrier_group_indexes: frozenset[int] = frozenset()
        self.resource_recovery_group_indexes: frozenset[int] = frozenset()
        self.ordinary_pacing: ArchetypePacing | None = None
        self.active_training_count = 0

        self.target_context_by_band: dict[str, tuple[ReferenceSelection, CalibrationRoute | None]] = {}
        self.target_context_by_business_key: dict[str, tuple[ReferenceSelection | None, CalibrationRoute | None]] = {}
        self.eligible_arena_guest_powers: tuple[tuple[int, int], ...] = ()
        self.next_recruited_guest_id = 1
        self.guest_by_id: dict[int, Guest] = {}
        self.eligible_arena_power_by_guest_id: dict[int, int] = {}
        self.arena_selected_power_cache: dict[tuple[tuple[int, int], ...], tuple[int, bool]] = {}
        self.candidate_assessments: list[CandidateAssessment] = []

    def build(self) -> MaintenancePlan:
        self._validate_inputs_and_resolve_policy()
        self._load_snapshot_and_resources()
        self._prepare_roster_and_focuses()
        self._init_candidate_stages()
        self._prepare_eager_candidate_groups()
        self._prepare_arena_power_projection_state()
        candidates: Iterable[DevelopmentIntent] = (
            self._iter_deferred_candidates()
            if self.lazy_scheduled_v2
            else (
                self.all_generated_candidates
                if self.arena_acceleration
                else (self.healing_candidates or self.all_generated_candidates)
            )
        )
        self._assess_candidates(candidates)
        return self._assemble_plan()

    def _resolve_target_prestige_band(self, prestige_value: int) -> str | None:
        if self.v2_policy_config is not None:
            return self.v2_policy_config.band_for_prestige(int(prestige_value)).name
        return prestige_band_for_value(int(prestige_value), self.maintenance_config)

    # ------------------------------------------------------------------
    # Phase 1: Validation and policy resolution
    # ------------------------------------------------------------------

    def _validate_inputs_and_resolve_policy(self) -> None:
        if self.routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.PAUSED,
                f"maintenance_mode_{self.routing.maintenance_mode.value}",
            )
        if not self.routing.persisted or self.routing.revision is None:
            raise _V2MaintenanceOutcomeError(MaintenanceOutcome.PAUSED, "routing_not_persisted")
        if self.profile.engine_version != V2_MAINTENANCE_ENGINE_VERSION:
            raise _V2MaintenanceOutcomeError(MaintenanceOutcome.INELIGIBLE, "profile_engine_ineligible")
        if self.profile.state not in {BotProfile.State.ACTIVE, BotProfile.State.SLOWING}:
            raise _V2MaintenanceOutcomeError(MaintenanceOutcome.INELIGIBLE, "profile_state_ineligible")
        self.profile_due = self.trigger_policy.is_due(
            next_growth_at=self.profile.next_growth_at,
            now=self.planned_at,
        )
        if (
            self.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION
            and not self.profile_due
            and not self.scheduled_cycle_slot_due
        ):
            raise _V2MaintenanceOutcomeError(MaintenanceOutcome.INELIGIBLE, "profile_not_due")
        if self.profile.manor_id != self.manor.id:
            raise V2MaintenanceError("profile Manor changed during maintenance planning")
        if self.planning_snapshot is not None and (
            int(self.planning_snapshot.profile.id) != int(self.profile.id)
            or int(self.planning_snapshot.profile.manor_id) != int(self.manor.id)
        ):
            raise V2MaintenanceError("maintenance planning snapshot identity changed")

        growth_control_snapshot, growth_control_snapshot_preloaded = _preloaded_growth_control_snapshot(
            self.planning_snapshot,
            region=str(self.manor.region),
            prestige_band=str(self.profile.current_prestige_band),
        )
        self.cycle_covered_action_kinds = tuple(
            dict.fromkeys(str(value).strip() for value in self.cycle_covered_action_kinds if str(value).strip())
        )
        self.cycle_action_kind_counts = _normalize_cycle_action_kind_counts(self.cycle_action_kind_counts)
        self.cycle_action_attempt_counts = _normalize_cycle_action_kind_counts(self.cycle_action_attempt_counts)
        self.cycle_coverage_debt = _normalize_cycle_coverage_debt(self.cycle_coverage_debt)
        if type(self.cycle_guest_count_target_frozen) is not bool:
            raise V2MaintenanceError("cycle_guest_count_target_frozen must be a boolean")
        if self.cycle_guest_count_target_frozen and self.trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED:
            raise V2MaintenanceError("frozen ordinary guest count target requires scheduled maintenance")
        self.ordinary_guest_count_target = (
            _normalize_ordinary_guest_count_target(self.cycle_guest_count_target)
            if self.cycle_guest_count_target_frozen
            else (
                _normalize_ordinary_guest_count_target(int(getattr(self.profile, "guest_count_target", 0) or 0))
                if self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED and int(self.profile.policy_version) == 2
                else None
            )
        )
        if self.cycle_pacing is not None and not isinstance(self.cycle_pacing, ArchetypePacing):
            raise V2MaintenanceError("cycle_pacing must be an ArchetypePacing or None")
        self.candidate_exclusions = tuple(
            dict.fromkeys(str(value).strip() for value in self.candidate_exclusions if str(value).strip())
        )
        cooldown_set = {str(value).strip() for value in self.candidate_pool_cooldown_kinds if str(value).strip()}
        self.candidate_pool_cooldown_kinds = tuple(
            kind for kind in _ORDINARY_CYCLE_COVERAGE_KINDS if kind in cooldown_set
        )

        planning_strength = None if self.planning_snapshot is None else self.planning_snapshot.strength
        self.context = _maintenance_context(self.profile)
        (
            self.development_plan,
            self.growth_policy,
            self.reference_snapshot_version,
            self.reference_selection,
            self.calibration_route,
            self.control_snapshot_digest,
            self.v2_config,
            self.resolved_policy_release,
        ) = _resolve_maintenance_policy(
            profile=self.profile,
            manor=self.manor,
            routing=self.routing,
            context=self.context,
            now=self.planned_at,
            policy_release=(None if self.planning_snapshot is None else self.planning_snapshot.policy_release),
            manor_strength=planning_strength,
            expected_control_digest=self.frozen_control_snapshot_digest,
            growth_control_snapshot=growth_control_snapshot,
            growth_control_snapshot_preloaded=growth_control_snapshot_preloaded,
        )
        if self.trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION and not self.trigger_policy.is_due(
            next_growth_at=self.profile.next_growth_at,
            now=self.planned_at,
            arena_bypass_due=self.growth_policy.arena_acceleration_bypass.due,
        ):
            raise _V2MaintenanceOutcomeError(MaintenanceOutcome.INELIGIBLE, "profile_not_due")

        self.virtual_asset_policy = int(self.profile.policy_version) == 2
        self.virtual_troop_capacity = (
            virtual_troop_capacity_for_prestige_band(
                policy_payload=self.resolved_policy_release.payload,
                prestige_band=str(self.profile.current_prestige_band),
            )
            if self.virtual_asset_policy
            else None
        )
        self.virtual_juxianzhuang_target = (
            virtual_juxianzhuang_level_for_prestige_band(
                policy_payload=self.resolved_policy_release.payload,
                prestige_band=str(self.profile.current_prestige_band),
            )
            if self.virtual_asset_policy
            else None
        )
        self.maintenance_config = load_virtual_player_config()
        self.v2_policy_config = load_virtual_player_v2_config()
        if self.cycle_pacing is not None and not (
            self.virtual_asset_policy and self.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION
        ):
            raise V2MaintenanceError("cycle pacing is only valid for ordinary policy-2 maintenance")
        self.archetype_pacing = (
            self.cycle_pacing
            if self.cycle_pacing is not None
            else (
                resolve_archetype_pacing(self.maintenance_config, str(self.profile.archetype))
                if self.virtual_asset_policy
                else None
            )
        )

    # ------------------------------------------------------------------
    # Phase 2: Snapshot & resource planning
    # ------------------------------------------------------------------

    def _load_snapshot_and_resources(self) -> None:
        if self.planning_snapshot is None:
            self.guests = tuple(Guest.objects.filter(manor_id=self.manor.id).select_related("template").order_by("id"))
            self.guest_skills = _guest_skills_for_guests(self.guests)
            self.guest_skill_keys_by_guest = _guest_skill_keys_by_guest_id(self.guest_skills)
            self.strength_before = resolve_maintenance_hook("load_manor_strength_summary", load_manor_strength_summary)(
                manor_id=self.manor.id,
                guests=self.guests,
                guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
            )
            self.gear_items = _equipped_gear_items(
                int(self.manor.id),
                guest_ids=tuple(int(guest.id) for guest in self.guests),
            )
            self.buildings = tuple(
                Building.objects.filter(manor_id=self.manor.id)
                .select_related("building_type")
                .order_by("building_type__key", "id")
            )
            self.technologies = tuple(
                PlayerTechnology.objects.filter(manor_id=self.manor.id).order_by("tech_key", "id")
            )
            self.technology_levels = {
                str(technology.tech_key): int(technology.level) for technology in self.technologies
            }
            self.production_basis = load_resource_production_basis(
                self.manor,
                retainer_count=(0 if self.virtual_asset_policy else None),
            )
            self.paid_guest_ids = None
            self.warehouse_items = _available_warehouse_items(int(self.manor.id))
            self.medicine_items = (
                tuple(
                    item
                    for item in self.warehouse_items
                    if item.template.effect_type == ItemTemplate.EffectType.MEDICINE
                )
                if _healable_guests(self.guests)
                else ()
            )
            self.skills = None
            self.inventory_templates = _inventory_templates_for_profile(self.profile)
        else:
            snap = self.planning_snapshot
            self.guests = snap.guests
            self.buildings = snap.buildings
            self.technologies = snap.technologies
            self.technology_levels = {
                str(technology.tech_key): int(technology.level) for technology in self.technologies
            }
            self.gear_items = snap.gear_items
            self.strength_before = snap.strength
            self.production_basis = snap.production_basis
            self.paid_guest_ids = set(snap.paid_guest_ids)
            self.medicine_items = snap.medicine_items
            self.guest_skills = snap.guest_skills
            self.guest_skill_keys_by_guest = _guest_skill_keys_by_guest_id(self.guest_skills)
            self.skills = snap.skills
            self.warehouse_items = snap.warehouse_items
            self.inventory_templates = snap.inventory_templates
            self.virtual_skill_books = snap.virtual_skill_books
            self.virtual_skills = snap.virtual_skills
            self.virtual_gear_templates = snap.virtual_gear_templates
            self.virtual_inventory_templates = snap.virtual_inventory_templates
            self.rare_inventory_quantity_today = snap.rare_inventory_quantity_today
            self.recruitment_pool_silver_costs = snap.recruitment_pool_silver_costs

        self.technology_by_key = {str(technology.tech_key): technology for technology in self.technologies}
        # Use completed levels immediately, even before an old profile has had
        # its persisted stage repaired by the next maintenance commit.
        self.effective_growth_stage = max(1, max((int(building.level or 0) for building in self.buildings), default=1))
        self.domain_availability = _domain_availability_snapshot(
            buildings=self.buildings,
            technologies=self.technologies,
            guests=self.guests,
        )
        self.budget_entries = parse_strength_budget_entries(
            self.profile.strength_budget_entries,
            now=self.planned_at,
        )
        recruitment_schedule_snapshot = None
        if self.virtual_asset_policy and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
            if self.archetype_pacing is None:
                raise V2MaintenanceError("ordinary policy-2 maintenance is missing recruitment pacing")
            recruitment_schedule_snapshot = resolve_virtual_recruitment_schedule_snapshot(
                profile=self.profile,
                quota_date=timezone.localdate(self.planned_at),
                prestige=max(0, int(self.manor.prestige or 0)),
                pacing=self.archetype_pacing,
            )
        if self.planning_snapshot is None:
            self.recruitment_pool_silver_costs = (
                load_virtual_recruitment_pool_silver_costs()
                if self.virtual_asset_policy and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
                else ()
            )
        recurring_recruitment_silver = (
            virtual_recruitment_daily_silver_cost_for_snapshot(
                snapshot=recruitment_schedule_snapshot,
                pool_silver_costs=self.recruitment_pool_silver_costs,
            )
            if recruitment_schedule_snapshot is not None
            else 0
        )
        self.resource_planning_snapshot, self.forced_settlement_decision = build_resource_planning_snapshot(
            manor=self.manor,
            guests=self.guests,
            paid_guest_ids=self.paid_guest_ids,
            planned_at=self.planned_at,
            production_basis=self.production_basis,
            forced_settlement_budget=parse_forced_settlement_budget(
                self.profile.forced_settlement_daily_budget,
            ),
            current_grain=_warehouse_grain_quantity_from_snapshot(
                self.manor,
                self.warehouse_items,
            ),
            protect_salary_runway=not self.virtual_asset_policy,
            recurring_silver_outflow_daily=recurring_recruitment_silver,
            salary_scale=(VIRTUAL_PLAYER_SALARY_SCALE if self.virtual_asset_policy else (1, 1)),
            salary_enabled=not self.virtual_asset_policy,
        )
        self.resource_production_deltas = self.resource_planning_snapshot.production_deltas
        self.salary_quote = self.resource_planning_snapshot.current_salary_quote
        self.salary_shortfall = self.resource_planning_snapshot.salary_shortfall
        self.arena_acceleration = self.trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION
        self.current_juxian_level = max(
            (
                int(building.level or 0)
                for building in self.buildings
                if str(building.building_type.key) == BuildingKeys.JUXIAN_ZHUANG
            ),
            default=0,
        )
        self.prestige_building_priority_required = bool(
            self.virtual_asset_policy
            and not self.arena_acceleration
            and self.virtual_juxianzhuang_target is not None
            and self.current_juxian_level < int(self.virtual_juxianzhuang_target)
        )

    # ------------------------------------------------------------------
    # Phase 3: Roster readiness, economic recovery & focuses
    # ------------------------------------------------------------------

    def _prepare_roster_and_focuses(self) -> None:
        self.healing_intent, self.healing_guest, self.medicine_quote = resolve_maintenance_hook(
            "_guest_healing_candidate", _guest_healing_candidate
        )(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            context=self.context,
            guests=self.guests,
            medicine_items=self.medicine_items,
            guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
        )
        # Arena acceleration without a durable reserve objective must not receive
        # the replenishment-only instant/free rules.
        self.arena_replenishment = bool(
            self.arena_acceleration and self.virtual_asset_policy and self.arena_growth_objective is not None
        )
        arena_below_power_floor_initial = bool(
            self.arena_replenishment
            and self.arena_growth_objective is not None
            and int(self.arena_growth_objective.selected_power_before)
            < int(self.arena_growth_objective.selected_power_lower_bound)
        )
        arena_quality_roster_upgrade_target: int | None = None
        arena_quality_roster_upgrade_pending = False
        if (
            arena_below_power_floor_initial
            and self.minimum_guest_count is not None
            and self.guest_rarity_cap is not None
            and self.guest_rarity_cap in _GUEST_RARITY_RANK
        ):
            effective_cap_rank = min(_GUEST_RARITY_RANK[self.guest_rarity_cap], _GUEST_RARITY_RANK["purple"])
            if effective_cap_rank > _GUEST_RARITY_RANK["gray"]:
                # 上限 5 名高阶主力，与满级 5 级结义林防俘容量精确对齐，既保高段位竞技场战力又防地图刷将。
                arena_quality_roster_upgrade_target = min(int(self.minimum_guest_count), 5)
                qualified_core_count = sum(
                    1 for guest in self.guests if _GUEST_RARITY_RANK.get(str(guest.rarity), -1) >= effective_cap_rank
                )
                arena_quality_roster_upgrade_pending = qualified_core_count < arena_quality_roster_upgrade_target

        (
            self.guest_recruitment_intent,
            self.guest_recruitment_spec,
            self.recruited_guest_powers,
        ) = _guest_recruitment_candidate(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            context=self.context,
            development_plan=self.development_plan,
            minimum_guest_count=self.minimum_guest_count,
            recruitment_rarity_cap=self.guest_rarity_cap,
            guests=self.guests,
            max_quantity=(1 if int(self.profile.policy_version) == 2 and self.arena_acceleration else None),
            allow_instant_recruitment=self.arena_acceleration,
            prefer_cap_rarity=self.arena_replenishment,
            target_high_rarity_count=(
                arena_quality_roster_upgrade_target if arena_quality_roster_upgrade_pending else None
            ),
        )
        self.quantity_target_pending = self.minimum_guest_count is not None and len(self.guests) < int(
            self.minimum_guest_count
        )
        self.arena_roster_recruitment_pending = self.quantity_target_pending or (
            arena_quality_roster_upgrade_pending and self.guest_recruitment_intent is not None
        )
        self.quantity_phase = self.quantity_target_pending and self.guest_recruitment_intent is not None

        # Policy v2 treats healing as an independent roster sweep.  It must never
        # occupy a scheduled or arena action slot.
        if self.virtual_asset_policy and (
            self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED or self.arena_acceleration
        ):
            self.healing_intent = None
            self.healing_guest = None
            self.medicine_quote = None

        configured_technology_focuses = tuple(
            dict.fromkeys(
                (
                    *(self.archetype_pacing.technology_targets if self.archetype_pacing is not None else ()),
                    *self.development_plan.technology_focuses,
                )
            )
        )
        self.resolved_technology_focuses = (
            resolve_virtual_technology_focuses(
                configured_technology_focuses,
                troop_classes=(troop_class for troop_class, _ratio in self.development_plan.troop_mix),
            )
            if self.virtual_asset_policy
            else configured_technology_focuses
        )
        technology_budget_quotes = (
            resolve_maintenance_hook("_technology_upgrade_quotes", _technology_upgrade_quotes)(
                manor=self.manor,
                development_plan=self.development_plan,
                technologies=self.technologies,
                technology_focuses=self.resolved_technology_focuses,
                rejection_reasons=self.technology_candidate_rejections,
            )
            if self.virtual_asset_policy and not self.arena_acceleration
            else ()
        )
        self.technology_capacity_required = bool(
            technology_budget_quotes
            and int(technology_budget_quotes[0].silver_cost) > int(self.manor.silver_capacity or 0)
        )
        self.growth_guests = (
            _arena_growth_priority_guests(
                tuple(guest for guest in self.guests if guest.status == GuestStatus.IDLE),
                self.arena_growth_objective,
                guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
            )
            if self.arena_acceleration
            else self.guests
        )
        self.net_grain_rate_per_hour = float(
            dict(self.resource_planning_snapshot.production_rates).get(ResourceType.GRAIN, 0.0)
        )
        grain_recovery_required = bool(
            self.net_grain_rate_per_hour < 0.0
            and self.resource_planning_snapshot.grain_forecast_24h
            <= max(0, int(abs(self.net_grain_rate_per_hour) * 12))
        )
        self.economic_recovery_mode = bool(
            self.virtual_asset_policy
            and not self.arena_acceleration
            and (
                self.resource_planning_snapshot.silver_liquidity_state in {"critical", "tight"}
                or self.technology_capacity_required
                or grain_recovery_required
            )
        )
        self.economic_recovery_focuses = (
            _economic_recovery_building_focuses(
                manor=self.manor,
                resource_snapshot=self.resource_planning_snapshot,
                technology_capacity_required=self.technology_capacity_required,
            )
            if self.economic_recovery_mode
            else ()
        )
        # A liquidity recovery action is a production action, not a second hard
        # budget.  It may bypass growth cadence, but it still must pass the real
        # resource quote and lock-time revalidation.
        self.resolved_recovery_focuses = (
            set(self.economic_recovery_focuses)
            if self.virtual_asset_policy and not self.arena_acceleration and self.economic_recovery_mode
            else set()
        )
        max_juxian_level = BUILDING_MAX_LEVELS.get(BuildingKeys.JUXIAN_ZHUANG)
        juxian_can_expand = max_juxian_level is None or self.current_juxian_level < int(max_juxian_level)
        arena_capacity_blocked = bool(
            self.arena_replenishment
            and int(self.manor.guest_capacity) <= len(self.guests)
            and (self.quantity_target_pending or (arena_quality_roster_upgrade_pending and juxian_can_expand))
        )
        self.ordinary_capacity_expansion_required = bool(
            self.virtual_asset_policy
            and not self.arena_acceleration
            and self.ordinary_guest_count_target is not None
            and int(self.manor.guest_capacity) < int(self.ordinary_guest_count_target)
        )
        ordinary_capacity_focuses: tuple[str, ...] = (
            _capacity_expansion_building_focuses(
                manor=self.manor,
                development_plan=self.development_plan,
                buildings=self.buildings,
                technology_levels=self.technology_levels,
            )
            if self.ordinary_capacity_expansion_required
            else ()
        )
        self.ordinary_capacity_focus_set = frozenset(ordinary_capacity_focuses)
        self.arena_capacity_expansion_required = arena_capacity_blocked
        arena_building_focuses: tuple[str, ...] | None = (
            (BuildingKeys.JUXIAN_ZHUANG,) if arena_capacity_blocked else (() if self.arena_replenishment else None)
        )
        resolved_building_focuses = (
            arena_building_focuses
            if arena_building_focuses is not None
            else tuple(
                dict.fromkeys(
                    (
                        *ordinary_capacity_focuses,
                        *_resource_aware_building_focuses(
                            manor=self.manor,
                            resource_snapshot=self.resource_planning_snapshot,
                            focuses=(
                                *self.economic_recovery_focuses,
                                *(self.archetype_pacing.building_targets if self.archetype_pacing is not None else ()),
                                *self.development_plan.building_focuses,
                            ),
                            technology_capacity_required=self.technology_capacity_required,
                        ),
                    )
                )
            )
        )
        if self.virtual_asset_policy:
            resolved_building_focuses = filter_virtual_building_focuses(resolved_building_focuses)
            if not resolved_building_focuses and arena_building_focuses is None:
                resolved_building_focuses = ("tax_office",)
            if self.prestige_building_priority_required and arena_building_focuses is None:
                # The published V2 starter snapshot defines the minimum 聚贤庄
                # level for the current prestige band.  Put it first in the
                # building focus list; the candidate group below makes it a real
                # priority while retaining other buildings as fallback work when
                # the prerequisite is locked or unaffordable.
                resolved_building_focuses = (
                    BuildingKeys.JUXIAN_ZHUANG,
                    *(key for key in resolved_building_focuses if key != BuildingKeys.JUXIAN_ZHUANG),
                )
        self.resolved_building_focuses = resolved_building_focuses
        self.troop_counts = (
            ()
            if self.virtual_asset_policy
            else (
                self.planning_snapshot.troop_counts
                if self.planning_snapshot is not None
                else (() if int(self.manor.retainer_count or 0) <= 0 else _troop_counts_by_key(int(self.manor.id)))
            )
        )
        self.projection_config = self.maintenance_config.get("projection") or {}

    # ------------------------------------------------------------------
    # Phase 4: Deferred / eager candidate stages
    # ------------------------------------------------------------------

    def _ensure_virtual_projection_pools(self) -> None:
        if self.virtual_pool_stage is None:
            return
        pools = self.virtual_pool_stage.materialize()
        self.virtual_skill_books = pools.skill_books
        self.virtual_skills = pools.skills
        self.virtual_gear_templates = pools.gear_templates
        self.virtual_inventory_templates = pools.inventory_templates
        self.rare_inventory_quantity_today = pools.rare_inventory_quantity_today

    def _build_training_stage(
        self,
    ) -> tuple[tuple[DevelopmentIntent, ...], dict[str, tuple[Guest, int, int, tuple[tuple[str, int], ...]]]]:
        arena_below_power_floor = bool(
            self.arena_replenishment
            and self.arena_growth_objective is not None
            and int(self.arena_growth_objective.selected_power_before)
            < int(self.arena_growth_objective.selected_power_lower_bound)
        )
        arena_max_power_gain = (
            max(
                0,
                int(self.arena_growth_objective.selected_power_upper_bound)
                - int(self.arena_growth_objective.selected_power_before),
            )
            if arena_below_power_floor and self.arena_growth_objective is not None
            else None
        )
        return resolve_maintenance_hook("_training_candidates", _training_candidates)(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            context=self.context,
            development_plan=self.development_plan,
            minimum_guest_count=(self.minimum_guest_count if self.quantity_phase else None),
            minimum_guest_level=self.minimum_guest_level,
            max_guest_level_step=self.max_guest_level_step,
            guests=tuple(
                guest for guest in self.growth_guests if int(guest.id) not in self.excluded_training_guest_ids
            ),
            defer_completion=(self.virtual_asset_policy and not self.arena_replenishment),
            free_subsidy=self.arena_replenishment,
            allow_exceed_minimum_level=arena_below_power_floor,
            max_power_gain=arena_max_power_gain,
            guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
            gear_items=self.gear_items,
            now=self.planned_at,
        )

    def _build_skill_stage(self) -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if self.virtual_asset_policy:
            self._ensure_virtual_projection_pools()
            try:
                return resolve_maintenance_hook(
                    "build_virtual_skill_learning_candidates", build_virtual_skill_learning_candidates
                )(
                    prestige_band=str(self.profile.current_prestige_band),
                    strength_before=self.strength_before,
                    development_plan=self.development_plan,
                    guests=self.growth_guests,
                    skill_books=self.virtual_skill_books,
                    skills=self.virtual_skills,
                    guest_skills=self.guest_skills,
                    gear_items=self.gear_items,
                    allow_skill_replacement=True,
                    prioritize_power_gain=self.arena_replenishment,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("build_skill_learning_candidates", build_skill_learning_candidates)(
            manor_id=int(self.manor.id),
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            development_plan=self.development_plan,
            guests=self.guests,
            guest_skills=self.guest_skills,
            warehouse_items=self.warehouse_items,
            skills=self.skills,
            gear_items=self.gear_items,
        )

    def _build_equipment_stage(self) -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if self.virtual_asset_policy:
            self._ensure_virtual_projection_pools()
            try:
                return resolve_maintenance_hook(
                    "build_virtual_equipment_candidates", build_virtual_equipment_candidates
                )(
                    manor_id=int(self.manor.id),
                    prestige_band=str(self.profile.current_prestige_band),
                    strength_before=self.strength_before,
                    development_plan=self.development_plan,
                    guests=self.growth_guests,
                    gear_templates=self.virtual_gear_templates,
                    equipped_items=self.gear_items,
                    growth_stage=self.effective_growth_stage,
                    rarity_stage_caps=self.projection_config.get("gear_max_rarity_by_stage") or {},
                    minimum_rarity_cap=(self.guest_rarity_cap if self.arena_replenishment else None),
                    guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
                    allow_multi_slot_replacement=True,
                    prioritize_power_gain=self.arena_replenishment,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("build_equipment_equip_candidates", build_equipment_equip_candidates)(
            manor_id=int(self.manor.id),
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            development_plan=self.development_plan,
            growth_stage=self.effective_growth_stage,
            config=self.maintenance_config,
            guests=self.growth_guests,
            gear_items=self.gear_items,
            warehouse_items=self.warehouse_items,
            guest_skill_keys_by_guest=self.guest_skill_keys_by_guest,
        )

    def _build_building_stage(
        self,
    ) -> tuple[tuple[BuildingUpgradeQuote, ...], tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        quotes = resolve_maintenance_hook("_building_upgrade_quotes", _building_upgrade_quotes)(
            manor=self.manor,
            development_plan=self.development_plan,
            buildings=self.buildings,
            technology_levels=self.technology_levels,
            building_keys=self.resolved_building_focuses,
        )
        candidates, specs = resolve_maintenance_hook(
            "build_building_upgrade_candidates", build_building_upgrade_candidates
        )(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            development_plan=self.development_plan,
            quotes=quotes,
            prestige_band_for=self._resolve_target_prestige_band,
            building_focuses=self.resolved_building_focuses,
            defer_completion=(self.virtual_asset_policy and not self.arena_replenishment),
            free_subsidy=self.arena_replenishment,
        )
        return quotes, candidates, specs

    def _build_technology_stage(
        self,
    ) -> tuple[tuple[TechnologyUpgradeQuote, ...], tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        quotes = resolve_maintenance_hook("_technology_upgrade_quotes", _technology_upgrade_quotes)(
            manor=self.manor,
            development_plan=self.development_plan,
            technologies=self.technologies,
            technology_focuses=self.resolved_technology_focuses,
            rejection_reasons=self.technology_candidate_rejections,
        )
        candidates, specs = resolve_maintenance_hook(
            "build_technology_upgrade_candidates", build_technology_upgrade_candidates
        )(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            development_plan=self.development_plan,
            quotes=quotes,
            prestige_band_for=self._resolve_target_prestige_band,
            technology_focuses=self.resolved_technology_focuses,
            defer_completion=self.virtual_asset_policy,
        )
        return quotes, candidates, specs

    def _build_inventory_stage(self) -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if self.virtual_asset_policy:
            self._ensure_virtual_projection_pools()
            inventory_intent, inventory_spec = resolve_maintenance_hook(
                "build_virtual_inventory_batch_candidate", build_virtual_inventory_batch_candidate
            )(
                manor_id=int(self.manor.id),
                prestige_band=str(self.profile.current_prestige_band),
                growth_stage=self.effective_growth_stage,
                archetype=str(self.profile.archetype),
                strength_before=self.strength_before,
                inventory_templates=self.virtual_inventory_templates,
                config=self.maintenance_config,
                seed=self.context.seed(
                    domain="inventory",
                    discriminator={
                        "archetype": str(self.profile.archetype),
                        "prestige_band": str(self.profile.current_prestige_band),
                        "maintenance_sequence": int(self.profile.maintenance_sequence),
                    },
                ),
                rare_count_today=self.rare_inventory_quantity_today,
                used_keys={str(item.template.key) for item in self.warehouse_items if int(item.quantity or 0) > 0},
            )
            candidates: tuple[DevelopmentIntent, ...] = () if inventory_intent is None else (inventory_intent,)
            specs: dict[str, MaintenanceActionSpec] = {}
            if inventory_spec is not None and inventory_intent is not None:
                specs[inventory_intent.business_key] = inventory_spec
            return candidates, specs
        return resolve_maintenance_hook(
            "build_inventory_acquisition_candidates", build_inventory_acquisition_candidates
        )(
            manor_id=int(self.manor.id),
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            inventory_template_keys=self.profile.inventory_template_keys,
            inventory_cap_config=self.maintenance_config,
            inventory_templates=self.inventory_templates,
            warehouse_items=self.warehouse_items,
        )

    def _troop_recruitment_cycle_limit_reached(self) -> bool:
        if not (self.virtual_asset_policy and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED):
            return False
        return (
            _troop_recruitment_cycle_count(
                covered_action_kinds=self.cycle_covered_action_kinds,
                action_kind_counts=self.cycle_action_kind_counts,
            )
            >= VIRTUAL_TROOP_MAX_RECRUITMENTS_PER_CYCLE
        )

    def _build_troop_stage(self) -> tuple[tuple[DevelopmentIntent, ...], dict[str, TroopRecruitmentQuote]]:
        if self.virtual_asset_policy:
            if self._troop_recruitment_cycle_limit_reached():
                for troop_class, _target_weight in self.development_plan.troop_mix:
                    normalized_class = str(troop_class).strip()
                    if normalized_class and normalized_class not in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
                        self.troop_candidate_rejections.setdefault(normalized_class, "troop_cycle_limit_reached")
                return (), {}
            try:
                batch_quantity_by_class = {
                    str(troop_class): self.context.random(
                        domain="troops",
                        discriminator={
                            "purpose": "virtual-batch-quantity",
                            "troop_class": str(troop_class),
                        },
                    ).randint(VIRTUAL_TROOP_BATCH_MIN_QUANTITY, VIRTUAL_TROOP_BATCH_MAX_QUANTITY)
                    for troop_class, _target_weight in self.development_plan.troop_mix
                }
                return resolve_maintenance_hook("build_virtual_troop_candidates", build_virtual_troop_candidates)(
                    manor=self.manor,
                    prestige_band=str(self.profile.current_prestige_band),
                    strength_before=self.strength_before,
                    development_plan=self.development_plan,
                    troop_classes=resolve_maintenance_hook("get_troop_classes", get_troop_classes)(),
                    technology_levels=self.technology_levels,
                    archetype=str(self.profile.archetype),
                    config=self.projection_config,
                    batch_quantity_by_class=batch_quantity_by_class,
                    remaining_troop_capacity=get_virtual_troop_remaining_space(
                        self.manor,
                        virtual_capacity=(
                            self.virtual_troop_capacity
                            if self.virtual_troop_capacity is not None
                            else MANOR_TROOP_CAPACITY
                        ),
                    ),
                    capacity_rejection_reasons=(
                        "troop_prestige_cap_reached",
                        "troop_prestige_cap_below_batch_minimum",
                    ),
                    grain_budget=resolve_maintenance_hook(
                        "_remaining_virtual_troop_grain_budget", _remaining_virtual_troop_grain_budget
                    )(
                        profile_id=int(self.profile.id),
                        production_budget=self.resource_planning_snapshot.grain_rate_budget_24h,
                        now=self.planned_at,
                    ),
                    net_grain_rate_per_hour=self.net_grain_rate_per_hour,
                    troop_counts=(
                        self.planning_snapshot.troop_counts
                        if self.planning_snapshot is not None and self.planning_snapshot.troop_counts
                        else _troop_counts_by_key(int(self.manor.id))
                    ),
                    rejection_reasons=self.troop_candidate_rejections,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("_troop_recruitment_candidates", _troop_recruitment_candidates)(
            manor=self.manor,
            prestige_band=str(self.profile.current_prestige_band),
            strength_before=self.strength_before,
            development_plan=self.development_plan,
            troop_counts=self.troop_counts,
        )

    def _materialize_candidate_stage(self, stage_name: str) -> None:
        if self.candidate_stages[stage_name].materialized:
            return
        result = self.candidate_stages[stage_name].materialize()
        if stage_name == "training":
            candidates, metadata = result
            self.candidate_state.training_candidates = candidates
            self.candidate_state.candidate_metadata.update(metadata)
        elif stage_name == "skill":
            candidates, specs = result
            self.candidate_state.skill_candidates = candidates
            _merge_action_specs(self.candidate_state.skill_specs, specs, stage_name=stage_name)
            _merge_action_specs(self.typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "equipment":
            candidates, specs = result
            self.candidate_state.equipment_candidates = candidates
            _merge_action_specs(self.candidate_state.equipment_specs, specs, stage_name=stage_name)
            _merge_action_specs(self.typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "building":
            quotes, candidates, specs = result
            self.candidate_state.building_quotes = quotes
            self.candidate_state.building_candidates = candidates
            _merge_action_specs(self.candidate_state.building_specs, specs, stage_name=stage_name)
            _merge_action_specs(self.typed_action_specs, specs, stage_name=stage_name)
            self.building_quote_by_id.update({int(quote.building_id): quote for quote in quotes})
        elif stage_name == "technology":
            quotes, candidates, specs = result
            self.candidate_state.technology_quotes = quotes
            self.candidate_state.technology_candidates = candidates
            _merge_action_specs(self.candidate_state.technology_specs, specs, stage_name=stage_name)
            _merge_action_specs(self.typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "inventory":
            candidates, specs = result
            self.candidate_state.inventory_candidates = candidates
            _merge_action_specs(self.candidate_state.inventory_specs, specs, stage_name=stage_name)
            _merge_action_specs(self.typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "troop":
            candidates, quotes = result
            self.candidate_state.troop_candidates = candidates
            self.candidate_state.troop_quotes.update(quotes)
        else:
            raise V2MaintenanceError(f"unknown candidate stage: {stage_name}")
        self.candidate_generation_coverage_kinds.update(_CANDIDATE_STAGE_COVERAGE_KINDS.get(stage_name, ()))

    def _init_candidate_stages(self) -> None:
        self.virtual_pool_stage = (
            DeferredCandidateStage(
                "virtual_projection_pools",
                lambda: resolve_maintenance_hook("_load_virtual_projection_pools", _load_virtual_projection_pools)(
                    planned_at=self.planned_at
                ),
            )
            if self.virtual_asset_policy and self.planning_snapshot is None
            else None
        )
        self.candidate_stages = {
            "training": DeferredCandidateStage("training", self._build_training_stage),
            "skill": DeferredCandidateStage("skill", self._build_skill_stage),
            "equipment": DeferredCandidateStage("equipment", self._build_equipment_stage),
            "building": DeferredCandidateStage("building", self._build_building_stage),
            "technology": DeferredCandidateStage("technology", self._build_technology_stage),
            "inventory": DeferredCandidateStage("inventory", self._build_inventory_stage),
            "troop": DeferredCandidateStage("troop", self._build_troop_stage),
        }
        self.lazy_scheduled_v2 = bool(
            self.virtual_asset_policy
            and not self.arena_acceleration
            and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
            # After five lock-time candidate rejections, preserve the existing
            # retry contract by materializing the full candidate universe before
            # the final no-action pass.
            and len(self.candidate_exclusions) < 5
        )
        if not self.lazy_scheduled_v2:
            # Keep non-scheduled, arena, legacy, and exhausted-retry planning on
            # the original eager path.
            for stage_name in _ALL_CANDIDATE_STAGE_NAMES:
                self._materialize_candidate_stage(stage_name)

    # ------------------------------------------------------------------
    # Phase 5: Candidate priority grouping (eager & shared predicates)
    # ------------------------------------------------------------------

    def _is_ordinary_capacity_candidate(self, candidate: DevelopmentIntent) -> bool:
        if not self.ordinary_capacity_focus_set:
            return False
        spec = self.candidate_state.building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key in self.ordinary_capacity_focus_set

    def _is_prestige_building_priority_candidate(self, candidate: DevelopmentIntent) -> bool:
        spec = self.candidate_state.building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key == BuildingKeys.JUXIAN_ZHUANG

    def _is_economic_recovery_candidate(self, candidate: DevelopmentIntent) -> bool:
        if not self.economic_recovery_mode:
            return False
        if self.technology_capacity_required and candidate.action_kind == TechnologyUpgradeActionSpec.action_kind:
            return True
        if candidate.action_kind != BuildingUpgradeActionSpec.action_kind:
            return False
        spec = self.candidate_state.building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key in self.resolved_recovery_focuses

    def _apply_daily_action_bias(self, candidate: DevelopmentIntent) -> DevelopmentIntent:
        if not self.quality_bias:
            return candidate
        try:
            multiplier = float(self.quality_bias.get(candidate.action_kind, 1.0))
        except (TypeError, ValueError):
            multiplier = 1.0
        multiplier = multiplier if math.isfinite(multiplier) and multiplier > 0 else 1.0
        return replace(
            candidate,
            utility_score=max(0.001, float(candidate.utility_score) * multiplier),
        )

    def _prepare_eager_candidate_groups(self) -> None:
        state = self.candidate_state
        self.ordinary_capacity_candidates = (
            tuple(
                candidate for candidate in state.building_candidates if self._is_ordinary_capacity_candidate(candidate)
            )
            if self.ordinary_capacity_expansion_required
            else ()
        )
        ordinary_capacity_keys = frozenset(candidate.business_key for candidate in self.ordinary_capacity_candidates)
        self.prestige_building_priority_candidates = (
            tuple(
                candidate
                for candidate in state.building_candidates
                if self._is_prestige_building_priority_candidate(candidate)
            )
            if self.prestige_building_priority_required and not self.ordinary_capacity_expansion_required
            else ()
        )
        prestige_building_priority_keys = frozenset(
            candidate.business_key for candidate in self.prestige_building_priority_candidates
        )
        excluded_quality_building_keys = prestige_building_priority_keys | ordinary_capacity_keys
        quality_building_candidates = tuple(
            candidate
            for candidate in state.building_candidates
            if candidate.business_key not in excluded_quality_building_keys
        )
        self.healing_candidates = () if self.healing_intent is None else (self.healing_intent,)
        self.recruitment_candidates = () if self.guest_recruitment_intent is None else (self.guest_recruitment_intent,)
        scheduled_quality_candidates: tuple[DevelopmentIntent, ...] = (
            ()
            if self.lazy_scheduled_v2
            else (
                *state.training_candidates,
                *quality_building_candidates,
                *state.technology_candidates,
                *state.equipment_candidates,
                *state.skill_candidates,
                *state.troop_candidates,
                *state.inventory_candidates,
            )
        )
        if self.virtual_asset_policy and not self.arena_acceleration:
            bias_config = (self.maintenance_config.get("projection") or {}).get("daily_action_bias") or {}
            raw_bias = bias_config.get(str(self.profile.archetype), {}) if isinstance(bias_config, Mapping) else {}
            if isinstance(raw_bias, Mapping):
                self.quality_bias = raw_bias
                scheduled_quality_candidates = tuple(
                    self._apply_daily_action_bias(candidate) for candidate in scheduled_quality_candidates
                )

        economic_recovery_candidates = tuple(
            candidate for candidate in scheduled_quality_candidates if self._is_economic_recovery_candidate(candidate)
        )
        if economic_recovery_candidates:
            economic_recovery_candidates = _prioritize_economic_recovery_candidates(
                candidates=economic_recovery_candidates,
                specs=state.building_specs,
                buildings=self.buildings,
                technology_levels=self.technology_levels,
                focus_order=self.economic_recovery_focuses,
                technology_capacity_required=self.technology_capacity_required,
            )
        self.economic_recovery_candidates = economic_recovery_candidates
        scheduled_quality_groups: tuple[tuple[DevelopmentIntent, ...], ...] = (
            (economic_recovery_candidates,) if self.economic_recovery_mode and economic_recovery_candidates else ()
        ) + (
            tuple(
                candidate
                for candidate in scheduled_quality_candidates
                if not self._is_economic_recovery_candidate(candidate)
            ),
        )

        if self.virtual_asset_policy and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
            self.covered = {
                _ordinary_cycle_coverage_kind(str(action_kind)) for action_kind in self.cycle_covered_action_kinds
            }
            self.minimum_priority_kinds = (
                _minimum_priority_action_kinds(
                    attempt_counts=dict(self.cycle_action_attempt_counts),
                    coverage_debt=dict(self.cycle_coverage_debt),
                )
                if self.scheduled_cycle_slot_due
                else ()
            )
            # A virtual inventory batch or troop batch is bounded per cycle.
            # The durable cycle is the source of truth, so do not regenerate
            # them once the cycle allowance has been consumed.
            troop_cycle_limited = self._troop_recruitment_cycle_limit_reached()
            scheduled_quality_candidates = tuple(
                candidate
                for candidate in scheduled_quality_candidates
                if not (
                    candidate.action_kind == InventoryAcquisitionActionSpec.action_kind
                    and candidate.action_kind in self.covered
                )
                and not (candidate.action_kind == "troop_recruitment" and troop_cycle_limited)
            )
            if self.covered or self.minimum_priority_kinds:
                scheduled_quality_candidates, scheduled_quality_groups = self._order_cycle_coverage_groups(
                    scheduled_quality_candidates,
                    economic_recovery_candidates,
                )

        if self.prestige_building_priority_candidates:
            scheduled_quality_groups = (self.prestige_building_priority_candidates, *scheduled_quality_groups)
        self.scheduled_quality_candidates = scheduled_quality_candidates
        self.scheduled_quality_groups = scheduled_quality_groups

        arena_quality_candidates = (
            (
                *(
                    state.building_candidates
                    if self.arena_replenishment and not self.arena_capacity_expansion_required
                    else ()
                ),
                *state.training_candidates,
                *state.equipment_candidates,
                *state.skill_candidates,
            )
            if self.virtual_asset_policy
            else (*state.training_candidates, *state.equipment_candidates)
        )
        below_minimum_guest_level = bool(
            self.minimum_guest_level is not None
            and any(int(guest.level) < int(self.minimum_guest_level) for guest in self.growth_guests)
        )
        arena_quality_groups: tuple[tuple[DevelopmentIntent, ...], ...] = (
            (
                state.training_candidates,
                (
                    state.building_candidates
                    if self.arena_replenishment and not self.arena_capacity_expansion_required
                    else ()
                ),
                (*state.equipment_candidates, *state.skill_candidates),
            )
            if below_minimum_guest_level and state.training_candidates
            else (arena_quality_candidates,)
        )

        self.all_generated_candidates = (
            *self.healing_candidates,
            *self.recruitment_candidates,
            *self.ordinary_capacity_candidates,
            *self.prestige_building_priority_candidates,
            *self.scheduled_quality_candidates,
        )
        if not self.lazy_scheduled_v2:
            self.candidate_generation_coverage_kinds.update(
                _ordinary_cycle_coverage_kind(candidate.action_kind) for candidate in self.all_generated_candidates
            )
        if self.candidate_exclusions:
            excluded_keys = set(self.candidate_exclusions)
            self.all_generated_candidates = tuple(
                candidate for candidate in self.all_generated_candidates if candidate.business_key not in excluded_keys
            )

        self.ordinary_pacing = (
            self.archetype_pacing if self.virtual_asset_policy and not self.arena_acceleration else None
        )
        # V2 虚拟门客默认全员持续自动练功，常规维护中的 training 动作仅对在训门客做 25% 缩时加速，
        # 不应将全员自动挂机计时器误计为并发阻塞导致练功加速永远无法触发。
        if self.virtual_asset_policy:
            self.active_training_count = 0
        else:
            active_training = 0
            for guest in self.guests:
                complete_at = guest.training_complete_at
                if (complete_at is not None and complete_at > self.planned_at) or int(
                    getattr(guest, "training_remaining_seconds", 0) or 0
                ) > 0:
                    active_training += 1
            self.active_training_count = active_training
        self._build_eager_selection_groups(arena_quality_groups)

    def _order_cycle_coverage_groups(
        self,
        scheduled_quality_candidates: tuple[DevelopmentIntent, ...],
        economic_recovery_candidates: tuple[DevelopmentIntent, ...],
    ) -> tuple[tuple[DevelopmentIntent, ...], tuple[tuple[DevelopmentIntent, ...], ...]]:
        coverage_order = _ORDINARY_CYCLE_COVERAGE_KINDS
        coverage_order_set = set(coverage_order)
        candidates_by_kind = {
            kind: tuple(
                candidate
                for candidate in scheduled_quality_candidates
                if _ordinary_cycle_coverage_kind(candidate.action_kind) == kind
                and not (self.economic_recovery_mode and self._is_economic_recovery_candidate(candidate))
            )
            for kind in coverage_order
        }
        minimum_priority_kind_set = set(self.minimum_priority_kinds)
        minimum_priority_groups = tuple(
            candidates_by_kind[kind] for kind in self.minimum_priority_kinds if candidates_by_kind[kind]
        )
        if self.minimum_priority_kinds:
            fallback_group = (
                tuple(
                    candidate
                    for candidate in scheduled_quality_candidates
                    if _ordinary_cycle_coverage_kind(candidate.action_kind) not in minimum_priority_kind_set
                    and not self._is_economic_recovery_candidate(candidate)
                )
                if not self.economic_recovery_mode
                else ()
            )
            ordered_groups: tuple[tuple[DevelopmentIntent, ...], ...] = (
                *((economic_recovery_candidates,) if economic_recovery_candidates else ()),
                *minimum_priority_groups,
                fallback_group,
            )
        else:
            uncovered_groups = tuple(
                candidates_by_kind[kind]
                for kind in coverage_order
                if kind not in self.covered and kind not in minimum_priority_kind_set and candidates_by_kind[kind]
            )
            covered_group = tuple(
                candidate
                for candidate in scheduled_quality_candidates
                if (
                    _ordinary_cycle_coverage_kind(candidate.action_kind) in self.covered
                    and _ordinary_cycle_coverage_kind(candidate.action_kind) not in minimum_priority_kind_set
                )
                or _ordinary_cycle_coverage_kind(candidate.action_kind) not in coverage_order_set
            )
            if self.economic_recovery_mode:
                covered_group = tuple(
                    candidate for candidate in covered_group if not self._is_economic_recovery_candidate(candidate)
                )
            ordered_groups = (
                *((economic_recovery_candidates,) if economic_recovery_candidates else ()),
                *uncovered_groups,
                covered_group,
            )
        flattened = tuple(candidate for group in ordered_groups for candidate in group)
        non_empty_groups = tuple(group for group in ordered_groups if group)
        return flattened, non_empty_groups

    def _build_eager_selection_groups(
        self,
        arena_quality_groups: tuple[tuple[DevelopmentIntent, ...], ...],
    ) -> None:
        state = self.candidate_state
        if self.arena_acceleration:
            if self.salary_shortfall and not self.virtual_asset_policy:
                blocked_arena_candidates = (*self.recruitment_candidates, *state.training_candidates)
                candidate_groups = tuple(
                    group
                    for group in (
                        self.healing_candidates,
                        state.equipment_candidates,
                        blocked_arena_candidates,
                    )
                    if group
                )
            else:
                candidate_groups = tuple(
                    group
                    for group in (
                        self.healing_candidates,
                        self.recruitment_candidates if self.arena_roster_recruitment_pending else (),
                        state.building_candidates if self.arena_capacity_expansion_required else (),
                        *arena_quality_groups,
                    )
                    if group
                )
        elif self.salary_shortfall and not self.virtual_asset_policy:

            def _salary_safe_candidate(candidate: DevelopmentIntent) -> bool:
                if self.virtual_asset_policy and candidate.action_kind == "troop_recruitment":
                    return False
                return candidate.action_kind in _SALARY_SAFE_ACTION_KINDS

            salary_safe_candidates = tuple(
                candidate
                for candidate in (
                    *self.healing_candidates,
                    *state.equipment_candidates,
                    *state.skill_candidates,
                    *state.troop_candidates,
                    *state.inventory_candidates,
                )
                if _salary_safe_candidate(candidate)
            )
            salary_blocked_candidates = tuple(
                candidate for candidate in self.all_generated_candidates if not _salary_safe_candidate(candidate)
            )
            candidate_groups = tuple(
                group for group in (self.healing_candidates, salary_safe_candidates, salary_blocked_candidates) if group
            )
        else:
            candidate_groups = tuple(
                group
                for group in (
                    self.healing_candidates,
                    self.ordinary_capacity_candidates if self.ordinary_capacity_expansion_required else (),
                    self.recruitment_candidates if self.quantity_target_pending else (),
                    *self.scheduled_quality_groups,
                )
                if group
            )

        if self.candidate_exclusions:
            excluded_keys = set(self.candidate_exclusions)
            candidate_groups = tuple(
                tuple(candidate for candidate in group if candidate.business_key not in excluded_keys)
                for group in candidate_groups
            )
            candidate_groups = tuple(group for group in candidate_groups if group)

        self.candidate_groups = candidate_groups
        resource_barrier_business_keys = (
            frozenset(
                candidate.business_key
                for group in candidate_groups
                for candidate in group
                if (
                    _ordinary_cycle_coverage_kind(candidate.action_kind) in set(self.minimum_priority_kinds)
                    and not self._is_economic_recovery_candidate(candidate)
                )
            )
            if self.virtual_asset_policy and self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
            else frozenset()
        )
        self.resource_barrier_group_indexes = frozenset(
            group_index
            for group_index, group in enumerate(candidate_groups)
            if any(candidate.business_key in resource_barrier_business_keys for candidate in group)
        )
        resource_recovery_business_keys = frozenset(
            candidate.business_key for candidate in self.economic_recovery_candidates
        )
        self.resource_recovery_group_indexes = frozenset(
            group_index
            for group_index, group in enumerate(candidate_groups)
            if any(candidate.business_key in resource_recovery_business_keys for candidate in group)
        )

    # ------------------------------------------------------------------
    # Phase 6: Lazy scheduled-V2 deferred candidate streaming
    # ------------------------------------------------------------------

    def _build_deferred_groups(self) -> list[_DeferredCandidateGroup]:
        deferred_groups: list[_DeferredCandidateGroup] = [
            _DeferredCandidateGroup(
                name="healing",
                mode="fixed",
                fixed_candidates=self.healing_candidates,
            ),
        ]
        defer_building_behind_minimum_rotation = bool(
            self.minimum_priority_kinds and self.minimum_priority_kinds[0] != BuildingUpgradeActionSpec.action_kind
        )
        if self.ordinary_capacity_expansion_required and not defer_building_behind_minimum_rotation:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="ordinary_capacity",
                    mode="capacity",
                    stage_names=("building",),
                )
            )
        if self.prestige_building_priority_required and not self.ordinary_capacity_expansion_required:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="prestige_core_building",
                    mode="priority",
                    stage_names=("building",),
                )
            )
        if self.quantity_target_pending:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="recruitment",
                    mode="fixed",
                    fixed_candidates=self.recruitment_candidates,
                )
            )
        if self.economic_recovery_mode and not defer_building_behind_minimum_rotation:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="economic_recovery",
                    mode="recovery",
                    stage_names=("building",),
                    resource_recovery=True,
                )
            )
        if self.covered or self.minimum_priority_kinds:
            if self.minimum_priority_kinds:
                for kind in self.minimum_priority_kinds:
                    deferred_groups.append(
                        _DeferredCandidateGroup(
                            name=f"minimum:{kind}",
                            mode="coverage",
                            stage_names=_STAGE_BY_COVERAGE_KIND.get(kind, ()),
                            coverage_kind=kind,
                            cycle_filtered=True,
                            resource_barrier=True,
                            exclude_recovery=self.economic_recovery_mode,
                        )
                    )
                    if defer_building_behind_minimum_rotation and kind == self.minimum_priority_kinds[0]:
                        if self.ordinary_capacity_expansion_required:
                            deferred_groups.append(
                                _DeferredCandidateGroup(
                                    name="ordinary_capacity",
                                    mode="capacity",
                                    stage_names=("building",),
                                )
                            )
                        if self.economic_recovery_mode:
                            deferred_groups.append(
                                _DeferredCandidateGroup(
                                    name="economic_recovery",
                                    mode="recovery",
                                    stage_names=("building",),
                                    resource_recovery=False,
                                )
                            )
                # Economic recovery is a priority, not an absolute admission
                # gate: retain the safe training fallback so a due cycle cannot
                # be committed as a false no-action when buildings are capped.
                deferred_groups.append(
                    _DeferredCandidateGroup(
                        name="quality_fallback",
                        mode="all",
                        stage_names=(("training",) if self.economic_recovery_mode else _QUALITY_STAGE_ORDER),
                        cycle_filtered=True,
                        excluded_coverage_kinds=frozenset(self.minimum_priority_kinds),
                        exclude_recovery=self.economic_recovery_mode,
                    )
                )
            else:
                deferred_groups.extend(
                    _DeferredCandidateGroup(
                        name=f"uncovered:{kind}",
                        mode="coverage",
                        stage_names=_STAGE_BY_COVERAGE_KIND.get(kind, ()),
                        coverage_kind=kind,
                        cycle_filtered=True,
                        exclude_recovery=self.economic_recovery_mode,
                    )
                    for kind in _ORDINARY_CYCLE_COVERAGE_KINDS
                    if kind not in self.covered
                )
                deferred_groups.append(
                    _DeferredCandidateGroup(
                        name="covered_quality",
                        mode="all",
                        stage_names=_QUALITY_STAGE_ORDER,
                        cycle_filtered=True,
                        exclude_recovery=self.economic_recovery_mode,
                        allowed_coverage_kinds=frozenset(self.covered),
                    )
                )
        else:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="quality_fallback",
                    mode="all",
                    stage_names=_QUALITY_STAGE_ORDER,
                    exclude_recovery=self.economic_recovery_mode,
                )
            )
        return deferred_groups

    def _iter_deferred_candidates(self) -> Iterable[DevelopmentIntent]:
        excluded_candidate_keys = frozenset(self.candidate_exclusions)
        deferred_prestige_priority_keys: set[str] = set()
        deferred_ordinary_capacity_keys: set[str] = set()
        building_specs = self.candidate_state.building_specs

        def _stage_candidates(stage_name: str, *, bypass_cooldown: bool = False) -> tuple[DevelopmentIntent, ...]:
            if not bypass_cooldown and any(
                kind in self.candidate_pool_cooldown_kinds
                for kind in _CANDIDATE_STAGE_COVERAGE_KINDS.get(stage_name, ())
            ):
                return ()
            self._materialize_candidate_stage(stage_name)
            candidates = getattr(self.candidate_state, f"{stage_name}_candidates")
            return tuple(
                candidate
                for candidate in candidates
                if candidate.business_key not in excluded_candidate_keys
                and candidate.business_key not in deferred_prestige_priority_keys
                and candidate.business_key not in deferred_ordinary_capacity_keys
            )

        def _deferred_group_candidates(group: _DeferredCandidateGroup) -> tuple[DevelopmentIntent, ...]:
            if group.name == "prestige_core_building":
                self._materialize_candidate_stage("building")
                priority_candidates = tuple(
                    candidate
                    for candidate in self.candidate_state.building_candidates
                    if candidate.business_key not in excluded_candidate_keys
                    and self._is_prestige_building_priority_candidate(candidate)
                )
                deferred_prestige_priority_keys.update(candidate.business_key for candidate in priority_candidates)
                candidates = priority_candidates
            elif group.mode == "fixed":
                candidates = tuple(
                    candidate
                    for candidate in group.fixed_candidates
                    if candidate.business_key not in excluded_candidate_keys
                )
            else:
                candidates = tuple(
                    candidate
                    for stage_name in group.stage_names
                    for candidate in _stage_candidates(stage_name, bypass_cooldown=group.mode == "capacity")
                )
            if group.mode == "capacity":
                if not self.ordinary_capacity_focus_set:
                    deferred_ordinary_capacity_keys.update(candidate.business_key for candidate in candidates)
                    return candidates
                capacity_candidates = tuple(
                    candidate for candidate in candidates if self._is_ordinary_capacity_candidate(candidate)
                )
                deferred_ordinary_capacity_keys.update(candidate.business_key for candidate in capacity_candidates)
                return capacity_candidates
            if group.resource_recovery:
                candidates = tuple(
                    candidate for candidate in candidates if self._is_economic_recovery_candidate(candidate)
                )
            coverage_set = set(_ORDINARY_CYCLE_COVERAGE_KINDS)
            resolved: list[DevelopmentIntent] = []
            troop_cycle_limited = self._troop_recruitment_cycle_limit_reached()
            for candidate in candidates:
                if (
                    group.cycle_filtered
                    and candidate.action_kind == InventoryAcquisitionActionSpec.action_kind
                    and candidate.action_kind in self.covered
                ):
                    continue
                if candidate.action_kind == "troop_recruitment" and troop_cycle_limited:
                    continue
                candidate_coverage_kind = _ordinary_cycle_coverage_kind(candidate.action_kind)
                if group.coverage_kind is not None and candidate_coverage_kind != group.coverage_kind:
                    continue
                if (
                    group.allowed_coverage_kinds is not None
                    and candidate_coverage_kind in coverage_set
                    and candidate_coverage_kind not in group.allowed_coverage_kinds
                ):
                    continue
                if candidate_coverage_kind in group.excluded_coverage_kinds:
                    continue
                if group.exclude_recovery and self._is_economic_recovery_candidate(candidate):
                    continue
                resolved.append(self._apply_daily_action_bias(candidate))
            if group.resource_recovery:
                return _prioritize_economic_recovery_candidates(
                    candidates=tuple(resolved),
                    specs=building_specs,
                    buildings=self.buildings,
                    technology_levels=self.technology_levels,
                    focus_order=self.economic_recovery_focuses,
                    technology_capacity_required=self.technology_capacity_required,
                )
            return tuple(resolved)

        deferred_groups = self._build_deferred_groups()
        materialized_group_candidates: list[tuple[DevelopmentIntent, ...]] = [() for _group in deferred_groups]

        def _refresh_deferred_selection_state() -> None:
            self.candidate_groups = tuple(materialized_group_candidates)
            self.resource_barrier_group_indexes = frozenset(
                index for index, group in enumerate(deferred_groups) if group.resource_barrier
            )
            self.resource_recovery_group_indexes = frozenset(
                index for index, group in enumerate(deferred_groups) if group.resource_recovery
            )
            candidate_keys = [candidate.business_key for group in self.candidate_groups for candidate in group]
            if len(candidate_keys) != len(set(candidate_keys)):
                raise V2MaintenanceError("deferred candidate groups contain duplicate business keys")

        def _group_assessments(group_index: int) -> tuple[CandidateAssessment, ...]:
            assessment_by_key = {
                assessment.intent.business_key: assessment for assessment in self.candidate_assessments
            }
            return tuple(
                assessment_by_key[candidate.business_key]
                for candidate in materialized_group_candidates[group_index]
                if candidate.business_key in assessment_by_key
            )

        def _resource_barrier_active_through(group_index: int) -> bool:
            for index, group in enumerate(deferred_groups[: group_index + 1]):
                if not group.resource_barrier:
                    continue
                assessments = _group_assessments(index)
                if assessments and all(
                    not assessment.allowed and _RESOURCE_BARRIER_REASONS.intersection(assessment.rejection_reasons)
                    for assessment in assessments
                ):
                    return True
            return False

        _refresh_deferred_selection_state()
        for group_index, group in enumerate(deferred_groups):
            resolved_candidates = _deferred_group_candidates(group)
            materialized_group_candidates[group_index] = resolved_candidates
            self.candidate_generation_coverage_kinds.update(
                _ordinary_cycle_coverage_kind(candidate.action_kind) for candidate in resolved_candidates
            )
            if group.resource_recovery:
                self.economic_recovery_candidates = resolved_candidates
            if group.mode == "capacity":
                self.ordinary_capacity_candidates = resolved_candidates
            _refresh_deferred_selection_state()
            for candidate in resolved_candidates:
                yield candidate

            selected = select_candidate_assessment(
                self.candidate_groups,
                assessments=tuple(self.candidate_assessments),
                context=self.context,
                optimization_bias=self.development_plan.optimization_bias,
                resource_barrier_group_indexes=self.resource_barrier_group_indexes,
                resource_recovery_group_indexes=self.resource_recovery_group_indexes,
            )
            if selected is not None and selected.allowed:
                break
            if group_index == len(deferred_groups) - 1:
                break
            current_assessments = _group_assessments(group_index)
            if (
                group.resource_recovery
                and current_assessments
                and all(
                    not assessment.allowed and _RESOURCE_BARRIER_REASONS.intersection(assessment.rejection_reasons)
                    for assessment in current_assessments
                )
            ):
                break
            has_future_override = any(
                future_group.resource_barrier or future_group.resource_recovery
                for future_group in deferred_groups[group_index + 1 :]
            )
            if _resource_barrier_active_through(group_index) and not has_future_override:
                break

        quality_groups = tuple(materialized_group_candidates[1:])
        self.scheduled_quality_groups = quality_groups
        self.scheduled_quality_candidates = tuple(candidate for group in quality_groups for candidate in group)
        self.all_generated_candidates = tuple(
            candidate for group in materialized_group_candidates for candidate in group
        )

    # ------------------------------------------------------------------
    # Phase 7: Cost, timing, arena power projection & assessment
    # ------------------------------------------------------------------

    def _prepare_arena_power_projection_state(self) -> None:
        self.eligible_arena_guest_powers = tuple(
            (
                int(guest.id),
                _guest_arena_power(
                    guest,
                    force=int(guest.force),
                    intellect=int(guest.intellect),
                    defense=int(guest.defense_stat),
                    agility=int(guest.agility),
                    skill_keys=tuple(self.guest_skill_keys_by_guest.get(int(guest.id), ())),
                ),
            )
            for guest in self.guests
            if guest.status == GuestStatus.IDLE
        )
        self.next_recruited_guest_id = max((int(guest.id) for guest in self.guests), default=0) + 1
        self.guest_by_id = {int(guest.id): guest for guest in self.guests}
        self.eligible_arena_power_by_guest_id = dict(self.eligible_arena_guest_powers)

    def _candidate_resource_costs(self, candidate: DevelopmentIntent) -> tuple[tuple[str, int], ...]:
        if self.arena_replenishment and candidate.action_kind in _ARENA_V2_ACTION_KINDS:
            return ()
        if candidate.action_kind == "training":
            return self.candidate_state.candidate_metadata[candidate.business_key][3]
        if candidate.action_kind == "troop_recruitment":
            quote = self.candidate_state.troop_quotes.get(candidate.business_key)
            if quote is not None and getattr(quote, "source", "recruitment") == "virtual":
                return tuple(
                    sorted(
                        (resource, amount)
                        for resource, amount in (
                            (ResourceType.SILVER, int(quote.virtual_silver_cost)),
                            (ResourceType.GRAIN, int(quote.virtual_grain_cost)),
                        )
                        if amount > 0
                    )
                )
            return ()
        if candidate.action_kind == GuestRecruitmentActionSpec.action_kind:
            return ()
        spec = self.typed_action_specs.get(candidate.business_key)
        if (
            self.arena_replenishment
            and isinstance(spec, BuildingUpgradeActionSpec)
            and spec.building_key == BuildingKeys.JUXIAN_ZHUANG
        ):
            return ()
        if isinstance(spec, (BuildingUpgradeActionSpec, TechnologyUpgradeActionSpec)):
            return spec.resource_costs
        return ()

    def _candidate_timing(self, candidate: DevelopmentIntent) -> tuple[int, str]:
        if self.arena_replenishment:
            return 0, ""
        if candidate.action_kind == "training":
            guest, levels, _rng_seed, _costs = self.candidate_state.candidate_metadata[candidate.business_key]
            return int(get_training_duration(guest, levels)), "guest_training"
        spec = self.typed_action_specs.get(candidate.business_key)
        if isinstance(spec, BuildingUpgradeActionSpec):
            quote = self.building_quote_by_id.get(int(spec.building_id))
            return (0, "") if quote is None else (int(quote.duration_seconds), "building")
        if isinstance(spec, TechnologyUpgradeActionSpec):
            technology = self.technology_by_key.get(str(spec.technology_key))
            if technology is None:
                technology = PlayerTechnology(
                    manor=self.manor,
                    tech_key=str(spec.technology_key),
                    level=int(spec.level_before),
                )
            return int(technology.upgrade_duration()), "technology"
        return 0, ""

    def _candidate_score_payload(
        self,
        candidate: DevelopmentIntent,
        *,
        resource_costs: tuple[tuple[str, int], ...],
    ) -> dict[str, Any]:
        completion_seconds, queue_name = self._candidate_timing(candidate)
        expected_strength_gain = max(
            0,
            int(round(float(candidate.strength_after.composite) - float(candidate.strength_before.composite))),
        )
        return {
            "completion_seconds": completion_seconds,
            "queue_name": queue_name,
            "expected_strength_gain": expected_strength_gain,
            "selection_score": candidate_efficiency_score(
                base_utility_score=float(candidate.utility_score),
                expected_strength_gain=expected_strength_gain,
                resource_costs=dict(resource_costs),
                completion_seconds=completion_seconds,
            ),
        }

    def _target_context_for_candidate(
        self,
        candidate: DevelopmentIntent,
    ) -> tuple[ReferenceSelection | None, CalibrationRoute | None]:
        transition_distance = abs(
            PRESTIGE_BANDS.index(candidate.source_prestige_band) - PRESTIGE_BANDS.index(candidate.target_prestige_band)
        )
        if transition_distance != 1:
            return None, None
        cached = self.target_context_by_band.get(candidate.target_prestige_band)
        if cached is not None:
            return cached
        target_growth_control_snapshot, target_growth_control_snapshot_preloaded = _preloaded_growth_control_snapshot(
            self.planning_snapshot,
            region=str(self.manor.region),
            prestige_band=candidate.target_prestige_band,
        )
        (
            target_snapshot_version,
            target_selection,
            target_route,
            _target_control_digest,
        ) = _maintenance_reference_for_band(
            config=self.v2_config,
            release=self.resolved_policy_release,
            profile=self.profile,
            routing=self.routing,
            context=self.context,
            region=str(self.manor.region),
            prestige_band=candidate.target_prestige_band,
            now=self.planned_at,
            manor_strength=self.strength_before,
            growth_control_snapshot=target_growth_control_snapshot,
            growth_control_snapshot_preloaded=target_growth_control_snapshot_preloaded,
        )
        if target_snapshot_version != self.reference_snapshot_version:
            raise V2MaintenanceError("source and target maintenance references use different snapshot versions")
        self.target_context_by_band[candidate.target_prestige_band] = (target_selection, target_route)
        return target_selection, target_route

    def _arena_guest_current_power(self, guest: Guest) -> int:
        cached_power = self.eligible_arena_power_by_guest_id.get(int(guest.id))
        if cached_power is not None:
            return cached_power
        return _guest_arena_power(
            guest,
            force=int(guest.force),
            intellect=int(guest.intellect),
            defense=int(guest.defense_stat),
            agility=int(guest.agility),
            skill_keys=tuple(self.guest_skill_keys_by_guest.get(int(guest.id), ())),
        )

    def _projected_existing_guest_power(self, guest: Guest, candidate: DevelopmentIntent) -> tuple[int, int]:
        current_power = self._arena_guest_current_power(guest)
        projected_delta = int(
            candidate.strength_after.components["arena_lineup_power"]
            - candidate.strength_before.components["arena_lineup_power"]
        )
        return (int(guest.id), current_power + projected_delta)

    def _arena_candidate_power_projection(
        self,
        candidate: DevelopmentIntent,
    ) -> ArenaSelectedPowerProjection | None:
        if (
            not self.arena_acceleration
            or self.arena_growth_objective is None
            or not _arena_action_is_allowed(
                candidate,
                virtual_asset_policy=self.virtual_asset_policy,
                arena_replenishment=self.arena_replenishment,
                action_spec=self.typed_action_specs.get(candidate.business_key),
            )
        ):
            return None
        existing_guest_power_after: tuple[int, int] | None = None
        newly_eligible_guest_power: tuple[int, int] | None = None
        added_guest_powers: tuple[int, ...] = ()
        added_guest_id_start: int | None = None
        if candidate.action_kind == "guest_healing":
            if self.healing_guest is None or self.medicine_quote is None:
                raise V2MaintenanceError("healing candidate is missing its projection metadata")
            healed_power = _guest_arena_power(
                self.healing_guest,
                force=int(self.healing_guest.force),
                intellect=int(self.healing_guest.intellect),
                defense=int(self.healing_guest.defense_stat),
                agility=int(self.healing_guest.agility),
                skill_keys=tuple(self.guest_skill_keys_by_guest.get(int(self.healing_guest.id), ())),
            )
            if self.medicine_quote.status_after == str(GuestStatus.IDLE):
                projected_row = (int(self.healing_guest.id), healed_power)
                if self.healing_guest.status == GuestStatus.IDLE:
                    existing_guest_power_after = projected_row
                else:
                    newly_eligible_guest_power = projected_row
        elif candidate.action_kind == "training":
            training_guest = self.candidate_state.candidate_metadata[candidate.business_key][0]
            existing_guest_power_after = self._projected_existing_guest_power(training_guest, candidate)
        elif candidate.action_kind == EquipmentEquipActionSpec.action_kind:
            equipment_spec = self.typed_action_specs.get(candidate.business_key)
            if not isinstance(equipment_spec, EquipmentEquipActionSpec):
                raise V2MaintenanceError("equipment candidate is missing its projection metadata")
            existing_guest_power_after = self._projected_existing_guest_power(
                self.guest_by_id[int(equipment_spec.guest_id)],
                candidate,
            )
        elif candidate.action_kind == SkillLearningActionSpec.action_kind:
            skill_spec = self.typed_action_specs.get(candidate.business_key)
            if not isinstance(skill_spec, SkillLearningActionSpec):
                raise V2MaintenanceError("skill candidate is missing its projection metadata")
            existing_guest_power_after = self._projected_existing_guest_power(
                self.guest_by_id[int(skill_spec.guest_id)],
                candidate,
            )
        elif candidate.action_kind == GuestRecruitmentActionSpec.action_kind:
            added_guest_powers = self.recruited_guest_powers
            added_guest_id_start = self.next_recruited_guest_id
        return project_arena_candidate_selected_power(
            objective=self.arena_growth_objective,
            profile_id=int(self.profile.id),
            eligible_guest_powers_before=self.eligible_arena_guest_powers,
            existing_guest_power_after=existing_guest_power_after,
            newly_eligible_guest_power=newly_eligible_guest_power,
            added_guest_powers=added_guest_powers,
            added_guest_id_start=added_guest_id_start,
            selected_power_cache=self.arena_selected_power_cache,
        )

    def _assess_candidates(self, candidates: Iterable[DevelopmentIntent]) -> None:
        for candidate in candidates:
            target_selection, target_route = self._target_context_for_candidate(candidate)
            self.target_context_by_business_key[candidate.business_key] = (target_selection, target_route)
            if self.arena_acceleration and not _arena_action_is_allowed(
                candidate,
                virtual_asset_policy=self.virtual_asset_policy,
                arena_replenishment=self.arena_replenishment,
                action_spec=self.typed_action_specs.get(candidate.business_key),
            ):
                self.candidate_assessments.append(
                    CandidateAssessment(
                        intent=candidate,
                        **self._candidate_score_payload(candidate, resource_costs=()),
                        rejection_reasons=("trigger_action_disallowed",),
                    )
                )
                continue

            rejection_reasons: list[str] = []
            if (
                self.salary_shortfall
                and not self.virtual_asset_policy
                and not self.arena_replenishment
                and candidate.action_kind not in _SALARY_SAFE_ACTION_KINDS
            ):
                rejection_reasons.append("salary_runway_protected")
            (
                resource_costs,
                resources_before_action,
                resources_after_action,
                resource_rejections,
            ) = self.resource_planning_snapshot.assess_costs(self._candidate_resource_costs(candidate))
            technology_capacity_exceeded = bool(
                candidate.action_kind == TechnologyUpgradeActionSpec.action_kind
                and dict(resource_costs).get(ResourceType.SILVER, 0) > int(self.manor.silver_capacity or 0)
            )
            technology_resource_reason = None
            if candidate.action_kind == TechnologyUpgradeActionSpec.action_kind:
                technology_resource_reason = (
                    "technology_cost_exceeds_capacity"
                    if technology_capacity_exceeded
                    else ("technology_insufficient_resource" if resource_rejections else None)
                )
            storage_capacity_exceeded = any(
                amount > capacity
                for resource, capacity in (
                    (ResourceType.SILVER, int(self.manor.silver_capacity or 0)),
                    (ResourceType.GRAIN, int(self.manor.grain_capacity or 0)),
                )
                for cost_resource, amount in resource_costs
                if cost_resource == resource
            )
            next_affordable_at = (
                self.resource_planning_snapshot.next_affordable_at(resource_costs, now=self.planned_at)
                if resource_rejections and not storage_capacity_exceeded
                else None
            )
            if technology_resource_reason is not None:
                rejection_reasons.insert(0, technology_resource_reason)
            rejection_reasons.extend(resource_rejections)
            if self.ordinary_pacing is not None:
                if (
                    candidate.action_kind == "training"
                    and self.active_training_count >= self.ordinary_pacing.max_parallel_training
                ):
                    rejection_reasons.append("archetype_parallel_training_cap")

            arena_power_projection = self._arena_candidate_power_projection(candidate)
            projected_selected_power = (
                None if arena_power_projection is None else arena_power_projection.projected_selected_power
            )
            event_power_cap = None
            if arena_power_projection is not None:
                assert self.arena_growth_objective is not None
                event_power_cap = self.arena_growth_objective.selected_power_upper_bound
            roster_completion_recruitment = (
                candidate.action_kind == GuestRecruitmentActionSpec.action_kind and self.quantity_target_pending
            )
            if (
                arena_power_projection is not None
                and event_power_cap is not None
                and arena_power_projection.has_legal_lineup_after
                and arena_power_projection.projected_selected_power > event_power_cap
                and arena_power_projection.projected_selected_power > arena_power_projection.selected_power_before
                and not roster_completion_recruitment
            ):
                rejection_reasons.append("event_power_cap")

            if candidate.action_kind == "guest_healing":
                normalized_rejections = tuple(dict.fromkeys(rejection_reasons))
                self.candidate_assessments.append(
                    CandidateAssessment(
                        intent=candidate,
                        resource_costs=resource_costs,
                        resources_before_action=resources_before_action,
                        resources_after_action=resources_after_action,
                        **self._candidate_score_payload(candidate, resource_costs=resource_costs),
                        projected_selected_power=projected_selected_power,
                        event_power_cap=event_power_cap,
                        rejection_reasons=normalized_rejections,
                        next_affordable_at=next_affordable_at,
                        retryable=bool(_RESOURCE_BARRIER_REASONS.intersection(normalized_rejections)),
                    )
                )
                continue

            controlled_decision = evaluate_controlled_action(
                policy=self.growth_policy,
                intent=candidate,
                now=self.planned_at,
                last_strength_increase_at=self.profile.last_strength_increase_at,
            )
            rejection_reasons.extend(reason.value for reason in controlled_decision.skipped_action_reasons)
            normalized_rejections = tuple(dict.fromkeys(rejection_reasons))
            self.candidate_assessments.append(
                CandidateAssessment(
                    intent=candidate,
                    resource_costs=resource_costs,
                    resources_before_action=resources_before_action,
                    resources_after_action=resources_after_action,
                    **self._candidate_score_payload(candidate, resource_costs=resource_costs),
                    controlled_decision=controlled_decision,
                    projected_selected_power=projected_selected_power,
                    event_power_cap=event_power_cap,
                    rejection_reasons=normalized_rejections,
                    next_affordable_at=next_affordable_at,
                    retryable=bool(
                        _RETRYABLE_REASONS.intersection(normalized_rejections) and not technology_capacity_exceeded
                    ),
                )
            )

    # ------------------------------------------------------------------
    # Phase 8: Final selection & plan assembly
    # ------------------------------------------------------------------

    def _resolve_selected_intent_metadata(
        self,
        intent: DevelopmentIntent | None,
    ) -> tuple[
        str, int | None, int, int | None, Guest | None, TroopRecruitmentQuote | None, MaintenanceActionSpec | None
    ]:
        action_kind = ""
        target_id: int | None = None
        training_levels = 0
        rng_seed: int | None = None
        target_guest: Guest | None = None
        troop_recruitment_quote: TroopRecruitmentQuote | None = None
        action_spec: MaintenanceActionSpec | None = None
        if intent is None:
            return (
                action_kind,
                target_id,
                training_levels,
                rng_seed,
                target_guest,
                troop_recruitment_quote,
                action_spec,
            )

        action_kind = intent.action_kind
        if action_kind == "guest_healing":
            assert self.healing_guest is not None
            assert self.medicine_quote is not None
            target_guest = self.healing_guest
            target_id = int(target_guest.id)
        elif action_kind == "training":
            target_guest, training_levels, rng_seed, _resource_costs = self.candidate_state.candidate_metadata[
                intent.business_key
            ]
            target_id = int(target_guest.id)
        elif action_kind == "troop_recruitment":
            troop_recruitment_quote = self.candidate_state.troop_quotes[intent.business_key]
        elif action_kind == GuestRecruitmentActionSpec.action_kind:
            if self.guest_recruitment_spec is None or intent.business_key != self.guest_recruitment_spec.business_key:
                raise V2MaintenanceError("guest recruitment intent does not match its action spec")
            action_spec = self.guest_recruitment_spec
        elif action_kind in {
            BuildingUpgradeActionSpec.action_kind,
            EquipmentEquipActionSpec.action_kind,
            TechnologyUpgradeActionSpec.action_kind,
            SkillLearningActionSpec.action_kind,
            InventoryAcquisitionActionSpec.action_kind,
        }:
            action_spec = self.typed_action_specs[intent.business_key]
            if isinstance(action_spec, (EquipmentEquipActionSpec, SkillLearningActionSpec)):
                target_id = action_spec.guest_id
                target_guest = next(guest for guest in self.guests if int(guest.id) == target_id)
        else:
            raise V2MaintenanceError(f"unsupported planned maintenance action: {action_kind}")

        return (
            action_kind,
            target_id,
            training_levels,
            rng_seed,
            target_guest,
            troop_recruitment_quote,
            action_spec,
        )

    def _assemble_plan(self) -> MaintenancePlan:
        assessments = tuple(self.candidate_assessments)
        selected_assessment = select_candidate_assessment(
            self.candidate_groups,
            assessments=assessments,
            context=self.context,
            optimization_bias=self.development_plan.optimization_bias,
            resource_barrier_group_indexes=self.resource_barrier_group_indexes,
            resource_recovery_group_indexes=self.resource_recovery_group_indexes,
        )
        intent = None if selected_assessment is None else selected_assessment.intent
        (
            action_kind,
            target_id,
            training_levels,
            rng_seed,
            target_guest,
            troop_recruitment_quote,
            action_spec,
        ) = self._resolve_selected_intent_metadata(intent)

        target_reference_selection, target_calibration_route = (
            (None, None) if intent is None else self.target_context_by_business_key[intent.business_key]
        )
        selected_medicine_quote = self.medicine_quote if action_kind == "guest_healing" else None
        virtual_projection_pools = (
            None
            if not self.virtual_asset_policy
            else (
                _VirtualProjectionPools(
                    skill_books=self.virtual_skill_books,
                    skills=self.virtual_skills,
                    gear_templates=self.virtual_gear_templates,
                    inventory_templates=self.virtual_inventory_templates,
                    rare_inventory_quantity_today=self.rare_inventory_quantity_today,
                )
                if self.virtual_pool_stage is None or self.virtual_pool_stage.materialized
                else None
            )
        )

        preserve_cycle_schedule = self.scheduled_cycle_slot_due and not self.profile_due
        domain_retry_at = (
            _domain_retry_at(
                profile=self.profile,
                domain_availability=self.domain_availability,
                now=self.planned_at,
            )
            if self.trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
            else None
        )
        next_growth_at_after_no_action = _next_v2_growth_at(
            profile=self.profile,
            trigger_policy=self.trigger_policy,
            growth_policy=self.growth_policy,
            context=self.context,
            prestige_band=str(self.profile.current_prestige_band),
            now=self.planned_at,
            preserve_current_schedule=preserve_cycle_schedule,
        )
        if domain_retry_at is not None:
            next_growth_at_after_no_action = domain_retry_at
        next_growth_at_after = next_growth_at_after_no_action
        if intent is not None and selected_assessment is not None and selected_assessment.allowed:
            next_growth_at_after = _next_v2_growth_at(
                profile=self.profile,
                trigger_policy=self.trigger_policy,
                growth_policy=self.growth_policy,
                context=self.context,
                prestige_band=(
                    intent.target_prestige_band
                    if intent.target_prestige_band != str(self.profile.current_prestige_band)
                    else str(self.profile.current_prestige_band)
                ),
                now=self.planned_at,
                preserve_current_schedule=preserve_cycle_schedule,
            )

        assert self.routing.revision is not None
        generation_coverage_kinds = tuple(
            kind for kind in _ORDINARY_CYCLE_COVERAGE_KINDS if kind in self.candidate_generation_coverage_kinds
        )
        effective_cycle_pacing = (
            self.archetype_pacing if self.virtual_asset_policy and not self.arena_acceleration else None
        )
        tech_rejections = tuple(sorted(self.technology_candidate_rejections.items()))
        troop_rejections = tuple(sorted(self.troop_candidate_rejections.items()))

        precondition_digest = _maintenance_precondition_digest(
            profile=self.profile,
            manor=self.manor,
            target_guest=target_guest,
            trigger_policy=self.trigger_policy,
            planned_at=self.planned_at,
            routing_revision=int(self.routing.revision),
            development_plan=self.development_plan,
            reference_snapshot_version=self.reference_snapshot_version,
            control_snapshot_digest=self.control_snapshot_digest,
            reference_selection=self.reference_selection,
            target_reference_selection=target_reference_selection,
            strength_before=self.strength_before,
            budget_entries=self.budget_entries,
            resource_production_deltas=self.resource_production_deltas,
            forced_settlement_decision=self.forced_settlement_decision,
            salary_quote=self.salary_quote,
            resource_planning_snapshot=self.resource_planning_snapshot,
            intent=intent,
            action_kind=action_kind,
            target_id=target_id,
            training_levels=training_levels,
            rng_seed=rng_seed,
            troop_recruitment_quote=troop_recruitment_quote,
            medicine_quote=selected_medicine_quote,
            action_spec=action_spec,
            candidate_assessments=assessments,
            gear_items=self.gear_items,
            warehouse_items=self.warehouse_items,
            troop_counts=self.troop_counts,
            calibration_route=self.calibration_route,
            target_calibration_route=target_calibration_route,
            minimum_guest_count=self.minimum_guest_count,
            minimum_guest_level=self.minimum_guest_level,
            guest_rarity_cap=self.guest_rarity_cap,
            max_guest_level_step=self.max_guest_level_step,
            arena_growth_objective=self.arena_growth_objective,
            ordinary_guest_count_target=self.ordinary_guest_count_target,
            next_growth_at_after=next_growth_at_after,
            next_growth_at_after_no_action=next_growth_at_after_no_action,
            cycle_covered_action_kinds=self.cycle_covered_action_kinds,
            cycle_action_kind_counts=self.cycle_action_kind_counts,
            cycle_action_attempt_counts=self.cycle_action_attempt_counts,
            cycle_coverage_debt=self.cycle_coverage_debt,
            cycle_pacing=effective_cycle_pacing,
            economic_recovery_mode=self.economic_recovery_mode,
            candidate_exclusions=self.candidate_exclusions,
            candidate_generation_coverage_kinds=generation_coverage_kinds,
            candidate_pool_cooldown_kinds=self.candidate_pool_cooldown_kinds,
            technology_candidate_rejections=tech_rejections,
            troop_candidate_rejections=troop_rejections,
        )
        return MaintenancePlan(
            profile_id=int(self.profile.id),
            manor_id=int(self.manor.id),
            expected_sequence=int(self.profile.maintenance_sequence),
            trigger_policy=self.trigger_policy,
            planned_at=self.planned_at,
            routing_revision=int(self.routing.revision),
            engine_version=int(self.profile.engine_version),
            rng_version=int(self.profile.rng_version),
            plan_schema_version=int(self.profile.plan_schema_version),
            policy_version=int(self.profile.policy_version),
            policy_checksum=str(self.profile.policy_checksum),
            development_plan=self.development_plan,
            growth_policy=self.growth_policy,
            profile_state=str(self.profile.state),
            region=str(self.manor.region),
            current_prestige_band=str(self.profile.current_prestige_band),
            reference_snapshot_version=self.reference_snapshot_version,
            control_snapshot_digest=self.control_snapshot_digest,
            reference_selection=self.reference_selection,
            target_reference_selection=target_reference_selection,
            strength_before=self.strength_before,
            strength_budget_entries_before=self.budget_entries,
            resource_production_deltas=self.resource_production_deltas,
            forced_settlement_decision=self.forced_settlement_decision,
            salary_quote=self.salary_quote,
            resource_planning_snapshot=self.resource_planning_snapshot,
            last_strength_increase_at_before=self.profile.last_strength_increase_at,
            next_growth_at_before=self.profile.next_growth_at,
            next_growth_at_after=next_growth_at_after,
            next_growth_at_after_no_action=next_growth_at_after_no_action,
            action_kind=action_kind,
            target_id=target_id,
            training_levels=training_levels,
            rng_seed=rng_seed,
            troop_recruitment_quote=troop_recruitment_quote,
            medicine_quote=selected_medicine_quote,
            action_spec=action_spec,
            precondition_digest=precondition_digest,
            intent=intent,
            candidate_assessments=assessments,
            calibration_route=self.calibration_route,
            target_calibration_route=target_calibration_route,
            minimum_guest_count=self.minimum_guest_count,
            minimum_guest_level=self.minimum_guest_level,
            guest_rarity_cap=self.guest_rarity_cap,
            max_guest_level_step=self.max_guest_level_step,
            arena_growth_objective=self.arena_growth_objective,
            ordinary_guest_count_target=self.ordinary_guest_count_target,
            arena_excluded_training_guest_ids=tuple(
                dict.fromkeys(int(value) for value in self.arena_excluded_training_guest_ids)
            ),
            cycle_covered_action_kinds=self.cycle_covered_action_kinds,
            cycle_action_kind_counts=self.cycle_action_kind_counts,
            cycle_action_attempt_counts=self.cycle_action_attempt_counts,
            cycle_coverage_debt=self.cycle_coverage_debt,
            cycle_pacing=effective_cycle_pacing,
            economic_recovery_mode=self.economic_recovery_mode,
            candidate_exclusions=self.candidate_exclusions,
            candidate_generation_coverage_kinds=generation_coverage_kinds,
            candidate_pool_cooldown_kinds=self.candidate_pool_cooldown_kinds,
            technology_candidate_rejections=tech_rejections,
            troop_candidate_rejections=troop_rejections,
            scheduled_cycle_slot_due=bool(self.scheduled_cycle_slot_due),
            domain_availability=self.domain_availability,
            virtual_projection_pools=virtual_projection_pools,
            planning_snapshot=self.planning_snapshot,
        )


def _build_v2_maintenance_plan_from_profile(
    *,
    profile: BotProfile,
    manor: Manor,
    routing: RuntimeRoutingSnapshot,
    trigger_policy: MaintenanceTriggerPolicy,
    planned_at: datetime,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    guest_rarity_cap: str | None,
    max_guest_level_step: int | None,
    arena_growth_objective: ArenaGrowthObjective | None,
    arena_excluded_training_guest_ids: tuple[int, ...] = (),
    cycle_covered_action_kinds: tuple[str, ...] = (),
    cycle_action_kind_counts: tuple[tuple[str, int], ...] = (),
    cycle_action_attempt_counts: tuple[tuple[str, int], ...] = (),
    cycle_coverage_debt: tuple[tuple[str, int], ...] = (),
    cycle_pacing: ArchetypePacing | None = None,
    cycle_guest_count_target: int | None = None,
    cycle_guest_count_target_frozen: bool = False,
    candidate_exclusions: tuple[str, ...] = (),
    candidate_pool_cooldown_kinds: tuple[str, ...] = (),
    scheduled_cycle_slot_due: bool = False,
    planning_snapshot: _MaintenancePlanningSnapshot | None = None,
    frozen_control_snapshot_digest: str | None = None,
) -> MaintenancePlan:
    return _V2MaintenancePlanner(
        profile=profile,
        manor=manor,
        routing=routing,
        trigger_policy=trigger_policy,
        planned_at=planned_at,
        minimum_guest_count=minimum_guest_count,
        minimum_guest_level=minimum_guest_level,
        guest_rarity_cap=guest_rarity_cap,
        max_guest_level_step=max_guest_level_step,
        arena_growth_objective=arena_growth_objective,
        arena_excluded_training_guest_ids=arena_excluded_training_guest_ids,
        cycle_covered_action_kinds=cycle_covered_action_kinds,
        cycle_action_kind_counts=cycle_action_kind_counts,
        cycle_action_attempt_counts=cycle_action_attempt_counts,
        cycle_coverage_debt=cycle_coverage_debt,
        cycle_pacing=cycle_pacing,
        cycle_guest_count_target=cycle_guest_count_target,
        cycle_guest_count_target_frozen=cycle_guest_count_target_frozen,
        candidate_exclusions=candidate_exclusions,
        candidate_pool_cooldown_kinds=candidate_pool_cooldown_kinds,
        scheduled_cycle_slot_due=scheduled_cycle_slot_due,
        planning_snapshot=planning_snapshot,
        frozen_control_snapshot_digest=frozen_control_snapshot_digest,
    ).build()


@record_maintenance_stage(STAGE_PROFILE_PLAN_REVALIDATION)
def build_virtual_player_v2_maintenance_plan(
    profile_id: int,
    *,
    trigger: MaintenanceTrigger,
    now: datetime | None = None,
    admin_requires_due: bool | None = None,
    admin_schedule_disposition: MaintenanceScheduleDisposition | None = None,
    minimum_guest_count: int | None = None,
    minimum_guest_level: int | None = None,
    guest_rarity_cap: str | None = None,
    max_guest_level_step: int | None = None,
    arena_growth_objective: ArenaGrowthObjective | None = None,
    _arena_excluded_training_guest_ids: tuple[int, ...] = (),
    _cycle_covered_action_kinds: tuple[str, ...] = (),
    _cycle_action_kind_counts: tuple[tuple[str, int], ...] = (),
    _cycle_action_attempt_counts: tuple[tuple[str, int], ...] = (),
    _cycle_coverage_debt: tuple[tuple[str, int], ...] = (),
    _cycle_pacing: ArchetypePacing | None = None,
    _cycle_guest_count_target: int | None = None,
    _cycle_guest_count_target_frozen: bool = False,
    _candidate_exclusions: tuple[str, ...] = (),
    _candidate_pool_cooldown_kinds: tuple[str, ...] = (),
    _scheduled_cycle_slot_due: bool = False,
    _routing_snapshot: RuntimeRoutingSnapshot | None = None,
    _external_reconciliation_prechecked: bool = False,
    _planning_snapshot: _MaintenancePlanningSnapshot | None = None,
    _frozen_control_snapshot_digest: str | None = None,
) -> MaintenancePlan:
    """Build a deterministic, read-only V2 maintenance plan."""
    if isinstance(profile_id, bool) or not isinstance(profile_id, int) or profile_id < 1:
        raise ValueError("profile_id must be a positive integer")
    planned_at = now or timezone.now()
    if timezone.is_naive(planned_at):
        raise ValueError("now must be timezone-aware")
    (
        objective_minimum_count,
        objective_minimum_level,
        objective_rarity_cap,
        objective_max_step,
    ) = _growth_parameters_from_objective(
        arena_growth_objective,
        minimum_guest_count=minimum_guest_count,
        minimum_guest_level=minimum_guest_level,
        guest_rarity_cap=guest_rarity_cap,
        max_guest_level_step=max_guest_level_step,
    )
    normalized_minimum_count = _normalize_optional_non_negative_int(
        objective_minimum_count,
        field="minimum_guest_count",
    )
    normalized_minimum_level = _normalize_optional_positive_int(
        objective_minimum_level,
        field="minimum_guest_level",
    )
    normalized_max_step = _normalize_optional_positive_int(
        objective_max_step,
        field="max_guest_level_step",
    )
    recruitment_rarity_cap = _normalize_recruitment_rarity_cap(objective_rarity_cap)
    trigger_policy = maintenance_trigger_policy(
        trigger,
        admin_requires_due=admin_requires_due,
        admin_schedule_disposition=admin_schedule_disposition,
    )
    if arena_growth_objective is not None and trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION:
        raise ValueError("arena_growth_objective requires arena acceleration")
    if arena_growth_objective is not None and recruitment_rarity_cap != arena_growth_objective.recruitment_rarity_cap:
        arena_growth_objective = replace(
            arena_growth_objective,
            recruitment_rarity_cap=recruitment_rarity_cap,
        )
    if _routing_snapshot is None:
        try:
            routing = resolve_maintenance_hook("read_virtual_player_routing", read_virtual_player_routing)()
        except RuntimeRoutingError as exc:
            raise _V2MaintenanceOutcomeError(
                MaintenanceOutcome.PAUSED,
                "routing_unavailable",
            ) from exc
    else:
        routing = _routing_snapshot
    profile = (
        _planning_snapshot.profile
        if _planning_snapshot is not None
        else BotProfile.objects.select_related("manor").filter(pk=profile_id).first()
    )
    if profile is None:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_missing",
        )
    if not _external_reconciliation_prechecked and profile.id in unresolved_external_reconciliation_profile_ids(
        {profile.id}
    ):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "external_reconciliation_unresolved",
        )
    try:
        return _build_v2_maintenance_plan_from_profile(
            profile=profile,
            manor=profile.manor,
            routing=routing,
            trigger_policy=trigger_policy,
            planned_at=planned_at,
            minimum_guest_count=normalized_minimum_count,
            minimum_guest_level=normalized_minimum_level,
            guest_rarity_cap=recruitment_rarity_cap,
            max_guest_level_step=normalized_max_step,
            arena_growth_objective=arena_growth_objective,
            arena_excluded_training_guest_ids=_arena_excluded_training_guest_ids,
            cycle_covered_action_kinds=_cycle_covered_action_kinds,
            cycle_action_kind_counts=_cycle_action_kind_counts,
            cycle_action_attempt_counts=_cycle_action_attempt_counts,
            cycle_coverage_debt=_cycle_coverage_debt,
            cycle_pacing=_cycle_pacing,
            cycle_guest_count_target=_cycle_guest_count_target,
            cycle_guest_count_target_frozen=_cycle_guest_count_target_frozen,
            candidate_exclusions=_candidate_exclusions,
            candidate_pool_cooldown_kinds=_candidate_pool_cooldown_kinds,
            scheduled_cycle_slot_due=_scheduled_cycle_slot_due,
            planning_snapshot=_planning_snapshot,
            frozen_control_snapshot_digest=_frozen_control_snapshot_digest,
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
