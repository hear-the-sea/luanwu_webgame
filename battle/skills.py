from __future__ import annotations

import random
from typing import Any, Dict, List

from core.game_data.equipment_value import skill_trigger_chance
from guests.constants import GENIE_THREE_WISHES_SKILL_KEY

from .random_context import CURRENT_BATTLE_ENGINE_VERSION, SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
from .simulation.report_state import snapshot_unit_state
from .support_effects import (
    WU_GANG_SKILL_KEY,
    get_effective_luck,
    is_active_skill_eligible,
    is_unit_immune_to_debuffs,
    unit_forbids_active_skills,
)
from .utils.battle_calculator import calculate_skill_bonus
from .utils.status_effects import CONTROL_STATUS_EFFECTS, apply_status_effect, get_status_label, is_unit_silenced

GENIE_THREE_WISHES_MAX_USES = 3
_GENIE_THREE_WISHES_USED_KEY = "_genie_three_wishes_used"
_GENIE_THREE_WISHES_EVENT_KEY = "_pending_genie_three_wishes_event"
_SILENCED_EVENT_KEY = "_pending_silenced_event"


def consume_pending_silenced_event(actor: Any) -> dict[str, Any] | None:
    """弹出本次出手因「气急败坏」（沉默）强制普攻产生的战报事件（如有）。"""
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return None
    event = state.pop(_SILENCED_EVENT_KEY, None)
    return event if isinstance(event, dict) else None


def consume_pending_genie_wish_event(actor: Any) -> dict[str, Any] | None:
    """弹出本次出手由「三愿奇术」产生的战报被动事件（如有）。"""
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return None
    event = state.pop(_GENIE_THREE_WISHES_EVENT_KEY, None)
    return event if isinstance(event, dict) else None


def _ensure_attacker_battle_state(attacker: Any) -> dict[str, Any]:
    state = getattr(attacker, "battle_state", None)
    if isinstance(state, dict):
        return state
    state = {}
    try:
        setattr(attacker, "battle_state", state)
    except Exception:
        return state
    return state


def trigger_skills(
    attacker,
    rng: random.Random,
    *,
    round_priority: int = 0,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    attacker_team=None,
    defender_team=None,
) -> List[Dict]:
    """
    Roll and select skills for the given attacker.

    Ensures at most one active skill fires per turn while passives accumulate.

    触发率公式：chance = 0.95 * (luck * 660) / (300 * (luck + 360))，上限95%，下限5%
    - 主动技能默认按运势触发，可通过 trigger_chance 覆盖
    - 被动技能始终生效
    - 运势50（蓝武裸装）：25.5% 触发率
    - 运势100：45.4% 触发率
    - 运势120（蓝文裸装）：52.3% 触发率
    - 运势145：60.0% 触发率
    - 运势165（橙文裸装）：65.7% 触发率
    - 运势300及以上：达到95%上限

    设计理念：
    - 前期堆运势收益更明显，后期边际收益平缓递减
    - 武将依赖普攻和兵力优势，穿运势装可明显改善主动技能手感
    - 文官仍凭借高基础运势与前期高斜率保持明显触发率领先
    """
    triggered: List[Dict] = []
    eligible_actives: List[Dict] = []
    has_three_wishes = False

    # 运势决定默认触发率；主动技能可通过 trigger_chance 单独覆盖
    forbid_active = unit_forbids_active_skills(attacker, battle_engine_version=battle_engine_version)
    silenced_blocked_eligible = False
    is_wu_gang = any(str(s.get("key") or "").strip() == WU_GANG_SKILL_KEY for s in attacker.skills)
    silenced_active = (
        forbid_active
        and not is_wu_gang
        and is_unit_silenced(attacker)
        and battle_engine_version in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    )
    allies = attacker_team if getattr(attacker, "side", "") == "attacker" else defender_team
    luck = get_effective_luck(attacker, allies=allies)
    chance = skill_trigger_chance(luck)

    for skill in attacker.skills:
        if not _is_active_skill(skill):
            if str(skill.get("key") or "").strip() == GENIE_THREE_WISHES_SKILL_KEY:
                has_three_wishes = True
            triggered.append(skill)
            continue
        if forbid_active:
            if (
                silenced_active
                and not silenced_blocked_eligible
                and is_active_skill_eligible(
                    attacker,
                    skill,
                    round_priority=round_priority,
                    battle_engine_version=battle_engine_version,
                    attacker_team=attacker_team,
                    defender_team=defender_team,
                )
            ):
                silenced_blocked_eligible = True
            continue
        if not is_active_skill_eligible(
            attacker,
            skill,
            round_priority=round_priority,
            battle_engine_version=battle_engine_version,
            attacker_team=attacker_team,
            defender_team=defender_team,
        ):
            continue
        eligible_actives.append(skill)

    if silenced_blocked_eligible:
        state = _ensure_attacker_battle_state(attacker)
        actor_name = str(getattr(attacker, "name", "") or "目标")
        state[_SILENCED_EVENT_KEY] = {
            "type": "passive",
            "side": getattr(attacker, "side", ""),
            "unit": actor_name,
            "effect": "气急败坏",
            "message": "被屁屁草裙舞气晕了头，忘了施展绝学，只得抡起普攻！",
            "unit_state": snapshot_unit_state(attacker),
        }
    elif isinstance(getattr(attacker, "battle_state", None), dict):
        attacker.battle_state.pop(_SILENCED_EVENT_KEY, None)

    if has_three_wishes and eligible_actives and battle_engine_version in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        state = _ensure_attacker_battle_state(attacker)
        used = int(state.get(_GENIE_THREE_WISHES_USED_KEY, 0) or 0)
        if used < GENIE_THREE_WISHES_MAX_USES:
            chosen = eligible_actives[0] if len(eligible_actives) == 1 else rng.choice(eligible_actives)
            triggered.append(chosen)
            next_used = used + 1
            state[_GENIE_THREE_WISHES_USED_KEY] = next_used
            actor_name = str(getattr(attacker, "name", "") or "施术者")
            wish_suffix = "（三愿已尽，后续恢复按运势判定）" if next_used == GENIE_THREE_WISHES_MAX_USES else ""
            state[_GENIE_THREE_WISHES_EVENT_KEY] = {
                "type": "passive",
                "side": getattr(attacker, "side", ""),
                "unit": actor_name,
                "effect": "三愿奇术",
                "message": f"兑现第{next_used}愿，必定发动主动技能{wish_suffix}",
                "unit_state": snapshot_unit_state(attacker),
            }
            return triggered

    triggered_active: List[Dict] = []
    for skill in eligible_actives:
        skill_chance = float(skill.get("trigger_chance", chance))
        skill_chance = max(0.0, min(1.0, skill_chance))
        if rng.random() > skill_chance:
            continue
        triggered_active.append(skill)
    if triggered_active:
        triggered.append(rng.choice(triggered_active))
    return triggered


def skill_damage_bonus(skills: List[Dict], attacker, target) -> float:
    return sum((calculate_skill_bonus(skill, attacker, target) for skill in skills), 0.0)


def apply_skill_statuses(
    skills: List[Dict], target, rng: random.Random, *, status_chance_multiplier: float = 1.0
) -> List[str]:
    """
    对目标施加技能状态效果（如眩晕）。

    小兵单位对控制类状态有特殊处理：
    - 眩晕等控制效果 → 转换为"虚弱"（伤害降低30%）
    - 原因：小兵代表一群士兵，被震慑后士气下降但不会完全停止行动
    """
    is_troop = getattr(target, "kind", "") == "troop"
    chance_mult = max(0.0, float(status_chance_multiplier))
    if is_unit_immune_to_debuffs(target):
        return []

    inflicted: List[str] = []
    for skill in skills:
        status_effect = skill.get("status_effect")
        chance = float(skill.get("status_probability") or 0.0)
        duration = int(skill.get("status_duration") or 0)
        if not status_effect or chance <= 0 or duration <= 0:
            continue
        if status_effect == "bound" and ("bound" in target.status_effects or target.battle_state.get("qn_free")):
            continue
        if rng.random() <= min(1.0, chance * chance_mult):
            already_acted = getattr(target, "has_acted_this_round", False)

            # 小兵单位：控制效果及沉默统一转换为削弱（虚弱）效果
            if is_troop and (status_effect in CONTROL_STATUS_EFFECTS or status_effect == "silenced"):
                apply_status_effect(target, "weakened", duration, defer=already_acted)
                inflicted.append(get_status_label("weakened"))
            else:
                apply_status_effect(target, status_effect, duration, defer=already_acted)
                inflicted.append(get_status_label(status_effect))
    return inflicted


def _is_active_skill(skill: Dict) -> bool:
    kind = skill.get("kind", "active")
    return str(kind) == "active"
