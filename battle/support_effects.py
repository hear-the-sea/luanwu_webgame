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

from guests.constants import (
    EDWARD_ARMOR_BLUE_CAP_RATIO,
    EDWARD_ARMOR_BLUE_SKILL_KEY,
    EDWARD_ARMOR_PURPLE_CAP_RATIO,
    EDWARD_ARMOR_PURPLE_SKILL_KEY,
    SANTA_OVERLOADED_DELIVERY_SKILL_KEY,
)

from .active_config import HYBRID_SUPPORT_ACTIVE_EFFECTS, PURE_SUPPORT_ACTIVE_EFFECTS, VALID_ACTIVE_SUPPORT_EFFECTS
from .modifier_lifecycle import refresh_modifier_projections
from .random_context import (
    CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS,
    CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS,
    CURRENT_BATTLE_ENGINE_VERSION,
    SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS,
)
from .simulation.report_state import snapshot_unit_state
from .simulation.utils import alive
from .utils.status_effects import STATUS_DEFINITIONS, apply_status_effect, get_defense_multiplier, is_unit_silenced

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
_DIAOCHAN_BIYUE_USED_KEY = "_diaochan_biyue_used"
_DIAOCHAN_BIYUE_SHIELD_KEY = "_diaochan_biyue_shield"
_DIAOCHAN_BIYUE_AGILITY_KEY = "_diaochan_biyue_agility"
_DIAOCHAN_BIYUE_NEXT_DMG_KEY = "_diaochan_biyue_next_dmg"
_SANTA_DELIVERY_STACKS_KEY = "_santa_delivery_stacks"
_SANTA_SACK_DROPPED_KEY = "_santa_sack_dropped"
_UNIT_IN_ACTIVE_TURN_KEY = "_unit_in_active_turn"
_ACTION_SUPPORT_KEYS = (
    _QIZHENG_QI_KEY,
    _QIZHENG_ZHENG_KEY,
    _NIULANG_BOND_DMG_KEY,
    _DIAOCHAN_BIYUE_NEXT_DMG_KEY,
)
_LIANG_ESCORT_KEY = "_liang_pavilion_escort"
_XIAOMEI_WEAK_POINT_KEY = "_xiaomei_weak_point"
_PAN_FENG_EXPOSED_KEY = "_pan_feng_exposed"
_ROUND_SUPPORT_KEYS = (
    _CEYIN_MARK_KEY,
    _ZHINV_BROCADE_DR_KEY,
    _LIANG_ESCORT_KEY,
    _XIAOMEI_WEAK_POINT_KEY,
    _PAN_FENG_EXPOSED_KEY,
)
_BUTTERFLY_STACKS_KEY = "_zhu_butterfly_stacks"
_BUTTERFLY_SKILL_BURST_KEY = "_zhu_butterfly_skill_burst"
_BUTTERFLY_TRANSCEND_AURA_KEY = "_liangzhu_butterfly_aura"
_BUTTERFLY_PAIR_KEY = "_liangzhu_bond_pair"
_CEYIN_WEIGHT_SOURCE_KEY = "ceyin_mark"
_XIAOMEI_WEIGHT_SOURCE_KEY = "xiaomei_weak_point"

NIULANG_TEMPLATE_KEY = "orig_niulang"
ZHINV_TEMPLATE_KEY = "orig_zhinv"
LIANG_SHANBO_TEMPLATE_KEY = "orig_liang_shanbo"
ZHU_YINGTAI_TEMPLATE_KEY = "orig_zhu_yingtai"
LIANG_SHANBO_SKILL_KEY = "liang_shanbo_pavilion_escort"
ZHU_YINGTAI_SKILL_KEY = "zhu_yingtai_butterfly_transcendence"
WU_GANG_TEMPLATE_KEY = "myth_moon_wu_gang"
WU_GANG_SKILL_KEY = "wu_gang_axe_cleave"
SUN_ANIU_TEMPLATE_KEY = "orig_sun_aniu"
XIAOMEI_TEMPLATE_KEY = "orig_xiaomei"
SUN_ANIU_SKILL_KEY = "sun_aniu_bull_charge"
XIAOMEI_SKILL_KEY = "xiaomei_weak_point_assault"
DIAOCHAN_TEMPLATE_KEY = "hist_sljnbc_0425"
DIAOCHAN_BIYUE_SKILL_KEY = "diaochan_biyue"
YIYI_DAILAO_SKILL_KEY = "yiyi_dailao"

DEFAULT_BIYUE_AGILITY_BONUS_RATIO = 1.0
DEFAULT_BIYUE_NEXT_ACTION_DMG_BONUS = 0.20
DEFAULT_YIYI_DAILAO_SCALE = 0.55
DEFAULT_YIYI_DAILAO_MAX_REDUCTION = 0.36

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

DEFAULT_LIANG_ESCORT_DURATION_ROUNDS = 2
DEFAULT_LIANG_ESCORT_SHARE_RATIO = 0.30
DEFAULT_LIANG_ESCORT_MIN_HP_RATIO = 0.25
DEFAULT_LIANG_SHANBO_DR_MULT = 0.85

DEFAULT_BUTTERFLY_INITIAL_STACKS = 3
DEFAULT_BUTTERFLY_MAX_STACKS = 3
DEFAULT_BUTTERFLY_DMG_PER_STACK = 0.08
DEFAULT_BUTTERFLY_DEATH_HEAL_RATIO = 0.30
DEFAULT_BUTTERFLY_DEATH_DMG_BONUS = 0.15
DEFAULT_BUTTERFLY_DEATH_LUCK_BONUS = 30.0
DEFAULT_WU_GANG_NORMAL_ATTACK_MULT = 2.0
DEFAULT_SUN_ANIU_BOND_LUCK_BONUS = 80.0
DEFAULT_XIAOMEI_DURATION_ROUNDS = 1
DEFAULT_XIAOMEI_WEIGHT_MULT = 10.0
DEFAULT_XIAOMEI_VULN_BONUS = 0.10
DEFAULT_XIAOMEI_BOND_VULN_BONUS = 0.20

DEFAULT_PAN_FENG_ARMOR_BREAK_ROUNDS = 2
DEFAULT_PAN_FENG_SELF_VULN_BONUS = 0.12
DEFAULT_PAN_FENG_SELF_VULN_ROUNDS = 1

DEFAULT_XING_DAORONG_BULLY_DMG_BONUS = 0.25
DEFAULT_XING_DAORONG_TIMID_DMG_PENALTY = 0.15

# 圣诞老人「超载派送」被动常量（按引擎 current_round 计，先攻回合即第 1 回合）
DEFAULT_SANTA_HEAVY_ROUNDS = 2
DEFAULT_SANTA_HEAVY_AGILITY_MULT = 0.90
DEFAULT_SANTA_HEAVY_DR_MULT = 0.85
DEFAULT_SANTA_MAX_STACKS = 3
DEFAULT_SANTA_DMG_PER_STACK = 0.06
DEFAULT_SANTA_LIGHT_AGILITY_MULT = 1.22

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


def _resolve_effective_cooldown_rounds(
    skill: dict[str, Any],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> int:
    cooldown_rounds = int(_resolve_active_option(skill, "cooldown_rounds", 0) or 0)
    if cooldown_rounds <= 0:
        return 0
    # 策印合击的 2 回合冷却从 v17 引擎起生效；v15/v16 历史战报回放及在途 v16 战斗保持旧行为（无冷却）。
    if (
        get_support_effect_type(skill) == "ceyin_heji"
        and battle_engine_version not in CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS
    ):
        return 0
    return cooldown_rounds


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
            if not any(
                unit.kind == "guest"
                and not is_unit_untargetable(
                    unit,
                    ally_team=opposing_team,
                    battle_engine_version=battle_engine_version,
                )
                for unit in alive(opposing_team)
            ):
                return False
        elif support_effect == "qizheng_xiangsheng":
            if not any(unit.kind == "guest" and unit is not actor for unit in alive(ally_team)):
                return False

    cooldown_rounds = _resolve_effective_cooldown_rounds(skill, battle_engine_version=battle_engine_version)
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


def mark_active_skill_cooldown(
    actor: Any,
    skill: dict[str, Any],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    cooldown_rounds = _resolve_effective_cooldown_rounds(skill, battle_engine_version=battle_engine_version)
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


def get_effective_luck(unit: Any, *, allies: list[Any] | None = None) -> float:
    """获取包含【出奇】【浩然正气】【蛮牛冲撞】与【梁祝·化蝶】运势加成后的有效运势（上限 300）。"""

    raw_luck = getattr(unit, "luck", None)
    base_luck = max(1.0, float(50.0 if raw_luck is None else raw_luck))
    state = getattr(unit, "battle_state", None)
    total_bonus = 0.0
    if allies and _unit_has_skill_key(unit, "qn_haoran"):
        from .simulation.qiannv import haoran_bond

        if haoran_bond(unit, allies):
            total_bonus += 50
    if allies and _unit_has_skill_key(unit, SUN_ANIU_SKILL_KEY) and _is_sun_aniu_unit(unit):
        if any(getattr(ally, "hp", 0) > 0 and _is_xiaomei_unit(ally) for ally in allies):
            total_bonus += DEFAULT_SUN_ANIU_BOND_LUCK_BONUS
    if isinstance(state, dict):
        qi = state.get(_QIZHENG_QI_KEY)
        if isinstance(qi, dict) and int(qi.get("active", 0) or 0) > 0:
            luck_bonus = float(qi.get("luck_bonus", 0.0) or 0.0)
            if luck_bonus > 0:
                total_bonus += luck_bonus
        aura = state.get(_BUTTERFLY_TRANSCEND_AURA_KEY)
        if isinstance(aura, dict):
            aura_luck = float(aura.get("luck_bonus", 0.0) or 0.0)
            if aura_luck > 0:
                total_bonus += aura_luck
    if total_bonus > 0:
        return min(LUCK_HARD_CAP, base_luck + total_bonus)
    return base_luck


def _combined_support_dr_multiplier(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    combined = 1.0
    if battle_engine_version in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS and _unit_has_skill_key(
        unit, LIANG_SHANBO_SKILL_KEY
    ):
        combined *= DEFAULT_LIANG_SHANBO_DR_MULT
    if _is_santa_in_heavy_phase(unit, battle_engine_version=battle_engine_version):
        combined *= DEFAULT_SANTA_HEAVY_DR_MULT
    state = getattr(unit, "battle_state", None)
    if not isinstance(state, dict):
        return combined
    if _unit_has_skill_key(unit, "qn_tiandi"):
        combined *= 0.92
    if stacks := state.get("qn_sword_qi"):
        combined *= 1 - stacks * 0.05
    judge_until = state.get("qn_judge")
    if judge_until:
        max_round = 2 if judge_until is True else int(judge_until)
        if unit.current_round <= max_round:
            combined *= 0.85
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
    """应用【出奇】【鹊桥同心】及【化蝶·情切/梁祝·化蝶】的增伤乘区。"""

    if damage <= 0:
        return 0.0
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return damage
    troop_halved_bonus = 0.0
    for key in (_QIZHENG_QI_KEY, _NIULANG_BOND_DMG_KEY):
        payload = state.get(key)
        if isinstance(payload, dict) and int(payload.get("active", 0) or 0) > 0:
            bonus = float(payload.get("dmg_bonus", 0.0) or 0.0)
            if bonus > 0:
                troop_halved_bonus += bonus
    if troop_halved_bonus > 0 and getattr(target, "kind", "") == "troop":
        troop_halved_bonus *= 0.5

    full_bonus = 0.0
    burst_bonus = float(state.get(_BUTTERFLY_SKILL_BURST_KEY, 0.0) or 0.0)
    if burst_bonus > 0:
        full_bonus += burst_bonus
    aura = state.get(_BUTTERFLY_TRANSCEND_AURA_KEY)
    if isinstance(aura, dict):
        aura_dmg = float(aura.get("dmg_bonus", 0.0) or 0.0)
        if aura_dmg > 0:
            full_bonus += aura_dmg
    biyue_dmg = state.get(_DIAOCHAN_BIYUE_NEXT_DMG_KEY)
    if isinstance(biyue_dmg, dict) and int(biyue_dmg.get("active", 0) or 0) > 0:
        biyue_bonus = float(biyue_dmg.get("dmg_bonus", 0.0) or 0.0)
        if biyue_bonus > 0:
            full_bonus += biyue_bonus
    santa_stacks = int(state.get(_SANTA_DELIVERY_STACKS_KEY, 0) or 0)
    if santa_stacks > 0 and _unit_has_skill_key(actor, SANTA_OVERLOADED_DELIVERY_SKILL_KEY):
        full_bonus += min(DEFAULT_SANTA_MAX_STACKS, santa_stacks) * DEFAULT_SANTA_DMG_PER_STACK

    total_bonus = troop_halved_bonus + full_bonus
    if total_bonus <= 0:
        return damage
    return damage * (1.0 + total_bonus)


def _combined_support_vulnerability_multiplier(unit: Any) -> float:
    state = getattr(unit, "battle_state", None)
    if not isinstance(state, dict):
        return 1.0
    total_bonus = 0.0
    for key in (_XIAOMEI_WEAK_POINT_KEY, _PAN_FENG_EXPOSED_KEY):
        payload = state.get(key)
        if isinstance(payload, dict) and int(payload.get("rounds_left", 0) or 0) > 0:
            vuln_bonus = float(payload.get("vuln_bonus", 0.0) or 0.0)
            if vuln_bonus > 0:
                total_bonus += vuln_bonus
    return 1.0 + total_bonus


def get_yiyi_dailao_damage_multiplier(
    actor: Any,
    target: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """计算通用被动「以逸待劳」的速度差压制减伤倍率（攻方有效敏捷高于自身时生效）。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return 1.0
    if actor is None or target is None or actor is target:
        return 1.0

    matched_skill: dict[str, Any] | None = None
    for skill in getattr(target, "skills", None) or ():
        if isinstance(skill, dict) and str(skill.get("key") or "") == YIYI_DAILAO_SKILL_KEY:
            matched_skill = skill
            break
    if matched_skill is None:
        return 1.0

    actor_agility = get_effective_agility(actor, battle_engine_version=battle_engine_version)
    target_agility = get_effective_agility(target, battle_engine_version=battle_engine_version)
    if actor_agility <= 0.0 or actor_agility <= target_agility:
        return 1.0

    passive_config = matched_skill.get("passive_config")
    speed_cfg = passive_config.get("speed_suppression") if isinstance(passive_config, dict) else None
    if isinstance(speed_cfg, dict):
        scale = max(0.0, float(speed_cfg.get("scale", DEFAULT_YIYI_DAILAO_SCALE) or 0.0))
        max_reduction = max(
            0.0,
            min(0.95, float(speed_cfg.get("max_reduction", DEFAULT_YIYI_DAILAO_MAX_REDUCTION) or 0.0)),
        )
    else:
        scale = DEFAULT_YIYI_DAILAO_SCALE
        max_reduction = DEFAULT_YIYI_DAILAO_MAX_REDUCTION

    diff_ratio = (actor_agility - max(0.0, target_agility)) / actor_agility
    reduction = min(max_reduction, max(0.0, diff_ratio * scale))
    if reduction <= 0.0:
        return 1.0
    return max(0.0, 1.0 - reduction)


def apply_support_incoming_damage(
    target: Any,
    damage: float,
    *,
    existing_incoming_multiplier: float = 1.0,
    actor: Any | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """应用【守正】【云锦护佑】【以逸待劳】减伤乘区与【弱点攻势】易伤乘区；非首领门客减伤维持 0.45 全局底线。"""

    if damage <= 0:
        return 0.0
    adjusted = damage
    dr_mult = _combined_support_dr_multiplier(target, battle_engine_version=battle_engine_version)
    if actor is not None:
        dr_mult *= get_yiyi_dailao_damage_multiplier(
            actor,
            target,
            battle_engine_version=battle_engine_version,
        )
    if 0.0 < dr_mult < 1.0:
        if getattr(target, "kind", "") == "guest" and not getattr(target, "is_boss", False):
            base_incoming = max(0.0, float(existing_incoming_multiplier))
            if base_incoming > GLOBAL_NON_BOSS_INCOMING_DR_FLOOR:
                effective_total = max(GLOBAL_NON_BOSS_INCOMING_DR_FLOOR, base_incoming * dr_mult)
                adjusted = adjusted * (effective_total / base_incoming)
        else:
            adjusted = adjusted * dr_mult
    vuln_mult = _combined_support_vulnerability_multiplier(target)
    if vuln_mult > 1.0:
        adjusted = adjusted * vuln_mult
    return adjusted


def _sync_support_target_weight(
    unit: Any,
    *,
    state_key: str,
    source_key: str,
    default_weight_mult: float,
) -> None:
    state = getattr(unit, "battle_state", None)
    payload = state.get(state_key) if isinstance(state, dict) else None
    if not isinstance(payload, dict) or int(payload.get("rounds_left", 0) or 0) <= 0:
        modifiers = getattr(unit, "battle_modifiers", None)
        if isinstance(modifiers, dict):
            sources = modifiers.get("target_weight_multiplier_sources")
            if isinstance(sources, dict) and source_key in sources:
                sources.pop(source_key, None)
                refresh_modifier_projections(modifiers)
        return

    modifiers = _modifier_payload(unit)
    sources = modifiers.get("target_weight_multiplier_sources")
    if not isinstance(sources, dict):
        sources = {}
        modifiers["target_weight_multiplier_sources"] = sources
    sources[source_key] = float(payload.get("weight_mult", default_weight_mult))
    refresh_modifier_projections(modifiers)


def _sync_ceyin_target_weight(unit: Any) -> None:
    _sync_support_target_weight(
        unit,
        state_key=_CEYIN_MARK_KEY,
        source_key=_CEYIN_WEIGHT_SOURCE_KEY,
        default_weight_mult=DEFAULT_CEYIN_WEIGHT_MULT,
    )


def _sync_xiaomei_target_weight(unit: Any) -> None:
    _sync_support_target_weight(
        unit,
        state_key=_XIAOMEI_WEAK_POINT_KEY,
        source_key=_XIAOMEI_WEIGHT_SOURCE_KEY,
        default_weight_mult=DEFAULT_XIAOMEI_WEIGHT_MULT,
    )


def _sync_all_support_target_weights(unit: Any) -> None:
    _sync_ceyin_target_weight(unit)
    _sync_xiaomei_target_weight(unit)


def _round_support_owner(payload: dict[str, Any]) -> Any:
    if "caster" in payload:
        return payload.get("caster")
    return payload.get("protector")


def _cleanup_expired_round_support_effect(state: dict[str, Any], key: str) -> None:
    payload = state.get(key)
    if not isinstance(payload, dict):
        return
    expired = int(payload.get("rounds_left", 0) or 0) <= 0
    if key == _LIANG_ESCORT_KEY:
        protector = payload.get("protector")
        if protector is None or int(getattr(protector, "hp", 0) or 0) <= 0:
            expired = True
    if expired:
        state.pop(key, None)


def _tick_round_support_payload(state: dict[str, Any], key: str, round_no: int) -> None:
    payload = state.get(key)
    if not isinstance(payload, dict):
        return
    applied_round = int(payload.get("applied_round", 0) or 0)
    last_tick_round = int(payload.get("last_tick_round", applied_round) or 0)
    if round_no > applied_round and last_tick_round < round_no:
        payload["rounds_left"] = max(0, int(payload.get("rounds_left", 0) or 0) - 1)
        payload["last_tick_round"] = round_no
    _cleanup_expired_round_support_effect(state, key)


def advance_support_effects_for_round(
    attacker_team: Iterable[Any],
    defender_team: Iterable[Any],
    round_no: int,
    *,
    promote_pending: bool = True,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    """回合初推进辅助效果：v16 及更早版本在回合初扣减回合数；v17 改由施法者回合开始扣减，回合初仅清理失效态并晋升行动计数增益。"""

    use_caster_turn_v17 = battle_engine_version in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS
    for unit in chain(attacker_team, defender_team):
        state = getattr(unit, "battle_state", None)
        if not isinstance(state, dict):
            continue

        for key in _ROUND_SUPPORT_KEYS:
            if use_caster_turn_v17:
                _cleanup_expired_round_support_effect(state, key)
            else:
                _tick_round_support_payload(state, key, round_no)
        _sync_all_support_target_weights(unit)

        biyue_shield = state.get(_DIAOCHAN_BIYUE_SHIELD_KEY)
        if isinstance(biyue_shield, dict) and int(biyue_shield.get("round", -1)) < round_no:
            state.pop(_DIAOCHAN_BIYUE_SHIELD_KEY, None)
        biyue_agility = state.get(_DIAOCHAN_BIYUE_AGILITY_KEY)
        if isinstance(biyue_agility, dict) and int(biyue_agility.get("round", -1)) < round_no:
            state.pop(_DIAOCHAN_BIYUE_AGILITY_KEY, None)

        for key in _ACTION_SUPPORT_KEYS:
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


def advance_caster_support_effects_on_turn_start(
    actor: Any,
    attacker_team: Iterable[Any],
    defender_team: Iterable[Any],
    *,
    round_no: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    """v17 统一规则：在施法者下一回合行动开始时推进其施加的回合制辅助效果。"""

    if battle_engine_version not in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS:
        return
    for unit in chain(attacker_team, defender_team):
        state = getattr(unit, "battle_state", None)
        if not isinstance(state, dict):
            continue
        touched = False
        for key in _ROUND_SUPPORT_KEYS:
            payload = state.get(key)
            if not isinstance(payload, dict):
                continue
            if _round_support_owner(payload) is actor:
                _tick_round_support_payload(state, key, round_no)
                touched = True
        if touched:
            _sync_all_support_target_weights(unit)


def advance_dead_caster_support_effects_on_round_end(
    attacker_team: Iterable[Any],
    defender_team: Iterable[Any],
    *,
    round_no: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    """v17 阵亡兜底：若施法者已阵亡无法再迎来行动开始，则在回合末推进一次回合计数，避免标记/增益永不过期。"""

    if battle_engine_version not in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS:
        return
    for unit in chain(attacker_team, defender_team):
        state = getattr(unit, "battle_state", None)
        if not isinstance(state, dict):
            continue
        touched = False
        for key in _ROUND_SUPPORT_KEYS:
            payload = state.get(key)
            if not isinstance(payload, dict):
                continue
            owner = _round_support_owner(payload)
            if owner is None or int(getattr(owner, "hp", 0) or 0) <= 0:
                _tick_round_support_payload(state, key, round_no)
                touched = True
        if touched:
            _sync_all_support_target_weights(unit)


def capture_active_support_effects(actor: Any) -> dict[str, int]:
    """记录行动开始时已经生效的【出奇/守正/鹊桥同心】状态，供行动结束后精确扣减一次。"""

    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return {}
    captured: dict[str, int] = {}
    for key in _ACTION_SUPPORT_KEYS:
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


def _modifier_incoming_multiplier(unit: Any) -> float:
    modifiers = getattr(unit, "battle_modifiers", None)
    if isinstance(modifiers, dict):
        sources = modifiers.get("incoming_damage_multiplier_sources")
        if isinstance(sources, dict) and sources:
            total = 1.0
            for val in sources.values():
                total *= 1.0 if val is None else float(val)
            return total
        raw = modifiers.get("incoming_damage_multiplier", 1.0)
        return 1.0 if raw is None else float(raw)
    return 1.0


def _apply_liang_shanbo_shared_damage_reduction(
    protector: Any,
    shared_raw: int,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> int:
    if shared_raw <= 0:
        return 0
    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return shared_raw
    if not _unit_has_skill_key(protector, LIANG_SHANBO_SKILL_KEY):
        return shared_raw
    dr_mult = DEFAULT_LIANG_SHANBO_DR_MULT
    if getattr(protector, "kind", "") == "guest" and not getattr(protector, "is_boss", False):
        base_incoming = _modifier_incoming_multiplier(protector)
        if base_incoming <= GLOBAL_NON_BOSS_INCOMING_DR_FLOOR:
            return shared_raw
        effective_total = max(GLOBAL_NON_BOSS_INCOMING_DR_FLOOR, base_incoming * dr_mult)
        dr_mult = effective_total / base_incoming
    return max(1, int(float(shared_raw) * dr_mult))


def _unit_incoming_multiplier(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    total = _modifier_incoming_multiplier(unit)

    dr_mult = _combined_support_dr_multiplier(unit, battle_engine_version=battle_engine_version)
    if 0.0 < dr_mult < 1.0:
        if getattr(unit, "kind", "") == "guest" and not getattr(unit, "is_boss", False):
            if total > GLOBAL_NON_BOSS_INCOMING_DR_FLOOR:
                total = max(GLOBAL_NON_BOSS_INCOMING_DR_FLOOR, total * dr_mult)
        else:
            total *= dr_mult
    vuln_mult = _combined_support_vulnerability_multiplier(unit)
    if vuln_mult > 1.0:
        total *= vuln_mult
    return total


def _select_ceyin_target(
    opposing_team: list["Combatant"],
    *,
    heavy_dr_threshold: float,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant | None":
    guests = [
        unit
        for unit in alive(opposing_team)
        if unit.kind == "guest"
        and not is_unit_untargetable(
            unit,
            ally_team=opposing_team,
            battle_engine_version=battle_engine_version,
        )
    ]
    if not guests:
        return None
    vulnerable = [
        unit
        for unit in guests
        if _unit_incoming_multiplier(unit, battle_engine_version=battle_engine_version) >= heavy_dr_threshold
    ]
    pool = vulnerable if vulnerable else guests
    return max(
        pool,
        key=lambda unit: (
            float(unit.attack),
            get_effective_agility(unit, battle_engine_version=battle_engine_version),
            int(unit.max_hp),
            -int(unit.combatant_slot or 0),
        ),
    )


def _apply_ceyin_heji(
    actor: "Combatant",
    opposing_team: list["Combatant"],
    skill: dict[str, Any],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    params = _resolve_active_option(skill, "support_params", {}) or {}
    weight_mult = float(params.get("weight_mult", DEFAULT_CEYIN_WEIGHT_MULT))
    duration_rounds = int(params.get("duration_rounds", DEFAULT_CEYIN_DURATION_ROUNDS))
    max_charges = int(params.get("max_charges", DEFAULT_CEYIN_MAX_CHARGES))
    heavy_dr_threshold = float(params.get("heavy_dr_threshold", DEFAULT_CEYIN_HEAVY_DR_THRESHOLD))

    target = _select_ceyin_target(
        opposing_team,
        heavy_dr_threshold=heavy_dr_threshold,
        battle_engine_version=battle_engine_version,
    )
    if target is None or is_unit_immune_to_debuffs(target, battle_engine_version=battle_engine_version):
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
    kept_stronger = False
    if is_refresh:
        assert isinstance(existing, dict)
        if caster_int >= float(existing.get("source_intellect", 0.0) or 0.0):
            existing.update(
                {
                    "caster": actor,
                    "source_intellect": caster_int,
                    "source_name": actor.name,
                    "source_side": actor.side,
                    "source_guest_id": actor.guest_id,
                    "source_owner_entry_id": actor.owner_entry_id,
                    "source_slot": actor.combatant_slot,
                    "weight_mult": weight_mult,
                    "rounds_left": duration_rounds,
                    "applied_round": actor.current_round,
                    "last_tick_round": actor.current_round,
                    "charges": max_charges,
                    "damage_formula": damage_formula,
                    "skill_name": str(skill.get("name") or "策印合击"),
                }
            )
            applied_rounds = duration_rounds
            applied_charges = max_charges
            applied_weight = weight_mult
        else:
            # 留强补层：低智军师不覆盖高智军师的印记威力，仅刷新回合与补满层数。
            kept_stronger = True
            existing["caster"] = actor
            existing["rounds_left"] = max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
            existing["applied_round"] = actor.current_round
            existing["last_tick_round"] = actor.current_round
            existing["charges"] = max(int(existing.get("charges", 0) or 0), max_charges)
            existing["weight_mult"] = max(float(existing.get("weight_mult", 1.0) or 1.0), weight_mult)
            applied_rounds = int(existing["rounds_left"])
            applied_charges = int(existing["charges"])
            applied_weight = float(existing["weight_mult"])
    else:
        target_state[_CEYIN_MARK_KEY] = {
            "caster": actor,
            "source_intellect": caster_int,
            "source_name": actor.name,
            "source_side": actor.side,
            "source_guest_id": actor.guest_id,
            "source_owner_entry_id": actor.owner_entry_id,
            "source_slot": actor.combatant_slot,
            "weight_mult": weight_mult,
            "rounds_left": duration_rounds,
            "applied_round": actor.current_round,
            "last_tick_round": actor.current_round,
            "charges": max_charges,
            "damage_formula": damage_formula,
            "skill_name": str(skill.get("name") or "策印合击"),
        }
        applied_rounds = duration_rounds
        applied_charges = max_charges
        applied_weight = weight_mult

    _sync_ceyin_target_weight(target)
    mark_active_skill_cooldown(actor, skill, battle_engine_version=battle_engine_version)
    applied_weight_label = str(int(applied_weight)) if applied_weight.is_integer() else f"{applied_weight:g}"
    if is_refresh and kept_stronger:
        ceyin_detail = (
            f"刷新策印并保留更强印记（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，"
            f"当前 {applied_charges} 层）"
        )
        ceyin_message = (
            f"刷新 {target.name} 的策印并保留更强印记（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，"
            f"当前 {applied_charges} 层）"
        )
    elif is_refresh:
        ceyin_detail = (
            f"刷新策印（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，补满 {applied_charges} 层）"
        )
        ceyin_message = (
            f"刷新 {target.name} 的策印（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，"
            f"补满 {applied_charges} 层）"
        )
    else:
        ceyin_detail = (
            f"施加策印（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，上限 {applied_charges} 层）"
        )
        ceyin_message = f"标记 {target.name}（受击权重×{applied_weight_label}，持续 {applied_rounds} 回合，上限 {applied_charges} 层）"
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
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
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
            get_effective_agility(unit, battle_engine_version=battle_engine_version),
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
            applied_qi_duration = int(existing_qi["pending"])
        else:
            existing_qi["active"] = max(int(existing_qi.get("active", 0) or 0), duration)
            applied_qi_duration = int(existing_qi["active"])
        applied_qi_luck = float(existing_qi["luck_bonus"])
        applied_qi_dmg = float(existing_qi["dmg_bonus"])
    else:
        qi_state[_QIZHENG_QI_KEY] = {
            "luck_bonus": luck_bonus,
            "dmg_bonus": dmg_bonus,
            "active": 0 if qi_defer else duration,
            "pending": duration if qi_defer else 0,
        }
        applied_qi_luck = luck_bonus
        applied_qi_dmg = dmg_bonus
        applied_qi_duration = duration

    qi_detail = (
        f"运势+{int(round(applied_qi_luck))}（上限300），伤害+{int(round(applied_qi_dmg * 100))}%"
        f"（对护院效果减半，持续 {applied_qi_duration} 次行动）"
    )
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
            applied_zheng_duration = int(existing_zheng["pending"])
        else:
            existing_zheng["active"] = max(int(existing_zheng.get("active", 0) or 0), duration)
            applied_zheng_duration = int(existing_zheng["active"])
        applied_zheng_dr_mult = float(existing_zheng["dr_mult"])
    else:
        zheng_state[_QIZHENG_ZHENG_KEY] = {
            "dr_mult": zheng_dr_mult,
            "active": 0 if zheng_defer else duration,
            "pending": duration if zheng_defer else 0,
        }
        applied_zheng_dr_mult = zheng_dr_mult
        applied_zheng_duration = duration

    healed = 0
    if not already_in_zheng and not healed_this_round and 0 < zheng_target.hp < zheng_target.max_hp:
        raw_heal = min(
            zheng_heal_base + caster_int * zheng_heal_int_mult,
            zheng_target.max_hp * zheng_heal_hp_cap,
        )
        healed = min(max(1, int(raw_heal)), zheng_target.max_hp - zheng_target.hp)
        zheng_target.hp += healed
        _state_payload(actor)[_QIZHENG_HEAL_ROUND_KEY] = int(actor.current_round)

    dr_pct = int(round((1.0 - applied_zheng_dr_mult) * 100))
    zheng_duration_text = (
        f"即时减伤并持续至后续 {applied_zheng_duration} 次行动"
        if zheng_defer
        else f"持续 {applied_zheng_duration} 次行动"
    )
    if already_in_zheng:
        zheng_detail = f"刷新减伤{dr_pct}%（{zheng_duration_text}，已在守正态，不重复回血）"
    elif healed == 0 and healed_this_round and 0 < zheng_target.hp < zheng_target.max_hp:
        zheng_detail = f"所受伤害-{dr_pct}%（{zheng_duration_text}，本回合全队已触发过守正回血）"
    else:
        zheng_detail = f"所受伤害-{dr_pct}%（{zheng_duration_text}）"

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
    events.append(zheng_event)

    mark_active_skill_cooldown(actor, skill, battle_engine_version=battle_engine_version)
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


def _is_sun_aniu_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == SUN_ANIU_TEMPLATE_KEY or _unit_has_skill_key(unit, SUN_ANIU_SKILL_KEY)
    )


def _is_xiaomei_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == XIAOMEI_TEMPLATE_KEY or _unit_has_skill_key(unit, XIAOMEI_SKILL_KEY)
    )


def select_lowest_hp_enemy_target(
    opponents: Iterable["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant | None":
    """选择敌方当前生命值最低的存活且可选中目标（优先敌方门客，无存活门客时回退至敌方其余存活单位）。"""

    opponent_list = list(opponents)
    living = [
        unit
        for unit in alive(opponent_list)
        if not is_unit_untargetable(
            unit,
            ally_team=opponent_list,
            battle_engine_version=battle_engine_version,
        )
    ]
    if not living:
        return None
    guests = [unit for unit in living if getattr(unit, "kind", "") == "guest"]
    pool = guests if guests else living
    return min(
        pool,
        key=lambda unit: (
            int(getattr(unit, "hp", 0) or 0),
            int(getattr(unit, "max_hp", 0) or 0),
            int(getattr(unit, "combatant_slot", 0) or 0),
        ),
    )


def get_unit_effective_defense(unit: Any) -> float:
    """获取单位当前有效防御值（护院按单兵防御计，已计入破甲等防御倍率）。"""

    if getattr(unit, "kind", "") == "troop":
        raw_defense = float(getattr(unit, "unit_defense", 0) or 0)
    else:
        raw_defense = float(getattr(unit, "defense", 0) or 0)
    return max(0.0, raw_defense * get_defense_multiplier(unit))


def select_highest_defense_enemy_target(
    opponents: Iterable["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant | None":
    """选择敌方当前有效防御最高的存活且可选中目标（优先敌方门客，无存活门客时回退至敌方其余存活单位）。"""

    opponent_list = list(opponents)
    living = [
        unit
        for unit in alive(opponent_list)
        if not is_unit_untargetable(
            unit,
            ally_team=opponent_list,
            battle_engine_version=battle_engine_version,
        )
    ]
    if not living:
        return None
    guests = [unit for unit in living if getattr(unit, "kind", "") == "guest"]
    pool = guests if guests else living
    return max(
        pool,
        key=lambda unit: (
            get_unit_effective_defense(unit),
            float(getattr(unit, "defense", 0) or 0),
            -int(getattr(unit, "combatant_slot", 0) or 0),
        ),
    )


def select_highest_attack_unsilenced_enemy_target(
    opponents: Iterable["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant | None":
    """选择敌方存活且可选中的未沉默门客中攻击最高者；全员已沉默时回退全部存活门客，无存活门客时回退其余存活单位。"""

    opponent_list = list(opponents)
    living = [
        unit
        for unit in alive(opponent_list)
        if not is_unit_untargetable(
            unit,
            ally_team=opponent_list,
            battle_engine_version=battle_engine_version,
        )
    ]
    if not living:
        return None
    guests = [unit for unit in living if getattr(unit, "kind", "") == "guest"]
    if guests:
        unsilenced_guests = [unit for unit in guests if not is_unit_silenced(unit, include_pending=True)]
        pool = unsilenced_guests if unsilenced_guests else guests
    else:
        pool = living
    return max(
        pool,
        key=lambda unit: (
            float(getattr(unit, "attack", 0) or 0),
            get_effective_agility(unit, battle_engine_version=battle_engine_version),
            int(getattr(unit, "max_hp", 0) or 0),
            -int(getattr(unit, "combatant_slot", 0) or 0),
        ),
    )


def select_highest_agility_enemy_target(
    opponents: Iterable["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant | None":
    """选择敌方当前有效敏捷最高的存活且可选中目标（优先敌方门客，无存活门客时回退至敌方其余存活单位）。"""

    opponent_list = list(opponents)
    living = [
        unit
        for unit in alive(opponent_list)
        if not is_unit_untargetable(
            unit,
            ally_team=opponent_list,
            battle_engine_version=battle_engine_version,
        )
    ]
    if not living:
        return None
    guests = [unit for unit in living if getattr(unit, "kind", "") == "guest"]
    pool = guests if guests else living
    return max(
        pool,
        key=lambda unit: (
            get_effective_agility(unit, battle_engine_version=battle_engine_version),
            float(getattr(unit, "agility", 0) or 0),
            -int(getattr(unit, "combatant_slot", 0) or 0),
        ),
    )


def has_active_negative_status(unit: Any) -> bool:
    """判断单位当前是否带有任意减益或控制状态（含破甲、眩晕、束缚、士气低落及减益类主动标记）。"""

    statuses = getattr(unit, "status_effects", None)
    if isinstance(statuses, dict):
        for status_key, payload in statuses.items():
            if status_key not in STATUS_DEFINITIONS or not isinstance(payload, dict):
                continue
            if int(payload.get("active", 0) or 0) > 0 or int(payload.get("pending", 0) or 0) > 0:
                return True

    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        ceyin = state.get(_CEYIN_MARK_KEY)
        if isinstance(ceyin, dict) and int(ceyin.get("rounds_left", 0) or 0) > 0:
            return True
        for debuff_key in (_XIAOMEI_WEAK_POINT_KEY, _PAN_FENG_EXPOSED_KEY):
            payload = state.get(debuff_key)
            if isinstance(payload, dict) and int(payload.get("rounds_left", 0) or 0) > 0:
                return True
    return False


def _apply_pan_feng_kaishan_liejia(
    actor: "Combatant",
    opposing_team: list["Combatant"],
    skill: dict[str, Any],
    *,
    primary_target: "Combatant | None" = None,
) -> list[dict[str, Any]]:
    """潘凤「开山裂甲」伴生效果：必使目标破甲，同时自身收势露怯承受1回合受击易伤。"""

    target = primary_target if primary_target is not None else select_highest_defense_enemy_target(opposing_team)
    if target is None:
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    armor_break_rounds = max(1, int(params.get("armor_break_rounds", DEFAULT_PAN_FENG_ARMOR_BREAK_ROUNDS)))
    self_vuln_bonus = max(0.0, float(params.get("self_vuln_bonus", DEFAULT_PAN_FENG_SELF_VULN_BONUS)))
    self_vuln_rounds = max(1, int(params.get("self_vuln_rounds", DEFAULT_PAN_FENG_SELF_VULN_ROUNDS)))

    # 立即施加破甲（defer=False），保证同回合后续普攻及低速队友立刻受益于有效防御-25%与减益判定；若目标免疫异常则自动跳过。
    armor_broken_applied = not is_unit_immune_to_debuffs(target)
    if armor_broken_applied:
        apply_status_effect(target, "armor_broken", armor_break_rounds, defer=False)

    current_round = int(getattr(actor, "current_round", 0) or 0)
    actor_state = _state_payload(actor)
    existing_exposed = actor_state.get(_PAN_FENG_EXPOSED_KEY)
    if isinstance(existing_exposed, dict) and int(existing_exposed.get("rounds_left", 0) or 0) > 0:
        existing_exposed["caster"] = actor
        existing_exposed["source_side"] = actor.side
        existing_exposed["vuln_bonus"] = max(float(existing_exposed.get("vuln_bonus", 0.0) or 0.0), self_vuln_bonus)
        existing_exposed["rounds_left"] = max(int(existing_exposed.get("rounds_left", 0) or 0), self_vuln_rounds)
        existing_exposed["applied_round"] = current_round
        existing_exposed["last_tick_round"] = current_round
        applied_vuln = float(existing_exposed["vuln_bonus"])
        applied_self_vuln_rounds = int(existing_exposed["rounds_left"])
    else:
        actor_state[_PAN_FENG_EXPOSED_KEY] = {
            "caster": actor,
            "source_side": actor.side,
            "vuln_bonus": self_vuln_bonus,
            "rounds_left": self_vuln_rounds,
            "applied_round": current_round,
            "last_tick_round": current_round,
        }
        applied_vuln = self_vuln_bonus
        applied_self_vuln_rounds = self_vuln_rounds

    vuln_pct = int(round(applied_vuln * 100))
    armor_def_mult = float(STATUS_DEFINITIONS.get("armor_broken", {}).get("defense_multiplier", 0.75))
    armor_def_pct = int(round((1.0 - armor_def_mult) * 100))
    armor_part = (
        f"震裂护甲（破甲 {armor_break_rounds} 回合，防御-{armor_def_pct}%），"
        if armor_broken_applied
        else "目标免疫异常状态（破甲未生效），"
    )
    detail = f"{armor_part}{actor.name}收势露怯（受击伤害+{vuln_pct}%，持续 {applied_self_vuln_rounds} 回合）"
    skill_name = str(skill.get("name") or "开山裂甲")
    return [
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": actor.side,
            "unit": actor.name,
            "target_name": target.name,
            "effect": skill_name,
            "detail_message": detail,
            "message": f"由 {actor.name} 施展：{detail}",
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "target_guest_id": target.guest_id,
            "unit_state": snapshot_unit_state(target),
        }
    ]


def evaluate_xing_daorong_shengqi_lingren(
    actor: Any,
    target: Any,
    skills: Iterable[dict[str, Any]],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> tuple[float, str | None, dict[str, Any] | None]:
    """评估邢道荣「盛气凌人」对当前目标的条件倍率（趁势欺弱增伤 / 遇硬发怵减伤 / 中立不变）。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return 1.0, None, None

    matched_skill: dict[str, Any] | None = None
    for skill in skills:
        if (
            str(skill.get("kind", "active")) == "active"
            and get_support_effect_type(skill) == "xing_daorong_shengqi_lingren"
        ):
            matched_skill = skill
            break
    if matched_skill is None:
        return 1.0, None, None

    params = _resolve_active_option(matched_skill, "support_params", {}) or {}
    bully_bonus = max(0.0, float(params.get("bully_dmg_bonus", DEFAULT_XING_DAORONG_BULLY_DMG_BONUS)))
    timid_penalty = max(0.0, min(0.9, float(params.get("timid_dmg_penalty", DEFAULT_XING_DAORONG_TIMID_DMG_PENALTY))))

    target_has_debuff = has_active_negative_status(target)
    target_eff_def = get_unit_effective_defense(target)
    actor_eff_def = get_unit_effective_defense(actor)
    if target_has_debuff or target_eff_def < actor_eff_def:
        return 1.0 + bully_bonus, "bully", matched_skill
    if target_eff_def > actor_eff_def:
        return max(0.1, 1.0 - timid_penalty), "timid", matched_skill
    return 1.0, None, matched_skill


def resolve_xing_daorong_damage_multiplier(
    actor: Any,
    target: Any,
    skills: Iterable[dict[str, Any]],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    multiplier, _mode, _skill = evaluate_xing_daorong_shengqi_lingren(
        actor,
        target,
        skills,
        battle_engine_version=battle_engine_version,
    )
    return multiplier


def build_xing_daorong_conditional_event(
    actor: "Combatant",
    target: "Combatant",
    skills: Iterable[dict[str, Any]],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> dict[str, Any] | None:
    """构造邢道荣「盛气凌人」针对单个受击目标的战报增/减伤提示事件。"""

    multiplier, mode, matched_skill = evaluate_xing_daorong_shengqi_lingren(
        actor,
        target,
        skills,
        battle_engine_version=battle_engine_version,
    )
    if mode is None or matched_skill is None:
        return None
    skill_name = str(matched_skill.get("name") or "盛气凌人")
    if mode == "bully":
        pct = int(round((multiplier - 1.0) * 100))
        message = f"趁势欺弱，对{target.name}本次技能伤害+{pct}%"
    else:
        pct = int(round((1.0 - multiplier) * 100))
        message = f"遇硬发怵，对{target.name}本次技能伤害-{pct}%"
    return {
        "type": "passive",
        "skill_label": "技能效果",
        "side": actor.side,
        "unit": actor.name,
        "target_name": target.name,
        "effect": skill_name,
        "message": message,
        "source_actor": actor.name,
        "source_guest_id": actor.guest_id,
        "target_guest_id": target.guest_id,
        "unit_state": snapshot_unit_state(actor),
    }


def _apply_xiaomei_weak_point_assault(
    actor: "Combatant",
    ally_team: list["Combatant"],
    opposing_team: list["Combatant"],
    skill: dict[str, Any],
    *,
    primary_target: "Combatant | None" = None,
) -> list[dict[str, Any]]:
    """小美「弱点攻势」伴生标记：标记生命最低敌方，受击权重×10并施加10%易伤（孙阿牛存活时提升至20%）。"""

    target = primary_target if primary_target is not None else select_lowest_hp_enemy_target(opposing_team)
    if target is None or is_unit_immune_to_debuffs(target):
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    duration_rounds = int(params.get("duration_rounds", DEFAULT_XIAOMEI_DURATION_ROUNDS))
    weight_mult = float(params.get("weight_mult", DEFAULT_XIAOMEI_WEIGHT_MULT))
    base_vuln_bonus = float(params.get("vuln_bonus", DEFAULT_XIAOMEI_VULN_BONUS))
    bond_vuln_bonus = float(params.get("bond_vuln_bonus", DEFAULT_XIAOMEI_BOND_VULN_BONUS))

    bond_active = any(_is_sun_aniu_unit(unit) for unit in alive(ally_team))
    effective_vuln_bonus = bond_vuln_bonus if bond_active else base_vuln_bonus
    current_round = int(getattr(actor, "current_round", 0) or 0)

    target_state = _state_payload(target)
    existing = target_state.get(_XIAOMEI_WEAK_POINT_KEY)
    is_refresh = (
        isinstance(existing, dict)
        and int(existing.get("rounds_left", 0) or 0) > 0
        and existing.get("source_side") == actor.side
    )
    if is_refresh and isinstance(existing, dict):
        existing["caster"] = actor
        existing["source_name"] = actor.name
        existing["source_guest_id"] = actor.guest_id
        existing["weight_mult"] = max(float(existing.get("weight_mult", 1.0) or 1.0), weight_mult)
        existing["vuln_bonus"] = max(float(existing.get("vuln_bonus", 0.0) or 0.0), effective_vuln_bonus)
        existing["rounds_left"] = max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
        existing["applied_round"] = current_round
        existing["last_tick_round"] = current_round
        applied_weight = float(existing["weight_mult"])
        applied_vuln = float(existing["vuln_bonus"])
        applied_rounds = int(existing["rounds_left"])
    else:
        target_state[_XIAOMEI_WEAK_POINT_KEY] = {
            "caster": actor,
            "source_side": actor.side,
            "source_name": actor.name,
            "source_guest_id": actor.guest_id,
            "weight_mult": weight_mult,
            "vuln_bonus": effective_vuln_bonus,
            "rounds_left": duration_rounds,
            "applied_round": current_round,
            "last_tick_round": current_round,
        }
        applied_weight = weight_mult
        applied_vuln = effective_vuln_bonus
        applied_rounds = duration_rounds

    _sync_xiaomei_target_weight(target)
    vuln_pct = int(round(applied_vuln * 100))
    weight_label = str(int(applied_weight)) if applied_weight.is_integer() else f"{applied_weight:g}"
    action_verb = "刷新弱点破绽" if is_refresh else "标记弱点破绽"
    bond_prefix = "孙阿牛同阵呼应，" if bond_active else ""
    detail = f"{bond_prefix}{action_verb}（受击权重×{weight_label}，易伤+{vuln_pct}%，持续 {applied_rounds} 回合）"
    skill_name = str(skill.get("name") or "弱点攻势")
    return [
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": actor.side,
            "unit": actor.name,
            "target_name": target.name,
            "effect": skill_name,
            "detail_message": detail,
            "message": f"由 {actor.name} 施展：{detail}",
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "target_guest_id": target.guest_id,
            "unit_state": snapshot_unit_state(target),
        }
    ]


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
        detail = f"挥鞭唤鹊相助，下一次行动伤害+{dmg_pct}%（对护院效果减半）"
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
        existing["caster"] = actor
        existing["dr_mult"] = min(float(existing.get("dr_mult", 1.0) or 1.0), effective_dr_mult)
        existing["rounds_left"] = max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
        existing["applied_round"] = current_round
        existing["last_tick_round"] = current_round
        applied_dr_mult = float(existing["dr_mult"])
        applied_rounds = int(existing["rounds_left"])
    else:
        target_state[_ZHINV_BROCADE_DR_KEY] = {
            "caster": actor,
            "dr_mult": effective_dr_mult,
            "rounds_left": duration_rounds,
            "applied_round": current_round,
            "last_tick_round": current_round,
        }
        applied_dr_mult = effective_dr_mult
        applied_rounds = duration_rounds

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

    dr_pct = int(round((1.0 - applied_dr_mult) * 100))
    effect_label = "鹊桥同心·云锦护佑" if bond_active else "云锦护佑"
    refresh_prefix = "刷新" if already_in_brocade else ""
    if bond_active:
        detail = f"织锦相护，{refresh_prefix}所受伤害-{dr_pct}%（持续 {applied_rounds} 回合）"
    else:
        detail = f"{refresh_prefix}所受伤害-{dr_pct}%（持续 {applied_rounds} 回合）"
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
    return [event]


def _is_liang_shanbo_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == LIANG_SHANBO_TEMPLATE_KEY
        or _unit_has_skill_key(unit, LIANG_SHANBO_SKILL_KEY)
    )


def _is_zhuyingtai_unit(unit: Any) -> bool:
    return getattr(unit, "kind", "") == "guest" and (
        getattr(unit, "template_key", "") == ZHU_YINGTAI_TEMPLATE_KEY
        or _unit_has_skill_key(unit, ZHU_YINGTAI_SKILL_KEY)
    )


def _unit_has_huadie_passive(unit: Any) -> bool:
    return _unit_has_skill_key(unit, ZHU_YINGTAI_SKILL_KEY)


def unit_forbids_active_skills(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    """判断单位是否因携带「伐桂」等专属被动或处于「气急败坏」（沉默）状态而禁止释放主动技能。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return False
    return _unit_has_skill_key(unit, WU_GANG_SKILL_KEY) or is_unit_silenced(unit)


def get_wu_gang_normal_attack_multiplier(
    actor: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """获取吴刚专属被动「伐桂」的普攻伤害倍率（v15 起生效，历史回放返回 1.0）。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return 1.0
    if _unit_has_skill_key(actor, WU_GANG_SKILL_KEY):
        return DEFAULT_WU_GANG_NORMAL_ATTACK_MULT
    return 1.0


def initialize_wugang_battle_effects(
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """开战阶段记录吴刚专属被动「伐桂」生效提示，便于战报直观展示。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []

    events: list[dict[str, Any]] = []
    for unit in chain(alive(attacker_team), alive(defender_team)):
        if unit.kind != "guest" or not _unit_has_skill_key(unit, WU_GANG_SKILL_KEY):
            continue
        detail = "无法释放主动技能，普通攻击伤害翻倍"
        events.append(
            {
                "type": "passive",
                "side": unit.side,
                "unit": unit.name,
                "target_name": unit.name,
                "effect": "伐桂",
                "source_actor": unit.name,
                "source_guest_id": unit.guest_id,
                "detail_message": detail,
                "message": detail,
                "unit_state": snapshot_unit_state(unit),
            }
        )
    return events


def _apply_liang_shanbo_pavilion_escort(
    actor: "Combatant",
    ally_team: list["Combatant"],
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    """梁山伯「十八相送」伴生护持：为己方防御最低存活门客（祝英台在队且存活时锁定祝英台）挂2回合「长亭相护」。"""

    living_allies = [unit for unit in alive(ally_team) if unit.kind == "guest" and unit is not actor]
    if not living_allies:
        return []

    params = _resolve_active_option(skill, "support_params", {}) or {}
    duration_rounds = int(params.get("duration_rounds", DEFAULT_LIANG_ESCORT_DURATION_ROUNDS))
    share_ratio = float(params.get("share_ratio", DEFAULT_LIANG_ESCORT_SHARE_RATIO))
    min_hp_ratio = float(params.get("min_protector_hp_ratio", DEFAULT_LIANG_ESCORT_MIN_HP_RATIO))

    def _lowest_defense_key(unit: "Combatant") -> tuple[float, float, int]:
        return (
            float(getattr(unit, "defense", 0) or 0),
            float(getattr(unit, "hp", 0) or 0),
            int(getattr(unit, "combatant_slot", 0) or 0),
        )

    living_zhuyingtai = [unit for unit in living_allies if _is_zhuyingtai_unit(unit)]
    target = (
        min(living_zhuyingtai, key=_lowest_defense_key)
        if living_zhuyingtai
        else min(living_allies, key=_lowest_defense_key)
    )

    # 同一名梁山伯同一时间仅护持最新目标，避免无祝英台时同时替多名队友分担。
    for ally in ally_team:
        if ally is target:
            continue
        ally_state = getattr(ally, "battle_state", None)
        if isinstance(ally_state, dict):
            old_escort = ally_state.get(_LIANG_ESCORT_KEY)
            if isinstance(old_escort, dict) and old_escort.get("protector") is actor:
                ally_state.pop(_LIANG_ESCORT_KEY, None)

    current_round = int(getattr(actor, "current_round", 0) or 0)
    target_state = _state_payload(target)
    existing = target_state.get(_LIANG_ESCORT_KEY)
    existing_protector = existing.get("protector") if isinstance(existing, dict) else None
    refreshed = (
        isinstance(existing, dict)
        and int(existing.get("rounds_left", 0) or 0) > 0
        and existing_protector is actor
        and int(getattr(existing_protector, "hp", 0) or 0) > 0
    )
    applied_rounds = (
        max(int(existing.get("rounds_left", 0) or 0), duration_rounds)
        if refreshed and isinstance(existing, dict)
        else duration_rounds
    )
    target_state[_LIANG_ESCORT_KEY] = {
        "caster": actor,
        "protector": actor,
        "protector_name": actor.name,
        "protector_guest_id": actor.guest_id,
        "share_ratio": share_ratio,
        "min_protector_hp_ratio": min_hp_ratio,
        "rounds_left": applied_rounds,
        "applied_round": current_round,
        "last_tick_round": current_round,
    }

    share_pct = int(round(share_ratio * 100))
    hp_pct = int(round(min_hp_ratio * 100))
    refresh_prefix = "刷新护持，" if refreshed else ""
    detail = f"{refresh_prefix}生命高于{hp_pct}%时，代为分担{share_pct}%所受伤害（持续 {applied_rounds} 回合）"
    return [
        {
            "type": "passive",
            "side": actor.side,
            "unit": target.name,
            "target_name": target.name,
            "effect": "长亭相护",
            "skill_label": "主动技能",
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "detail_message": detail,
            "message": f"由 {actor.name} 施展：{detail}",
            "unit_state": snapshot_unit_state(target),
        }
    ]


def initialize_liangzhu_battle_effects(
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """开战阶段初始化祝英台「化蝶」开场 3 层「情切」及梁祝同队阵亡联动契约。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []

    events: list[dict[str, Any]] = []
    for team in (attacker_team, defender_team):
        living_guests = [unit for unit in alive(team) if unit.kind == "guest"]
        huadie_holders = [unit for unit in living_guests if _unit_has_huadie_passive(unit)]
        for holder in huadie_holders:
            state = _state_payload(holder)
            state[_BUTTERFLY_STACKS_KEY] = {
                "stacks": DEFAULT_BUTTERFLY_INITIAL_STACKS,
                "max_stacks": DEFAULT_BUTTERFLY_MAX_STACKS,
                "dmg_per_stack": DEFAULT_BUTTERFLY_DMG_PER_STACK,
            }
            pct = int(round(DEFAULT_BUTTERFLY_DMG_PER_STACK * 100))
            detail = (
                f"获得 {DEFAULT_BUTTERFLY_INITIAL_STACKS} 层「情切」"
                f"（最多 {DEFAULT_BUTTERFLY_MAX_STACKS} 层，释放主动技能时耗尽全部层数，每层使本次技能伤害+{pct}%）"
            )
            events.append(
                {
                    "type": "passive",
                    "side": holder.side,
                    "unit": holder.name,
                    "target_name": holder.name,
                    "effect": "化蝶·情切",
                    "source_actor": holder.name,
                    "source_guest_id": holder.guest_id,
                    "detail_message": detail,
                    "message": detail,
                    "unit_state": snapshot_unit_state(holder),
                }
            )

        living_liangs = [unit for unit in living_guests if _is_liang_shanbo_unit(unit)]
        living_zhus = [unit for unit in huadie_holders if _is_zhuyingtai_unit(unit)]
        paired_pairs: list[tuple[Combatant, Combatant]] = []
        unmatched_liangs = list(living_liangs)
        unmatched_zhus = list(living_zhus)
        # 多玩家混编（合战/联合作战）优先配对同归属玩家的梁祝。
        for liang in list(unmatched_liangs):
            owner_id = getattr(liang, "owner_entry_id", None)
            if owner_id is None:
                continue
            matched_zhu = next(
                (z for z in unmatched_zhus if z is not liang and getattr(z, "owner_entry_id", None) == owner_id),
                None,
            )
            if matched_zhu is not None:
                paired_pairs.append((liang, matched_zhu))
                unmatched_liangs.remove(liang)
                unmatched_zhus.remove(matched_zhu)
        for liang, zhu in zip(unmatched_liangs, unmatched_zhus):
            if liang is not zhu:
                paired_pairs.append((liang, zhu))
        for liang, zhu in paired_pairs:
            triggered_box = [False]
            _state_payload(liang)[_BUTTERFLY_PAIR_KEY] = {
                "partner": zhu,
                "triggered_box": triggered_box,
                "heal_ratio": DEFAULT_BUTTERFLY_DEATH_HEAL_RATIO,
                "dmg_bonus": DEFAULT_BUTTERFLY_DEATH_DMG_BONUS,
                "luck_bonus": DEFAULT_BUTTERFLY_DEATH_LUCK_BONUS,
            }
            _state_payload(zhu)[_BUTTERFLY_PAIR_KEY] = {
                "partner": liang,
                "triggered_box": triggered_box,
                "heal_ratio": DEFAULT_BUTTERFLY_DEATH_HEAL_RATIO,
                "dmg_bonus": DEFAULT_BUTTERFLY_DEATH_DMG_BONUS,
                "luck_bonus": DEFAULT_BUTTERFLY_DEATH_LUCK_BONUS,
            }
    return events


def consume_butterfly_stacks_for_skill(
    actor: "Combatant",
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """释放主动技能前耗尽全部「情切」层数，将每层 +8% 技能伤害加成挂载至本次技能段。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return []
    stack_payload = state.get(_BUTTERFLY_STACKS_KEY)
    if not isinstance(stack_payload, dict):
        return []
    stacks = max(0, int(stack_payload.get("stacks", 0) or 0))
    if stacks <= 0:
        return []

    dmg_per_stack = float(stack_payload.get("dmg_per_stack", DEFAULT_BUTTERFLY_DMG_PER_STACK) or 0.0)
    total_bonus = stacks * dmg_per_stack
    stack_payload["stacks"] = 0
    state[_BUTTERFLY_SKILL_BURST_KEY] = total_bonus

    pct = int(round(total_bonus * 100))
    detail = f"耗尽 {stacks} 层「情切」，本次技能伤害+{pct}%"
    return [
        {
            "type": "passive",
            "side": actor.side,
            "unit": actor.name,
            "target_name": actor.name,
            "effect": "化蝶·情切",
            "source_actor": actor.name,
            "source_guest_id": actor.guest_id,
            "detail_message": detail,
            "message": detail,
            "unit_state": snapshot_unit_state(actor),
        }
    ]


def clear_butterfly_skill_burst(actor: Any) -> None:
    """技能段结束后立即清理本次「情切」增伤，避免泄露到紧随其后的普通攻击。"""

    state = getattr(actor, "battle_state", None)
    if isinstance(state, dict):
        state.pop(_BUTTERFLY_SKILL_BURST_KEY, None)


def resolve_pavilion_escort_damage_share(
    target: "Combatant",
    damage: int | float,
    *,
    target_team: list["Combatant"],
    damage_source: Any | None = None,
    share_source_kind: str = "direct",
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> tuple[int | float, list[dict[str, Any]], "Combatant | None", int]:
    """结算「长亭相护」伤害分担：梁山伯血量 >25% 时替受护门客承担 30% 伤害。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return damage, [], None, 0
    if damage <= 0 or target.hp <= 0:
        return damage, [], None, 0
    if is_unit_immune_to_damage(target, battle_engine_version=battle_engine_version):
        return damage, [], None, 0
    state = getattr(target, "battle_state", None)
    if not isinstance(state, dict):
        return damage, [], None, 0
    escort = state.get(_LIANG_ESCORT_KEY)
    if not isinstance(escort, dict) or int(escort.get("rounds_left", 0) or 0) <= 0:
        return damage, [], None, 0

    protector = escort.get("protector")
    if protector is None or protector is target or protector not in target_team:
        return damage, [], None, 0
    min_hp_ratio = float(escort.get("min_protector_hp_ratio", DEFAULT_LIANG_ESCORT_MIN_HP_RATIO))
    protector_max_hp = max(1, int(getattr(protector, "max_hp", 0) or 0))
    if protector.hp <= 0 or float(protector.hp) <= float(protector_max_hp) * min_hp_ratio:
        return damage, [], None, 0

    share_ratio = float(escort.get("share_ratio", DEFAULT_LIANG_ESCORT_SHARE_RATIO))
    shared_raw = int(float(damage) * share_ratio)
    if shared_raw <= 0:
        return damage, [], None, 0
    protector_shared_damage = _apply_liang_shanbo_shared_damage_reduction(
        protector,
        shared_raw,
        battle_engine_version=battle_engine_version,
    )

    from .combat_math import troop_unit_hp
    from .simulation.damage_application import _apply_unit_damage

    shared_app = _apply_unit_damage(
        protector,
        protector_shared_damage,
        troop_unit_hp,
        unit_team=target_team,
        battle_engine_version=battle_engine_version,
    )
    remaining_damage = max(0.0, float(damage) - float(shared_raw))
    if protector.hp <= 0:
        state.pop(_LIANG_ESCORT_KEY, None)

    defeated_suffix = "，力竭阵亡" if protector.hp <= 0 else ""
    damage_kind_label = {
        "reflect": "反震伤害",
        "counter": "反击伤害",
        "deferred_counter": "反击伤害",
    }.get(share_source_kind, "伤害")
    detail = f"替{target.name}分担{damage_kind_label}{defeated_suffix}"
    event: dict[str, Any] = {
        "type": "passive",
        "skill_label": "护持效果",
        "side": protector.side,
        "unit": protector.name,
        "target_name": protector.name,
        "effect": "长亭相护",
        "lost": shared_app.applied_damage,
        "shared_source_kind": share_source_kind,
        "source_actor": protector.name,
        "source_guest_id": protector.guest_id,
        "detail_message": detail,
        "message": detail,
        "unit_state": snapshot_unit_state(protector),
    }
    if damage_source is not None:
        source_side = getattr(damage_source, "side", None)
        if source_side in ("attacker", "defender"):
            event["shared_from_side"] = source_side
        source_guest_id = getattr(damage_source, "guest_id", None)
        if source_guest_id is not None:
            event["shared_from_guest_id"] = source_guest_id
        source_owner_entry_id = getattr(damage_source, "owner_entry_id", None)
        if source_owner_entry_id is not None:
            event["shared_from_owner_entry_id"] = source_owner_entry_id
        source_kind = getattr(damage_source, "kind", None)
        if source_kind:
            event["shared_from_kind"] = source_kind
    if target.guest_id is not None:
        event["protected_guest_id"] = target.guest_id
    if target.template_key:
        event["protected_template_key"] = target.template_key
    if target.is_boss:
        event["protected_is_boss"] = True
    if shared_app.defeated:
        event["protector_defeated"] = True
    return remaining_damage, [event], protector, shared_app.applied_damage


def record_pavilion_escort_after_hit(
    target: "Combatant",
    *,
    protector: "Combatant | None",
    shared_applied_damage: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """梁山伯替祝英台分担伤害后，若祝英台存活且携带「化蝶」，积累 1 层「情切」（最多 3 层）。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []
    if protector is None or shared_applied_damage <= 0 or target.hp <= 0:
        return []
    if not (_is_liang_shanbo_unit(protector) and _is_zhuyingtai_unit(target) and _unit_has_huadie_passive(target)):
        return []

    state = _state_payload(target)
    stack_payload = state.get(_BUTTERFLY_STACKS_KEY)
    if not isinstance(stack_payload, dict):
        stack_payload = {
            "stacks": 0,
            "max_stacks": DEFAULT_BUTTERFLY_MAX_STACKS,
            "dmg_per_stack": DEFAULT_BUTTERFLY_DMG_PER_STACK,
        }
        state[_BUTTERFLY_STACKS_KEY] = stack_payload

    max_stacks = max(1, int(stack_payload.get("max_stacks", DEFAULT_BUTTERFLY_MAX_STACKS) or 0))
    before = max(0, int(stack_payload.get("stacks", 0) or 0))
    after = min(max_stacks, before + 1)
    stack_payload["stacks"] = after
    if after <= before:
        return []

    detail = f"{protector.name}代为分担伤害，积累 1 层「情切」（当前 {after}/{max_stacks} 层）"
    return [
        {
            "type": "passive",
            "side": target.side,
            "unit": target.name,
            "target_name": target.name,
            "effect": "化蝶·情切",
            "source_actor": target.name,
            "source_guest_id": target.guest_id,
            "detail_message": detail,
            "message": detail,
            "unit_state": snapshot_unit_state(target),
        }
    ]


def has_active_ceyin_mark_on_team(
    opposing_team: list["Combatant"],
    *,
    source_side: str,
) -> bool:
    """快速判断敌方阵营是否存在可被己方引爆的有效【策印】，避免普通攻击遍历事件树。"""
    for unit in opposing_team:
        if unit.hp <= 0:
            continue
        state = getattr(unit, "battle_state", None)
        if not state:
            continue
        mark = state.get(_CEYIN_MARK_KEY)
        if (
            isinstance(mark, dict)
            and mark.get("source_side") == source_side
            and int(mark.get("rounds_left", 0) or 0) > 0
            and int(mark.get("charges", 0) or 0) > 0
        ):
            return True
    return False


def check_liangzhu_butterfly_triggers(
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """当梁山伯与祝英台同时出战且任一人率先阵亡时，另一名存活者立刻触发「梁祝·化蝶」（每场至多一次）。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []

    events: list[dict[str, Any]] = []
    get_status_label = None
    for team in (attacker_team, defender_team):
        for unit in team:
            if unit.hp > 0:
                continue
            state = getattr(unit, "battle_state", None)
            if not state:
                continue
            pair = state.get(_BUTTERFLY_PAIR_KEY)
            if not isinstance(pair, dict):
                continue
            triggered_box = pair.get("triggered_box")
            if not isinstance(triggered_box, list) or not triggered_box or triggered_box[0]:
                continue
            survivor = pair.get("partner")
            if survivor is None or survivor.hp <= 0:
                continue

            if get_status_label is None:
                from .utils.status_effects import get_status_label as _get_status_label

                get_status_label = _get_status_label

            triggered_box[0] = True
            pair["partner"] = None
            survivor_state = _state_payload(survivor)
            survivor_pair = survivor_state.get(_BUTTERFLY_PAIR_KEY)
            if isinstance(survivor_pair, dict):
                survivor_pair["partner"] = None
            cleansed_labels = [
                get_status_label(status_key)
                for status_key, payload in list((getattr(survivor, "status_effects", None) or {}).items())
                if isinstance(payload, dict)
                and (int(payload.get("active", 0) or 0) > 0 or int(payload.get("pending", 0) or 0) > 0)
            ]
            if isinstance(getattr(survivor, "status_effects", None), dict):
                survivor.status_effects.clear()

            heal_ratio = float(pair.get("heal_ratio", DEFAULT_BUTTERFLY_DEATH_HEAL_RATIO))
            dmg_bonus = float(pair.get("dmg_bonus", DEFAULT_BUTTERFLY_DEATH_DMG_BONUS))
            luck_bonus = float(pair.get("luck_bonus", DEFAULT_BUTTERFLY_DEATH_LUCK_BONUS))

            heal_target = max(1, int(round(max(1, int(survivor.max_hp)) * heal_ratio)))
            healed = min(heal_target, max(0, int(survivor.max_hp) - int(survivor.hp)))
            if healed > 0:
                survivor.hp += healed

            _state_payload(survivor)[_BUTTERFLY_TRANSCEND_AURA_KEY] = {
                "dmg_bonus": dmg_bonus,
                "luck_bonus": luck_bonus,
            }

            dmg_pct = int(round(dmg_bonus * 100))
            luck_int = int(round(luck_bonus))
            heal_pct = int(round(heal_ratio * 100))
            heal_part = f"回复{heal_pct}%最大生命" if healed > 0 else f"回复{heal_pct}%最大生命（已满血）"
            if cleansed_labels:
                cleanse_part = f"净化基础异常状态（{'、'.join(cleansed_labels)}）"
            else:
                cleanse_part = "当前无常规异常状态"
            detail = (
                f"{unit.name}率先阵亡，悲恸化蝶：{cleanse_part}，{heal_part}，"
                f"余下战斗伤害+{dmg_pct}%、运势+{luck_int}"
            )
            event: dict[str, Any] = {
                "type": "passive",
                "side": survivor.side,
                "unit": survivor.name,
                "target_name": survivor.name,
                "effect": "梁祝·化蝶",
                "source_actor": survivor.name,
                "source_guest_id": survivor.guest_id,
                "detail_message": detail,
                "message": detail,
                "unit_state": snapshot_unit_state(survivor),
            }
            if healed > 0:
                event["healed"] = healed
            events.append(event)
    return events


def _has_other_living_ally(unit: Any, ally_team: Iterable[Any] | None) -> bool:
    if not ally_team:
        return False
    return any(ally is not unit for ally in alive(list(ally_team)))


def is_diaochan_biyue_shield_active(
    unit: Any,
    *,
    ally_team: Iterable[Any] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    """判断单位本回合是否正处于貂蝉「闭月」的无法被选中与免疫状态。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return False
    if int(getattr(unit, "hp", 0) or 0) <= 0:
        return False
    state = getattr(unit, "battle_state", None)
    if not isinstance(state, dict):
        return False
    shield = state.get(_DIAOCHAN_BIYUE_SHIELD_KEY)
    if not isinstance(shield, dict):
        return False
    if int(shield.get("round", -1)) != int(getattr(unit, "current_round", 0) or 0):
        return False
    if ally_team is not None and not _has_other_living_ally(unit, ally_team):
        state.pop(_DIAOCHAN_BIYUE_SHIELD_KEY, None)
        return False
    return True


def is_unit_untargetable(
    unit: Any,
    *,
    ally_team: Iterable[Any] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    """判断单位当前是否处于无法被敌方选中的状态。"""

    return is_diaochan_biyue_shield_active(
        unit,
        ally_team=ally_team,
        battle_engine_version=battle_engine_version,
    )


def is_unit_immune_to_damage(
    unit: Any,
    *,
    ally_team: Iterable[Any] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    """判断单位当前是否免疫所有伤害。"""

    return is_diaochan_biyue_shield_active(
        unit,
        ally_team=ally_team,
        battle_engine_version=battle_engine_version,
    )


def is_unit_immune_to_debuffs(
    unit: Any,
    *,
    ally_team: Iterable[Any] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    """判断单位当前是否免疫所有异常状态。"""

    return is_diaochan_biyue_shield_active(
        unit,
        ally_team=ally_team,
        battle_engine_version=battle_engine_version,
    )


def get_effective_agility(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """获取包含貂蝉「闭月」加速与「迟缓」等状态修正后的有效敏捷，不修改单位原始属性。"""

    from .utils.status_effects import get_agility_multiplier

    base = float(getattr(unit, "agility", 0) or 0)
    status_mult = get_agility_multiplier(unit)
    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return max(0.0, base * status_mult)
    multiplier = 1.0
    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        boost = state.get(_DIAOCHAN_BIYUE_AGILITY_KEY)
        if isinstance(boost, dict) and int(boost.get("round", -1)) == int(getattr(unit, "current_round", 0) or 0):
            multiplier *= float(boost.get("multiplier", 1.0 + DEFAULT_BIYUE_AGILITY_BONUS_RATIO) or 1.0)
    if _has_santa_overloaded_delivery(unit, battle_engine_version=battle_engine_version):
        round_no = int(getattr(unit, "current_round", 0) or 0)
        if 1 <= round_no <= DEFAULT_SANTA_HEAVY_ROUNDS:
            multiplier *= DEFAULT_SANTA_HEAVY_AGILITY_MULT
        elif round_no > DEFAULT_SANTA_HEAVY_ROUNDS:
            multiplier *= DEFAULT_SANTA_LIGHT_AGILITY_MULT
    return max(0.0, base * multiplier * status_mult)


def cleanse_unit_negative_statuses(unit: Any) -> list[str]:
    """立即净化单位身上全部异常状态与敌方减益标记，并返回被净化的状态名称列表。"""

    from .utils.status_effects import get_status_label

    cleansed: list[str] = []
    statuses = getattr(unit, "status_effects", None)
    if isinstance(statuses, dict):
        for status_key, payload in list(statuses.items()):
            if isinstance(payload, dict) and (
                int(payload.get("active", 0) or 0) > 0 or int(payload.get("pending", 0) or 0) > 0
            ):
                label = get_status_label(status_key)
                if label not in cleansed:
                    cleansed.append(label)
        statuses.clear()

    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        removed_weight_debuff = False
        for state_key, label in (
            (_CEYIN_MARK_KEY, "策印"),
            (_XIAOMEI_WEAK_POINT_KEY, "弱点破绽"),
            (_PAN_FENG_EXPOSED_KEY, "收势露怯"),
        ):
            payload = state.pop(state_key, None)
            if isinstance(payload, dict) and int(payload.get("rounds_left", 0) or 0) > 0:
                if label not in cleansed:
                    cleansed.append(label)
                if state_key in (_CEYIN_MARK_KEY, _XIAOMEI_WEAK_POINT_KEY):
                    removed_weight_debuff = True
        if removed_weight_debuff:
            _sync_all_support_target_weights(unit)

    return cleansed


def build_diaochan_biyue_damage_immune_event(unit: Any) -> dict[str, Any]:
    """构造貂蝉「闭月」免疫本次伤害的战报被动事件。"""

    detail = "处于闭月隐匿中，免疫本次伤害"
    return {
        "type": "passive",
        "side": getattr(unit, "side", ""),
        "unit": getattr(unit, "name", ""),
        "target_name": getattr(unit, "name", ""),
        "effect": "闭月",
        "source_actor": getattr(unit, "name", ""),
        "source_guest_id": getattr(unit, "guest_id", None),
        "detail_message": detail,
        "message": detail,
        "unit_state": snapshot_unit_state(unit),
    }


def try_trigger_diaochan_biyue_on_lethal_damage(
    unit: Any,
    *,
    unit_team: Iterable[Any] | None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """貂蝉首次受到致命伤害且己方仍有其他存活单位时，触发「闭月」保命与后续增益。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []
    if not _unit_has_skill_key(unit, DIAOCHAN_BIYUE_SKILL_KEY):
        return []
    state = _state_payload(unit)
    if state.get(_DIAOCHAN_BIYUE_USED_KEY):
        return []
    if not _has_other_living_ally(unit, unit_team):
        return []

    state[_DIAOCHAN_BIYUE_USED_KEY] = True
    unit.hp = 1
    cleansed = cleanse_unit_negative_statuses(unit)
    current_round = int(getattr(unit, "current_round", 0) or 0)
    state[_DIAOCHAN_BIYUE_SHIELD_KEY] = {"round": current_round}
    state[_DIAOCHAN_BIYUE_AGILITY_KEY] = {
        "round": current_round + 1,
        "multiplier": 1.0 + DEFAULT_BIYUE_AGILITY_BONUS_RATIO,
    }
    # 若本回合已行动或正处于自身行动中（如被反伤/反击打进致命伤），增伤延至下一次行动生效。
    defer_dmg = bool(getattr(unit, "has_acted_this_round", False)) or bool(state.get(_UNIT_IN_ACTIVE_TURN_KEY))
    state[_DIAOCHAN_BIYUE_NEXT_DMG_KEY] = {
        "dmg_bonus": DEFAULT_BIYUE_NEXT_ACTION_DMG_BONUS,
        "active": 0 if defer_dmg else 1,
        "pending": 1 if defer_dmg else 0,
    }

    cleanse_clause = f"净化{'、'.join(cleansed)}，" if cleansed else ""
    agility_pct = int(round(DEFAULT_BIYUE_AGILITY_BONUS_RATIO * 100))
    dmg_pct = int(round(DEFAULT_BIYUE_NEXT_ACTION_DMG_BONUS * 100))
    detail = (
        f"抵御致命伤害并保留1点生命，{cleanse_clause}"
        f"本回合无法被选中且免疫所有伤害与异常状态；下回合敏捷+{agility_pct}%，下一次行动伤害+{dmg_pct}%"
    )
    return [
        {
            "type": "passive",
            "side": getattr(unit, "side", ""),
            "unit": getattr(unit, "name", ""),
            "target_name": getattr(unit, "name", ""),
            "effect": "闭月",
            "source_actor": getattr(unit, "name", ""),
            "source_guest_id": getattr(unit, "guest_id", None),
            "detail_message": detail,
            "message": detail,
            "unit_state": snapshot_unit_state(unit),
        }
    ]


def check_diaochan_biyue_alone_invalidation(
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """当己方场上仅剩貂蝉存活时，立刻清除其已生效的闭月无法选中与免疫状态。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []

    events: list[dict[str, Any]] = []
    for team in (attacker_team, defender_team):
        for unit in team:
            state = getattr(unit, "battle_state", None)
            if not isinstance(state, dict):
                continue
            shield = state.get(_DIAOCHAN_BIYUE_SHIELD_KEY)
            if not isinstance(shield, dict):
                continue
            if int(getattr(unit, "hp", 0) or 0) <= 0:
                state.pop(_DIAOCHAN_BIYUE_SHIELD_KEY, None)
                continue
            if _has_other_living_ally(unit, team):
                continue
            was_active_this_round = int(shield.get("round", -1)) == int(getattr(unit, "current_round", 0) or 0)
            state.pop(_DIAOCHAN_BIYUE_SHIELD_KEY, None)
            if was_active_this_round:
                detail = "己方仅剩自身存活，无法选中与免疫状态立即失效"
                events.append(
                    {
                        "type": "passive",
                        "side": unit.side,
                        "unit": unit.name,
                        "target_name": unit.name,
                        "effect": "闭月",
                        "source_actor": unit.name,
                        "source_guest_id": unit.guest_id,
                        "detail_message": detail,
                        "message": detail,
                        "unit_state": snapshot_unit_state(unit),
                    }
                )
    return events


def get_edward_tempered_alchemy_armor_cap_ratio(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float | None:
    """获取爱德华专属被动「钢化炼甲」的单次承伤占最大生命上限比例（紫 0.40 / 蓝 0.45）。"""
    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return None
    if getattr(unit, "kind", "") != "guest":
        return None
    ratios: list[float] = []
    if _unit_has_skill_key(unit, EDWARD_ARMOR_PURPLE_SKILL_KEY):
        ratios.append(EDWARD_ARMOR_PURPLE_CAP_RATIO)
    if _unit_has_skill_key(unit, EDWARD_ARMOR_BLUE_SKILL_KEY):
        ratios.append(EDWARD_ARMOR_BLUE_CAP_RATIO)
    return min(ratios) if ratios else None


def apply_edward_tempered_alchemy_armor_cap(
    unit: Any,
    *,
    raw_damage: int,
    maximum_hp: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> tuple[int, tuple[int, int] | None]:
    """对单次即将结算的伤害应用「钢化炼甲」最大生命比例硬封顶；返回 (封顶后伤害, (封顶百分比, 抵消量))。"""
    if raw_damage <= 0 or maximum_hp <= 0:
        return raw_damage, None
    cap_ratio = get_edward_tempered_alchemy_armor_cap_ratio(unit, battle_engine_version=battle_engine_version)
    if cap_ratio is None:
        return raw_damage, None
    cap_damage = max(1, int(maximum_hp * cap_ratio))
    if raw_damage <= cap_damage:
        return raw_damage, None
    absorbed = raw_damage - cap_damage
    cap_pct = int(round(cap_ratio * 100))
    return cap_damage, (cap_pct, absorbed)


def build_edward_tempered_alchemy_armor_event(
    unit: Any,
    *,
    cap_pct: int,
    absorbed: int,
) -> dict[str, Any]:
    detail = f"钢化炼甲生效，单次承伤不超过最大生命{cap_pct}%（抵消 {absorbed} 点超额伤害）"
    return {
        "type": "passive",
        "side": getattr(unit, "side", ""),
        "unit": getattr(unit, "name", ""),
        "target_name": getattr(unit, "name", ""),
        "effect": "钢化炼甲",
        "source_actor": getattr(unit, "name", ""),
        "source_guest_id": getattr(unit, "guest_id", None),
        "detail_message": detail,
        "message": detail,
        "unit_state": snapshot_unit_state(unit),
    }


def _has_santa_overloaded_delivery(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    return (
        battle_engine_version in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
        and getattr(unit, "kind", "") == "guest"
        and _unit_has_skill_key(unit, SANTA_OVERLOADED_DELIVERY_SKILL_KEY)
    )


def _is_santa_in_heavy_phase(
    unit: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> bool:
    if not _has_santa_overloaded_delivery(unit, battle_engine_version=battle_engine_version):
        return False
    round_no = int(getattr(unit, "current_round", 0) or 0)
    return 1 <= round_no <= DEFAULT_SANTA_HEAVY_ROUNDS


def record_santa_overloaded_delivery_hit(
    unit: Any,
    *,
    applied_damage: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """圣诞老人「超载派送」受击叠层：从先攻回合起算第 1~2 回合内每次实际受击且存活时叠 1 层「颠礼」（上限 3 层）。"""
    if applied_damage <= 0 or int(getattr(unit, "hp", 0) or 0) <= 0:
        return []
    if not _is_santa_in_heavy_phase(unit, battle_engine_version=battle_engine_version):
        return []
    state = _state_payload(unit)
    current_stacks = max(0, int(state.get(_SANTA_DELIVERY_STACKS_KEY, 0) or 0))
    if current_stacks >= DEFAULT_SANTA_MAX_STACKS:
        return []
    new_stacks = current_stacks + 1
    state[_SANTA_DELIVERY_STACKS_KEY] = new_stacks
    dmg_pct = int(round(new_stacks * DEFAULT_SANTA_DMG_PER_STACK * 100))
    detail = f"负重受击颠出礼盒，获得「颠礼」（当前 {new_stacks}/{DEFAULT_SANTA_MAX_STACKS} 层，伤害+{dmg_pct}%）"
    return [
        {
            "type": "passive",
            "side": getattr(unit, "side", ""),
            "unit": getattr(unit, "name", ""),
            "target_name": getattr(unit, "name", ""),
            "effect": "超载派送",
            "source_actor": getattr(unit, "name", ""),
            "source_guest_id": getattr(unit, "guest_id", None),
            "detail_message": detail,
            "message": detail,
            "unit_state": snapshot_unit_state(unit),
        }
    ]


def check_santa_sack_drop_events(
    attacker_team: Iterable[Any],
    defender_team: Iterable[Any],
    *,
    round_no: int,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> list[dict[str, Any]]:
    """自第 3 回合（先攻回合计第 1 回合）起卸下礼袋，记录一次「卸袋疾驰」战报事件。"""
    if int(round_no or 0) <= DEFAULT_SANTA_HEAVY_ROUNDS:
        return []
    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return []
    events: list[dict[str, Any]] = []
    for unit in chain(alive(list(attacker_team)), alive(list(defender_team))):
        if not _has_santa_overloaded_delivery(unit, battle_engine_version=battle_engine_version):
            continue
        state = _state_payload(unit)
        if state.get(_SANTA_SACK_DROPPED_KEY):
            continue
        state[_SANTA_SACK_DROPPED_KEY] = True
        stacks = min(DEFAULT_SANTA_MAX_STACKS, max(0, int(state.get(_SANTA_DELIVERY_STACKS_KEY, 0) or 0)))
        agi_pct = int(round((DEFAULT_SANTA_LIGHT_AGILITY_MULT - 1.0) * 100))
        heavy_dr_pct = int(round((1.0 - DEFAULT_SANTA_HEAVY_DR_MULT) * 100))
        if stacks > 0:
            dmg_pct = int(round(stacks * DEFAULT_SANTA_DMG_PER_STACK * 100))
            detail = (
                f"抛空重袋轻装疾驰，卸除{heavy_dr_pct}%减伤并停止叠层，"
                f"有效敏捷+{agi_pct}%，保留 {stacks} 层「颠礼」（伤害+{dmg_pct}%）"
            )
        else:
            detail = f"抛空重袋轻装疾驰，卸除{heavy_dr_pct}%减伤并停止叠层，有效敏捷+{agi_pct}%"
        events.append(
            {
                "type": "passive",
                "side": getattr(unit, "side", ""),
                "unit": getattr(unit, "name", ""),
                "target_name": getattr(unit, "name", ""),
                "effect": "卸袋疾驰",
                "source_actor": getattr(unit, "name", ""),
                "source_guest_id": getattr(unit, "guest_id", None),
                "detail_message": detail,
                "message": detail,
                "unit_state": snapshot_unit_state(unit),
            }
        )
    return events


def execute_support_active_skill(
    actor: "Combatant",
    skill: dict[str, Any],
    *,
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    primary_target: "Combatant | None" = None,
) -> list[dict[str, Any]]:
    effect_type = get_support_effect_type(skill)
    ally_team = attacker_team if actor.side == "attacker" else defender_team
    opposing_team = defender_team if actor.side == "attacker" else attacker_team

    if effect_type == "ceyin_heji":
        return _apply_ceyin_heji(actor, opposing_team, skill, battle_engine_version=battle_engine_version)
    if effect_type == "qizheng_xiangsheng":
        return _apply_qizheng_xiangsheng(actor, ally_team, skill, battle_engine_version=battle_engine_version)
    if effect_type == "niulang_star_magpie":
        return _apply_niulang_star_magpie(actor, ally_team, skill)
    if effect_type == "zhinv_cloud_brocade":
        return _apply_zhinv_cloud_brocade(actor, ally_team, skill)
    if effect_type == "liang_shanbo_pavilion_escort":
        return _apply_liang_shanbo_pavilion_escort(actor, ally_team, skill)
    if effect_type == "xiaomei_weak_point_assault":
        return _apply_xiaomei_weak_point_assault(
            actor,
            ally_team,
            opposing_team,
            skill,
            primary_target=primary_target,
        )
    if effect_type == "pan_feng_kaishan_liejia":
        return _apply_pan_feng_kaishan_liejia(
            actor,
            opposing_team,
            skill,
            primary_target=primary_target,
        )
    if effect_type == "xing_daorong_shengqi_lingren":
        return []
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
