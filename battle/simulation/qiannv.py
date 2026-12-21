"""兰若寺战斗效果。每次行动共享一次血量快照与每位受护者的挡刀判定。"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

from ..utils.status_effects import CONTROL_STATUS_EFFECTS
from .report_state import snapshot_unit_state

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant

NING = "orig_ning_caichen"
NIE = "orig_nie_xiaoqian"
YAN = "orig_yan_chixia"
_FAMILY = {NING: "qn_haoran", NIE: "qn_bailing", YAN: "qn_qiankun"}


def _has(unit: Combatant, key: str) -> bool:
    return any(skill.get("key") == key for skill in (getattr(unit, "skills", None) or ()))


def _is(unit: Combatant, key: str) -> bool:
    return unit.template_key == key or (
        (unit.template_key or "").startswith("guest_rarity_conversion_") and _has(unit, _FAMILY[key])
    )


def _event(unit: Combatant, effect: str, message: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "passive",
        "side": unit.side,
        "unit": unit.name,
        "target_name": unit.name,
        "unit_state": snapshot_unit_state(unit),
        "source_guest_id": unit.guest_id,
        "effect": effect,
        "message": message,
        "detail_message": message,
        **fields,
    }


def haoran_bond(actor: Combatant, allies: list[Combatant]) -> bool:
    """按当前队友生命判断，不缓存到下一次行动。"""
    return _is(actor, NING) and any(unit.hp > 0 and _is(unit, NIE) for unit in allies)


def protect_black_mountain(team: list[Combatant], *, priority_rounds: int = 0) -> list[dict[str, Any]]:
    if not any(unit.hp > 0 and _has(unit, "qn_judge") for unit in team):
        return []
    until_round = 2 + max(0, int(priority_rounds))
    events = []
    for unit in team:
        if _has(unit, "qn_black_elite"):
            unit.battle_state["qn_judge"] = until_round
            events.append(
                _event(unit, "喜堂护印", f"迎亲判官护阵，{unit.name}所受伤害降低15%（持续至前两个主力回合结束）")
            )
    return events


def black_mountain_targets(actor: Combatant) -> int:
    """跨过两条血线时仅触发迎亲煞，避免在同次行动重复激活。"""
    if actor.template_key != "task_qn_black" or actor.hp * 2 >= actor.max_hp:
        return 1
    state = actor.battle_state
    low = actor.hp * 10 < actor.max_hp * 3
    if _has(actor, "qn_black_elite") and not state.get("qn_wedding_used"):
        state["qn_wedding_used"] = True
        state["qn_low_used"] = low
        state["qn_strike"] = "迎亲煞"
        return 3
    if low and not state.get("qn_low_used") and (_has(actor, "qn_black") or _has(actor, "qn_black_elite")):
        state["qn_low_used"] = True
        state["qn_strike"] = "黑山怒"
        return 2
    return 1


def begin_segment(
    actor: Combatant,
    allies: list[Combatant],
    skills: list[dict[str, Any]],
    action: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    if "tiandi" not in action and actor.skills and _has(actor, "qn_tiandi"):
        action["tiandi"] = min(0.24, 0.30 * (1 - actor.hp / max(1, actor.max_hp)))
    if strike := actor.battle_state.pop("qn_strike", None):
        strike_message = "凶煞骤起，本次至多攻击三名敌人" if strike == "迎亲煞" else "怨气激荡，本次至多攻击两名敌人"
        events.append(_event(actor, strike, strike_message))
    if not skills:
        return
    key = skills[0].get("key")
    if key == "qn_haoran" and haoran_bond(actor, allies):
        # 只替换本段公式，保留技能名称、触发率和任务计数，避免污染共享技能。
        formula = (skills[0].get("passive_config") or {}).get("xiaoqian_formula")
        if formula:
            skills[0] = dict(skills[0], damage_formula=formula)
            events.append(
                _event(actor, "浩然正气", "聂小倩在阵（常驻运势+50，上限300），引动合璧术法", skill_label="技能联动")
            )
    elif key == "qn_qiankun":
        stacks = actor.battle_state.pop("qn_sword_qi", 0)
        if stacks:
            action["sword_bonus"] = stacks * 0.10
            events.append(
                _event(actor, "乾坤借法", f"消耗{stacks}层剑气，本次技能伤害提高{stacks * 10}%", skill_label="技能联动")
            )
    elif key in ("qn_bailing", "qn_green"):
        if key == "qn_green":
            chance = 0.15
        else:
            chance = 0.35 if any(unit.hp > 0 and _is(unit, NING) for unit in allies) else 0.25
        # 只修改本次行动的技能副本，概率仍走引擎的智力抗性及先手修正。
        skills[0] = dict(skills[0], status_effect="bound", status_probability=chance, status_duration=1)


def direct_multiplier(action: dict[str, Any], skills: list[dict[str, Any]], target: Combatant) -> float:
    bonus = action.get("tiandi", 0.0)
    if skills and skills[0].get("key") == "qn_qiankun":
        bonus += action.get("sword_bonus", 0.0)
        if any(
            payload.get("active") or payload.get("pending")
            for status, payload in target.status_effects.items()
            if status in CONTROL_STATUS_EFFECTS
        ):
            bonus += 0.25 if "tiandi" in action else 0.15
    return 1.0 + bonus


def redirect_target(
    target: Combatant,
    team: list[Combatant],
    rng: random.Random,
    action: dict[str, Any],
) -> Combatant:
    """先换受击者再结算命中、伤害与控制。同次出手每位受护者只掷一次。"""
    if target.hp <= 0 or not (_is(target, NING) or _is(target, NIE)):
        return target
    rolls = action.setdefault("guards", {})
    if id(target) not in rolls:
        yan = next((unit for unit in team if unit.hp > 0 and _is(unit, YAN) and _has(unit, "qn_tiandi")), None)
        rolls[id(target)] = yan if yan and rng.random() < 0.5 else None
    protector = rolls[id(target)]
    return protector if protector and protector.hp > 0 else target


def guard_event(protector: Combatant, target: Combatant) -> dict[str, Any]:
    """战报只说明改换目标，伤害、击杀和血条变化统一由常规攻击事件负责。"""
    return _event(
        protector,
        "天地无极",
        f"挺身代{target.name}迎击，承受本次攻势",
        original_target_guest_id=target.guest_id,
        original_target=target.name,
        original_target_template_key=target.template_key,
        original_target_owner_entry_id=target.owner_entry_id,
    )


def gain_sword_qi(protector: Combatant, damage: int, events: list[dict[str, Any]]) -> None:
    """挡刀实际扣血后叠层，从下一次命中开始减伤。"""
    if damage <= 0 or protector.hp <= 0 or not _has(protector, "qn_qiankun"):
        return
    stacks = protector.battle_state.get("qn_sword_qi", 0)
    if stacks >= 3:
        return
    stacks += 1
    protector.battle_state["qn_sword_qi"] = stacks
    events.append(_event(protector, "剑气护体", f"积累剑气（当前 {stacks}/3 层），减伤{stacks * 5}%"))


def tree_drain(actor: Combatant, damage: int, events: list[dict[str, Any]]) -> None:
    if actor.template_key != "task_qn_tree" or not 0 < actor.hp < actor.max_hp:
        return
    if _has(actor, "qn_tree_elite"):
        heal = min(damage * 18 // 100, actor.max_hp * 6 // 100)
        effect = "万木噬魂"
    elif _has(actor, "qn_tree"):
        heal = damage * 12 // 100
        effect = "千藤摄魄"
    else:
        return
    heal = min(heal, actor.max_hp - actor.hp)
    if heal > 0:
        actor.hp += heal
        events.append(_event(actor, effect, "摄魄汲血", healed=heal))
