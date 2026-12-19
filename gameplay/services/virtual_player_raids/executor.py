"""虚拟玩家反制踢馆排期执行器：三态自然侦察、来袭出征与状态推进。"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from battle.models import TroopTemplate
from core.exceptions import RaidStartError, ScoutStartError
from gameplay.constants import PVPConstants
from gameplay.models import BotRetaliationPlan, Manor, PlayerTroop, RaidRun, ScoutRecord
from gameplay.services.action_points import (
    ACTION_POINT_EXPEDITION_COST,
    get_current_action_points,
    restore_action_points,
)
from gameplay.services.expedition_limits import ACTIVE_RAID_STATUSES
from gameplay.services.raid.combat.loot_protection import evaluate_defender_repeat_loot_policy
from gameplay.services.raid.combat.runs import start_raid
from gameplay.services.raid.scout import finalize_scout, finalize_scout_return, get_scout_count, start_scout
from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

from .config import VirtualPlayerRaidConfig, load_virtual_player_raid_config
from .matchmaking import BotRaidMatch, select_bot_raid_match
from .personalities import resolve_bot_personality, scaled_cooldown_bounds, scaled_delay_bounds

logger = logging.getLogger(__name__)

TERMINAL_RAID_STATUSES = (
    RaidRun.Status.COMPLETED,
    RaidRun.Status.FAILED,
)
CAS_LEASE_DURATION = timedelta(minutes=15)
DEFAULT_MAX_BATCH_DURATION_SECONDS = 180.0
MAX_PLAN_EXECUTION_RETRIES = 3
SYNC_COMPLETED_BATCH_LIMIT = 200


def _roll_full_cooldown(
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
    *,
    attacker_manor_id: int | None = None,
) -> datetime:
    personality = resolve_bot_personality(attacker_manor_id, config.personalities)
    min_hours, max_hours = scaled_cooldown_bounds(
        config.cooldown_hours_min,
        config.cooldown_hours_max,
        personality,
    )
    hours = rng.randint(min_hours, max_hours)
    return now + timedelta(hours=hours)


def _roll_short_cooldown(
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
    *,
    attacker_manor_id: int | None = None,
) -> datetime:
    personality = resolve_bot_personality(attacker_manor_id, config.personalities)
    min_hours, max_hours = scaled_cooldown_bounds(
        config.scout_only_cooldown_hours_min,
        config.scout_only_cooldown_hours_max,
        personality,
    )
    hours = rng.randint(min_hours, max_hours)
    return now + timedelta(hours=hours)


def _ensure_bot_has_scout_troop(bot_manor: Manor) -> bool:
    """虚拟玩家默认不主动囤积探子，执行自然侦察前为其补足 1 名探子以复用真实侦察链路。"""
    if get_scout_count(bot_manor) >= 1:
        return True
    scout_template = TroopTemplate.objects.filter(key=PVPConstants.SCOUT_TROOP_KEY).first()
    if scout_template is None:
        return False
    # 严格遵守全局 Manor -> PlayerTroop 锁序，避免与战斗/维护并发时出现 AB-BA 死锁。
    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=bot_manor.pk)
        troop = (
            PlayerTroop.objects.select_for_update().filter(manor=locked_manor, troop_template=scout_template).first()
        )
        if troop is None:
            PlayerTroop.objects.create(manor=locked_manor, troop_template=scout_template, count=1)
        elif troop.count < 1:
            troop.count = 1
            troop.save(update_fields=["count"])
    return True


def _ensure_bot_has_action_points(bot_manor: Manor, *, now: datetime) -> None:
    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=bot_manor.pk)
        current_ap = get_current_action_points(locked_manor, now=now)
        if current_ap < ACTION_POINT_EXPEDITION_COST:
            restore_action_points(locked_manor, ACTION_POINT_EXPEDITION_COST - current_ap, now=now)


def _is_manor_protected_at(manor: Manor, *, now: datetime) -> bool:
    return bool(
        (manor.newbie_protection_until is not None and manor.newbie_protection_until > now)
        or (manor.peace_shield_until is not None and manor.peace_shield_until > now)
    )


def _check_target_defense_availability(
    target_manor: Manor,
    *,
    now: datetime,
    rng: random.Random,
) -> tuple[str, datetime | None, str]:
    """评估目标是否受保护或正遭连续进攻：返回 (action, defer_until, reason)。"""
    if _is_manor_protected_at(target_manor, now=now):
        return ("cancel", None, "target_protected")
    # 目标当前已有任何敌军来袭（无论真人或虚拟玩家），延后出手避免集火围殴。
    if RaidRun.objects.filter(
        defender=target_manor,
        status__in=ACTIVE_RAID_STATUSES,
    ).exists():
        defer_minutes = rng.randint(60, 90)
        return ("defer", now + timedelta(minutes=defer_minutes), "target_under_incoming_raid")
    repeat_policy = evaluate_defender_repeat_loot_policy(target_manor, now=now)
    if repeat_policy.mode == "cooldown":
        wait_seconds = max(0, int(repeat_policy.cooldown_remaining_seconds)) + rng.randint(15, 45) * 60
        return ("defer", now + timedelta(seconds=wait_seconds), "target_repeat_loot_cooldown")
    if repeat_policy.mode == "daily_limit":
        return ("cancel", None, "target_repeat_loot_daily_limit")
    return ("proceed", None, "")


def _bind_dispatched_raid_to_plan(
    plan: BotRetaliationPlan,
    run: RaidRun,
    *,
    attacker_manor: Manor,
    estimated_win_rate: float | None,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> None:
    plan.status = BotRetaliationPlan.Status.MARCHING
    plan.attacker_manor = attacker_manor
    plan.raid_run = run
    if estimated_win_rate is not None:
        plan.estimated_win_rate = estimated_win_rate
    plan.cooldown_until = _roll_full_cooldown(now, config, rng, attacker_manor_id=attacker_manor.pk)
    plan.cancel_reason = ""
    plan.save(
        update_fields=[
            "status",
            "attacker_manor",
            "raid_run",
            "estimated_win_rate",
            "cooldown_until",
            "cancel_reason",
            "updated_at",
        ]
    )


def _bind_dispatched_scout_to_plan(
    plan: BotRetaliationPlan,
    scout_record: ScoutRecord,
    *,
    attacker_manor: Manor,
    estimated_win_rate: float | None,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> None:
    personality = resolve_bot_personality(attacker_manor.pk, config.personalities)
    post_min, post_max = scaled_delay_bounds(
        config.post_scout_delay_minutes_min,
        config.post_scout_delay_minutes_max,
        personality,
    )
    post_delay_minutes = rng.randint(post_min, post_max)
    if scout_record.return_at is not None:
        scout_ready_at = scout_record.return_at
    elif scout_record.complete_at is not None:
        scout_ready_at = scout_record.complete_at + timedelta(seconds=max(0, int(scout_record.travel_time or 0)))
    else:
        scout_ready_at = now
    plan.status = BotRetaliationPlan.Status.SCOUTING
    plan.attacker_manor = attacker_manor
    plan.scout_record = scout_record
    if estimated_win_rate is not None:
        plan.estimated_win_rate = estimated_win_rate
    plan.scheduled_action_at = max(now, scout_ready_at) + timedelta(minutes=post_delay_minutes)
    plan.cancel_reason = ""
    plan.save(
        update_fields=[
            "status",
            "attacker_manor",
            "scout_record",
            "estimated_win_rate",
            "scheduled_action_at",
            "cancel_reason",
            "updated_at",
        ]
    )


def _reconcile_orphan_dispatched_raid(
    plan: BotRetaliationPlan,
    *,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
    attacker_manor_id: int | None = None,
) -> bool:
    """幂等认领上次发兵成功但 plan.save 失败遗留的活跃反制踢馆，防止 CAS 重试重复派兵。"""
    queryset = (
        RaidRun.objects.select_related("attacker")
        .filter(
            defender_id=plan.target_manor_id,
            status__in=ACTIVE_RAID_STATUSES,
            bot_retaliation_plans__isnull=True,
            started_at__gte=plan.created_at,
        )
        .order_by("-started_at", "-id")
    )
    if attacker_manor_id is not None:
        queryset = queryset.filter(attacker_id=attacker_manor_id)
    for run in queryset[:5]:
        if attacker_manor_id is None and not is_bot_manor_id(run.attacker_id):
            continue
        _bind_dispatched_raid_to_plan(
            plan,
            run,
            attacker_manor=run.attacker,
            estimated_win_rate=plan.estimated_win_rate,
            now=now,
            config=config,
            rng=rng,
        )
        logger.info(
            "Reconciled previously dispatched virtual player retaliation raid: plan_id=%s run_id=%s",
            plan.pk,
            run.pk,
        )
        return True
    return False


def _reconcile_orphan_dispatched_scout(
    plan: BotRetaliationPlan,
    *,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> bool:
    """幂等认领上次发侦察成功但 plan.save 失败遗留的活跃侦察记录。"""
    queryset = (
        ScoutRecord.objects.select_related("attacker")
        .filter(
            defender_id=plan.target_manor_id,
            status__in=(ScoutRecord.Status.SCOUTING, ScoutRecord.Status.RETURNING),
            bot_retaliation_plans__isnull=True,
            started_at__gte=plan.created_at,
        )
        .order_by("-started_at", "-id")
    )
    for scout_record in queryset[:5]:
        if not is_bot_manor_id(scout_record.attacker_id):
            continue
        _bind_dispatched_scout_to_plan(
            plan,
            scout_record,
            attacker_manor=scout_record.attacker,
            estimated_win_rate=plan.estimated_win_rate,
            now=now,
            config=config,
            rng=rng,
        )
        logger.info(
            "Reconciled previously dispatched virtual player retaliation scout: plan_id=%s scout_id=%s",
            plan.pk,
            scout_record.pk,
        )
        return True
    return False


def _launch_bot_raid_for_plan(
    plan: BotRetaliationPlan,
    match: BotRaidMatch,
    *,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> bool:
    _ensure_bot_has_action_points(match.attacker_manor, now=now)
    try:
        run = start_raid(
            match.attacker_manor,
            plan.target_manor,
            list(match.guest_ids),
            dict(match.troop_loadout),
        )
    except RaidStartError as exc:
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = f"raid_start_rejected:{str(exc)[:40]}"
        plan.cooldown_until = now + timedelta(hours=config.no_candidate_cooldown_hours)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return False

    _bind_dispatched_raid_to_plan(
        plan,
        run,
        attacker_manor=match.attacker_manor,
        estimated_win_rate=match.estimated_win_rate,
        now=now,
        config=config,
        rng=rng,
    )
    logger.info(
        "Launched virtual player retaliation raid: plan_id=%s attacker=%s personality=%s defender=%s run_id=%s win_rate=%s",
        plan.pk,
        match.attacker_manor.pk,
        match.personality or resolve_bot_personality(match.attacker_manor.pk, config.personalities).key,
        plan.target_manor_id,
        run.pk,
        match.estimated_win_rate,
    )
    return True


def _process_scheduled_plan(
    plan: BotRetaliationPlan,
    *,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> str:
    if _reconcile_orphan_dispatched_raid(plan, now=now, config=config, rng=rng):
        return "launched"
    if plan.behavior_mode != BotRetaliationPlan.BehaviorMode.DIRECT_RAID and _reconcile_orphan_dispatched_scout(
        plan, now=now, config=config, rng=rng
    ):
        return "scouted"

    target_manor = plan.target_manor
    action, defer_until, reason = _check_target_defense_availability(target_manor, now=now, rng=rng)
    if action == "defer" and defer_until is not None:
        plan.scheduled_action_at = defer_until
        plan.save(update_fields=["scheduled_action_at", "updated_at"])
        return "deferred"
    if action == "cancel":
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = reason
        plan.cooldown_until = now + timedelta(hours=config.no_candidate_cooldown_hours)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "cancelled"

    preferred_victim_id = plan.trigger_raid_run.defender_id if plan.trigger_raid_run is not None else None
    match = select_bot_raid_match(
        target_manor,
        now=now,
        config=config,
        rng=rng,
        preferred_bot_manor_id=preferred_victim_id,
    )
    if match is None:
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = "no_fair_candidate"
        plan.cooldown_until = now + timedelta(hours=config.no_candidate_cooldown_hours)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "cancelled"

    if plan.behavior_mode == BotRetaliationPlan.BehaviorMode.DIRECT_RAID:
        launched = _launch_bot_raid_for_plan(plan, match, now=now, config=config, rng=rng)
        return "launched" if launched else "cancelled"

    # SCOUT_THEN_RAID / SCOUT_ONLY: 先走真实探子侦察流程。
    if not _ensure_bot_has_scout_troop(match.attacker_manor):
        if plan.behavior_mode == BotRetaliationPlan.BehaviorMode.SCOUT_THEN_RAID:
            launched = _launch_bot_raid_for_plan(plan, match, now=now, config=config, rng=rng)
            return "launched" if launched else "cancelled"
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = "scout_template_missing"
        plan.cooldown_until = now + timedelta(hours=config.no_candidate_cooldown_hours)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "cancelled"

    try:
        scout_record = start_scout(match.attacker_manor, target_manor)
    except ScoutStartError as exc:
        if plan.behavior_mode == BotRetaliationPlan.BehaviorMode.SCOUT_THEN_RAID:
            launched = _launch_bot_raid_for_plan(plan, match, now=now, config=config, rng=rng)
            return "launched" if launched else "cancelled"
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = f"scout_start_rejected:{str(exc)[:40]}"
        plan.cooldown_until = now + timedelta(hours=config.no_candidate_cooldown_hours)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "cancelled"

    _bind_dispatched_scout_to_plan(
        plan,
        scout_record,
        attacker_manor=match.attacker_manor,
        estimated_win_rate=match.estimated_win_rate,
        now=now,
        config=config,
        rng=rng,
    )
    logger.info(
        "Started virtual player retaliation scout: plan_id=%s attacker=%s personality=%s defender=%s scout_id=%s mode=%s",
        plan.pk,
        match.attacker_manor.pk,
        match.personality or resolve_bot_personality(match.attacker_manor.pk, config.personalities).key,
        target_manor.pk,
        scout_record.pk,
        plan.behavior_mode,
    )
    return "scouted"


def _process_scouting_plan(
    plan: BotRetaliationPlan,
    *,
    now: datetime,
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
) -> str:
    scout_record = plan.scout_record
    if scout_record is not None and scout_record.status == ScoutRecord.Status.SCOUTING:
        if scout_record.complete_at and scout_record.complete_at > now:
            plan.scheduled_action_at = scout_record.complete_at + timedelta(minutes=1)
            plan.save(update_fields=["scheduled_action_at", "updated_at"])
            return "deferred"
        # 按探子真实到达时间结算去程，避免因 Celery 延迟把返程完成时间平白推后。
        outbound_arrival_time = scout_record.complete_at or now
        finalize_scout(scout_record, now=outbound_arrival_time)
        scout_record.refresh_from_db()
    if scout_record is not None and scout_record.status == ScoutRecord.Status.RETURNING:
        if scout_record.return_at and scout_record.return_at > now:
            plan.scheduled_action_at = scout_record.return_at + timedelta(minutes=1)
            plan.save(update_fields=["scheduled_action_at", "updated_at"])
            return "deferred"
        finalize_scout_return(scout_record, now=now)
        scout_record.refresh_from_db()

    if plan.behavior_mode == BotRetaliationPlan.BehaviorMode.SCOUT_ONLY:
        plan.status = BotRetaliationPlan.Status.COMPLETED
        plan.cancel_reason = "scout_only_retreat"
        plan.cooldown_until = _roll_short_cooldown(now, config, rng, attacker_manor_id=plan.attacker_manor_id)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "completed"

    if _reconcile_orphan_dispatched_raid(
        plan,
        now=now,
        config=config,
        rng=rng,
        attacker_manor_id=plan.attacker_manor_id,
    ):
        return "launched"

    target_manor = plan.target_manor
    action, defer_until, reason = _check_target_defense_availability(target_manor, now=now, rng=rng)
    if action == "defer" and defer_until is not None:
        plan.scheduled_action_at = defer_until
        plan.save(update_fields=["scheduled_action_at", "updated_at"])
        return "deferred"
    if action == "cancel":
        plan.status = BotRetaliationPlan.Status.CANCELLED
        plan.cancel_reason = f"{reason}_after_scout"
        plan.cooldown_until = _roll_full_cooldown(now, config, rng, attacker_manor_id=plan.attacker_manor_id)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "cancelled"

    # 优先由刚刚派过探子的同一虚拟玩家发兵，保证侦察与进攻人选一致。
    match = select_bot_raid_match(
        target_manor,
        now=now,
        config=config,
        rng=rng,
        preferred_bot_manor_id=plan.attacker_manor_id,
        strict_preferred_only=bool(plan.attacker_manor_id),
    )
    if match is None:
        plan.status = BotRetaliationPlan.Status.COMPLETED
        plan.cancel_reason = "defender_too_strong_after_scout"
        plan.cooldown_until = _roll_short_cooldown(now, config, rng, attacker_manor_id=plan.attacker_manor_id)
        plan.save(update_fields=["status", "cancel_reason", "cooldown_until", "updated_at"])
        return "completed"

    launched = _launch_bot_raid_for_plan(plan, match, now=now, config=config, rng=rng)
    return "launched" if launched else "cancelled"


def _parse_retry_count(cancel_reason: str) -> int:
    prefix = "exec_error_retry:"
    if not cancel_reason or not cancel_reason.startswith(prefix):
        return 0
    try:
        return max(0, int(cancel_reason.removeprefix(prefix)))
    except ValueError:
        return 0


def sync_completed_retaliation_plans(*, now: datetime | None = None) -> int:
    """将关联踢馆已经结束的行军中反制计划收敛为已完成。"""
    current_time = now or timezone.now()
    completed_ids = list(
        BotRetaliationPlan.objects.filter(status=BotRetaliationPlan.Status.MARCHING)
        .filter(Q(raid_run__isnull=True) | Q(raid_run__status__in=TERMINAL_RAID_STATUSES))
        .order_by("id")
        .values_list("pk", flat=True)[:SYNC_COMPLETED_BATCH_LIMIT]
    )
    if not completed_ids:
        return 0
    return int(
        BotRetaliationPlan.objects.filter(
            pk__in=completed_ids,
            status=BotRetaliationPlan.Status.MARCHING,
        ).update(status=BotRetaliationPlan.Status.COMPLETED, updated_at=current_time)
    )


def process_due_virtual_player_raids(
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
    config: VirtualPlayerRaidConfig | None = None,
    rng: random.Random | None = None,
    max_duration_seconds: float | None = DEFAULT_MAX_BATCH_DURATION_SECONDS,
) -> dict[str, int]:
    """扫描并推进到期的虚拟玩家反制踢馆计划。"""
    current_time = now or timezone.now()
    resolved_config = config or load_virtual_player_raid_config()
    resolved_rng = rng or random.Random()
    synced = sync_completed_retaliation_plans(now=current_time)

    if not resolved_config.enabled:
        return {
            "synced": synced,
            "scanned": 0,
            "scouted": 0,
            "launched": 0,
            "completed": 0,
            "cancelled": 0,
            "deferred": 0,
            "failed": 0,
        }

    limit = max(1, int(batch_size or resolved_config.execution_batch_size))
    due_ids = list(
        BotRetaliationPlan.objects.filter(
            status__in=(
                BotRetaliationPlan.Status.SCHEDULED,
                BotRetaliationPlan.Status.SCOUTING,
            ),
            scheduled_action_at__lte=current_time,
        )
        .order_by("scheduled_action_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )

    counts = {
        "synced": synced,
        "scanned": len(due_ids),
        "scouted": 0,
        "launched": 0,
        "completed": 0,
        "cancelled": 0,
        "deferred": 0,
        "failed": 0,
    }
    deadline = (
        time.monotonic() + float(max_duration_seconds)
        if max_duration_seconds is not None and max_duration_seconds > 0
        else None
    )
    for plan_id in due_ids:
        if deadline is not None and time.monotonic() >= deadline:
            break
        plan = (
            BotRetaliationPlan.objects.select_related(
                "target_manor",
                "attacker_manor",
                "trigger_raid_run",
                "scout_record",
            )
            .filter(
                pk=plan_id,
                status__in=(
                    BotRetaliationPlan.Status.SCHEDULED,
                    BotRetaliationPlan.Status.SCOUTING,
                ),
                scheduled_action_at__lte=current_time,
            )
            .first()
        )
        if plan is None:
            continue
        # 原子 CAS 续租 15 分钟（大于 5 分钟 Beat 周期），配合单批时间预算避免多 Worker 并发重复派兵。
        lease_until = current_time + CAS_LEASE_DURATION
        claimed = BotRetaliationPlan.objects.filter(
            pk=plan.pk,
            status=plan.status,
            scheduled_action_at=plan.scheduled_action_at,
        ).update(scheduled_action_at=lease_until, updated_at=current_time)
        if not claimed:
            continue
        claimed_status = plan.status
        plan.scheduled_action_at = lease_until
        try:
            if claimed_status == BotRetaliationPlan.Status.SCHEDULED:
                outcome = _process_scheduled_plan(plan, now=current_time, config=resolved_config, rng=resolved_rng)
            else:
                outcome = _process_scouting_plan(plan, now=current_time, config=resolved_config, rng=resolved_rng)
            counts[outcome] = counts.get(outcome, 0) + 1
        except Exception:
            counts["failed"] += 1
            retries = _parse_retry_count(plan.cancel_reason) + 1
            if retries >= MAX_PLAN_EXECUTION_RETRIES:
                BotRetaliationPlan.objects.filter(pk=plan.pk, status=claimed_status).update(
                    status=BotRetaliationPlan.Status.CANCELLED,
                    cancel_reason="exec_error_max_retries",
                    cooldown_until=current_time + timedelta(hours=resolved_config.no_candidate_cooldown_hours),
                    updated_at=current_time,
                )
            else:
                BotRetaliationPlan.objects.filter(pk=plan.pk, status=claimed_status).update(
                    cancel_reason=f"exec_error_retry:{retries}",
                    updated_at=current_time,
                )
            logger.warning(
                "Failed to advance virtual player retaliation plan: plan_id=%s status=%s retry=%d",
                plan.pk,
                claimed_status,
                retries,
                exc_info=True,
            )

    return counts
