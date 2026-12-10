"""
Troop combatant builder.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Dict, List, Optional

from battle.troops import default_troop_loadout, load_troop_templates
from core.game_data.cavalry import CAVALRY_PREEMPT_PRIORITY

from .core import Combatant
from .tech_effects import build_tech_effects
from .troop_device_bonuses import (
    TroopStatBonuses,
    apply_troop_device_bonus,
    apply_troop_device_bonus_decimal,
    has_troop_device_stat_bonus,
)


def normalize_troop_loadout(
    loadout: Dict[str, int] | None,
    *,
    default_if_empty: bool = True,
) -> Dict[str, int]:
    templates = load_troop_templates()
    if not templates:
        return {}
    if not loadout:
        return default_troop_loadout() if default_if_empty else {}
    normalized: Dict[str, int] = {}
    for key in templates.keys():
        value = int(loadout.get(key, 0) or 0)
        normalized[key] = max(0, value)
    if not any(normalized.values()):
        return default_troop_loadout() if default_if_empty else {}
    return normalized


def build_troop_combatants(
    loadout: Dict[str, int],
    side: str,
    manor=None,
    tech_levels: Optional[Dict[str, int]] = None,
    device_bonuses: TroopStatBonuses | None = None,
    all_troop_device_bonuses: Mapping[str, Mapping[str, Any]] | None = None,
) -> List[Combatant]:
    """
    Build troop combatant list.

    Args:
        loadout: Troop config {troop_key: count}
        side: Side ("attacker" or "defender")
        manor: Manor instance (optional, for tech bonuses)
        tech_levels: Optional tech levels dict (for enemy)

    Returns:
        Troop combatant list
    """
    if not loadout or not any(count > 0 for count in loadout.values()):
        return []

    from core.game_data.technology import get_troop_class_for_key, get_troop_stat_bonuses_from_levels

    templates = load_troop_templates()
    troops: List[Combatant] = []

    effective_levels = dict(tech_levels or {})
    if tech_levels is None and manor is not None:
        effective_levels.update({t.tech_key: t.level for t in manor.technologies.all()})
    # 帮会兵种科技仅作用于嗜血铁骑（wolf_*），普通战斗未出征铁骑时跳过帮会科技查询。
    if manor is not None and int(loadout.get("bloodthirsty_cavalry") or 0) > 0:
        from guilds.services.technology import get_manor_guild_troop_tech_levels

        for tech_key, level in get_manor_guild_troop_tech_levels(manor).items():
            effective_levels.setdefault(tech_key, level)

    for key, count in loadout.items():
        if count <= 0:
            continue
        definition = templates.get(key)
        if not definition:
            continue

        troop_class = get_troop_class_for_key(key) or ""

        bonuses: Dict[str, float] = {}
        if effective_levels is not None:
            bonuses = get_troop_stat_bonuses_from_levels(effective_levels, key)

        base_attack = apply_troop_device_bonus(
            base_value=definition.get("base_attack", 30),
            troop_class=troop_class,
            stat="attack",
            device_bonuses=device_bonuses,
            all_troop_device_bonuses=all_troop_device_bonuses,
        )
        base_defense = apply_troop_device_bonus(
            base_value=definition.get("base_defense", 20),
            troop_class=troop_class,
            stat="defense",
            device_bonuses=device_bonuses,
            all_troop_device_bonuses=all_troop_device_bonuses,
        )
        # Device bonuses intentionally never affect agility/turn order.
        base_agility = definition.get("speed_bonus", 0)

        attack_mult = 1.0 + bonuses.get("attack", 0)
        defense_mult = 1.0 + bonuses.get("defense", 0)
        hp_mult = 1.0 + bonuses.get("hp", 0)
        agility_mult = 1.0 + bonuses.get("agility", 0)

        # Keep fractional unit stats until the aggregate combat calculation.
        # This lets low-base-value device and technology bonuses affect a full troop group.
        unit_attack = base_attack * attack_mult
        unit_defense = base_defense * defense_mult
        has_device_hp_bonus = has_troop_device_stat_bonus(
            troop_class=troop_class,
            stat="hp",
            device_bonuses=device_bonuses,
            all_troop_device_bonuses=all_troop_device_bonuses,
        )
        # HP is stateful: use decimal math for the new device path, then truncate once
        # at the group boundary. Keep the legacy no-device path byte-for-byte stable.
        if has_device_hp_bonus:
            base_hp_decimal = apply_troop_device_bonus_decimal(
                base_value=definition.get("base_hp", 80),
                troop_class=troop_class,
                stat="hp",
                device_bonuses=device_bonuses,
                all_troop_device_bonuses=all_troop_device_bonuses,
            )
            hp_tech_bonus = round(float(bonuses.get("hp", 0)), 12)
            unit_hp_decimal = base_hp_decimal * (1 + Decimal(str(hp_tech_bonus)))
            unit_hp = float(unit_hp_decimal)
            hp = max(1, int(unit_hp_decimal * count))
        else:
            unit_hp = definition.get("base_hp", 80) * hp_mult
            hp = max(1, int(unit_hp * count))
        agility = base_agility * agility_mult

        attack = unit_attack * count
        defense = unit_defense * count

        tech_effects_dict: Dict[str, float] = {}
        if troop_class:
            tech_effects_dict = build_tech_effects(troop_class, tech_levels=effective_levels or {})

        priority = int(definition["priority"])

        if key == "bloodthirsty_cavalry":
            priority = CAVALRY_PREEMPT_PRIORITY

        if troop_class == "jian" and tech_effects_dict.get("preemptive_damage", 0) > 0:
            priority = -1

        if troop_class == "gong" and tech_effects_dict.get("extra_range_damage", 0) > 0:
            priority = -2

        skills = _bloodthirsty_cavalry_skills(effective_levels, key)

        troops.append(
            Combatant(
                name=definition["label"],
                attack=attack,
                defense=defense,
                hp=hp,
                max_hp=hp,
                side=side,
                rarity="troop",
                luck=30,
                agility=agility,
                priority=priority,
                kind="troop",
                troop_strength=count,
                initial_troop_strength=count,
                initial_hp=hp,
                unit_attack=unit_attack,
                unit_defense=unit_defense,
                unit_hp=unit_hp,
                template_key=key,
                skills=skills,
                troop_class=troop_class,
                tech_effects=tech_effects_dict,
            )
        )
    return troops


def _bloodthirsty_cavalry_skills(tech_levels: dict[str, int], troop_key: str) -> list[dict]:
    if troop_key != "bloodthirsty_cavalry":
        return []
    from core.game_data.cavalry import (
        CAVALRY_BERSERK_CHANCE_PER_LEVEL,
        CAVALRY_BERSERK_MAX_LEVEL,
        CAVALRY_BERSERK_MULTI_DAMAGE_MULTIPLIER,
        CAVALRY_BERSERK_SINGLE_DAMAGE_MULTIPLIER,
    )

    level = max(0, min(CAVALRY_BERSERK_MAX_LEVEL, int(tech_levels.get("wolf_berserk", 0) or 0)))
    if level <= 0:
        return []
    return [
        {
            "name": "铁骑冲阵",
            "kind": "active",
            "targets": 2,
            "trigger_chance": CAVALRY_BERSERK_CHANCE_PER_LEVEL * level,
            "damage_multiplier": CAVALRY_BERSERK_MULTI_DAMAGE_MULTIPLIER,
            "single_target_damage_multiplier": CAVALRY_BERSERK_SINGLE_DAMAGE_MULTIPLIER,
        }
    ]
