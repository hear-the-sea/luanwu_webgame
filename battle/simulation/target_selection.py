"""
目标选择逻辑
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Callable

from battle.city_defense import WALL_INTERCEPT_CHANCE
from battle.random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    GUEST_TROOP_BALANCE_ENGINE_VERSIONS,
    TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS,
)
from battle.support_effects import (
    is_unit_untargetable,
    select_highest_agility_enemy_target,
    select_highest_attack_unsilenced_enemy_target,
    select_highest_defense_enemy_target,
    select_lowest_hp_enemy_target,
)
from battle.utils.status_effects import is_unit_silenced

from .constants import (
    PRIORITY_TARGET_WEIGHT,
    TROOP_COUNTERS,
    TROOP_SCREENING_CHANCE,
    V12_TROOP_TARGET_REFERENCE_FLOOR,
    V12_TROOP_TARGET_WEIGHT_EXPONENT,
)
from .qiannv import black_mountain_targets
from .types import AttackSkill, _SelectedAttackTargets
from .utils import alive

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant


def _active_attack_skills(skills: list[AttackSkill]) -> list[AttackSkill]:
    return [skill for skill in skills if str(skill.get("kind", "active")) == "active"]


def _resolve_target_priority(skill: AttackSkill) -> object:
    if "target_priority" in skill:
        return skill.get("target_priority")
    passive_config = skill.get("passive_config")
    if isinstance(passive_config, dict):
        active = passive_config.get("active")
        if isinstance(active, dict):
            return active.get("target_priority")
    return None


def _resolve_target_priority_chance(skill: AttackSkill) -> float:
    raw = skill.get("target_priority_chance")
    if raw is None:
        passive_config = skill.get("passive_config")
        if isinstance(passive_config, dict):
            active = passive_config.get("active")
            if isinstance(active, dict):
                raw = active.get("target_priority_chance")
    if raw is None:
        return 1.0
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return 1.0


def _target_weight(unit: "Combatant") -> float:
    modifiers = getattr(unit, "battle_modifiers", None)
    if not isinstance(modifiers, dict):
        return 1.0
    raw_weight = modifiers.get("target_weight_multiplier", 1.0)
    weight = 1.0 if raw_weight is None else float(raw_weight)
    return max(0.0, weight)


def _troop_strength_reference(opponents: list["Combatant"]) -> float | None:
    max_strength = 0
    has_living_troop = False
    for unit in opponents:
        if unit.kind == "troop" and unit.hp > 0:
            has_living_troop = True
            strength = int(getattr(unit, "troop_strength", 0) or 0)
            if strength > max_strength:
                max_strength = strength
    if not has_living_troop:
        return None
    return float(max(V12_TROOP_TARGET_REFERENCE_FLOOR, max_strength))


def _effective_target_weight(unit: "Combatant", troop_ref_strength: float | None = None) -> float:
    base = _target_weight(unit)
    if troop_ref_strength is None or unit.kind != "troop" or unit.hp <= 0 or base <= 0.0:
        return base
    strength = max(1, int(getattr(unit, "troop_strength", 0) or 0))
    ratio = min(1.0, strength / max(1.0, troop_ref_strength))
    if ratio >= 1.0:
        return base
    return base * (ratio**V12_TROOP_TARGET_WEIGHT_EXPONENT)


def _weighted_choice(
    units: list["Combatant"],
    rng: random.Random,
    *,
    troop_ref_strength: float | None = None,
) -> "Combatant":
    if not units:
        raise AssertionError("expected non-empty unit list")
    if len(units) == 1:
        return units[0]
    if troop_ref_strength is None and not any(getattr(unit, "battle_modifiers", None) for unit in units):
        return rng.choice(units)

    weights: list[float] | None = None
    first_weight: float | None = None
    for index, unit in enumerate(units):
        weight = _effective_target_weight(unit, troop_ref_strength)
        if weights is None:
            if first_weight is None:
                first_weight = weight
                continue
            if weight == first_weight:
                continue
            weights = [first_weight] * index
        weights.append(weight)

    if weights is None:
        return rng.choice(units)

    total = sum(weights)
    if total <= 0:
        return rng.choice(units)

    cursor = rng.random() * total
    running = 0.0
    for unit, weight in zip(units, weights):
        running += weight
        if cursor < running:
            return unit
    return units[-1]


def _weighted_sample_without_replacement(
    units: list["Combatant"],
    count: int,
    rng: random.Random,
    *,
    troop_ref_strength: float | None = None,
) -> list["Combatant"]:
    if count <= 0 or not units:
        return []
    if len(units) <= count:
        return list(units)
    first_weight = _effective_target_weight(units[0], troop_ref_strength)
    if all(_effective_target_weight(unit, troop_ref_strength) == first_weight for unit in units[1:]):
        pool = list(units)
        rng.shuffle(pool)
        return pool[:count]

    pool = list(units)
    selected: list["Combatant"] = []
    for _ in range(count):
        chosen = _weighted_choice(pool, rng, troop_ref_strength=troop_ref_strength)
        selected.append(chosen)
        pool.remove(chosen)
    return selected


def is_ranged_attack(actor: "Combatant", round_priority: int) -> bool:
    """判断是否为远程攻击（弓箭手在先攻/先锋回合视为远程攻击）"""
    if actor.troop_class != "gong":
        return False
    # 弓箭手在先锋回合(-2)和先攻回合(-1)视为远程攻击
    return round_priority < 0


def _select_target_without_screening(
    actor: "Combatant",
    opponents: list["Combatant"],
    rng: random.Random,
    *,
    troop_ref_strength: float | None = None,
) -> "Combatant":
    """
    加权概率选择攻击目标。

    护院优先攻击克制的敌方兵种（五行相克），门客优先攻击敌方门客。
    通过 PRIORITY_TARGET_WEIGHT 权重平衡策略性和随机性；
    版本 12 起同时按护院兵力体量温和加权，避免极少兵力炮灰不成比例吸伤。
    """
    priority_targets: list["Combatant"] = []
    priority_weight = PRIORITY_TARGET_WEIGHT

    if actor.side == "attacker":
        wall_targets = [
            unit
            for unit in opponents
            if unit.kind == "city_defense"
            and unit.template_key == "wall"
            and float(getattr(unit, "battle_modifiers", {}).get("wall_intercept_chance", WALL_INTERCEPT_CHANCE) or 0.0)
            > 0
        ]
        if wall_targets:
            intercept_chance = float(
                wall_targets[0].battle_modifiers.get("wall_intercept_chance", WALL_INTERCEPT_CHANCE) or 0.0
            )
            if rng.random() < max(0.0, min(1.0, intercept_chance)):
                return _weighted_choice(wall_targets, rng, troop_ref_strength=troop_ref_strength)

    # 护院：优先攻击克制的兵种
    if actor.kind == "troop":
        counter_class = TROOP_COUNTERS.get(actor.troop_class)
        if counter_class:
            if all(unit.troop_class == counter_class for unit in opponents):
                priority_targets = opponents
            else:
                priority_targets = [unit for unit in opponents if unit.troop_class == counter_class]
            if priority_targets and troop_ref_strength is not None:
                counter_strength = sum(
                    max(0, int(getattr(unit, "troop_strength", 0) or 0)) for unit in priority_targets
                )
                counter_ratio = min(1.0, max(1, counter_strength) / max(1.0, troop_ref_strength))
                if counter_ratio < 1.0:
                    priority_weight = PRIORITY_TARGET_WEIGHT * (counter_ratio**V12_TROOP_TARGET_WEIGHT_EXPONENT)

    # 门客：优先攻击敌方门客
    elif actor.kind == "guest":
        if all(unit.kind == "guest" for unit in opponents):
            priority_targets = opponents
        else:
            priority_targets = [unit for unit in opponents if unit.kind == "guest"]

    # 加权概率判定
    if priority_targets and rng.random() < priority_weight:
        return _weighted_choice(priority_targets, rng, troop_ref_strength=troop_ref_strength)

    # 无优先目标或随机判定：按目标权重选择
    return _weighted_choice(opponents, rng, troop_ref_strength=troop_ref_strength)


def select_target_with_priority(
    actor: "Combatant",
    opponents: list["Combatant"],
    rng: random.Random,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "Combatant":
    """先按原规则选敌；版本 5 起存活护院有 75% 概率掩护己方门客，版本 12 起按护院体量温和加权。"""
    selectable = [
        unit
        for unit in opponents
        if not is_unit_untargetable(unit, ally_team=opponents, battle_engine_version=battle_engine_version)
    ]
    if selectable:
        opponents = selectable
    troop_ref_strength = (
        _troop_strength_reference(opponents)
        if battle_engine_version in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
        else None
    )
    target = _select_target_without_screening(actor, opponents, rng, troop_ref_strength=troop_ref_strength)
    if (
        battle_engine_version in GUEST_TROOP_BALANCE_ENGINE_VERSIONS
        and actor.kind == "troop"
        and target.kind == "guest"
    ):
        screening_troops = [unit for unit in opponents if unit.kind == "troop" and unit.hp > 0]
        if screening_troops and rng.random() < TROOP_SCREENING_CHANCE:
            return _select_target_without_screening(
                actor,
                screening_troops,
                rng,
                troop_ref_strength=troop_ref_strength,
            )
    return target


def select_attack_targets(
    actor: "Combatant",
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    rng: random.Random,
    trigger_attack_skills_fn: Callable[["Combatant", random.Random], list[AttackSkill]],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> _SelectedAttackTargets | None:
    """
    选择本次行动的攻击目标（含多目标技能的扩展目标）。

    目标选择规则：
    - 先根据阵营选择存活的对手列表。
    - 优先目标选择由 `select_target_with_priority()` 决定：
      - 护院优先选择五行克制兵种；
      - 门客优先选择敌方门客；
      - 通过 `PRIORITY_TARGET_WEIGHT` 在"策略性"和"随机性"之间做权衡。
    - 随后触发技能，读取技能的 `targets` 字段决定最大目标数；扩展目标从剩余对手中抽取
      （版本 12 起按护院体量温和加权，旧版本保持均匀随机）。

    返回：
    - 若无可攻击目标，返回 None（调用方需负责设置 `has_acted_this_round` 等结算字段）。
    - 否则返回 (engaged_targets, skills) 元组。
    """
    opposing_team = defender_team if actor.side == "attacker" else attacker_team
    opponents = [
        unit
        for unit in alive(opposing_team)
        if not is_unit_untargetable(unit, ally_team=opposing_team, battle_engine_version=battle_engine_version)
    ]
    if not opponents:
        return None

    use_v12_weights = battle_engine_version in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    troop_ref_strength = _troop_strength_reference(opponents) if use_v12_weights else None

    # 关键：保持 RNG 消耗顺序——先选主目标，再触发技能（历史实现依赖此顺序保证可复现）
    primary_target = select_target_with_priority(actor, opponents, rng, battle_engine_version=battle_engine_version)
    skills = _active_attack_skills(trigger_attack_skills_fn(actor, rng))
    target_priorities = {_resolve_target_priority(skill) for skill in skills}
    if "lowest_hp_ratio" in target_priorities:
        primary_target = min(opponents, key=lambda unit: unit.hp / max(1, unit.max_hp))
    elif "lowest_hp_guest" in target_priorities:
        selected = select_lowest_hp_enemy_target(opponents, battle_engine_version=battle_engine_version)
        if selected is not None:
            primary_target = selected
    elif "highest_defense_guest" in target_priorities:
        selected = select_highest_defense_enemy_target(opponents, battle_engine_version=battle_engine_version)
        if selected is not None:
            primary_target = selected
    elif "highest_attack_unsilenced_guest" in target_priorities:
        selected = select_highest_attack_unsilenced_enemy_target(opponents, battle_engine_version=battle_engine_version)
        if selected is not None:
            primary_target = selected
    elif "highest_agility" in target_priorities:
        agility_chance = max(
            (
                _resolve_target_priority_chance(skill)
                for skill in skills
                if _resolve_target_priority(skill) == "highest_agility"
            ),
            default=1.0,
        )
        if agility_chance >= 1.0 or rng.random() < agility_chance:
            selected = select_highest_agility_enemy_target(opponents, battle_engine_version=battle_engine_version)
            if selected is not None:
                primary_target = selected
    if len(opponents) == 1:
        # 按本次选目标时的存活敌人数判定，不修改原始技能或在命中途中切换倍率。
        skills = [
            (
                {**skill, "damage_multiplier": skill["single_target_damage_multiplier"]}
                if "single_target_damage_multiplier" in skill
                else skill
            )
            for skill in skills
        ]

    multi_targets = max(1, max(int(skill.get("targets", 1)) for skill in skills) if skills else 1)
    city_defense_targets = 1
    modifiers = getattr(actor, "battle_modifiers", None)
    if isinstance(modifiers, dict):
        city_defense_targets = int(modifiers.get("city_defense_attack_targets", 1) or 1)
    multi_targets = max(multi_targets, city_defense_targets)
    if actor.template_key == "task_qn_black":
        multi_targets = max(multi_targets, black_mountain_targets(actor))
    engaged_targets = [primary_target]

    available_opponents = [unit for unit in opponents if unit is not primary_target]
    extra_needed = multi_targets - 1
    if "highest_attack_unsilenced_guest" in target_priorities and extra_needed > 0 and available_opponents:
        unsilenced_guests = [
            unit
            for unit in available_opponents
            if unit.kind == "guest" and not is_unit_silenced(unit, include_pending=True)
        ]
        silenced_guests = [
            unit
            for unit in available_opponents
            if unit.kind == "guest" and is_unit_silenced(unit, include_pending=True)
        ]
        other_units = [unit for unit in available_opponents if unit.kind != "guest"]
        for bucket in (unsilenced_guests, silenced_guests, other_units):
            if extra_needed <= 0 or not bucket:
                continue
            if use_v12_weights and troop_ref_strength is not None:
                picked = _weighted_sample_without_replacement(
                    bucket, extra_needed, rng, troop_ref_strength=troop_ref_strength
                )
            else:
                pool = list(bucket)
                rng.shuffle(pool)
                picked = pool[:extra_needed]
            engaged_targets.extend(picked)
            extra_needed -= len(picked)
    elif use_v12_weights and troop_ref_strength is not None and extra_needed > 0 and available_opponents:
        engaged_targets.extend(
            _weighted_sample_without_replacement(
                available_opponents,
                extra_needed,
                rng,
                troop_ref_strength=troop_ref_strength,
            )
        )
    else:
        rng.shuffle(available_opponents)
        for extra in available_opponents[:extra_needed]:
            engaged_targets.append(extra)

    return _SelectedAttackTargets(engaged_targets=engaged_targets, skills=skills)
