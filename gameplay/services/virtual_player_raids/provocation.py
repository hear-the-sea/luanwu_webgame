"""48 小时挑衅度计算与虚拟玩家反制排期逻辑。"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta

from django.db import InterfaceError, OperationalError, transaction
from django.utils import timezone

from core.utils.infrastructure import (
    INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from gameplay.models import BotRetaliationPlan, Manor, RaidRun
from gameplay.services.expedition_limits import ACTIVE_RAID_STATUSES
from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

from .config import VirtualPlayerRaidConfig, load_virtual_player_raid_config
from .personalities import (
    effective_behavior_weights,
    effective_trigger_probability,
    resolve_bot_personality,
    scaled_delay_bounds,
)

logger = logging.getLogger(__name__)

RETALIATION_EVALUATION_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    OperationalError,
    InterfaceError,
    infrastructure_exceptions=INFRASTRUCTURE_EXCEPTIONS,
)

ACTIVE_PLAN_STATUSES = (
    BotRetaliationPlan.Status.SCHEDULED,
    BotRetaliationPlan.Status.SCOUTING,
    BotRetaliationPlan.Status.MARCHING,
)


def _choose_weighted_mode(
    weights: tuple[tuple[str, float], ...],
    rng: random.Random,
) -> str:
    total = sum(weight for _mode, weight in weights if weight > 0.0)
    if total <= 0.0:
        return BotRetaliationPlan.BehaviorMode.SCOUT_THEN_RAID
    roll = rng.random() * total
    cumulative = 0.0
    for mode, weight in weights:
        if weight <= 0.0:
            continue
        cumulative += weight
        if roll <= cumulative:
            return mode
    return weights[-1][0]


def calculate_provocation_score(
    target_manor: Manor,
    *,
    now: datetime | None = None,
    config: VirtualPlayerRaidConfig | None = None,
    since_override: datetime | None = None,
) -> float:
    """统计真实玩家在滚动 48 小时窗口内主动打劫虚拟玩家获胜的累计挑衅度。"""
    current_time = now or timezone.now()
    resolved_config = config or load_virtual_player_raid_config()
    window_start = current_time - timedelta(hours=resolved_config.provocation_window_hours)

    if since_override is not None:
        cutoff = max(window_start, since_override)
    else:
        last_plan_created = (
            BotRetaliationPlan.objects.filter(
                target_manor=target_manor,
                status__in=(
                    BotRetaliationPlan.Status.MARCHING,
                    BotRetaliationPlan.Status.COMPLETED,
                ),
            )
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        cutoff = max(window_start, last_plan_created) if last_plan_created else window_start

    runs = RaidRun.objects.filter(
        attacker=target_manor,
        defender__bot_profile__isnull=False,
        is_attacker_victory=True,
        started_at__gte=cutoff,
    ).only("battle_rewards")

    score = 0.0
    for run in runs:
        rewards = run.battle_rewards if isinstance(run.battle_rewards, dict) else {}
        # 玩家反攻虚拟玩家解救自家被俘门客属于正当救人，不计入挑衅度。
        if rewards.get("rescue"):
            continue
        score += 1.0
        if rewards.get("capture") or rewards.get("third_party_capture"):
            score += resolved_config.capture_score_bonus
    return round(score, 4)


def evaluate_virtual_player_retaliation_for_raid(
    raid_run_id: int,
    *,
    now: datetime | None = None,
    config: VirtualPlayerRaidConfig | None = None,
    rng: random.Random | None = None,
) -> BotRetaliationPlan | None:
    """在真实玩家踢馆虚拟玩家获胜后评估是否排期反制踢馆。"""
    resolved_config = config or load_virtual_player_raid_config()
    if not resolved_config.enabled:
        return None

    run = RaidRun.objects.select_related("attacker", "defender").filter(pk=raid_run_id).first()
    if run is None or run.is_attacker_victory is not True:
        return None
    if isinstance(run.battle_rewards, dict) and run.battle_rewards.get("rescue"):
        return None
    if run.attacker_id == run.defender_id:
        return None
    # 仅针对「真实玩家进攻虚拟玩家」触发反制。
    if is_bot_manor_id(run.attacker_id):
        return None
    if not is_bot_manor_id(run.defender_id):
        return None

    current_time = now or timezone.now()
    resolved_rng = rng or random.Random()

    with transaction.atomic():
        target_manor = Manor.objects.select_for_update().filter(pk=run.attacker_id).first()
        if target_manor is None:
            return None
        if (
            target_manor.newbie_protection_until is not None and target_manor.newbie_protection_until > current_time
        ) or (target_manor.peace_shield_until is not None and target_manor.peace_shield_until > current_time):
            return None
        if BotRetaliationPlan.objects.filter(
            target_manor=target_manor,
            status__in=ACTIVE_PLAN_STATUSES,
        ).exists():
            return None
        if BotRetaliationPlan.objects.filter(
            target_manor=target_manor,
            cooldown_until__gt=current_time,
        ).exists():
            return None
        if RaidRun.objects.filter(
            defender=target_manor,
            status__in=ACTIVE_RAID_STATUSES,
            attacker__bot_profile__isnull=False,
        ).exists():
            return None

        score = calculate_provocation_score(target_manor, now=current_time, config=resolved_config)
        base_probability = resolved_config.trigger_probability_for_score(score)
        personality = resolve_bot_personality(run.defender_id, resolved_config.personalities)
        probability = effective_trigger_probability(base_probability, personality)
        if probability <= 0.0:
            return None
        if resolved_rng.random() >= probability:
            return None

        delay_min, delay_max = scaled_delay_bounds(
            resolved_config.delay_minutes_min,
            resolved_config.delay_minutes_max,
            personality,
        )
        delay_minutes = resolved_rng.randint(delay_min, delay_max)
        behavior_weights = effective_behavior_weights(resolved_config.scout_behavior_weights, personality)
        behavior_mode = _choose_weighted_mode(behavior_weights, resolved_rng)
        plan = BotRetaliationPlan.objects.create(
            target_manor=target_manor,
            trigger_raid_run=run,
            status=BotRetaliationPlan.Status.SCHEDULED,
            behavior_mode=behavior_mode,
            provocation_score=score,
            scheduled_action_at=current_time + timedelta(minutes=delay_minutes),
        )
        logger.info(
            "Scheduled virtual player retaliation plan: plan_id=%s target=%s victim_personality=%s mode=%s score=%.2f delay_min=%d",
            plan.pk,
            target_manor.pk,
            personality.key,
            behavior_mode,
            score,
            delay_minutes,
        )
        return plan


def schedule_retaliation_evaluation_after_commit(
    raid_run_id: int,
    *,
    now: datetime | None = None,
) -> None:
    """在战斗事务提交后尽力评估反制计划，瞬态基础设施异常不反噬主战斗流程。"""
    from core.utils.side_effects import schedule_best_effort_after_commit

    def _run() -> None:
        evaluate_virtual_player_retaliation_for_raid(raid_run_id, now=now)

    schedule_best_effort_after_commit(
        _run,
        logger=logger,
        log_message=f"virtual player retaliation evaluation failed: run_id={raid_run_id}",
        expected_exceptions=RETALIATION_EVALUATION_EXCEPTIONS,
        degraded_component="virtual_player_retaliation",
    )
