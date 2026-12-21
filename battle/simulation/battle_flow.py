"""
战斗流程控制
"""

from __future__ import annotations

import logging
import random
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from django.utils import timezone

from ..arena_coop import try_trigger_arena_coop_pre_action_heal
from ..modifier_lifecycle import clear_action_modifiers
from ..passives import run_passives_for_timing
from ..random_context import CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS, CURRENT_BATTLE_ENGINE_VERSION
from ..status_manager import try_trigger_battle_heal_on_action
from ..support_effects import (
    _UNIT_IN_ACTIVE_TURN_KEY,
    advance_caster_support_effects_on_turn_start,
    advance_dead_caster_support_effects_on_round_end,
    capture_active_support_effects,
    check_diaochan_biyue_alone_invalidation,
    check_liangzhu_butterfly_triggers,
    check_santa_sack_drop_events,
    consume_active_support_effects,
)
from ..utils.status_effects import (
    capture_active_status_effects,
    consume_active_status_effects,
    handle_pre_action_status,
)
from .attack_execution import perform_attack
from .constants import MAX_ALLOWED_PRIORITY, MIN_ALLOWED_PRIORITY
from .report_state import snapshot_round_lineups, snapshot_unit_state
from .turn_order import determine_turn_order
from .utils import alive, roll_loot, summarize_losses

if TYPE_CHECKING:
    from ..combatants_pkg.core import BattleSimulationResult, Combatant

logger = logging.getLogger(__name__)


def _clamp_min_priority(min_priority: int) -> int:
    if min_priority < MIN_ALLOWED_PRIORITY:
        logger.warning(
            "Priority value %d exceeds minimum allowed %d, clamping",
            min_priority,
            MIN_ALLOWED_PRIORITY,
        )
        return MIN_ALLOWED_PRIORITY

    if min_priority > MAX_ALLOWED_PRIORITY:
        logger.warning(
            "Priority value %d exceeds maximum allowed %d, clamping",
            min_priority,
            MAX_ALLOWED_PRIORITY,
        )
        return MAX_ALLOWED_PRIORITY

    return min_priority


def _iter_phase_attackers(
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    rng: random.Random,
    priority: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list["Combatant"]:
    # Negative priority phases are cumulative by design: a faster unit with
    # priority -2 acts in both the -2 phase and the later -1 phase.
    return [
        actor
        for actor in determine_turn_order(
            attacker_team, defender_team, rng, round_priority=priority, battle_engine_version=battle_engine_version
        )
        if actor.priority <= priority
    ]


def _append_heal_event(events: List[Dict[str, Any]], heal_event: Dict[str, Any] | None) -> None:
    if not heal_event:
        return
    heal_event["order"] = len(events) + 1
    heal_event["type"] = "heal"
    events.append(heal_event)


def _append_status_event(events: List[Dict[str, Any]], status_event: Dict[str, Any] | None) -> None:
    if not status_event:
        return
    status_event["order"] = len(events) + 1
    events.append(status_event)


def _append_passive_events(events: List[Dict[str, Any]], passive_events: List[Dict[str, Any]]) -> None:
    for passive_event in passive_events:
        passive_event["order"] = len(events) + 1
        events.append(passive_event)


def _normalize_event_orders(events: List[Dict[str, Any]]) -> None:
    for idx, event in enumerate(events, start=1):
        event["order"] = idx


def _pop_attack_passive_events(event: Dict[str, Any] | None, key: str) -> List[Dict[str, Any]]:
    if not event:
        return []
    nested = event.pop(key, None) or []
    if not isinstance(nested, list):
        return []
    return [item for item in nested if isinstance(item, dict)]


def _append_attack_event(
    events: List[Dict[str, Any]], event: Dict[str, Any] | None, priority: int | None = None
) -> None:
    if not event:
        return
    for passive_event in _pop_attack_passive_events(event, "passive_events_before"):
        # 挡刀提示与逐目标技能效果提示属于当前命中，需跟随攻击行展示，不能分散到顶层或对方阵营行动中。
        if passive_event.get("original_target") is not None or passive_event.get("skill_label") == "技能效果":
            event.setdefault("passive_events_before", []).append(passive_event)
            continue
        passive_event["order"] = len(events) + 1
        events.append(passive_event)
    event["order"] = len(events) + 1
    if priority is not None:
        event["priority_phase"] = priority
        event["preemptive"] = True
    events.append(event)
    # 分队追加攻击与挡刀后的剑气提示跟随实际命中行展示。
    if event.get("additional_attacks") or any(
        passive.get("original_target") is not None for passive in event.get("passive_events_before", [])
    ):
        return
    for passive_event in _pop_attack_passive_events(event, "passive_events_after"):
        passive_event["order"] = len(events) + 1
        events.append(passive_event)


def _perform_versioned_attack(
    actor: "Combatant",
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    rng: random.Random,
    *,
    round_priority: int,
    battle_engine_version: str,
) -> Dict[str, Any] | None:
    if battle_engine_version == CURRENT_BATTLE_ENGINE_VERSION:
        return perform_attack(actor, attacker_team, defender_team, rng, round_priority=round_priority)
    return perform_attack(
        actor,
        attacker_team,
        defender_team,
        rng,
        round_priority=round_priority,
        battle_engine_version=battle_engine_version,
    )


def _append_waiting_units(
    events: List[Dict[str, Any]],
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    priority: int,
) -> None:
    waiting_units = [
        unit for unit in alive(attacker_team) + alive(defender_team) if unit.priority > priority and unit.hp > 0
    ]
    for unit in waiting_units:
        waiting_message = "镇守中" if getattr(unit, "kind", "") == "city_defense" else "整阵待命"
        events.append(
            {
                "actor": unit.name,
                "side": unit.side,
                "status": "charging",
                "message": waiting_message,
                "actor_state": snapshot_unit_state(unit),
                "order": len(events) + 1,
            }
        )


def _resolve_winner(attacker_units: List["Combatant"], defender_units: List["Combatant"]) -> str:
    if not alive(defender_units):
        return "attacker"
    if not alive(attacker_units):
        return "defender"
    return "defender"


def _resolve_drops(
    winner: str,
    drop_table: Dict[str, Any] | None,
    config: dict,
    rng: random.Random,
) -> Dict[str, int]:
    if winner != "attacker":
        return {}

    if drop_table is not None:
        from common.utils.loot import resolve_drop_rewards

        return resolve_drop_rewards(drop_table, rng)

    return roll_loot(config, rng)


def _build_result_timestamps(travel_seconds: int | None) -> tuple:
    now = timezone.now()
    travel = timedelta(seconds=travel_seconds if travel_seconds is not None else 5)
    starts_at = now + travel
    completed_at = starts_at
    return starts_at, completed_at


def _run_round_start_phase(
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    rng: random.Random,
    round_no: int,
    events: List[Dict[str, Any]],
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    from ..arena_coop import sync_arena_coop_combat_state
    from ..passives import run_passives_for_timing
    from ..status_manager import prepare_combatants_for_round

    prepare_combatants_for_round(
        attacker_team,
        defender_team,
        round_no,
        promote_pending=True,
        battle_engine_version=battle_engine_version,
    )
    for status_event in sync_arena_coop_combat_state(attacker_team, defender_team, round_no):
        _append_status_event(events, status_event)
    for unit in alive(attacker_team) + alive(defender_team):
        passive_events: List[Dict[str, Any]] = []
        run_passives_for_timing(
            "round_start",
            actor=unit,
            target=None,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=round_no,
            event_sink=passive_events,
            rng=rng,
        )
        _append_passive_events(events, passive_events)
    _append_passive_events(
        events,
        check_diaochan_biyue_alone_invalidation(
            attacker_team,
            defender_team,
            battle_engine_version=battle_engine_version,
        ),
    )
    _append_passive_events(
        events,
        check_santa_sack_drop_events(
            attacker_team,
            defender_team,
            round_no=round_no,
            battle_engine_version=battle_engine_version,
        ),
    )


def _execute_actor_turn(
    actor: "Combatant",
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    rng: random.Random,
    *,
    round_no: int,
    round_priority: int,
    priority_tag: int | None,
    events: List[Dict[str, Any]],
    battle_engine_version: str,
) -> None:
    if actor.hp <= 0:
        return
    actor_state = actor.battle_state if isinstance(getattr(actor, "battle_state", None), dict) else None
    previous_in_turn = actor_state.get(_UNIT_IN_ACTIVE_TURN_KEY) if actor_state is not None else None
    if actor_state is not None:
        actor_state[_UNIT_IN_ACTIVE_TURN_KEY] = True
    try:
        # v17 起，按回合持续的辅助效果在施法者下一回合行动开始时结算并到期（即使受控亦照常推进）。
        advance_caster_support_effects_on_turn_start(
            actor,
            attacker_team,
            defender_team,
            round_no=round_no,
            battle_engine_version=battle_engine_version,
        )
        active_statuses = capture_active_status_effects(actor)
        active_support = capture_active_support_effects(actor)
        # 先判定控制状态（眩晕/冻结等）
        if handle_pre_action_status(actor, events):
            consume_active_status_effects(actor, active_statuses)
            consume_active_support_effects(actor, active_support)
            clear_action_modifiers(attacker_team)
            clear_action_modifiers(defender_team)
            return
        passive_events: List[Dict[str, Any]] = []
        run_passives_for_timing(
            "action_before",
            actor=actor,
            target=None,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=round_no,
            event_sink=passive_events,
            rng=rng,
        )
        _append_passive_events(events, passive_events)
        # 未被控制的单位，在行动前尝试触发五气朝元（拳类武艺科技）
        _append_heal_event(events, try_trigger_arena_coop_pre_action_heal(actor))
        _append_heal_event(
            events,
            try_trigger_battle_heal_on_action(actor, rng, battle_engine_version=battle_engine_version),
        )
        _append_attack_event(
            events,
            _perform_versioned_attack(
                actor,
                attacker_team,
                defender_team,
                rng,
                round_priority=round_priority,
                battle_engine_version=battle_engine_version,
            ),
            priority_tag,
        )
        passive_events = []
        run_passives_for_timing(
            "action_end",
            actor=actor,
            target=None,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=round_no,
            event_sink=passive_events,
            rng=rng,
        )
        passive_events.extend(
            check_diaochan_biyue_alone_invalidation(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        passive_events.extend(
            check_liangzhu_butterfly_triggers(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        _append_passive_events(events, passive_events)
        consume_active_status_effects(actor, active_statuses)
        consume_active_support_effects(actor, active_support)
        clear_action_modifiers(attacker_team)
        clear_action_modifiers(defender_team)
    finally:
        if actor_state is not None:
            if previous_in_turn is None:
                actor_state.pop(_UNIT_IN_ACTIVE_TURN_KEY, None)
            else:
                actor_state[_UNIT_IN_ACTIVE_TURN_KEY] = previous_in_turn


def _advance_skip_turn_unit_statuses(
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    if battle_engine_version not in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS:
        return
    # 城防等 skip_turn=True 的单位不进入出手序列，在回合末统一推进一次状态倒计时，避免破甲等减益永不过期。
    for unit in (*alive(attacker_team), *alive(defender_team)):
        if getattr(unit, "battle_modifiers", {}).get("skip_turn") and getattr(unit, "status_effects", None):
            consume_active_status_effects(unit, capture_active_status_effects(unit))


def _resolve_standard_round(
    attacker_units: List["Combatant"],
    defender_units: List["Combatant"],
    rng: random.Random,
    round_no: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> Dict[str, Any]:
    lineups = snapshot_round_lineups(attacker_units, defender_units)
    events: List[Dict[str, Any]] = []
    _run_round_start_phase(
        attacker_units,
        defender_units,
        rng,
        round_no,
        events,
        battle_engine_version=battle_engine_version,
    )

    for actor in determine_turn_order(attacker_units, defender_units, rng, battle_engine_version=battle_engine_version):
        _execute_actor_turn(
            actor,
            attacker_units,
            defender_units,
            rng,
            round_no=round_no,
            round_priority=0,
            priority_tag=None,
            events=events,
            battle_engine_version=battle_engine_version,
        )
        if not alive(defender_units) or not alive(attacker_units):
            break

    _advance_skip_turn_unit_statuses(
        attacker_units,
        defender_units,
        battle_engine_version=battle_engine_version,
    )
    advance_dead_caster_support_effects_on_round_end(
        attacker_units,
        defender_units,
        round_no=round_no,
        battle_engine_version=battle_engine_version,
    )
    return {"round": round_no, "lineups": lineups, "events": events}


def resolve_priority_phases(
    attacker_team: List["Combatant"],
    defender_team: List["Combatant"],
    rng: random.Random,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> Tuple[List[Dict[str, Any]], int]:
    participants = alive(attacker_team) + alive(defender_team)
    priority_values = sorted(
        {int(getattr(c, "priority", 0) or 0) for c in participants if int(getattr(c, "priority", 0) or 0) < 0}
    )
    if not priority_values:
        return [], 1
    rounds: List[Dict[str, Any]] = []
    next_round_no = 1
    min_priority = _clamp_min_priority(min(priority_values))

    staged_priorities = list(range(min_priority, 0))
    for priority in staged_priorities:
        lineups = snapshot_round_lineups(attacker_team, defender_team)
        events: List[Dict[str, Any]] = []
        _run_round_start_phase(
            attacker_team,
            defender_team,
            rng,
            next_round_no,
            events,
            battle_engine_version=battle_engine_version,
        )
        phase_attackers = _iter_phase_attackers(
            attacker_team, defender_team, rng, priority, battle_engine_version=battle_engine_version
        )
        for actor in phase_attackers:
            _execute_actor_turn(
                actor,
                attacker_team,
                defender_team,
                rng,
                round_no=next_round_no,
                round_priority=priority,
                priority_tag=priority,
                events=events,
                battle_engine_version=battle_engine_version,
            )
        _advance_skip_turn_unit_statuses(
            attacker_team,
            defender_team,
            battle_engine_version=battle_engine_version,
        )
        advance_dead_caster_support_effects_on_round_end(
            attacker_team,
            defender_team,
            round_no=next_round_no,
            battle_engine_version=battle_engine_version,
        )
        _append_waiting_units(events, attacker_team, defender_team, priority)
        rounds.append({"round": next_round_no, "lineups": lineups, "events": events, "priority": priority})
        next_round_no += 1
        if not alive(attacker_team) or not alive(defender_team):
            break
    return rounds, next_round_no


def simulate_battle(
    attacker_units: List["Combatant"],
    defender_units: List["Combatant"],
    rng: random.Random,
    seed: int,
    travel_seconds: int | None,
    config: dict,
    drop_table: Dict[str, Any] | None = None,
    max_rounds: int | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    attacker_troop_loss_rate: float | None = None,
    defender_troop_loss_rate: float | None = None,
) -> "BattleSimulationResult":
    from ..combatants_pkg.core import BattleSimulationResult
    from ..constants import MAX_ROUNDS
    from ..passives import run_passives_for_timing

    if max_rounds is None:
        max_rounds = int(config.get("max_rounds", MAX_ROUNDS))

    # 安全修复：验证回合数范围，防止负数和过大值导致异常
    max_rounds = max(1, min(max_rounds, MAX_ROUNDS * 2))
    rounds: List[Dict[str, Any]] = []
    initial_lineups = snapshot_round_lineups(attacker_units, defender_units)
    battle_start_events: List[Dict[str, Any]] = []
    for unit in alive(attacker_units) + alive(defender_units):
        passive_events: List[Dict[str, Any]] = []
        run_passives_for_timing(
            "battle_start",
            actor=unit,
            target=None,
            attacker_team=attacker_units,
            defender_team=defender_units,
            round_no=1,
            event_sink=passive_events,
            rng=rng,
        )
        _append_passive_events(battle_start_events, passive_events)
    from ..support_effects import initialize_liangzhu_battle_effects, initialize_wugang_battle_effects
    from .qiannv import protect_black_mountain

    priority_values = [
        int(getattr(c, "priority", 0) or 0)
        for c in alive(attacker_units) + alive(defender_units)
        if int(getattr(c, "priority", 0) or 0) < 0
    ]
    priority_phase_count = abs(_clamp_min_priority(min(priority_values))) if priority_values else 0
    for team in (attacker_units, defender_units):
        _append_passive_events(
            battle_start_events,
            protect_black_mountain(team, priority_rounds=priority_phase_count),
        )
    _append_passive_events(
        battle_start_events,
        initialize_liangzhu_battle_effects(
            attacker_units,
            defender_units,
            battle_engine_version=battle_engine_version,
        ),
    )
    _append_passive_events(
        battle_start_events,
        initialize_wugang_battle_effects(
            attacker_units,
            defender_units,
            battle_engine_version=battle_engine_version,
        ),
    )
    if battle_engine_version == CURRENT_BATTLE_ENGINE_VERSION:
        priority_rounds, next_round_start = resolve_priority_phases(attacker_units, defender_units, rng)
    else:
        priority_rounds, next_round_start = resolve_priority_phases(
            attacker_units, defender_units, rng, battle_engine_version=battle_engine_version
        )
    rounds.extend(priority_rounds)
    round_no = next_round_start
    remaining_rounds = max(0, max_rounds - len(priority_rounds))
    while remaining_rounds > 0 and alive(attacker_units) and alive(defender_units):
        if battle_engine_version == CURRENT_BATTLE_ENGINE_VERSION:
            rounds.append(_resolve_standard_round(attacker_units, defender_units, rng, round_no))
        else:
            rounds.append(
                _resolve_standard_round(
                    attacker_units,
                    defender_units,
                    rng,
                    round_no,
                    battle_engine_version=battle_engine_version,
                )
            )
        round_no += 1
        remaining_rounds -= 1
    if rounds:
        # 开战被动会并入第一回合，因此第一回合必须保留被动触发前的初始阵容。
        rounds[0]["lineups"] = initial_lineups
    if battle_start_events:
        if not rounds:
            rounds.append({"round": 1, "lineups": initial_lineups, "events": []})
        first_round_events = list(battle_start_events) + list(rounds[0].get("events") or [])
        _normalize_event_orders(first_round_events)
        rounds[0]["events"] = first_round_events

    winner = _resolve_winner(attacker_units, defender_units)
    starts_at, completed_at = _build_result_timestamps(travel_seconds)

    losses = summarize_losses(
        attacker_units,
        defender_units,
        winner,
        rng,
        attacker_troop_loss_rate=attacker_troop_loss_rate,
        defender_troop_loss_rate=defender_troop_loss_rate,
    )
    drops = _resolve_drops(winner, drop_table, config, rng)

    return BattleSimulationResult(
        rounds=rounds,
        winner=winner,
        losses=losses,
        drops=drops,
        seed=seed,
        starts_at=starts_at,
        completed_at=completed_at,
    )
