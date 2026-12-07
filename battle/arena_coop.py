from __future__ import annotations

from typing import Any

from core.config import GUEST

from .combatants_pkg.core import BattleModifiers

ARENA_COOP_BOSS_TEMPLATE_KEY = "arena_gl_top_zhang_wuji_boss"
ARENA_COOP_YANG_XIAO_TEMPLATE_KEY = "arena_gl_top_yang_xiao_guard"
ARENA_COOP_WEI_YIXIAO_TEMPLATE_KEY = "arena_gl_top_wei_yixiao_guard"
ARENA_COOP_FIVE_FLAGS_FRONT_TEMPLATE_KEY = "arena_gl_top_five_flags_elite_front"
ARENA_COOP_FIVE_FLAGS_REAR_TEMPLATE_KEY = "arena_gl_top_five_flags_elite_rear"

ARENA_COOP_FIVE_FLAGS_TEMPLATE_KEYS = {
    ARENA_COOP_FIVE_FLAGS_FRONT_TEMPLATE_KEY,
    ARENA_COOP_FIVE_FLAGS_REAR_TEMPLATE_KEY,
}
ARENA_COOP_GUARD_TEMPLATE_KEYS = {
    ARENA_COOP_YANG_XIAO_TEMPLATE_KEY,
    ARENA_COOP_WEI_YIXIAO_TEMPLATE_KEY,
    *ARENA_COOP_FIVE_FLAGS_TEMPLATE_KEYS,
}

ARENA_COOP_ENEMY_FINAL_STATS: dict[str, dict[str, int]] = {
    ARENA_COOP_BOSS_TEMPLATE_KEY: {
        "level": 85,
        "force": 1339,
        "intellect": 950,
        "defense_stat": 670,
        "agility": 300,
        "luck": 160,
        "final_hp": 178200,
    },
    ARENA_COOP_YANG_XIAO_TEMPLATE_KEY: {
        "level": 85,
        "force": 979,
        "intellect": 720,
        "defense_stat": 536,
        "agility": 240,
        "luck": 115,
        "final_hp": 148500,
    },
    ARENA_COOP_WEI_YIXIAO_TEMPLATE_KEY: {
        "level": 85,
        "force": 906,
        "intellect": 530,
        "defense_stat": 484,
        "agility": 310,
        "luck": 130,
        "final_hp": 148500,
    },
    ARENA_COOP_FIVE_FLAGS_FRONT_TEMPLATE_KEY: {
        "level": 85,
        "force": 700,
        "intellect": 380,
        "defense_stat": 440,
        "agility": 190,
        "luck": 100,
        "final_hp": 108000,
    },
    ARENA_COOP_FIVE_FLAGS_REAR_TEMPLATE_KEY: {
        "level": 85,
        "force": 650,
        "intellect": 420,
        "defense_stat": 440,
        "agility": 200,
        "luck": 100,
        "final_hp": 108000,
    },
}

ARENA_COOP_PHASE_MESSAGES = {
    2: "圣火升腾，张无忌踏入二阶段",
    3: "圣火狂势彻底爆发，张无忌踏入三阶段",
}
ARENA_COOP_GUARD_STATE_KEYS = {
    "arena_coop_boss_alive",
    "arena_coop_phase_1",
    "arena_coop_phase_2_plus",
}


def _template_key(value: Any) -> str:
    return str(getattr(value, "template_key", "") or getattr(getattr(value, "template", None), "key", "") or "").strip()


def is_arena_coop_enemy_template(template_key: str) -> bool:
    return str(template_key or "").strip() in ARENA_COOP_ENEMY_FINAL_STATS


def configure_arena_coop_enemy_guest(guest: Any) -> bool:
    template_key = _template_key(guest)
    profile = ARENA_COOP_ENEMY_FINAL_STATS.get(template_key)
    if not profile:
        return False

    setattr(guest, "level", int(profile["level"]))
    setattr(guest, "force", int(profile["force"]))
    setattr(guest, "intellect", int(profile["intellect"]))
    setattr(guest, "defense_stat", int(profile["defense_stat"]))
    setattr(guest, "agility", int(profile["agility"]))
    setattr(guest, "luck", int(profile["luck"]))

    template = getattr(guest, "template", None)
    base_hp = int(getattr(template, "base_hp", 0) or 0)
    defense_stat = int(profile["defense_stat"])
    final_hp = int(profile["final_hp"])
    from guests.guest_rules import compute_guest_level_hp_bonus

    # 联合作战首领使用显式的最终血量预算，包含等级带来的生命。
    hp_bonus = max(
        0,
        final_hp
        - base_hp
        - defense_stat * int(GUEST.DEFENSE_TO_HP_MULTIPLIER)
        - compute_guest_level_hp_bonus(
            guest.level,
            archetype=str(getattr(guest, "archetype", "") or getattr(template, "archetype", "") or ""),
        ),
    )
    setattr(guest, "hp_bonus", hp_bonus)
    setattr(guest, "current_hp", final_hp)
    return True


def _combat_state(unit: Any) -> dict[str, Any]:
    state = getattr(unit, "battle_state", None)
    if isinstance(state, dict):
        return state
    state = {}
    setattr(unit, "battle_state", state)
    return state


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


def _clear_arena_coop_guard_state(unit: Any) -> None:
    state = _combat_state(unit)
    for key in ARENA_COOP_GUARD_STATE_KEYS:
        state.pop(key, None)


def _has_action_before_heal_passive(unit: Any) -> bool:
    for skill in getattr(unit, "skills", []) or []:
        if str(skill.get("kind") or "") != "passive":
            continue
        config = skill.get("passive_config") or {}
        for trigger in config.get("triggers") or []:
            if str(trigger.get("timing") or "") != "action_before":
                continue
            for effect in trigger.get("effects") or []:
                if str(effect.get("type") or "") == "heal_ratio":
                    return True
    return False


def _resolve_boss_phase(boss: Any) -> int:
    if getattr(boss, "max_hp", 0) <= 0:
        return 1
    ratio = float(getattr(boss, "hp", 0) or 0) / float(getattr(boss, "max_hp", 1) or 1)
    if ratio <= 0.45:
        return 3
    if ratio <= 0.75:
        return 2
    return 1


def sync_arena_coop_combat_state(
    attacker_team: list[Any], defender_team: list[Any], round_no: int
) -> list[dict[str, Any]]:
    from .modifier_lifecycle import clear_round_and_action_modifiers

    del attacker_team, round_no

    defenders = [unit for unit in defender_team if is_arena_coop_enemy_template(_template_key(unit))]
    if not defenders:
        return []

    for unit in defenders:
        clear_round_and_action_modifiers(unit)
        _clear_arena_coop_guard_state(unit)

    boss = next((unit for unit in defenders if _template_key(unit) == ARENA_COOP_BOSS_TEMPLATE_KEY), None)
    if boss is None or getattr(boss, "hp", 0) <= 0:
        return []

    alive_guards = [unit for unit in defenders if unit is not boss and getattr(unit, "hp", 0) > 0]
    phase = _resolve_boss_phase(boss)

    boss_state = _combat_state(boss)
    previous_phase = boss_state.get("arena_coop_phase")
    boss_state["arena_coop_phase"] = phase

    for guard in alive_guards:
        guard_state = _combat_state(guard)
        guard_state["arena_coop_boss_alive"] = True
        if phase == 1:
            guard_state["arena_coop_phase_1"] = True
        else:
            guard_state["arena_coop_phase_2_plus"] = True

    if previous_phase is None or int(previous_phase) >= phase:
        return []

    return [
        {
            "actor": getattr(boss, "name", "张无忌"),
            "side": getattr(boss, "side", "defender"),
            "status": "phase_shift",
            "message": ARENA_COOP_PHASE_MESSAGES[phase],
        }
    ]


def try_trigger_arena_coop_pre_action_heal(actor: Any) -> dict[str, Any] | None:
    from .simulation.report_state import snapshot_unit_state

    if getattr(actor, "hp", 0) <= 0:
        return None
    if _has_action_before_heal_passive(actor):
        return None

    modifiers = _combat_modifiers(actor)
    heal_ratio = float(modifiers.get("self_heal_ratio_on_action", 0.0) or 0.0)
    if heal_ratio <= 0:
        return None

    max_hp = int(getattr(actor, "max_hp", 0) or 0)
    current_hp = int(getattr(actor, "hp", 0) or 0)
    missing_hp = max(0, max_hp - current_hp)
    if missing_hp <= 0:
        return None

    healed = max(1, int(max_hp * heal_ratio))
    healed = min(healed, missing_hp)
    actor.hp = current_hp + healed
    return {
        "unit": getattr(actor, "name", "张无忌"),
        "side": getattr(actor, "side", "defender"),
        "healed": healed,
        "new_hp": actor.hp,
        "effect": "九阳护体",
        "unit_state": snapshot_unit_state(actor),
    }


def adjust_arena_coop_damage(actor: Any, target: Any, damage: float) -> float:
    from .support_effects import apply_support_incoming_damage, apply_support_outgoing_damage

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
    adjusted = apply_support_incoming_damage(target, adjusted, existing_incoming_multiplier=incoming_mult)
    return adjusted


def get_arena_coop_reflect_values(target: Any) -> tuple[float, float]:
    modifiers = _combat_modifiers(target)
    reflect_ratio = float(modifiers.get("reflect_ratio", 0.0) or 0.0)
    reflect_cap = float(modifiers.get("reflect_cap", 0) or 0)
    return reflect_ratio, reflect_cap
