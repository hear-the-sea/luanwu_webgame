"""虚拟玩家 V2 到期批量扫描、预加载隔离与分块预算调度器。"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import datetime
from time import monotonic

from django.db import DatabaseError, connection, transaction
from django.db.models import Case, CharField, Count, DateTimeField, Exists, F, Func, OuterRef, Q, Subquery, When
from django.db.models.expressions import Expression, RawSQL
from django.db.models.functions import Cast, Collate
from django.utils import timezone

from core.utils.cache_lock import acquire_action_lock, release_action_lock
from gameplay.models import (
    BotMaintenanceCycle,
    BotMaintenanceRecovery,
    BotPolicyRelease,
    BotProfile,
    Building,
    InventoryItem,
    ItemTemplate,
    PlayerTechnology,
    PlayerTroop,
)
from gameplay.services.inventory.core import GRAIN_ITEM_KEY
from gameplay.services.resources import load_resource_production_bases
from gameplay.services.runtime_configs import RuntimeRoutingError, RuntimeRoutingSnapshot, read_virtual_player_routing
from guests.models import GearItem, Guest, GuestSkill
from guests.services.salary import bulk_check_salary_paid

from . import profile_store
from .config import MaintenanceMode, load_virtual_player_v2_config
from .contracts import MaintenanceOutcome, MaintenanceResult, MaintenanceTrigger
from .database_clock import database_utc_sql_expression, normalize_database_utc
from .growth_control import effective_growth_control_snapshots
from .maintenance_candidate_helpers import (
    _healable_guests,
    _inventory_template_query_keys,
    _load_virtual_projection_pools,
    _skills_for_warehouse_items,
)
from .maintenance_lifecycle import retire_locked_virtual_player_if_unprotected
from .maintenance_models import (
    _SCHEDULED_PLANNING_PROFILE_ERRORS,
    MAINTENANCE_LOGGER_NAME,
    SCHEDULED_MAINTENANCE_BATCH_LOCK_TIMEOUT_SECONDS,
    SCHEDULED_MAINTENANCE_BUDGET_CHUNK_SIZE,
    SCHEDULED_MAINTENANCE_DEFAULT_BATCH_SIZE,
    SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP,
    V2_MAINTENANCE_ENGINE_VERSION,
    _MaintenancePlanningSnapshot,
    resolve_maintenance_hook,
)
from .maintenance_orchestration import maintain_virtual_player_v2
from .maintenance_read_models import guest_skill_keys_by_guest_id as _guest_skill_keys_by_guest_id
from .maintenance_scheduled_cycles import _finish_safety_attempts_best_effort
from .recovery import (
    classify_failure,
    clear_recovery_failure,
    exclude_blocked_profile_recoveries,
    is_transient_mysql_rollback_error,
    record_recovery_failure,
    recovery_circuit_is_open,
)
from .recruitment import load_virtual_recruitment_pool_silver_costs
from .reference_snapshots import load_manor_strength_summaries
from .safety_metrics import (
    MaintenanceAttempt,
    MaintenanceAttemptResult,
    log_safety_metric_failure,
    start_maintenance_attempts,
)
from .safety_preflight import check_v2_development_write_preflight
from .safety_provider import SafetyProviderError
from .selectors import without_unresolved_external_reconciliations
from .stage_metrics import (
    STAGE_BATCH_ORCHESTRATION,
    STAGE_DUE_BACKLOG_SELECTION,
    STAGE_PLANNING_SNAPSHOT_PRELOAD,
    STAGE_RECOVERY_STATE,
    STAGE_SAFETY_ATTEMPT_START,
    record_maintenance_stage,
)

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


@record_maintenance_stage(STAGE_PLANNING_SNAPSHOT_PRELOAD)
def _scheduled_planning_snapshots(
    profiles: tuple[BotProfile, ...],
    *,
    planned_at: datetime,
) -> dict[int, _MaintenancePlanningSnapshot]:
    manor_ids = tuple(int(profile.manor_id) for profile in profiles)
    guests_by_manor_mutable: dict[int, list[Guest]] = defaultdict(list)
    for guest in Guest.objects.filter(manor_id__in=manor_ids).select_related("template").order_by("manor_id", "id"):
        guests_by_manor_mutable[int(guest.manor_id)].append(guest)
    guests_by_manor = {manor_id: tuple(guests_by_manor_mutable.get(manor_id, ())) for manor_id in manor_ids}

    all_guest_ids = [int(guest.id) for guests in guests_by_manor.values() for guest in guests]
    guest_manor_by_id = {int(guest.id): manor_id for manor_id, guests in guests_by_manor.items() for guest in guests}
    guest_skills_mutable: dict[int, list[GuestSkill]] = defaultdict(list)
    if all_guest_ids:
        for guest_skill in (
            GuestSkill.objects.filter(guest_id__in=all_guest_ids)
            .select_related("skill")
            .order_by("guest_id", "skill_id")
        ):
            guest_skills_mutable[guest_manor_by_id[int(guest_skill.guest_id)]].append(guest_skill)
    gear_items_mutable: dict[int, list[GearItem]] = defaultdict(list)
    if all_guest_ids:
        for gear in (
            GearItem.objects.filter(
                manor_id__in=manor_ids,
                guest_id__in=all_guest_ids,
            )
            .select_related("template")
            .order_by("manor_id", "guest_id", "id")
        ):
            gear_items_mutable[int(gear.manor_id)].append(gear)
    salary_guest_ids = [
        int(guest.id)
        for profile in profiles
        if int(profile.policy_version) != 2
        for guest in guests_by_manor[int(profile.manor_id)]
    ]
    paid_guest_ids = frozenset(
        resolve_maintenance_hook("bulk_check_salary_paid", bulk_check_salary_paid)(
            salary_guest_ids,
            timezone.localdate(planned_at),
        )
        if salary_guest_ids
        else ()
    )
    all_preloaded_guest_skills = tuple(
        guest_skill for guest_skills in guest_skills_mutable.values() for guest_skill in guest_skills
    )
    strengths = load_manor_strength_summaries(
        manor_ids=manor_ids,
        guests_by_manor=guests_by_manor,
        guest_skill_keys_by_guest=_guest_skill_keys_by_guest_id(all_preloaded_guest_skills),
    )
    buildings_by_manor_mutable: dict[int, list[Building]] = defaultdict(list)
    for building in (
        Building.objects.filter(manor_id__in=manor_ids)
        .select_related("building_type")
        .order_by("manor_id", "building_type__key", "id")
    ):
        buildings_by_manor_mutable[int(building.manor_id)].append(building)
    buildings_by_manor = {manor_id: tuple(buildings_by_manor_mutable.get(manor_id, ())) for manor_id in manor_ids}
    technologies_by_manor_mutable: dict[int, list[PlayerTechnology]] = defaultdict(list)
    for technology in PlayerTechnology.objects.filter(manor_id__in=manor_ids).order_by("manor_id", "tech_key", "id"):
        technologies_by_manor_mutable[int(technology.manor_id)].append(technology)
    technologies_by_manor = {manor_id: tuple(technologies_by_manor_mutable.get(manor_id, ())) for manor_id in manor_ids}
    technology_levels_by_manor = {
        manor_id: {str(technology.tech_key): int(technology.level) for technology in technologies_by_manor[manor_id]}
        for manor_id in manor_ids
    }
    manors = tuple(profile.manor for profile in profiles)
    production_bases = load_resource_production_bases(
        manors,
        guest_counts={manor_id: len(guests_by_manor[manor_id]) for manor_id in manor_ids},
        retainer_counts={
            int(profile.manor_id): (0 if int(profile.policy_version) == 2 else int(profile.manor.retainer_count or 0))
            for profile in profiles
        },
        buildings_by_manor=buildings_by_manor,
        technology_levels=technology_levels_by_manor,
    )
    policy_releases = BotPolicyRelease.objects.in_bulk({int(profile.policy_version) for profile in profiles})

    control_config = load_virtual_player_v2_config()
    control_bands = tuple(
        dict.fromkeys(
            str(band.name)
            for band in (control_config.bands if control_config is not None else ())
            if str(band.name).strip()
        )
    )
    if not control_bands:
        control_bands = tuple(dict.fromkeys(str(profile.current_prestige_band) for profile in profiles))
    control_routes = tuple(
        dict.fromkeys(
            (str(profile.manor.region), prestige_band) for profile in profiles for prestige_band in control_bands
        )
    )
    growth_control_snapshots = resolve_maintenance_hook(
        "effective_growth_control_snapshots", effective_growth_control_snapshots
    )(
        routes=control_routes,
        now=planned_at,
    )

    troop_manor_ids = tuple(
        int(profile.manor_id)
        for profile in profiles
        if int(profile.policy_version) != 2 and int(profile.manor.retainer_count or 0) > 0
    )
    troop_counts_mutable: dict[int, list[tuple[str, int]]] = defaultdict(list)
    if troop_manor_ids:
        for manor_id, troop_key, count in (
            PlayerTroop.objects.filter(manor_id__in=troop_manor_ids)
            .order_by("manor_id", "troop_template__key")
            .values_list("manor_id", "troop_template__key", "count")
        ):
            troop_counts_mutable[int(manor_id)].append((str(troop_key), int(count)))

    all_inventory_template_keys = tuple(
        dict.fromkeys(
            (
                GRAIN_ITEM_KEY,
                *(
                    key
                    for profile in profiles
                    for key in _inventory_template_query_keys(profile.inventory_template_keys)
                ),
            )
        )
    )
    inventory_templates_by_key = {
        str(template.key): template
        for template in ItemTemplate.objects.filter(key__in=all_inventory_template_keys).order_by("key")
    }

    warehouse_items_mutable: dict[int, list[InventoryItem]] = defaultdict(list)
    medicine_items_mutable: dict[int, list[InventoryItem]] = defaultdict(list)
    if manor_ids:
        # 避免跨表 OR (quantity__gt=0 | template__key='grain') 破坏 inventory_manor_loc_qty_idx 索引范围扫描：
        # 先走纯 quantity > 0 索引扫描，仅对未命中粮食行的庄园按 template_id 补查可能存在的 0 数量兼容行。
        manors_with_grain: set[int] = set()
        for item in (
            InventoryItem.objects.filter(
                manor_id__in=manor_ids,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                quantity__gt=0,
            )
            .select_related("template")
            .order_by("manor_id", "template__key", "id")
        ):
            manor_id = int(item.manor_id)
            warehouse_items_mutable[manor_id].append(item)
            if item.template.key == GRAIN_ITEM_KEY:
                manors_with_grain.add(manor_id)
            if item.template.effect_type == ItemTemplate.EffectType.MEDICINE:
                medicine_items_mutable[manor_id].append(item)

        grain_template = inventory_templates_by_key.get(GRAIN_ITEM_KEY)
        missing_grain_manor_ids = tuple(mid for mid in manor_ids if mid not in manors_with_grain)
        if grain_template is not None and missing_grain_manor_ids:
            for item in (
                InventoryItem.objects.filter(
                    manor_id__in=missing_grain_manor_ids,
                    template_id=grain_template.id,
                    storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                    quantity=0,
                )
                .select_related("template")
                .order_by("manor_id", "id")
            ):
                manor_id = int(item.manor_id)
                warehouse_items_mutable[manor_id].append(item)
                warehouse_items_mutable[manor_id].sort(key=lambda row: (str(row.template.key), int(row.id)))

    all_warehouse_items = tuple(item for manor_id in manor_ids for item in warehouse_items_mutable.get(manor_id, ()))
    skills = _skills_for_warehouse_items(all_warehouse_items)

    # Policy 2 uses the same immutable projection pools for every profile in a
    # scheduled batch.  Load them once here so the later per-profile plan and
    # lock-time revalidation can remain deterministic without issuing the same
    # catalog reads repeatedly.
    virtual_pools = resolve_maintenance_hook("_load_virtual_projection_pools", _load_virtual_projection_pools)(
        planned_at=planned_at
    )
    recruitment_pool_silver_costs = load_virtual_recruitment_pool_silver_costs()

    snapshots: dict[int, _MaintenancePlanningSnapshot] = {}
    for profile in profiles:
        manor_id = int(profile.manor_id)
        guests = guests_by_manor[manor_id]
        guest_ids = {int(guest.id) for guest in guests}
        snapshots[int(profile.id)] = _MaintenancePlanningSnapshot(
            profile=profile,
            guests=guests,
            buildings=buildings_by_manor[manor_id],
            technologies=technologies_by_manor[manor_id],
            gear_items=tuple(gear_items_mutable.get(manor_id, ())),
            strength=strengths[manor_id],
            paid_guest_ids=frozenset(paid_guest_ids & guest_ids),
            troop_counts=tuple(troop_counts_mutable.get(manor_id, ())),
            medicine_items=(tuple(medicine_items_mutable.get(manor_id, ())) if _healable_guests(guests) else ()),
            guest_skills=tuple(guest_skills_mutable.get(manor_id, ())),
            skills=skills,
            warehouse_items=tuple(warehouse_items_mutable.get(manor_id, ())),
            inventory_templates=tuple(
                inventory_templates_by_key[key]
                for key in _inventory_template_query_keys(profile.inventory_template_keys)
                if key in inventory_templates_by_key
            ),
            production_basis=production_bases[manor_id],
            policy_release=policy_releases.get(int(profile.policy_version)),
            grain_template=inventory_templates_by_key.get(GRAIN_ITEM_KEY),
            virtual_skill_books=virtual_pools.skill_books,
            virtual_skills=virtual_pools.skills,
            virtual_gear_templates=virtual_pools.gear_templates,
            virtual_inventory_templates=virtual_pools.inventory_templates,
            rare_inventory_quantity_today=virtual_pools.rare_inventory_quantity_today,
            recruitment_pool_silver_costs=recruitment_pool_silver_costs,
            growth_control_snapshots=tuple(
                (
                    manor_region,
                    prestige_band,
                    growth_control_snapshots.get((manor_region, prestige_band)),
                )
                for manor_region in (str(profile.manor.region),)
                for prestige_band in control_bands
            ),
            growth_control_snapshots_preloaded=True,
        )
    return snapshots


def _scheduled_planning_snapshots_with_profile_isolation(
    profiles: tuple[BotProfile, ...],
    *,
    planned_at: datetime,
    safety_attempts: tuple[MaintenanceAttempt, ...],
    terminal_batch: list[tuple[MaintenanceAttempt, MaintenanceResult | MaintenanceAttemptResult]],
) -> dict[int, _MaintenancePlanningSnapshot]:
    """Keep one malformed profile from poisoning a scheduled batch."""

    expected_profile_ids = {int(profile.id) for profile in profiles}

    def finish_unresolved_attempts() -> None:
        terminal_operation_ids = {attempt.operation_id for attempt, _result in terminal_batch}
        terminal_batch.extend(
            (attempt, MaintenanceAttemptResult.FAILED)
            for attempt in safety_attempts
            if attempt.operation_id not in terminal_operation_ids
        )
        _finish_safety_attempts_best_effort(terminal_batch)

    def validate_snapshot_ids(
        snapshots: dict[int, _MaintenancePlanningSnapshot],
        *,
        expected_ids: set[int],
    ) -> None:
        if set(snapshots) != expected_ids:
            raise RuntimeError("scheduled maintenance planning snapshots do not match requested profiles")

    try:
        batch_snapshots = resolve_maintenance_hook("_scheduled_planning_snapshots", _scheduled_planning_snapshots)(
            profiles,
            planned_at=planned_at,
        )
        validate_snapshot_ids(
            batch_snapshots,
            expected_ids=expected_profile_ids,
        )
        return batch_snapshots
    except (DatabaseError, SafetyProviderError):
        finish_unresolved_attempts()
        raise
    except _SCHEDULED_PLANNING_PROFILE_ERRORS as exc:
        logger.exception(
            "Virtual player V2 maintenance batch planning degraded to profile isolation",
            extra={
                "event": "virtual_player_v2_maintenance_batch_planning_degraded",
                "due_profile_count": len(profiles),
                "failure_code": type(exc).__name__,
            },
        )
    except Exception:
        logger.exception(
            "Virtual player V2 maintenance batch planning failed unexpectedly",
            extra={
                "event": "virtual_player_v2_maintenance_batch_planning_unexpected_failure",
                "due_profile_count": len(profiles),
            },
        )
        if len(profiles) == 1:
            # With no sibling entity to isolate, preserve the task-level
            # failure so infrastructure can retry the scan with full context.
            finish_unresolved_attempts()
            raise
        # A batch-level planner failure is not enough evidence that every
        # profile is broken.  Fall through to one-profile planning so healthy
        # rows can still make progress and only the poisoned row is quarantined.

    snapshots: dict[int, _MaintenancePlanningSnapshot] = {}
    for profile, safety_attempt in zip(profiles, safety_attempts, strict=True):
        profile_id = int(profile.id)
        try:
            profile_snapshots = resolve_maintenance_hook(
                "_scheduled_planning_snapshots", _scheduled_planning_snapshots
            )(
                (profile,),
                planned_at=planned_at,
            )
            validate_snapshot_ids(
                profile_snapshots,
                expected_ids={profile_id},
            )
        except (DatabaseError, SafetyProviderError):
            finish_unresolved_attempts()
            raise
        except _SCHEDULED_PLANNING_PROFILE_ERRORS as exc:
            logger.exception(
                "Virtual player V2 maintenance profile planning failed: profile_id=%s",
                profile_id,
                extra={
                    "event": "virtual_player_v2_maintenance_profile_planning_failed",
                    "profile_id": profile_id,
                    "failure_code": type(exc).__name__,
                },
            )
            with record_maintenance_stage(STAGE_RECOVERY_STATE):
                record_recovery_failure(
                    scope="profile",
                    entity_key=str(profile_id),
                    failure_code=classify_failure(exc),
                    error=exc,
                    operation_id=safety_attempt.operation_id,
                    payload={"trigger": MaintenanceTrigger.SCHEDULED.value, "phase": "planning"},
                )
            terminal_batch.append((safety_attempt, MaintenanceAttemptResult.FAILED))
            continue
        except Exception as exc:
            logger.exception(
                "Virtual player V2 maintenance profile planning failed unexpectedly: profile_id=%s",
                profile_id,
                extra={
                    "event": "virtual_player_v2_maintenance_profile_planning_unexpected_failure",
                    "profile_id": profile_id,
                },
            )
            with record_maintenance_stage(STAGE_RECOVERY_STATE):
                record_recovery_failure(
                    scope="profile",
                    entity_key=str(profile_id),
                    failure_code=classify_failure(exc),
                    error=exc,
                    operation_id=safety_attempt.operation_id,
                    payload={"trigger": MaintenanceTrigger.SCHEDULED.value, "phase": "planning"},
                )
            terminal_batch.append((safety_attempt, MaintenanceAttemptResult.FAILED))
            continue
        snapshots.update(profile_snapshots)
    return snapshots


def _retire_due_v2_profiles(
    profiles: tuple[BotProfile, ...],
    *,
    current_time: datetime,
    deadline: float | None = None,
) -> tuple[int, frozenset[int]]:
    """Apply ordinary V2 retirement without crossing an Arena lease boundary."""

    retired = 0
    retired_ids: set[int] = set()
    for index, profile in enumerate(profiles):
        if index and deadline is not None and resolve_maintenance_hook("monotonic", monotonic)() >= deadline:
            break
        # Recheck the due date under the profile lock before retiring it.
        with transaction.atomic():
            locked_profile = profile_store.lock_maintained_profile(int(profile.id))
            if locked_profile is None or locked_profile.retire_at is None or locked_profile.retire_at > current_time:
                continue
            if retire_locked_virtual_player_if_unprotected(locked_profile, now=current_time):
                retired += 1
                retired_ids.add(int(profile.id))
    return retired, frozenset(retired_ids)


def _execute_scheduled_maintenance_chunk(
    profiles: tuple[BotProfile, ...],
    *,
    current_time: datetime,
    routing: RuntimeRoutingSnapshot,
    database_clock: datetime,
) -> int:
    try:
        with record_maintenance_stage(STAGE_SAFETY_ATTEMPT_START):
            safety_attempts = start_maintenance_attempts(
                trigger=MaintenanceTrigger.SCHEDULED,
                operation_ids=(None,) * len(profiles),
                retention_reference_at=database_clock,
            )
    except (DatabaseError, SafetyProviderError) as exc:
        log_safety_metric_failure(
            operation="maintenance_attempt_started_batch",
            exc=exc,
        )
        raise

    terminal_batch: list[tuple[MaintenanceAttempt, MaintenanceResult | MaintenanceAttemptResult]] = []
    try:
        planning_snapshots = resolve_maintenance_hook(
            "_scheduled_planning_snapshots_with_profile_isolation", _scheduled_planning_snapshots_with_profile_isolation
        )(
            profiles,
            planned_at=current_time,
            safety_attempts=safety_attempts,
            terminal_batch=terminal_batch,
        )

        maintained = 0
        for profile, safety_attempt in zip(profiles, safety_attempts, strict=True):
            profile_id = int(profile.id)
            planning_snapshot = planning_snapshots.get(profile_id)
            if planning_snapshot is None:
                continue
            try:
                result = resolve_maintenance_hook("maintain_virtual_player_v2", maintain_virtual_player_v2)(
                    profile_id,
                    trigger=MaintenanceTrigger.SCHEDULED,
                    now=current_time,
                    _routing_snapshot=routing,
                    _external_reconciliation_prechecked=True,
                    _planning_snapshot=planning_snapshot,
                    _safety_attempt=safety_attempt,
                    _safety_terminal_batch=terminal_batch,
                    _scheduled_cycle_known_absent=not bool(
                        getattr(profile, "scheduled_cycle_exists_at_selection", True)
                    ),
                    _scheduled_cycle_open_known=bool(getattr(profile, "scheduled_cycle_open_at_selection", False)),
                )
            except DatabaseError as exc:
                is_lock_rollback = is_transient_mysql_rollback_error(exc)
                commit_uncertain = not (is_lock_rollback or bool(getattr(exc, "_vp_commit_known_rolled_back", False)))
                failure_code = classify_failure(exc, commit_uncertain=commit_uncertain)
                with record_maintenance_stage(STAGE_RECOVERY_STATE):
                    record_recovery_failure(
                        scope="profile",
                        entity_key=str(profile_id),
                        failure_code=failure_code,
                        error=exc,
                        operation_id=safety_attempt.operation_id,
                        payload={"trigger": MaintenanceTrigger.SCHEDULED.value},
                    )
                logger.exception(
                    "Virtual player V2 maintenance database failure isolated: profile_id=%s",
                    profile_id,
                    extra={
                        "event": "virtual_player_v2_maintenance_profile_database_failure",
                        "profile_id": int(profile_id),
                        "failure_class": failure_code.value,
                    },
                )
                if is_lock_rollback:
                    continue
                raise
            except Exception as exc:
                with record_maintenance_stage(STAGE_RECOVERY_STATE):
                    record_recovery_failure(
                        scope="profile",
                        entity_key=str(profile_id),
                        failure_code=classify_failure(exc),
                        error=exc,
                        operation_id=safety_attempt.operation_id,
                        payload={"trigger": MaintenanceTrigger.SCHEDULED.value},
                    )
                logger.exception(
                    "Virtual player V2 maintenance failed: profile_id=%s",
                    profile_id,
                    extra={
                        "event": "virtual_player_v2_maintenance_failed",
                        "profile_id": int(profile_id),
                    },
                )
                continue
            if result.outcome in {
                MaintenanceOutcome.APPLIED,
                MaintenanceOutcome.NO_ACTION,
            }:
                if bool(getattr(profile, "maintenance_recovery_needs_clear", False)):
                    with record_maintenance_stage(STAGE_RECOVERY_STATE):
                        clear_recovery_failure(scope="profile", entity_key=str(profile_id), now=current_time)
                maintained += 1
        if maintained > 0:
            from .recovery import record_scope_circuit_success

            with record_maintenance_stage(STAGE_RECOVERY_STATE):
                record_scope_circuit_success(scope="profile", now=current_time)
    finally:
        # A failure after chunk admission must not strand attempts for later
        # profiles in the admitted chunk. No attempt is created for chunks
        # that the soft budget leaves untouched.
        completed_operations = {attempt.operation_id for attempt, _result in terminal_batch}
        terminal_batch.extend(
            (attempt, MaintenanceAttemptResult.FAILED)
            for attempt in safety_attempts
            if attempt.operation_id not in completed_operations
        )
        _finish_safety_attempts_best_effort(terminal_batch)
    return maintained


@record_maintenance_stage(STAGE_BATCH_ORCHESTRATION)
def _maintain_due_virtual_players_v2(
    *,
    current_time: datetime,
    limit: int,
    routing: RuntimeRoutingSnapshot,
    max_duration_seconds: float | None = None,
) -> int:
    batch_started_at = resolve_maintenance_hook("monotonic", monotonic)()
    deadline = None if max_duration_seconds is None else batch_started_at + max(0.0, float(max_duration_seconds))
    limit = max(0, min(SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP, int(limit)))
    if limit <= 0:
        return 0
    if recovery_circuit_is_open(path="profile", now=current_time):
        logger.warning("Virtual player V2 profile maintenance circuit is open; preserving due profiles")
        return 0
    # Filter unsafe profiles before applying the batch limit.  Slicing first
    # lets a permanently quarantined head-of-line profile starve every later
    # due profile indefinitely.
    scheduled_cycles = BotMaintenanceCycle.objects.filter(
        profile_id=OuterRef("pk"),
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
    )
    open_scheduled_cycles = scheduled_cycles.filter(status=BotMaintenanceCycle.Status.OPEN)
    open_scheduled_cycle = open_scheduled_cycles.order_by("-cycle_ordinal", "-id").values("next_slot_due_at")[:1]
    profile_queryset = without_unresolved_external_reconciliations(
        BotProfile.objects.filter(
            engine_version=V2_MAINTENANCE_ENGINE_VERSION,
            policy_version=2,
            is_ladder_dedicated=False,
            state__in=[BotProfile.State.ACTIVE, BotProfile.State.SLOWING],
            arena_virtual_reserve__isnull=True,
        ).annotate(
            scheduled_cycle_next_slot_due_at=Subquery(
                open_scheduled_cycle,
                output_field=DateTimeField(),
            ),
        )
    )
    recovery_entity_key: Expression = Cast(OuterRef("pk"), output_field=CharField())
    if connection.vendor == "mysql":
        # MySQL 8.0+ may persist recovery columns with 0900_ai_ci while the
        # application connection uses unicode_ci. Explicitly collate the
        # CAST expression so this cross-column comparison remains valid.
        recovery_entity_key = Collate(
            Func(
                OuterRef("pk"),
                output_field=CharField(),
                template="CAST(%(expressions)s AS CHAR CHARACTER SET utf8mb4)",
            ),
            "utf8mb4_unicode_ci",
        )
    recovery_needs_clear = BotMaintenanceRecovery.objects.filter(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key=recovery_entity_key,
    ).exclude(
        status=BotMaintenanceRecovery.Status.REQUEUED,
        failure_streak=0,
    )
    due_profile_queryset = exclude_blocked_profile_recoveries(
        profile_queryset.filter(
            Q(retire_at__lte=current_time)
            | Q(scheduled_cycle_next_slot_due_at__lte=current_time)
            | (Q(scheduled_cycle_next_slot_due_at__isnull=True) & Q(next_growth_at__lte=current_time)),
        ),
        now=current_time,
    )
    with record_maintenance_stage(STAGE_DUE_BACKLOG_SELECTION):
        due_summary = due_profile_queryset.aggregate(
            due_backlog_count=Count("pk"),
            region_count=Count("manor__region", distinct=True),
        )
        due_backlog_count = int(due_summary["due_backlog_count"] or 0)
        region_count = max(1, int(due_summary["region_count"] or 0))
        if due_backlog_count > SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP:
            logger.warning(
                "Virtual player V2 due backlog exceeds one scan capacity; selecting a fair bounded batch",
                extra={
                    "event": "virtual_player_v2_due_selection_overflow",
                    "due_backlog_count": int(due_backlog_count),
                    "selection_hard_cap": SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP,
                    "requested_limit": int(limit),
                },
            )
        per_region_limit = max(1, math.ceil(int(limit) / region_count))
        due_order = (
            Case(
                When(retire_at__lte=current_time, then=F("retire_at")),
                When(
                    scheduled_cycle_next_slot_due_at__isnull=False,
                    then=F("scheduled_cycle_next_slot_due_at"),
                ),
                default=F("next_growth_at"),
                output_field=DateTimeField(),
            ).asc(),
            F("last_planned_at").asc(nulls_first=True),
            F("id").asc(),
        )
        ordered_due_profiles = tuple(
            due_profile_queryset.annotate(
                maintenance_database_now=RawSQL(
                    database_utc_sql_expression(),
                    (),
                    output_field=DateTimeField(),
                ),
                maintenance_recovery_needs_clear=Exists(recovery_needs_clear),
                scheduled_cycle_exists_at_selection=Exists(scheduled_cycles),
                scheduled_cycle_open_at_selection=Exists(open_scheduled_cycles),
            )
            .select_related("manor")
            .order_by(*due_order, "manor__region")[:SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP]
        )
        selected_by_region: dict[str, int] = defaultdict(int)
        selected_candidates: list[BotProfile] = []
        for profile in ordered_due_profiles:
            region = str(profile.manor.region)
            if selected_by_region[region] >= per_region_limit:
                continue
            selected_by_region[region] += 1
            selected_candidates.append(profile)
            if len(selected_candidates) >= int(limit):
                break
        candidates = tuple(selected_candidates)
        oldest_due_at = None
        if candidates:
            oldest_profile = candidates[0]
            scheduled_cycle_due_at = getattr(oldest_profile, "scheduled_cycle_next_slot_due_at", None)
            oldest_due_at = (
                oldest_profile.retire_at
                if oldest_profile.retire_at is not None and oldest_profile.retire_at <= current_time
                else (scheduled_cycle_due_at if scheduled_cycle_due_at is not None else oldest_profile.next_growth_at)
            )
        oldest_due_age_seconds = (
            max(0.0, (current_time - oldest_due_at).total_seconds()) if oldest_due_at is not None else 0.0
        )
    logger.info(
        "Virtual player V2 maintenance selected a bounded due batch",
        extra={
            "event": "virtual_player_v2_maintenance_batch_selected",
            "requested_limit": int(limit),
            "due_backlog_count": int(due_backlog_count),
            "region_count": int(region_count),
            "per_region_limit": int(per_region_limit),
            "selected_count": len(candidates),
            "oldest_due_at": oldest_due_at.isoformat() if oldest_due_at is not None else None,
            "oldest_due_age_seconds": oldest_due_age_seconds,
            "selection_duration_seconds": max(
                0.0, resolve_maintenance_hook("monotonic", monotonic)() - batch_started_at
            ),
        },
    )
    retirement_profiles = tuple(
        profile for profile in candidates if profile.retire_at is not None and profile.retire_at <= current_time
    )
    retirement_ids = {int(profile.id) for profile in retirement_profiles}
    profiles = tuple(profile for profile in candidates if int(profile.id) not in retirement_ids)
    if not profiles and not retirement_profiles:
        logger.info(
            "Virtual player V2 maintenance found no executable due profiles",
            extra={
                "event": "virtual_player_v2_maintenance_batch_completed",
                "requested_limit": int(limit),
                "due_backlog_count": int(due_backlog_count),
                "selected_count": 0,
                "maintained_count": 0,
                "batch_duration_seconds": max(
                    0.0, resolve_maintenance_hook("monotonic", monotonic)() - batch_started_at
                ),
            },
        )
        return 0

    safety_preflight = resolve_maintenance_hook(
        "check_v2_development_write_preflight", check_v2_development_write_preflight
    )(now=current_time)
    if not safety_preflight.allowed:
        logger.warning(
            "Virtual player V2 maintenance batch blocked by safety preflight: reason=%s due_profiles=%s",
            safety_preflight.reason,
            len(profiles) + len(retirement_profiles),
            extra={
                "event": "virtual_player_v2_maintenance_batch_blocked",
                "reason": safety_preflight.reason,
                "due_profile_count": len(profiles) + len(retirement_profiles),
                "checked_at": safety_preflight.checked_at,
                "monitor_heartbeat_at": safety_preflight.monitor_heartbeat_at,
            },
        )
        logger.info(
            "Virtual player V2 maintenance batch blocked by safety preflight",
            extra={
                "event": "virtual_player_v2_maintenance_batch_completed",
                "requested_limit": int(limit),
                "due_backlog_count": int(due_backlog_count),
                "selected_count": len(candidates),
                "maintained_count": 0,
                "batch_duration_seconds": max(
                    0.0, resolve_maintenance_hook("monotonic", monotonic)() - batch_started_at
                ),
                "blocked": True,
            },
        )
        return 0

    retired, _retired_ids = _retire_due_v2_profiles(
        retirement_profiles,
        current_time=current_time,
        **({"deadline": deadline} if deadline is not None else {}),
    )
    if not profiles:
        return retired

    try:
        database_clock = normalize_database_utc(getattr(candidates[0], "maintenance_database_now", None))
    except (DatabaseError, TypeError, ValueError):
        logger.exception("Virtual player V2 maintenance database clock annotation was invalid")
        raise

    maintained = retired
    executed_count = 0
    chunk_size = (
        len(profiles)
        if deadline is None
        else resolve_maintenance_hook(
            "SCHEDULED_MAINTENANCE_BUDGET_CHUNK_SIZE", SCHEDULED_MAINTENANCE_BUDGET_CHUNK_SIZE
        )
    )
    for offset in range(0, len(profiles), chunk_size):
        if (
            (executed_count or retired)
            and deadline is not None
            and resolve_maintenance_hook("monotonic", monotonic)() >= deadline
        ):
            logger.info(
                "Virtual player maintenance yielded: budget_seconds=%.3f executed=%d pending=%d",
                max_duration_seconds,
                executed_count,
                len(profiles) - offset,
                extra={
                    "event": "virtual_player_maintenance_budget_exhausted",
                    "executed_count": executed_count,
                    "pending_count": len(profiles) - offset,
                },
            )
            break
        chunk = profiles[offset : offset + chunk_size]
        maintained += _execute_scheduled_maintenance_chunk(
            chunk,
            current_time=current_time,
            routing=routing,
            database_clock=database_clock,
        )
        executed_count += len(chunk)
    logger.info(
        "Virtual player V2 maintenance batch completed",
        extra={
            "event": "virtual_player_v2_maintenance_batch_completed",
            "requested_limit": int(limit),
            "due_backlog_count": int(due_backlog_count),
            "selected_count": len(candidates),
            "maintained_count": int(maintained),
            "retired_count": int(retired),
            "batch_duration_seconds": max(0.0, resolve_maintenance_hook("monotonic", monotonic)() - batch_started_at),
            "oldest_due_age_seconds": oldest_due_age_seconds,
        },
    )
    return maintained


def maintain_due_virtual_players(
    *, now=None, limit: int = SCHEDULED_MAINTENANCE_DEFAULT_BATCH_SIZE, max_duration_seconds: float | None = None
) -> int:
    current_time = now or timezone.now()
    normalized_limit = max(0, min(SCHEDULED_MAINTENANCE_DUE_SCAN_HARD_CAP, int(limit)))
    if normalized_limit <= 0:
        return 0
    try:
        routing = resolve_maintenance_hook("read_virtual_player_routing", read_virtual_player_routing)()
    except RuntimeRoutingError:
        return 0
    if routing.maintenance_mode is MaintenanceMode.LEGACY_BEFORE_GATE:
        # V1 scheduled maintenance is retired.  A stale pre-gate routing row
        # must fail closed instead of silently dispatching the old writer.
        return 0
    if routing.maintenance_mode in {
        MaintenanceMode.V2_CUTOVER,
        MaintenanceMode.V2_PAUSED,
    }:
        return 0

    acquired, lock_key, lock_token = resolve_maintenance_hook("acquire_action_lock", acquire_action_lock)(
        "virtual_player",
        "scheduled_maintenance_batch",
        0,
        "v2",
        timeout_seconds=SCHEDULED_MAINTENANCE_BATCH_LOCK_TIMEOUT_SECONDS,
        logger=logger,
        log_context="Virtual player scheduled maintenance batch",
    )
    if not acquired:
        return 0
    try:
        return resolve_maintenance_hook("_maintain_due_virtual_players_v2", _maintain_due_virtual_players_v2)(
            current_time=current_time,
            limit=normalized_limit,
            routing=routing,
            **({"max_duration_seconds": max_duration_seconds} if max_duration_seconds is not None else {}),
        )
    finally:
        resolve_maintenance_hook("release_action_lock", release_action_lock)(
            lock_key,
            lock_token=lock_token,
            logger=logger,
            log_context="Virtual player scheduled maintenance batch",
        )
