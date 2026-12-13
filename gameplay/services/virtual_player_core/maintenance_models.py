"""虚拟玩家 V2 维护共享常量、异常、规划数据结构与覆盖债辅助。"""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from dataclasses import replace
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, TypeVar

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from core.exceptions import (
    TechnologyConcurrentUpgradeLimitError,
    TechnologyMaxLevelError,
    TechnologyNotFoundError,
    TechnologyUpgradeInProgressError,
)
from gameplay.constants import BuildingKeys
from gameplay.models import (
    BotMaintenanceAttempt,
    BotMaintenanceCycle,
    BotPolicyRelease,
    BotProfile,
    Building,
    InventoryItem,
    ItemTemplate,
    Manor,
    PlayerTechnology,
    ResourceType,
    VirtualPlayerGrowthControlSnapshot,
)
from gameplay.services.manor.core import BuildingUpgradeQuote
from gameplay.services.recruitment.recruitment import TroopRecruitmentQuote
from gameplay.services.resources import ResourceProductionBasis
from gameplay.services.runtime_configs import CalibrationRoute
from gameplay.services.technology import TechnologyUpgradeQuote, get_resource_production_bonus_from_levels
from gameplay.utils.curves import calculate_building_hourly_rate
from guests.models import GearItem, GearTemplate, Guest, GuestRarity, GuestSkill, Skill
from guests.rarity import GUEST_RARITY_ORDER
from guests.services.health import MedicineUseQuote
from guests.services.salary import SalaryBatchQuote

from .archetype_pacing import ArchetypePacing
from .config import VirtualPlayerConfigError
from .contracts import (
    ArenaGrowthObjective,
    MaintenanceOutcome,
    MaintenanceTrigger,
    MaintenanceTriggerPolicy,
    StrengthBudgetEntry,
)
from .economy import ForcedSettlementDecision
from .maintenance_action_specs import (
    BuildingUpgradeActionSpec,
    EquipmentEquipActionSpec,
    GuestRecruitmentActionSpec,
    InventoryAcquisitionActionSpec,
    MaintenanceActionSpec,
    SkillLearningActionSpec,
    TechnologyUpgradeActionSpec,
)
from .maintenance_candidate_assessment import CandidateAssessment
from .maintenance_resources import ResourcePlanningError, ResourcePlanningSnapshot
from .maintenance_rules import GUEST_COUNT_TARGET_MAX, MaintenanceRuleError, PrestigeBandGrowthPolicy
from .policy_registry import PolicyRegistryError
from .projection import PRESTIGE_BANDS, DevelopmentIntent, ProjectionRuleError, ReferenceSelection, StrengthSummary
from .recruitment import VirtualRecruitmentError
from .reference_snapshots import ReferenceSnapshotError
from .strategy import BotDevelopmentPlan, DevelopmentPlanError

_HookValue = TypeVar("_HookValue")
MAINTENANCE_LOGGER_NAME = "gameplay.services.virtual_player_core.maintenance"


def resolve_maintenance_hook(name: str, default: _HookValue) -> _HookValue:
    """Resolve optional test/runtime monkeypatch overrides registered on the maintenance facade."""
    facade = sys.modules.get("gameplay.services.virtual_player_core.maintenance")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


_AtomicResult = TypeVar("_AtomicResult")


def _atomic_if_requested(
    function: Callable[..., _AtomicResult],
) -> Callable[..., _AtomicResult]:
    """Keep public atomic semantics without nested savepoints in a parent transaction.

    The private ``_manage_transaction`` switch is used only when a scheduled
    policy-2 attempt already owns the transaction that covers cycle reservation
    and domain writes.  Direct callers retain the historical atomic boundary.
    """

    @wraps(function)
    def wrapper(*args: Any, _manage_transaction: bool = True, **kwargs: Any) -> _AtomicResult:
        if _manage_transaction:
            with transaction.atomic():
                return function(*args, **kwargs)
        return function(*args, **kwargs)

    return wrapper


V2_MAINTENANCE_ENGINE_VERSION = 2


SCHEDULED_MAINTENANCE_BATCH_LOCK_TIMEOUT_SECONDS = 180


# Keep this aligned with the five-minute Arena growth claim lease.  The
# assignment is written before the execution transaction, so an abandoned
# ASSIGNED row must age past one full lease before it can be reclaimed.
_ARENA_TRAINING_ASSIGNMENT_STALE_AFTER = timedelta(minutes=5)


# Keep the scheduled maintenance slice large enough to drain the configured
# population without removing the separate hard-cap safety boundary below.
SCHEDULED_MAINTENANCE_DEFAULT_BATCH_SIZE = 200


SCHEDULED_MAINTENANCE_BUDGET_CHUNK_SIZE = 10


# The population audit currently fixes the maintained-profile hard cap at
# 1000.  Keep the due selection bounded even when a caller bypasses the
# public batch entry point.
SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP = 1000


# MySQL can abort an otherwise valid cycle-result transaction when a scheduled
# worker overlaps with the profile/cycle lock hand-off.  Retry only those
# server-classified transient lock failures, and only after the atomic wrapper
# has rolled the failed transaction back completely.
_CYCLE_RESULT_COMMIT_MAX_ATTEMPTS = 3


_CYCLE_RESULT_COMMIT_RETRY_DELAYS_SECONDS = (0.02, 0.05)


# 这些动作不直接消耗银两；工资短缺时允许作为安全回退。
# guest_recruitment 刻意排除，因为它会增加下一轮工资负担；training 和
# technology_upgrade 当前规则都消耗银两，也不能归入安全回退。
_SALARY_SAFE_ACTION_KINDS = frozenset(
    {
        "guest_healing",
        "troop_recruitment",
        EquipmentEquipActionSpec.action_kind,
        SkillLearningActionSpec.action_kind,
        InventoryAcquisitionActionSpec.action_kind,
    }
)


_SILVER_PRODUCTION_BUILDING_KEYS = (
    "tax_office",
    BuildingKeys.TAVERN,
    BuildingKeys.BATHHOUSE,
    BuildingKeys.LATRINE,
)


_ECONOMIC_RECOVERY_BUILDING_KEYS = frozenset(
    {
        *_SILVER_PRODUCTION_BUILDING_KEYS,
        BuildingKeys.SILVER_VAULT,
        "farm",
        BuildingKeys.GRANARY,
    }
)


_ARENA_ACTION_KINDS = frozenset(
    {
        "guest_healing",
        GuestRecruitmentActionSpec.action_kind,
        "training",
        EquipmentEquipActionSpec.action_kind,
    }
)


_ARENA_V2_ACTION_KINDS = frozenset(
    {
        GuestRecruitmentActionSpec.action_kind,
        "training",
        EquipmentEquipActionSpec.action_kind,
        SkillLearningActionSpec.action_kind,
    }
)


def _arena_action_is_allowed(
    candidate: DevelopmentIntent,
    *,
    virtual_asset_policy: bool,
    arena_replenishment: bool,
    action_spec: MaintenanceActionSpec | None = None,
) -> bool:
    """Keep the arena trigger narrow while allowing its capacity prerequisite."""

    allowed_kinds = _ARENA_V2_ACTION_KINDS if virtual_asset_policy else _ARENA_ACTION_KINDS
    if candidate.action_kind in allowed_kinds:
        return True
    return bool(
        arena_replenishment
        and candidate.action_kind == BuildingUpgradeActionSpec.action_kind
        and isinstance(action_spec, BuildingUpgradeActionSpec)
        and action_spec.building_key == BuildingKeys.JUXIAN_ZHUANG
    )


def _configured_projection_keys(value: Any) -> set[str] | None:
    """Normalize projection selectors while preserving ``__all__`` semantics."""

    if isinstance(value, str):
        normalized = value.strip()
        if normalized in {"__all__", "__all_tradeable__"}:
            return None
        return {normalized} if normalized else set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(key).strip() for key in value if isinstance(key, str) and key.strip()}
    return set()


def _economic_recovery_building_focuses(
    *,
    manor: Manor,
    resource_snapshot: ResourcePlanningSnapshot,
    technology_capacity_required: bool = False,
) -> tuple[str, ...]:
    """Return a liquidity-aware production order.

    Recovery is driven by projected silver liquidity rather than recruitment
    due time.  Storage buildings are only useful when the corresponding
    resource is close to its cap; otherwise they cannot improve cash flow.
    """

    silver = max(0, int(manor.silver or 0))
    silver_capacity = max(1, int(manor.silver_capacity or 0))
    silver_near_capacity = silver * 10 >= silver_capacity * 9
    if technology_capacity_required:
        # A technology quote that cannot fit in the current silver warehouse
        # has a hard capacity prerequisite.  Keep the recovery group scoped to
        # the vault so production buildings cannot consume the slot first.
        return (BuildingKeys.SILVER_VAULT,)
    focuses: list[str] = list(_SILVER_PRODUCTION_BUILDING_KEYS)
    if silver_near_capacity:
        focuses.insert(0, BuildingKeys.SILVER_VAULT)

    grain = max(0, int(dict(resource_snapshot.current_resources).get(ResourceType.GRAIN, 0)))
    grain_capacity = max(1, int(manor.grain_capacity or 0))
    grain_near_capacity = grain * 10 >= grain_capacity * 9
    net_grain_rate = float(dict(resource_snapshot.production_rates).get(ResourceType.GRAIN, 0.0))
    grain_forecast_low = net_grain_rate < 0.0 or resource_snapshot.grain_forecast_24h < max(1, grain_capacity // 10)
    if grain_forecast_low:
        if resource_snapshot.silver_liquidity_state not in {"critical", "tight"}:
            focuses = ["farm", "latrine", *focuses]
        else:
            focuses.append("farm")
    if grain_near_capacity:
        focuses.append(BuildingKeys.GRANARY)
    return tuple(dict.fromkeys(focuses))


def _resource_aware_building_focuses(
    *,
    manor: Manor,
    resource_snapshot: ResourcePlanningSnapshot,
    focuses: Sequence[str],
    technology_capacity_required: bool = False,
) -> tuple[str, ...]:
    """Remove storage/food targets that cannot relieve the current shortage."""

    silver = max(0, int(manor.silver or 0))
    silver_capacity = max(1, int(manor.silver_capacity or 0))
    silver_near_capacity = silver * 10 >= silver_capacity * 9
    grain = max(0, int(dict(resource_snapshot.current_resources).get(ResourceType.GRAIN, 0)))
    grain_capacity = max(1, int(manor.grain_capacity or 0))
    grain_near_capacity = grain * 10 >= grain_capacity * 9
    normalized = tuple(dict.fromkeys(str(key).strip() for key in focuses if str(key).strip()))
    filtered = tuple(
        key
        for key in normalized
        if not (key == BuildingKeys.SILVER_VAULT and not silver_near_capacity and not technology_capacity_required)
        and not (key == BuildingKeys.GRANARY and not grain_near_capacity)
        and not (key == "farm" and grain_near_capacity)
    )
    if filtered:
        return filtered
    # Keep a valid economic fallback for archetypes whose configured targets
    # are all storage/food buildings while the resource is already capped.
    return ("tax_office",)


def _economic_recovery_score(
    *,
    building: Building,
    target_level: int,
    technology_levels: Mapping[str, int],
    resource_costs: tuple[tuple[str, int], ...],
    focus_rank: int,
    focus_count: int,
    technology_capacity_required: bool = False,
) -> float:
    """Score an economic building by production return per silver spent."""

    cost = max(1, sum(int(amount) for _resource, amount in resource_costs))
    building_type = building.building_type
    if technology_capacity_required and str(building_type.key) == BuildingKeys.SILVER_VAULT:
        # Capacity preparation is a prerequisite, not a production ROI tie
        # breaker.  This score is only used inside the recovery priority group.
        return 1_000_000.0 - float(focus_rank)
    resource_type = str(building_type.resource_type)

    def rate(level: int, res_type: str = resource_type) -> float:
        res_bonus = get_resource_production_bonus_from_levels(
            dict(technology_levels),
            res_type,
            building_key=str(building_type.key),
        )
        return calculate_building_hourly_rate(
            base_rate_per_hour=building_type.base_rate_per_hour,
            rate_growth=building_type.rate_growth,
            level=level,
            rate_curve=getattr(building_type, "rate_curve", 1.0),
        ) * (1.0 + float(res_bonus))

    production_delta = max(0.0, rate(target_level) - rate(int(building.level)))
    # 茅厕产粮的同时产出等额基础银两，合并计入综合产出回报避免低估 ROI。
    if str(building_type.key) == "latrine" and resource_type == ResourceType.GRAIN:
        production_delta += max(
            0.0,
            rate(target_level, ResourceType.SILVER) - rate(int(building.level), ResourceType.SILVER),
        )
    if production_delta > 0:
        # Silver/hour per silver spent is the payback signal.  The small
        # focus term only breaks ties; it cannot outweigh a materially better
        # production return.
        return production_delta / cost + (max(0, focus_count - focus_rank) / max(1, focus_count) * 0.000001)
    # Storage has no production return.  It remains eligible only when the
    # resource-aware focus builder explicitly admitted it near capacity.
    return max(0.000001, 0.000001 * (focus_count - focus_rank + 1))


def _prioritize_economic_recovery_candidates(
    *,
    candidates: tuple[DevelopmentIntent, ...],
    specs: Mapping[str, MaintenanceActionSpec],
    buildings: tuple[Building, ...],
    technology_levels: Mapping[str, int],
    focus_order: tuple[str, ...],
    technology_capacity_required: bool = False,
) -> tuple[DevelopmentIntent, ...]:
    buildings_by_key = {str(building.building_type.key): building for building in buildings}
    focus_rank = {key: index for index, key in enumerate(focus_order)}
    focus_count = max(1, len(focus_order))
    prioritized: list[DevelopmentIntent] = []
    for candidate in candidates:
        spec = specs.get(candidate.business_key)
        if not isinstance(spec, BuildingUpgradeActionSpec):
            prioritized.append(candidate)
            continue
        building = buildings_by_key.get(spec.building_key)
        if building is None:
            prioritized.append(candidate)
            continue
        prioritized.append(
            replace(
                candidate,
                utility_score=_economic_recovery_score(
                    building=building,
                    target_level=spec.level_after,
                    technology_levels=technology_levels,
                    resource_costs=spec.resource_costs,
                    focus_rank=focus_rank.get(spec.building_key, focus_count),
                    focus_count=focus_count,
                    technology_capacity_required=technology_capacity_required,
                ),
            )
        )
    return tuple(prioritized)


class V2MaintenanceError(ValueError):
    pass


class MaintenanceExecutionConflict(V2MaintenanceError):
    pass


class InventoryAcquisitionUnavailable(V2MaintenanceError):
    pass


class GuestRecruitmentTemplateChangedError(V2MaintenanceError):
    pass


class _V2MaintenanceOutcomeError(V2MaintenanceError):
    def __init__(self, outcome: MaintenanceOutcome, reason: str) -> None:
        super().__init__(reason)
        self.outcome = MaintenanceOutcome(outcome)
        self.reason = str(reason)


class _V2MaintenanceCandidateRejected(V2MaintenanceError):
    """A lock-time business constraint that may be replaced by another candidate."""

    def __init__(self, *, business_key: str, reason: str) -> None:
        super().__init__(reason)
        self.business_key = str(business_key)
        self.reason = str(reason)


def _virtual_troop_grain_rate_budget(production_basis: ResourceProductionBasis) -> int:
    """Return the 24-hour net grain budget enforced for a virtual troop batch."""

    hourly_grain_rate = float(dict(production_basis.hourly_rates).get(ResourceType.GRAIN.value, 0.0))
    net_hourly_grain_rate = max(0.0, hourly_grain_rate - float(production_basis.personnel_grain_cost_per_hour))
    return max(0, math.floor(net_hourly_grain_rate * 24.0))


def _remaining_virtual_troop_grain_budget(
    *,
    profile_id: int,
    production_budget: int,
    now: datetime | None = None,
) -> int:
    """Deduct committed troop outflow from the rolling 24-hour allowance.

    The existing attempt ledger is committed with the domain action. Failed
    candidates and rolled-back attempts therefore never consume the budget.
    The execution caller holds the profile/cycle locks when rechecking it.
    """
    current_time = now or timezone.now()
    window_start = current_time - timedelta(hours=24)
    spent = BotMaintenanceAttempt.objects.filter(
        profile_id=profile_id,
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
        outcome=BotMaintenanceAttempt.Outcome.APPLIED,
        action_kind="troop_recruitment",
        started_at__gte=window_start,
    ).aggregate(total=Sum("grain_cost"))["total"]
    return max(0, int(production_budget) - int(spent or 0))


_ORDINARY_CYCLE_COVERAGE_KINDS = (
    BuildingUpgradeActionSpec.action_kind,
    TechnologyUpgradeActionSpec.action_kind,
    "guest",
    EquipmentEquipActionSpec.action_kind,
    SkillLearningActionSpec.action_kind,
    InventoryAcquisitionActionSpec.action_kind,
)


_ORDINARY_CYCLE_MIN_ACTION_COUNTS = (
    (BuildingUpgradeActionSpec.action_kind, 2),
    (TechnologyUpgradeActionSpec.action_kind, 2),
)


_ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND = dict(_ORDINARY_CYCLE_MIN_ACTION_COUNTS)


_CYCLE_PAYLOAD_SCHEMA_VERSION = 4


_CYCLE_COVERAGE_DEBT_MAX = 32


_RESOURCE_WAIT_MAX_RETRIES = 6


_RESOURCE_WAIT_REASONS = frozenset(
    {
        "insufficient_resource",
        "resource_snapshot_changed",
        "healing_insufficient_resource",
        "technology_insufficient_resource",
    }
)


_TECHNOLOGY_QUOTE_REJECTION_REASONS = {
    TechnologyConcurrentUpgradeLimitError: "technology_concurrent_limit",
    TechnologyMaxLevelError: "technology_max_level",
    TechnologyNotFoundError: "technology_not_found",
    TechnologyUpgradeInProgressError: "technology_upgrade_in_progress",
}


def _normalize_cycle_action_kind_counts(value: object) -> tuple[tuple[str, int], ...]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        items = tuple(value.items())
    elif isinstance(value, (tuple, list)):
        items = tuple(value)
    else:
        raise V2MaintenanceError("cycle action kind counts must be a mapping or sequence")
    normalized: dict[str, int] = {}
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise V2MaintenanceError("cycle action kind counts must contain key/value pairs")
        action_kind = str(item[0]).strip()
        count = item[1]
        if not action_kind:
            raise V2MaintenanceError("cycle action kind must be non-empty")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise V2MaintenanceError("cycle action kind counts must be non-negative integers")
        if action_kind in normalized:
            raise V2MaintenanceError("cycle action kind counts must be unique")
        normalized[action_kind] = count
    return tuple(sorted(normalized.items()))


def _cycle_action_kind_counts_from_payload(
    payload: Mapping[str, Any],
) -> tuple[tuple[str, int], ...]:
    return _normalize_cycle_action_kind_counts(payload.get("action_kind_counts"))


def _cycle_action_attempt_counts_from_payload(
    payload: Mapping[str, Any],
) -> tuple[tuple[str, int], ...]:
    submitted = dict(_cycle_action_kind_counts_from_payload(payload))
    attempted = dict(_normalize_cycle_action_kind_counts(payload.get("action_attempt_counts")))
    for action_kind, submitted_count in submitted.items():
        attempted[action_kind] = max(int(attempted.get(action_kind, 0)), int(submitted_count))
    return tuple(sorted(attempted.items()))


def _minimum_priority_action_kinds(
    *,
    attempt_counts: Mapping[str, int],
    coverage_debt: Mapping[str, int],
) -> tuple[str, ...]:
    """Order unmet minimum evaluations by deficit, then historical debt.

    A failed evaluation counts as an evaluation but never as a successful
    submission.  Sorting by the live deficit naturally alternates equally
    constrained building and technology objectives instead of always choosing
    the declaration order.
    """

    rows: list[tuple[int, int, int, str]] = []
    for stable_order, (action_kind, minimum_count) in enumerate(_ORDINARY_CYCLE_MIN_ACTION_COUNTS):
        remaining = max(0, int(minimum_count) - int(attempt_counts.get(action_kind, 0)))
        if remaining <= 0:
            continue
        rows.append(
            (
                -remaining,
                -max(0, int(coverage_debt.get(action_kind, 0))),
                stable_order,
                action_kind,
            )
        )
    return tuple(row[-1] for row in sorted(rows))


def _normalize_cycle_coverage_debt(value: object) -> tuple[tuple[str, int], ...]:
    """Normalize the bounded ordinary-cycle coverage debt payload."""

    if value is None:
        return ()
    if isinstance(value, Mapping):
        items = tuple(value.items())
    elif isinstance(value, (tuple, list)):
        items = tuple(value)
    else:
        raise V2MaintenanceError("cycle coverage debt must be a mapping or sequence")
    normalized: dict[str, int] = {}
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise V2MaintenanceError("cycle coverage debt must contain key/value pairs")
        action_kind = str(item[0]).strip()
        count = item[1]
        if action_kind not in _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND:
            raise V2MaintenanceError(f"unsupported cycle coverage debt kind: {action_kind!r}")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise V2MaintenanceError("cycle coverage debt counts must be non-negative integers")
        if count > _CYCLE_COVERAGE_DEBT_MAX:
            raise V2MaintenanceError("cycle coverage debt exceeds the bounded maximum")
        if action_kind in normalized:
            raise V2MaintenanceError("cycle coverage debt kinds must be unique")
        if count:
            normalized[action_kind] = count
    return tuple(sorted(normalized.items()))


def _coverage_debt_deficit_from_counts(
    action_kind_counts: Mapping[str, int],
) -> dict[str, int]:
    return {
        action_kind: max(0, required_count - int(action_kind_counts.get(action_kind, 0)))
        for action_kind, required_count in _ORDINARY_CYCLE_MIN_ACTION_COUNTS
        if max(0, required_count - int(action_kind_counts.get(action_kind, 0)))
    }


def _cycle_coverage_debt_for_existing_payload(payload: Mapping[str, Any]) -> dict[str, int]:
    if "coverage_debt" in payload:
        return dict(_normalize_cycle_coverage_debt(payload.get("coverage_debt")))
    return _coverage_debt_deficit_from_counts(dict(_cycle_action_kind_counts_from_payload(payload)))


def _cycle_coverage_debt_for_new_cycle(previous_payload: Mapping[str, Any] | None) -> dict[str, int]:
    previous_debt = _cycle_coverage_debt_for_existing_payload(previous_payload) if previous_payload is not None else {}
    return {
        action_kind: min(
            _CYCLE_COVERAGE_DEBT_MAX,
            int(previous_debt.get(action_kind, 0)) + required_count,
        )
        for action_kind, required_count in _ORDINARY_CYCLE_MIN_ACTION_COUNTS
    }


def _decrement_cycle_coverage_debt(payload: Mapping[str, Any], action_kind: str) -> dict[str, int]:
    debt = dict(_normalize_cycle_coverage_debt(payload.get("coverage_debt")))
    coverage_kind = _ordinary_cycle_coverage_kind(str(action_kind))
    if coverage_kind in debt:
        debt[coverage_kind] = max(0, int(debt[coverage_kind]) - 1)
        if debt[coverage_kind] == 0:
            debt.pop(coverage_kind, None)
    return debt


def _normalize_ordinary_guest_count_target(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise V2MaintenanceError("ordinary guest count target must be an integer or None")
    if value < 0 or value > GUEST_COUNT_TARGET_MAX:
        raise V2MaintenanceError("ordinary guest count target is outside the configured bounds")
    return value or None


def _ordinary_cycle_coverage_kind(action_kind: str) -> str:
    if action_kind in {"training", GuestRecruitmentActionSpec.action_kind}:
        return "guest"
    return str(action_kind)


def _troop_recruitment_cycle_count(
    *,
    covered_action_kinds: Sequence[str] = (),
    action_kind_counts: Mapping[str, int] | Sequence[tuple[str, int]] = (),
) -> int:
    """Return the committed troop recruitment count recorded in the current cycle."""
    counts = dict(action_kind_counts) if action_kind_counts else {}
    recorded_count = max(0, int(counts.get("troop_recruitment", 0) or 0))
    covered_flag = 1 if "troop_recruitment" in covered_action_kinds else 0
    return max(recorded_count, covered_flag)


_SCHEDULED_PLANNING_PROFILE_ERRORS = (
    DevelopmentPlanError,
    MaintenanceRuleError,
    PolicyRegistryError,
    ProjectionRuleError,
    ReferenceSnapshotError,
    ResourcePlanningError,
    V2MaintenanceError,
    VirtualRecruitmentError,
    VirtualPlayerConfigError,
)


@dataclass(frozen=True, slots=True)
class _MaintenanceExecutionReceiptContext:
    operation_id: str
    attempt_ordinal: int
    request_digest: str
    requested_at: datetime
    request_digest_schema: int = 3
    safety_started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _MaintenancePlanningSnapshot:
    profile: BotProfile
    guests: tuple[Guest, ...]
    buildings: tuple[Building, ...]
    technologies: tuple[PlayerTechnology, ...]
    gear_items: tuple[GearItem, ...]
    strength: StrengthSummary
    paid_guest_ids: frozenset[int]
    troop_counts: tuple[tuple[str, int], ...]
    medicine_items: tuple[InventoryItem, ...]
    guest_skills: tuple[GuestSkill, ...]
    skills: tuple[Skill, ...]
    warehouse_items: tuple[InventoryItem, ...]
    inventory_templates: tuple[ItemTemplate, ...]
    production_basis: ResourceProductionBasis
    policy_release: BotPolicyRelease | None
    grain_template: ItemTemplate | None = None
    virtual_skill_books: tuple[ItemTemplate, ...] = ()
    virtual_skills: tuple[Skill, ...] = ()
    virtual_gear_templates: tuple[GearTemplate, ...] = ()
    virtual_inventory_templates: tuple[ItemTemplate, ...] = ()
    rare_inventory_quantity_today: int = 0
    recruitment_pool_silver_costs: tuple[tuple[str, int], ...] = ()
    growth_control_snapshots: tuple[tuple[str, str, VirtualPlayerGrowthControlSnapshot | None], ...] = ()
    growth_control_snapshots_preloaded: bool = False


@dataclass(frozen=True, slots=True)
class _VirtualProjectionPools:
    skill_books: tuple[ItemTemplate, ...]
    skills: tuple[Skill, ...]
    gear_templates: tuple[GearTemplate, ...]
    inventory_templates: tuple[ItemTemplate, ...]
    rare_inventory_quantity_today: int


def _preloaded_growth_control_snapshot(
    planning_snapshot: _MaintenancePlanningSnapshot | None,
    *,
    region: str,
    prestige_band: str,
) -> tuple[VirtualPlayerGrowthControlSnapshot | None, bool]:
    if planning_snapshot is None or not planning_snapshot.growth_control_snapshots_preloaded:
        return None, False
    route = (str(region), str(prestige_band))
    for snapshot_region, snapshot_band, snapshot in planning_snapshot.growth_control_snapshots:
        if (snapshot_region, snapshot_band) == route:
            return snapshot, True
    # A preload marker only suppresses the resolver for a route that was
    # explicitly included in the batch read.  An uncovered route must retain
    # the legacy single-route lookup semantics.
    return None, False


@dataclass(slots=True)
class _CandidateGenerationState:
    """Materialized candidate outputs shared by the planner and assessor."""

    training_candidates: tuple[DevelopmentIntent, ...] = ()
    candidate_metadata: dict[str, tuple[Guest, int, int, tuple[tuple[str, int], ...]]] = dataclass_field(
        default_factory=dict,
    )
    skill_candidates: tuple[DevelopmentIntent, ...] = ()
    skill_specs: dict[str, MaintenanceActionSpec] = dataclass_field(default_factory=dict)
    equipment_candidates: tuple[DevelopmentIntent, ...] = ()
    equipment_specs: dict[str, MaintenanceActionSpec] = dataclass_field(default_factory=dict)
    building_quotes: tuple[BuildingUpgradeQuote, ...] = ()
    building_candidates: tuple[DevelopmentIntent, ...] = ()
    building_specs: dict[str, MaintenanceActionSpec] = dataclass_field(default_factory=dict)
    technology_quotes: tuple[TechnologyUpgradeQuote, ...] = ()
    technology_candidates: tuple[DevelopmentIntent, ...] = ()
    technology_specs: dict[str, MaintenanceActionSpec] = dataclass_field(default_factory=dict)
    inventory_candidates: tuple[DevelopmentIntent, ...] = ()
    inventory_specs: dict[str, MaintenanceActionSpec] = dataclass_field(default_factory=dict)
    troop_candidates: tuple[DevelopmentIntent, ...] = ()
    troop_quotes: dict[str, TroopRecruitmentQuote] = dataclass_field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _DeferredCandidateGroup:
    """Selection group whose candidate stages may be materialized on demand."""

    name: str
    mode: str
    stage_names: tuple[str, ...] = ()
    coverage_kind: str | None = None
    allowed_coverage_kinds: frozenset[str] | None = None
    excluded_coverage_kinds: frozenset[str] = frozenset()
    fixed_candidates: tuple[DevelopmentIntent, ...] = ()
    cycle_filtered: bool = False
    exclude_recovery: bool = False
    resource_barrier: bool = False
    resource_recovery: bool = False


@dataclass(frozen=True, slots=True)
class MaintenancePlan:
    profile_id: int
    manor_id: int
    expected_sequence: int
    trigger_policy: MaintenanceTriggerPolicy
    planned_at: datetime
    routing_revision: int
    engine_version: int
    rng_version: int
    plan_schema_version: int
    policy_version: int
    policy_checksum: str
    development_plan: BotDevelopmentPlan
    growth_policy: PrestigeBandGrowthPolicy
    profile_state: str
    region: str
    current_prestige_band: str
    reference_snapshot_version: int
    control_snapshot_digest: str
    reference_selection: ReferenceSelection
    target_reference_selection: ReferenceSelection | None
    strength_before: StrengthSummary
    strength_budget_entries_before: tuple[StrengthBudgetEntry, ...]
    resource_production_deltas: tuple[tuple[str, int], ...]
    forced_settlement_decision: ForcedSettlementDecision
    salary_quote: SalaryBatchQuote
    resource_planning_snapshot: ResourcePlanningSnapshot
    last_strength_increase_at_before: datetime | None
    next_growth_at_before: datetime | None
    next_growth_at_after: datetime | None
    next_growth_at_after_no_action: datetime | None
    action_kind: str
    target_id: int | None
    training_levels: int
    rng_seed: int | None
    troop_recruitment_quote: TroopRecruitmentQuote | None
    medicine_quote: MedicineUseQuote | None
    action_spec: MaintenanceActionSpec | None
    precondition_digest: str
    intent: DevelopmentIntent | None
    candidate_assessments: tuple[CandidateAssessment, ...]
    calibration_route: CalibrationRoute | None
    target_calibration_route: CalibrationRoute | None
    minimum_guest_count: int | None
    minimum_guest_level: int | None
    guest_rarity_cap: str | None
    max_guest_level_step: int | None
    arena_growth_objective: ArenaGrowthObjective | None
    ordinary_guest_count_target: int | None = None
    arena_excluded_training_guest_ids: tuple[int, ...] = ()
    cycle_covered_action_kinds: tuple[str, ...] = ()
    cycle_action_kind_counts: tuple[tuple[str, int], ...] = ()
    cycle_action_attempt_counts: tuple[tuple[str, int], ...] = ()
    cycle_coverage_debt: tuple[tuple[str, int], ...] = ()
    cycle_pacing: ArchetypePacing | None = None
    economic_recovery_mode: bool = False
    candidate_exclusions: tuple[str, ...] = ()
    candidate_generation_coverage_kinds: tuple[str, ...] = ()
    candidate_pool_cooldown_kinds: tuple[str, ...] = ()
    technology_candidate_rejections: tuple[tuple[str, str], ...] = ()
    troop_candidate_rejections: tuple[tuple[str, str], ...] = ()
    scheduled_cycle_slot_due: bool = False
    domain_availability: tuple[tuple[str, tuple[datetime, ...]], ...] = ()
    virtual_projection_pools: _VirtualProjectionPools | None = dataclass_field(
        default=None,
        compare=False,
        repr=False,
    )
    planning_snapshot: _MaintenancePlanningSnapshot | None = dataclass_field(
        default=None,
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        for field in ("profile_id", "manor_id"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise V2MaintenanceError(f"{field} must be a positive integer")
        if (
            isinstance(self.expected_sequence, bool)
            or not isinstance(self.expected_sequence, int)
            or self.expected_sequence < 0
        ):
            raise V2MaintenanceError("expected_sequence must be a non-negative integer")
        if not isinstance(self.trigger_policy, MaintenanceTriggerPolicy):
            raise V2MaintenanceError("trigger_policy must be a MaintenanceTriggerPolicy")
        if timezone.is_naive(self.planned_at):
            raise V2MaintenanceError("planned_at must be timezone-aware")
        if (
            isinstance(self.routing_revision, bool)
            or not isinstance(self.routing_revision, int)
            or self.routing_revision < 0
        ):
            raise V2MaintenanceError("routing_revision must be a non-negative integer")
        if self.engine_version != V2_MAINTENANCE_ENGINE_VERSION:
            raise V2MaintenanceError("V2 maintenance plan requires engine_version=2")
        for field in (
            "rng_version",
            "plan_schema_version",
            "policy_version",
            "reference_snapshot_version",
        ):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise V2MaintenanceError(f"{field} must be a positive integer")
        if not isinstance(self.policy_checksum, str) or not self.policy_checksum:
            raise V2MaintenanceError("policy_checksum must not be empty")
        if type(self.scheduled_cycle_slot_due) is not bool:
            raise V2MaintenanceError("scheduled_cycle_slot_due must be a boolean")
        for domain_name, completion_times in self.domain_availability:
            if not isinstance(domain_name, str) or not domain_name:
                raise V2MaintenanceError("domain availability names must be non-empty strings")
            if tuple(sorted(completion_times)) != tuple(completion_times):
                raise V2MaintenanceError("domain availability timestamps must be ordered")
            if any(timezone.is_naive(value) for value in completion_times):
                raise V2MaintenanceError("domain availability timestamps must be timezone-aware")
        if self.policy_version == 2:
            if not isinstance(self.control_snapshot_digest, str) or len(self.control_snapshot_digest) != 64:
                raise V2MaintenanceError("policy 2 maintenance requires a frozen control snapshot digest")
            try:
                bytes.fromhex(self.control_snapshot_digest)
            except ValueError as exc:
                raise V2MaintenanceError("control_snapshot_digest must be a SHA-256 hex digest") from exc
        if not isinstance(self.development_plan, BotDevelopmentPlan):
            raise V2MaintenanceError("development_plan must be a BotDevelopmentPlan")
        if self.development_plan.schema_version != self.plan_schema_version:
            raise V2MaintenanceError("development plan schema does not match the profile identity")
        if not isinstance(self.growth_policy, PrestigeBandGrowthPolicy):
            raise V2MaintenanceError("growth_policy must be a PrestigeBandGrowthPolicy")
        if not isinstance(self.profile_state, str) or not self.profile_state:
            raise V2MaintenanceError("profile_state must not be empty")
        if not isinstance(self.region, str) or not self.region:
            raise V2MaintenanceError("region must not be empty")
        if not isinstance(self.current_prestige_band, str) or not self.current_prestige_band:
            raise V2MaintenanceError("current_prestige_band must not be empty")
        if not isinstance(self.reference_selection, ReferenceSelection):
            raise V2MaintenanceError("reference_selection must be a ReferenceSelection")
        if self.reference_selection.prestige_band != self.current_prestige_band:
            raise V2MaintenanceError("reference selection does not match the current prestige band")
        if self.target_reference_selection is not None and not isinstance(
            self.target_reference_selection,
            ReferenceSelection,
        ):
            raise V2MaintenanceError("target_reference_selection must be a ReferenceSelection or None")
        if not isinstance(self.strength_before, StrengthSummary):
            raise V2MaintenanceError("strength_before must be a StrengthSummary")
        if any(not isinstance(entry, StrengthBudgetEntry) for entry in self.strength_budget_entries_before):
            raise V2MaintenanceError("strength_budget_entries_before must contain StrengthBudgetEntry values")
        if not isinstance(
            self.forced_settlement_decision,
            ForcedSettlementDecision,
        ):
            raise V2MaintenanceError("forced_settlement_decision must be a ForcedSettlementDecision")
        normalized_production_deltas: list[tuple[str, int]] = []
        seen_resources: set[str] = set()
        for entry in self.resource_production_deltas:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise V2MaintenanceError("resource_production_deltas must contain resource/delta pairs")
            resource, delta = entry
            if resource not in {ResourceType.SILVER, ResourceType.GRAIN}:
                raise V2MaintenanceError(f"unsupported resource production delta: {resource!r}")
            if resource in seen_resources:
                raise V2MaintenanceError(f"duplicate resource production delta: {resource}")
            if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0:
                raise V2MaintenanceError("resource production deltas must be non-zero integers")
            seen_resources.add(resource)
            normalized_production_deltas.append((resource, delta))
        if tuple(sorted(normalized_production_deltas)) != self.resource_production_deltas:
            raise V2MaintenanceError("resource_production_deltas must use canonical resource order")
        requested_silver = max(0, dict(self.resource_production_deltas).get(ResourceType.SILVER, 0))
        requested_grain = max(0, dict(self.resource_production_deltas).get(ResourceType.GRAIN, 0))
        if (
            self.forced_settlement_decision.silver_units > requested_silver
            or self.forced_settlement_decision.grain_units > requested_grain
        ):
            raise V2MaintenanceError("forced settlement exceeds the frozen production request")
        if not isinstance(self.salary_quote, SalaryBatchQuote):
            raise V2MaintenanceError("salary_quote must be a SalaryBatchQuote")
        if not isinstance(self.resource_planning_snapshot, ResourcePlanningSnapshot):
            raise V2MaintenanceError("resource_planning_snapshot must be a ResourcePlanningSnapshot")
        if self.policy_version == 2 and self.resource_planning_snapshot.salary_enabled:
            raise V2MaintenanceError("policy-2 virtual-player maintenance must not enable guest salary")
        if self.resource_planning_snapshot.current_salary_quote != self.salary_quote:
            raise V2MaintenanceError("resource planning salary quote differs from the plan salary quote")
        if self.resource_planning_snapshot.production_deltas != self.resource_production_deltas:
            raise V2MaintenanceError("resource planning production differs from the plan production")
        if self.salary_quote.guest_ids != tuple(sorted(self.salary_quote.guest_ids)):
            raise V2MaintenanceError("salary guest ids must use canonical order")
        if self.salary_quote.unpaid_guest_ids != tuple(sorted(self.salary_quote.unpaid_guest_ids)):
            raise V2MaintenanceError("unpaid salary guest ids must use canonical order")
        if not set(self.salary_quote.unpaid_guest_ids).issubset(self.salary_quote.guest_ids):
            raise V2MaintenanceError("unpaid salary guests must belong to the Manor")
        if (
            isinstance(self.salary_quote.total_amount, bool)
            or not isinstance(self.salary_quote.total_amount, int)
            or self.salary_quote.total_amount < 0
        ):
            raise V2MaintenanceError("salary total must be a non-negative integer")
        if self.last_strength_increase_at_before is not None and timezone.is_naive(
            self.last_strength_increase_at_before
        ):
            raise V2MaintenanceError("last_strength_increase_at_before must be timezone-aware")
        for field in (
            "next_growth_at_before",
            "next_growth_at_after",
            "next_growth_at_after_no_action",
        ):
            value = getattr(self, field)
            if value is not None and timezone.is_naive(value):
                raise V2MaintenanceError(f"{field} must be timezone-aware")
        if self.intent is None:
            if (
                self.action_kind
                or self.target_id is not None
                or self.training_levels != 0
                or self.rng_seed is not None
                or self.troop_recruitment_quote is not None
                or self.medicine_quote is not None
                or self.action_spec is not None
            ):
                raise V2MaintenanceError("an empty maintenance intent must not carry action metadata")
        else:
            if not isinstance(self.intent, DevelopmentIntent):
                raise V2MaintenanceError("intent must be a DevelopmentIntent")
            if self.action_kind != self.intent.action_kind:
                raise V2MaintenanceError("maintenance action_kind must match its intent")
            if self.intent.source_prestige_band != self.current_prestige_band:
                raise V2MaintenanceError("maintenance intent source does not match the current prestige band")
            if self.action_kind == "training":
                if isinstance(self.target_id, bool) or not isinstance(self.target_id, int) or self.target_id < 1:
                    raise V2MaintenanceError("training maintenance requires a positive target_id")
                if self.intent.business_key != f"training:guest:{self.target_id}":
                    raise V2MaintenanceError("training intent does not match the selected target")
                if (
                    isinstance(self.training_levels, bool)
                    or not isinstance(self.training_levels, int)
                    or self.training_levels < 1
                ):
                    raise V2MaintenanceError("training maintenance requires positive training_levels")
                if isinstance(self.rng_seed, bool) or not isinstance(self.rng_seed, int) or self.rng_seed < 0:
                    raise V2MaintenanceError("training maintenance requires a non-negative rng_seed")
                if self.troop_recruitment_quote is not None:
                    raise V2MaintenanceError("training maintenance must not carry a troop quote")
                if self.medicine_quote is not None:
                    raise V2MaintenanceError("training maintenance must not carry a medicine quote")
                if self.action_spec is not None:
                    raise V2MaintenanceError("training maintenance must not carry an action spec")
            elif self.action_kind == "troop_recruitment":
                quote = self.troop_recruitment_quote
                if not isinstance(quote, TroopRecruitmentQuote):
                    raise V2MaintenanceError("troop recruitment maintenance requires a typed quote")
                if self.target_id is not None or self.training_levels != 0 or self.rng_seed is not None:
                    raise V2MaintenanceError("troop recruitment must not reuse training metadata")
                if quote.manor_id != self.manor_id:
                    raise V2MaintenanceError("troop recruitment quote does not belong to the plan Manor")
                if self.intent.business_key != (f"troop_recruitment:{quote.troop_key}:{quote.quantity}"):
                    raise V2MaintenanceError("troop recruitment intent does not match its quote")
                if self.medicine_quote is not None:
                    raise V2MaintenanceError("troop recruitment must not carry a medicine quote")
                if self.action_spec is not None:
                    raise V2MaintenanceError("troop recruitment must not carry an action spec")
            elif self.action_kind == "guest_healing":
                medicine_quote_value = self.medicine_quote
                if not isinstance(medicine_quote_value, MedicineUseQuote):
                    raise V2MaintenanceError("guest healing maintenance requires a typed medicine quote")
                if isinstance(self.target_id, bool) or not isinstance(self.target_id, int) or self.target_id < 1:
                    raise V2MaintenanceError("guest healing maintenance requires a positive target_id")
                if self.training_levels != 0 or self.rng_seed is not None or self.troop_recruitment_quote is not None:
                    raise V2MaintenanceError("guest healing must not reuse growth action metadata")
                if medicine_quote_value.manor_id != self.manor_id or medicine_quote_value.guest_id != self.target_id:
                    raise V2MaintenanceError("medicine quote does not belong to the plan target")
                if self.intent.business_key != (
                    f"guest_healing:guest:{self.target_id}:item:{medicine_quote_value.item_key}"
                ):
                    raise V2MaintenanceError("guest healing intent does not match its medicine quote")
                if self.action_spec is not None:
                    raise V2MaintenanceError("guest healing must not carry an action spec")
            elif self.action_kind == GuestRecruitmentActionSpec.action_kind:
                spec = self.action_spec
                if not isinstance(spec, GuestRecruitmentActionSpec):
                    raise V2MaintenanceError("guest recruitment maintenance requires a typed action spec")
                if self.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION:
                    raise V2MaintenanceError("instant guest recruitment is reserved for arena acceleration")
                if self.intent.business_key != spec.business_key:
                    raise V2MaintenanceError("guest recruitment intent does not match its action spec")
                if (
                    self.target_id is not None
                    or self.training_levels != 0
                    or self.rng_seed is not None
                    or self.troop_recruitment_quote is not None
                    or self.medicine_quote is not None
                ):
                    raise V2MaintenanceError("guest recruitment must not reuse another action's metadata")
            elif self.action_kind in {
                BuildingUpgradeActionSpec.action_kind,
                EquipmentEquipActionSpec.action_kind,
                SkillLearningActionSpec.action_kind,
                InventoryAcquisitionActionSpec.action_kind,
                TechnologyUpgradeActionSpec.action_kind,
            }:
                spec = self.action_spec
                if not isinstance(
                    spec,
                    (
                        BuildingUpgradeActionSpec,
                        EquipmentEquipActionSpec,
                        InventoryAcquisitionActionSpec,
                        SkillLearningActionSpec,
                        TechnologyUpgradeActionSpec,
                    ),
                ):
                    raise V2MaintenanceError("typed maintenance action requires a matching action spec")
                if spec.action_kind != self.action_kind:
                    raise V2MaintenanceError("maintenance action spec kind does not match its intent")
                if self.intent.business_key != spec.business_key:
                    raise V2MaintenanceError("maintenance action spec does not match its intent")
                if (
                    self.training_levels != 0
                    or self.rng_seed is not None
                    or self.troop_recruitment_quote is not None
                    or self.medicine_quote is not None
                ):
                    raise V2MaintenanceError("typed maintenance action must not reuse legacy action metadata")
                if isinstance(
                    spec,
                    (EquipmentEquipActionSpec, SkillLearningActionSpec),
                ):
                    if self.target_id != spec.guest_id:
                        raise V2MaintenanceError("guest maintenance target does not match its action spec")
                elif self.target_id is not None:
                    raise V2MaintenanceError("non-guest typed maintenance action must not carry a target_id")
            else:
                raise V2MaintenanceError(f"unsupported V2 maintenance action: {self.action_kind}")
        if any(not isinstance(assessment, CandidateAssessment) for assessment in self.candidate_assessments):
            raise V2MaintenanceError("candidate_assessments must contain CandidateAssessment values")
        assessment_keys = tuple(assessment.intent.business_key for assessment in self.candidate_assessments)
        if len(assessment_keys) != len(set(assessment_keys)):
            raise V2MaintenanceError("candidate assessments must have unique business keys")
        if self.intent is not None and self.intent.business_key not in set(assessment_keys):
            raise V2MaintenanceError("selected intent must have a candidate assessment")
        target_band = self.current_prestige_band if self.intent is None else self.intent.target_prestige_band
        transition_distance = abs(PRESTIGE_BANDS.index(self.current_prestige_band) - PRESTIGE_BANDS.index(target_band))
        if transition_distance == 1:
            if self.target_reference_selection is None:
                raise V2MaintenanceError("adjacent-band maintenance requires a target reference selection")
            if self.target_reference_selection.prestige_band != target_band:
                raise V2MaintenanceError("target reference selection does not match the maintenance intent")
        elif self.target_reference_selection is not None:
            raise V2MaintenanceError("target reference selection is only valid for adjacent-band maintenance")
        if not isinstance(self.precondition_digest, str) or len(self.precondition_digest) != 64:
            raise V2MaintenanceError("precondition_digest must be a SHA-256 hex digest")
        try:
            bytes.fromhex(self.precondition_digest)
        except ValueError as exc:
            raise V2MaintenanceError("precondition_digest must be a SHA-256 hex digest") from exc
        if self.calibration_route is not None and (
            self.calibration_route.policy_version != self.policy_version
            or self.calibration_route.prestige_band != self.current_prestige_band
        ):
            raise V2MaintenanceError("calibration route does not match the plan identity")
        if self.target_calibration_route is not None and (
            self.target_reference_selection is None
            or self.target_calibration_route.policy_version != self.policy_version
            or self.target_calibration_route.prestige_band != self.target_reference_selection.prestige_band
        ):
            raise V2MaintenanceError("target calibration route does not match the plan identity")
        for field in ("minimum_guest_count", "minimum_guest_level"):
            value = getattr(self, field)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise V2MaintenanceError(f"{field} must be a non-negative integer or None")
        object.__setattr__(
            self,
            "ordinary_guest_count_target",
            _normalize_ordinary_guest_count_target(self.ordinary_guest_count_target),
        )
        if self.ordinary_guest_count_target is not None and (
            self.policy_version != 2 or self.trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED
        ):
            raise V2MaintenanceError("ordinary guest count target is only valid for scheduled policy-2 maintenance")
        if self.max_guest_level_step is not None and (
            isinstance(self.max_guest_level_step, bool)
            or not isinstance(self.max_guest_level_step, int)
            or self.max_guest_level_step < 1
        ):
            raise V2MaintenanceError("max_guest_level_step must be a positive integer or None")
        if self.guest_rarity_cap is not None and self.guest_rarity_cap not in _GUEST_RARITY_RANK:
            raise V2MaintenanceError("recruitment_rarity_cap must use a configured guest rarity")
        if self.arena_growth_objective is not None:
            if not isinstance(self.arena_growth_objective, ArenaGrowthObjective):
                raise V2MaintenanceError("arena_growth_objective must be an ArenaGrowthObjective or None")
            if self.trigger_policy.trigger is not MaintenanceTrigger.ARENA_ACCELERATION:
                raise V2MaintenanceError("arena growth objective requires arena acceleration")
            if self.minimum_guest_count != self.arena_growth_objective.critical_guest_count:
                raise V2MaintenanceError("arena growth objective guest count differs from the compatibility alias")
            if self.minimum_guest_level != self.arena_growth_objective.minimum_guest_level:
                raise V2MaintenanceError("arena growth objective guest level differs from the compatibility alias")
            if self.guest_rarity_cap != self.arena_growth_objective.recruitment_rarity_cap:
                raise V2MaintenanceError("arena growth objective rarity cap differs from the compatibility alias")
            if self.max_guest_level_step != self.arena_growth_objective.max_guest_level_step:
                raise V2MaintenanceError("arena growth objective level step differs from the compatibility alias")
            for assessment in self.candidate_assessments:
                if assessment.event_power_cap is not None and (
                    assessment.event_power_cap != self.arena_growth_objective.selected_power_upper_bound
                ):
                    raise V2MaintenanceError("candidate event power cap differs from the arena growth objective")
        elif any(assessment.event_power_cap is not None for assessment in self.candidate_assessments):
            raise V2MaintenanceError("candidate event power projection requires an arena growth objective")
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 1
            for value in self.arena_excluded_training_guest_ids
        ):
            raise V2MaintenanceError("arena excluded training guest ids must be positive integers")
        if tuple(dict.fromkeys(self.arena_excluded_training_guest_ids)) != self.arena_excluded_training_guest_ids:
            raise V2MaintenanceError("arena excluded training guest ids must be unique")
        normalized_covered = tuple(
            dict.fromkeys(str(value).strip() for value in self.cycle_covered_action_kinds if str(value).strip())
        )
        if len(normalized_covered) != len(self.cycle_covered_action_kinds):
            raise V2MaintenanceError("cycle covered action kinds must be unique and non-empty")
        object.__setattr__(self, "cycle_covered_action_kinds", normalized_covered)
        object.__setattr__(
            self,
            "cycle_action_kind_counts",
            _normalize_cycle_action_kind_counts(self.cycle_action_kind_counts),
        )
        object.__setattr__(
            self,
            "cycle_action_attempt_counts",
            _normalize_cycle_action_kind_counts(self.cycle_action_attempt_counts),
        )
        object.__setattr__(
            self,
            "cycle_coverage_debt",
            _normalize_cycle_coverage_debt(self.cycle_coverage_debt),
        )
        if self.cycle_coverage_debt and (
            self.policy_version != 2 or self.trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED
        ):
            raise V2MaintenanceError("cycle coverage debt is only valid for scheduled policy-2 maintenance")
        if type(self.economic_recovery_mode) is not bool:
            raise V2MaintenanceError("economic_recovery_mode must be a boolean")
        if self.cycle_pacing is not None and not isinstance(self.cycle_pacing, ArchetypePacing):
            raise V2MaintenanceError("cycle_pacing must be an ArchetypePacing or None")
        if self.cycle_pacing is not None and (
            self.policy_version != 2 or self.trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED
        ):
            raise V2MaintenanceError("cycle_pacing is only valid for scheduled policy-2 maintenance")
        normalized_exclusions = tuple(
            dict.fromkeys(str(value).strip() for value in self.candidate_exclusions if str(value).strip())
        )
        if len(normalized_exclusions) != len(self.candidate_exclusions):
            raise V2MaintenanceError("candidate exclusions must be unique and non-empty")
        object.__setattr__(self, "candidate_exclusions", normalized_exclusions)
        normalized_technology_rejections: dict[str, str] = {}
        for raw_item in self.technology_candidate_rejections:
            if not isinstance(raw_item, (tuple, list)) or len(raw_item) != 2:
                raise V2MaintenanceError("technology candidate rejections must contain key/reason pairs")
            technology_key = str(raw_item[0]).strip()
            rejection_reason = str(raw_item[1]).strip()
            if not technology_key or not rejection_reason:
                raise V2MaintenanceError("technology candidate rejections must be non-empty")
            if technology_key in normalized_technology_rejections:
                raise V2MaintenanceError("technology candidate rejection keys must be unique")
            normalized_technology_rejections[technology_key] = rejection_reason
        object.__setattr__(
            self,
            "technology_candidate_rejections",
            tuple(sorted(normalized_technology_rejections.items())),
        )
        normalized_troop_rejections: dict[str, str] = {}
        for raw_item in self.troop_candidate_rejections:
            if not isinstance(raw_item, (tuple, list)) or len(raw_item) != 2:
                raise V2MaintenanceError("troop candidate rejections must contain class/reason pairs")
            troop_class = str(raw_item[0]).strip()
            rejection_reason = str(raw_item[1]).strip()
            if not troop_class or not rejection_reason:
                raise V2MaintenanceError("troop candidate rejections must be non-empty")
            if troop_class in normalized_troop_rejections:
                raise V2MaintenanceError("troop candidate rejection keys must be unique")
            normalized_troop_rejections[troop_class] = rejection_reason
        object.__setattr__(
            self,
            "troop_candidate_rejections",
            tuple(sorted(normalized_troop_rejections.items())),
        )
        normalized_generation_kinds = tuple(
            dict.fromkeys(
                str(value).strip() for value in self.candidate_generation_coverage_kinds if str(value).strip()
            )
        )
        if any(kind not in _ORDINARY_CYCLE_COVERAGE_KINDS for kind in normalized_generation_kinds):
            raise V2MaintenanceError("candidate generation coverage kinds contain an unsupported kind")
        if (
            tuple(kind for kind in _ORDINARY_CYCLE_COVERAGE_KINDS if kind in normalized_generation_kinds)
            != normalized_generation_kinds
        ):
            raise V2MaintenanceError("candidate generation coverage kinds must use canonical order")
        object.__setattr__(self, "candidate_generation_coverage_kinds", normalized_generation_kinds)
        normalized_cooldown_kinds = tuple(
            kind
            for kind in _ORDINARY_CYCLE_COVERAGE_KINDS
            if kind in {str(value).strip() for value in self.candidate_pool_cooldown_kinds if str(value).strip()}
        )
        if normalized_cooldown_kinds and (
            self.policy_version != 2 or self.trigger_policy.trigger is not MaintenanceTrigger.SCHEDULED
        ):
            raise V2MaintenanceError("candidate pool cooldowns are only valid for scheduled policy-2 maintenance")
        object.__setattr__(self, "candidate_pool_cooldown_kinds", normalized_cooldown_kinds)

    @property
    def reference_sample_count(self) -> int:
        return self.reference_selection.local_sample_count

    @property
    def budget_before(self) -> tuple[StrengthBudgetEntry, ...]:
        return self.strength_budget_entries_before

    @property
    def selected_candidate_assessment(self) -> CandidateAssessment | None:
        if self.intent is None:
            return None
        return next(
            assessment
            for assessment in self.candidate_assessments
            if assessment.intent.business_key == self.intent.business_key
        )

    @property
    def recruitment_rarity_cap(self) -> str | None:
        """Canonical V2 name; guest_rarity_cap remains the external alias."""
        return self.guest_rarity_cap

    @property
    def requested_settlement_silver(self) -> int:
        return max(
            0,
            dict(self.resource_production_deltas).get(ResourceType.SILVER, 0),
        )

    @property
    def requested_settlement_grain(self) -> int:
        return max(
            0,
            dict(self.resource_production_deltas).get(ResourceType.GRAIN, 0),
        )


_QUANTITY_PHASE_REPEATABLE_RARITIES = (GuestRarity.BLACK, GuestRarity.GRAY)


_GUEST_RARITY_RANK = {rarity: rank for rank, rarity in enumerate(GUEST_RARITY_ORDER)}
