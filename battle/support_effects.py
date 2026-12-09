"""辅助类主动技能（策印合击、奇正相生）战斗运行时逻辑。

设计要点：
- 全量挂在战斗引擎版本 v15（``SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS``）下，
  确保 v14 及更早历史战报的回放与随机数序列完全不变。
- 无模块级全局可变状态，所有战斗态均存放于参战单位的 ``battle_state``，
  保持多场并发战斗线程安全。
"""

from __future__ import annotations

from itertools import chain
from typing import TYPE_CHECKING, Any, Iterable

from .active_config import HYBRID_SUPPORT_ACTIVE_EFFECTS, PURE_SUPPORT_ACTIVE_EFFECTS, VALID_ACTIVE_SUPPORT_EFFECTS
from .modifier_lifecycle import refresh_modifier_projections
from .random_context import CURRENT_BATTLE_ENGINE_VERSION, SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
from .simulation.report_state import snapshot_unit_state
from .simulation.utils import alive

if TYPE_CHECKING:
    from .combatants_pkg.core import Combatant

# ============ 状态存储键 ============

_ACTIVE_SKILL_READY_ROUND_KEY = "_active_skill_ready_round"
_CEYIN_MARK_KEY = "_ceyin_mark"
_QIZHENG_QI_KEY = "_qizheng_qi"
_QIZHENG_ZHENG_KEY = "_qizheng_zheng"
_QIZHENG_HEAL_ROUND_KEY = "_qizheng_heal_round"
_ZHINV_BROCADE_DR_KEY = "_zhinv_brocade_dr"
_NIULANG_BOND_DMG_KEY = "_niulang_bond_dmg"
_CEYIN_WEIGHT_SOURCE_KEY = "ceyin_mark"

NIULANG_TEMPLATE_KEY = "orig_niulang"
ZHINV_TEMPLATE_KEY = "orig_zhinv"

DEFAULT_NIULANG_BOND_ALLY_DMG_BONUS = 0.12
DEFAULT_NIULANG_BOND_ALLY_DURATION_ACTIONS = 1

DEFAULT_ZHINV_DURATION_ROUNDS = 2
DEFAULT_ZHINV_DR_MULT = 0.90
DEFAULT_ZHINV_BOND_DR_MULT = 0.85
DEFAULT_ZHINV_HEAL_BASE = 200.0
DEFAULT_ZHINV_HEAL_INT_MULT = 2.2
DEFAULT_ZHINV_HEAL_HP_CAP = 0.05
DEFAULT_ZHINV_BOND_HEAL_MULT = 1.6
DEFAULT_ZHINV_BOND_HEAL_HP_CAP = 0.08

# ============ 默认数值常量 ============

LUCK_HARD_CAP = 300.0
GLOBAL_NON_BOSS_INCOMING_DR_FLOOR = 0.45

DEFAULT_CEYIN_WEIGHT_MULT = 10.0
DEFAULT_CEYIN_DURATION_ROUNDS = 2
DEFAULT_CEYIN_MAX_CHARGES = 4
DEFAULT_CEYIN_HEAVY_DR_THRESHOLD = 0.70

DEFAULT_QIZHENG_DURATION_ACTIONS = 2
DEFAULT_QIZHENG_QI_LUCK_BASE = 20.0
DEFAULT_QIZHENG_QI_LUCK_INT_SCALE = 0.05
DEFAULT_QIZHENG_QI_LUCK_CAP = 50.0
DEFAULT_QIZHENG_QI_DMG_BASE = 0.08
DEFAULT_QIZHENG_QI_DMG_INT_DIV = 6000.0
DEFAULT_QIZHENG_QI_DMG_CAP = 0.18
DEFAULT_QIZHENG_ZHENG_DR_MULT = 0.80
DEFAULT_QIZHENG_ZHENG_HEAL_BASE = 1200.0
DEFAULT_QIZHENG_ZHENG_HEAL_INT_MULT = 10.0
DEFAULT_QIZHENG_ZHENG_HEAL_HP_CAP = 0.16


def _state_payload(unit: Any) -> dict[str, Any]:
    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        return state
    state = {}
    setattr(unit, "battle_state", state)
    return state


def _modifier_payload(unit: Any) -> dict[str, Any]:
    modifiers = getattr(unit, "battle_modifiers", None)
    if isinstance(modifiers, dict):
        return modifiers
    modifiers = {}
    setattr(unit, "battle_modifiers", modifiers)
    return modifiers


def _resolve_active_option(skill: dict[str, Any], key: str, default: Any = None) -> Any:
    if key in skill:
        return skill.get(key)
    passive_config = skill.get("passive_config")
    if isinstance(passive_config, dict):
        active = passive_config.get("active")
        if isinstance(active, dict) and key in active:
            return active.get(key)
    return default


def get_support_effect_type(skill: dict[str, Any]) -> str:
    raw = _resolve_active_option(skill, "support_effect", "")
    effect = str(raw or "").strip()
    return effect if effect in VALID_ACTIVE_SUPPORT_EFFECTS else ""


def is_support_active_skill(skill: dict[str, Any]) -> bool:
    return (
        str(skill.get("kind", "active")) == "active" and get_support_effect_type(skill) in PURE_SUPPORT_ACTIVE_EFFECTS
    )


def is_hybrid_support_active_skill(skill: dict[str, Any]) -> bool:
    return (
        str(skill.get("kind", "active")) == "active" and get_support_effect_type(skill) in HYBRID_SUPPORT_ACTIVE_EFFECTS
    )


def is_active_skill_eligible(
    actor: Any,
    skill: dict[str, Any],
    *,
    round_priority: int = 0,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    attacker_team: list["Combatant"] | None = None,
    defender_team: list["Combatant"] | None = None,
) -> bool:
    """判断主动技能在当前回合阶段、冷却状态与战场目标条件下是否可参与触发判定。"""

    support_effect = get_support_effect_type(skill)
    if support_effect and battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return False

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return True

    if bool(_resolve_active_option(skill, "normal_round_only", False)) and round_priority < 0:
        return False

    if support_effect and attacker_team is not None and defender_team is not None:
        actor_side = getattr(actor, "side", "attacker")
        ally_team = attacker_team if actor_side == "attacker" else defender_team
        opposing_team = defender_team if actor_side == "attacker" else attacker_team
        if support_effect == "ceyin_heji":
            if not any(unit.kind == "guest" for unit in alive(opposing_team)):
                return False
        elif support_effect == "qizheng_xiangsheng":
            if not any(unit.kind == "guest" and unit is not actor for unit in alive(ally_team)):
                return False

    cooldown_rounds = int(_resolve_active_option(skill, "cooldown_rounds", 0) or 0)
    if cooldown_rounds > 0:
        skill_key = str(skill.get("key") or "").strip()
        state = getattr(actor, "battle_state", None)
        if skill_key and isinstance(state, dict):
            ready_map = state.get(_ACTIVE_SKILL_READY_ROUND_KEY)
            if isinstance(ready_map, dict):
                ready_round = int(ready_map.get(skill_key, 0) or 0)
                if int(getattr(actor, "current_round", 0) or 0) < ready_round:
                    return False

    return True


def mark_active_skill_cooldown(actor: Any, skill: dict[str, Any]) -> None:
    cooldown_rounds = int(_resolve_active_option(skill, "cooldown_rounds", 0) or 0)
    if cooldown_rounds <= 0:
        return
    skill_key = str(skill.get("key") or "").strip()
    if not skill_key:
        return
    state = _state_payload(actor)
    ready_map = state.get(_ACTIVE_SKILL_READY_ROUND_KEY)
    if not isinstance(ready_map, dict):
        ready_map = {}
        state[_ACTIVE_SKILL_READY_ROUND_KEY] = ready_map
    current_round = int(getattr(actor, "current_round", 0) or 0)
    # 冷却 N 回合：第 R 回合释放，跳过 R+1..R+N，第 R+N+1 回合再次就绪。
    ready_map[skill_key] = current_round + cooldown_rounds + 1


def get_effective_luck(unit: Any) -> float:
    """获取包含【出奇】临时运势加成后的有效运势（上限 300）。"""

    raw_luck = getattr(unit, "luck", None)
    base_luck = max(1.0, float(50.0 if raw_luck is None else raw_luck))
    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        qi = state.get(_QIZHENG_QI_KEY)
        if isinstance(qi, dict) and int(qi.get("active", 0) or 0) > 0:
            luck_bonus = float(qi.get("luck_bonus", 0.0) or 0.0)
            if luck_bonus > 0:
                return min(LUCK_HARD_CAP, base_luck + luck_bonus)
    return base_luck


def _combined_support_dr_multiplier(unit: Any) -> float:
    state = getattr(unit, "battle_state", None)
    if not isinstance(state, dict):
        return 1.0
    combined = 1.0
    zheng = state.get(_QIZHENG_ZHENG_KEY)
    if isinstance(zheng, dict) and (int(zheng.get("active", 0) or 0) > 0 or int(zheng.get("pending", 0) or 0) > 0):
        dr_mult = float(zheng.get("dr_mult", 1.0) or 1.0)
        if 0.0 < dr_mult < 1.0:
            combined *= dr_mult
    brocade = state.get(_ZHINV_BROCADE_DR_KEY)
    if isinstance(brocade, dict) and int(brocade.get("rounds_left", 0) or 0) > 0:
        dr_mult = float(brocade.get("dr_mult", 1.0) or 1.0)
        if 0.0 < dr_mult < 1.0:
            combined *= dr_mult
    return combined


def apply_support_outgoing_damage(actor: Any, target: Any, damage: float) -> float:
    """应用【出奇】与【鹊桥同心】的增伤乘区（对护院减半）。"""

    if damage <= 0:
        return 0.0
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return damage
    total_bonus = 0.0
    for key in (_QIZHENG_QI_KEY, _NIULANG_BOND_DMG_KEY):
        payload = state.get(key)
        if isinstance(payload, dict) and int(payload.get("active", 0) or 0) > 0:
            bonus = float(payload.get("dmg_bonus", 0.0) or 0.0)
            if bonus > 0:
                total_bonus += bonus
    if total_bonus <= 0:
        return damage
    if getattr(target, "kind", "") == "troop":
        total_bonus *= 0.5
    return damage * (1.0 + total_bonus)


def apply_support_incoming_damage(
    target: Any,
    damage: float,
    *,
    existing_incoming_multiplier: float = 1.0,
) -> float:
    """应用【守正】与【云锦护佑】的减伤乘区，并对非首领门客维持全局承伤底线 0.45（永不反向增伤）。"""

    if damage <= 0:
        return 0.0
    dr_mult = _combined_support_dr_multiplier(target)
    if dr_mult <= 0 or dr_mult >= 1.0:
        return damage
    if getattr(target, "kind", "") == "guest" and not getattr(target, "is_boss", False):
        base_incoming = max(0.0, float(existing_incoming_multiplier))
        if base_incoming <= GLOBAL_NON_BOSS_INCOMING_DR_FLOOR:
            return damage
        effective_total = max(GLOBAL_NON_BOSS_INCOMING_DR_FLOOR, base_incoming * dr_mult)
        return damage * (effective_total / base_incoming)
    return damage * dr_mult


def _sync_ceyin_target_weight(unit: Any) -> None:
    state = getattr(unit, "battle_state", None)
    mark = state.get(_CEYIN_MARK_KEY) if isinstance(state, dict) else None
    if not isinstance(mark, dict) or int(mark.get("rounds_left", 0) or 0) <= 0:
        modifiers = getattr(unit, "battle_modifiers", None)
        if isinstance(modifiers, dict):
            sources = modifiers.get("target_weight_multiplier_sources")
            if isinstance(sources, dict) and _CEYIN_WEIGHT_SOURCE_KEY in sources:
                sources.pop(_CEYIN_WEIGHT_SOURCE_KEY, None)
                refresh_modifier_projections(modifiers)
        return

    modifiers = _modifier_payload(unit)
    sources = modifiers.get("target_weight_multiplier_sources")
    if not isinstance(sources, dict):
        sources = {}
        modifiers["target_weight_multiplier_sources"] = sources
    sources[_CEYIN_WEIGHT_SOURCE_KEY] = float(mark.get("weight_mult", DEFAULT_CEYIN_WEIGHT_MULT))
    refresh_modifier_projections(modifiers)


def advance_support_effects_for_round(
    attacker_team: Iterable[Any],
    defender_team: Iterable[Any],
    round_no: int,
    *,
    promote_pending: bool = True,
) -> None:
    """回合初推进【策印】回合倒计时与【出奇/守正】延迟生效晋升。"""

    for unit in chain(attacker_team, defender_team):
        state = getattr(unit, "battle_state", None)
        if not isinstance(state, dict):
            continue

        mark = state.get(_CEYIN_MARK_KEY)
        if isinstance(mark, dict):
            applied_round = int(mark.get("applied_round", 0) or 0)
            if round_no > applied_round:
                mark["rounds_left"] = max(0, int(mark.get("rounds_left", 0) or 0) - 1)
            if int(mark.get("rounds_left", 0) or 0) <= 0:
                state.pop(_CEYIN_MARK_KEY, None)
        _sync_ceyin_target_weight(unit)

        brocade = state.get(_ZHINV_BROCADE_DR_KEY)
        if isinstance(brocade, dict):
            applied_round = int(brocade.get("applied_round", 0) or 0)
            if round_no > applied_round:
                brocade["rounds_left"] = max(0, int(brocade.get("rounds_left", 0) or 0) - 1)
            if int(brocade.get("rounds_left", 0) or 0) <= 0:
                state.pop(_ZHINV_BROCADE_DR_KEY, None)

        for key in (_QIZHENG_QI_KEY, _QIZHENG_ZHENG_KEY, _NIULANG_BOND_DMG_KEY):
            payload = state.get(key)
            if not isinstance(payload, dict):
                continue
            active = max(0, int(payload.get("active", 0) or 0))
            pending = max(0, int(payload.get("pending", 0) or 0))
            if promote_pending and pending > 0:
                active = max(active, pending)
                pending = 0
            if active <= 0 and pending <= 0:
                state.pop(key, None)
            else:
                payload["active"] = active
                payload["pending"] = pending


def capture_active_support_effects(actor: Any) -> dict[str, int]:
    """记录行动开始时已经生效的【出奇/守正/鹊桥同心】状态，供行动结束后精确扣减一次。"""

    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return {}
    captured: dict[str, int] = {}
    for key in (_QIZHENG_QI_KEY, _QIZHENG_ZHENG_KEY, _NIULANG_BOND_DMG_KEY):
        payload = state.get(key)
        if isinstance(payload, dict):
            active = max(0, int(payload.get("active", 0) or 0))
            if active > 0:
                captured[key] = active
    return captured


def consume_active_support_effects(actor: Any, active_at_start: dict[str, int]) -> None:
    """行动结束后消耗行动开始时已生效的【出奇/守正】次数。"""

    if not active_at_start:
        return
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        active_at_start.clear()
        return
    for key in list(active_at_start):
        payload = state.get(key)
        if not isinstance(payload, dict):
            continue
        active = max(0, int(payload.get("active", 0) or 0) - 1)
        pending = max(0, int(payload.get("pending", 0) or 0))
        if active <= 0 and pending <= 0:
            state.pop(key, None)
        else:
            payload["active"] = active
            payload["pending"] = pending
    active_at_start.clear()


def _unit_incoming_multiplier(unit: Any) -> float:
    modifiers = getattr(unit, "battle_modifiers", None)
    if isinstance(modifiers, dict):
        sources = modifiers.get("incoming_damage_multiplier_sources")
        if isinstance(sources, dict) and sources:
            total = 1.0
            for val in sources.values():
                total *= 1.0 if val is None else float(val)
        else:
            raw = modifiers.get("incoming_damage_multiplier", 1.0)
            total = 1.0 if raw is None else float(raw)
    else:
        total = 1.0

    dr_mult = _combined_support_dr_multiplier(unit)
    if 0.0 < dr_mult < 1.0:
        if getattr(unit, "kind", "") == "guest" and not getattr(unit, "is_boss", False):
            if total > GLOBAL_NON_BOSS_INCOMING_DR_FLOOR:
                total = max(GLOBAL_NON_BOSS_INCOMING_DR_FLOOR, total * dr_mult)
        else:
            total *= dr_mult
    return total


def _select_ceyin_target(
    opposing_team: list["Combatant"],
    *,
    heavy_dr_threshold: float,
) -> "Combatant | None":
    guests = [unit for unit in alive(opposing_team) if unit.kind == "guest"]
    if not guests:
        return None
    vulnerable = [unit for unit in guests if _unit_incoming_multiplier(unit) >= heavy_dr_threshold]
    pool = vulnerable if vulnerable else guests
    return max(
        pool,
        key=lambda unit: (
            float(unit.attack),
            float(unit.agility),
            int(unit.max_hp),
            -int(unit.combatant_slot or 0),
        ),
    )


def _apply_ceyin_heji(
    actor: "Combatant",
    opposing_team: list["Combatant"],
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    params = _resolve_active_option(skill, "support_params", {}) or {}
    weight_mult = float(params.get("weight_mult", DEFAULT_CEYIN_WEIGHT_MULT))
    duration_rounds = int(params.get("duration_rounds", DEFAULT_CEYIN_DURATION_ROUNDS))
    max_charges = int(params.get("max_charges", DEFAULT_CEYIN_MAX_CHARGES))
    heavy_dr_threshold = float(params.get("heavy_dr_threshold", DEFAULT_CEYIN_HEAVY_DR_THRESHOLD))

    target = _select_ceyin_target(opposing_team, heavy_dr_threshold=heavy_dr_threshold)
    if target is None:
        return []

    caster_int = float(getattr(actor, "intellect_attr", 0) or 0)
    damage_formula = dict(skill.get("damage_formula") or {})
    target_state = _state_payload(target)
    existing = target_state.get(_CEYIN_MARK_KEY)

    is_refresh = (
        isinstance(existing, dict)
        and int(existing.get("rounds_left", 0) or 0) > 0
        and existing.get("source_side") == actor.side
    )
    if is_refresh:
        assert isinstance(existing, dict)
        if caster_int >= float(existing.get("source_intellect", 0.0) or 0.0):
            existing.update(
                {
                    "source_intellect": caster_int,
                    "source_name": actor.name,
                    "source_side": actor.side,
                    "source_guest_id": actor.guest_id,
                    "source_owner_entry_id": actor.owner_entry_id,
                    "source_slot": actor.combatant_slot,
                    "weight_mult": weight_mult,
                    "rounds_left": duration_rounds,
                    "applied_round": actor.current_round,
                    "charges": max_charges,
                    "damage_formula": damage_formula,
                    "skill_name": str(skill.get("name") or "策印合击"),
                }
            )
        else:
            # 留强补层：低智军师不覆盖高智军师的印记威力，仅刷新回合与补满层数。
            existing["rounds_left"] = max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
            existing["applied_round"] = actor.current_round
            existing["charges"] = max(int(existing.get("charges", 0) or 0), max_charges)
            existing["weight_mult"] = max(float(existing.get("weight_mult", 1.0) or 1.0), weight_mult)
    else:
        target_state[_CEYIN_MARK_KEY] = {
            "source_intellect": caster_int,
            "source_name": actor.name,
            "source_side": actor.side,
            "source_guest_id": actor.guest_id,
            "source_owner_entry_id": actor.owner_entry_id,
            "source_slot": actor.combatant_slot,
            "weight_mult": weight_mult,
            "rounds_left": duration_rounds,
            "applied_round": actor.current_round,
            "charges": max_charges,
            "damage_formula": damage_formula,
            "skill_name": str(skill.get("name") or "策印合击"),
        }

    _sync_ceyin_target_weight(target)
    mark_active_skill_cooldown(actor, skill)
    ceyin_detail = (
        f"刷新策印（集火 {duration_rounds} 回合，补满 {max_charges} 层）"
        if is_refresh
        else f"施加策印（集火 {duration_rounds} 回合，上限 {max_charges} 层）"
    )
    ceyin_message = (
        f"刷新 {target.name} 的策印（集火 {duration_rounds} 回合，补满 {max_charges} 层）"
        if is_refresh
        else f"标记 {target.name}（集火 {duration_rounds} 回合，上限 {max_charges} 层）"
    )
    return [
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": actor.side,
            "unit": actor.name,
            "target_name": target.name,
            "effect": str(skill.get("name") or "策印合击"),
            "detail_message": ceyin_detail,
            "message": ceyin_message,
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "target_guest_id": target.guest_id,
            "unit_state": snapshot_unit_state(actor),
        }
    ]


def _has_active_or_pending(unit: Any, state_key: str) -> bool:
    state = getattr(unit, "battle_state", None)
    if not isinstance(state, dict):
        return False
    payload = state.get(state_key)
    if not isinstance(payload, dict):
        return False
    return int(payload.get("active", 0) or 0) > 0 or int(payload.get("pending", 0) or 0) > 0


def _apply_qizheng_xiangsheng(
    actor: "Combatant",
    ally_team: list["Combatant"],
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    living_guests = [unit for unit in alive(ally_team) if unit.kind == "guest"]
    others = [unit for unit in living_guests if unit is not actor]
    if not others:
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    duration = int(params.get("duration_actions", DEFAULT_QIZHENG_DURATION_ACTIONS))
    qi_luck_base = float(params.get("qi_luck_base", DEFAULT_QIZHENG_QI_LUCK_BASE))
    qi_luck_int_scale = float(params.get("qi_luck_int_scale", DEFAULT_QIZHENG_QI_LUCK_INT_SCALE))
    qi_luck_cap = float(params.get("qi_luck_cap", DEFAULT_QIZHENG_QI_LUCK_CAP))
    qi_dmg_base = float(params.get("qi_dmg_base", DEFAULT_QIZHENG_QI_DMG_BASE))
    qi_dmg_int_div = float(params.get("qi_dmg_int_div", DEFAULT_QIZHENG_QI_DMG_INT_DIV))
    qi_dmg_cap = float(params.get("qi_dmg_cap", DEFAULT_QIZHENG_QI_DMG_CAP))
    zheng_dr_mult = float(params.get("zheng_dr_mult", DEFAULT_QIZHENG_ZHENG_DR_MULT))
    zheng_heal_base = float(params.get("zheng_heal_base", DEFAULT_QIZHENG_ZHENG_HEAL_BASE))
    zheng_heal_int_mult = float(params.get("zheng_heal_int_mult", DEFAULT_QIZHENG_ZHENG_HEAL_INT_MULT))
    zheng_heal_hp_cap = float(params.get("zheng_heal_hp_cap", DEFAULT_QIZHENG_ZHENG_HEAL_HP_CAP))

    caster_int = float(getattr(actor, "intellect_attr", 0) or 0)
    events: list[dict[str, Any]] = []

    # 1. 【出奇】：己方除自身外武力/智力最高门客，全队唯一存在 1 个。
    qi_target = max(
        others,
        key=lambda unit: (
            max(int(unit.force_attr), int(unit.intellect_attr)),
            float(unit.agility),
            int(unit.max_hp),
            -int(unit.combatant_slot or 0),
        ),
    )
    luck_bonus = min(qi_luck_cap, qi_luck_base + caster_int * qi_luck_int_scale)
    dmg_bonus = min(qi_dmg_cap, qi_dmg_base + (caster_int / qi_dmg_int_div if qi_dmg_int_div > 0 else 0.0))

    for unit in ally_team:
        if unit is not qi_target and isinstance(getattr(unit, "battle_state", None), dict):
            unit.battle_state.pop(_QIZHENG_QI_KEY, None)

    qi_defer = bool(getattr(qi_target, "has_acted_this_round", False))
    qi_state = _state_payload(qi_target)
    existing_qi = qi_state.get(_QIZHENG_QI_KEY)
    if isinstance(existing_qi, dict):
        existing_qi["luck_bonus"] = max(float(existing_qi.get("luck_bonus", 0.0) or 0.0), luck_bonus)
        existing_qi["dmg_bonus"] = max(float(existing_qi.get("dmg_bonus", 0.0) or 0.0), dmg_bonus)
        if qi_defer:
            existing_qi["pending"] = max(int(existing_qi.get("pending", 0) or 0), duration)
        else:
            existing_qi["active"] = max(int(existing_qi.get("active", 0) or 0), duration)
    else:
        qi_state[_QIZHENG_QI_KEY] = {
            "luck_bonus": luck_bonus,
            "dmg_bonus": dmg_bonus,
            "active": 0 if qi_defer else duration,
            "pending": duration if qi_defer else 0,
        }

    qi_detail = f"运势+{int(luck_bonus)}，伤害+{int(round(dmg_bonus * 100))}%（持续 {duration} 次行动）"
    events.append(
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": actor.side,
            "unit": qi_target.name,
            "effect": "奇正相生·出奇",
            "detail_message": qi_detail,
            "message": f"由 {actor.name} 施展：{qi_detail}",
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "unit_state": snapshot_unit_state(qi_target),
        }
    )

    # 2. 【守正】：己方存活门客中生命比例最低者，全队唯一存在 1 个；已在守正态不再触发回血。
    def _zheng_sort_key(unit: "Combatant") -> tuple[float, float, float, int]:
        modifiers = getattr(unit, "battle_modifiers", None)
        raw_weight = modifiers.get("target_weight_multiplier", 1.0) if isinstance(modifiers, dict) else 1.0
        target_weight = 1.0 if raw_weight is None else float(raw_weight)
        return (
            unit.hp / max(1, unit.max_hp),
            -target_weight,
            -float(unit.defense),
            int(unit.combatant_slot or 0),
        )

    zheng_target = min(living_guests, key=_zheng_sort_key)
    already_in_zheng = _has_active_or_pending(zheng_target, _QIZHENG_ZHENG_KEY)
    healed_this_round = False
    for unit in ally_team:
        unit_state = getattr(unit, "battle_state", None)
        if isinstance(unit_state, dict):
            raw_heal_round = unit_state.get(_QIZHENG_HEAL_ROUND_KEY)
            if raw_heal_round is not None and int(raw_heal_round) == int(actor.current_round):
                healed_this_round = True
                break

    for unit in ally_team:
        if unit is not zheng_target and isinstance(getattr(unit, "battle_state", None), dict):
            unit.battle_state.pop(_QIZHENG_ZHENG_KEY, None)

    zheng_defer = bool(getattr(zheng_target, "has_acted_this_round", False)) or (zheng_target is actor)
    zheng_state = _state_payload(zheng_target)
    existing_zheng = zheng_state.get(_QIZHENG_ZHENG_KEY)
    if isinstance(existing_zheng, dict):
        existing_zheng["dr_mult"] = min(float(existing_zheng.get("dr_mult", 1.0) or 1.0), zheng_dr_mult)
        if zheng_defer:
            existing_zheng["pending"] = max(int(existing_zheng.get("pending", 0) or 0), duration)
        else:
            existing_zheng["active"] = max(int(existing_zheng.get("active", 0) or 0), duration)
    else:
        zheng_state[_QIZHENG_ZHENG_KEY] = {
            "dr_mult": zheng_dr_mult,
            "active": 0 if zheng_defer else duration,
            "pending": duration if zheng_defer else 0,
        }

    healed = 0
    if not already_in_zheng and not healed_this_round and 0 < zheng_target.hp < zheng_target.max_hp:
        raw_heal = min(
            zheng_heal_base + caster_int * zheng_heal_int_mult,
            zheng_target.max_hp * zheng_heal_hp_cap,
        )
        healed = min(max(1, int(raw_heal)), zheng_target.max_hp - zheng_target.hp)
        zheng_target.hp += healed
        _state_payload(actor)[_QIZHENG_HEAL_ROUND_KEY] = int(actor.current_round)

    dr_pct = int(round((1.0 - zheng_dr_mult) * 100))
    if already_in_zheng:
        zheng_detail = f"刷新减伤{dr_pct}%（已在守正态，不重复回血）"
    elif healed == 0 and healed_this_round and 0 < zheng_target.hp < zheng_target.max_hp:
        zheng_detail = f"所受伤害-{dr_pct}%（本回合已触发守正回血）"
    else:
        zheng_detail = f"所受伤害-{dr_pct}%（持续 {duration} 次行动）"

    zheng_event: dict[str, Any] = {
        "type": "passive",
        "skill_label": "主动技能",
        "side": actor.side,
        "unit": zheng_target.name,
        "effect": "奇正相生·守正",
        "detail_message": zheng_detail,
        "message": f"由 {actor.name} 施展：{zheng_detail}",
        "source_actor": actor.name,
        "source_guest_id": actor.guest_id,
        "unit_state": snapshot_unit_state(zheng_target),
    }
    if healed > 0:
        zheng_event["healed"] = healed
        zheng_event["effective_healed"] = healed
    events.append(zheng_event)

    mark_active_skill_cooldown(actor, skill)
    return events


def _unit_has_skill_key(unit: Any, skill_key: str) -> bool:
    for skill in getattr(unit, "skills", None) or ():
        if isinstance(skill, dict) and str(skill.get("key") or "") == skill_key:
            return True
    return False


def _is_niulang_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == NIULANG_TEMPLATE_KEY or _unit_has_skill_key(unit, "niulang_star_magpie")
    )


def _is_zhinv_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == ZHINV_TEMPLATE_KEY or _unit_has_skill_key(unit, "zhinv_cloud_brocade")
    )


def _apply_niulang_star_magpie(
    actor: "Combatant",
    ally_team: list["Combatant"],
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    """牛郎「星河唤鹊」伴生连携：若织女在队且存活，触发鹊影助势提升织女下一次行动伤害。"""

    living_zhinv = [unit for unit in alive(ally_team) if _is_zhinv_unit(unit)]
    if not living_zhinv:
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    ally_dmg_bonus = float(params.get("bond_ally_dmg_bonus", DEFAULT_NIULANG_BOND_ALLY_DMG_BONUS))
    ally_duration = int(params.get("bond_ally_duration_actions", DEFAULT_NIULANG_BOND_ALLY_DURATION_ACTIONS))

    events: list[dict[str, Any]] = []
    zhinv_target = min(
        living_zhinv,
        key=lambda u: (float(u.hp) / float(max(1, u.max_hp)), int(u.hp), int(u.combatant_slot or 0)),
    )
    if ally_dmg_bonus > 0 and ally_duration > 0:
        defer = bool(getattr(zhinv_target, "has_acted_this_round", False)) or (zhinv_target is actor)
        zhinv_state = _state_payload(zhinv_target)
        existing = zhinv_state.get(_NIULANG_BOND_DMG_KEY)
        if isinstance(existing, dict):
            existing["dmg_bonus"] = max(float(existing.get("dmg_bonus", 0.0) or 0.0), ally_dmg_bonus)
            if defer:
                existing["pending"] = max(int(existing.get("pending", 0) or 0), ally_duration)
            else:
                existing["active"] = max(int(existing.get("active", 0) or 0), ally_duration)
        else:
            zhinv_state[_NIULANG_BOND_DMG_KEY] = {
                "dmg_bonus": ally_dmg_bonus,
                "active": 0 if defer else ally_duration,
                "pending": ally_duration if defer else 0,
            }
        dmg_pct = int(round(ally_dmg_bonus * 100))
        detail = f"{actor.name}挥鞭唤群鹊，{zhinv_target.name}攻势渐猛，下一次行动伤害+{dmg_pct}%"
        events.append(
            {
                "type": "passive",
                "side": actor.side,
                "unit": zhinv_target.name,
                "target_name": zhinv_target.name,
                "effect": "鹊桥同心·鹊影助势",
                "skill_label": "主动技能",
                "source_actor": actor.name,
                "source_guest_id": actor.guest_id,
                "detail_message": detail,
                "message": f"由 {actor.name} 施展：{detail}",
                "unit_state": snapshot_unit_state(zhinv_target),
            }
        )

    return events


def _apply_zhinv_cloud_brocade(
    actor: "Combatant",
    ally_team: list["Combatant"],
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    """织女「云锦织霞」伴生护佑：为生命比例最低存活门客（含自身；牛郎在队且存活时优先牛郎且增强）挂2回合减伤并少量回血。"""

    living_guests = [unit for unit in alive(ally_team) if unit.kind == "guest"]
    if not living_guests:
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    duration_rounds = int(params.get("duration_rounds", DEFAULT_ZHINV_DURATION_ROUNDS))
    base_dr_mult = float(params.get("dr_mult", DEFAULT_ZHINV_DR_MULT))
    bond_dr_mult = float(params.get("bond_dr_mult", DEFAULT_ZHINV_BOND_DR_MULT))
    heal_base = float(params.get("heal_base", DEFAULT_ZHINV_HEAL_BASE))
    heal_int_mult = float(params.get("heal_int_mult", DEFAULT_ZHINV_HEAL_INT_MULT))
    heal_hp_cap = float(params.get("heal_hp_cap", DEFAULT_ZHINV_HEAL_HP_CAP))
    bond_heal_mult = float(params.get("bond_heal_mult", DEFAULT_ZHINV_BOND_HEAL_MULT))
    bond_heal_hp_cap = float(params.get("bond_heal_hp_cap", DEFAULT_ZHINV_BOND_HEAL_HP_CAP))

    living_niulang = [unit for unit in living_guests if _is_niulang_unit(unit)]

    def _lowest_hp_ratio_key(unit: "Combatant") -> tuple[float, float, float, int]:
        max_hp = max(1, int(unit.max_hp))
        return (float(unit.hp) / float(max_hp), float(unit.hp), -float(max_hp), int(unit.combatant_slot or 0))

    if living_niulang:
        bond_active = True
        target = min(living_niulang, key=_lowest_hp_ratio_key)
        effective_dr_mult = bond_dr_mult
        effective_heal_mult = bond_heal_mult
        effective_heal_cap = bond_heal_hp_cap
    else:
        bond_active = False
        target = min(living_guests, key=_lowest_hp_ratio_key)
        effective_dr_mult = base_dr_mult
        effective_heal_mult = 1.0
        effective_heal_cap = heal_hp_cap

    current_round = int(getattr(actor, "current_round", 0) or 0)
    target_state = _state_payload(target)
    existing = target_state.get(_ZHINV_BROCADE_DR_KEY)
    already_in_brocade = isinstance(existing, dict) and int(existing.get("rounds_left", 0) or 0) > 0
    if already_in_brocade and isinstance(existing, dict):
        existing["dr_mult"] = min(float(existing.get("dr_mult", 1.0) or 1.0), effective_dr_mult)
        existing["rounds_left"] = max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
        existing["applied_round"] = current_round
    else:
        target_state[_ZHINV_BROCADE_DR_KEY] = {
            "dr_mult": effective_dr_mult,
            "rounds_left": duration_rounds,
            "applied_round": current_round,
        }

    caster_int = float(getattr(actor, "intellect_attr", 0) or 0)
    healed = 0
    if 0 < target.hp < target.max_hp:
        raw_heal = min(
            (heal_base + caster_int * heal_int_mult) * effective_heal_mult,
            target.max_hp * effective_heal_cap,
        )
        if raw_heal > 0:
            healed = min(max(1, int(raw_heal)), target.max_hp - target.hp)
            target.hp += healed

    dr_pct = int(round((1.0 - effective_dr_mult) * 100))
    effect_label = "鹊桥同心·云锦护佑" if bond_active else "云锦护佑"
    if bond_active:
        if already_in_brocade:
            detail = f"{actor.name}在阵前相和，刷新{target.name}所受伤害-{dr_pct}%（持续 {duration_rounds} 回合）"
        else:
            detail = f"{actor.name}在阵前相和，{target.name}所受伤害-{dr_pct}%（持续 {duration_rounds} 回合）"
    else:
        if already_in_brocade:
            detail = f"刷新所受伤害-{dr_pct}%（持续 {duration_rounds} 回合）"
        else:
            detail = f"所受伤害-{dr_pct}%（持续 {duration_rounds} 回合）"
    event: dict[str, Any] = {
        "type": "passive",
        "side": actor.side,
        "unit": target.name,
        "target_name": target.name,
        "effect": effect_label,
        "skill_label": "主动技能",
        "source_actor": actor.name,
        "source_guest_id": actor.guest_id,
        "detail_message": detail,
        "message": f"由 {actor.name} 施展：{detail}",
        "unit_state": snapshot_unit_state(target),
    }
    if healed > 0:
        event["healed"] = healed
        event["effective_healed"] = healed
    return [event]


def execute_support_active_skill(
    actor: "Combatant",
    skill: dict[str, Any],
    *,
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
) -> list[dict[str, Any]]:
    effect_type = get_support_effect_type(skill)
    ally_team = attacker_team if actor.side == "attacker" else defender_team
    opposing_team = defender_team if actor.side == "attacker" else attacker_team

    if effect_type == "ceyin_heji":
        return _apply_ceyin_heji(actor, opposing_team, skill)
    if effect_type == "qizheng_xiangsheng":
        return _apply_qizheng_xiangsheng(actor, ally_team, skill)
    if effect_type == "niulang_star_magpie":
        return _apply_niulang_star_magpie(actor, ally_team, skill)
    if effect_type == "zhinv_cloud_brocade":
        return _apply_zhinv_cloud_brocade(actor, ally_team, skill)
    return []


def collect_hit_targets_from_attack_event(
    event: dict[str, Any],
    opposing_team: list["Combatant"],
) -> list["Combatant"]:
    """从一次行动的主/附加战报中按命中顺序提取不重复的受击对手列表。"""

    by_identity: dict[tuple[Any, Any, str], list["Combatant"]] = {}
    for unit in opposing_team:
        by_identity.setdefault((unit.guest_id, unit.combatant_slot, unit.name), []).append(unit)
    seen_ids: set[int] = set()
    hits: list["Combatant"] = []

    def _pick_unit(entry: dict[str, Any], candidates: list["Combatant"]) -> "Combatant | None":
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        hp_after = entry.get("target_hp_after")
        tpl_key = entry.get("target_template_key")
        for candidate in candidates:
            if id(candidate) in seen_ids:
                continue
            if hp_after is not None and candidate.hp != hp_after:
                continue
            if tpl_key is not None and candidate.template_key != tpl_key:
                continue
            return candidate
        for candidate in candidates:
            if id(candidate) not in seen_ids:
                return candidate
        return candidates[0]

    def walk(entry: dict[str, Any]) -> None:
        if entry.get("support_followup"):
            return
        if not entry.get("is_dodge") and entry.get("target"):
            key = (entry.get("target_guest_id"), entry.get("target_combatant_slot"), str(entry.get("target")))
            unit = _pick_unit(entry, by_identity.get(key) or [])
            if unit is not None and id(unit) not in seen_ids:
                seen_ids.add(id(unit))
                hits.append(unit)
        for nested_key in ("additional_targets", "additional_attacks"):
            for sub in entry.get(nested_key) or []:
                if isinstance(sub, dict):
                    walk(sub)

    walk(event)
    return hits
