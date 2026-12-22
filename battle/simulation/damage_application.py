"""
伤害应用逻辑
"""

from __future__ import annotations

import random
from contextlib import contextmanager
from math import ceil
from typing import TYPE_CHECKING, Any, Iterator, cast

from ..combat_math import effective_attack_value, troop_unit_hp
from ..modifier_evaluation import get_arena_coop_reflect_values
from ..random_context import CURRENT_BATTLE_ENGINE_VERSION, DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS
from .types import _DamageApplication, _UnitDamageApplication

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant


_SWORD_REFLECT_PRE_HIT_HP_CAP_RATIO = 1.20
_SPEAR_COUNTER_MAX_STRENGTH = 1000
_DEFERRED_QIANG_WANG_COUNTERS_KEY = "_deferred_qiang_wang_counters"
_QIANG_WANG_COUNTER_ATTEMPTS_KEY = "_qiang_wang_counter_attempts"
_ACTION_COUNTER_ATTEMPTS_KEY = "_action_counter_attempts"


@contextmanager
def action_counter_attempts(actor: "Combatant") -> Iterator[dict[tuple[int, str], int]]:
    """限制单次主动行动内对同一目标同一被动反击来源的判定次数。"""
    attempts: dict[tuple[int, str], int] = {}
    state = actor.battle_state
    existed = _ACTION_COUNTER_ATTEMPTS_KEY in state
    previous = state.get(_ACTION_COUNTER_ATTEMPTS_KEY)
    state[_ACTION_COUNTER_ATTEMPTS_KEY] = attempts
    try:
        yield attempts
    finally:
        if existed:
            state[_ACTION_COUNTER_ATTEMPTS_KEY] = previous
        else:
            state.pop(_ACTION_COUNTER_ATTEMPTS_KEY, None)


def _claim_action_counter_attempt(
    actor: "Combatant",
    target: "Combatant",
    source_key: str,
    max_per_action: int | None,
) -> bool:
    if max_per_action is None:
        return True
    state = getattr(actor, "battle_state", None)
    if not isinstance(state, dict):
        return True
    tracker = state.get(_ACTION_COUNTER_ATTEMPTS_KEY)
    if not isinstance(tracker, dict):
        return True
    attempt_key = (id(target), source_key)
    used = int(tracker.get(attempt_key, 0) or 0)
    if used >= max_per_action:
        return False
    tracker[attempt_key] = used + 1
    return True


@contextmanager
def defer_qiang_wang_counters(actor: "Combatant") -> Iterator[list["Combatant"]]:
    """仅在本次行动中收集受击枪王，避免技能、普攻和分队逐段反击。"""
    pending: list["Combatant"] = []
    state = actor.battle_state
    existed = _DEFERRED_QIANG_WANG_COUNTERS_KEY in state
    previous = state.get(_DEFERRED_QIANG_WANG_COUNTERS_KEY)
    state[_DEFERRED_QIANG_WANG_COUNTERS_KEY] = pending
    try:
        yield pending
    finally:
        if existed:
            state[_DEFERRED_QIANG_WANG_COUNTERS_KEY] = previous
        else:
            state.pop(_DEFERRED_QIANG_WANG_COUNTERS_KEY, None)


def _claim_qiang_wang_counter_attempt(actor: "Combatant", target: "Combatant") -> bool:
    """身份仅用于战斗内比较，不写入战报；同名或同模板单位不会共享次数。"""
    round_no = target.current_round
    attempts = target.battle_state.get(_QIANG_WANG_COUNTER_ATTEMPTS_KEY)
    if not isinstance(attempts, dict) or attempts.get("round") != round_no:
        attempts = {"round": round_no, "actors": set()}
        target.battle_state[_QIANG_WANG_COUNTER_ATTEMPTS_KEY] = attempts
    actor_id = id(actor)
    if actor_id in attempts["actors"]:
        return False
    # 失败也消耗本回合机会，不能在后续追加攻击中再次掷反击概率。
    attempts["actors"].add(actor_id)
    return True


def _normalize_non_negative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(cast(Any, value)))
    except (TypeError, ValueError):
        return 0


def _finalize_damage(value: int | float) -> int:
    """Convert damage to an integer only when it reaches the HP state boundary."""

    return _normalize_non_negative_int(value)


def _strength_for_hp(unit: "Combatant", hp: int, troop_unit_hp_fn) -> int:
    if unit.kind != "troop" or hp <= 0:
        return 0
    per_unit_hp = troop_unit_hp_fn(unit)
    initial_strength = _normalize_non_negative_int(getattr(unit, "initial_troop_strength", 0))
    derived_strength = ceil(hp / per_unit_hp)
    return min(initial_strength, derived_strength) if initial_strength > 0 else derived_strength


def _snapshot_zero_damage(unit: "Combatant", troop_unit_hp_fn) -> _UnitDamageApplication:
    maximum_hp = _normalize_non_negative_int(getattr(unit, "max_hp", 0))
    hp = min(maximum_hp, _normalize_non_negative_int(getattr(unit, "hp", 0)))
    strength = _strength_for_hp(unit, hp, troop_unit_hp_fn)
    return _UnitDamageApplication(
        raw_damage=0,
        applied_damage=0,
        overkill_damage=0,
        kills=0,
        defeated=hp <= 0,
        hp_before=hp,
        hp_after=hp,
        strength_before=strength,
        strength_after=strength,
    )


def _has_escort_share_event(application: _UnitDamageApplication) -> bool:
    return any(event.get("effect") == "长亭相护" for event in application.reaction_passive_events)


def _apply_unit_damage(
    unit: "Combatant",
    damage: int | float,
    troop_unit_hp_fn,
    *,
    unit_team: list["Combatant"] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> _UnitDamageApplication:
    """Apply one damage transition while keeping HP and troop strength consistent.

    Damage multipliers belong to the calculation that produced ``damage``. This
    state-transition boundary deliberately does not infer attack semantics or
    apply the guest-vs-troop slaughter multiplier.
    """

    raw_damage = _finalize_damage(damage)
    maximum_hp = _normalize_non_negative_int(getattr(unit, "max_hp", 0))
    hp_before = min(maximum_hp, _normalize_non_negative_int(getattr(unit, "hp", 0)))
    strength_before = _strength_for_hp(unit, hp_before, troop_unit_hp_fn)

    armor_cap_info: tuple[int, int] | None = None
    if raw_damage > 0 and hp_before > 0:
        from ..support_effects import (
            apply_edward_tempered_alchemy_armor_cap,
            build_diaochan_biyue_damage_immune_event,
            is_unit_immune_to_damage,
            try_trigger_diaochan_biyue_on_lethal_damage,
        )

        if is_unit_immune_to_damage(unit, ally_team=unit_team, battle_engine_version=battle_engine_version):
            return _UnitDamageApplication(
                raw_damage=0,
                applied_damage=0,
                overkill_damage=0,
                kills=0,
                defeated=False,
                hp_before=hp_before,
                hp_after=hp_before,
                strength_before=strength_before,
                strength_after=strength_before,
                reaction_passive_events=(build_diaochan_biyue_damage_immune_event(unit),),
            )
        raw_damage, armor_cap_info = apply_edward_tempered_alchemy_armor_cap(
            unit,
            raw_damage=raw_damage,
            maximum_hp=maximum_hp,
            battle_engine_version=battle_engine_version,
        )
        if raw_damage >= hp_before:
            biyue_events = try_trigger_diaochan_biyue_on_lethal_damage(
                unit,
                unit_team=unit_team,
                battle_engine_version=battle_engine_version,
            )
            if biyue_events:
                hp_after = 1
                applied_damage = max(0, hp_before - hp_after)
                strength_after = _strength_for_hp(unit, hp_after, troop_unit_hp_fn)
                unit.hp = hp_after
                if unit.kind == "troop":
                    unit.troop_strength = strength_after
                return _UnitDamageApplication(
                    raw_damage=raw_damage,
                    applied_damage=applied_damage,
                    overkill_damage=max(0, raw_damage - applied_damage),
                    kills=0,
                    defeated=False,
                    hp_before=hp_before,
                    hp_after=hp_after,
                    strength_before=strength_before,
                    strength_after=strength_after,
                    reaction_passive_events=tuple(biyue_events),
                )

    applied_damage = min(raw_damage, hp_before)
    hp_after = hp_before - applied_damage
    strength_after = _strength_for_hp(unit, hp_after, troop_unit_hp_fn)

    unit.hp = hp_after
    if unit.kind == "troop":
        unit.troop_strength = strength_after

    kills = strength_before - strength_after if unit.kind == "troop" else int(hp_before > 0 and hp_after == 0)
    reaction_events_list: list[dict[str, Any]] = []
    if armor_cap_info is not None and hp_before > raw_damage:
        from ..support_effects import build_edward_tempered_alchemy_armor_event

        cap_pct, absorbed = armor_cap_info
        reaction_events_list.append(build_edward_tempered_alchemy_armor_event(unit, cap_pct=cap_pct, absorbed=absorbed))
    if applied_damage > 0 and hp_after > 0 and unit.kind == "guest":
        from ..support_effects import record_santa_overloaded_delivery_hit

        santa_events = record_santa_overloaded_delivery_hit(
            unit,
            applied_damage=applied_damage,
            battle_engine_version=battle_engine_version,
        )
        if santa_events:
            reaction_events_list.extend(santa_events)
    reaction_events = tuple(reaction_events_list)
    return _UnitDamageApplication(
        raw_damage=raw_damage,
        applied_damage=applied_damage,
        overkill_damage=max(0, raw_damage - applied_damage),
        kills=max(0, kills),
        defeated=hp_after <= 0,
        hp_before=hp_before,
        hp_after=hp_after,
        strength_before=strength_before,
        strength_after=strength_after,
        reaction_passive_events=reaction_events,
    )


def _apply_retaliation_damage_with_escort(
    victim: "Combatant",
    source: "Combatant",
    damage: int | float,
    troop_unit_hp_fn,
    *,
    victim_team: list["Combatant"] | None,
    share_source_kind: str,
    battle_engine_version: str,
) -> _UnitDamageApplication:
    """Apply reflect/counter damage while allowing pavilion escort damage sharing."""
    if victim_team is None or damage <= 0 or victim.hp <= 0:
        return _apply_unit_damage(
            victim,
            damage,
            troop_unit_hp_fn,
            unit_team=victim_team,
            battle_engine_version=battle_engine_version,
        )

    from ..support_effects import record_pavilion_escort_after_hit, resolve_pavilion_escort_damage_share

    remaining_damage, escort_events, protector, shared_applied = resolve_pavilion_escort_damage_share(
        victim,
        damage,
        target_team=victim_team,
        damage_source=source,
        share_source_kind=share_source_kind,
        battle_engine_version=battle_engine_version,
    )
    application = _apply_unit_damage(
        victim,
        remaining_damage,
        troop_unit_hp_fn,
        unit_team=victim_team,
        battle_engine_version=battle_engine_version,
    )
    if not escort_events:
        return application

    reaction_events: list[dict[str, Any]] = list(escort_events)
    reaction_events.extend(
        record_pavilion_escort_after_hit(
            victim,
            protector=protector,
            shared_applied_damage=shared_applied,
            battle_engine_version=battle_engine_version,
        )
    )
    reaction_events.extend(application.reaction_passive_events)
    return _UnitDamageApplication(
        raw_damage=application.raw_damage,
        applied_damage=application.applied_damage,
        overkill_damage=application.overkill_damage,
        kills=application.kills,
        defeated=application.defeated,
        hp_before=application.hp_before,
        hp_after=application.hp_after,
        strength_before=application.strength_before,
        strength_after=application.strength_after,
        reaction_passive_events=tuple(reaction_events),
    )


def _apply_reflect(
    actor: "Combatant",
    target: "Combatant",
    damage: float,
    *,
    ranged_attack: bool,
    target_hp_before: int,
    troop_unit_hp_fn,
    actor_team: list["Combatant"] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> _UnitDamageApplication:
    """Apply reflected secondary damage without normal-attack multipliers."""

    reflect_ratio = (
        0 if ranged_attack and target.troop_class == "jian" else target.tech_effects.get("damage_reflect", 0)
    )
    max_reflect = float(actor.attack)
    if reflect_ratio > 0 and target.troop_class == "jian":
        max_reflect = min(max_reflect, target_hp_before * _SWORD_REFLECT_PRE_HIT_HP_CAP_RATIO)
    else:
        reflect_ratio, special_cap = get_arena_coop_reflect_values(target)
        if reflect_ratio <= 0:
            return _snapshot_zero_damage(actor, troop_unit_hp_fn)
        max_reflect = special_cap if special_cap > 0 else max_reflect

    reflect_damage = min(damage * reflect_ratio, max_reflect)
    return _apply_retaliation_damage_with_escort(
        actor,
        target,
        reflect_damage,
        troop_unit_hp_fn,
        victim_team=actor_team,
        share_source_kind="reflect",
        battle_engine_version=battle_engine_version,
    )


def _collect_counter_candidates(
    target: "Combatant",
    *,
    ranged_attack: bool,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    tech_chance = float(target.tech_effects.get("counter_attack_chance", 0) or 0)
    if tech_chance > 0 and not (ranged_attack and target.troop_class == "qiang"):
        candidates.append(
            {
                "source_key": "__tech__",
                "chance": tech_chance,
                "damage_multiplier": float(target.tech_effects.get("counter_attack_damage", 0.30) or 0),
                "scale_stat": "attack",
                "use_defense": False,
                "max_per_action": None,
                "name": "",
            }
        )
    for source_key, source in getattr(target, "battle_modifiers", {}).get("counter_sources", {}).items():
        if not isinstance(source, dict):
            continue
        if ranged_attack and source.get("melee_only"):
            continue
        chance = float(source.get("chance") or 0)
        if chance <= 0:
            continue
        candidates.append(
            {
                "source_key": str(source_key),
                "chance": chance,
                "damage_multiplier": float(source.get("damage_multiplier") or 0),
                "scale_stat": str(source.get("scale_stat") or "attack"),
                "use_defense": bool(source.get("use_defense", False)),
                "max_per_action": source.get("max_per_action"),
                "name": str(source.get("name") or ""),
                "status_effect": str(source.get("status_effect") or "").strip(),
                "status_probability": float(source.get("status_probability") or 0),
                "status_duration": int(source.get("status_duration") or 0),
            }
        )
    candidates.sort(key=lambda item: float(item["chance"]), reverse=True)
    return candidates


def _apply_counter_status(
    actor: "Combatant",
    target: "Combatant",
    chosen: dict[str, Any],
    rng: random.Random,
    *,
    battle_engine_version: str,
) -> tuple[str, ...]:
    status_effect = str(chosen.get("status_effect") or "").strip()
    status_probability = float(chosen.get("status_probability") or 0)
    status_duration = int(chosen.get("status_duration") or 0)
    if not status_effect or status_probability <= 0 or status_duration <= 0 or actor.hp <= 0:
        return ()

    from ..support_effects import is_unit_immune_to_debuffs

    if is_unit_immune_to_debuffs(actor, battle_engine_version=battle_engine_version):
        return ()

    from ..utils.status_effects import CONTROL_STATUS_EFFECTS, apply_status_effect, get_status_label
    from .damage_calculation import status_chance_multiplier

    # 被动受击反击不属于先攻主动控场，不叠加防守方先攻折减，仅按进攻方智力抗控折算。
    chance_mult = max(
        0.0,
        float(
            status_chance_multiplier(
                target,
                actor,
                battle_engine_version,
                include_preemptive_penalty=False,
            )
        ),
    )
    if chance_mult <= 0 or rng.random() >= min(1.0, status_probability * chance_mult):
        return ()

    resolved_status = "weakened" if actor.kind == "troop" and status_effect in CONTROL_STATUS_EFFECTS else status_effect
    # 攻击者正在执行本次行动，使用 defer=True 使状态顺延至其下次行动整回合生效，避免多目标中途重复扣减。
    apply_status_effect(actor, resolved_status, status_duration, defer=True)
    return (get_status_label(resolved_status),)


def _apply_counter_with_effect(
    actor: "Combatant",
    target: "Combatant",
    rng: random.Random,
    effective_attack_value_fn,
    troop_unit_hp_fn,
    *,
    ranged_attack: bool,
    actor_team: list["Combatant"] | None = None,
    share_source_kind: str = "counter",
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> tuple[_UnitDamageApplication, str, tuple[str, ...]]:
    """Apply counter secondary damage without normal-attack multipliers."""

    if ranged_attack and target.troop_class == "qiang":
        return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()

    limited_counter = (
        battle_engine_version in DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS
        and target.kind == "troop"
        and target.template_key == "qiang_wang"
    )
    if limited_counter:
        if actor.hp <= 0 or target.hp <= 0:
            return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()
        pending = actor.battle_state.get(_DEFERRED_QIANG_WANG_COUNTERS_KEY)
        if isinstance(pending, list):
            if not any(unit is target for unit in pending):
                pending.append(target)
            return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()

    if target.hp <= 0:
        return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()

    candidates = _collect_counter_candidates(target, ranged_attack=ranged_attack)
    chosen = None
    for candidate in candidates:
        if _claim_action_counter_attempt(actor, target, candidate["source_key"], candidate["max_per_action"]):
            chosen = candidate
            break
    if chosen is None:
        return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()

    if limited_counter and not _claim_qiang_wang_counter_attempt(actor, target):
        return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()
    if rng.random() >= float(chosen["chance"]):
        return _snapshot_zero_damage(actor, troop_unit_hp_fn), "", ()

    counter_mult = float(chosen["damage_multiplier"])
    if chosen["scale_stat"] == "force":
        counter_attack_value = float(getattr(target, "force_attr", 0) or getattr(target, "force", 0) or 0)
    elif target.kind == "troop" and target.troop_class == "qiang":
        counter_strength = min(target.troop_strength, _SPEAR_COUNTER_MAX_STRENGTH)
        counter_attack_value = effective_attack_value_fn(target, actor, troop_attack_strength=counter_strength)
    else:
        counter_attack_value = effective_attack_value_fn(target, actor)

    counter_damage = counter_attack_value * counter_mult
    if chosen["use_defense"]:
        from ..combat_math import effective_defense_value
        from .damage_calculation import calculate_damage_reduction, calculate_defense_value

        defense_value = calculate_defense_value(target, actor, effective_defense_value)
        damage_reduction = calculate_damage_reduction(
            target, actor, defense_value, battle_engine_version=battle_engine_version
        )
        counter_damage *= 1.0 - damage_reduction

    application = _apply_retaliation_damage_with_escort(
        actor,
        target,
        counter_damage,
        troop_unit_hp_fn,
        victim_team=actor_team,
        share_source_kind=share_source_kind,
        battle_engine_version=battle_engine_version,
    )
    statuses = (
        _apply_counter_status(actor, target, chosen, rng, battle_engine_version=battle_engine_version)
        if (application.raw_damage > 0 or _has_escort_share_event(application))
        else ()
    )
    return application, str(chosen["name"] or ""), statuses


def _apply_counter(
    actor: "Combatant",
    target: "Combatant",
    rng: random.Random,
    effective_attack_value_fn,
    troop_unit_hp_fn,
    *,
    ranged_attack: bool,
    actor_team: list["Combatant"] | None = None,
    share_source_kind: str = "counter",
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> _UnitDamageApplication:
    application, _effect_name, _statuses = _apply_counter_with_effect(
        actor,
        target,
        rng,
        effective_attack_value_fn,
        troop_unit_hp_fn,
        ranged_attack=ranged_attack,
        actor_team=actor_team,
        share_source_kind=share_source_kind,
        battle_engine_version=battle_engine_version,
    )
    return application


def resolve_deferred_qiang_wang_counters(
    actor: "Combatant",
    pending: list["Combatant"],
    rng: random.Random,
    *,
    actor_team: list["Combatant"] | None = None,
    battle_engine_version: str,
) -> Iterator[tuple["Combatant", _UnitDamageApplication]]:
    from ..combat_math import effective_attack_value, troop_unit_hp

    for target in pending:
        if actor.hp <= 0:
            break
        application = _apply_counter(
            actor,
            target,
            rng,
            effective_attack_value,
            troop_unit_hp,
            ranged_attack=False,
            actor_team=actor_team,
            share_source_kind="deferred_counter",
            battle_engine_version=battle_engine_version,
        )
        if application.applied_damage > 0 or bool(application.reaction_passive_events):
            yield target, application


def apply_damage_results(
    actor: "Combatant",
    target: "Combatant",
    damage: int | float,
    rng: random.Random,
    *,
    ranged_attack: bool = False,
    trigger_reactions: bool = True,
    actor_team: list["Combatant"] | None = None,
    target_team: list["Combatant"] | None = None,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> _DamageApplication:
    """
    将伤害应用到目标，并处理命中后结算：
    - 目标 HP/兵力扣减与击杀数计算
    - 技术效果：近战命中可触发反伤（剑系）、反击（枪系）
    - 检查攻击者是否被反伤/反击击败

    该函数会直接修改 `actor` 和 `target` 的状态（HP、兵力等）。
    """
    from ..support_effects import is_unit_immune_to_damage

    target_was_immune = is_unit_immune_to_damage(
        target,
        ally_team=target_team,
        battle_engine_version=battle_engine_version,
    )
    target_application = _apply_unit_damage(
        target,
        damage,
        troop_unit_hp,
        unit_team=target_team,
        battle_engine_version=battle_engine_version,
    )
    if not trigger_reactions:
        zero_actor = _snapshot_zero_damage(actor, troop_unit_hp)
        return _DamageApplication(
            target=target_application,
            reflect=zero_actor,
            counter=zero_actor,
            reaction_passive_events=target_application.reaction_passive_events,
        )
    reflect_application = _apply_reflect(
        actor,
        target,
        0.0 if target_was_immune else damage,
        ranged_attack=ranged_attack,
        target_hp_before=target_application.hp_before,
        troop_unit_hp_fn=troop_unit_hp,
        actor_team=actor_team,
        battle_engine_version=battle_engine_version,
    )
    counter_statuses: tuple[str, ...]
    if target_was_immune:
        counter_application = _snapshot_zero_damage(actor, troop_unit_hp)
        counter_effect_name = ""
        counter_statuses = ()
    else:
        counter_application, counter_effect_name, counter_statuses = _apply_counter_with_effect(
            actor,
            target,
            rng,
            effective_attack_value,
            troop_unit_hp,
            ranged_attack=ranged_attack,
            actor_team=actor_team,
            share_source_kind="counter",
            battle_engine_version=battle_engine_version,
        )
    reaction_passive_events = (
        *target_application.reaction_passive_events,
        *reflect_application.reaction_passive_events,
        *counter_application.reaction_passive_events,
    )
    has_reflect = reflect_application.raw_damage > 0 or _has_escort_share_event(reflect_application)
    has_counter = counter_application.raw_damage > 0 or _has_escort_share_event(counter_application)

    return _DamageApplication(
        target=target_application,
        reflect=reflect_application,
        counter=counter_application,
        reflect_effect=(
            (
                "护身剑罡"
                if not ranged_attack
                and target.troop_class == "jian"
                and target.tech_effects.get("damage_reflect", 0) > 0
                else str(target.battle_modifiers.get("reflect_name") or "反震")
            )
            if has_reflect
            else ""
        ),
        counter_effect=counter_effect_name if has_counter else "",
        counter_status_inflicted=counter_statuses if has_counter else (),
        reaction_passive_events=reaction_passive_events,
    )
