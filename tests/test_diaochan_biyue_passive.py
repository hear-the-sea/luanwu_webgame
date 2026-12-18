"""貂蝉专属被动「闭月」全覆盖测试。"""

from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from battle.combatants_pkg.core import Combatant
from battle.passive_effects import apply_effect
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.report_compaction import compact_rounds_for_storage, hydrate_event_for_display
from battle.report_events import prepare_passive_display_events
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.simulation.damage_application import apply_damage_results
from battle.simulation.damage_calculation import calculate_attack_damage
from battle.simulation.support_followup import try_trigger_ceyin_detonation
from battle.simulation.target_selection import select_attack_targets
from battle.simulation.turn_order import determine_turn_order
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    _CEYIN_MARK_KEY,
    _XIAOMEI_WEAK_POINT_KEY,
    DIAOCHAN_BIYUE_SKILL_KEY,
    DIAOCHAN_TEMPLATE_KEY,
    LIANG_SHANBO_SKILL_KEY,
    LIANG_SHANBO_TEMPLATE_KEY,
    XIAOMEI_SKILL_KEY,
    XIAOMEI_TEMPLATE_KEY,
    execute_support_active_skill,
    get_effective_agility,
    is_active_skill_eligible,
    is_diaochan_biyue_shield_active,
    is_unit_immune_to_damage,
    is_unit_immune_to_debuffs,
    is_unit_untargetable,
)
from battle.utils.battle_calculator import calculate_skill_bonus
from battle.utils.status_effects import apply_status_effect
from core.exceptions import GuestError
from core.utils.yaml_validators import validate_all_configs
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0123 = import_module("guests.migrations.0123_diaochan_exclusive_passive_skill")


def _load_yaml(relative_path: str) -> dict:
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def _skill_payload(skill_key: str) -> dict:
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    return dict(skills[skill_key])


def _make_combatant(
    *,
    name: str,
    side: str,
    template_key: str = "dummy",
    hp: int = 10000,
    max_hp: int = 10000,
    attack: int = 400,
    defense: int = 150,
    force_attr: int = 200,
    intellect_attr: int = 400,
    agility: int = 150,
    luck: int = 100,
    kind: str = "guest",
    troop_strength: int = 0,
    unit_attack: float = 0,
    unit_defense: float = 0,
    unit_hp: int = 0,
    troop_class: str = "",
    skills: list[dict] | None = None,
    combatant_slot: int = 1,
    current_round: int = 1,
    priority: int = 0,
    tech_effects: dict[str, float] | None = None,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        rarity="purple",
        priority=priority,
        kind=kind,
        troop_strength=troop_strength,
        initial_troop_strength=troop_strength,
        unit_attack=unit_attack,
        unit_defense=unit_defense,
        unit_hp=unit_hp,
        troop_class=troop_class,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=max_hp,
        initial_hp=max_hp,
        agility=agility,
        luck=luck,
        force_attr=force_attr,
        intellect_attr=intellect_attr,
        defense_attr=defense,
        skills=list(skills or []),
        template_key=template_key,
        combatant_slot=combatant_slot,
        current_round=current_round,
        tech_effects=dict(tech_effects or {}),
    )


class _FixedRng:
    def __init__(self, *, variance: float = 1.0, roll: float = 0.99):
        self._variance = variance
        self._roll = roll

    def uniform(self, _a: float, _b: float) -> float:
        return self._variance

    def random(self) -> float:
        return self._roll

    def choice(self, seq):
        return seq[0]

    def shuffle(self, _seq) -> None:
        return None


def test_diaochan_biyue_yaml_contract():
    assert validate_all_configs(DATA).errors == []

    roster = _load_yaml("guests/history_sljnbc_09.yaml")["heroes"]
    diaochan = next(row for row in roster["purple"] if row["key"] == DIAOCHAN_TEMPLATE_KEY)
    assert diaochan["name"] == "貂蝉"
    assert diaochan["skills"] == [DIAOCHAN_BIYUE_SKILL_KEY]

    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    assert (biyue["name"], biyue["rarity"], biyue["kind"]) == ("闭月", "purple", "passive")
    assert "保留1点生命" in biyue["description"]
    assert "敏捷提高100%" in biyue["description"]
    assert "伤害提升20%" in biyue["description"]
    assert is_unforgettable_skill(DIAOCHAN_BIYUE_SKILL_KEY) is True


def test_biyue_triggers_on_first_lethal_damage_cleanses_debuffs_and_grants_round_immunities():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    ceyin_skill = _skill_payload("ceyin_heji")
    xiaomei_skill = _skill_payload(XIAOMEI_SKILL_KEY)
    lethal_stun_skill = {
        "key": "lethal_stun_test",
        "name": "必杀震慑",
        "kind": "active",
        "targets": 1,
        "trigger_chance": 1.0,
        "status_effect": "stunned",
        "status_probability": 1.0,
        "status_duration": 2,
        "damage_formula": {"base": 50000, "ally": {}, "enemy": {}},
    }

    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=2000,
        max_hp=10000,
        agility=120,
        skills=[biyue],
        combatant_slot=1,
    )
    ally = _make_combatant(
        name="吕布",
        side="defender",
        template_key="ally_1",
        hp=50000,
        max_hp=50000,
        agility=100,
        combatant_slot=2,
    )
    enemy = _make_combatant(
        name="敌将",
        side="attacker",
        template_key="enemy_1",
        attack=500,
        agility=200,
        luck=300,
        skills=[lethal_stun_skill],
        combatant_slot=1,
    )

    # 预先挂上多种异常状态及敌方减益标记（眩晕、破甲、士气低落、策印、小美弱点破绽）
    apply_status_effect(diaochan, "stunned", 1, defer=False)
    apply_status_effect(diaochan, "armor_broken", 2, defer=False)
    apply_status_effect(diaochan, "weakened", 2, defer=False)
    execute_support_active_skill(
        _make_combatant(name="军师", side="attacker", intellect_attr=500),
        ceyin_skill,
        attacker_team=[enemy],
        defender_team=[diaochan],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    execute_support_active_skill(
        _make_combatant(name="小美", side="attacker", template_key=XIAOMEI_TEMPLATE_KEY, skills=[xiaomei_skill]),
        xiaomei_skill,
        attacker_team=[enemy],
        defender_team=[diaochan],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        primary_target=diaochan,
    )
    assert _CEYIN_MARK_KEY in diaochan.battle_state
    assert _XIAOMEI_WEAK_POINT_KEY in diaochan.battle_state
    assert diaochan.battle_modifiers.get("target_weight_multiplier", 1.0) > 1.0

    # 让敌方先打到貂蝉（使用确定性选敌，只打一发致命眩晕技）
    # 提高敌方技能命中貂蝉的权重：貂蝉带了策印+弱点权重×100
    event = perform_attack(
        enemy,
        [enemy],
        [diaochan, ally],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert event is not None
    # 技能爆发段致命伤命中貂蝉 -> 触发闭月，保留 1 血，且同技能的眩晕被免疫，所有旧异常全净化
    assert event["target"] == "貂蝉"
    assert event["target_defeated"] is False
    assert event["target_hp_after"] == 1
    assert event["status_inflicted"] == []
    assert diaochan.hp == 1
    assert diaochan.status_effects == {}
    assert _CEYIN_MARK_KEY not in diaochan.battle_state
    assert _XIAOMEI_WEAK_POINT_KEY not in diaochan.battle_state
    assert diaochan.battle_modifiers.get("target_weight_multiplier", 1.0) == pytest.approx(1.0)
    assert any(
        p.get("effect") == "闭月" and "保留1点生命" in p.get("message", "")
        for p in event.get("passive_events_after") or []
    )

    # 紧随其后的普攻段必须因貂蝉“无法被选中”转而攻击存活队友吕布（且吕布存活）
    assert event.get("additional_attacks")
    normal_hit = event["additional_attacks"][0]
    assert normal_hit["target"] == "吕布"
    assert ally.hp > 0

    # 本回合内状态校验
    assert is_diaochan_biyue_shield_active(diaochan) is True
    assert is_unit_untargetable(diaochan) is True
    assert is_unit_immune_to_damage(diaochan) is True
    assert is_unit_immune_to_debuffs(diaochan) is True

    # 本回合内：任何选敌方式（普通、最低血量、最高防御、策印合击、多目标 AOE）都无法选中貂蝉
    for _ in range(10):
        sel = select_attack_targets(
            enemy,
            [enemy],
            [diaochan, ally],
            random.Random(42),
            lambda _a, _r: [{"key": "aoe", "name": "群攻", "kind": "active", "targets": 3}],
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        )
        assert sel is not None
        assert sel.engaged_targets == [ally]

    low_hp_sel = select_attack_targets(
        enemy,
        [enemy],
        [diaochan, ally],
        random.Random(1),
        lambda _a, _r: [xiaomei_skill],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert low_hp_sel is not None
    assert low_hp_sel.engaged_targets == [ally]

    pan_feng_skill = _skill_payload("pan_feng_kaishan_liejia")
    diaochan.defense = 9999
    high_def_sel = select_attack_targets(
        enemy,
        [enemy],
        [diaochan, ally],
        random.Random(1),
        lambda _a, _r: [pan_feng_skill],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert high_def_sel is not None
    assert high_def_sel.engaged_targets == [ally]

    # 敌方策印合击不会标给闭月貂蝉；若敌方仅剩貂蝉是门客（队友为护院），策印合击不可释放
    troop_ally = _make_combatant(
        name="护院",
        side="defender",
        kind="troop",
        hp=5000,
        max_hp=5000,
        troop_strength=50,
        unit_hp=100,
        unit_defense=10,
    )
    assert (
        is_active_skill_eligible(
            enemy,
            ceyin_skill,
            attacker_team=[enemy],
            defender_team=[diaochan, troop_ally],
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        )
        is False
    )

    # 本回合内免疫所有伤害（直接伤害、被动扣血）与异常状态
    immune_app = apply_damage_results(
        enemy,
        diaochan,
        99999,
        random.Random(1),
        actor_team=[enemy],
        target_team=[diaochan, ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert immune_app.display_damage == 0
    assert immune_app.target.applied_damage == 0
    assert immune_app.target_defeated is False
    assert diaochan.hp == 1
    assert any(
        ev.get("effect") == "闭月" and "免疫本次伤害" in ev.get("message", "")
        for ev in immune_app.reaction_passive_events
    )

    lose_events: list[dict] = []
    apply_effect(
        {"type": "lose_hp_ratio", "value": 0.5, "nonlethal": False, "log": True, "log_name": "蚀血"},
        {
            "actor": diaochan,
            "target": enemy,
            "attacker_team": [enemy],
            "defender_team": [diaochan, ally],
            "event_sink": lose_events,
            "battle_engine_version": CURRENT_BATTLE_ENGINE_VERSION,
        },
    )
    assert diaochan.hp == 1
    assert any(ev.get("effect") == "闭月" for ev in lose_events)

    assert apply_status_effect(diaochan, "stunned", 2, defer=False) is False
    assert apply_status_effect(diaochan, "armor_broken", 2, defer=True) is False
    assert diaochan.status_effects == {}


def test_biyue_protects_from_retaliation_and_escort_does_not_waste_hp_on_immune_diaochan():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    liang_skill = _skill_payload(LIANG_SHANBO_SKILL_KEY)

    diaochan = _make_combatant(
        name="貂蝉",
        side="attacker",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        attack=1000,
        agility=200,
        skills=[biyue],
    )
    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=10000,
        max_hp=10000,
        skills=[liang_skill],
    )
    spiky_enemy = _make_combatant(
        name="反震怪",
        side="defender",
        hp=50000,
        max_hp=50000,
        attack=3000,
        defense=100,
        agility=50,
    )
    spiky_enemy.battle_modifiers["reflect_ratio"] = 0.9
    spiky_enemy.battle_modifiers["reflect_cap"] = 10000
    spiky_enemy.battle_modifiers["counter_sources"] = {
        "boss_counter": {
            "chance": 1.0,
            "damage_multiplier": 1.0,
            "scale_stat": "attack",
            "use_defense": False,
            "name": "反手一击",
            "status_effect": "stunned",
            "status_probability": 1.0,
            "status_duration": 1,
        }
    }

    # 貂蝉攻击反震+反击怪：反震致死触发闭月，随后的反击伤害与眩晕全部被免疫！
    hit = apply_damage_results(
        diaochan,
        spiky_enemy,
        2000,
        _FixedRng(roll=0.0),
        actor_team=[diaochan, liang],
        target_team=[spiky_enemy],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert diaochan.hp == 1
    assert hit.actor_defeated is False
    assert hit.reflect_damage > 0
    assert hit.counter_damage == 0
    assert hit.counter_status_inflicted == ()
    assert diaochan.status_effects == {}
    assert any(
        ev.get("effect") == "闭月" and "保留1点生命" in ev.get("message", "") for ev in hit.reaction_passive_events
    )
    assert any(
        ev.get("effect") == "闭月" and "免疫本次伤害" in ev.get("message", "") for ev in hit.reaction_passive_events
    )

    # 梁山伯给处于闭月免疫期的貂蝉挂长亭相护后，敌方若对貂蝉结算策印引爆，梁山伯不应白白分担掉血
    execute_support_active_skill(
        liang,
        liang_skill,
        attacker_team=[diaochan, liang],
        defender_team=[spiky_enemy],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    diaochan.battle_state[_CEYIN_MARK_KEY] = {
        "source_side": "defender",
        "source_name": "敌方军师",
        "source_intellect": 500.0,
        "rounds_left": 2,
        "charges": 2,
        "damage_formula": {"base": 3000, "ally": {"intellect": 2.0}, "enemy": {}},
    }
    liang_hp_before = liang.hp
    detonation = try_trigger_ceyin_detonation(
        spiky_enemy,
        [diaochan],
        random.Random(1),
        attacker_team=[diaochan, liang],
        defender_team=[spiky_enemy],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert detonation is not None
    assert detonation["damage"] == 0
    assert diaochan.hp == 1
    assert liang.hp == liang_hp_before


def test_biyue_next_round_agility_double_and_next_action_damage_bonus_and_once_per_battle():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    agility_skill = {
        "key": "agility_burst_test",
        "name": "飞影",
        "kind": "active",
        "targets": 1,
        "trigger_chance": 1.0,
        "damage_formula": {"base": 1000, "ally": {"agility": 2.0}, "enemy": {}},
    }

    # 场景 A：第 1 回合貂蝉先出手（普通伤害），随后被敌方打进闭月 -> 第 2 回合敏捷翻倍反超敌方先手，且攻击+20%伤害，第 3 回合全恢复
    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=1000,
        max_hp=10000,
        attack=500,
        defense=100,
        agility=120,
        luck=300,
        skills=[biyue],
        current_round=1,
    )
    ally = _make_combatant(name="队友", side="defender", hp=50000, max_hp=50000, agility=50, current_round=1)
    fast_enemy = _make_combatant(
        name="快敌",
        side="attacker",
        hp=50000,
        max_hp=50000,
        attack=5000,
        defense=100,
        agility=180,
        current_round=1,
    )
    plain_ref = _make_combatant(
        name="对照组",
        side="defender",
        hp=10000,
        max_hp=10000,
        attack=500,
        defense=100,
        agility=120,
        current_round=2,
    )

    # 模拟貂蝉第 1 回合已经行动过
    diaochan.has_acted_this_round = True
    apply_damage_results(
        fast_enemy,
        diaochan,
        5000,
        random.Random(1),
        actor_team=[fast_enemy],
        target_team=[diaochan, ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert diaochan.hp == 1
    # 第 1 回合敏捷不翻倍
    assert get_effective_agility(diaochan) == pytest.approx(120.0)

    # 推进至第 2 回合：闭月隐匿与免疫到期，敏捷提高 100%（120 -> 240），反超 180 敏的快敌先手！
    prepare_combatants_for_round([fast_enemy], [diaochan, ally], round_no=2)
    assert is_diaochan_biyue_shield_active(diaochan) is False
    assert is_unit_untargetable(diaochan) is False
    assert get_effective_agility(diaochan) == pytest.approx(240.0)
    assert diaochan.agility == 120  # 原始敏捷未被污染

    order_r2 = determine_turn_order([fast_enemy], [diaochan, ally], random.Random(1))
    assert order_r2[0] is diaochan
    assert order_r2[1] is fast_enemy

    # 技能公式中的 ally.agility 同步读取有效敏捷（240 而非 120）
    assert calculate_skill_bonus(agility_skill, diaochan, fast_enemy) == pytest.approx(1000 + 2.0 * 240)

    # 第 2 回合貂蝉攻击：对门客与对护院均为全额 +20% 伤害
    base_vs_guest = calculate_attack_damage(plain_ref, fast_enemy, [], _FixedRng(), round_priority=0)
    boosted_vs_guest = calculate_attack_damage(diaochan, fast_enemy, [], _FixedRng(), round_priority=0)
    assert boosted_vs_guest.damage == pytest.approx(base_vs_guest.damage * 1.2, abs=1)

    enemy_troop = _make_combatant(
        name="敌护院",
        side="attacker",
        kind="troop",
        hp=50000,
        max_hp=50000,
        troop_strength=500,
        unit_hp=100,
        unit_defense=10,
    )
    base_vs_troop = calculate_attack_damage(plain_ref, enemy_troop, [], _FixedRng(), round_priority=0)
    boosted_vs_troop = calculate_attack_damage(diaochan, enemy_troop, [], _FixedRng(), round_priority=0)
    assert boosted_vs_troop.damage == pytest.approx(base_vs_troop.damage * 1.2, abs=2)

    # 推进至第 3 回合：敏捷恢复 120，快敌重回先手
    prepare_combatants_for_round([fast_enemy], [diaochan, ally], round_no=3)
    assert get_effective_agility(diaochan) == pytest.approx(120.0)
    order_r3 = determine_turn_order([fast_enemy], [diaochan, ally], random.Random(1))
    assert order_r3[0] is fast_enemy

    # 每场战斗仅首次致命伤触发：第 3 回合再次受到致命伤（即使队友仍存活）直接阵亡
    second_lethal = apply_damage_results(
        fast_enemy,
        diaochan,
        5000,
        random.Random(1),
        actor_team=[fast_enemy],
        target_team=[diaochan, ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert second_lethal.target_defeated is True
    assert diaochan.hp == 0


def test_biyue_triggers_before_diaochan_acts_same_round_cleanses_stun_and_boosts_that_action():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)

    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=800,
        max_hp=10000,
        attack=500,
        defense=100,
        agility=100,
        luck=1,
        skills=[biyue],
    )
    ally = _make_combatant(
        name="肉盾",
        side="defender",
        hp=80000,
        max_hp=80000,
        attack=10,
        defense=200,
        agility=10,
        luck=1,
    )
    enemy = _make_combatant(
        name="先手杀手",
        side="attacker",
        hp=80000,
        max_hp=80000,
        attack=5000,
        defense=100,
        agility=160,
        luck=1,
    )

    # 预先给貂蝉挂眩晕（pending=1，在第 1 回合开始会晋升为 active=1），并用极高权重确保敌方第 1 回合打中貂蝉
    apply_status_effect(diaochan, "stunned", 1, defer=True)
    diaochan.battle_modifiers["target_weight_multiplier"] = 10000.0

    # 对照组：不带闭月的普通门客，验证伤害提升
    sim = simulate_battle(
        [enemy],
        [diaochan, ally],
        random.Random(7),
        seed=7,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    r1_events = sim.rounds[0]["events"]
    # 第 1 回合：先手杀手打进闭月 -> 立即净化眩晕 -> 貂蝉第 1 回合未被眩晕跳过，正常出手且消费了 +20% 伤害
    assert any(ev.get("effect") == "闭月" for ev in r1_events)
    diaochan_r1_attacks = [ev for ev in r1_events if ev.get("actor") == "貂蝉" and not ev.get("status")]
    assert len(diaochan_r1_attacks) == 1
    assert diaochan_r1_attacks[0]["agility"] == 100

    # 第 2 回合：貂蝉敏捷翻倍至 200，超越 160 敏的先手杀手率先出手！
    r2_events = sim.rounds[1]["events"]
    r2_actors = [ev["actor"] for ev in r2_events if ev.get("actor") and not ev.get("status")]
    assert r2_actors[0] == "貂蝉"
    diaochan_r2_attack = next(ev for ev in r2_events if ev.get("actor") == "貂蝉" and not ev.get("status"))
    assert diaochan_r2_attack["agility"] == 200
    # 对比伤害：第 1 回合那次行动吃了 +20% 伤害，第 2 回合已消耗完，回落至正常区间
    assert diaochan_r1_attacks[0]["damage"] > diaochan_r2_attack["damage"]


def test_biyue_in_own_turn_retaliation_defers_damage_bonus_to_next_action():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    burst_skill = {
        "key": "diaochan_test_burst",
        "name": "测试爆发",
        "kind": "active",
        "targets": 1,
        "trigger_chance": 1.0,
        "damage_formula": {"base": 3000, "ally": {}, "enemy": {}},
    }

    diaochan = _make_combatant(
        name="貂蝉",
        side="attacker",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=300,
        max_hp=10000,
        attack=500,
        defense=100,
        agility=200,
        luck=300,
        skills=[biyue, burst_skill],
    )
    ally = _make_combatant(
        name="队友",
        side="attacker",
        hp=50000,
        max_hp=50000,
        attack=10,
        defense=200,
        agility=10,
        luck=1,
    )
    reflector = _make_combatant(
        name="荆棘怪",
        side="defender",
        hp=80000,
        max_hp=80000,
        attack=10,
        defense=100,
        agility=50,
        luck=1,
    )
    reflector.battle_modifiers["reflect_ratio"] = 0.8
    reflector.battle_modifiers["reflect_cap"] = 10000

    # 第 1 回合：貂蝉 burst 段打荆棘怪被反伤打进闭月 -> normal 段不提前吃 +20% 且免疫二次反伤 -> 第 2 回合敏捷翻倍且吃 +20%
    sim = simulate_battle(
        [diaochan, ally],
        [reflector],
        random.Random(3),
        seed=3,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    r1_diaochan = next(ev for ev in sim.rounds[0]["events"] if ev.get("actor") == "貂蝉")
    assert r1_diaochan["actor_defeated"] is False
    assert r1_diaochan["additional_attacks"]
    # 第 1 回合普攻段免疫了荆棘怪的第二次反伤
    r1_normal = r1_diaochan["additional_attacks"][0]
    assert r1_normal["reflect_damage"] == 0

    # 第 2 回合貂蝉敏捷 400 且消耗 +20% 增伤，第 2 回合的爆发伤害显著高于第 1 回合爆发（约 +20%），
    # 且第 1 回合普攻未提前偷吃 +20% 增伤（对比无闭月同属性普攻）
    r2_diaochan = next(ev for ev in sim.rounds[1]["events"] if ev.get("actor") == "貂蝉")
    assert r2_diaochan["agility"] == 400
    assert r2_diaochan["damage"] == pytest.approx(r1_diaochan["damage"] * 1.2, rel=0.05)
    plain_ref = _make_combatant(name="对照", side="attacker", attack=500, defense=100, agility=200)
    plain_normal = calculate_attack_damage(
        plain_ref, reflector, [], _FixedRng(variance=1.0, roll=0.99), round_priority=0
    )
    assert r1_normal["damage"] <= plain_normal.damage * 1.15


def test_biyue_cannot_trigger_when_alone_and_invalidates_immediately_when_last_ally_dies():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)

    # 1. 仅剩貂蝉存活时受到致命伤 -> 无法触发闭月，直接阵亡
    solo_diaochan = _make_combatant(
        name="独行貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        skills=[biyue],
    )
    dead_ally = _make_combatant(name="已阵亡队友", side="defender", hp=0, max_hp=10000)
    killer = _make_combatant(name="刺客", side="attacker", attack=5000, agility=200)
    res = apply_damage_results(
        killer,
        solo_diaochan,
        5000,
        random.Random(1),
        actor_team=[killer],
        target_team=[solo_diaochan, dead_ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert res.target_defeated is True
    assert solo_diaochan.hp == 0
    assert res.reaction_passive_events == ()

    # 2. 触发闭月时队友存活，同回合内最后一个队友阵亡 -> 已生效的无法选中与免疫状态立即失效，后续敌人立刻可击杀貂蝉
    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        agility=50,
        skills=[biyue],
        combatant_slot=1,
    )
    fragile_ally = _make_combatant(
        name="残血护院",
        side="defender",
        kind="troop",
        hp=100,
        max_hp=1000,
        troop_strength=1,
        unit_hp=100,
        unit_defense=1,
        agility=10,
        combatant_slot=2,
    )
    enemy_1 = _make_combatant(name="敌将甲", side="attacker", attack=5000, agility=300, luck=1, combatant_slot=1)
    enemy_2 = _make_combatant(name="敌将乙", side="attacker", attack=5000, agility=250, luck=1, combatant_slot=2)
    enemy_3 = _make_combatant(name="敌将丙", side="attacker", attack=5000, agility=200, luck=1, combatant_slot=3)

    # 敌将甲强制先打貂蝉 -> 残血护院存活，闭月触发
    diaochan.battle_modifiers["target_weight_multiplier"] = 10000.0
    ev1 = perform_attack(
        enemy_1,
        [enemy_1, enemy_2, enemy_3],
        [diaochan, fragile_ally],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert ev1 is not None and ev1["target"] == "貂蝉"
    assert diaochan.hp == 1
    assert is_unit_untargetable(diaochan) is True
    assert is_unit_immune_to_damage(diaochan) is True

    # 敌将乙出手：貂蝉无法被选中 -> 只能打死残血护院 -> 护院阵亡瞬间貂蝉的无法选中与免疫立即失效！
    ev2 = perform_attack(
        enemy_2,
        [enemy_1, enemy_2, enemy_3],
        [diaochan, fragile_ally],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert ev2 is not None and ev2["target"] == "残血护院"
    assert fragile_ally.hp == 0
    assert is_unit_untargetable(diaochan) is False
    assert is_unit_immune_to_damage(diaochan) is False
    assert is_unit_immune_to_debuffs(diaochan) is False
    assert any(
        p.get("effect") == "闭月" and "立即失效" in p.get("message", "") for p in ev2.get("passive_events_after") or []
    )

    # 同回合敌将丙紧接着出手：闭月已失效，能够立刻选中并击杀 1 血貂蝉！
    ev3 = perform_attack(
        enemy_3,
        [enemy_1, enemy_2, enemy_3],
        [diaochan, fragile_ally],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert ev3 is not None and ev3["target"] == "貂蝉"
    assert ev3["target_defeated"] is True
    assert diaochan.hp == 0


def test_biyue_aoe_kills_last_ally_same_attack_invalidates_shield():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)
    aoe_skill = {
        "key": "test_aoe_2",
        "name": "横扫二敌",
        "kind": "active",
        "targets": 2,
        "trigger_chance": 1.0,
        "damage_formula": {"base": 30000, "ally": {}, "enemy": {}},
    }

    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        skills=[biyue],
        combatant_slot=1,
    )
    last_ally = _make_combatant(
        name="最后队友",
        side="defender",
        hp=500,
        max_hp=10000,
        combatant_slot=2,
    )
    aoe_enemy = _make_combatant(
        name="群攻敌将",
        side="attacker",
        attack=5000,
        agility=200,
        luck=300,
        skills=[aoe_skill],
    )
    # 权重保证 AOE 先命中貂蝉再命中最后队友
    diaochan.battle_modifiers["target_weight_multiplier"] = 10000.0

    ev = perform_attack(
        aoe_enemy,
        [aoe_enemy],
        [diaochan, last_ally],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert ev is not None
    # 爆发段：idx=0 貂蝉触发闭月保 1 血，idx=1 最后队友阵亡 -> 闭月无法选中与免疫立即失效
    # 紧随其后的普攻段（同一次行动的 normal 段）立刻选中并击杀 1 血貂蝉！
    assert last_ally.hp == 0
    assert diaochan.hp == 0
    assert ev.get("additional_attacks")
    assert ev["additional_attacks"][0]["target"] == "貂蝉"
    assert ev["additional_attacks"][0]["target_defeated"] is True


def test_biyue_review_edge_cases_aoe_report_attach_and_direct_ally_death_self_heal():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)

    # 1. 多目标 AOE 展示归并：主目标(idx=0)貂蝉触发闭月应归并回主攻击项，而队友阵亡导致的“立即失效”应归并到队友命中项
    aoe_events = [
        {
            "type": "attack",
            "side": "attacker",
            "actor": "群攻将",
            "target": "貂蝉",
            "damage": 5000,
            "additional_targets": [
                {"type": "attack", "side": "attacker", "actor": "群攻将", "target": "队友乙", "damage": 5000}
            ],
        },
        {
            "type": "passive",
            "side": "defender",
            "unit": "貂蝉",
            "effect": "闭月",
            "message": "抵御致命伤害并保留1点生命",
        },
        {
            "type": "passive",
            "side": "defender",
            "unit": "貂蝉",
            "effect": "闭月",
            "message": "己方仅剩自身存活，无法选中与免疫状态立即失效",
        },
    ]
    displayed = prepare_passive_display_events(aoe_events)
    assert len(displayed) == 1
    assert [p["message"] for p in displayed[0].get("passive_events_after") or []] == ["抵御致命伤害并保留1点生命"]
    assert [p["message"] for p in displayed[0]["additional_targets"][0].get("passive_events_after") or []] == [
        "己方仅剩自身存活，无法选中与免疫状态立即失效"
    ]

    # 2. 外部直接将队友血量置 0（未走伤害管线）时，选敌侧实时自愈并允许选中貂蝉
    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        skills=[biyue],
    )
    ally = _make_combatant(name="队友", side="defender", hp=10000, max_hp=10000)
    enemy = _make_combatant(name="敌将", side="attacker", attack=5000)
    apply_damage_results(
        enemy,
        diaochan,
        5000,
        random.Random(1),
        actor_team=[enemy],
        target_team=[diaochan, ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert is_unit_untargetable(diaochan, ally_team=[diaochan, ally]) is True
    ally.hp = 0
    assert is_unit_untargetable(diaochan, ally_team=[diaochan, ally]) is False
    sel = select_attack_targets(
        enemy,
        [enemy],
        [diaochan, ally],
        random.Random(1),
        lambda _a, _r: [],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert sel is not None
    assert sel.engaged_targets == [diaochan]

    # 3. 免疫伤害状态下受到攻击不会触发反击；且当队友被直接置 0 后，伤害免疫同步实时失效
    diaochan2 = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        skills=[biyue],
    )
    diaochan2.battle_modifiers["counter_sources"] = {
        "test_counter": {
            "chance": 1.0,
            "damage_multiplier": 1.0,
            "scale_stat": "attack",
            "use_defense": False,
            "name": "测试反击",
        }
    }
    ally2 = _make_combatant(name="队友2", side="defender", hp=10000, max_hp=10000)
    enemy2 = _make_combatant(name="敌将2", side="attacker", attack=5000, hp=20000, max_hp=20000)
    apply_damage_results(
        enemy2,
        diaochan2,
        5000,
        _FixedRng(roll=0.99),
        actor_team=[enemy2],
        target_team=[diaochan2, ally2],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    enemy_hp_before_immune = enemy2.hp
    immune_hit = apply_damage_results(
        enemy2,
        diaochan2,
        5000,
        _FixedRng(roll=0.0),
        actor_team=[enemy2],
        target_team=[diaochan2, ally2],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert immune_hit.display_damage == 0
    assert immune_hit.counter_damage == 0
    assert enemy2.hp == enemy_hp_before_immune

    # 队友直接置 0 后，再次承受伤害时免疫实时失效并阵亡
    ally2.hp = 0
    fatal_after_alone = apply_damage_results(
        enemy2,
        diaochan2,
        5000,
        _FixedRng(roll=0.99),
        actor_team=[enemy2],
        target_team=[diaochan2, ally2],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert fatal_after_alone.target_defeated is True
    assert diaochan2.hp == 0


def test_biyue_v14_replay_isolation_and_report_compaction():
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)

    # 1. v14 历史回放隔离：不触发闭月
    diaochan_v14 = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        skills=[biyue],
    )
    ally_v14 = _make_combatant(name="队友", side="defender", hp=10000, max_hp=10000)
    attacker = _make_combatant(name="敌将", side="attacker", attack=5000)
    v14_app = apply_damage_results(
        attacker,
        diaochan_v14,
        5000,
        random.Random(1),
        actor_team=[attacker],
        target_team=[diaochan_v14, ally_v14],
        battle_engine_version="14",
    )
    assert v14_app.target_defeated is True
    assert diaochan_v14.hp == 0
    assert v14_app.reaction_passive_events == ()

    # 2. 完整战报压缩、还原与展示事件归并
    diaochan = _make_combatant(
        name="貂蝉",
        side="defender",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        attack=500,
        agility=100,
        luck=1,
        skills=[biyue],
    )
    ally = _make_combatant(name="护卫", side="defender", hp=50000, max_hp=50000, agility=50, luck=1)
    enemy = _make_combatant(name="强敌", side="attacker", hp=50000, max_hp=50000, attack=5000, agility=150, luck=1)
    diaochan.battle_modifiers["target_weight_multiplier"] = 10000.0

    sim = simulate_battle(
        [enemy],
        [diaochan, ally],
        random.Random(9),
        seed=9,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    compacted = compact_rounds_for_storage(sim.rounds)
    hydrated_r1 = [hydrate_event_for_display(ev) for ev in compacted[0]["events"]]
    displayed_r1 = prepare_passive_display_events(hydrated_r1)
    attack_row = next(ev for ev in displayed_r1 if ev.get("actor") == "强敌")
    assert any(p.get("effect") == "闭月" for p in attack_row.get("passive_events_after") or [])


@pytest.mark.django_db
def test_migration_0123_idempotent_unforgettable_and_rebirth_keeps_biyue(django_user_model):
    user = django_user_model.objects.create_user(username="diaochan_mig_user", password="pass123")
    manor = ensure_manor(user)

    base_tpl, _ = GuestTemplate.objects.update_or_create(
        key=DIAOCHAN_TEMPLATE_KEY,
        defaults={"name": "貂蝉", "rarity": GuestRarity.PURPLE, "archetype": "civil", "recruitable": True},
    )
    converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{base_tpl.pk}",
        defaults={"name": "貂蝉", "rarity": GuestRarity.ORANGE, "archetype": "civil"},
    )
    unrelated_converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{base_tpl.pk + 9999}",
        defaults={"name": "其他升阶门客", "rarity": GuestRarity.ORANGE, "archetype": "civil"},
    )
    existing_books = [
        Skill.objects.create(key=f"mig0123_book_{i}", name=f"存量书{i}", rarity="purple", kind="active")
        for i in range(1, 4)
    ]

    full_slot_diaochan = Guest.objects.create(manor=manor, template=base_tpl, level=50, status=GuestStatus.IDLE)
    for skill in existing_books:
        GuestSkill.objects.create(guest=full_slot_diaochan, skill=skill, source=GuestSkill.Source.BOOK)
    orange_diaochan = Guest.objects.create(manor=manor, template=converted_tpl, level=50, status=GuestStatus.IDLE)
    unrelated_guest = Guest.objects.create(
        manor=manor, template=unrelated_converted_tpl, level=50, status=GuestStatus.IDLE
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_0123.apply_diaochan_exclusive_passive_skill(apps, schema_editor)
    # 二次执行严格幂等
    migration_0123.apply_diaochan_exclusive_passive_skill(apps, schema_editor)

    assert list(base_tpl.initial_skills.values_list("key", flat=True)) == [DIAOCHAN_BIYUE_SKILL_KEY]
    assert list(converted_tpl.initial_skills.values_list("key", flat=True)) == [DIAOCHAN_BIYUE_SKILL_KEY]
    assert list(unrelated_converted_tpl.initial_skills.values_list("key", flat=True)) == []
    assert set(full_slot_diaochan.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0123_book_1",
        "mig0123_book_2",
        "mig0123_book_3",
        DIAOCHAN_BIYUE_SKILL_KEY,
    }
    assert list(orange_diaochan.guest_skills.values_list("skill__key", flat=True)) == [DIAOCHAN_BIYUE_SKILL_KEY]
    assert list(unrelated_guest.guest_skills.values_list("skill__key", flat=True)) == []

    # 不可遗忘，且重生卡保留「闭月」
    biyue_gs = full_slot_diaochan.guest_skills.get(skill__key=DIAOCHAN_BIYUE_SKILL_KEY)
    assert is_unforgettable_skill(biyue_gs.skill) is True
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(full_slot_diaochan, biyue_gs.pk)

    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_dc_rebirth_card",
        defaults={
            "name": "重生卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "effect_payload": {"action": "rebirth_guest"},
        },
    )
    rebirth_item = InventoryItem.objects.create(
        manor=manor,
        template=rebirth_tpl,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    use_guest_rebirth_card(manor, rebirth_item, full_slot_diaochan.pk)
    assert list(full_slot_diaochan.guest_skills.values_list("skill__key", flat=True)) == [DIAOCHAN_BIYUE_SKILL_KEY]
