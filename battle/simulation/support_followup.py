"""Support skill follow-up detonation orchestration (e.g. 策印合击)."""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from ..modifier_evaluation import adjust_arena_coop_damage
from ..passives import run_passives_for_timing
from ..random_context import (
    CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS,
    CURRENT_BATTLE_ENGINE_VERSION,
    SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS,
)
from ..support_effects import (
    _CEYIN_MARK_KEY,
    check_diaochan_biyue_alone_invalidation,
    check_liangzhu_butterfly_triggers,
    get_effective_agility,
    record_pavilion_escort_after_hit,
    resolve_pavilion_escort_damage_share,
)
from ..utils.battle_calculator import calculate_skill_bonus
from .constants import PREEMPTIVE_DAMAGE_REDUCTION
from .damage_application import apply_damage_results
from .damage_calculation import guest_skill_vs_guest_multiplier, intellect_skill_damage_reduction
from .report_state import snapshot_unit_state

if TYPE_CHECKING:
    from ..combatants_pkg.core import Combatant
    from .types import AttackLogEntry


def try_trigger_ceyin_detonation(
    attacker: "Combatant",
    hit_targets: list["Combatant"],
    rng: random.Random,
    *,
    attacker_team: list["Combatant"],
    defender_team: list["Combatant"],
    round_priority: int = 0,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> "AttackLogEntry | None":
    """门客或护院命中携带己方【策印】的敌方门客后，每次行动至多引爆 1 层额外智力附伤。"""

    if battle_engine_version not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS:
        return None
    if attacker.kind == "troop":
        if battle_engine_version not in CEYIN_TROOP_DETONATION_V17_ENGINE_VERSIONS:
            return None
    elif attacker.kind != "guest":
        return None

    for target in hit_targets:
        if target.hp <= 0:
            continue
        state = getattr(target, "battle_state", None)
        if not isinstance(state, dict):
            continue
        mark = state.get(_CEYIN_MARK_KEY)
        if not isinstance(mark, dict):
            continue
        if int(mark.get("rounds_left", 0) or 0) <= 0:
            continue
        if mark.get("source_side") != attacker.side:
            continue
        charges = int(mark.get("charges", 0) or 0)
        if charges <= 0:
            continue

        mark["charges"] = charges - 1
        caster_proxy = SimpleNamespace(
            kind="guest",
            intellect_attr=float(mark.get("source_intellect", 0.0) or 0.0),
            force_attr=0.0,
            defense=0.0,
            agility=0.0,
            luck=0.0,
            attack=0.0,
            hp=1,
            battle_modifiers={},
            battle_state={},
        )
        formula = mark.get("damage_formula") or {}
        bonus = calculate_skill_bonus({"damage_formula": formula}, cast("Combatant", caster_proxy), target)
        skill_dr = intellect_skill_damage_reduction(target, battle_engine_version)
        skill_mult = guest_skill_vs_guest_multiplier(battle_engine_version)
        raw_dmg = max(0.0, bonus) * skill_mult * (1.0 - skill_dr)
        # 与 v13 先锋规则保持一致：先攻阶段由先锋门客触发的引爆同步承受先攻伤害衰减。
        if round_priority == -1 and attacker.priority == -1 and attacker.kind == "guest":
            raw_dmg *= PREEMPTIVE_DAMAGE_REDUCTION
        # 仅应用目标侧减伤与软上限，不叠加攻击者的出奇或被动增伤乘区。
        adjusted_dmg = adjust_arena_coop_damage(
            caster_proxy,
            target,
            raw_dmg,
            battle_engine_version=battle_engine_version,
        )
        final_dmg = max(1, int(adjusted_dmg))
        ally_team = attacker_team if attacker.side == "attacker" else defender_team
        caster_unit = next(
            (
                unit
                for unit in ally_team
                if unit.guest_id == mark.get("source_guest_id")
                and unit.owner_entry_id == mark.get("source_owner_entry_id")
                and unit.combatant_slot == mark.get("source_slot")
                and unit.name == mark.get("source_name")
            ),
            None,
        )
        damage_source = caster_unit or SimpleNamespace(
            side=str(mark.get("source_side") or attacker.side),
            guest_id=mark.get("source_guest_id"),
            owner_entry_id=mark.get("source_owner_entry_id"),
            kind="guest",
        )
        caster_unit = caster_unit or attacker
        target_team = defender_team if target.side == "defender" else attacker_team
        effective_dmg, escort_events, escort_protector, escort_shared = resolve_pavilion_escort_damage_share(
            target,
            final_dmg,
            target_team=target_team,
            damage_source=damage_source,
            battle_engine_version=battle_engine_version,
        )

        applied = apply_damage_results(
            attacker,
            target,
            effective_dmg,
            rng,
            trigger_reactions=False,
            target_team=target_team,
            battle_engine_version=battle_engine_version,
        )
        target_state_snapshot = snapshot_unit_state(target)
        after_events: list[dict[str, Any]] = list(escort_events)
        after_events.extend(
            record_pavilion_escort_after_hit(
                target,
                protector=escort_protector,
                shared_applied_damage=escort_shared,
                battle_engine_version=battle_engine_version,
            )
        )
        after_events.extend(getattr(applied, "reaction_passive_events", ()))
        run_passives_for_timing(
            "hit_taken",
            actor=target,
            target=attacker,
            attacker_team=attacker_team,
            defender_team=defender_team,
            round_no=attacker.current_round,
            event_sink=after_events,
            rng=rng,
            battle_engine_version=battle_engine_version,
        )
        after_events.extend(
            check_diaochan_biyue_alone_invalidation(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )
        after_events.extend(
            check_liangzhu_butterfly_triggers(
                attacker_team,
                defender_team,
                battle_engine_version=battle_engine_version,
            )
        )

        target_app = applied.target
        detonation_entry: "AttackLogEntry" = {
            "actor": str(mark.get("source_name") or attacker.name),
            "target": target.name,
            "damage": applied.display_damage,
            "is_crit": False,
            "is_dodge": False,
            "side": str(mark.get("source_side") or attacker.side),
            "skills": [str(mark.get("skill_name") or "策印合击")],
            "agility": int(get_effective_agility(attacker, battle_engine_version=battle_engine_version)),
            "kind": "guest",
            "priority": attacker.priority,
            "status_inflicted": [],
            "index": 99,
            "kills": applied.kills,
            "target_defeated": applied.target_defeated,
            "raw_damage": target_app.raw_damage,
            "applied_damage": target_app.applied_damage,
            "overkill_damage": target_app.overkill_damage,
            "target_hp_before": target_app.hp_before,
            "target_hp_after": target_app.hp_after,
            "target_strength_before": target_app.strength_before,
            "target_strength_after": target_app.strength_after,
            "reflect_damage": applied.reflect_damage,
            "reflect_effect": getattr(applied, "reflect_effect", ""),
            "reflect_kills": applied.reflect_kills,
            "reflect_defeated": applied.reflect_defeated,
            "counter_damage": applied.counter_damage,
            "counter_effect": getattr(applied, "counter_effect", ""),
            "counter_kills": applied.counter_kills,
            "counter_defeated": applied.counter_defeated,
            "actor_defeated": bool(caster_unit.hp <= 0),
            "actor_guest_id": mark.get("source_guest_id"),
            "actor_owner_entry_id": mark.get("source_owner_entry_id"),
            "actor_combatant_slot": mark.get("source_slot"),
            "target_guest_id": target.guest_id,
            "target_owner_entry_id": target.owner_entry_id,
            "target_combatant_slot": target.combatant_slot,
            "target_template_key": target.template_key,
            "target_is_boss": target.is_boss,
            "actor_state": snapshot_unit_state(caster_unit),
            "target_state": target_state_snapshot,
            "support_followup": True,
        }
        if after_events:
            detonation_entry["passive_events_after"] = after_events
        return detonation_entry

    return None
