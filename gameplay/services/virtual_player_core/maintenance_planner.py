"""虚拟玩家 V2 单账号维护规划构建器。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from django.utils import timezone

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
from .asset_policy import filter_virtual_building_focuses, resolve_virtual_technology_focuses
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
    if routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            f"maintenance_mode_{routing.maintenance_mode.value}",
        )
    if not routing.persisted or routing.revision is None:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "routing_not_persisted",
        )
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
    profile_due = trigger_policy.is_due(
        next_growth_at=profile.next_growth_at,
        now=planned_at,
    )
    if (
        trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION
        and not profile_due
        and not scheduled_cycle_slot_due
    ):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_not_due",
        )
    if profile.manor_id != manor.id:
        raise V2MaintenanceError("profile Manor changed during maintenance planning")
    if planning_snapshot is not None and (
        int(planning_snapshot.profile.id) != int(profile.id) or int(planning_snapshot.profile.manor_id) != int(manor.id)
    ):
        raise V2MaintenanceError("maintenance planning snapshot identity changed")
    growth_control_snapshot, growth_control_snapshot_preloaded = _preloaded_growth_control_snapshot(
        planning_snapshot,
        region=str(manor.region),
        prestige_band=str(profile.current_prestige_band),
    )
    cycle_covered_action_kinds = tuple(
        dict.fromkeys(str(value).strip() for value in cycle_covered_action_kinds if str(value).strip())
    )
    cycle_action_kind_counts = _normalize_cycle_action_kind_counts(cycle_action_kind_counts)
    cycle_action_attempt_counts = _normalize_cycle_action_kind_counts(cycle_action_attempt_counts)
    cycle_coverage_debt = _normalize_cycle_coverage_debt(cycle_coverage_debt)
    if type(cycle_guest_count_target_frozen) is not bool:
        raise V2MaintenanceError("cycle_guest_count_target_frozen must be a boolean")
    if cycle_guest_count_target_frozen and trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED:
        raise V2MaintenanceError("frozen ordinary guest count target requires scheduled maintenance")
    ordinary_guest_count_target = (
        _normalize_ordinary_guest_count_target(cycle_guest_count_target)
        if cycle_guest_count_target_frozen
        else (
            _normalize_ordinary_guest_count_target(int(getattr(profile, "guest_count_target", 0) or 0))
            if trigger_policy.trigger is MaintenanceTrigger.SCHEDULED and int(profile.policy_version) == 2
            else None
        )
    )
    if cycle_pacing is not None and not isinstance(cycle_pacing, ArchetypePacing):
        raise V2MaintenanceError("cycle_pacing must be an ArchetypePacing or None")
    candidate_exclusions = tuple(
        dict.fromkeys(str(value).strip() for value in candidate_exclusions if str(value).strip())
    )
    candidate_pool_cooldown_kinds = tuple(
        kind
        for kind in _ORDINARY_CYCLE_COVERAGE_KINDS
        if kind in {str(value).strip() for value in candidate_pool_cooldown_kinds if str(value).strip()}
    )

    planning_strength = None if planning_snapshot is None else planning_snapshot.strength
    context = _maintenance_context(profile)
    (
        development_plan,
        growth_policy,
        reference_snapshot_version,
        reference_selection,
        calibration_route,
        control_snapshot_digest,
        v2_config,
        resolved_policy_release,
    ) = _resolve_maintenance_policy(
        profile=profile,
        manor=manor,
        routing=routing,
        context=context,
        now=planned_at,
        policy_release=(None if planning_snapshot is None else planning_snapshot.policy_release),
        manor_strength=planning_strength,
        expected_control_digest=frozen_control_snapshot_digest,
        growth_control_snapshot=growth_control_snapshot,
        growth_control_snapshot_preloaded=growth_control_snapshot_preloaded,
    )
    if trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION and not trigger_policy.is_due(
        next_growth_at=profile.next_growth_at,
        now=planned_at,
        arena_bypass_due=growth_policy.arena_acceleration_bypass.due,
    ):
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.INELIGIBLE,
            "profile_not_due",
        )
    virtual_asset_policy = int(profile.policy_version) == 2
    virtual_troop_capacity = (
        virtual_troop_capacity_for_prestige_band(
            policy_payload=resolved_policy_release.payload,
            prestige_band=str(profile.current_prestige_band),
        )
        if virtual_asset_policy
        else None
    )
    virtual_juxianzhuang_target = (
        virtual_juxianzhuang_level_for_prestige_band(
            policy_payload=resolved_policy_release.payload,
            prestige_band=str(profile.current_prestige_band),
        )
        if virtual_asset_policy
        else None
    )
    maintenance_config = load_virtual_player_config()
    v2_policy_config = load_virtual_player_v2_config()

    def _resolve_target_prestige_band(prestige_value: int) -> str | None:
        if v2_policy_config is not None:
            return v2_policy_config.band_for_prestige(int(prestige_value)).name
        return prestige_band_for_value(int(prestige_value), maintenance_config)

    if cycle_pacing is not None and not (
        virtual_asset_policy and trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION
    ):
        raise V2MaintenanceError("cycle pacing is only valid for ordinary policy-2 maintenance")
    archetype_pacing: ArchetypePacing | None = (
        cycle_pacing
        if cycle_pacing is not None
        else (resolve_archetype_pacing(maintenance_config, str(profile.archetype)) if virtual_asset_policy else None)
    )
    virtual_skill_books: tuple[ItemTemplate, ...] = ()
    virtual_skills: tuple[Skill, ...] = ()
    virtual_gear_templates: tuple[GearTemplate, ...] = ()
    virtual_inventory_templates: tuple[ItemTemplate, ...] = ()
    rare_inventory_quantity_today = 0
    if planning_snapshot is None:
        guests = tuple(Guest.objects.filter(manor_id=manor.id).select_related("template").order_by("id"))
        guest_skills = _guest_skills_for_guests(guests)
        guest_skill_keys_by_guest = _guest_skill_keys_by_guest_id(guest_skills)
        strength_before = resolve_maintenance_hook("load_manor_strength_summary", load_manor_strength_summary)(
            manor_id=manor.id,
            guests=guests,
            guest_skill_keys_by_guest=guest_skill_keys_by_guest,
        )
        gear_items = _equipped_gear_items(
            int(manor.id),
            guest_ids=tuple(int(guest.id) for guest in guests),
        )
        buildings = tuple(
            Building.objects.filter(manor_id=manor.id)
            .select_related("building_type")
            .order_by("building_type__key", "id")
        )
        technologies = tuple(PlayerTechnology.objects.filter(manor_id=manor.id).order_by("tech_key", "id"))
        technology_levels = {str(technology.tech_key): int(technology.level) for technology in technologies}
        production_basis = load_resource_production_basis(
            manor,
            retainer_count=(0 if virtual_asset_policy else None),
        )
        paid_guest_ids = None
        warehouse_items = _available_warehouse_items(int(manor.id))
        medicine_items = (
            tuple(item for item in warehouse_items if item.template.effect_type == ItemTemplate.EffectType.MEDICINE)
            if _healable_guests(guests)
            else ()
        )
        skills = None
        inventory_templates = _inventory_templates_for_profile(profile)
    else:
        guests = planning_snapshot.guests
        buildings = planning_snapshot.buildings
        technologies = planning_snapshot.technologies
        technology_levels = {str(technology.tech_key): int(technology.level) for technology in technologies}
        gear_items = planning_snapshot.gear_items
        strength_before = planning_snapshot.strength
        production_basis = planning_snapshot.production_basis
        paid_guest_ids = set(planning_snapshot.paid_guest_ids)
        medicine_items = planning_snapshot.medicine_items
        guest_skills = planning_snapshot.guest_skills
        guest_skill_keys_by_guest = _guest_skill_keys_by_guest_id(guest_skills)
        skills = planning_snapshot.skills
        warehouse_items = planning_snapshot.warehouse_items
        inventory_templates = planning_snapshot.inventory_templates
        virtual_skill_books = planning_snapshot.virtual_skill_books
        virtual_skills = planning_snapshot.virtual_skills
        virtual_gear_templates = planning_snapshot.virtual_gear_templates
        virtual_inventory_templates = planning_snapshot.virtual_inventory_templates
        rare_inventory_quantity_today = planning_snapshot.rare_inventory_quantity_today
        recruitment_pool_silver_costs = planning_snapshot.recruitment_pool_silver_costs
    # Use completed levels immediately, even before an old profile has had
    # its persisted stage repaired by the next maintenance commit.
    effective_growth_stage = max(1, max((int(building.level or 0) for building in buildings), default=1))
    domain_availability = _domain_availability_snapshot(
        buildings=buildings,
        technologies=technologies,
        guests=guests,
    )
    budget_entries = parse_strength_budget_entries(
        profile.strength_budget_entries,
        now=planned_at,
    )
    recruitment_schedule_snapshot = None
    if virtual_asset_policy and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
        if archetype_pacing is None:
            raise V2MaintenanceError("ordinary policy-2 maintenance is missing recruitment pacing")
        recruitment_schedule_snapshot = resolve_virtual_recruitment_schedule_snapshot(
            profile=profile,
            quota_date=timezone.localdate(planned_at),
            prestige=max(0, int(manor.prestige or 0)),
            pacing=archetype_pacing,
        )
    if planning_snapshot is None:
        recruitment_pool_silver_costs = (
            load_virtual_recruitment_pool_silver_costs()
            if virtual_asset_policy and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
            else ()
        )
    recurring_recruitment_silver = (
        virtual_recruitment_daily_silver_cost_for_snapshot(
            snapshot=recruitment_schedule_snapshot,
            pool_silver_costs=recruitment_pool_silver_costs,
        )
        if recruitment_schedule_snapshot is not None
        else 0
    )
    resource_planning_snapshot, forced_settlement_decision = build_resource_planning_snapshot(
        manor=manor,
        guests=guests,
        paid_guest_ids=paid_guest_ids,
        planned_at=planned_at,
        production_basis=production_basis,
        forced_settlement_budget=parse_forced_settlement_budget(
            profile.forced_settlement_daily_budget,
        ),
        current_grain=_warehouse_grain_quantity_from_snapshot(
            manor,
            warehouse_items,
        ),
        protect_salary_runway=not virtual_asset_policy,
        recurring_silver_outflow_daily=recurring_recruitment_silver,
        salary_scale=(VIRTUAL_PLAYER_SALARY_SCALE if virtual_asset_policy else (1, 1)),
        salary_enabled=not virtual_asset_policy,
    )
    resource_production_deltas = resource_planning_snapshot.production_deltas
    salary_quote = resource_planning_snapshot.current_salary_quote
    salary_shortfall = resource_planning_snapshot.salary_shortfall
    arena_acceleration = trigger_policy.trigger is MaintenanceTrigger.ARENA_ACCELERATION
    current_juxian_level = max(
        (
            int(building.level or 0)
            for building in buildings
            if str(building.building_type.key) == BuildingKeys.JUXIAN_ZHUANG
        ),
        default=0,
    )
    prestige_building_priority_required = bool(
        virtual_asset_policy
        and not arena_acceleration
        and virtual_juxianzhuang_target is not None
        and current_juxian_level < int(virtual_juxianzhuang_target)
    )
    healing_intent, healing_guest, medicine_quote = resolve_maintenance_hook(
        "_guest_healing_candidate", _guest_healing_candidate
    )(
        manor=manor,
        prestige_band=str(profile.current_prestige_band),
        strength_before=strength_before,
        context=context,
        guests=guests,
        medicine_items=medicine_items,
        guest_skill_keys_by_guest=guest_skill_keys_by_guest,
    )
    # Arena acceleration without a durable reserve objective must not receive
    # the replenishment-only instant/free rules.
    arena_replenishment = bool(arena_acceleration and virtual_asset_policy and arena_growth_objective is not None)
    arena_below_power_floor_initial = bool(
        arena_replenishment
        and arena_growth_objective is not None
        and int(arena_growth_objective.selected_power_before) < int(arena_growth_objective.selected_power_lower_bound)
    )
    arena_quality_roster_upgrade_target: int | None = None
    arena_quality_roster_upgrade_pending = False
    if (
        arena_below_power_floor_initial
        and minimum_guest_count is not None
        and guest_rarity_cap is not None
        and guest_rarity_cap in _GUEST_RARITY_RANK
    ):
        effective_cap_rank = min(_GUEST_RARITY_RANK[guest_rarity_cap], _GUEST_RARITY_RANK["purple"])
        if effective_cap_rank > _GUEST_RARITY_RANK["gray"]:
            # 上限 5 名高阶主力，与满级 5 级结义林防俘容量精确对齐，既保高段位竞技场战力又防地图刷将。
            arena_quality_roster_upgrade_target = min(int(minimum_guest_count), 5)
            qualified_core_count = sum(
                1 for guest in guests if _GUEST_RARITY_RANK.get(str(guest.rarity), -1) >= effective_cap_rank
            )
            arena_quality_roster_upgrade_pending = qualified_core_count < arena_quality_roster_upgrade_target
    (
        guest_recruitment_intent,
        guest_recruitment_spec,
        recruited_guest_powers,
    ) = _guest_recruitment_candidate(
        manor=manor,
        prestige_band=str(profile.current_prestige_band),
        strength_before=strength_before,
        context=context,
        development_plan=development_plan,
        minimum_guest_count=minimum_guest_count,
        recruitment_rarity_cap=guest_rarity_cap,
        guests=guests,
        max_quantity=(1 if int(profile.policy_version) == 2 and arena_acceleration else None),
        allow_instant_recruitment=arena_acceleration,
        prefer_cap_rarity=arena_replenishment,
        target_high_rarity_count=(
            arena_quality_roster_upgrade_target if arena_quality_roster_upgrade_pending else None
        ),
    )
    quantity_target_pending = minimum_guest_count is not None and len(guests) < int(minimum_guest_count)
    arena_roster_recruitment_pending = quantity_target_pending or (
        arena_quality_roster_upgrade_pending and guest_recruitment_intent is not None
    )
    quantity_phase = quantity_target_pending and guest_recruitment_intent is not None
    # Policy v2 treats healing as an independent roster sweep.  It must never
    # occupy a scheduled or arena action slot.
    if virtual_asset_policy and (trigger_policy.trigger is MaintenanceTrigger.SCHEDULED or arena_acceleration):
        healing_intent = None
        healing_guest = None
        medicine_quote = None
    configured_technology_focuses = tuple(
        dict.fromkeys(
            (
                *(archetype_pacing.technology_targets if archetype_pacing is not None else ()),
                *development_plan.technology_focuses,
            )
        )
    )
    if virtual_asset_policy:
        resolved_technology_focuses = resolve_virtual_technology_focuses(
            configured_technology_focuses,
            troop_classes=(troop_class for troop_class, _ratio in development_plan.troop_mix),
        )
    else:
        resolved_technology_focuses = configured_technology_focuses
    technology_candidate_rejections: dict[str, str] = {}
    troop_candidate_rejections: dict[str, str] = {}
    technology_budget_quotes = (
        resolve_maintenance_hook("_technology_upgrade_quotes", _technology_upgrade_quotes)(
            manor=manor,
            development_plan=development_plan,
            technologies=technologies,
            technology_focuses=resolved_technology_focuses,
            rejection_reasons=technology_candidate_rejections,
        )
        if virtual_asset_policy and not arena_acceleration
        else ()
    )
    technology_capacity_required = bool(
        technology_budget_quotes and int(technology_budget_quotes[0].silver_cost) > int(manor.silver_capacity or 0)
    )
    growth_guests = (
        _arena_growth_priority_guests(
            tuple(guest for guest in guests if guest.status == GuestStatus.IDLE),
            arena_growth_objective,
            guest_skill_keys_by_guest=guest_skill_keys_by_guest,
        )
        if arena_acceleration
        else guests
    )
    net_grain_rate_per_hour = float(dict(resource_planning_snapshot.production_rates).get(ResourceType.GRAIN, 0.0))
    grain_recovery_required = bool(
        net_grain_rate_per_hour < 0.0
        and resource_planning_snapshot.grain_forecast_24h <= max(0, int(abs(net_grain_rate_per_hour) * 12))
    )
    economic_recovery_mode = bool(
        virtual_asset_policy
        and not arena_acceleration
        and (
            resource_planning_snapshot.silver_liquidity_state in {"critical", "tight"}
            or technology_capacity_required
            or grain_recovery_required
        )
    )
    economic_recovery_focuses = (
        _economic_recovery_building_focuses(
            manor=manor,
            resource_snapshot=resource_planning_snapshot,
            technology_capacity_required=technology_capacity_required,
        )
        if economic_recovery_mode
        else ()
    )
    if virtual_asset_policy and not arena_acceleration and economic_recovery_mode:
        # A liquidity recovery action is a production action, not a second
        # hard budget.  It may bypass growth cadence, but it still must pass
        # the real resource quote and lock-time revalidation.
        resolved_recovery_focuses = set(economic_recovery_focuses)
    else:
        resolved_recovery_focuses = set()
    max_juxian_level = BUILDING_MAX_LEVELS.get(BuildingKeys.JUXIAN_ZHUANG)
    juxian_can_expand = max_juxian_level is None or current_juxian_level < int(max_juxian_level)
    arena_capacity_blocked = bool(
        arena_replenishment
        and int(manor.guest_capacity) <= len(guests)
        and (quantity_target_pending or (arena_quality_roster_upgrade_pending and juxian_can_expand))
    )
    ordinary_capacity_expansion_required = bool(
        virtual_asset_policy
        and not arena_acceleration
        and ordinary_guest_count_target is not None
        and int(manor.guest_capacity) < int(ordinary_guest_count_target)
    )
    ordinary_capacity_focuses: tuple[str, ...] = (
        _capacity_expansion_building_focuses(
            manor=manor,
            development_plan=development_plan,
            buildings=buildings,
            technology_levels=technology_levels,
        )
        if ordinary_capacity_expansion_required
        else ()
    )
    ordinary_capacity_focus_set = frozenset(ordinary_capacity_focuses)
    # Capacity expansion remains the highest-priority building group, while
    # keeping economic recovery / tech / other building slots unblocked when
    # Juxianzhuang is already upgrading or awaiting silver capacity.
    arena_capacity_expansion_required = arena_capacity_blocked
    arena_building_focuses: tuple[str, ...] | None = (
        (BuildingKeys.JUXIAN_ZHUANG,) if arena_capacity_blocked else (() if arena_replenishment else None)
    )
    resolved_building_focuses = (
        arena_building_focuses
        if arena_building_focuses is not None
        else (
            tuple(
                dict.fromkeys(
                    (
                        *ordinary_capacity_focuses,
                        *_resource_aware_building_focuses(
                            manor=manor,
                            resource_snapshot=resource_planning_snapshot,
                            focuses=(
                                *economic_recovery_focuses,
                                *(archetype_pacing.building_targets if archetype_pacing is not None else ()),
                                *development_plan.building_focuses,
                            ),
                            technology_capacity_required=technology_capacity_required,
                        ),
                    )
                )
            )
        )
    )
    if virtual_asset_policy:
        resolved_building_focuses = filter_virtual_building_focuses(resolved_building_focuses)
        if not resolved_building_focuses and arena_building_focuses is None:
            resolved_building_focuses = ("tax_office",)
        if prestige_building_priority_required and arena_building_focuses is None:
            # The published V2 starter snapshot defines the minimum 聚贤庄
            # level for the current prestige band.  Put it first in the
            # building focus list; the candidate group below makes it a real
            # priority while retaining other buildings as fallback work when
            # the prerequisite is locked or unaffordable.
            resolved_building_focuses = (
                BuildingKeys.JUXIAN_ZHUANG,
                *(key for key in resolved_building_focuses if key != BuildingKeys.JUXIAN_ZHUANG),
            )
    troop_counts = (
        ()
        if virtual_asset_policy
        else (
            planning_snapshot.troop_counts
            if planning_snapshot is not None
            else (() if int(manor.retainer_count or 0) <= 0 else _troop_counts_by_key(int(manor.id)))
        )
    )
    projection_config = maintenance_config.get("projection") or {}
    virtual_pool_stage = (
        DeferredCandidateStage(
            "virtual_projection_pools",
            lambda: resolve_maintenance_hook("_load_virtual_projection_pools", _load_virtual_projection_pools)(
                planned_at=planned_at
            ),
        )
        if virtual_asset_policy and planning_snapshot is None
        else None
    )

    def _ensure_virtual_projection_pools() -> None:
        nonlocal virtual_skill_books
        nonlocal virtual_skills
        nonlocal virtual_gear_templates
        nonlocal virtual_inventory_templates
        nonlocal rare_inventory_quantity_today
        if virtual_pool_stage is None:
            return
        pools = virtual_pool_stage.materialize()
        virtual_skill_books = pools.skill_books
        virtual_skills = pools.skills
        virtual_gear_templates = pools.gear_templates
        virtual_inventory_templates = pools.inventory_templates
        rare_inventory_quantity_today = pools.rare_inventory_quantity_today

    candidate_state = _CandidateGenerationState()
    typed_action_specs: dict[str, MaintenanceActionSpec] = {}
    building_quote_by_id: dict[int, BuildingUpgradeQuote] = {}
    technology_by_key = {str(technology.tech_key): technology for technology in technologies}
    excluded_training_guest_ids = frozenset(int(value) for value in arena_excluded_training_guest_ids)

    def _build_training_stage() -> tuple[
        tuple[DevelopmentIntent, ...],
        dict[str, tuple[Guest, int, int, tuple[tuple[str, int], ...]]],
    ]:
        arena_below_power_floor = bool(
            arena_replenishment
            and arena_growth_objective is not None
            and int(arena_growth_objective.selected_power_before)
            < int(arena_growth_objective.selected_power_lower_bound)
        )
        arena_max_power_gain = (
            max(
                0,
                int(arena_growth_objective.selected_power_upper_bound)
                - int(arena_growth_objective.selected_power_before),
            )
            if arena_below_power_floor and arena_growth_objective is not None
            else None
        )
        return resolve_maintenance_hook("_training_candidates", _training_candidates)(
            manor=manor,
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            context=context,
            development_plan=development_plan,
            minimum_guest_count=(minimum_guest_count if quantity_phase else None),
            minimum_guest_level=minimum_guest_level,
            max_guest_level_step=max_guest_level_step,
            guests=tuple(guest for guest in growth_guests if int(guest.id) not in excluded_training_guest_ids),
            defer_completion=(virtual_asset_policy and not arena_replenishment),
            free_subsidy=arena_replenishment,
            allow_exceed_minimum_level=arena_below_power_floor,
            max_power_gain=arena_max_power_gain,
            guest_skill_keys_by_guest=guest_skill_keys_by_guest,
            gear_items=gear_items,
            now=planned_at,
        )

    def _build_skill_stage() -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if virtual_asset_policy:
            _ensure_virtual_projection_pools()
            try:
                return resolve_maintenance_hook(
                    "build_virtual_skill_learning_candidates", build_virtual_skill_learning_candidates
                )(
                    prestige_band=str(profile.current_prestige_band),
                    strength_before=strength_before,
                    development_plan=development_plan,
                    guests=growth_guests,
                    skill_books=virtual_skill_books,
                    skills=virtual_skills,
                    guest_skills=guest_skills,
                    gear_items=gear_items,
                    allow_skill_replacement=True,
                    prioritize_power_gain=arena_replenishment,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("build_skill_learning_candidates", build_skill_learning_candidates)(
            manor_id=int(manor.id),
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            development_plan=development_plan,
            guests=guests,
            guest_skills=guest_skills,
            warehouse_items=warehouse_items,
            skills=skills,
            gear_items=gear_items,
        )

    def _build_equipment_stage() -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if virtual_asset_policy:
            _ensure_virtual_projection_pools()
            try:
                return resolve_maintenance_hook(
                    "build_virtual_equipment_candidates", build_virtual_equipment_candidates
                )(
                    manor_id=int(manor.id),
                    prestige_band=str(profile.current_prestige_band),
                    strength_before=strength_before,
                    development_plan=development_plan,
                    guests=growth_guests,
                    gear_templates=virtual_gear_templates,
                    equipped_items=gear_items,
                    growth_stage=effective_growth_stage,
                    rarity_stage_caps=projection_config.get("gear_max_rarity_by_stage") or {},
                    minimum_rarity_cap=(guest_rarity_cap if arena_replenishment else None),
                    guest_skill_keys_by_guest=guest_skill_keys_by_guest,
                    allow_multi_slot_replacement=True,
                    prioritize_power_gain=arena_replenishment,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("build_equipment_equip_candidates", build_equipment_equip_candidates)(
            manor_id=int(manor.id),
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            development_plan=development_plan,
            growth_stage=effective_growth_stage,
            config=maintenance_config,
            guests=growth_guests,
            gear_items=gear_items,
            warehouse_items=warehouse_items,
            guest_skill_keys_by_guest=guest_skill_keys_by_guest,
        )

    def _build_building_stage() -> tuple[
        tuple[BuildingUpgradeQuote, ...],
        tuple[DevelopmentIntent, ...],
        dict[str, MaintenanceActionSpec],
    ]:
        quotes = resolve_maintenance_hook("_building_upgrade_quotes", _building_upgrade_quotes)(
            manor=manor,
            development_plan=development_plan,
            buildings=buildings,
            technology_levels=technology_levels,
            building_keys=resolved_building_focuses,
        )
        candidates, specs = resolve_maintenance_hook(
            "build_building_upgrade_candidates", build_building_upgrade_candidates
        )(
            manor=manor,
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            development_plan=development_plan,
            quotes=quotes,
            prestige_band_for=_resolve_target_prestige_band,
            building_focuses=resolved_building_focuses,
            defer_completion=(virtual_asset_policy and not arena_replenishment),
            free_subsidy=arena_replenishment,
        )
        return quotes, candidates, specs

    def _build_technology_stage() -> tuple[
        tuple[TechnologyUpgradeQuote, ...],
        tuple[DevelopmentIntent, ...],
        dict[str, MaintenanceActionSpec],
    ]:
        quotes = resolve_maintenance_hook("_technology_upgrade_quotes", _technology_upgrade_quotes)(
            manor=manor,
            development_plan=development_plan,
            technologies=technologies,
            technology_focuses=resolved_technology_focuses,
            rejection_reasons=technology_candidate_rejections,
        )
        candidates, specs = resolve_maintenance_hook(
            "build_technology_upgrade_candidates", build_technology_upgrade_candidates
        )(
            manor=manor,
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            development_plan=development_plan,
            quotes=quotes,
            prestige_band_for=_resolve_target_prestige_band,
            technology_focuses=resolved_technology_focuses,
        )
        return quotes, candidates, specs

    def _build_inventory_stage() -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
        if virtual_asset_policy:
            _ensure_virtual_projection_pools()
            inventory_intent, inventory_spec = resolve_maintenance_hook(
                "build_virtual_inventory_batch_candidate", build_virtual_inventory_batch_candidate
            )(
                manor_id=int(manor.id),
                prestige_band=str(profile.current_prestige_band),
                growth_stage=effective_growth_stage,
                archetype=str(profile.archetype),
                strength_before=strength_before,
                inventory_templates=virtual_inventory_templates,
                config=maintenance_config,
                seed=context.seed(
                    domain="inventory",
                    discriminator={
                        "archetype": str(profile.archetype),
                        "prestige_band": str(profile.current_prestige_band),
                        "maintenance_sequence": int(profile.maintenance_sequence),
                    },
                ),
                rare_count_today=rare_inventory_quantity_today,
                used_keys={str(item.template.key) for item in warehouse_items if int(item.quantity or 0) > 0},
            )
            candidates: tuple[DevelopmentIntent, ...] = () if inventory_intent is None else (inventory_intent,)
            specs: dict[str, MaintenanceActionSpec] = {}
            if inventory_spec is not None and inventory_intent is not None:
                specs[inventory_intent.business_key] = inventory_spec
            return candidates, specs
        return resolve_maintenance_hook(
            "build_inventory_acquisition_candidates", build_inventory_acquisition_candidates
        )(
            manor_id=int(manor.id),
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            inventory_template_keys=profile.inventory_template_keys,
            inventory_cap_config=maintenance_config,
            inventory_templates=inventory_templates,
            warehouse_items=warehouse_items,
        )

    def _build_troop_stage() -> tuple[tuple[DevelopmentIntent, ...], dict[str, TroopRecruitmentQuote]]:
        if virtual_asset_policy:
            try:
                batch_quantity_by_class = {
                    str(troop_class): context.random(
                        domain="troops",
                        discriminator={
                            "purpose": "virtual-batch-quantity",
                            "troop_class": str(troop_class),
                        },
                    ).randint(VIRTUAL_TROOP_BATCH_MIN_QUANTITY, VIRTUAL_TROOP_BATCH_MAX_QUANTITY)
                    for troop_class, _target_weight in development_plan.troop_mix
                }
                return resolve_maintenance_hook("build_virtual_troop_candidates", build_virtual_troop_candidates)(
                    manor=manor,
                    prestige_band=str(profile.current_prestige_band),
                    strength_before=strength_before,
                    development_plan=development_plan,
                    troop_classes=resolve_maintenance_hook("get_troop_classes", get_troop_classes)(),
                    technology_levels=technology_levels,
                    archetype=str(profile.archetype),
                    config=projection_config,
                    batch_quantity_by_class=batch_quantity_by_class,
                    # The virtual path shares the same 8000-man manor capacity
                    # service as real recruitment, bank withdrawal, and battle
                    # returns.  The virtual path additionally counts bank
                    # storage and pending recruitment against its prestige-band
                    # total.  A pending recruitment is counted as reserved
                    # space by the adapter.
                    remaining_troop_capacity=get_virtual_troop_remaining_space(
                        manor,
                        virtual_capacity=(
                            virtual_troop_capacity if virtual_troop_capacity is not None else MANOR_TROOP_CAPACITY
                        ),
                    ),
                    capacity_rejection_reasons=(
                        "troop_prestige_cap_reached",
                        "troop_prestige_cap_below_batch_minimum",
                    ),
                    grain_budget=resolve_maintenance_hook(
                        "_remaining_virtual_troop_grain_budget", _remaining_virtual_troop_grain_budget
                    )(
                        profile_id=int(profile.id),
                        production_budget=resource_planning_snapshot.grain_rate_budget_24h,
                        now=planned_at,
                    ),
                    net_grain_rate_per_hour=net_grain_rate_per_hour,
                    troop_counts=(
                        planning_snapshot.troop_counts
                        if planning_snapshot is not None and planning_snapshot.troop_counts
                        else _troop_counts_by_key(int(manor.id))
                    ),
                    rejection_reasons=troop_candidate_rejections,
                )
            except VirtualCandidatePoolError as exc:
                raise V2MaintenanceError(str(exc)) from exc
        return resolve_maintenance_hook("_troop_recruitment_candidates", _troop_recruitment_candidates)(
            manor=manor,
            prestige_band=str(profile.current_prestige_band),
            strength_before=strength_before,
            development_plan=development_plan,
            troop_counts=troop_counts,
        )

    candidate_stages: dict[str, DeferredCandidateStage[Any]] = {
        "training": DeferredCandidateStage("training", _build_training_stage),
        "skill": DeferredCandidateStage("skill", _build_skill_stage),
        "equipment": DeferredCandidateStage("equipment", _build_equipment_stage),
        "building": DeferredCandidateStage("building", _build_building_stage),
        "technology": DeferredCandidateStage("technology", _build_technology_stage),
        "inventory": DeferredCandidateStage("inventory", _build_inventory_stage),
        "troop": DeferredCandidateStage("troop", _build_troop_stage),
    }
    candidate_stage_coverage_kinds = {
        "training": ("guest",),
        "skill": (SkillLearningActionSpec.action_kind,),
        "equipment": (EquipmentEquipActionSpec.action_kind,),
        "building": (BuildingUpgradeActionSpec.action_kind,),
        "technology": (TechnologyUpgradeActionSpec.action_kind,),
        "inventory": (InventoryAcquisitionActionSpec.action_kind,),
        "troop": (),
    }
    candidate_generation_coverage_kinds: set[str] = set()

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

    def _materialize_candidate_stage(stage_name: str) -> None:
        if candidate_stages[stage_name].materialized:
            return
        result = candidate_stages[stage_name].materialize()
        if stage_name == "training":
            candidates, metadata = result
            candidate_state.training_candidates = candidates
            candidate_state.candidate_metadata.update(metadata)
        elif stage_name == "skill":
            candidates, specs = result
            candidate_state.skill_candidates = candidates
            _merge_action_specs(candidate_state.skill_specs, specs, stage_name=stage_name)
            _merge_action_specs(typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "equipment":
            candidates, specs = result
            candidate_state.equipment_candidates = candidates
            _merge_action_specs(candidate_state.equipment_specs, specs, stage_name=stage_name)
            _merge_action_specs(typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "building":
            quotes, candidates, specs = result
            candidate_state.building_quotes = quotes
            candidate_state.building_candidates = candidates
            _merge_action_specs(candidate_state.building_specs, specs, stage_name=stage_name)
            _merge_action_specs(typed_action_specs, specs, stage_name=stage_name)
            building_quote_by_id.update({int(quote.building_id): quote for quote in quotes})
        elif stage_name == "technology":
            quotes, candidates, specs = result
            candidate_state.technology_quotes = quotes
            candidate_state.technology_candidates = candidates
            _merge_action_specs(candidate_state.technology_specs, specs, stage_name=stage_name)
            _merge_action_specs(typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "inventory":
            candidates, specs = result
            candidate_state.inventory_candidates = candidates
            _merge_action_specs(candidate_state.inventory_specs, specs, stage_name=stage_name)
            _merge_action_specs(typed_action_specs, specs, stage_name=stage_name)
        elif stage_name == "troop":
            candidates, quotes = result
            candidate_state.troop_candidates = candidates
            candidate_state.troop_quotes.update(quotes)
        else:
            raise V2MaintenanceError(f"unknown candidate stage: {stage_name}")
        candidate_generation_coverage_kinds.update(candidate_stage_coverage_kinds.get(stage_name, ()))

    lazy_scheduled_v2 = bool(
        virtual_asset_policy
        and not arena_acceleration
        and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
        # After five lock-time candidate rejections, preserve the existing
        # retry contract by materializing the full candidate universe before
        # the final no-action pass.
        and len(candidate_exclusions) < 5
    )
    if not lazy_scheduled_v2:
        # Keep non-scheduled, arena, legacy, and exhausted-retry planning on
        # the original eager path.  This also makes the first rollout of
        # deferred stages a strictly scoped scheduled-V2 change.
        for stage_name in ("training", "skill", "equipment", "building", "technology", "inventory", "troop"):
            _materialize_candidate_stage(stage_name)

    training_candidates = candidate_state.training_candidates
    candidate_metadata = candidate_state.candidate_metadata
    skill_candidates = candidate_state.skill_candidates
    equipment_candidates = candidate_state.equipment_candidates
    building_candidates = candidate_state.building_candidates
    building_specs = candidate_state.building_specs
    technology_candidates = candidate_state.technology_candidates
    inventory_candidates = candidate_state.inventory_candidates
    troop_candidates = candidate_state.troop_candidates
    troop_quotes = candidate_state.troop_quotes

    def _is_ordinary_capacity_candidate(candidate: DevelopmentIntent) -> bool:
        if not ordinary_capacity_focus_set:
            return False
        spec = building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key in ordinary_capacity_focus_set

    ordinary_capacity_candidates = (
        tuple(candidate for candidate in building_candidates if _is_ordinary_capacity_candidate(candidate))
        if ordinary_capacity_expansion_required
        else ()
    )
    ordinary_capacity_keys = frozenset(candidate.business_key for candidate in ordinary_capacity_candidates)

    def _is_prestige_building_priority_candidate(candidate: DevelopmentIntent) -> bool:
        spec = building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key == BuildingKeys.JUXIAN_ZHUANG

    prestige_building_priority_candidates = (
        tuple(
            candidate
            for candidate in building_candidates
            if (
                prestige_building_priority_required
                and not ordinary_capacity_expansion_required
                and _is_prestige_building_priority_candidate(candidate)
            )
        )
        if prestige_building_priority_required and not ordinary_capacity_expansion_required
        else ()
    )
    prestige_building_priority_keys = frozenset(
        candidate.business_key for candidate in prestige_building_priority_candidates
    )
    excluded_quality_building_keys = prestige_building_priority_keys | ordinary_capacity_keys
    quality_building_candidates = tuple(
        candidate for candidate in building_candidates if candidate.business_key not in excluded_quality_building_keys
    )
    healing_candidates = () if healing_intent is None else (healing_intent,)
    recruitment_candidates = () if guest_recruitment_intent is None else (guest_recruitment_intent,)
    scheduled_quality_candidates = (
        ()
        if lazy_scheduled_v2
        else (
            *training_candidates,
            *quality_building_candidates,
            *technology_candidates,
            *equipment_candidates,
            *skill_candidates,
            *troop_candidates,
            *inventory_candidates,
        )
    )
    if virtual_asset_policy and not arena_acceleration:
        bias_config = (maintenance_config.get("projection") or {}).get("daily_action_bias") or {}
        raw_bias = bias_config.get(str(profile.archetype), {}) if isinstance(bias_config, Mapping) else {}
        if isinstance(raw_bias, Mapping):
            biased_candidates: list[DevelopmentIntent] = []
            for candidate in scheduled_quality_candidates:
                try:
                    multiplier = float(raw_bias.get(candidate.action_kind, 1.0))
                except (TypeError, ValueError):
                    multiplier = 1.0
                multiplier = multiplier if math.isfinite(multiplier) and multiplier > 0 else 1.0
                biased_candidates.append(
                    replace(
                        candidate,
                        utility_score=max(0.001, float(candidate.utility_score) * multiplier),
                    )
                )
            scheduled_quality_candidates = tuple(biased_candidates)

    def _is_economic_recovery_candidate(candidate: DevelopmentIntent) -> bool:
        if not economic_recovery_mode:
            return False
        if technology_capacity_required and candidate.action_kind == TechnologyUpgradeActionSpec.action_kind:
            return True
        if candidate.action_kind != BuildingUpgradeActionSpec.action_kind:
            return False
        spec = building_specs.get(candidate.business_key)
        return isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key in resolved_recovery_focuses

    economic_recovery_candidates = tuple(
        candidate for candidate in scheduled_quality_candidates if _is_economic_recovery_candidate(candidate)
    )
    if economic_recovery_candidates:
        economic_recovery_candidates = _prioritize_economic_recovery_candidates(
            candidates=economic_recovery_candidates,
            specs=building_specs,
            buildings=buildings,
            technology_levels=technology_levels,
            focus_order=economic_recovery_focuses,
            technology_capacity_required=technology_capacity_required,
        )
    scheduled_quality_groups: tuple[tuple[DevelopmentIntent, ...], ...] = (
        (economic_recovery_candidates,) if economic_recovery_mode and economic_recovery_candidates else ()
    ) + (
        tuple(
            candidate for candidate in scheduled_quality_candidates if not _is_economic_recovery_candidate(candidate)
        ),
    )
    minimum_priority_kinds: tuple[str, ...] = ()
    if virtual_asset_policy and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED:
        covered = {_ordinary_cycle_coverage_kind(str(action_kind)) for action_kind in cycle_covered_action_kinds}
        cycle_action_attempt_counts_by_kind = dict(cycle_action_attempt_counts)
        cycle_coverage_debt_by_kind = dict(cycle_coverage_debt)
        minimum_priority_kinds = (
            _minimum_priority_action_kinds(
                attempt_counts=cycle_action_attempt_counts_by_kind,
                coverage_debt=cycle_coverage_debt_by_kind,
            )
            if scheduled_cycle_slot_due
            else ()
        )
        # A virtual inventory batch is a once-per-cycle action.  The durable
        # cycle is the source of truth, so do not regenerate it after the first
        # committed batch even if the profile remains due for another slot.
        scheduled_quality_candidates = tuple(
            candidate
            for candidate in scheduled_quality_candidates
            if not (
                candidate.action_kind == InventoryAcquisitionActionSpec.action_kind and candidate.action_kind in covered
            )
        )
        if covered or minimum_priority_kinds:
            coverage_order = _ORDINARY_CYCLE_COVERAGE_KINDS
            coverage_order_set = set(coverage_order)
            candidates_by_kind = {
                kind: tuple(
                    candidate
                    for candidate in scheduled_quality_candidates
                    if _ordinary_cycle_coverage_kind(candidate.action_kind) == kind
                    and not (economic_recovery_mode and _is_economic_recovery_candidate(candidate))
                )
                for kind in coverage_order
            }
            minimum_priority_kind_set = set(minimum_priority_kinds)
            minimum_priority_groups = tuple(
                candidates_by_kind[kind] for kind in minimum_priority_kinds if candidates_by_kind[kind]
            )
            if minimum_priority_kinds:
                fallback_group = (
                    tuple(
                        candidate
                        for candidate in scheduled_quality_candidates
                        if _ordinary_cycle_coverage_kind(candidate.action_kind) not in minimum_priority_kind_set
                        and not _is_economic_recovery_candidate(candidate)
                    )
                    if not economic_recovery_mode
                    else ()
                )
                ordered_groups = (
                    *((economic_recovery_candidates,) if economic_recovery_candidates else ()),
                    *minimum_priority_groups,
                    fallback_group,
                )
            else:
                uncovered_groups = tuple(
                    candidates_by_kind[kind]
                    for kind in coverage_order
                    if kind not in covered and kind not in minimum_priority_kind_set and candidates_by_kind[kind]
                )
                covered_group = tuple(
                    candidate
                    for candidate in scheduled_quality_candidates
                    if (
                        _ordinary_cycle_coverage_kind(candidate.action_kind) in covered
                        and _ordinary_cycle_coverage_kind(candidate.action_kind) not in minimum_priority_kind_set
                    )
                    or _ordinary_cycle_coverage_kind(candidate.action_kind) not in coverage_order_set
                )
                if economic_recovery_mode:
                    covered_group = tuple(
                        candidate for candidate in covered_group if not _is_economic_recovery_candidate(candidate)
                    )
                ordered_groups = (
                    *((economic_recovery_candidates,) if economic_recovery_candidates else ()),
                    *uncovered_groups,
                    covered_group,
                )
            scheduled_quality_candidates = tuple(candidate for group in ordered_groups for candidate in group)
            scheduled_quality_groups = tuple(group for group in ordered_groups if group)
    if prestige_building_priority_candidates:
        scheduled_quality_groups = (prestige_building_priority_candidates, *scheduled_quality_groups)
    arena_quality_candidates = (
        (
            *(building_candidates if arena_replenishment and not arena_capacity_expansion_required else ()),
            *training_candidates,
            *equipment_candidates,
            *skill_candidates,
        )
        if virtual_asset_policy
        else (*training_candidates, *equipment_candidates)
    )
    # A guest below the arena minimum level is not usable yet.  Keep training
    # in its own priority group so equipment/skill utility cannot consume the
    # slot before the eligibility requirement is met.
    below_minimum_guest_level = bool(
        minimum_guest_level is not None and any(int(guest.level) < int(minimum_guest_level) for guest in growth_guests)
    )
    arena_quality_groups = (
        (
            training_candidates,
            building_candidates if arena_replenishment and not arena_capacity_expansion_required else (),
            (*equipment_candidates, *skill_candidates),
        )
        if below_minimum_guest_level and training_candidates
        else (arena_quality_candidates,)
    )
    all_generated_candidates = (
        *healing_candidates,
        *recruitment_candidates,
        *ordinary_capacity_candidates,
        *prestige_building_priority_candidates,
        *scheduled_quality_candidates,
    )
    if not lazy_scheduled_v2:
        candidate_generation_coverage_kinds.update(
            _ordinary_cycle_coverage_kind(candidate.action_kind) for candidate in all_generated_candidates
        )
    if candidate_exclusions:
        excluded_keys = set(candidate_exclusions)
        all_generated_candidates = tuple(
            candidate for candidate in all_generated_candidates if candidate.business_key not in excluded_keys
        )
    ordinary_pacing = archetype_pacing if virtual_asset_policy and not arena_acceleration else None
    # V2 虚拟门客默认全员持续自动练功，常规维护中的 training 动作仅对在训门客做 25% 缩时加速，
    # 不应将全员自动挂机计时器误计为并发阻塞导致练功加速永远无法触发。
    active_training_count = (
        0
        if virtual_asset_policy
        else sum(
            1
            for guest in guests
            if (getattr(guest, "training_complete_at", None) is not None and guest.training_complete_at > planned_at)
            or int(getattr(guest, "training_remaining_seconds", 0) or 0) > 0
        )
    )

    def _candidate_resource_costs(candidate: DevelopmentIntent) -> tuple[tuple[str, int], ...]:
        if arena_replenishment and candidate.action_kind in _ARENA_V2_ACTION_KINDS:
            # Arena policy 2 uses a shadow subsidy.  It must not borrow from
            # the normal silver/grain/wage ledger, including the future wage
            # commitment implied by a recruitment action.
            return ()
        if candidate.action_kind == "training":
            return candidate_metadata[candidate.business_key][3]
        if candidate.action_kind == "troop_recruitment":
            quote = troop_quotes.get(candidate.business_key)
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
            # Roster expansion is not charged against a future salary reserve.
            # The independent daily recruitment flow owns its actual silver
            # cost; this action only changes the roster projection.
            return ()
        spec = typed_action_specs.get(candidate.business_key)
        if (
            arena_replenishment
            and isinstance(spec, BuildingUpgradeActionSpec)
            and spec.building_key == BuildingKeys.JUXIAN_ZHUANG
        ):
            return ()
        if isinstance(spec, (BuildingUpgradeActionSpec, TechnologyUpgradeActionSpec)):
            return spec.resource_costs
        return ()

    def _candidate_timing(candidate: DevelopmentIntent) -> tuple[int, str]:
        if arena_replenishment:
            return 0, ""
        if candidate.action_kind == "training":
            guest, levels, _rng_seed, _costs = candidate_metadata[candidate.business_key]
            return int(get_training_duration(guest, levels)), "guest_training"
        spec = typed_action_specs.get(candidate.business_key)
        if isinstance(spec, BuildingUpgradeActionSpec):
            quote = building_quote_by_id.get(int(spec.building_id))
            return (0, "") if quote is None else (int(quote.duration_seconds), "building")
        if isinstance(spec, TechnologyUpgradeActionSpec):
            technology = technology_by_key.get(str(spec.technology_key))
            if technology is None:
                technology = PlayerTechnology(
                    manor=manor,
                    tech_key=str(spec.technology_key),
                    level=int(spec.level_before),
                )
            return int(technology.upgrade_duration()), "technology"
        return 0, ""

    def _candidate_score_payload(
        candidate: DevelopmentIntent,
        *,
        resource_costs: tuple[tuple[str, int], ...],
    ) -> dict[str, Any]:
        completion_seconds, queue_name = _candidate_timing(candidate)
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

    if arena_acceleration:
        if salary_shortfall and not virtual_asset_policy:
            blocked_arena_candidates = (
                *recruitment_candidates,
                *training_candidates,
            )
            candidate_groups = tuple(
                group
                for group in (
                    healing_candidates,
                    equipment_candidates,
                    blocked_arena_candidates,
                )
                if group
            )
        else:
            candidate_groups = tuple(
                group
                for group in (
                    healing_candidates,
                    recruitment_candidates if arena_roster_recruitment_pending else (),
                    building_candidates if arena_capacity_expansion_required else (),
                    *arena_quality_groups,
                )
                if group
            )
    elif salary_shortfall and not virtual_asset_policy:

        def _salary_safe_candidate(candidate: DevelopmentIntent) -> bool:
            if virtual_asset_policy and candidate.action_kind == "troop_recruitment":
                return False
            return candidate.action_kind in _SALARY_SAFE_ACTION_KINDS

        salary_safe_candidates = tuple(
            candidate
            for candidate in (
                *healing_candidates,
                *equipment_candidates,
                *skill_candidates,
                *troop_candidates,
                *inventory_candidates,
            )
            if _salary_safe_candidate(candidate)
        )
        salary_blocked_candidates = tuple(
            candidate for candidate in all_generated_candidates if not _salary_safe_candidate(candidate)
        )
        candidate_groups = tuple(
            group
            for group in (
                healing_candidates,
                salary_safe_candidates,
                salary_blocked_candidates,
            )
            if group
        )
    else:
        candidate_groups = tuple(
            group
            for group in (
                healing_candidates,
                ordinary_capacity_candidates if ordinary_capacity_expansion_required else (),
                recruitment_candidates if quantity_target_pending else (),
                *scheduled_quality_groups,
            )
            if group
        )
    if candidate_exclusions:
        excluded_keys = set(candidate_exclusions)
        candidate_groups = tuple(
            tuple(candidate for candidate in group if candidate.business_key not in excluded_keys)
            for group in candidate_groups
        )
        candidate_groups = tuple(group for group in candidate_groups if group)
    resource_barrier_business_keys = (
        frozenset(
            candidate.business_key
            for group in candidate_groups
            for candidate in group
            if (
                _ordinary_cycle_coverage_kind(candidate.action_kind) in set(minimum_priority_kinds)
                and not _is_economic_recovery_candidate(candidate)
            )
        )
        if virtual_asset_policy and trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
        else frozenset()
    )
    resource_barrier_group_indexes = frozenset(
        group_index
        for group_index, group in enumerate(candidate_groups)
        if any(candidate.business_key in resource_barrier_business_keys for candidate in group)
    )
    resource_recovery_business_keys = frozenset(candidate.business_key for candidate in economic_recovery_candidates)
    resource_recovery_group_indexes = frozenset(
        group_index
        for group_index, group in enumerate(candidate_groups)
        if any(candidate.business_key in resource_recovery_business_keys for candidate in group)
    )

    target_context_by_band: dict[str, tuple[ReferenceSelection, CalibrationRoute | None]] = {}
    target_context_by_business_key: dict[
        str,
        tuple[ReferenceSelection | None, CalibrationRoute | None],
    ] = {}

    def _target_context_for_candidate(
        candidate: DevelopmentIntent,
    ) -> tuple[ReferenceSelection | None, CalibrationRoute | None]:
        transition_distance = abs(
            PRESTIGE_BANDS.index(candidate.source_prestige_band) - PRESTIGE_BANDS.index(candidate.target_prestige_band)
        )
        if transition_distance != 1:
            return None, None
        cached = target_context_by_band.get(candidate.target_prestige_band)
        if cached is not None:
            return cached
        target_growth_control_snapshot, target_growth_control_snapshot_preloaded = _preloaded_growth_control_snapshot(
            planning_snapshot,
            region=str(manor.region),
            prestige_band=candidate.target_prestige_band,
        )
        (
            target_snapshot_version,
            target_selection,
            target_route,
            _target_control_digest,
        ) = _maintenance_reference_for_band(
            config=v2_config,
            release=resolved_policy_release,
            profile=profile,
            routing=routing,
            context=context,
            region=str(manor.region),
            prestige_band=candidate.target_prestige_band,
            now=planned_at,
            manor_strength=strength_before,
            growth_control_snapshot=target_growth_control_snapshot,
            growth_control_snapshot_preloaded=target_growth_control_snapshot_preloaded,
        )
        if target_snapshot_version != reference_snapshot_version:
            raise V2MaintenanceError("source and target maintenance references use different snapshot versions")
        target_context_by_band[candidate.target_prestige_band] = (target_selection, target_route)
        return target_selection, target_route

    # Priority is decided only after every generated candidate has been
    # assessed. A healing intent can still fail the live event cap or resource
    # guard, in which case the selector must be able to fall back to training.
    candidates_for_assessment: Iterable[DevelopmentIntent] = (
        all_generated_candidates if arena_acceleration else (healing_candidates or all_generated_candidates)
    )
    eligible_arena_guest_powers = tuple(
        (
            int(guest.id),
            _guest_arena_power(
                guest,
                force=int(guest.force),
                intellect=int(guest.intellect),
                defense=int(guest.defense_stat),
                agility=int(guest.agility),
                skill_keys=tuple(guest_skill_keys_by_guest.get(int(guest.id), ())),
            ),
        )
        for guest in guests
        if guest.status == GuestStatus.IDLE
    )
    next_recruited_guest_id = max((int(guest.id) for guest in guests), default=0) + 1

    def _arena_candidate_power_projection(
        candidate: DevelopmentIntent,
    ) -> ArenaSelectedPowerProjection | None:
        if (
            not arena_acceleration
            or arena_growth_objective is None
            or not _arena_action_is_allowed(
                candidate,
                virtual_asset_policy=virtual_asset_policy,
                arena_replenishment=arena_replenishment,
                action_spec=typed_action_specs.get(candidate.business_key),
            )
        ):
            return None
        existing_guest_power_after: tuple[int, int] | None = None
        newly_eligible_guest_power: tuple[int, int] | None = None
        added_guest_powers: tuple[int, ...] = ()
        added_guest_id_start: int | None = None
        if candidate.action_kind == "guest_healing":
            if healing_guest is None or medicine_quote is None:
                raise V2MaintenanceError("healing candidate is missing its projection metadata")
            healed_power = _guest_arena_power(
                healing_guest,
                force=int(healing_guest.force),
                intellect=int(healing_guest.intellect),
                defense=int(healing_guest.defense_stat),
                agility=int(healing_guest.agility),
                skill_keys=tuple(guest_skill_keys_by_guest.get(int(healing_guest.id), ())),
            )
            if medicine_quote.status_after == str(GuestStatus.IDLE):
                projected_row = (int(healing_guest.id), healed_power)
                if healing_guest.status == GuestStatus.IDLE:
                    existing_guest_power_after = projected_row
                else:
                    newly_eligible_guest_power = projected_row
        elif candidate.action_kind == "training":
            training_guest = candidate_metadata[candidate.business_key][0]
            current_power = _guest_arena_power(
                training_guest,
                force=int(training_guest.force),
                intellect=int(training_guest.intellect),
                defense=int(training_guest.defense_stat),
                agility=int(training_guest.agility),
                skill_keys=tuple(guest_skill_keys_by_guest.get(int(training_guest.id), ())),
            )
            projected_delta = int(
                candidate.strength_after.components["arena_lineup_power"]
                - candidate.strength_before.components["arena_lineup_power"]
            )
            existing_guest_power_after = (
                int(training_guest.id),
                current_power + projected_delta,
            )
        elif candidate.action_kind == EquipmentEquipActionSpec.action_kind:
            equipment_spec = typed_action_specs.get(candidate.business_key)
            if not isinstance(equipment_spec, EquipmentEquipActionSpec):
                raise V2MaintenanceError("equipment candidate is missing its projection metadata")
            equipment_guest = next(guest for guest in guests if int(guest.id) == int(equipment_spec.guest_id))
            current_power = _guest_arena_power(
                equipment_guest,
                force=int(equipment_guest.force),
                intellect=int(equipment_guest.intellect),
                defense=int(equipment_guest.defense_stat),
                agility=int(equipment_guest.agility),
                skill_keys=tuple(guest_skill_keys_by_guest.get(int(equipment_guest.id), ())),
            )
            projected_delta = int(
                candidate.strength_after.components["arena_lineup_power"]
                - candidate.strength_before.components["arena_lineup_power"]
            )
            existing_guest_power_after = (
                int(equipment_guest.id),
                current_power + projected_delta,
            )
        elif candidate.action_kind == SkillLearningActionSpec.action_kind:
            skill_spec = typed_action_specs.get(candidate.business_key)
            if not isinstance(skill_spec, SkillLearningActionSpec):
                raise V2MaintenanceError("skill candidate is missing its projection metadata")
            skill_guest = next(guest for guest in guests if int(guest.id) == int(skill_spec.guest_id))
            current_power = _guest_arena_power(
                skill_guest,
                force=int(skill_guest.force),
                intellect=int(skill_guest.intellect),
                defense=int(skill_guest.defense_stat),
                agility=int(skill_guest.agility),
                skill_keys=tuple(guest_skill_keys_by_guest.get(int(skill_guest.id), ())),
            )
            projected_delta = int(
                candidate.strength_after.components["arena_lineup_power"]
                - candidate.strength_before.components["arena_lineup_power"]
            )
            existing_guest_power_after = (
                int(skill_guest.id),
                current_power + projected_delta,
            )
        elif candidate.action_kind == GuestRecruitmentActionSpec.action_kind:
            added_guest_powers = recruited_guest_powers
            added_guest_id_start = next_recruited_guest_id
        return project_arena_candidate_selected_power(
            objective=arena_growth_objective,
            profile_id=int(profile.id),
            eligible_guest_powers_before=eligible_arena_guest_powers,
            existing_guest_power_after=existing_guest_power_after,
            newly_eligible_guest_power=newly_eligible_guest_power,
            added_guest_powers=added_guest_powers,
            added_guest_id_start=added_guest_id_start,
        )

    candidate_assessments: list[CandidateAssessment] = []
    if lazy_scheduled_v2:
        quality_stage_order = (
            "training",
            "building",
            "technology",
            "equipment",
            "skill",
            "troop",
            "inventory",
        )
        stage_by_coverage_kind = {
            BuildingUpgradeActionSpec.action_kind: ("building",),
            TechnologyUpgradeActionSpec.action_kind: ("technology",),
            "guest": ("training",),
            EquipmentEquipActionSpec.action_kind: ("equipment",),
            SkillLearningActionSpec.action_kind: ("skill",),
            InventoryAcquisitionActionSpec.action_kind: ("inventory",),
        }
        excluded_candidate_keys = frozenset(candidate_exclusions)
        quality_bias = raw_bias if isinstance(raw_bias, Mapping) else {}

        def _biased_quality_candidate(candidate: DevelopmentIntent) -> DevelopmentIntent:
            try:
                multiplier = float(quality_bias.get(candidate.action_kind, 1.0))
            except (TypeError, ValueError):
                multiplier = 1.0
            multiplier = multiplier if math.isfinite(multiplier) and multiplier > 0 else 1.0
            return replace(
                candidate,
                utility_score=max(0.001, float(candidate.utility_score) * multiplier),
            )

        deferred_prestige_priority_keys: set[str] = set()
        deferred_ordinary_capacity_keys: set[str] = set()

        def _stage_candidates(
            stage_name: str,
            *,
            bypass_cooldown: bool = False,
        ) -> tuple[DevelopmentIntent, ...]:
            if not bypass_cooldown and any(
                kind in candidate_pool_cooldown_kinds for kind in candidate_stage_coverage_kinds.get(stage_name, ())
            ):
                return ()
            _materialize_candidate_stage(stage_name)
            candidates = getattr(candidate_state, f"{stage_name}_candidates")
            return tuple(
                candidate
                for candidate in candidates
                if candidate.business_key not in excluded_candidate_keys
                and candidate.business_key not in deferred_prestige_priority_keys
                and candidate.business_key not in deferred_ordinary_capacity_keys
            )

        def _deferred_group_candidates(group: _DeferredCandidateGroup) -> tuple[DevelopmentIntent, ...]:
            if group.name == "prestige_core_building":
                _materialize_candidate_stage("building")
                priority_candidates: list[DevelopmentIntent] = []
                for candidate in candidate_state.building_candidates:
                    if candidate.business_key in excluded_candidate_keys:
                        continue
                    spec = building_specs.get(candidate.business_key)
                    if isinstance(spec, BuildingUpgradeActionSpec) and spec.building_key == BuildingKeys.JUXIAN_ZHUANG:
                        priority_candidates.append(candidate)
                candidates = tuple(priority_candidates)
                deferred_prestige_priority_keys.update(candidate.business_key for candidate in candidates)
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
                if not ordinary_capacity_focus_set:
                    deferred_ordinary_capacity_keys.update(candidate.business_key for candidate in candidates)
                    return candidates
                capacity_candidates: list[DevelopmentIntent] = []
                for candidate in candidates:
                    building_spec = building_specs.get(candidate.business_key)
                    if (
                        isinstance(building_spec, BuildingUpgradeActionSpec)
                        and building_spec.building_key in ordinary_capacity_focus_set
                    ):
                        capacity_candidates.append(candidate)
                deferred_ordinary_capacity_keys.update(candidate.business_key for candidate in capacity_candidates)
                return tuple(capacity_candidates)
            if group.resource_recovery:
                candidates = tuple(candidate for candidate in candidates if _is_economic_recovery_candidate(candidate))
            resolved: list[DevelopmentIntent] = []
            for candidate in candidates:
                if (
                    group.cycle_filtered
                    and candidate.action_kind == InventoryAcquisitionActionSpec.action_kind
                    and candidate.action_kind in covered
                ):
                    continue
                if group.coverage_kind is not None:
                    if _ordinary_cycle_coverage_kind(candidate.action_kind) != group.coverage_kind:
                        continue
                if group.allowed_coverage_kinds is not None:
                    candidate_coverage_kind = _ordinary_cycle_coverage_kind(candidate.action_kind)
                    if (
                        candidate_coverage_kind in set(_ORDINARY_CYCLE_COVERAGE_KINDS)
                        and candidate_coverage_kind not in group.allowed_coverage_kinds
                    ):
                        continue
                if _ordinary_cycle_coverage_kind(candidate.action_kind) in group.excluded_coverage_kinds:
                    continue
                if group.exclude_recovery and _is_economic_recovery_candidate(candidate):
                    continue
                resolved.append(_biased_quality_candidate(candidate))
            if group.resource_recovery:
                return _prioritize_economic_recovery_candidates(
                    candidates=tuple(resolved),
                    specs=building_specs,
                    buildings=buildings,
                    technology_levels=technology_levels,
                    focus_order=economic_recovery_focuses,
                    technology_capacity_required=technology_capacity_required,
                )
            return tuple(resolved)

        deferred_groups: list[_DeferredCandidateGroup] = [
            _DeferredCandidateGroup(
                name="healing",
                mode="fixed",
                fixed_candidates=healing_candidates,
            ),
        ]
        defer_building_behind_minimum_rotation = bool(
            minimum_priority_kinds and minimum_priority_kinds[0] != BuildingUpgradeActionSpec.action_kind
        )
        if ordinary_capacity_expansion_required and not defer_building_behind_minimum_rotation:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="ordinary_capacity",
                    mode="capacity",
                    stage_names=("building",),
                )
            )
        if prestige_building_priority_required and not ordinary_capacity_expansion_required:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="prestige_core_building",
                    mode="priority",
                    stage_names=("building",),
                )
            )
        if quantity_target_pending:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="recruitment",
                    mode="fixed",
                    fixed_candidates=recruitment_candidates,
                )
            )
        if economic_recovery_mode and not defer_building_behind_minimum_rotation:
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="economic_recovery",
                    mode="recovery",
                    stage_names=("building",),
                    resource_recovery=True,
                )
            )
        if covered or minimum_priority_kinds:
            if minimum_priority_kinds:
                for kind in minimum_priority_kinds:
                    deferred_groups.append(
                        _DeferredCandidateGroup(
                            name=f"minimum:{kind}",
                            mode="coverage",
                            stage_names=stage_by_coverage_kind.get(kind, ()),
                            coverage_kind=kind,
                            cycle_filtered=True,
                            resource_barrier=True,
                            exclude_recovery=economic_recovery_mode,
                        )
                    )
                    if defer_building_behind_minimum_rotation and kind == minimum_priority_kinds[0]:
                        if ordinary_capacity_expansion_required:
                            deferred_groups.append(
                                _DeferredCandidateGroup(
                                    name="ordinary_capacity",
                                    mode="capacity",
                                    stage_names=("building",),
                                )
                            )
                        if economic_recovery_mode:
                            deferred_groups.append(
                                _DeferredCandidateGroup(
                                    name="economic_recovery",
                                    mode="recovery",
                                    stage_names=("building",),
                                    resource_recovery=False,
                                )
                            )
                # Economic recovery is a priority, not an absolute
                # admission gate.  If the recovery/minimum stages produce
                # no candidate (for example, every focused building is at
                # its cap), keep the safe training fallback so a due cycle
                # cannot be committed as a false no-action.  Other quality
                # domains remain deferred while liquidity is tight; their
                # spend is not part of the recovery contract.
                deferred_groups.append(
                    _DeferredCandidateGroup(
                        name="quality_fallback",
                        mode="all",
                        stage_names=(("training",) if economic_recovery_mode else quality_stage_order),
                        cycle_filtered=True,
                        excluded_coverage_kinds=frozenset(minimum_priority_kinds),
                        exclude_recovery=economic_recovery_mode,
                    )
                )
            else:
                deferred_groups.extend(
                    _DeferredCandidateGroup(
                        name=f"uncovered:{kind}",
                        mode="coverage",
                        stage_names=stage_by_coverage_kind.get(kind, ()),
                        coverage_kind=kind,
                        cycle_filtered=True,
                        exclude_recovery=economic_recovery_mode,
                    )
                    for kind in _ORDINARY_CYCLE_COVERAGE_KINDS
                    if kind not in covered
                )
                deferred_groups.append(
                    _DeferredCandidateGroup(
                        name="covered_quality",
                        mode="all",
                        stage_names=quality_stage_order,
                        cycle_filtered=True,
                        exclude_recovery=economic_recovery_mode,
                        allowed_coverage_kinds=frozenset(covered),
                    )
                )
        else:
            # The existing no-coverage path is one utility competition
            # group.  Keep it whole: splitting it into per-domain groups
            # would be a policy change, not a lazy-generation optimization.
            deferred_groups.append(
                _DeferredCandidateGroup(
                    name="quality_fallback",
                    mode="all",
                    stage_names=quality_stage_order,
                    exclude_recovery=economic_recovery_mode,
                )
            )

        materialized_group_candidates: list[tuple[DevelopmentIntent, ...]] = [() for _group in deferred_groups]

        def _refresh_deferred_selection_state() -> None:
            nonlocal candidate_groups, resource_barrier_group_indexes, resource_recovery_group_indexes
            candidate_groups = tuple(materialized_group_candidates)
            resource_barrier_group_indexes = frozenset(
                index for index, group in enumerate(deferred_groups) if group.resource_barrier
            )
            resource_recovery_group_indexes = frozenset(
                index for index, group in enumerate(deferred_groups) if group.resource_recovery
            )
            candidate_keys = [candidate.business_key for group in candidate_groups for candidate in group]
            if len(candidate_keys) != len(set(candidate_keys)):
                raise V2MaintenanceError("deferred candidate groups contain duplicate business keys")

        def _group_assessments(group_index: int) -> tuple[CandidateAssessment, ...]:
            assessment_by_key = {assessment.intent.business_key: assessment for assessment in candidate_assessments}
            return tuple(
                assessment_by_key[candidate.business_key]
                for candidate in materialized_group_candidates[group_index]
                if candidate.business_key in assessment_by_key
            )

        def _resource_barrier_active_through(group_index: int) -> bool:
            resource_reasons = frozenset({"insufficient_resource", "salary_runway_protected"})
            for index, group in enumerate(deferred_groups[: group_index + 1]):
                if not group.resource_barrier:
                    continue
                assessments = _group_assessments(index)
                if assessments and all(
                    not assessment.allowed and resource_reasons.intersection(assessment.rejection_reasons)
                    for assessment in assessments
                ):
                    return True
            return False

        def _has_future_resource_override(group_index: int) -> bool:
            return any(
                group.resource_barrier or group.resource_recovery for group in deferred_groups[group_index + 1 :]
            )

        def _iter_deferred_candidates() -> Iterable[DevelopmentIntent]:
            nonlocal all_generated_candidates
            nonlocal economic_recovery_candidates
            nonlocal ordinary_capacity_candidates
            nonlocal scheduled_quality_candidates
            nonlocal scheduled_quality_groups
            _refresh_deferred_selection_state()
            for group_index, group in enumerate(deferred_groups):
                resolved_candidates = _deferred_group_candidates(group)
                materialized_group_candidates[group_index] = resolved_candidates
                candidate_generation_coverage_kinds.update(
                    _ordinary_cycle_coverage_kind(candidate.action_kind) for candidate in resolved_candidates
                )
                if group.resource_recovery:
                    economic_recovery_candidates = resolved_candidates
                if group.mode == "capacity":
                    ordinary_capacity_candidates = resolved_candidates
                _refresh_deferred_selection_state()
                for candidate in resolved_candidates:
                    yield candidate

                selected = select_candidate_assessment(
                    candidate_groups,
                    assessments=tuple(candidate_assessments),
                    context=context,
                    optimization_bias=development_plan.optimization_bias,
                    resource_barrier_group_indexes=resource_barrier_group_indexes,
                    resource_recovery_group_indexes=resource_recovery_group_indexes,
                )
                if selected is not None and selected.allowed:
                    break
                if group_index == len(deferred_groups) - 1:
                    break
                current_assessments = _group_assessments(group_index)
                resource_reasons = frozenset({"insufficient_resource", "salary_runway_protected"})
                if (
                    group.resource_recovery
                    and current_assessments
                    and all(
                        not assessment.allowed and resource_reasons.intersection(assessment.rejection_reasons)
                        for assessment in current_assessments
                    )
                ):
                    break
                if _resource_barrier_active_through(group_index) and not _has_future_resource_override(group_index):
                    break

            quality_groups = tuple(materialized_group_candidates[1:])
            scheduled_quality_groups = quality_groups
            scheduled_quality_candidates = tuple(candidate for group in quality_groups for candidate in group)
            all_generated_candidates = tuple(
                candidate for group in materialized_group_candidates for candidate in group
            )

        candidates_for_assessment = _iter_deferred_candidates()

    for candidate in candidates_for_assessment:
        target_selection, target_route = _target_context_for_candidate(candidate)
        target_context_by_business_key[candidate.business_key] = (target_selection, target_route)
        rejection_reasons: list[str] = []
        if arena_acceleration and not _arena_action_is_allowed(
            candidate,
            virtual_asset_policy=virtual_asset_policy,
            arena_replenishment=arena_replenishment,
            action_spec=typed_action_specs.get(candidate.business_key),
        ):
            # The trigger allowlist is a hard boundary.  Do not append
            # unrelated resource or strength diagnostics to a candidate that
            # cannot execute on this trigger; this keeps the audit reason
            # deterministic and prevents a future arena-only bypass from
            # accidentally widening the action surface.
            candidate_assessments.append(
                CandidateAssessment(
                    intent=candidate,
                    **_candidate_score_payload(candidate, resource_costs=()),
                    rejection_reasons=("trigger_action_disallowed",),
                )
            )
            continue
        if (
            salary_shortfall
            and not virtual_asset_policy
            and not arena_replenishment
            and candidate.action_kind not in _SALARY_SAFE_ACTION_KINDS
        ):
            rejection_reasons.append("salary_runway_protected")
        (
            resource_costs,
            resources_before_action,
            resources_after_action,
            resource_rejections,
        ) = resource_planning_snapshot.assess_costs(
            _candidate_resource_costs(candidate),
        )
        technology_capacity_exceeded = bool(
            candidate.action_kind == TechnologyUpgradeActionSpec.action_kind
            and dict(resource_costs).get(ResourceType.SILVER, 0) > int(manor.silver_capacity or 0)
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
                (ResourceType.SILVER, int(manor.silver_capacity or 0)),
                (ResourceType.GRAIN, int(manor.grain_capacity or 0)),
            )
            for cost_resource, amount in resource_costs
            if cost_resource == resource
        )
        next_affordable_at = (
            resource_planning_snapshot.next_affordable_at(
                resource_costs,
                now=planned_at,
            )
            if resource_rejections and not storage_capacity_exceeded
            else None
        )
        if technology_resource_reason is not None:
            rejection_reasons.insert(0, technology_resource_reason)
        rejection_reasons.extend(resource_rejections)
        if ordinary_pacing is not None:
            if candidate.action_kind == "training" and active_training_count >= ordinary_pacing.max_parallel_training:
                rejection_reasons.append("archetype_parallel_training_cap")
        arena_power_projection = _arena_candidate_power_projection(candidate)
        projected_selected_power = (
            None if arena_power_projection is None else arena_power_projection.projected_selected_power
        )
        event_power_cap = None
        if arena_power_projection is not None:
            assert arena_growth_objective is not None
            event_power_cap = arena_growth_objective.selected_power_upper_bound
        roster_completion_recruitment = (
            candidate.action_kind == GuestRecruitmentActionSpec.action_kind and quantity_target_pending
        )
        if (
            arena_power_projection is not None
            and event_power_cap is not None
            and arena_power_projection.has_legal_lineup_after
            and arena_power_projection.projected_selected_power > event_power_cap
            and arena_power_projection.projected_selected_power > arena_power_projection.selected_power_before
            and not roster_completion_recruitment
        ):
            # During the quantity phase, the minimum roster is the hard
            # admission target.  Let the bounded recruitment action complete
            # that roster; once it exists, normal event-power validation is
            # restored for quality and lineup-selection actions.
            rejection_reasons.append("event_power_cap")
        if candidate.action_kind == "guest_healing":
            # Healing changes availability/HP but is not a strength-growth
            # action governed by evaluate_controlled_action.
            normalized_rejections = tuple(dict.fromkeys(rejection_reasons))
            candidate_assessments.append(
                CandidateAssessment(
                    intent=candidate,
                    resource_costs=resource_costs,
                    resources_before_action=resources_before_action,
                    resources_after_action=resources_after_action,
                    **_candidate_score_payload(candidate, resource_costs=resource_costs),
                    projected_selected_power=projected_selected_power,
                    event_power_cap=event_power_cap,
                    rejection_reasons=normalized_rejections,
                    next_affordable_at=next_affordable_at,
                    retryable=bool(set(normalized_rejections) & {"insufficient_resource", "salary_runway_protected"}),
                )
            )
            continue
        controlled_decision = evaluate_controlled_action(
            policy=growth_policy,
            intent=candidate,
            now=planned_at,
            last_strength_increase_at=profile.last_strength_increase_at,
        )
        rejection_reasons.extend(reason.value for reason in controlled_decision.skipped_action_reasons)
        normalized_rejections = tuple(dict.fromkeys(rejection_reasons))
        candidate_assessments.append(
            CandidateAssessment(
                intent=candidate,
                resource_costs=resource_costs,
                resources_before_action=resources_before_action,
                resources_after_action=resources_after_action,
                **_candidate_score_payload(candidate, resource_costs=resource_costs),
                controlled_decision=controlled_decision,
                projected_selected_power=projected_selected_power,
                event_power_cap=event_power_cap,
                rejection_reasons=normalized_rejections,
                next_affordable_at=next_affordable_at,
                retryable=bool(
                    set(normalized_rejections)
                    & {
                        "insufficient_resource",
                        "salary_runway_protected",
                        "archetype_parallel_training_cap",
                        "archetype_budget_silver",
                        "archetype_budget_grain",
                    }
                    and not technology_capacity_exceeded
                ),
            )
        )

    assessments = tuple(candidate_assessments)
    selected_assessment = select_candidate_assessment(
        candidate_groups,
        assessments=assessments,
        context=context,
        optimization_bias=development_plan.optimization_bias,
        resource_barrier_group_indexes=resource_barrier_group_indexes,
        resource_recovery_group_indexes=resource_recovery_group_indexes,
    )
    intent = None if selected_assessment is None else selected_assessment.intent
    action_kind = ""
    target_id = None
    training_levels = 0
    rng_seed = None
    target_guest = None
    troop_recruitment_quote = None
    action_spec: MaintenanceActionSpec | None = None
    if intent is not None:
        action_kind = intent.action_kind
        if action_kind == "guest_healing":
            assert healing_guest is not None
            assert medicine_quote is not None
            target_guest = healing_guest
            target_id = int(target_guest.id)
        elif action_kind == "training":
            target_guest, training_levels, rng_seed, _resource_costs = candidate_metadata[intent.business_key]
            target_id = int(target_guest.id)
        elif action_kind == "troop_recruitment":
            troop_recruitment_quote = troop_quotes[intent.business_key]
        elif action_kind == GuestRecruitmentActionSpec.action_kind:
            if guest_recruitment_spec is None or intent.business_key != guest_recruitment_spec.business_key:
                raise V2MaintenanceError("guest recruitment intent does not match its action spec")
            action_spec = guest_recruitment_spec
        elif action_kind in {
            BuildingUpgradeActionSpec.action_kind,
            EquipmentEquipActionSpec.action_kind,
            TechnologyUpgradeActionSpec.action_kind,
            SkillLearningActionSpec.action_kind,
            InventoryAcquisitionActionSpec.action_kind,
        }:
            action_spec = typed_action_specs[intent.business_key]
            if isinstance(
                action_spec,
                (EquipmentEquipActionSpec, SkillLearningActionSpec),
            ):
                target_id = action_spec.guest_id
                target_guest = next(guest for guest in guests if int(guest.id) == target_id)
        else:
            raise V2MaintenanceError(f"unsupported planned maintenance action: {action_kind}")
    target_reference_selection, target_calibration_route = (
        (None, None) if intent is None else target_context_by_business_key[intent.business_key]
    )
    selected_medicine_quote = medicine_quote if action_kind == "guest_healing" else None
    virtual_projection_pools = (
        None
        if not virtual_asset_policy
        else (
            _VirtualProjectionPools(
                skill_books=virtual_skill_books,
                skills=virtual_skills,
                gear_templates=virtual_gear_templates,
                inventory_templates=virtual_inventory_templates,
                rare_inventory_quantity_today=rare_inventory_quantity_today,
            )
            if virtual_pool_stage is None or virtual_pool_stage.materialized
            else None
        )
    )

    preserve_cycle_schedule = scheduled_cycle_slot_due and not profile_due
    domain_retry_at = (
        _domain_retry_at(
            profile=profile,
            domain_availability=domain_availability,
            now=planned_at,
        )
        if trigger_policy.trigger is MaintenanceTrigger.SCHEDULED
        else None
    )
    next_growth_at_after_no_action = _next_v2_growth_at(
        profile=profile,
        trigger_policy=trigger_policy,
        growth_policy=growth_policy,
        context=context,
        prestige_band=str(profile.current_prestige_band),
        now=planned_at,
        preserve_current_schedule=preserve_cycle_schedule,
    )
    if domain_retry_at is not None:
        next_growth_at_after_no_action = domain_retry_at
    next_growth_at_after = next_growth_at_after_no_action
    if intent is not None and selected_assessment is not None and selected_assessment.allowed:
        next_growth_at_after = _next_v2_growth_at(
            profile=profile,
            trigger_policy=trigger_policy,
            growth_policy=growth_policy,
            context=context,
            prestige_band=(
                intent.target_prestige_band
                if intent.target_prestige_band != str(profile.current_prestige_band)
                else str(profile.current_prestige_band)
            ),
            now=planned_at,
            preserve_current_schedule=preserve_cycle_schedule,
        )
    precondition_digest = _maintenance_precondition_digest(
        profile=profile,
        manor=manor,
        target_guest=target_guest,
        trigger_policy=trigger_policy,
        planned_at=planned_at,
        routing_revision=int(routing.revision),
        development_plan=development_plan,
        reference_snapshot_version=reference_snapshot_version,
        control_snapshot_digest=control_snapshot_digest,
        reference_selection=reference_selection,
        target_reference_selection=target_reference_selection,
        strength_before=strength_before,
        budget_entries=budget_entries,
        resource_production_deltas=resource_production_deltas,
        forced_settlement_decision=forced_settlement_decision,
        salary_quote=salary_quote,
        resource_planning_snapshot=resource_planning_snapshot,
        intent=intent,
        action_kind=action_kind,
        target_id=target_id,
        training_levels=training_levels,
        rng_seed=rng_seed,
        troop_recruitment_quote=troop_recruitment_quote,
        medicine_quote=selected_medicine_quote,
        action_spec=action_spec,
        candidate_assessments=assessments,
        gear_items=gear_items,
        warehouse_items=warehouse_items,
        troop_counts=troop_counts,
        calibration_route=calibration_route,
        target_calibration_route=target_calibration_route,
        minimum_guest_count=minimum_guest_count,
        minimum_guest_level=minimum_guest_level,
        guest_rarity_cap=guest_rarity_cap,
        max_guest_level_step=max_guest_level_step,
        arena_growth_objective=arena_growth_objective,
        ordinary_guest_count_target=ordinary_guest_count_target,
        next_growth_at_after=next_growth_at_after,
        next_growth_at_after_no_action=next_growth_at_after_no_action,
        cycle_covered_action_kinds=cycle_covered_action_kinds,
        cycle_action_kind_counts=cycle_action_kind_counts,
        cycle_action_attempt_counts=cycle_action_attempt_counts,
        cycle_coverage_debt=cycle_coverage_debt,
        cycle_pacing=archetype_pacing if virtual_asset_policy and not arena_acceleration else None,
        economic_recovery_mode=economic_recovery_mode,
        candidate_exclusions=candidate_exclusions,
        candidate_generation_coverage_kinds=tuple(
            kind for kind in _ORDINARY_CYCLE_COVERAGE_KINDS if kind in candidate_generation_coverage_kinds
        ),
        candidate_pool_cooldown_kinds=candidate_pool_cooldown_kinds,
        technology_candidate_rejections=tuple(sorted(technology_candidate_rejections.items())),
        troop_candidate_rejections=tuple(sorted(troop_candidate_rejections.items())),
    )
    return MaintenancePlan(
        profile_id=int(profile.id),
        manor_id=int(manor.id),
        expected_sequence=int(profile.maintenance_sequence),
        trigger_policy=trigger_policy,
        planned_at=planned_at,
        routing_revision=int(routing.revision),
        engine_version=int(profile.engine_version),
        rng_version=int(profile.rng_version),
        plan_schema_version=int(profile.plan_schema_version),
        policy_version=int(profile.policy_version),
        policy_checksum=str(profile.policy_checksum),
        development_plan=development_plan,
        growth_policy=growth_policy,
        profile_state=str(profile.state),
        region=str(manor.region),
        current_prestige_band=str(profile.current_prestige_band),
        reference_snapshot_version=reference_snapshot_version,
        control_snapshot_digest=control_snapshot_digest,
        reference_selection=reference_selection,
        target_reference_selection=target_reference_selection,
        strength_before=strength_before,
        strength_budget_entries_before=budget_entries,
        resource_production_deltas=resource_production_deltas,
        forced_settlement_decision=forced_settlement_decision,
        salary_quote=salary_quote,
        resource_planning_snapshot=resource_planning_snapshot,
        last_strength_increase_at_before=profile.last_strength_increase_at,
        next_growth_at_before=profile.next_growth_at,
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
        calibration_route=calibration_route,
        target_calibration_route=target_calibration_route,
        minimum_guest_count=minimum_guest_count,
        minimum_guest_level=minimum_guest_level,
        guest_rarity_cap=guest_rarity_cap,
        max_guest_level_step=max_guest_level_step,
        arena_growth_objective=arena_growth_objective,
        ordinary_guest_count_target=ordinary_guest_count_target,
        arena_excluded_training_guest_ids=tuple(
            dict.fromkeys(int(value) for value in arena_excluded_training_guest_ids)
        ),
        cycle_covered_action_kinds=cycle_covered_action_kinds,
        cycle_action_kind_counts=cycle_action_kind_counts,
        cycle_action_attempt_counts=cycle_action_attempt_counts,
        cycle_coverage_debt=cycle_coverage_debt,
        cycle_pacing=archetype_pacing if virtual_asset_policy and not arena_acceleration else None,
        economic_recovery_mode=economic_recovery_mode,
        candidate_exclusions=candidate_exclusions,
        candidate_generation_coverage_kinds=tuple(
            kind for kind in _ORDINARY_CYCLE_COVERAGE_KINDS if kind in candidate_generation_coverage_kinds
        ),
        candidate_pool_cooldown_kinds=candidate_pool_cooldown_kinds,
        technology_candidate_rejections=tuple(sorted(technology_candidate_rejections.items())),
        troop_candidate_rejections=tuple(sorted(troop_candidate_rejections.items())),
        scheduled_cycle_slot_due=bool(scheduled_cycle_slot_due),
        domain_availability=domain_availability,
        virtual_projection_pools=virtual_projection_pools,
        planning_snapshot=planning_snapshot,
    )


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
