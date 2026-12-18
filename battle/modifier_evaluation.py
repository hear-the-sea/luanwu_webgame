"""Pure modifier-based damage adjustment and reflection evaluation."""

from __future__ import annotations

from typing import Any

from .combatants_pkg.core import BattleModifiers
from .random_context import CURRENT_BATTLE_ENGINE_VERSION
from .support_effects import apply_support_incoming_damage, apply_support_outgoing_damage


def _combat_modifiers(unit: Any) -> BattleModifiers:
    modifiers = getattr(unit, "battle_modifiers", None)
    if isinstance(modifiers, dict):
        return modifiers
    modifiers = {}
    setattr(unit, "battle_modifiers", modifiers)
    return modifiers


def _multiplier_from_sources(modifiers: BattleModifiers, *, flat_key: str, sources_key: str) -> float:
    sources = modifiers.get(sources_key)
    if isinstance(sources, dict) and sources:
        total = 1.0
        for value in sources.values():
            total *= 1.0 if value is None else float(value)
        return total
    flat_value = modifiers.get(flat_key, 1.0)
    return 1.0 if flat_value is None else float(flat_value)


def _apply_softcap_once(damage: float, payload: dict[str, Any]) -> float:
    threshold = int(payload.get("threshold", 0) or 0)
    raw_ratio = payload.get("overflow_ratio", 1.0)
    overflow_ratio = 1.0 if raw_ratio is None else float(raw_ratio)
    if threshold <= 0 or damage <= threshold:
        return damage
    return threshold + (damage - threshold) * overflow_ratio


def _apply_softcaps(damage: float, modifiers: BattleModifiers) -> float:
    sources = modifiers.get("burst_softcap_sources")
    if isinstance(sources, dict) and sources:
        adjusted_values = [damage]
        for payload in sources.values():
            if not isinstance(payload, dict):
                continue
            adjusted_values.append(_apply_softcap_once(damage, payload))
        return min(adjusted_values)
    return damage


def adjust_arena_coop_damage(
    actor: Any,
    target: Any,
    damage: float,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    if damage <= 0:
        return 0.0

    actor_modifiers = _combat_modifiers(actor)
    target_modifiers = _combat_modifiers(target)

    adjusted = damage * _multiplier_from_sources(
        actor_modifiers,
        flat_key="outgoing_damage_multiplier",
        sources_key="outgoing_damage_multiplier_sources",
    )
    adjusted = apply_support_outgoing_damage(actor, target, adjusted)
    adjusted = _apply_softcaps(adjusted, target_modifiers)

    incoming_mult = _multiplier_from_sources(
        target_modifiers,
        flat_key="incoming_damage_multiplier",
        sources_key="incoming_damage_multiplier_sources",
    )
    adjusted = adjusted * incoming_mult
    adjusted = apply_support_incoming_damage(
        target,
        adjusted,
        existing_incoming_multiplier=incoming_mult,
        actor=actor,
        battle_engine_version=battle_engine_version,
    )
    return adjusted


def get_arena_coop_reflect_values(target: Any) -> tuple[float, float]:
    modifiers = _combat_modifiers(target)
    reflect_ratio = float(modifiers.get("reflect_ratio", 0.0) or 0.0)
    reflect_cap = float(modifiers.get("reflect_cap", 0) or 0)
    return reflect_ratio, reflect_cap
