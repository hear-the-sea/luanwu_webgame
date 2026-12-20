"""
伤害计算逻辑
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any, Callable, List, Literal, overload

from core.config import BUILDING_KEYS

from ..combat_math import calculate_slaughter_multiplier, effective_attack_value, effective_defense_value
from ..modifier_evaluation import adjust_arena_coop_damage
from ..random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    GONG_MELEE_BASE_RATIO_ENGINE_VERSIONS,
    GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS,
    GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS,
    GUEST_TROOP_BALANCE_ENGINE_VERSIONS,
    PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS,
    STAT_BALANCE_V11_ENGINE_VERSIONS,
    WALL_DEFENSE_CONSTANT_V16_ENGINE_VERSIONS,
)
from ..skills import apply_skill_statuses, skill_damage_bonus
from ..support_effects import (
    get_effective_agility,
    get_wu_gang_normal_attack_multiplier,
    resolve_xing_daorong_damage_multiplier,
)
from ..utils.status_effects import get_damage_penalty, get_defense_multiplier
from .constants import (
    ARROW_TOWER_VS_GUEST_DAMAGE_MULTIPLIER,
    ARROW_TOWER_VS_TROOP_DAMAGE_MULTIPLIER,
    BASE_CRIT_CHANCE,
    COUNTER_DAMAGE_MULTIPLIER,
    CRIT_DAMAGE_MULTIPLIER,
    DAMAGE_VARIANCE_MAX,
    DAMAGE_VARIANCE_MIN,
    DEFAULT_DEFENSE_CONSTANT,
    GONG_MELEE_BASE_DAMAGE_RATIO,
    GUEST_SKILL_VS_GUEST_MULTIPLIER,
    GUEST_SKILL_VS_TROOP_MULTIPLIER,
    GUEST_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER,
    GUEST_VS_GUEST_DAMAGE_MULTIPLIER,
    GUEST_VS_GUEST_DEFENSE_CONSTANT,
    GUEST_VS_TROOP_DEFENSE_CONSTANT,
    HARDCAP,
    INTELLECT_SKILL_DR_CONSTANT,
    INTELLECT_SKILL_DR_HARDCAP,
    INTELLECT_STATUS_RESIST_CONSTANT,
    INTELLECT_STATUS_RESIST_HARDCAP,
    LEGACY_GUEST_SKILL_VS_TROOP_MULTIPLIER,
    PREEMPTIVE_DAMAGE_REDUCTION,
    PREEMPTIVE_STATUS_CHANCE_MULTIPLIER,
    SOFTCAP_THRESHOLD,
    TROOP_COUNTERS,
    TROOP_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER,
    TROOP_VS_GUEST_DEFENSE_CONSTANT,
    V11_GUEST_SKILL_VS_GUEST_MULTIPLIER,
    V11_GUEST_SKILL_VS_TROOP_MULTIPLIER,
    V11_GUEST_VS_GUEST_DAMAGE_MULTIPLIER,
    V11_GUEST_VS_GUEST_DEFENSE_CONSTANT,
    V11_PREEMPTIVE_DAMAGE_REDUCTION,
    V11_TROOP_VS_GUEST_DEFENSE_CONSTANT,
    V14_GONG_MELEE_BASE_DAMAGE_RATIO,
    V16_WALL_DEFENSE_CONSTANT,
)
from .target_selection import is_ranged_attack
from .types import AttackSkill, _DamageCalculation

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant


def _finalize_damage(value: float) -> int:
    """Round once at the boundary where damage becomes an HP state change."""

    return max(1, int(value))


def calculate_defense_value(
    actor: "Combatant",
    target: "Combatant",
    effective_defense_value_fn: Callable[["Combatant", "Combatant"], float],
) -> float:
    if target.kind != "troop":
        defense = float(target.defense)
    elif actor.kind == "guest":
        defense = float(target.unit_defense)
    else:
        defense = effective_defense_value_fn(target, actor)
    return defense * get_defense_multiplier(target)


def _apply_attack_and_defense_tech_effects(
    actor: "Combatant",
    target: "Combatant",
    round_priority: int,
    attack_value: float,
    defense_value: float,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> tuple[float, float]:
    ranged_attack = is_ranged_attack(actor, round_priority)

    if ranged_attack:
        ranged_def = target.tech_effects.get("ranged_defense", 0)
        if ranged_def > 0:
            defense_value = defense_value * (1 + ranged_def)

    if actor.troop_class == "gong" and not ranged_attack:
        if battle_engine_version in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS:
            attack_value = attack_value * V14_GONG_MELEE_BASE_DAMAGE_RATIO
        elif battle_engine_version in GONG_MELEE_BASE_RATIO_ENGINE_VERSIONS:
            attack_value = attack_value * GONG_MELEE_BASE_DAMAGE_RATIO
        melee_bonus = actor.tech_effects.get("melee_attack_bonus", 0)
        if melee_bonus > 0:
            attack_value = attack_value * (1 + melee_bonus)

    if actor.kind == "troop" and actor.troop_class == "dao":
        defense_ignore = max(0.0, min(1.0, actor.tech_effects.get("defense_ignore", 0)))
        if defense_ignore > 0:
            defense_value = defense_value * (1 - defense_ignore)
        if target.kind == "troop" and target.troop_class == "jian":
            sword_bonus = max(0.0, actor.tech_effects.get("sword_damage_bonus", 0))
            if sword_bonus > 0:
                attack_value = attack_value * (1 + sword_bonus)

    return attack_value, defense_value


def _apply_ranged_damage_reduction(
    actor: "Combatant", target: "Combatant", round_priority: int, damage: float
) -> float:
    if not is_ranged_attack(actor, round_priority):
        return damage
    reduction = target.tech_effects.get("ranged_damage_reduction", 0)
    return damage * (1 - reduction) if reduction > 0 else damage


def _apply_troop_counter_bonus(actor: "Combatant", target: "Combatant", attack_value: float) -> float:
    countered_class = TROOP_COUNTERS.get(actor.troop_class)
    if countered_class and target.troop_class == countered_class:
        return attack_value * COUNTER_DAMAGE_MULTIPLIER
    return attack_value


def _apply_softcap(base_reduction: float) -> float:
    if base_reduction > SOFTCAP_THRESHOLD:
        excess = base_reduction - SOFTCAP_THRESHOLD
        return SOFTCAP_THRESHOLD + excess * 0.5
    return base_reduction


def calculate_damage_reduction(
    actor: "Combatant",
    target: "Combatant",
    defense_value: float,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    actor_kind = actor.kind
    target_kind = target.kind
    if actor_kind == "guest" and target_kind == "troop":
        base_reduction = defense_value / (defense_value + GUEST_VS_TROOP_DEFENSE_CONSTANT)
        return min(base_reduction, HARDCAP)

    if (
        target_kind == "city_defense"
        and target.template_key == BUILDING_KEYS.WALL
        and battle_engine_version in WALL_DEFENSE_CONSTANT_V16_ENGINE_VERSIONS
    ):
        defense_constant = V16_WALL_DEFENSE_CONSTANT
    elif actor_kind == "guest" and target_kind == "guest":
        defense_constant = (
            V11_GUEST_VS_GUEST_DEFENSE_CONSTANT
            if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS
            else GUEST_VS_GUEST_DEFENSE_CONSTANT
        )
    elif actor_kind == "troop" and target_kind == "guest":
        defense_constant = (
            V11_TROOP_VS_GUEST_DEFENSE_CONSTANT
            if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS
            else TROOP_VS_GUEST_DEFENSE_CONSTANT
        )
    else:
        defense_constant = DEFAULT_DEFENSE_CONSTANT
    base_reduction = defense_value / (defense_value + defense_constant)
    return min(HARDCAP, _apply_softcap(base_reduction))


def _calculate_base_damage(
    actor: "Combatant",
    target: "Combatant",
    attack_value: float,
    damage_reduction: float,
    attack_multiplier: float,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    base_damage = attack_value * attack_multiplier * (1 - damage_reduction)
    if actor.kind == "guest" and target.kind == "guest":
        pvp_mult = (
            V11_GUEST_VS_GUEST_DAMAGE_MULTIPLIER
            if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS
            else GUEST_VS_GUEST_DAMAGE_MULTIPLIER
        )
        base_damage *= pvp_mult
    if actor.kind == "guest" and target.kind == "city_defense":
        base_damage *= GUEST_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER
    return base_damage


def _city_defense_damage_multiplier(
    actor: "Combatant", target: "Combatant", *, enable_siege_damage_bonus: bool = True
) -> float:
    if target.kind == "city_defense":
        if actor.kind == "troop":
            siege_bonus = actor.tech_effects.get("siege_damage", 0) if enable_siege_damage_bonus else 0
            return TROOP_VS_CITY_DEFENSE_DAMAGE_MULTIPLIER * (1 + siege_bonus)

    if actor.kind == "city_defense" and actor.template_key == BUILDING_KEYS.ARROW_TOWER:
        if target.kind == "guest":
            return ARROW_TOWER_VS_GUEST_DAMAGE_MULTIPLIER
        if target.kind == "troop":
            return ARROW_TOWER_VS_TROOP_DAMAGE_MULTIPLIER

    return 1.0


def _target_intellect(target: "Combatant") -> float:
    raw = getattr(target, "intellect_attr", None)
    if raw is None:
        raw = getattr(target, "intellect", 0)
    return max(0.0, float(raw or 0))


def intellect_skill_damage_reduction(target: "Combatant", battle_engine_version: str) -> float:
    if battle_engine_version not in STAT_BALANCE_V11_ENGINE_VERSIONS or target.kind != "guest":
        return 0.0
    intellect = _target_intellect(target)
    if intellect <= 0:
        return 0.0
    return min(INTELLECT_SKILL_DR_HARDCAP, intellect / (intellect + INTELLECT_SKILL_DR_CONSTANT))


def status_chance_multiplier(
    actor: "Combatant",
    target: "Combatant",
    battle_engine_version: str,
    *,
    include_preemptive_penalty: bool = True,
    round_priority: int | None = None,
) -> float:
    if battle_engine_version not in STAT_BALANCE_V11_ENGINE_VERSIONS:
        return 1.0
    multiplier = 1.0
    if include_preemptive_penalty and actor.kind == "guest" and actor.priority == -1:
        # 版本 13+ 与伤害折减保持一致：仅先攻阶段（round_priority == -1）折减控制概率；
        # 显式传入 None 时保留旧调用兼容口径。
        if battle_engine_version in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS:
            if round_priority is None or round_priority == -1:
                multiplier *= PREEMPTIVE_STATUS_CHANCE_MULTIPLIER
        else:
            multiplier *= PREEMPTIVE_STATUS_CHANCE_MULTIPLIER
    if target.kind == "guest":
        intellect = _target_intellect(target)
        if intellect > 0:
            resist = min(INTELLECT_STATUS_RESIST_HARDCAP, intellect / (intellect + INTELLECT_STATUS_RESIST_CONSTANT))
            multiplier *= 1.0 - resist
    return multiplier


def _apply_round_and_tech_damage_modifiers(
    actor: "Combatant",
    round_priority: int,
    damage: float,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    if actor.kind == "guest" and actor.priority == -1:
        if battle_engine_version in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS:
            if round_priority == -1:
                damage = damage * PREEMPTIVE_DAMAGE_REDUCTION
        else:
            preemptive_mult = (
                V11_PREEMPTIVE_DAMAGE_REDUCTION
                if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS
                else PREEMPTIVE_DAMAGE_REDUCTION
            )
            damage = damage * preemptive_mult

    if actor.troop_class == "jian" and round_priority == -1:
        preempt_mult = actor.tech_effects.get("preemptive_damage", 0)
        if preempt_mult > 0:
            damage = damage * preempt_mult

    if actor.troop_class == "gong" and round_priority == -2:
        extra_range_mult = actor.tech_effects.get("extra_range_damage", 0)
        if extra_range_mult > 0:
            damage = damage * extra_range_mult

    return damage


def _roll_double_strike(actor: "Combatant", rng: random.Random) -> bool:
    double_strike_chance = actor.tech_effects.get("double_strike_chance", 0)
    if double_strike_chance > 0 and rng.random() < double_strike_chance:
        return True
    return False


def _apply_post_damage_modifiers(
    actor: "Combatant",
    target: "Combatant",
    skills: List[AttackSkill],
    *,
    round_priority: int,
    damage: float,
    is_double_strike: bool,
    rng: random.Random,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    damage = _apply_round_and_tech_damage_modifiers(
        actor, round_priority, damage, battle_engine_version=battle_engine_version
    )
    if is_double_strike:
        damage *= 2
    return process_status_effects(actor, target, skills, rng, phase="damage_penalty", damage=damage)


def _apply_slaughter_multiplier(
    actor: "Combatant",
    target: "Combatant",
    damage: float,
    calculate_slaughter_multiplier_fn: Callable[["Combatant", "Combatant"], float],
) -> float:
    if target.kind != "troop":
        return damage
    slaughter_mult = calculate_slaughter_multiplier_fn(actor, target)
    if slaughter_mult == 1.0:
        return damage
    return damage * slaughter_mult


def _guest_skill_vs_troop_multiplier(battle_engine_version: str) -> float:
    if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS:
        return V11_GUEST_SKILL_VS_TROOP_MULTIPLIER
    if battle_engine_version in GUEST_TROOP_BALANCE_ENGINE_VERSIONS:
        return GUEST_SKILL_VS_TROOP_MULTIPLIER
    return LEGACY_GUEST_SKILL_VS_TROOP_MULTIPLIER


def _apply_guest_vs_troop_split_scaling(
    actor: "Combatant",
    target: "Combatant",
    *,
    base_damage: float,
    total_damage: float,
    calculate_slaughter_multiplier_fn: Callable[["Combatant", "Combatant"], float],
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    slaughter_mult = calculate_slaughter_multiplier_fn(actor, target)
    if slaughter_mult == 1.0:
        return total_damage

    skill_damage = total_damage - base_damage
    skill_multiplier = _guest_skill_vs_troop_multiplier(battle_engine_version)
    return base_damage * slaughter_mult + skill_damage * skill_multiplier


def guest_skill_vs_guest_multiplier(battle_engine_version: str) -> float:
    if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS:
        return V11_GUEST_SKILL_VS_GUEST_MULTIPLIER
    return GUEST_SKILL_VS_GUEST_MULTIPLIER


def _apply_guest_vs_guest_split_scaling(
    *,
    base_damage: float,
    total_damage: float,
    skill_damage_reduction: float = 0.0,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    skill_damage = total_damage - base_damage
    skill_multiplier = guest_skill_vs_guest_multiplier(battle_engine_version)
    return base_damage + skill_damage * skill_multiplier * (1.0 - skill_damage_reduction)


def calculate_passive_true_damage(
    actor: "Combatant",
    target: "Combatant",
    *,
    value: float,
    troop_value_multiplier: float = 1.0,
) -> float:
    max_hp = max(0, int(getattr(actor, "max_hp", 0) or 0))
    if max_hp <= 0 or value <= 0:
        return 0.0

    multiplier = troop_value_multiplier if target.kind == "troop" else 1.0
    return max(0.0, max_hp * value * multiplier)


def _apply_passive_true_damage(actor: "Combatant", target: "Combatant", damage: float) -> float:
    modifiers = getattr(actor, "battle_modifiers", None)
    if not isinstance(modifiers, dict):
        return damage
    sources = modifiers.get("true_damage_ratio_sources")
    if not isinstance(sources, dict) or not sources:
        return damage

    extra_damage = 0.0
    for payload in sources.values():
        if not isinstance(payload, dict):
            continue
        ratio = float(payload.get("value") or 0)
        if ratio <= 0:
            continue
        multiplier = float(payload.get("troop_value_multiplier") or 1.0) if target.kind == "troop" else 1.0
        extra_damage += calculate_passive_true_damage(
            actor,
            target,
            value=ratio,
            troop_value_multiplier=multiplier,
        )

    if extra_damage <= 0:
        return damage
    return damage + extra_damage


def _resolve_agility_suppression_config(skill: AttackSkill) -> dict[str, Any] | None:
    passive_config = skill.get("passive_config")
    if not isinstance(passive_config, dict):
        return None
    cfg = passive_config.get("agility_suppression")
    return cfg if isinstance(cfg, dict) else None


def get_agility_suppression_damage_multiplier(
    skill: AttackSkill,
    actor: "Combatant",
    target: "Combatant",
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """按目标封顶有效敏捷与自身有效敏捷的差值占比计算反敏技能增伤倍率。"""
    cfg = _resolve_agility_suppression_config(skill)
    if cfg is None:
        return 1.0
    actor_agi = get_effective_agility(actor, battle_engine_version=battle_engine_version)
    target_agi = get_effective_agility(target, battle_engine_version=battle_engine_version)
    raw_cap = cfg.get("enemy_agility_cap")
    if raw_cap is not None and float(raw_cap) > 0:
        target_agi = min(target_agi, float(raw_cap))
    if target_agi <= actor_agi or target_agi <= 0:
        return 1.0
    scale = max(0.0, float(cfg.get("scale", 0.0) or 0.0))
    max_bonus = max(0.0, float(cfg.get("max_bonus", 0.0) or 0.0))
    ratio = (target_agi - actor_agi) / target_agi
    return 1.0 + min(max_bonus, max(0.0, ratio * scale))


def _skill_damage_bonus_with_suppression(
    skills: List[AttackSkill],
    actor: "Combatant",
    target: "Combatant",
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    total = 0.0
    for skill in skills:
        part = skill_damage_bonus([skill], actor, target)
        if part > 0:
            mult = get_agility_suppression_damage_multiplier(
                skill,
                actor,
                target,
                battle_engine_version=battle_engine_version,
            )
            if mult != 1.0:
                part *= mult
        total += part
    return total


def with_agility_suppression_status(
    skills: List[AttackSkill],
    actor: "Combatant",
    target: "Combatant",
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> List[AttackSkill]:
    """为反敏技能按目标相对敏捷动态注入「迟缓」状态判定（仅对门客生效）。"""
    if getattr(target, "kind", "") != "guest":
        return skills
    updated: List[AttackSkill] | None = None
    for idx, skill in enumerate(skills):
        cfg = _resolve_agility_suppression_config(skill)
        if cfg is None:
            continue
        duration = int(cfg.get("slow_duration", 0) or 0)
        if duration <= 0:
            continue
        actor_agi = get_effective_agility(actor, battle_engine_version=battle_engine_version)
        target_agi = get_effective_agility(target, battle_engine_version=battle_engine_version)
        chance = float((cfg.get("fast_slow_chance") if target_agi > actor_agi else cfg.get("base_slow_chance")) or 0.0)
        chance = max(0.0, min(1.0, chance))
        if chance <= 0:
            continue
        if updated is None:
            updated = list(skills)
        # 仅复制本次结算的技能字典，不污染共享技能模板，概率继续复用智力抗性与先手折减。
        updated[idx] = {
            **skill,
            "status_effect": "slowed",
            "status_probability": chance,
            "status_duration": duration,
        }
    return updated if updated is not None else skills


@overload
def process_status_effects(
    actor: "Combatant",
    target: "Combatant",
    skills: List[AttackSkill],
    rng: random.Random,
    *,
    phase: Literal["damage_penalty"],
    damage: float,
) -> float: ...


@overload
def process_status_effects(
    actor: "Combatant",
    target: "Combatant",
    skills: List[AttackSkill],
    rng: random.Random,
    *,
    phase: Literal["inflict"],
    damage: None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    round_priority: int | None = None,
) -> List[str]: ...


def process_status_effects(
    actor: "Combatant",
    target: "Combatant",
    skills: List[AttackSkill],
    rng: random.Random,
    *,
    phase: Literal["damage_penalty", "inflict"],
    damage: float | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    round_priority: int | None = None,
) -> float | List[str]:
    """
    状态效果处理（保持战斗日志与 RNG 调用顺序向后兼容）。

    phase:
    - "damage_penalty": 仅处理攻击者身上的伤害惩罚（如士气低落降低伤害）；不消耗 RNG。
    - "inflict": 处理技能对目标施加的状态；会消耗 RNG（施加状态是概率性的）。

    注意：
    - 为避免改变随机序列，"inflict" 必须在所有命中结算（含反击概率判定）完成后调用。
    """
    if phase == "damage_penalty":
        if damage is None:
            raise AssertionError("damage_penalty phase requires 'damage'")
        damage_penalty = get_damage_penalty(actor)
        if damage_penalty > 0:
            damage = damage * (1 - damage_penalty)
        return damage

    status_mult = status_chance_multiplier(
        actor,
        target,
        battle_engine_version,
        round_priority=round_priority,
    )
    effective_skills = with_agility_suppression_status(
        skills,
        actor,
        target,
        battle_engine_version=battle_engine_version,
    )
    return apply_skill_statuses(effective_skills, target, rng, status_chance_multiplier=status_mult)


def _apply_final_damage_modifiers(
    actor: "Combatant",
    target: "Combatant",
    damage: float,
    *,
    round_priority: int,
    troop_damage_multiplier: float,
    enable_siege_damage_bonus: bool,
    enable_ranged_damage_reduction: bool,
    include_passive_true_damage: bool,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """共用同一末端数值链，暴击标记比较也计入减伤、软上限及最终取整。"""
    city_defense_multiplier = _city_defense_damage_multiplier(
        actor, target, enable_siege_damage_bonus=enable_siege_damage_bonus
    )
    if city_defense_multiplier != 1.0:
        damage = damage * city_defense_multiplier
    if actor.kind == "troop":
        damage *= troop_damage_multiplier
    damage = adjust_arena_coop_damage(actor, target, damage, battle_engine_version=battle_engine_version)
    if enable_ranged_damage_reduction:
        damage = _apply_ranged_damage_reduction(actor, target, round_priority, damage)
    if include_passive_true_damage:
        damage = _apply_passive_true_damage(actor, target, damage)
    return damage


def calculate_attack_damage(
    actor: "Combatant",
    target: "Combatant",
    skills: List[AttackSkill],
    rng: random.Random,
    *,
    round_priority: int,
    troop_attack_strength: int | None = None,
    troop_damage_multiplier: float = 1.0,
    enable_ranged_damage_reduction: bool = True,
    enable_siege_damage_bonus: bool = True,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
    damage_component: Literal["combined", "burst"] = "combined",
    direct_multiplier: float = 1.0,
) -> _DamageCalculation:
    """
    计算本次命中对目标造成的最终伤害。

    覆盖内容（与历史实现保持一致的顺序）：
    1) 计算有效攻击
    2) 计算目标防御（按小兵/门客、攻击者类型区分）
    3) 应用武艺技术影响（远程防御值、弓近战加成、刀系破甲与对剑增伤）
    4) 应用五行相克固定倍率
    5) 按战斗双方类型计算防御减伤（含软/硬上限）
    6) 伤害随机波动
    7) 暴击判定
    8) 技能伤害加成
    9) 先手回合调整 + 特定武艺倍率
    10) 双倍打击
    11) 状态惩罚（伤害降低）
    12) 门客对小兵/门客的最终倍率：普攻倍率 + 技能伤害独立倍率
    13) 非门客来源的城防相关最终伤害倍率与攻坚科技加成
    14) 远程直接减伤（不影响附加真伤）

    该函数不直接修改 actor/target 的血量或兵力，专注于"伤害数值"的计算。
    """
    attack_value: float = effective_attack_value(actor, target, troop_attack_strength=troop_attack_strength)

    defense_value = calculate_defense_value(actor, target, effective_defense_value)
    attack_value, defense_value = _apply_attack_and_defense_tech_effects(
        actor,
        target,
        round_priority,
        attack_value,
        defense_value,
        battle_engine_version=battle_engine_version,
    )
    attack_value = _apply_troop_counter_bonus(actor, target, attack_value)
    damage_reduction = calculate_damage_reduction(
        actor, target, defense_value, battle_engine_version=battle_engine_version
    )

    attack_multiplier = rng.uniform(DAMAGE_VARIANCE_MIN, DAMAGE_VARIANCE_MAX)
    base_damage = _calculate_base_damage(
        actor,
        target,
        attack_value,
        damage_reduction,
        attack_multiplier,
        battle_engine_version=battle_engine_version,
    )
    base_damage_without_crit = base_damage

    crit_chance = BASE_CRIT_CHANCE
    is_crit = rng.random() < crit_chance
    if is_crit:
        base_damage *= CRIT_DAMAGE_MULTIPLIER

    if damage_component != "burst":
        normal_attack_mult = get_wu_gang_normal_attack_multiplier(
            actor,
            battle_engine_version=battle_engine_version,
        )
        if normal_attack_mult != 1.0:
            base_damage *= normal_attack_mult
            base_damage_without_crit *= normal_attack_mult

    bonus = _skill_damage_bonus_with_suppression(
        skills,
        actor,
        target,
        battle_engine_version=battle_engine_version,
    )
    base_damage_value = base_damage
    total_damage_value = base_damage + bonus
    skill_base_multiplier = 1.0
    for skill in skills:
        if "damage_multiplier" in skill:
            multiplier = max(0.0, float(skill.get("damage_multiplier") or 0.0))
            total_damage_value *= multiplier
            skill_base_multiplier *= multiplier
        execute = (
            target.hp / max(1, target.max_hp) < skill["execute_hp_ratio_lt"]
            if "execute_hp_ratio_lt" in skill
            else "execute_hp_ratio" in skill and target.hp / max(1, target.max_hp) <= skill["execute_hp_ratio"]
        )
        if execute:
            multiplier = float(skill.get("execute_multiplier", 1.0))
            total_damage_value *= multiplier
            skill_base_multiplier *= multiplier

    is_double_strike = _roll_double_strike(actor, rng)
    base_damage_value = _apply_post_damage_modifiers(
        actor,
        target,
        skills,
        round_priority=round_priority,
        damage=base_damage_value,
        is_double_strike=is_double_strike,
        rng=rng,
        battle_engine_version=battle_engine_version,
    )
    if total_damage_value == base_damage:
        total_damage_value = base_damage_value
    else:
        total_damage_value = _apply_post_damage_modifiers(
            actor,
            target,
            skills,
            round_priority=round_priority,
            damage=total_damage_value,
            is_double_strike=is_double_strike,
            rng=rng,
            battle_engine_version=battle_engine_version,
        )

    skill_dr = intellect_skill_damage_reduction(target, battle_engine_version)
    troop_skill_mult = _guest_skill_vs_troop_multiplier(battle_engine_version)
    guest_skill_mult = guest_skill_vs_guest_multiplier(battle_engine_version)
    noncritical_burst_damage = None
    if damage_component == "burst":
        # 倍率和斩杀造成的额外伤害也属于技能增量，不能把普攻基础重复计入。
        damage = max(0.0, total_damage_value - base_damage_value)
        if target.kind == "troop":
            damage *= troop_skill_mult
        elif target.kind == "guest":
            damage *= guest_skill_mult * (1.0 - skill_dr)
        if battle_engine_version in GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS and is_crit:
            # 纯加法技能的基础暴击会在 total-base 中抵消；只给实际增加技能伤害的暴击标记。
            crit_increment = _apply_post_damage_modifiers(
                actor,
                target,
                skills,
                round_priority=round_priority,
                damage=(base_damage - base_damage_without_crit) * (skill_base_multiplier - 1.0),
                is_double_strike=is_double_strike,
                rng=rng,
                battle_engine_version=battle_engine_version,
            )
            noncritical_burst_damage = max(0.0, total_damage_value - base_damage_value - crit_increment)
            if target.kind == "troop":
                noncritical_burst_damage *= troop_skill_mult
            elif target.kind == "guest":
                noncritical_burst_damage *= guest_skill_mult * (1.0 - skill_dr)
    elif actor.kind == "guest" and target.kind == "troop":
        slaughter_mult = calculate_slaughter_multiplier(actor, target, battle_engine_version=battle_engine_version)
        if slaughter_mult == 1.0:
            damage = total_damage_value
        else:
            damage = base_damage_value * slaughter_mult + (total_damage_value - base_damage_value) * troop_skill_mult
    elif actor.kind == "guest" and target.kind == "guest":
        damage = _apply_guest_vs_guest_split_scaling(
            base_damage=base_damage_value,
            total_damage=total_damage_value,
            skill_damage_reduction=skill_dr,
            battle_engine_version=battle_engine_version,
        )
    elif target.kind == "troop":
        slaughter_mult = calculate_slaughter_multiplier(actor, target, battle_engine_version=battle_engine_version)
        damage = total_damage_value if slaughter_mult == 1.0 else total_damage_value * slaughter_mult
    else:
        damage = total_damage_value

    effective_direct_multiplier = direct_multiplier * resolve_xing_daorong_damage_multiplier(
        actor,
        target,
        skills,
        battle_engine_version=battle_engine_version,
    )
    include_passive_true_damage = damage_component != "burst"
    damage = _apply_final_damage_modifiers(
        actor,
        target,
        damage * effective_direct_multiplier,
        round_priority=round_priority,
        troop_damage_multiplier=troop_damage_multiplier,
        enable_siege_damage_bonus=enable_siege_damage_bonus,
        enable_ranged_damage_reduction=enable_ranged_damage_reduction,
        include_passive_true_damage=include_passive_true_damage,
        battle_engine_version=battle_engine_version,
    )
    # 辅助技能允许零伤害；普攻和历史混合攻击保留原有伤害下限。
    damage = max(0, int(damage)) if damage_component == "burst" else _finalize_damage(damage)
    if noncritical_burst_damage is not None:
        noncrit_final = _apply_final_damage_modifiers(
            actor,
            target,
            noncritical_burst_damage * effective_direct_multiplier,
            round_priority=round_priority,
            troop_damage_multiplier=troop_damage_multiplier,
            enable_siege_damage_bonus=enable_siege_damage_bonus,
            enable_ranged_damage_reduction=enable_ranged_damage_reduction,
            include_passive_true_damage=include_passive_true_damage,
            battle_engine_version=battle_engine_version,
        )
        is_crit = damage > max(0, int(noncrit_final))

    return _DamageCalculation(damage=damage, is_crit=is_crit, is_double_strike=is_double_strike)
