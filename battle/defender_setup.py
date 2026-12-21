from __future__ import annotations

from typing import Any

from core.exceptions import BattlePreparationError
from gameplay.services.missions_impl.enemy_guest_configs import EnemyGuestConfig, normalize_enemy_guest_configs


def _normalize_optional_mapping(raw: Any, *, contract_name: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    raise AssertionError(f"invalid {contract_name}: {raw!r}")


def _normalize_guest_configs(raw: Any) -> list[EnemyGuestConfig]:
    try:
        return normalize_enemy_guest_configs(raw)
    except AssertionError as exc:
        raise AssertionError(f"invalid battle defender guest_keys payload: {raw!r}") from exc


def _normalize_troop_loadout_input(raw: Any) -> dict[str, int] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    raise AssertionError(f"invalid battle defender troop_loadout payload: {raw!r}")


def build_defender_guest_and_loadout(
    *,
    defender_guests,
    defender_setup,
    defender_limit: int,
    fill_default_troops: bool,
    rng,
    now,
    defender_guest_level: int,
    defender_guest_bonuses: dict[str, float],
    defender_guest_skills: list[str] | None,
    is_live_guest_model_fn,
    recover_guest_hp_fn,
    build_guest_combatants_fn,
    build_named_ai_guests_fn,
    generate_ai_loadout_fn,
    normalize_troop_loadout_fn,
    build_ai_guests_fn,
    recover_live_guest_hp: bool = True,
):
    normalized_setup = _normalize_optional_mapping(
        defender_setup,
        contract_name="battle defender setup payload",
    )

    if defender_guests is not None:
        if len(defender_guests) > defender_limit:
            raise BattlePreparationError(f"防守阵容最多只能上阵 {defender_limit} 名门客")
        if recover_live_guest_hp:
            from guests.services.health import recover_guest_hp as default_recover_guest_hp
            from guests.services.health import recover_guests_hp_batch

            live_defenders = [
                guest
                for guest in defender_guests[:defender_limit]
                if is_live_guest_model_fn(guest) and getattr(guest, "pk", None)
            ]
            if live_defenders:
                if recover_guest_hp_fn is default_recover_guest_hp:
                    recover_guests_hp_batch(live_defenders, now=now)
                else:
                    for guest in live_defenders:
                        recover_guest_hp_fn(guest, now=now)
        defender_guests_comb = build_guest_combatants_fn(defender_guests, side="defender", limit=defender_limit)
        defender_loadout = normalize_troop_loadout_fn(
            _normalize_troop_loadout_input(normalized_setup.get("troop_loadout")),
            default_if_empty=fill_default_troops,
        )
        return defender_guests_comb, defender_loadout

    if normalized_setup:
        defender_guest_keys = _normalize_guest_configs(normalized_setup.get("guest_keys"))
        defender_templates = build_named_ai_guests_fn(
            defender_guest_keys,
            level=defender_guest_level,
            rng=rng,
        )
        defender_guests_comb = build_guest_combatants_fn(
            defender_templates,
            side="defender",
            limit=defender_limit,
            stat_bonuses=defender_guest_bonuses,
            override_skill_keys=defender_guest_skills,
        )
        multipliers_by_key = _normalize_optional_mapping(
            normalized_setup.get("guest_stat_multipliers"),
            contract_name="battle defender guest stat multipliers",
        )
        if multipliers_by_key:
            for combatant in defender_guests_comb:
                multipliers = _normalize_optional_mapping(
                    multipliers_by_key.get(combatant.template_key),
                    contract_name="battle defender guest stat multipliers entry",
                )
                hp_multiplier = multipliers.get("hp", 1)
                combatant.max_hp = int(combatant.max_hp * hp_multiplier)
                combatant.hp = int(combatant.hp * hp_multiplier)
                combatant.initial_hp = int(combatant.initial_hp * hp_multiplier)
                combatant.attack *= multipliers.get("attack", 1)
        defender_loadout = normalize_troop_loadout_fn(
            _normalize_troop_loadout_input(normalized_setup.get("troop_loadout")),
            default_if_empty=fill_default_troops,
        )
        return defender_guests_comb, defender_loadout

    defender_loadout = generate_ai_loadout_fn(rng)
    ai_guest_pool = build_ai_guests_fn(rng)
    defender_guests_comb = build_guest_combatants_fn(ai_guest_pool, side="defender", limit=defender_limit)
    return defender_guests_comb, defender_loadout
