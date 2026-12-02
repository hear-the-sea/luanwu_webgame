"""虚拟玩家 V2 维护子系统门面模块（按单一职责拆分至 maintenance_*.py 子模块）。"""

# flake8: noqa: F401
from __future__ import annotations

import logging
from time import monotonic, sleep  # noqa: F401

from core.exceptions import (  # noqa: F401
    BuildingUpgradingError,
    EquipmentError,
    TechnologyConcurrentUpgradeLimitError,
    TechnologyMaxLevelError,
    TechnologyNotFoundError,
    TechnologyUpgradeInProgressError,
    TroopRecruitmentError,
)
from core.utils.cache_lock import acquire_action_lock, release_action_lock  # noqa: F401
from gameplay.services.arena.virtual_protection import (  # noqa: F401
    is_virtual_profile_arena_protected,
    is_virtual_profile_arena_training,
)
from gameplay.services.manor.core import start_building_upgrade_locked  # noqa: F401
from gameplay.services.resources import spend_resources_locked  # noqa: F401
from gameplay.services.runtime_configs import RuntimeRoutingError, read_virtual_player_routing  # noqa: F401
from gameplay.services.technology import get_troop_classes, quote_technology_upgrade  # noqa: F401
from guests.services.equipment import equip_guest_from_virtual_template_locked  # noqa: F401
from guests.services.recruitment_finalize_helpers import remaining_guest_capacity  # noqa: F401
from guests.services.salary import bulk_check_salary_paid  # noqa: F401
from guests.services.training import ensure_auto_training, reduce_training_time_for_guest  # noqa: F401

from . import profile_store  # noqa: F401
from .config import MaintenanceMode, load_virtual_player_config  # noqa: F401
from .growth_control import effective_growth_control_snapshots, growth_control_reference_selection  # noqa: F401
from .maintenance_action_specs import SkillLearningActionSpec  # noqa: F401
from .maintenance_arena_acceleration import (  # noqa: F401
    _accelerated_growth_outcome_from_maintenance,
    _committed_growth_outcome,
    _growth_execution_request_digest,
    _run_arena_v2_healing_sweep,
    accelerate_virtual_player_growth,
)
from .maintenance_arena_assignments import (  # noqa: F401
    _arena_training_assignment_has_commit_fence,
    _arena_training_assignment_is_reclaimable_stale,
    _persist_arena_training_assignment_from_plan,
    _uncommitted_maintenance_result,
    completed_busy_arena_training_assignments,
    discard_uncommitted_arena_training_assignment,
)
from .maintenance_candidate_helpers import (  # noqa: F401
    _apply_inventory_acquisition_locked,
    _available_medicine_items,
    _available_warehouse_items,
    _building_quote_matches_spec,
    _building_upgrade_quotes,
    _capacity_expansion_building_focuses,
    _equipped_gear_items,
    _growth_parameters_from_objective,
    _guest_healing_candidate,
    _guest_investment_tiers,
    _guest_recruitment_candidate,
    _guest_skills_for_guests,
    _healable_guests,
    _inventory_template_query_keys,
    _inventory_templates_for_profile,
    _load_virtual_projection_pools,
    _lock_virtual_inventory_templates_and_items,
    _next_v2_growth_at,
    _normalize_recruitment_rarity_cap,
    _quantity_phase_guest_template,
    _refresh_virtual_projection_pools_for_plan,
    _replace_virtual_pool_item,
    _salary_fallback_action_allowed,
    _skills_for_warehouse_items,
    _technology_quote_matches_spec,
    _technology_upgrade_quotes,
    _training_candidates,
    _troop_recruitment_candidates,
    _warehouse_grain_quantity_from_snapshot,
)
from .maintenance_candidates import (  # noqa: F401
    build_equipment_equip_candidates,
    build_inventory_acquisition_candidates,
    build_skill_learning_candidates,
)
from .maintenance_executor import (  # noqa: F401
    _assert_locked_profile_matches_plan,
    _raise_if_external_reconciliation_unresolved,
    _record_ordinary_salary_batch_locked,
    _run_ordinary_guest_healing_sweep_locked,
    execute_virtual_player_v2_maintenance_plan,
)
from .maintenance_lifecycle import (  # noqa: F401
    _apply_due_resource_production_settlement_locked,
    _should_reactivate_retired_player,
    apply_forced_resource_settlement_locked,
    reactivate_locked_virtual_player_profile,
    retire_locked_virtual_player_if_unprotected,
    retire_virtual_player_if_unprotected,
)
from .maintenance_models import (  # noqa: F401
    _ARENA_ACTION_KINDS,
    _ARENA_TRAINING_ASSIGNMENT_STALE_AFTER,
    _ARENA_V2_ACTION_KINDS,
    _CYCLE_COVERAGE_DEBT_MAX,
    _CYCLE_PAYLOAD_SCHEMA_VERSION,
    _CYCLE_RESULT_COMMIT_MAX_ATTEMPTS,
    _CYCLE_RESULT_COMMIT_RETRY_DELAYS_SECONDS,
    _ECONOMIC_RECOVERY_BUILDING_KEYS,
    _GUEST_RARITY_RANK,
    _ORDINARY_CYCLE_COVERAGE_KINDS,
    _ORDINARY_CYCLE_MIN_ACTION_COUNT_BY_KIND,
    _ORDINARY_CYCLE_MIN_ACTION_COUNTS,
    _QUANTITY_PHASE_REPEATABLE_RARITIES,
    _RESOURCE_WAIT_MAX_RETRIES,
    _RESOURCE_WAIT_REASONS,
    _SALARY_SAFE_ACTION_KINDS,
    _SCHEDULED_PLANNING_PROFILE_ERRORS,
    _SILVER_PRODUCTION_BUILDING_KEYS,
    _TECHNOLOGY_QUOTE_REJECTION_REASONS,
    SCHEDULED_MAINTENANCE_BATCH_LOCK_TIMEOUT_SECONDS,
    SCHEDULED_MAINTENANCE_BUDGET_CHUNK_SIZE,
    SCHEDULED_MAINTENANCE_DEFAULT_BATCH_SIZE,
    SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP,
    V2_MAINTENANCE_ENGINE_VERSION,
    GuestRecruitmentTemplateChangedError,
    InventoryAcquisitionUnavailable,
    MaintenanceExecutionConflict,
    MaintenancePlan,
    V2MaintenanceError,
    _arena_action_is_allowed,
    _atomic_if_requested,
    _AtomicResult,
    _CandidateGenerationState,
    _configured_projection_keys,
    _coverage_debt_deficit_from_counts,
    _cycle_action_attempt_counts_from_payload,
    _cycle_action_kind_counts_from_payload,
    _cycle_coverage_debt_for_existing_payload,
    _cycle_coverage_debt_for_new_cycle,
    _decrement_cycle_coverage_debt,
    _DeferredCandidateGroup,
    _economic_recovery_building_focuses,
    _economic_recovery_score,
    _MaintenanceExecutionReceiptContext,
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
    _V2MaintenanceCandidateRejected,
    _V2MaintenanceOutcomeError,
    _virtual_troop_grain_rate_budget,
    _VirtualProjectionPools,
)
from .maintenance_orchestration import (  # noqa: F401
    _execute_virtual_player_v2_maintenance_with_receipt,
    _run_v2_maintenance_attempt,
    maintain_virtual_player_v2,
)
from .maintenance_planner import (  # noqa: F401
    _build_v2_maintenance_plan_from_profile,
    build_virtual_player_v2_maintenance_plan,
)
from .maintenance_preconditions import (  # noqa: F401
    _current_domain_availability_for_profile,
    _datetime_payload,
    _domain_availability_payload,
    _domain_availability_snapshot,
    _domain_retry_at,
    _equipment_inventory_precondition_payload,
    _equipment_target_gear_precondition_payload,
    _forced_settlement_payload,
    _guest_precondition_payload,
    _intent_payload,
    _maintenance_context,
    _maintenance_precondition_digest,
    _maintenance_reference_for_band,
    _manor_precondition_payload,
    _normalize_optional_non_negative_int,
    _normalize_optional_positive_int,
    _profile_precondition_payload,
    _reference_selection_payload,
    _resolve_maintenance_policy,
    _salary_quote_payload,
    _strength_payload,
    _troop_counts_by_key,
)
from .maintenance_read_models import build_locked_snapshot_strength as _build_locked_snapshot_strength  # noqa: F401
from .maintenance_read_models import guest_arena_power as _guest_arena_power
from .maintenance_rules import next_normal_strength_check_at  # noqa: F401
from .maintenance_scheduled_cycles import (  # noqa: F401
    _cap_policy2_cycle_restart_schedule,
    _coverage_gap_identity,
    _create_maintenance_execution_receipt,
    _cycle_allows_post_commit_retry,
    _cycle_child_operation_id,
    _cycle_preamble_operation_id,
    _cycle_request_marker,
    _finish_or_defer_safety_attempt,
    _finish_safety_attempt_best_effort,
    _finish_safety_attempts_best_effort,
    _gap_has_future_domain_completion,
    _is_retryable_cycle_result_lock_error,
    _merge_coverage_gaps,
    _open_policy2_scheduled_cycle,
    _record_policy2_scheduled_cycle_result,
    _record_policy2_scheduled_cycle_result_with_retry,
    _record_policy2_scheduled_cycle_retry,
)
from .maintenance_scheduler import (  # noqa: F401
    _execute_scheduled_maintenance_chunk,
    _maintain_due_virtual_players_v2,
    _retire_due_v2_profiles,
    _scheduled_planning_snapshots,
    _scheduled_planning_snapshots_with_profile_isolation,
    maintain_due_virtual_players,
)
from .maintenance_upgrade_candidates import (  # noqa: F401
    build_building_upgrade_candidates,
    build_technology_upgrade_candidates,
)
from .reference_snapshots import load_manor_strength_summary  # noqa: F401
from .safety_metrics import start_maintenance_attempt  # noqa: F401
from .safety_preflight import check_v2_development_write_preflight  # noqa: F401
from .strategy import development_plan_catalog_v1, parse_development_plan  # noqa: F401
from .virtual_candidate_pools import (  # noqa: F401
    build_virtual_equipment_candidates,
    build_virtual_inventory_batch_candidate,
    build_virtual_skill_learning_candidates,
    build_virtual_troop_candidates,
)

logger = logging.getLogger(__name__)

__all__ = [
    "MaintenancePlan",
    "SCHEDULED_MAINTENANCE_DEFAULT_BATCH_SIZE",
    "V2MaintenanceError",
    "accelerate_virtual_player_growth",
    "build_virtual_player_v2_maintenance_plan",
    "execute_virtual_player_v2_maintenance_plan",
    "maintain_due_virtual_players",
    "maintain_virtual_player_v2",
    "reactivate_locked_virtual_player_profile",
    "retire_locked_virtual_player_if_unprotected",
    "retire_virtual_player_if_unprotected",
]
