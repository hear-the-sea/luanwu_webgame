"""
攻击执行逻辑
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any, Literal, cast

import battle.simulation.qiannv as qiannv

from ..passive_effects import consume_pending_extra_target_true_damage
from ..passives import run_passives_for_timing
from ..random_context import (
    CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS,
    CURRENT_BATTLE_ENGINE_VERSION,
    DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS,
    GROUPED_ATTACK_ENGINE_VERSIONS,
    GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS,
    GUEST_BURST_ENGINE_VERSIONS,
    SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS,
    TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS,
)
from ..support_effects import (
    build_xing_daorong_conditional_event,
    check_diaochan_biyue_alone_invalidation,
    check_liangzhu_butterfly_triggers,
    clear_butterfly_skill_burst,
    collect_hit_targets_from_attack_event,
    consume_butterfly_stacks_for_skill,
    execute_support_active_skill,
    get_effective_agility,
    has_active_ceyin_mark_on_team,
    is_hybrid_support_active_skill,
    is_support_active_skill,
    is_unit_untargetable,
    mark_active_skill_cooldown,
    record_pavilion_escort_after_hit,
    resolve_pavilion_escort_damage_share,
)
from .constants import TROOP_EXTRA_ATTACK_INTERVAL, TROOP_GROUP_DAMAGE_MULTIPLIER
from .damage_application import (
    action_counter_attempts,
    apply_damage_results,
    defer_qiang_wang_counters,
    resolve_deferred_qiang_wang_counters,
)
from .damage_calculation import calculate_attack_damage, calculate_passive_true_damage, process_status_effects
from .report_state import snapshot_unit_state
from .support_followup import try_trigger_ceyin_detonation
from .target_selection import is_ranged_attack, select_attack_targets
from .types import AttackLogEntry, AttackSkill, AttackType, _SelectedAttackTargets
from .utils import alive, calculate_dodge_chance

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant


def _trigger_attack_skills(actor: "Combatant", rng: random.Random) -> list[AttackSkill]:
    """
    触发本次攻击可用的技能集合。

    说明：
    - 该函数仅负责技能触发（含随机性），不负责目标选择、伤害计算或状态施加。
    - 为保持战斗可复现性（基于 seed），此处的 RNG 调用顺序需与历史实现一致。
    """
    from ..skills import trigger_skills

    return trigger_skills(actor, rng)


_DEFAULT_TRIGGER_ATTACK_SKILLS = _trigger_attack_skills


def _trigger_attack_skills_with_context(
    actor: "Combatant",
    rng: random.Random,
    *,
    round_priority: int,
    battle_engine_version: str,
    attacker_team: list["Combatant"] | None = None,
    defender_team: list["Combatant"] | None = None,
) -> list[AttackSkill]:
    if _trigger_attack_skills is _DEFAULT_TRIGGER_ATTACK_SKILLS:
        from ..skills import trigger_skills

        return trigger_skills(
            actor,
            rng,
            round_priority=round_priority,
            battle_engine_version=battle_engine_version,
            attacker_team=attacker_team,
            defender_team=defender_team,
        )
    return _trigger_attack_skills(actor, rng)


def _mark_action_complete(actor: "Combatant") -> None:
    actor.has_acted_this_round = True
    actor.last_round_acted = actor.current_round


def _finalize_attack_round(
    actor: "Combatant", action_logs: list[AttackLogEntry], *, finalize_action: bool = True
) -> AttackLogEntry | None:
    """
    完成本次行动的统一结算：
    - 标记行动完成（`has_acted_this_round` / `last_round_acted`）
    - 将本次攻击的额外目标或追加命中日志挂载到主日志 `additional_targets`
    """

    if finalize_action:
        _mark_action_complete(actor)
    if not action_logs:
        return None

    primary = action_logs[0]
    primary["additional_targets"] = action_logs[1:]
    return primary


def _read_damage_contract(application: Any, target: "Combatant") -> dict[str, int]:
    """Read the extended damage contract while tolerating legacy test/adaptor results."""

    target_application = getattr(application, "target", None)
    raw_damage = int(getattr(target_application, "raw_damage", getattr(application, "display_damage", 0)) or 0)
    hp_after = max(0, int(getattr(target_application, "hp_after", getattr(target, "hp", 0)) or 0))
    applied_damage = int(getattr(target_application, "applied_damage", raw_damage) or 0)
    strength_after = max(
        0,
        int(getattr(target_application, "strength_after", getattr(target, "troop_strength", 0)) or 0),
    )
    kills = max(0, int(getattr(application, "kills", 0) or 0))
    return {
        "raw_damage": raw_damage,
        "applied_damage": applied_damage,
        "overkill_damage": int(
            getattr(target_application, "overkill_damage", max(0, raw_damage - applied_damage)) or 0
        ),
        "hp_before": min(
            max(0, int(getattr(target, "max_hp", hp_after + applied_damage) or 0)),
            int(getattr(target_application, "hp_before", hp_after + applied_damage) or 0),
        ),
        "hp_after": hp_after,
        "strength_before": int(getattr(target_application, "strength_before", strength_after + kills) or 0),
        "strength_after": strength_after,
    }


def _read_secondary_damage(application: Any, name: str) -> tuple[int, int]:
    nested = getattr(application, name, None)
    raw_damage = int(getattr(nested, "raw_damage", getattr(application, f"{name}_damage", 0)) or 0)
    applied_damage = int(getattr(nested, "applied_damage", raw_damage) or 0)
    overkill_damage = int(getattr(nested, "overkill_damage", max(0, raw_damage - applied_damage)) or 0)
    return applied_damage, overkill_damage


def _apply_extra_target_true_damage(
    actor: "Combatant",
    target: "Combatant",
    effect: dict[str, Any],
    *,
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    round_priority: int,
    battle_engine_version: str,
    index: int,
    fallback_to_selected_target: bool = False,
    run_actor_attack_passives: bool = True,
) -> AttackLogEntry:
    passive_events_before: list[dict[str, Any]] = [
        {
            "type": "passive",
            "side": actor.side,
            "unit": actor.name,
            "effect": str(effect.get("log_name") or "被动技能"),
            "message": "当前目标追加伤害" if fallback_to_selected_target else "随机追加目标",
            "unit_state": snapshot_unit_state(actor),
        }
    ]
    if run_actor_attack_passives:
        run_passives_for_timing(
            "attack_before",
            actor=actor,
            target=target,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=actor.current_round,
            event_sink=passive_events_before,
            rng=rng,
        )

    damage = calculate_passive_true_damage(
        actor,
        target,
        value=float(effect.get("value") or 0),
        troop_value_multiplier=float(effect.get("troop_value_multiplier") or 1.0),
    )
    actor_team = attacker_team if actor.side == "attacker" else defender_team
    target_team = defender_team if target.side == "defender" else attacker_team
    effective_damage, escort_events, escort_protector, escort_shared = resolve_pavilion_escort_damage_share(
        target,
        damage,
        target_team=target_team,
        damage_source=actor,
        battle_engine_version=battle_engine_version,
    )
    ranged_attack = is_ranged_attack(actor, round_priority)
    application = apply_damage_results(
        actor,
        target,
        effective_damage,
        rng,
        ranged_attack=ranged_attack and battle_engine_version in GROUPED_ATTACK_ENGINE_VERSIONS,
        actor_team=actor_team,
        target_team=target_team,
        battle_engine_version=battle_engine_version,
    )
    damage_contract = _read_damage_contract(application, target)
    reflect_applied_damage, reflect_overkill_damage = _read_secondary_damage(application, "reflect")
    counter_applied_damage, counter_overkill_damage = _read_secondary_damage(application, "counter")
    actor_state = snapshot_unit_state(actor)
    target_state = snapshot_unit_state(target)
    passive_events_after: list[dict[str, Any]] = list(escort_events)
    passive_events_after.extend(
        record_pavilion_escort_after_hit(
            target,
            protector=escort_protector,
            shared_applied_damage=escort_shared,
            battle_engine_version=battle_engine_version,
        )
    )
    passive_events_after.extend(getattr(application, "reaction_passive_events", ()))
    run_passives_for_timing(
        "hit_taken",
        actor=target,
        target=actor,
        attacker_team=attacker_team,
        defender_team=defender_team,
        round_no=actor.current_round,
        event_sink=passive_events_after,
        rng=rng,
    )
    if run_actor_attack_passives:
        run_passives_for_timing(
            "attack_after",
            actor=actor,
            target=target,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=actor.current_round,
            event_sink=passive_events_after,
            rng=rng,
            battle_engine_version=battle_engine_version,
        )
    passive_events_after.extend(
        check_diaochan_biyue_alone_invalidation(
            attacker_team,
            defender_team,
            battle_engine_version=battle_engine_version,
        )
    )
    passive_events_after.extend(
        check_liangzhu_butterfly_triggers(
            attacker_team,
            defender_team,
            battle_engine_version=battle_engine_version,
        )
    )

    extra_entry: AttackLogEntry = {
        "actor": actor.name,
        "target": target.name,
        "damage": application.display_damage,
        "is_crit": False,
        "is_dodge": False,
        "side": actor.side,
        "skills": [],
        "agility": int(get_effective_agility(actor, battle_engine_version=battle_engine_version)),
        "kind": actor.kind,
        "priority": actor.priority,
        "status_inflicted": [],
        "index": index,
        "kills": application.kills,
        "target_defeated": application.target_defeated,
        "raw_damage": damage_contract["raw_damage"],
        "applied_damage": damage_contract["applied_damage"],
        "overkill_damage": damage_contract["overkill_damage"],
        "target_hp_before": damage_contract["hp_before"],
        "target_hp_after": damage_contract["hp_after"],
        "target_strength_before": damage_contract["strength_before"],
        "target_strength_after": damage_contract["strength_after"],
        "reflect_damage": application.reflect_damage,
        "reflect_effect": getattr(application, "reflect_effect", ""),
        "reflect_applied_damage": reflect_applied_damage,
        "reflect_overkill_damage": reflect_overkill_damage,
        "reflect_kills": application.reflect_kills,
        "reflect_defeated": application.reflect_defeated,
        "counter_damage": application.counter_damage,
        "counter_effect": getattr(application, "counter_effect", ""),
        "counter_applied_damage": counter_applied_damage,
        "counter_overkill_damage": counter_overkill_damage,
        "counter_kills": application.counter_kills,
        "counter_defeated": application.counter_defeated,
        "actor_defeated": application.actor_defeated,
        "actor_guest_id": actor.guest_id,
        "actor_owner_entry_id": actor.owner_entry_id,
        "actor_combatant_slot": actor.combatant_slot,
        "target_guest_id": target.guest_id,
        "target_owner_entry_id": target.owner_entry_id,
        "target_combatant_slot": target.combatant_slot,
        "target_template_key": target.template_key,
        "target_is_boss": target.is_boss,
        "actor_state": actor_state,
        "target_state": target_state,
        "passive_events_before": passive_events_before,
        "passive_events_after": passive_events_after,
        "current_target_bonus": fallback_to_selected_target,
        "attack_type": "ranged" if ranged_attack else "melee",
    }
    if application.counter_status_inflicted:
        extra_entry["counter_status_inflicted"] = list(application.counter_status_inflicted)
    return extra_entry


def _perform_single_attack(
    actor: "Combatant",
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    round_priority: int = 0,
    *,
    troop_attack_strength: int | None = None,
    troop_damage_multiplier: float = 1.0,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    selection: _SelectedAttackTargets | None = None,
    attack_phase: Literal["burst", "normal"] | None = None,
    finalize_action: bool = True,
    run_actor_attack_passives: bool = True,
    qn_action: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    执行一次攻击（可能包含多目标技能）。

    返回值：
    - 返回一条主战报 `AttackLogEntry`（字典），附加目标放在 `additional_targets`；
    - 若行动时无可攻击目标，则返回 None，但仍会标记 `has_acted_this_round` / `last_round_acted`。

    随机性兼容性：
    - 本函数严格维护 RNG 的消耗顺序，以确保历史 seed 的战斗回放一致。
    """

    extra_target_effects = [] if attack_phase == "burst" else consume_pending_extra_target_true_damage(actor)
    # 铁骑的开战先攻只进行普攻，普通回合才判定铁骑冲阵。
    cavalry_preemptive = actor.kind == "troop" and actor.template_key == "bloodthirsty_cavalry" and round_priority < 0
    selection = selection or select_attack_targets(
        actor,
        attacker_team,
        defender_team,
        rng,
        (
            (lambda _actor, _rng: [])
            if cavalry_preemptive or attack_phase == "normal"
            else (
                lambda _actor, _rng: _trigger_attack_skills_with_context(
                    _actor,
                    _rng,
                    round_priority=round_priority,
                    battle_engine_version=battle_engine_version,
                    attacker_team=attacker_team,
                    defender_team=defender_team,
                )
            )
        ),
        battle_engine_version=battle_engine_version,
    )
    if selection is None:
        return cast(dict[str, Any] | None, _finalize_attack_round(actor, [], finalize_action=finalize_action))

    opposing_team = defender_team if actor.side == "attacker" else attacker_team
    selected_target_ids: set[int] = set()
    current_target_bonus_effects: list[dict[str, Any]] = []
    merged_extra_effect_ids: set[int] = set()
    if extra_target_effects:
        selected_target_ids = {id(target) for target in selection.engaged_targets}
        has_unselected_alive_target = any(
            int(getattr(target, "hp", 0) or 0) > 0
            and id(target) not in selected_target_ids
            and not is_unit_untargetable(
                target,
                ally_team=opposing_team,
                battle_engine_version=battle_engine_version,
            )
            for target in opposing_team
        )
        if not has_unselected_alive_target:
            current_target_bonus_effects = extra_target_effects

    action_logs: list[AttackLogEntry] = []
    actor_defeated = False
    actor_team = attacker_team if actor.side == "attacker" else defender_team
    if qn_action is None:
        qn_action = {}
    segment_events: list[dict[str, Any]] = []
    qiannv.begin_segment(actor, actor_team, selection.skills, qn_action, segment_events)
    for idx, original_target in enumerate(selection.engaged_targets):
        # 群攻较早的一段可能已令替人挡刀的燕赤霞阵亡。
        if original_target.hp <= 0 and qn_action.get("guards"):
            continue
        passive_events_before: list[dict[str, Any]] = segment_events if idx == 0 else []
        current_target = qiannv.redirect_target(original_target, opposing_team, rng, qn_action)
        if current_target is not original_target:
            passive_events_before.append(qiannv.guard_event(current_target, original_target))
            selection.engaged_targets[idx] = current_target
        if run_actor_attack_passives:
            run_passives_for_timing(
                "attack_before",
                actor=actor,
                target=current_target,
                attacker_team=attacker_team,
                defender_team=defender_team,
                round_no=actor.current_round,
                event_sink=passive_events_before,
                rng=rng,
            )
        dodge_chance = calculate_dodge_chance(current_target)
        if rng.random() < dodge_chance:
            dodge_entry: AttackLogEntry = {
                "actor": actor.name,
                "target": current_target.name,
                "damage": 0,
                "is_dodge": True,
                "is_crit": False,
                "side": actor.side,
                "skills": [skill["name"] for skill in selection.skills],
                "agility": int(get_effective_agility(actor, battle_engine_version=battle_engine_version)),
                "kind": actor.kind,
                "priority": actor.priority,
                "status_inflicted": [],
                "index": idx,
                "kills": 0,
                "target_defeated": False,
                "raw_damage": 0,
                "applied_damage": 0,
                "overkill_damage": 0,
                "target_hp_before": max(0, int(current_target.hp)),
                "target_hp_after": max(0, int(current_target.hp)),
                "target_strength_before": max(0, int(current_target.troop_strength)),
                "target_strength_after": max(0, int(current_target.troop_strength)),
                "actor_guest_id": actor.guest_id,
                "actor_template_key": actor.template_key,
                "actor_owner_entry_id": actor.owner_entry_id,
                "actor_combatant_slot": actor.combatant_slot,
                "target_guest_id": current_target.guest_id,
                "target_owner_entry_id": current_target.owner_entry_id,
                "target_combatant_slot": current_target.combatant_slot,
                "target_template_key": current_target.template_key,
                "target_is_boss": current_target.is_boss,
                "actor_state": snapshot_unit_state(actor),
                "target_state": snapshot_unit_state(current_target),
            }
            if passive_events_before:
                dodge_entry["passive_events_before"] = passive_events_before
            if attack_phase:
                dodge_entry["attack_phase"] = attack_phase
            action_logs.append(dodge_entry)
            continue

        if selection.skills:
            xing_event = build_xing_daorong_conditional_event(
                actor,
                current_target,
                selection.skills,
                battle_engine_version=battle_engine_version,
            )
            if xing_event is not None:
                passive_events_before.append(xing_event)

        damage_calc = calculate_attack_damage(
            actor,
            current_target,
            selection.skills,
            rng,
            round_priority=round_priority,
            troop_attack_strength=troop_attack_strength,
            troop_damage_multiplier=troop_damage_multiplier,
            enable_ranged_damage_reduction=battle_engine_version in GROUPED_ATTACK_ENGINE_VERSIONS,
            enable_siege_damage_bonus=battle_engine_version in GROUPED_ATTACK_ENGINE_VERSIONS,
            battle_engine_version=battle_engine_version,
            damage_component="burst" if attack_phase == "burst" else "combined",
            direct_multiplier=qiannv.direct_multiplier(qn_action, selection.skills, current_target),
        )

        damage_to_apply: int | float = damage_calc.damage
        if idx == 0 and current_target_bonus_effects:
            for effect in current_target_bonus_effects:
                bonus_damage = calculate_passive_true_damage(
                    actor,
                    current_target,
                    value=float(effect.get("value") or 0),
                    troop_value_multiplier=float(effect.get("troop_value_multiplier") or 1.0),
                )
                if bonus_damage <= 0:
                    continue
                damage_to_apply += bonus_damage
                merged_extra_effect_ids.add(id(effect))
                passive_events_before.append(
                    {
                        "type": "passive",
                        "side": actor.side,
                        "unit": actor.name,
                        "effect": str(effect.get("log_name") or "被动技能"),
                        "message": "本次攻击追加真实伤害",
                        "unit_state": snapshot_unit_state(actor),
                    }
                )

        ranged_attack = is_ranged_attack(actor, round_priority)
        escort_events: list[dict[str, Any]] = []
        escort_protector: Combatant | None = None
        escort_shared = 0
        if attack_phase == "burst" and damage_to_apply <= 0:
            applied = apply_damage_results(
                actor,
                current_target,
                0,
                rng,
                trigger_reactions=False,
                actor_team=actor_team,
                target_team=opposing_team,
                battle_engine_version=battle_engine_version,
            )
        else:
            damage_to_apply, escort_events, escort_protector, escort_shared = resolve_pavilion_escort_damage_share(
                current_target,
                damage_to_apply,
                target_team=opposing_team,
                damage_source=actor,
                battle_engine_version=battle_engine_version,
            )
            applied = apply_damage_results(
                actor,
                current_target,
                damage_to_apply,
                rng,
                ranged_attack=ranged_attack and battle_engine_version in GROUPED_ATTACK_ENGINE_VERSIONS,
                actor_team=actor_team,
                target_team=opposing_team,
                battle_engine_version=battle_engine_version,
            )
        damage_contract = _read_damage_contract(applied, current_target)
        reflect_applied_damage, reflect_overkill_damage = _read_secondary_damage(applied, "reflect")
        counter_applied_damage, counter_overkill_damage = _read_secondary_damage(applied, "counter")
        qiannv.tree_drain(actor, damage_contract["applied_damage"], escort_events)
        actor_state = snapshot_unit_state(actor)
        target_state = snapshot_unit_state(current_target)
        actor_defeated = actor_defeated or applied.actor_defeated
        passive_events_after: list[dict[str, Any]] = list(escort_events)
        if current_target is not original_target:
            qiannv.gain_sword_qi(current_target, damage_contract["applied_damage"], passive_events_after)
        passive_events_after.extend(
            record_pavilion_escort_after_hit(
                current_target,
                protector=escort_protector,
                shared_applied_damage=escort_shared,
                battle_engine_version=battle_engine_version,
            )
        )
        passive_events_after.extend(getattr(applied, "reaction_passive_events", ()))
        if attack_phase != "burst" or damage_to_apply > 0:
            run_passives_for_timing(
                "hit_taken",
                actor=current_target,
                target=actor,
                attacker_team=attacker_team,
                defender_team=defender_team,
                round_no=actor.current_round,
                event_sink=passive_events_after,
                rng=rng,
            )

        attack_type: AttackType = "ranged" if ranged_attack else "melee"
        entry: AttackLogEntry = {
            "actor": actor.name,
            "target": current_target.name,
            "damage": applied.display_damage,
            "is_crit": damage_calc.is_crit,
            "is_dodge": False,
            "side": actor.side,
            "skills": [skill["name"] for skill in selection.skills],
            "agility": int(get_effective_agility(actor, battle_engine_version=battle_engine_version)),
            "kind": actor.kind,
            "priority": actor.priority,
            "status_inflicted": [],
            "index": idx,
            "kills": applied.kills,
            "target_defeated": applied.target_defeated,
            "raw_damage": damage_contract["raw_damage"],
            "applied_damage": damage_contract["applied_damage"],
            "overkill_damage": damage_contract["overkill_damage"],
            "target_hp_before": damage_contract["hp_before"],
            "target_hp_after": damage_contract["hp_after"],
            "target_strength_before": damage_contract["strength_before"],
            "target_strength_after": damage_contract["strength_after"],
            "is_double_strike": damage_calc.is_double_strike,
            "reflect_damage": applied.reflect_damage,
            "reflect_effect": getattr(applied, "reflect_effect", ""),
            "reflect_applied_damage": reflect_applied_damage,
            "reflect_overkill_damage": reflect_overkill_damage,
            "reflect_kills": applied.reflect_kills,
            "reflect_defeated": applied.reflect_defeated,
            "counter_damage": applied.counter_damage,
            "counter_effect": getattr(applied, "counter_effect", ""),
            "counter_applied_damage": counter_applied_damage,
            "counter_overkill_damage": counter_overkill_damage,
            "counter_kills": applied.counter_kills,
            "counter_defeated": applied.counter_defeated,
            "attack_type": attack_type,
            "actor_defeated": actor_defeated,
            "actor_guest_id": actor.guest_id,
            "actor_template_key": actor.template_key,
            "actor_owner_entry_id": actor.owner_entry_id,
            "actor_combatant_slot": actor.combatant_slot,
            "target_guest_id": current_target.guest_id,
            "target_owner_entry_id": current_target.owner_entry_id,
            "target_combatant_slot": current_target.combatant_slot,
            "target_template_key": current_target.template_key,
            "target_is_boss": current_target.is_boss,
            "actor_state": actor_state,
            "target_state": target_state,
        }
        if applied.counter_status_inflicted:
            entry["counter_status_inflicted"] = list(applied.counter_status_inflicted)
        if passive_events_before:
            entry["passive_events_before"] = passive_events_before
        if attack_phase:
            entry["attack_phase"] = attack_phase

        entry["status_inflicted"] = process_status_effects(
            actor,
            current_target,
            selection.skills,
            rng,
            phase="inflict",
            battle_engine_version=battle_engine_version,
        )
        if run_actor_attack_passives:
            run_passives_for_timing(
                "attack_after",
                actor=actor,
                target=current_target,
                attacker_team=attacker_team,
                defender_team=defender_team,
                round_no=actor.current_round,
                event_sink=passive_events_after,
                rng=rng,
                battle_engine_version=battle_engine_version,
            )
        passive_events_after.extend(
            check_diaochan_biyue_alone_invalidation(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        if passive_events_after:
            entry["passive_events_after"] = passive_events_after
        action_logs.append(entry)

        if actor_defeated:
            break

    if action_logs:
        # 多目标 AOE 同步结算后再触发「梁祝·化蝶」，避免同发双杀时因目标顺序抢跑回血救活。
        butterfly_events = check_liangzhu_butterfly_triggers(
            attacker_team,
            defender_team,
            battle_engine_version=battle_engine_version,
        )
        if butterfly_events:
            action_logs[-1].setdefault("passive_events_after", []).extend(butterfly_events)

    if extra_target_effects:
        remaining_extra_target_effects = [
            effect for effect in extra_target_effects if id(effect) not in merged_extra_effect_ids
        ]
        if not actor_defeated and int(getattr(actor, "hp", 0) or 0) > 0 and remaining_extra_target_effects:
            additional_target_ids: set[int] = set()
            for effect in remaining_extra_target_effects:
                candidates = [
                    target
                    for target in opposing_team
                    if int(getattr(target, "hp", 0) or 0) > 0
                    and id(target) not in selected_target_ids
                    and id(target) not in additional_target_ids
                    and not is_unit_untargetable(
                        target,
                        ally_team=opposing_team,
                        battle_engine_version=battle_engine_version,
                    )
                ]
                fallback_to_selected_target = not candidates
                if not candidates:
                    candidates = [
                        target
                        for target in selection.engaged_targets
                        if int(getattr(target, "hp", 0) or 0) > 0
                        and id(target) not in additional_target_ids
                        and not is_unit_untargetable(
                            target,
                            ally_team=opposing_team,
                            battle_engine_version=battle_engine_version,
                        )
                    ]
                    if not candidates:
                        break
                    extra_target = candidates[0]
                else:
                    extra_target = rng.choice(candidates)
                additional_target_ids.add(id(extra_target))
                extra_entry = _apply_extra_target_true_damage(
                    actor,
                    extra_target,
                    effect,
                    attacker_team=attacker_team,
                    defender_team=defender_team,
                    rng=rng,
                    round_priority=round_priority,
                    battle_engine_version=battle_engine_version,
                    index=len(action_logs),
                    fallback_to_selected_target=fallback_to_selected_target,
                    run_actor_attack_passives=run_actor_attack_passives,
                )
                action_logs.append(extra_entry)
                if extra_entry["actor_defeated"]:
                    actor_defeated = True
                    break

    return cast(dict[str, Any] | None, _finalize_attack_round(actor, action_logs, finalize_action=finalize_action))


def _perform_guest_attack(
    actor: "Combatant",
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    *,
    round_priority: int,
    battle_engine_version: str,
) -> dict[str, Any] | None:
    """技能增量与独立选敌普攻分段结算，行动及攻击类被动仍只触发一次。"""
    selection = select_attack_targets(
        actor,
        attacker_team,
        defender_team,
        rng,
        lambda _actor, _rng: _trigger_attack_skills_with_context(
            _actor,
            _rng,
            round_priority=round_priority,
            battle_engine_version=battle_engine_version,
            attacker_team=attacker_team,
            defender_team=defender_team,
        ),
        battle_engine_version=battle_engine_version,
    )
    if selection is None:
        _mark_action_complete(actor)
        return None
    consistent_action = battle_engine_version in GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS
    support_enabled = battle_engine_version in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    support_skill = (
        next((skill for skill in selection.skills if is_support_active_skill(skill)), None) if support_enabled else None
    )
    hybrid_support_skill = (
        next((skill for skill in selection.skills if is_hybrid_support_active_skill(skill)), None)
        if support_enabled and support_skill is None
        else None
    )

    if not selection.skills and not consistent_action:
        return _perform_single_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority,
            battle_engine_version=battle_engine_version,
            selection=selection,
            attack_phase="normal",
        )

    before_events: list[dict[str, Any]] = []
    from ..skills import consume_pending_genie_wish_event

    genie_wish_event = consume_pending_genie_wish_event(actor)
    if genie_wish_event is not None:
        before_events.append(genie_wish_event)
    inline_support_events: list[dict[str, Any]] = []
    active_selection = selection
    is_burst_phase = bool(selection.skills)
    if support_skill is not None:
        support_events = execute_support_active_skill(
            actor,
            support_skill,
            attacker_team=attacker_team,
            defender_team=defender_team,
            battle_engine_version=battle_engine_version,
        )
        inline_support_events.extend(support_events)
        # 辅助主动技能不执行敌方技能爆发段，重新按最新受击权重选敌执行普攻。
        normal_after_support = select_attack_targets(
            actor,
            attacker_team,
            defender_team,
            rng,
            lambda _actor, _rng: [],
            battle_engine_version=battle_engine_version,
        )
        if normal_after_support is None:
            _mark_action_complete(actor)
            return None
        active_selection = normal_after_support
        is_burst_phase = False

    qn_action: dict[str, Any] = {}
    opposing_team = defender_team if actor.side == "attacker" else attacker_team
    # 先结算燕赤霞替身护卫重定向，确保混合辅助技能（如开山裂甲破甲、弱点标记）施加在实际承伤目标身上。
    resolved_primary_target = qiannv.redirect_target(active_selection.engaged_targets[0], opposing_team, rng, qn_action)
    if support_skill is None and hybrid_support_skill is not None:
        inline_support_events.extend(
            execute_support_active_skill(
                actor,
                hybrid_support_skill,
                attacker_team=attacker_team,
                defender_team=defender_team,
                battle_engine_version=battle_engine_version,
                primary_target=resolved_primary_target,
            )
        )

    run_passives_for_timing(
        "attack_before",
        actor=actor,
        target=resolved_primary_target,
        attacker_team=attacker_team,
        defender_team=defender_team,
        round_no=actor.current_round,
        event_sink=before_events,
        rng=rng,
    )
    if is_burst_phase and support_enabled:
        before_events.extend(
            consume_butterfly_stacks_for_skill(
                actor,
                battle_engine_version=battle_engine_version,
            )
        )
    try:
        primary = _perform_single_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority,
            battle_engine_version=battle_engine_version,
            selection=active_selection,
            qn_action=qn_action,
            attack_phase="burst" if is_burst_phase else "normal",
            finalize_action=False,
            run_actor_attack_passives=False,
        )
    finally:
        clear_butterfly_skill_burst(actor)
    if primary is None:
        _mark_action_complete(actor)
        return None
    if is_burst_phase and support_enabled:
        for active_skill in active_selection.skills:
            if str(active_skill.get("kind", "active")) == "active":
                mark_active_skill_cooldown(actor, active_skill, battle_engine_version=battle_engine_version)
    if inline_support_events:
        primary["support_active_events_before"] = inline_support_events + list(
            primary.get("support_active_events_before") or []
        )
    if before_events:
        primary["passive_events_before"] = before_events + list(primary.get("passive_events_before") or [])

    last_segment = primary
    last_target = active_selection.engaged_targets[0]
    if is_burst_phase and actor.hp > 0 and not primary.get("actor_defeated") and alive(opposing_team):
        # 重新读取技能结算后的存活名单，不继承技能专属选敌条件，也不重复判定技能。
        normal_selection = select_attack_targets(
            actor,
            attacker_team,
            defender_team,
            rng,
            lambda _actor, _rng: [],
            battle_engine_version=battle_engine_version,
        )
        if normal_selection is not None:
            normal = _perform_single_attack(
                actor,
                attacker_team,
                defender_team,
                rng,
                round_priority,
                battle_engine_version=battle_engine_version,
                selection=normal_selection,
                qn_action=qn_action,
                attack_phase="normal",
                finalize_action=False,
                run_actor_attack_passives=False,
            )
            if normal is not None:
                primary["additional_attacks"] = [normal]
                last_segment = normal
                last_target = normal_selection.engaged_targets[0]

    _maybe_append_ceyin_detonation(
        primary,
        actor,
        attacker_team=attacker_team,
        defender_team=defender_team,
        rng=rng,
        round_priority=round_priority,
        battle_engine_version=battle_engine_version,
    )

    after_events: list[dict[str, Any]] = []
    if not consistent_action or actor.hp > 0:
        run_passives_for_timing(
            "attack_after",
            actor=actor,
            target=last_target,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=actor.current_round,
            event_sink=after_events,
            rng=rng,
            battle_engine_version=battle_engine_version,
        )
    if after_events:
        last_hit = (last_segment.get("additional_targets") or [last_segment])[-1]
        last_hit.setdefault("passive_events_after", []).extend(after_events)
    primary["actor_state"] = snapshot_unit_state(actor)
    primary["actor_defeated"] = bool(
        primary.get("actor_defeated") or last_segment.get("actor_defeated") or actor.hp <= 0
    )
    _mark_action_complete(actor)
    return primary


def _maybe_append_ceyin_detonation(
    primary: dict[str, Any] | None,
    actor: "Combatant",
    *,
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    round_priority: int,
    battle_engine_version: str,
) -> None:
    """门客或护院完成一次行动后，若命中携带己方【策印】的目标，至多引爆 1 层。"""
    if primary is None or battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return
    if actor.kind == "troop":
        if battle_engine_version not in CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS:
            return
    elif actor.kind != "guest":
        return
    opposing_team = defender_team if actor.side == "attacker" else attacker_team
    if not has_active_ceyin_mark_on_team(opposing_team, source_side=actor.side):
        return
    hit_targets = collect_hit_targets_from_attack_event(primary, opposing_team)
    detonation = try_trigger_ceyin_detonation(
        actor,
        hit_targets,
        rng,
        attacker_team=attacker_team,
        defender_team=defender_team,
        round_priority=round_priority,
        battle_engine_version=battle_engine_version,
    )
    if detonation is not None:
        primary.setdefault("additional_attacks", []).append(detonation)


def _perform_attack(
    actor: "Combatant",
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    round_priority: int = 0,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> dict[str, Any] | None:
    """执行一次行动；达到人数门槛的护院依次完成分队攻击。"""

    if actor.kind == "guest" and battle_engine_version in GUEST_BURST_ENGINE_VERSIONS:
        return _perform_guest_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority=round_priority,
            battle_engine_version=battle_engine_version,
        )

    if (
        battle_engine_version not in GROUPED_ATTACK_ENGINE_VERSIONS
        or actor.kind != "troop"
        or actor.troop_strength < TROOP_EXTRA_ATTACK_INTERVAL
    ):
        primary = _perform_single_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority,
            battle_engine_version=battle_engine_version,
        )
        _maybe_append_ceyin_detonation(
            primary,
            actor,
            attacker_team=attacker_team,
            defender_team=defender_team,
            rng=rng,
            round_priority=round_priority,
            battle_engine_version=battle_engine_version,
        )
        return primary

    strength_at_action_start = actor.troop_strength
    attack_count = 1 + strength_at_action_start // TROOP_EXTRA_ATTACK_INTERVAL
    group_size, remainder = divmod(strength_at_action_start, attack_count)
    attacks: list[dict[str, Any]] = []
    qn_action: dict[str, Any] = {}

    for index in range(attack_count):
        if actor.hp <= 0 or actor.troop_strength <= 0:
            break
        # 反伤或反击造成的减员不能让后续分队使用已阵亡的护院。
        current_group_size = min(group_size + int(index < remainder), actor.troop_strength)
        attack = _perform_single_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority,
            troop_attack_strength=current_group_size,
            qn_action=qn_action,
            troop_damage_multiplier=(
                TROOP_GROUP_DAMAGE_MULTIPLIER
                if actor.troop_strength >= TROOP_EXTRA_ATTACK_INTERVAL
                and battle_engine_version in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS
                else 1.0
            ),
            battle_engine_version=battle_engine_version,
        )
        if attack is None:
            break
        attacks.append(attack)

    if not attacks:
        return None
    primary = attacks[0]
    primary["additional_attacks"] = attacks[1:]
    primary["actor_state"] = attacks[-1]["actor_state"]
    primary["actor_defeated"] = any(attack.get("actor_defeated", False) for attack in attacks)
    _maybe_append_ceyin_detonation(
        primary,
        actor,
        attacker_team=attacker_team,
        defender_team=defender_team,
        rng=rng,
        round_priority=round_priority,
        battle_engine_version=battle_engine_version,
    )
    return primary


def perform_attack(
    actor: "Combatant",
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    round_priority: int = 0,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> dict[str, Any] | None:
    """完成全部攻击后结算枪王反击，旧版本仍按原有逐次命中规则处理。"""
    if battle_engine_version not in DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS:
        with action_counter_attempts(actor):
            return _perform_attack(
                actor,
                attacker_team,
                defender_team,
                rng,
                round_priority,
                battle_engine_version=battle_engine_version,
            )

    with action_counter_attempts(actor), defer_qiang_wang_counters(actor) as pending:
        event = _perform_attack(
            actor,
            attacker_team,
            defender_team,
            rng,
            round_priority,
            battle_engine_version=battle_engine_version,
        )
    if event is None:
        return None

    actor_team = attacker_team if actor.side == "attacker" else defender_team
    for source, application in resolve_deferred_qiang_wang_counters(
        actor,
        pending,
        rng,
        actor_team=actor_team,
        battle_engine_version=battle_engine_version,
    ):
        # 独立事件放在技能、普攻及追加命中之后，不能借用最终其他目标的反击字段。
        counter: AttackLogEntry = {
            "actor": source.name,
            "target": actor.name,
            "damage": application.raw_damage,
            "is_crit": False,
            "is_dodge": False,
            "side": source.side,
            "skills": [],
            "agility": int(get_effective_agility(source, battle_engine_version=battle_engine_version)),
            "kind": source.kind,
            "priority": source.priority,
            "status_inflicted": [],
            "index": len(event.get("additional_attacks") or []) + 1,
            "kills": application.kills,
            "target_defeated": application.defeated,
            "raw_damage": application.raw_damage,
            "applied_damage": application.applied_damage,
            "overkill_damage": application.overkill_damage,
            "target_hp_before": application.hp_before,
            "target_hp_after": application.hp_after,
            "target_strength_before": application.strength_before,
            "target_strength_after": application.strength_after,
            "actor_guest_id": source.guest_id,
            "actor_owner_entry_id": source.owner_entry_id,
            "actor_combatant_slot": source.combatant_slot,
            "actor_template_key": source.template_key,
            "target_guest_id": actor.guest_id,
            "target_owner_entry_id": actor.owner_entry_id,
            "target_combatant_slot": actor.combatant_slot,
            "target_template_key": actor.template_key,
            "target_is_boss": actor.is_boss,
            "actor_state": snapshot_unit_state(source),
            "target_state": snapshot_unit_state(actor),
            "reaction_type": "counter",
        }
        counter_passive_events: list[dict[str, Any]] = list(application.reaction_passive_events)
        counter_passive_events.extend(
            check_diaochan_biyue_alone_invalidation(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        counter_passive_events.extend(
            check_liangzhu_butterfly_triggers(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        if counter_passive_events:
            counter["passive_events_after"] = counter_passive_events
        event.setdefault("additional_attacks", []).append(counter)
    event["actor_state"] = snapshot_unit_state(actor)
    event["actor_defeated"] = bool(event.get("actor_defeated") or actor.hp <= 0)
    return event
