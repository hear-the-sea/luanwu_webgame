"""Raid battle execution (split from legacy combat.py)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from importlib import import_module
from typing import Any, Dict, Optional
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

import gameplay.services.raid.combat.runs as combat_runs
from battle.random_context import (
    LEGACY_BATTLE_ENGINE_VERSION,
    RNG_STREAM_CAPTURE,
    RNG_STREAM_LOOT,
    BattleRandomContext,
    current_replay_metadata,
)
from battle.replay_audit import audit_battle_replay_metadata
from core.exceptions import BattlePreparationError, InvalidBattleSnapshotError, MessageError
from core.utils import safe_positive_int
from core.utils.celery import safe_apply_async
from core.utils.imports import is_missing_target_import
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from gameplay.services.battle_snapshots import (
    build_guest_battle_snapshots,
    build_guest_snapshot_proxies,
    validate_battle_troop_loadout,
)
from gameplay.services.pvp_runtime.lineups import select_player_defender_lineup
from gameplay.services.technology import build_player_battle_technology_payload
from gameplay.services.virtual_player_core.contracts import BotLootClampDecision
from gameplay.services.virtual_player_core.external_reconciliation import (
    ExternalReconciliationAnchor,
    capture_external_reconciliation_anchors,
    create_external_reconciliation_intent,
)
from gameplay.services.virtual_player_core.maintenance import retire_virtual_player_if_unprotected
from gameplay.services.virtual_player_core.safety_metrics import (
    log_safety_metric_failure,
    record_h01_callback_attempt,
    record_h01_retirement_recommendation,
)
from gameplay.services.virtual_player_loot_limits import clamp_bot_loot_resources, resource_loot_amounts
from gameplay.services.virtual_player_raids.provocation import schedule_retaliation_evaluation_after_commit
from guests.guest_combat_stats import resolve_guest_combat_stats
from guests.models import Guest, GuestStatus

from ....models import Manor, PlayerTroop, RaidRun
from ...recruitment.troops import apply_defender_troop_losses

# Re-export capture helpers so existing imports from battle keep working.
from .battle_guest_damage import apply_guest_damage_from_report as _apply_guest_damage_from_report_impl
from .battle_guest_damage import extract_side_guest_state as _extract_side_guest_state_impl

# Re-export messaging helpers.
from .battle_post_actions import dispatch_complete_raid_task as _dispatch_complete_raid_task_impl
from .battle_post_actions import fail_raid_run_due_missing_manor as _fail_raid_run_due_missing_manor_impl
from .capture import (  # noqa: F401
    _can_attempt_capture,
    _capture_guest_payload,
    _collect_losing_guest_ids,
    _filter_capture_candidates,
    _release_losing_world_unique_guest,
    _resolve_capture_sides,
    _resolve_raid_capture_outcomes,
    _return_captured_guest_gear,
    _select_capture_target,
    _try_capture_guest,
)
from .config import PVPConstants
from .defense_recovery import has_recent_defensive_battle, restore_defender_battle_hp
from .failure import fail_raid_run_and_release_resources
from .loot import _apply_loot, _calculate_loot, clamp_loot_to_attacker_storage_capacity
from .loot_protection import RepeatLootPolicy, evaluate_defender_repeat_loot_policy
from .messaging import _send_raid_battle_messages  # noqa: F401
from .travel import (
    _dismiss_marching_raids_if_protected,
    _get_defender_battle_block_reason,
    _retreat_raid_run_due_to_blocked_target,
)
from .troop_ops import reconcile_raid_troop_loadout_to_capacity
from .troops import _normalize_mapping, _normalize_positive_int_mapping
from .validation import raid_failure_reason_for_snapshot_error, validate_raid_run_battle_payload

logger = logging.getLogger(__name__)


RAID_BATTLE_INFRASTRUCTURE_EXCEPTIONS: InfrastructureExceptions = DATABASE_INFRASTRUCTURE_EXCEPTIONS
RAID_BATTLE_MESSAGE_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    MessageError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)
RAID_CAPTURE_DEGRADED_EXCEPTIONS: InfrastructureExceptions = INFRASTRUCTURE_EXCEPTIONS


def _has_raid_replay_metadata(run: Any) -> bool:
    return (
        int(getattr(run, "base_seed", 0) or 0) > 0
        and int(getattr(run, "rng_version", 0) or 0) > 0
        and str(getattr(run, "battle_engine_version", "") or "") != LEGACY_BATTLE_ENGINE_VERSION
    )


def _load_locked_raid_run(
    run_pk: int,
    *,
    prefetched_manor_ids: tuple[int, int] | None = None,
) -> Optional[RaidRun]:
    manor_ids = (
        prefetched_manor_ids
        if prefetched_manor_ids is not None
        else RaidRun.objects.filter(pk=run_pk).values_list("attacker_id", "defender_id").first()
    )
    if manor_ids is None:
        return None
    ordered_manor_ids = sorted(set(manor_ids))
    list(Manor.objects.select_for_update().filter(pk__in=ordered_manor_ids).order_by("pk"))
    return (
        RaidRun.objects.select_for_update()
        .select_related("attacker", "defender")
        .prefetch_related("guests")
        .filter(pk=run_pk)
        .first()
    )


def _ensure_raid_replay_metadata(run_pk: int) -> None:
    """Persist replay metadata before the battle transaction can roll back."""

    with transaction.atomic():
        locked_run = _load_locked_raid_run(run_pk)
        if locked_run is None or locked_run.status != RaidRun.Status.MARCHING:
            return
        if _has_raid_replay_metadata(locked_run):
            return
        metadata = current_replay_metadata()
        locked_run.base_seed = int(metadata["base_seed"])
        locked_run.rng_version = int(metadata["rng_version"])
        locked_run.battle_engine_version = str(metadata["battle_engine_version"])
        locked_run.save(update_fields=["base_seed", "rng_version", "battle_engine_version"])


def _prepare_run_for_battle(
    run_pk: int,
    now: datetime,
    *,
    prefetched_manor_ids: tuple[int, int] | None = None,
) -> Optional[RaidRun]:
    locked_run = (
        _load_locked_raid_run(run_pk, prefetched_manor_ids=prefetched_manor_ids)
        if prefetched_manor_ids is not None and _load_locked_raid_run is _DEFAULT_LOAD_LOCKED_RAID_RUN
        else _load_locked_raid_run(run_pk)
    )
    if not locked_run:
        return None

    if locked_run.status == RaidRun.Status.RETREATED:
        if locked_run.return_at and locked_run.return_at > now:
            return None
        combat_runs._finalize_raid_retreat(locked_run, now=now)
        return None

    if locked_run.status != RaidRun.Status.MARCHING:
        return None
    if locked_run.battle_at is not None and locked_run.battle_at > now:
        return None

    validate_raid_run_battle_payload(locked_run)

    locked_run.status = RaidRun.Status.BATTLING
    locked_run.save(update_fields=["status"])
    return locked_run


_DEFAULT_LOAD_LOCKED_RAID_RUN = _load_locked_raid_run
_DEFAULT_PREPARE_RUN_FOR_BATTLE = _prepare_run_for_battle


def _lock_battle_manors(attacker_id: int, defender_id: int) -> tuple[Manor, Manor]:
    ids = [attacker_id] if attacker_id == defender_id else sorted([attacker_id, defender_id])
    locked = {m.pk: m for m in Manor.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
    attacker = locked.get(attacker_id)
    defender = locked.get(defender_id)
    if attacker is None or defender is None:
        raise BattlePreparationError("目标庄园不存在")
    return attacker, defender


def _apply_raid_loot_if_needed(
    locked_run: RaidRun,
    is_attacker_victory: bool,
    *,
    now: Optional[datetime] = None,
    loot_multiplier: float = 1.0,
) -> BotLootClampDecision:
    if not is_attacker_victory:
        return BotLootClampDecision(resources={})

    resolved_multiplier = min(1.0, max(0.0, float(loot_multiplier)))
    if resolved_multiplier <= 0.0:
        locked_run.loot_resources = {}
        locked_run.loot_items = {}
        return BotLootClampDecision(resources={})

    locked_defender = Manor.objects.select_for_update().get(pk=locked_run.defender_id)
    random_context = BattleRandomContext.create(
        locked_run.base_seed,
        rng_version=locked_run.rng_version,
    )
    loot_kwargs: dict[str, Any] = {
        "rng": random_context.rng(RNG_STREAM_LOOT),
        "guests": list(locked_run.guests.all()),
        "troop_loadout": locked_run.troop_loadout,
        "battle_report": locked_run.battle_report,
    }
    if resolved_multiplier < 1.0:
        loot_kwargs["loot_multiplier"] = resolved_multiplier
    loot_resources, loot_items = _calculate_loot(locked_defender, **loot_kwargs)
    # Capacity determines what can actually be taken before the Bot budget is
    # evaluated. Grain lives in loot_items but shares the resource allowance.
    loot_resources, loot_items = clamp_loot_to_attacker_storage_capacity(
        locked_run.attacker,
        loot_resources,
        loot_items,
    )
    loot_decision = clamp_bot_loot_resources(
        attacker=locked_run.attacker,
        defender=locked_defender,
        loot_resources=resource_loot_amounts(loot_resources, loot_items),
        now=now,
    )
    legacy_grain = min(loot_resources.get("grain", 0), loot_decision.resources.get("grain", 0))
    item_grain = max(0, loot_decision.resources.get("grain", 0) - legacy_grain)
    loot_resources = dict(loot_decision.resources)
    loot_resources.pop("grain", None)
    if legacy_grain:
        loot_resources["grain"] = legacy_grain
    loot_items.pop("grain", None)
    if item_grain:
        loot_items["grain"] = item_grain
    applied_resources, applied_items = _apply_loot(
        locked_defender,
        loot_resources,
        loot_items,
        locked_manor=locked_defender,
    )
    locked_run.loot_resources = applied_resources
    locked_run.loot_items = applied_items
    actual_amounts = resource_loot_amounts(applied_resources, applied_items)
    if loot_decision.bot_profile_id is not None and actual_amounts != dict(loot_decision.resources):
        # Defensive inventory clipping must not retire a Bot on a quoted loss
        # that never happened. The current run has not been persisted yet.
        loot_decision = clamp_bot_loot_resources(
            attacker=locked_run.attacker,
            defender=locked_defender,
            loot_resources=actual_amounts,
            now=now,
        )
    return loot_decision


def _record_h01_metric_best_effort(
    operation: str,
    callback: Callable[..., object],
    /,
    **kwargs: object,
) -> None:
    try:
        callback(**kwargs)
    except Exception as exc:
        log_safety_metric_failure(operation=operation, exc=exc)


def _process_bot_loot_retirement(
    decision: BotLootClampDecision,
    *,
    now: datetime,
    operation_id: str | None = None,
) -> None:
    if not decision.retirement_recommended or decision.bot_profile_id is None:
        return
    resolved_operation_id = operation_id or (f"profile-{decision.bot_profile_id}-{uuid4().hex}")
    callback_started_at = timezone.now()
    _record_h01_metric_best_effort(
        "h01_callback_attempt_all",
        record_h01_callback_attempt,
        operation_id=resolved_operation_id,
        result="all",
        occurred_at=callback_started_at,
    )
    try:
        retired = retire_virtual_player_if_unprotected(decision.bot_profile_id, now=now)
    except RAID_BATTLE_INFRASTRUCTURE_EXCEPTIONS as exc:
        _record_h01_metric_best_effort(
            "h01_callback_attempt_degraded",
            record_h01_callback_attempt,
            operation_id=resolved_operation_id,
            result="degraded",
            occurred_at=callback_started_at,
        )
        logger.warning(
            "Bot loot retirement failed after committed raid; recommendation dropped: profile_id=%s error=%s",
            decision.bot_profile_id,
            exc,
            exc_info=True,
            extra={
                "degraded": True,
                "component": "virtual_player_loot_retirement",
                "profile_id": decision.bot_profile_id,
            },
        )
        return
    except Exception:
        _record_h01_metric_best_effort(
            "h01_callback_attempt_degraded",
            record_h01_callback_attempt,
            operation_id=resolved_operation_id,
            result="degraded",
            occurred_at=callback_started_at,
        )
        raise
    logger.info(
        "Processed Bot loot retirement recommendation: profile_id=%s retired=%s",
        decision.bot_profile_id,
        retired,
        extra={
            "component": "virtual_player_loot_retirement",
            "profile_id": decision.bot_profile_id,
            "retired": retired,
        },
    )


def _apply_capture_reward(
    locked_run: RaidRun,
    report: Any,
    is_attacker_victory: bool,
    *,
    allow_new_guest_capture: bool = True,
    allow_third_party_capture: bool = True,
    now: datetime | None = None,
) -> None:
    unique_guest_loss = _release_losing_world_unique_guest(
        locked_run,
        report,
        is_attacker_victory,
    )
    if unique_guest_loss:
        battle_rewards = _normalize_mapping(locked_run.battle_rewards)
        locked_run.battle_rewards = {**battle_rewards, "unique_guest_loss": unique_guest_loss}

    try:
        random_context = BattleRandomContext.create(
            locked_run.base_seed,
            rng_version=locked_run.rng_version,
        )
        capture_kwargs: dict[str, Any] = {"rng": random_context.rng(RNG_STREAM_CAPTURE)}
        if not allow_new_guest_capture:
            capture_kwargs["allow_new_guest_capture"] = False
        if not allow_third_party_capture:
            capture_kwargs["allow_third_party_capture"] = False
        if now is not None:
            capture_kwargs["now"] = now
        capture_outcomes = _resolve_raid_capture_outcomes(
            locked_run,
            report,
            is_attacker_victory,
            **capture_kwargs,
        )
        if capture_outcomes:
            battle_rewards = _normalize_mapping(locked_run.battle_rewards)
            locked_run.battle_rewards = {**battle_rewards, **capture_outcomes}
    except RAID_CAPTURE_DEGRADED_EXCEPTIONS as exc:
        logger.warning(
            "raid capture failed: run_id=%s attacker=%s defender=%s error=%s",
            locked_run.id,
            locked_run.attacker_id,
            locked_run.defender_id,
            exc,
            exc_info=True,
            extra={
                "degraded": True,
                "component": "raid_capture_reward",
                "run_id": locked_run.id,
            },
        )


_DEFAULT_APPLY_CAPTURE_REWARD = _apply_capture_reward


def _apply_salvage_reward(locked_run: RaidRun, report: Any, is_attacker_victory: bool) -> None:
    from gameplay.services.battle_salvage import calculate_battle_salvage, grant_battle_salvage

    exp_fruit_count, equipment_recovery = calculate_battle_salvage(report)
    normalized_exp_fruit_count = safe_positive_int(exp_fruit_count, 0)
    normalized_equipment_recovery = _normalize_positive_int_mapping(equipment_recovery)
    if normalized_exp_fruit_count <= 0 and not normalized_equipment_recovery:
        return

    winner_manor = locked_run.attacker if is_attacker_victory else locked_run.defender
    grant_battle_salvage(winner_manor, normalized_exp_fruit_count, normalized_equipment_recovery)
    battle_rewards = _normalize_mapping(locked_run.battle_rewards)
    locked_run.battle_rewards = {
        **battle_rewards,
        "exp_fruit": normalized_exp_fruit_count,
        "equipment": normalized_equipment_recovery,
    }


def _persist_raid_external_reconciliation_intents(
    run: RaidRun,
    *,
    anchors: dict[int, ExternalReconciliationAnchor],
    origin_committed_at: datetime,
) -> None:
    for side, manor_id in (
        ("attacker", int(run.attacker_id)),
        ("defender", int(run.defender_id)),
    ):
        anchor = anchors.get(manor_id)
        if anchor is None:
            continue
        create_external_reconciliation_intent(
            anchor=anchor,
            domain_event_kind="raid_result",
            domain_event_id=f"{int(run.id)}:{side}",
            origin_committed_at=origin_committed_at,
        )


def _fail_raid_run_due_missing_manor(locked_run: RaidRun, *, now: Optional[datetime] = None) -> None:
    _fail_raid_run_due_missing_manor_impl(
        locked_run,
        now=now,
        normalize_positive_int_mapping=_normalize_positive_int_mapping,
        add_troops_batch=combat_runs._return_troops_to_storage,
    )


def _dispatch_complete_raid_task(run: RaidRun, *, now: Optional[datetime] = None) -> None:
    try:
        complete_raid_task = import_module("gameplay.tasks").complete_raid_task
    except ImportError as exc:
        if not is_missing_target_import(exc, "gameplay.tasks"):
            raise
        logger.warning(
            "complete_raid_task import failed: run_id=%s error=%s",
            run.id,
            exc,
            exc_info=True,
            extra={"degraded": True, "component": "raid_task_import", "run_id": run.id},
        )
        complete_raid_task = None

    _dispatch_complete_raid_task_impl(
        run,
        now=now,
        logger=logger,
        safe_apply_async_fn=safe_apply_async,
        complete_raid_task=complete_raid_task,
        finalize_raid_fn=combat_runs.finalize_raid,
    )


def process_raid_battle(run: RaidRun, now: Optional[datetime] = None) -> None:
    """
    处理踢馆战斗。

    Args:
        run: 踢馆记录
        now: 当前时间（可选）
    """
    caller_now = now
    now = now or timezone.now()
    blocked_reason: str | None = None
    loot_decision = BotLootClampDecision(resources={})
    if not _has_raid_replay_metadata(run):
        _ensure_raid_replay_metadata(run.pk)

    # 在开启事务前预取双方 Manor ID，确保事务首句直接执行 Manor SELECT FOR UPDATE，
    # 避免 MySQL InnoDB REPEATABLE READ 因前置普通 SELECT 冻结旧 MVCC ReadView 而漏读前场战报/俘虏。
    prefetched_manor_ids: tuple[int, int] | None = None
    if _prepare_run_for_battle is _DEFAULT_PREPARE_RUN_FOR_BATTLE and isinstance(run, RaidRun):
        att_id = getattr(run, "attacker_id", None)
        def_id = getattr(run, "defender_id", None)
        if isinstance(att_id, int) and isinstance(def_id, int):
            prefetched_manor_ids = (att_id, def_id)
        elif getattr(run, "pk", None) is not None:
            fetched = RaidRun.objects.filter(pk=run.pk).values_list("attacker_id", "defender_id").first()
            if fetched is not None:
                prefetched_manor_ids = (int(fetched[0]), int(fetched[1]))

    try:
        with transaction.atomic():
            if prefetched_manor_ids is not None:
                locked_run = _prepare_run_for_battle(
                    run.pk,
                    timezone.now() if caller_now is None else now,
                    prefetched_manor_ids=prefetched_manor_ids,
                )
            else:
                locked_run = _prepare_run_for_battle(run.pk, now)
            if locked_run is None:
                return
            if caller_now is None:
                now = timezone.now()

            try:
                attacker_locked, defender_locked = _lock_battle_manors(locked_run.attacker_id, locked_run.defender_id)
            except BattlePreparationError:
                logger.warning(
                    "raid battle aborted due to missing manor: run_id=%s attacker=%s defender=%s",
                    locked_run.id,
                    locked_run.attacker_id,
                    locked_run.defender_id,
                )
                _fail_raid_run_due_missing_manor(locked_run, now=now)
                return
            locked_run.attacker = attacker_locked
            locked_run.defender = defender_locked
            blocked_reason = _get_defender_battle_block_reason(defender_locked, now=now)
            if blocked_reason:
                _retreat_raid_run_due_to_blocked_target(locked_run, now=now, reason=blocked_reason)
            else:
                reconciliation_anchors = capture_external_reconciliation_anchors(
                    [locked_run.attacker_id, locked_run.defender_id]
                )
                enforce_upper_bound = caller_now is not None
                report = (
                    _execute_raid_battle(locked_run, now=now, enforce_upper_bound=enforce_upper_bound)
                    if _execute_raid_battle is _DEFAULT_EXECUTE_RAID_BATTLE
                    else _execute_raid_battle(locked_run)
                )
                audit_battle_replay_metadata(
                    locked_run,
                    report,
                    logger=logger,
                    activity_kind="raid_run",
                )
                apply_defender_troop_losses(locked_run.defender, report)

                is_attacker_victory = report.winner == "attacker"
                locked_run.is_attacker_victory = is_attacker_victory
                locked_run.battle_report = report

                # 实时结算时将策略评估时刻向上对齐至刚生成的 report.created_at；显式历史 caller_now 保持原样不漂移。
                report_created_at = getattr(report, "created_at", None)
                if (
                    caller_now is None
                    and isinstance(report_created_at, datetime)
                    and timezone.is_aware(report_created_at) == timezone.is_aware(now)
                ):
                    policy_now = max(now, report_created_at)
                else:
                    policy_now = now

                repeat_policy = (
                    evaluate_defender_repeat_loot_policy(
                        locked_run.defender,
                        exclude_run_id=locked_run.pk,
                        now=policy_now,
                        enforce_upper_bound=enforce_upper_bound,
                    )
                    if is_attacker_victory
                    else RepeatLootPolicy()
                )
                if repeat_policy.mode:
                    battle_rewards = _normalize_mapping(locked_run.battle_rewards)
                    locked_run.battle_rewards = {
                        **battle_rewards,
                        "loot_protection": {
                            "mode": repeat_policy.mode,
                            "multiplier": repeat_policy.loot_multiplier,
                            "recent_looted_count_24h": repeat_policy.recent_looted_count_24h,
                        },
                    }

                from gameplay.services.raid.combat.anti_farm import evaluate_raid_anti_farm_policy

                anti_farm_policy = evaluate_raid_anti_farm_policy(
                    locked_run.attacker,
                    locked_run.defender,
                    is_attacker_victory=is_attacker_victory,
                    repeat_policy=repeat_policy,
                    exclude_run_id=locked_run.pk,
                    now=policy_now,
                    enforce_upper_bound=enforce_upper_bound,
                )
                anti_farm_metadata = anti_farm_policy.to_reward_metadata()
                if anti_farm_metadata:
                    battle_rewards = _normalize_mapping(locked_run.battle_rewards)
                    locked_run.battle_rewards = {
                        **battle_rewards,
                        "anti_farm": anti_farm_metadata,
                    }

                if anti_farm_policy.allow_victory_loyalty and _execute_raid_battle is _DEFAULT_EXECUTE_RAID_BATTLE:
                    winning_side = "attacker" if is_attacker_victory else "defender"
                    winning_hp_by_id, _winning_defeated = _extract_side_guest_state(report, winning_side)
                    if winning_hp_by_id:
                        from guests.services.loyalty import increase_guest_loyalty_by_ids

                        increase_guest_loyalty_by_ids(winning_hp_by_id.keys(), amount=1)

                if anti_farm_policy.allow_story_progress and getattr(report, "rounds", None):
                    from gameplay.services.qixi_magpie import record_qixi_magpie_progress_from_report

                    record_qixi_magpie_progress_from_report(
                        report,
                        source_key=(
                            f"battle_report:{report.pk}" if getattr(report, "pk", None) else f"raid_run:{locked_run.pk}"
                        ),
                        attacker_manor_id=locked_run.attacker_id,
                        defender_manor_id=locked_run.defender_id,
                    )

                loot_call_kwargs: dict[str, Any] = {"now": now}
                effective_loot_multiplier = 0.0 if not anti_farm_policy.allow_loot else repeat_policy.loot_multiplier
                if effective_loot_multiplier < 1.0:
                    loot_call_kwargs["loot_multiplier"] = effective_loot_multiplier
                loot_decision = _apply_raid_loot_if_needed(locked_run, is_attacker_victory, **loot_call_kwargs)
                prestige_kwargs: dict[str, Any] = {}
                if not anti_farm_policy.allow_winner_prestige_gain:
                    prestige_kwargs["allow_winner_gain"] = False
                if not anti_farm_policy.allow_loser_prestige_loss:
                    prestige_kwargs["allow_loser_loss"] = False
                if anti_farm_policy.cap_winner_prestige_to_loser_loss and anti_farm_policy.allow_winner_prestige_gain:
                    prestige_kwargs["cap_winner_gain_to_loser_loss"] = True
                _apply_prestige_changes(locked_run, is_attacker_victory, **prestige_kwargs)
                capture_reward_kwargs: dict[str, Any] = {}
                if not (repeat_policy.allow_new_guest_capture and anti_farm_policy.allow_new_guest_capture):
                    capture_reward_kwargs["allow_new_guest_capture"] = False
                if not anti_farm_policy.allow_third_party_capture:
                    capture_reward_kwargs["allow_third_party_capture"] = False
                if _apply_capture_reward is _DEFAULT_APPLY_CAPTURE_REWARD:
                    capture_reward_kwargs["now"] = policy_now
                _apply_capture_reward(locked_run, report, is_attacker_victory, **capture_reward_kwargs)
                if anti_farm_policy.allow_salvage_reward:
                    _apply_salvage_reward(locked_run, report, is_attacker_victory)
                _persist_raid_external_reconciliation_intents(
                    locked_run,
                    anchors=reconciliation_anchors,
                    origin_committed_at=now,
                )

                if locked_run.return_at is None:
                    return_seconds = max(0, int(locked_run.travel_time or 0))
                    locked_run.return_at = now + timedelta(seconds=return_seconds)
                locked_run.status = RaidRun.Status.RETURNING
                locked_run.save()
    except InvalidBattleSnapshotError as exc:
        fail_raid_run_and_release_resources(
            run.pk,
            failure_reason=raid_failure_reason_for_snapshot_error(exc),
            now=now,
            failure_detail=str(exc),
        )
        return

    if blocked_reason:
        _dispatch_complete_raid_task(locked_run, now=now)
        return

    try:
        if loot_decision.retirement_recommended:
            h01_operation_id = f"raid-{locked_run.pk}-retirement"
            recommendation_recorded_at = timezone.now()
            _record_h01_metric_best_effort(
                "h01_retirement_recommendation",
                record_h01_retirement_recommendation,
                operation_id=h01_operation_id,
                occurred_at=recommendation_recorded_at,
            )

            def _process_retirement_after_commit() -> None:
                _process_bot_loot_retirement(
                    loot_decision,
                    now=now,
                    operation_id=h01_operation_id,
                )

            transaction.on_commit(_process_retirement_after_commit)
        try:
            _send_raid_battle_messages(locked_run)
        except RAID_BATTLE_MESSAGE_EXCEPTIONS as exc:
            logger.warning(
                "raid battle messages failed: run_id=%s attacker=%s defender=%s error=%s",
                locked_run.id,
                locked_run.attacker_id,
                locked_run.defender_id,
                exc,
                exc_info=True,
                extra={
                    "degraded": True,
                    "component": "raid_battle_message",
                    "run_id": locked_run.id,
                },
            )
        if isinstance(locked_run, RaidRun) and locked_run.is_attacker_victory:
            schedule_retaliation_evaluation_after_commit(locked_run.pk, now=now)
    finally:
        try:
            _dismiss_marching_raids_if_protected(locked_run.defender)
        except RAID_BATTLE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning(
                "dismiss marching raids failed: run_id=%s defender=%s error=%s",
                locked_run.id,
                locked_run.defender_id,
                exc,
                exc_info=True,
                extra={
                    "degraded": True,
                    "component": "raid_protection_cleanup",
                    "run_id": locked_run.id,
                },
            )
        finally:
            _dispatch_complete_raid_task(locked_run, now=now)


# ============ Battle execution and guest damage ============


def _extract_side_guest_state(report: Any, side: str) -> tuple[Dict[int, int], set[int]]:
    return _extract_side_guest_state_impl(report, side)


def _apply_guest_damage_from_report(
    report: Any,
    *,
    attacker_guest_ids: set[int],
    defender_guest_ids: set[int],
    now: Optional[datetime] = None,
) -> None:
    _apply_guest_damage_from_report_impl(
        report,
        attacker_guest_ids=attacker_guest_ids,
        defender_guest_ids=defender_guest_ids,
        guest_model=Guest,
        guest_status=GuestStatus,
        now=now or timezone.now(),
    )


def _execute_raid_battle(
    run: RaidRun,
    *,
    now: Optional[datetime] = None,
    enforce_upper_bound: bool = True,
) -> Any:
    """执行踢馆战斗"""
    from battle.services import simulate_report
    from core.utils.db_locks import self_lock_targets

    lock_targets = self_lock_targets()
    attacker = run.attacker
    defender = run.defender
    attacker_guests = list(
        run.guests.select_for_update(of=lock_targets)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
    )
    loadout = validate_battle_troop_loadout(run.troop_loadout)
    attacker_guest_ids = {guest.id for guest in attacker_guests}

    attacker_snapshots = run.guest_snapshots
    if not attacker_snapshots and attacker_guests:
        attacker_snapshots = build_guest_battle_snapshots(attacker_guests, include_identity=True)
    attacker_combat_guests: list[Any] = build_guest_snapshot_proxies(attacker_snapshots, include_guest_identity=True)
    if not attacker_combat_guests:
        attacker_combat_guests = attacker_guests  # type: ignore[assignment]

    if attacker_combat_guests and loadout:
        attacker_capacity = sum(resolve_guest_combat_stats(guest).troop_capacity for guest in attacker_combat_guests)
        if sum(loadout.values()) > attacker_capacity:
            refunded_excess = reconcile_raid_troop_loadout_to_capacity(
                run,
                attacker=attacker,
                max_capacity=attacker_capacity,
                save=hasattr(run, "save"),
            )
            if refunded_excess:
                loadout = validate_battle_troop_loadout(run.troop_loadout)
                logger.warning(
                    "raid_troop_loadout_trimmed_before_battle: run_id=%s attacker_id=%s "
                    "capacity=%s refunded=%s remaining=%s",
                    getattr(run, "id", None),
                    getattr(attacker, "pk", None),
                    attacker_capacity,
                    refunded_excess,
                    loadout,
                    extra={
                        "component": "raid_battle_capacity_guard",
                        "run_id": getattr(run, "id", None),
                        "attacker_id": getattr(attacker, "pk", None),
                        "capacity": attacker_capacity,
                        "refunded_troops": refunded_excess,
                    },
                )

    defender_guests = select_player_defender_lineup(defender)
    battle_now = now or timezone.now()
    if has_recent_defensive_battle(run, now=battle_now, enforce_upper_bound=enforce_upper_bound):
        if restore_defender_battle_hp(defender, defender_guests, now=battle_now):
            run.battle_rewards = {**_normalize_mapping(run.battle_rewards), "defense_recovery": True}

    defender_troops: Dict[str, int] = {}
    for troop in (
        PlayerTroop.objects.select_for_update(of=lock_targets)
        .filter(manor=defender, count__gt=0)
        .select_related("troop_template")
    ):
        defender_troops[troop.troop_template.key] = troop.count
    defender_guest_ids = {guest.id for guest in defender_guests}
    defender_setup = {
        "troop_loadout": defender_troops,
        "technology": build_player_battle_technology_payload(defender),
    }

    report = simulate_report(
        manor=attacker,
        battle_type="raid",
        seed=run.base_seed,
        rng_version=run.rng_version,
        battle_engine_version=run.battle_engine_version,
        troop_loadout=loadout,
        fill_default_troops=False,
        attacker_guests=attacker_combat_guests,
        defender_setup=defender_setup,
        defender_guests=defender_guests,  # type: ignore[arg-type]
        defender_manor=defender,
        defender_max_squad=defender.max_squad_size,
        opponent_name=defender.display_name,
        travel_seconds=0,
        send_message=False,
        auto_reward=False,
        apply_damage=False,
        apply_victory_loyalty=False,
        use_lock=False,
    )
    if _apply_guest_damage_from_report is _DEFAULT_APPLY_GUEST_DAMAGE_FROM_REPORT:
        _apply_guest_damage_from_report(
            report,
            attacker_guest_ids=attacker_guest_ids,
            defender_guest_ids=defender_guest_ids,
            now=battle_now,
        )
    else:
        _apply_guest_damage_from_report(
            report,
            attacker_guest_ids=attacker_guest_ids,
            defender_guest_ids=defender_guest_ids,
        )
    from gameplay.services.city_defense import apply_city_defense_battle_damage

    apply_city_defense_battle_damage(defender, getattr(report, "defender_city_defenses", []) or [])

    return report


_DEFAULT_APPLY_GUEST_DAMAGE_FROM_REPORT = _apply_guest_damage_from_report
_DEFAULT_EXECUTE_RAID_BATTLE = _execute_raid_battle


def _apply_prestige_changes(
    run: RaidRun,
    is_attacker_victory: bool,
    *,
    allow_winner_gain: bool = True,
    allow_loser_loss: bool = True,
    cap_winner_gain_to_loser_loss: bool = False,
) -> None:
    """应用声望变化（真人对真人时胜方所得受败方实扣 PVP 声望封顶，杜绝残余余额放大与双人互刷净通胀）。"""
    from gameplay.models import Manor as ManorModel
    from gameplay.services.manor.prestige import get_spending_prestige, schedule_prestige_change_on_commit

    if is_attacker_victory:
        attacker_change = PVPConstants.RAID_ATTACKER_WIN_PRESTIGE if allow_winner_gain else 0
        defender_change = PVPConstants.RAID_DEFENDER_LOSE_PRESTIGE if allow_loser_loss else 0
    else:
        attacker_change = PVPConstants.RAID_ATTACKER_LOSE_PRESTIGE if allow_loser_loss else 0
        defender_change = PVPConstants.RAID_DEFENDER_WIN_PRESTIGE if allow_winner_gain else 0

    def _apply_pvp_delta(manor: Manor, delta: int) -> int:
        if delta == 0:
            return 0
        before_total = manor.prestige
        spending_prestige = get_spending_prestige(manor)
        before_pvp = max(0, before_total - spending_prestige)
        after_pvp = max(0, before_pvp + delta)
        after_total = spending_prestige + after_pvp
        if after_total == before_total or (delta < 0 and after_total > before_total):
            return 0
        manor.prestige = after_total
        manor.save(update_fields=["prestige"])
        schedule_prestige_change_on_commit(
            manor=manor,
            before_prestige=before_total,
            after_prestige=after_total,
        )
        return after_total - before_total

    ids = [run.attacker_id] if run.attacker_id == run.defender_id else sorted([run.attacker_id, run.defender_id])
    manor_map = {m.pk: m for m in ManorModel.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
    attacker = manor_map.get(run.attacker_id)
    defender = manor_map.get(run.defender_id)
    if attacker is None or defender is None:
        return

    if is_attacker_victory:
        defender_actual = _apply_pvp_delta(defender, defender_change)
        if cap_winner_gain_to_loser_loss and attacker_change > 0:
            attacker_change = min(attacker_change, abs(defender_actual))
        attacker_actual = _apply_pvp_delta(attacker, attacker_change)
    else:
        attacker_actual = _apply_pvp_delta(attacker, attacker_change)
        if cap_winner_gain_to_loser_loss and defender_change > 0:
            defender_change = min(defender_change, abs(attacker_actual))
        defender_actual = _apply_pvp_delta(defender, defender_change)

    run.attacker_prestige_change = attacker_actual
    run.defender_prestige_change = defender_actual
