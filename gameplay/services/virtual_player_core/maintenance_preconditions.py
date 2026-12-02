"""虚拟玩家 V2 维护领域可用性快照、前置摘要与策略解析。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from django.db import connection
from django.utils import timezone

from gameplay.models import (
    BotPolicyRelease,
    BotProfile,
    Building,
    InventoryItem,
    Manor,
    PlayerTechnology,
    PlayerTroop,
    VirtualPlayerGrowthControlSnapshot,
)
from gameplay.services.recruitment.recruitment import TroopRecruitmentQuote
from gameplay.services.runtime_configs import CalibrationRoute, RuntimeRoutingSnapshot
from guests.models import GearItem, Guest, GuestRecruitment
from guests.services.health import MedicineUseQuote
from guests.services.salary import SalaryBatchQuote

from .archetype_pacing import ArchetypePacing
from .config import MaintenanceMode, VirtualPlayerV2Config, load_virtual_player_v2_config, policy_checksum
from .contracts import ArenaGrowthObjective, MaintenanceTriggerPolicy, StrengthBudgetEntry
from .economy import ForcedSettlementDecision
from .growth_control import growth_control_reference_selection
from .maintenance_action_specs import EquipmentEquipActionSpec, MaintenanceActionSpec, maintenance_action_spec_payload
from .maintenance_candidate_assessment import CandidateAssessment
from .maintenance_models import V2MaintenanceError, resolve_maintenance_hook
from .maintenance_resources import ResourcePlanningSnapshot
from .maintenance_rules import PrestigeBandGrowthPolicy, parse_prestige_band_growth_policy
from .policy_registry import PolicyRegistryError, get_policy_release
from .projection import DevelopmentIntent, ReferenceSelection, StrengthSummary
from .random_context import RandomContext, canonical_json_bytes
from .reference_snapshots import load_manor_strength_summary
from .strategy import BotDevelopmentPlan, development_plan_catalog_v1, parse_development_plan


def _datetime_payload(value: datetime | None) -> str | None:
    if value is None:
        return None
    if timezone.is_naive(value):
        raise V2MaintenanceError("maintenance timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _domain_availability_snapshot(
    *,
    buildings: Sequence[Building],
    technologies: Sequence[PlayerTechnology],
    guests: Sequence[Guest],
) -> tuple[tuple[str, tuple[datetime, ...]], ...]:
    """Project existing domain timers without creating a second timer source."""

    def ordered_future_or_active_times(values: Iterable[datetime | None]) -> tuple[datetime, ...]:
        return tuple(sorted(value for value in values if value is not None))

    return (
        (
            "building",
            ordered_future_or_active_times(
                building.upgrade_complete_at for building in buildings if bool(building.is_upgrading)
            ),
        ),
        (
            "technology",
            ordered_future_or_active_times(
                technology.upgrade_complete_at for technology in technologies if bool(technology.is_upgrading)
            ),
        ),
        (
            "guest_training",
            ordered_future_or_active_times(
                guest.training_complete_at for guest in guests if guest.training_complete_at is not None
            ),
        ),
    )


def _domain_availability_payload(
    domain_availability: tuple[tuple[str, tuple[datetime, ...]], ...],
) -> dict[str, dict[str, Any]]:
    return {
        domain_name: {
            "busy_count": len(completion_times),
            "completion_at": _datetime_payload(completion_times[0] if completion_times else None),
            "completion_times": [_datetime_payload(value) for value in completion_times],
        }
        for domain_name, completion_times in domain_availability
    }


def _current_domain_availability_for_profile(
    profile: BotProfile,
) -> tuple[tuple[str, tuple[datetime, ...]], ...]:
    """Read the existing domain completion sources after a committed action."""

    def quoted_table(model) -> str:
        return connection.ops.quote_name(model._meta.db_table or "")

    def quoted_column(model, field_name: str) -> str:
        return connection.ops.quote_name(model._meta.get_field(field_name).column or "")

    building_table = quoted_table(Building)
    technology_table = quoted_table(PlayerTechnology)
    guest_table = quoted_table(Guest)
    recruitment_table = quoted_table(GuestRecruitment)
    building_manor = quoted_column(Building, "manor")
    technology_manor = quoted_column(PlayerTechnology, "manor")
    guest_manor = quoted_column(Guest, "manor")
    recruitment_manor = quoted_column(GuestRecruitment, "manor")
    building_upgrading = quoted_column(Building, "is_upgrading")
    technology_upgrading = quoted_column(PlayerTechnology, "is_upgrading")
    guest_completion = quoted_column(Guest, "training_complete_at")
    building_completion = quoted_column(Building, "upgrade_complete_at")
    technology_completion = quoted_column(PlayerTechnology, "upgrade_complete_at")
    recruitment_completion = quoted_column(GuestRecruitment, "complete_at")
    recruitment_status = quoted_column(GuestRecruitment, "status")
    query = " UNION ALL ".join(
        (
            f"SELECT %s AS domain_name, {building_completion} AS completion_at "
            f"FROM {building_table} WHERE {building_manor} = %s AND {building_upgrading} = %s",
            f"SELECT %s AS domain_name, {technology_completion} AS completion_at "
            f"FROM {technology_table} WHERE {technology_manor} = %s AND {technology_upgrading} = %s",
            f"SELECT %s AS domain_name, {guest_completion} AS completion_at "
            f"FROM {guest_table} WHERE {guest_manor} = %s AND {guest_completion} IS NOT NULL",
            f"SELECT %s AS domain_name, {recruitment_completion} AS completion_at "
            f"FROM {recruitment_table} WHERE {recruitment_manor} = %s AND {recruitment_status} = %s",
        )
    )
    params = (
        "building_upgrade",
        int(profile.manor_id),
        True,
        "technology_upgrade",
        int(profile.manor_id),
        True,
        "guest_training",
        int(profile.manor_id),
        "guest_recruitment",
        int(profile.manor_id),
        GuestRecruitment.Status.PENDING,
    )
    by_domain: dict[str, list[datetime]] = defaultdict(list)
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        for domain_name, completion_at in cursor.fetchall():
            if completion_at is None:
                continue
            if timezone.is_naive(completion_at):
                completion_at = completion_at.replace(tzinfo=UTC)
            by_domain[str(domain_name)].append(completion_at)
    return tuple(
        (
            domain_name,
            tuple(sorted(by_domain.get(domain_name, ()))),
        )
        for domain_name in ("building_upgrade", "technology_upgrade", "guest_training", "guest_recruitment")
    )


def _domain_retry_at(
    *,
    profile: BotProfile,
    domain_availability: tuple[tuple[str, tuple[datetime, ...]], ...],
    now: datetime,
) -> datetime | None:
    completion_times = tuple(value for _domain_name, values in domain_availability for value in values if value > now)
    if not completion_times:
        return None
    jitter_minutes = 1 + ((int(profile.growth_seed) + int(profile.maintenance_sequence)) % 3)
    return min(completion_times) + timedelta(minutes=jitter_minutes)


def _strength_payload(summary: StrengthSummary) -> dict[str, Any]:
    return {
        "composite": summary.composite,
        "components": dict(summary.components),
    }


def _reference_selection_payload(
    selection: ReferenceSelection,
) -> dict[str, Any]:
    return {
        "anchor": (None if selection.anchor is None else selection.anchor.business_key),
        "cap": _strength_payload(selection.cap),
        "local_sample_count": selection.local_sample_count,
        "nearest_candidate_keys": list(selection.nearest_candidate_keys),
        "prestige_band": selection.prestige_band,
        "source": selection.source.value,
        "tier": selection.tier.value,
    }


def _intent_payload(intent: DevelopmentIntent | None) -> dict[str, Any] | None:
    if intent is None:
        return None
    return {
        "action_kind": intent.action_kind,
        "business_key": intent.business_key,
        "constraint_violations": list(intent.constraint_violations),
        "source_prestige_band": intent.source_prestige_band,
        "strength_after": _strength_payload(intent.strength_after),
        "strength_before": _strength_payload(intent.strength_before),
        "target_prestige_band": intent.target_prestige_band,
        "utility_score": intent.utility_score,
    }


def _forced_settlement_payload(
    decision: ForcedSettlementDecision,
) -> dict[str, Any]:
    return {
        "budget_after": (None if decision.budget_after is None else decision.budget_after.to_payload()),
        "budget_before": (None if decision.budget_before is None else decision.budget_before.to_payload()),
        "grain_units": decision.grain_units,
        "silver_units": decision.silver_units,
    }


def _salary_quote_payload(quote: SalaryBatchQuote) -> dict[str, Any]:
    return {
        "for_date": quote.for_date.isoformat(),
        "guest_ids": list(quote.guest_ids),
        "total_amount": quote.total_amount,
        "unpaid_guest_ids": list(quote.unpaid_guest_ids),
    }


def _profile_precondition_payload(profile: BotProfile) -> dict[str, Any]:
    return {
        "abandon_at": _datetime_payload(profile.abandon_at),
        "archetype": str(profile.archetype),
        "current_prestige_band": str(profile.current_prestige_band),
        "engine_version": int(profile.engine_version),
        "forced_settlement_daily_budget": profile.forced_settlement_daily_budget,
        "growth_seed": int(profile.growth_seed),
        "guest_count_target": int(getattr(profile, "guest_count_target", 0) or 0),
        "id": int(profile.id),
        "last_strength_increase_at": _datetime_payload(profile.last_strength_increase_at),
        "maintenance_sequence": int(profile.maintenance_sequence),
        "next_growth_at": _datetime_payload(profile.next_growth_at),
        "plan_schema_version": int(profile.plan_schema_version),
        "policy_checksum": str(profile.policy_checksum),
        "policy_version": int(profile.policy_version),
        "prestige_band": str(profile.prestige_band),
        "retire_at": _datetime_payload(profile.retire_at),
        "rng_version": int(profile.rng_version),
        "state": str(profile.state),
        "target_prestige_band": str(profile.target_prestige_band),
    }


def _manor_precondition_payload(manor: Manor) -> dict[str, Any]:
    return {
        "grain": int(manor.grain or 0),
        "grain_capacity": int(manor.grain_capacity or 0),
        "id": int(manor.id),
        "prestige": int(manor.prestige or 0),
        "region": str(manor.region),
        "resource_updated_at": _datetime_payload(manor.resource_updated_at),
        "silver": int(manor.silver or 0),
        "silver_capacity": int(manor.silver_capacity or 0),
    }


def _guest_precondition_payload(guest: Guest | None) -> dict[str, Any] | None:
    if guest is None:
        return None
    return {
        "agility": int(guest.agility),
        "attack_bonus": int(guest.attack_bonus),
        "attribute_points": int(guest.attribute_points),
        "current_hp": int(guest.current_hp),
        "defense_bonus": int(guest.defense_bonus),
        "defense_stat": int(guest.defense_stat),
        "experience": int(guest.experience),
        "force": int(guest.force),
        "gear_set_bonus": dict(guest.gear_set_bonus or {}),
        "hp_bonus": int(guest.hp_bonus),
        "id": int(guest.id),
        "intellect": int(guest.intellect),
        "level": int(guest.level),
        "luck": int(guest.luck),
        "manor_id": int(guest.manor_id),
        "status": str(guest.status),
        "template": {
            "archetype": str(guest.template.archetype),
            "attribute_weights": dict(guest.template.attribute_weights or {}),
            "base_hp": int(guest.template.base_hp),
            "growth_range": list(guest.template.growth_range or []),
            "id": int(guest.template_id),
            "rarity": str(guest.template.rarity),
        },
        "training_complete_at": _datetime_payload(guest.training_complete_at),
        "training_remaining_seconds": guest.training_remaining_seconds,
        "training_target_level": int(guest.training_target_level),
        "troop_capacity_bonus": int(guest.troop_capacity_bonus),
    }


def _equipment_target_gear_precondition_payload(
    *,
    target_guest: Guest | None,
    action_spec: MaintenanceActionSpec | None,
    gear_items: tuple[GearItem, ...],
) -> list[dict[str, Any]] | None:
    if target_guest is None or not isinstance(
        action_spec,
        EquipmentEquipActionSpec,
    ):
        return None
    return [
        {
            "guest_id": int(gear.guest_id),
            "id": int(gear.id),
            "inventory_backed": bool(gear.inventory_backed),
            "level": int(gear.level),
            "manor_id": int(gear.manor_id),
            "template": {
                "attack_bonus": int(gear.template.attack_bonus),
                "defense_bonus": int(gear.template.defense_bonus),
                "extra_stats": dict(gear.template.extra_stats or {}),
                "id": int(gear.template_id),
                "key": str(gear.template.key),
                "name": str(gear.template.name),
                "rarity": str(gear.template.rarity),
                "set_bonus": gear.template.set_bonus or {},
                "set_description": str(gear.template.set_description),
                "set_key": str(gear.template.set_key),
                "slot": str(gear.template.slot),
            },
        }
        for gear in gear_items
        if gear.guest_id is not None and int(gear.guest_id) == int(target_guest.id)
    ]


def _equipment_inventory_precondition_payload(
    *,
    action_spec: MaintenanceActionSpec | None,
    warehouse_items: tuple[InventoryItem, ...],
) -> dict[str, Any] | None:
    if not isinstance(action_spec, EquipmentEquipActionSpec):
        return None
    item = next(
        (candidate for candidate in warehouse_items if int(candidate.id) == action_spec.inventory_item_id),
        None,
    )
    if item is None:
        return {
            "id": action_spec.inventory_item_id,
            "missing": True,
        }
    return {
        "id": int(item.id),
        "manor_id": int(item.manor_id),
        "quantity": int(item.quantity),
        "storage_location": str(item.storage_location),
        "template": {
            "effect_payload": dict(item.template.effect_payload or {}),
            "effect_type": str(item.template.effect_type),
            "id": int(item.template_id),
            "key": str(item.template.key),
            "name": str(item.template.name),
            "price": int(item.template.price),
            "rarity": str(item.template.rarity),
        },
    }


def _troop_counts_by_key(manor_id: int) -> tuple[tuple[str, int], ...]:
    return tuple(
        (str(troop_key), int(count))
        for troop_key, count in PlayerTroop.objects.filter(manor_id=manor_id)
        .order_by("troop_template__key")
        .values_list("troop_template__key", "count")
    )


def _maintenance_precondition_digest(
    *,
    profile: BotProfile,
    manor: Manor,
    target_guest: Guest | None,
    trigger_policy: MaintenanceTriggerPolicy,
    planned_at: datetime,
    routing_revision: int,
    development_plan: BotDevelopmentPlan,
    reference_snapshot_version: int,
    control_snapshot_digest: str,
    reference_selection: ReferenceSelection,
    target_reference_selection: ReferenceSelection | None,
    strength_before: StrengthSummary,
    budget_entries: tuple[StrengthBudgetEntry, ...],
    resource_production_deltas: tuple[tuple[str, int], ...],
    forced_settlement_decision: ForcedSettlementDecision,
    salary_quote: SalaryBatchQuote,
    resource_planning_snapshot: ResourcePlanningSnapshot,
    intent: DevelopmentIntent | None,
    action_kind: str,
    target_id: int | None,
    training_levels: int,
    rng_seed: int | None,
    troop_recruitment_quote: TroopRecruitmentQuote | None,
    medicine_quote: MedicineUseQuote | None,
    action_spec: MaintenanceActionSpec | None,
    candidate_assessments: tuple[CandidateAssessment, ...],
    gear_items: tuple[GearItem, ...],
    warehouse_items: tuple[InventoryItem, ...],
    troop_counts: tuple[tuple[str, int], ...],
    calibration_route: CalibrationRoute | None,
    target_calibration_route: CalibrationRoute | None,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    guest_rarity_cap: str | None,
    max_guest_level_step: int | None,
    arena_growth_objective: ArenaGrowthObjective | None,
    ordinary_guest_count_target: int | None,
    next_growth_at_after: datetime | None,
    next_growth_at_after_no_action: datetime | None,
    cycle_covered_action_kinds: tuple[str, ...],
    cycle_action_kind_counts: tuple[tuple[str, int], ...],
    cycle_action_attempt_counts: tuple[tuple[str, int], ...],
    cycle_coverage_debt: tuple[tuple[str, int], ...],
    cycle_pacing: ArchetypePacing | None,
    economic_recovery_mode: bool,
    candidate_exclusions: tuple[str, ...],
    candidate_generation_coverage_kinds: tuple[str, ...],
    candidate_pool_cooldown_kinds: tuple[str, ...],
    technology_candidate_rejections: tuple[tuple[str, str], ...],
    troop_candidate_rejections: tuple[tuple[str, str], ...],
) -> str:
    payload = {
        "action": {
            "action_kind": action_kind,
            "action_spec": maintenance_action_spec_payload(action_spec),
            "equipment_inventory": _equipment_inventory_precondition_payload(
                action_spec=action_spec,
                warehouse_items=warehouse_items,
            ),
            "intent": _intent_payload(intent),
            "rng_seed": rng_seed,
            "target_id": target_id,
            "target_gear": _equipment_target_gear_precondition_payload(
                target_guest=target_guest,
                action_spec=action_spec,
                gear_items=gear_items,
            ),
            "training_levels": training_levels,
            "medicine_quote": (None if medicine_quote is None else medicine_quote.to_payload()),
            "troop_recruitment_quote": (
                None if troop_recruitment_quote is None else troop_recruitment_quote.to_payload()
            ),
        },
        "budget_entries": [entry.to_payload() for entry in budget_entries],
        "candidate_assessments": [assessment.summary_payload() for assessment in candidate_assessments],
        "calibration_route": (None if calibration_route is None else calibration_route.to_payload()),
        "target_calibration_route": (
            None if target_calibration_route is None else target_calibration_route.to_payload()
        ),
        "development_plan": development_plan.to_payload(),
        "manor": _manor_precondition_payload(manor),
        "mandatory_settlement": {
            "forced_resource": _forced_settlement_payload(forced_settlement_decision),
            "resource_production_deltas": dict(resource_production_deltas),
            "resource_planning_snapshot": resource_planning_snapshot.to_payload(),
            "salary": _salary_quote_payload(salary_quote),
        },
        "planner_constraints": {
            "arena_growth_objective": (None if arena_growth_objective is None else arena_growth_objective.to_payload()),
            "ordinary_guest_count_target": ordinary_guest_count_target,
            "cycle_covered_action_kinds": list(cycle_covered_action_kinds),
            "cycle_action_kind_counts": dict(cycle_action_kind_counts),
            "cycle_action_attempt_counts": dict(cycle_action_attempt_counts),
            "cycle_coverage_debt": dict(cycle_coverage_debt),
            "cycle_pacing": None if cycle_pacing is None else cycle_pacing.to_payload(),
            "economic_recovery_mode": bool(economic_recovery_mode),
            "candidate_exclusions": list(candidate_exclusions),
            "candidate_generation_coverage_kinds": list(candidate_generation_coverage_kinds),
            "candidate_pool_cooldown_kinds": list(candidate_pool_cooldown_kinds),
            "technology_candidate_rejections": dict(technology_candidate_rejections),
            "troop_candidate_rejections": dict(troop_candidate_rejections),
            "recruitment_rarity_cap": guest_rarity_cap,
            "max_guest_level_step": max_guest_level_step,
            "minimum_guest_count": minimum_guest_count,
            "minimum_guest_level": minimum_guest_level,
        },
        "planned_at": _datetime_payload(planned_at),
        "profile": _profile_precondition_payload(profile),
        "reference": {
            "control_snapshot_digest": control_snapshot_digest,
            "selection": _reference_selection_payload(reference_selection),
            "snapshot_version": reference_snapshot_version,
            "target_selection": (
                None if target_reference_selection is None else _reference_selection_payload(target_reference_selection)
            ),
        },
        "routing_revision": routing_revision,
        "schedule": {
            "next_growth_at_after": _datetime_payload(next_growth_at_after),
            "next_growth_at_after_no_action": _datetime_payload(next_growth_at_after_no_action),
            "requires_due": trigger_policy.requires_due,
            "schedule_disposition": trigger_policy.schedule_disposition.value,
            "trigger": trigger_policy.trigger.value,
        },
        "strength_before": _strength_payload(strength_before),
        "target_guest": _guest_precondition_payload(target_guest),
        "troop_counts": dict(troop_counts),
    }
    return sha256(canonical_json_bytes(payload)).hexdigest()


def _normalize_optional_non_negative_int(
    value: int | None,
    *,
    field: str,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer or None")
    return value


def _normalize_optional_positive_int(
    value: int | None,
    *,
    field: str,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer or None")
    return value


def _maintenance_context(profile: BotProfile) -> RandomContext:
    return RandomContext(
        rng_version=int(profile.rng_version),
        growth_seed=int(profile.growth_seed),
        engine_version=int(profile.engine_version),
        plan_schema_version=int(profile.plan_schema_version),
        policy_version=int(profile.policy_version),
        maintenance_sequence=int(profile.maintenance_sequence),
    )


def _maintenance_reference_for_band(
    *,
    config: VirtualPlayerV2Config,
    release: BotPolicyRelease,
    profile: BotProfile,
    routing: RuntimeRoutingSnapshot,
    context: RandomContext,
    region: str,
    prestige_band: str,
    now: datetime,
    manor_strength: StrengthSummary | None = None,
    expected_control_digest: str | None = None,
    growth_control_snapshot: VirtualPlayerGrowthControlSnapshot | None = None,
    growth_control_snapshot_preloaded: bool = False,
) -> tuple[int, ReferenceSelection, CalibrationRoute | None, str]:
    band = next(
        (candidate for candidate in config.bands if candidate.name == prestige_band),
        None,
    )
    if band is None:
        raise V2MaintenanceError(f"maintenance reference uses an unknown prestige band: {prestige_band}")
    if int(profile.policy_version) == 2:
        # Policy 2 consumes only the daily aggregate control row.  In
        # particular, do not call the legacy starter/reference/calibration
        # chain here: a missing or stale control row is handled by the
        # resolver's fixed safe fallback and never becomes a Gate D2 pause.
        resolved_manor_strength = manor_strength or resolve_maintenance_hook(
            "load_manor_strength_summary", load_manor_strength_summary
        )(manor_id=int(profile.manor_id))
        snapshot_version, selection, control_digest = resolve_maintenance_hook(
            "growth_control_reference_selection", growth_control_reference_selection
        )(
            manor_strength=resolved_manor_strength,
            context=context,
            region=region,
            prestige_band=band.name,
            now=now,
            expected_digest=expected_control_digest,
            control_snapshot=growth_control_snapshot,
            control_snapshot_preloaded=growth_control_snapshot_preloaded,
        )
        return snapshot_version, selection, None, control_digest
    raise V2MaintenanceError("only policy 2 growth-control references are supported")


def _resolve_maintenance_policy(
    *,
    profile: BotProfile,
    manor: Manor,
    routing: RuntimeRoutingSnapshot,
    context: RandomContext,
    now: datetime,
    policy_release: BotPolicyRelease | None = None,
    manor_strength: StrengthSummary | None = None,
    expected_control_digest: str | None = None,
    growth_control_snapshot: VirtualPlayerGrowthControlSnapshot | None = None,
    growth_control_snapshot_preloaded: bool = False,
) -> tuple[
    BotDevelopmentPlan,
    PrestigeBandGrowthPolicy,
    int,
    ReferenceSelection,
    CalibrationRoute | None,
    str,
    VirtualPlayerV2Config,
    BotPolicyRelease,
]:
    config = load_virtual_player_v2_config()
    if config is None:
        raise V2MaintenanceError("bot_development_v2 is not configured")
    if int(profile.policy_version) != 2:
        raise V2MaintenanceError("only policy 2 is supported by the active V2 maintenance engine")
    if routing.maintenance_mode is not MaintenanceMode.V2_ACTIVE:
        raise V2MaintenanceError("V2 maintenance requires maintenance_mode=v2_active")
    if (
        config.engine_version != int(profile.engine_version)
        or config.rng_version != int(profile.rng_version)
        or config.plan_schema_version != int(profile.plan_schema_version)
    ):
        raise V2MaintenanceError("V2 profile identity does not match the configured runtime")
    configured_policy = config.policy(int(profile.policy_version))
    if configured_policy.checksum != str(profile.policy_checksum):
        raise V2MaintenanceError("V2 profile policy checksum does not match configuration")
    release = policy_release
    if release is None:
        release = get_policy_release(
            version=int(profile.policy_version),
            expected_checksum=str(profile.policy_checksum),
        )
    elif (
        int(release.version) != int(profile.policy_version)
        or release.checksum != str(profile.policy_checksum)
        or policy_checksum(release.payload) != release.checksum
    ):
        raise PolicyRegistryError("cached policy release does not match profile identity")
    expected_action_slots = 16
    if int(release.payload.get("max_development_actions") or 0) != expected_action_slots:
        raise V2MaintenanceError(
            f"policy {int(profile.policy_version)} requires max_development_actions={expected_action_slots}"
        )
    development_plan = parse_development_plan(
        profile.development_profile,
        catalog=development_plan_catalog_v1(),
    )
    if development_plan.schema_version != int(profile.plan_schema_version):
        raise V2MaintenanceError("V2 development profile schema does not match its identity")
    band = config.band_for_prestige(int(manor.prestige or 0))
    if band.name != str(profile.current_prestige_band):
        raise V2MaintenanceError("persisted current prestige band does not match Manor prestige")
    growth_policy = parse_prestige_band_growth_policy(release.payload.get("prestige_band_growth"))
    snapshot_version, reference_selection, calibration_route, control_snapshot_digest = _maintenance_reference_for_band(
        config=config,
        release=release,
        profile=profile,
        routing=routing,
        context=context,
        region=str(manor.region),
        prestige_band=band.name,
        now=now,
        manor_strength=manor_strength,
        expected_control_digest=expected_control_digest,
        growth_control_snapshot=growth_control_snapshot,
        growth_control_snapshot_preloaded=growth_control_snapshot_preloaded,
    )
    return (
        development_plan,
        growth_policy,
        snapshot_version,
        reference_selection,
        calibration_route,
        control_snapshot_digest,
        config,
        release,
    )
