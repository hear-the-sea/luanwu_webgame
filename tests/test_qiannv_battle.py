"""兰若寺角色战斗与羁绊。"""

import random
from pathlib import Path

import pytest
import yaml

from battle.combatants_pkg.core import Combatant
from battle.simulation import qiannv
from battle.simulation.attack_execution import perform_attack
from battle.support_effects import apply_support_incoming_damage, get_effective_luck
from battle.utils.status_effects import (
    capture_active_status_effects,
    consume_active_status_effects,
    handle_pre_action_status,
)


@pytest.fixture(scope="module")
def skills():
    path = Path(__file__).resolve().parents[1] / "data/guest_skills.yaml"
    return {s["key"]: dict(s, trigger_chance=1) for s in yaml.safe_load(path.read_text())["skills"]}


def unit(template, *skills, side="attacker", hp=100_000):
    return Combatant(
        name=template,
        template_key=template,
        skills=list(skills),
        side=side,
        hp=hp,
        max_hp=100_000,
        attack=500,
        defense=100,
        rarity="purple",
        luck=100,
        agility=100,
        priority=0,
        kind="guest",
        troop_strength=0,
        force_attr=300,
        intellect_attr=300,
        defense_attr=100,
        current_round=1,
    )


def hit(actor, allies, targets, seed=42):
    return perform_attack(actor, allies, targets, random.Random(seed))


def reduced(target):
    return apply_support_incoming_damage(target, 1000, existing_incoming_multiplier=1.0)


@pytest.mark.parametrize("bond,reference", [(False, "five_thunder_descent"), (True, "brahma_true_fire")])
def test_haoran_matches_reference_without_damage_reduction(skills, bond, reference):
    ning = unit(qiannv.NING, skills["qn_haoran"])
    other = unit("普通门客", hp=500)
    nie = unit(qiannv.NIE)
    allies = [ning, other, nie] if bond else [ning, other]
    assert get_effective_luck(ning, allies=allies) == (150 if bond else 100)
    assert get_effective_luck(other, allies=allies) == 100
    assert skills["qn_haoran"]["rarity"] == "purple"
    for hp in (100_000, 0, 500):
        nie.hp = hp
        ref = unit(qiannv.NING, skills[reference if hp else "five_thunder_descent"])
        event = hit(ning, allies, [unit("敌", side="defender")])
        control = hit(ref, [ref], [unit("敌", side="defender")])
        assert event["skills"] == ["浩然正气"]
        assert event["damage"] == control["damage"]
        assert event["additional_attacks"][0]["damage"] == control["additional_attacks"][0]["damage"]
        assert all(reduced(guest) == 1000 for guest in allies)
        assert get_effective_luck(ning, allies=allies) == (150 if bond and hp else 100)
        assert ning.skills[0]["damage_formula"] == skills["five_thunder_descent"]["damage_formula"]


def test_haoran_bond_starts_before_first_roll(skills, monkeypatch):
    from battle.constants import get_battle_config
    from battle.simulation import simulate_battle

    ning = unit(qiannv.NING, skills["qn_haoran"], side="defender")
    nie = unit(qiannv.NIE, side="defender")
    opponent = unit(qiannv.NING, skills["qn_haoran"])
    rolls = []
    monkeypatch.setattr("battle.skills.skill_trigger_chance", lambda luck: rolls.append(luck) or 1.0)
    result = simulate_battle(
        [opponent],
        [ning, nie],
        rng=random.Random(42),
        seed=42,
        travel_seconds=0,
        config=get_battle_config("task1"),
        max_rounds=3,
    )
    assert 150 in rolls and get_effective_luck(opponent) == 100
    assert any(e.get("skill_label") == "技能联动" for r in result.rounds for e in r["events"])
    assert "正气护体" not in str(result.rounds)


def test_haoran_weight_is_permanent_without_xiaoqian(skills):
    from battle.constants import get_battle_config
    from battle.simulation import simulate_battle
    from battle.simulation.target_selection import select_attack_targets, select_target_with_priority

    ning = unit(qiannv.NING, skills["qn_haoran"], side="defender")
    ally = unit("队友", side="defender")
    enemy = unit("敌")
    team = [ning, ally]
    rng = random.Random(42)
    result = simulate_battle(
        [enemy], team, rng=rng, seed=42, travel_seconds=0, config=get_battle_config("task1"), max_rounds=3
    )
    logs = [e for row in result.rounds for e in row["events"] if e.get("message") == "正气内敛，受击概率↓"]
    assert len(logs) == 1 and logs[0]["effect"] == "浩然正气"
    assert "skills" not in logs[0]
    assert ning.battle_modifiers["target_weight_multiplier"] == pytest.approx(0.6)
    assert ally.battle_modifiers.get("target_weight_multiplier", 1) == 1
    hits = sum(select_target_with_priority(enemy, team, rng) is ning for _ in range(10000))
    assert hits / 10000 == pytest.approx(0.375, abs=0.02)
    assert select_target_with_priority(enemy, [ning], rng) is ning
    ning.hp = 1
    selection = select_attack_targets(
        enemy, [enemy], team, rng, lambda *_: [dict(skills["qn_qiankun"], target_priority="lowest_hp_ratio")]
    )
    assert selection.engaged_targets == [ning, ally]


@pytest.mark.parametrize("hp,bonus", [(100000, 0), (75000, 0.075), (50000, 0.15), (20000, 0.24), (10000, 0.24)])
def test_tiandi_applies_current_hp_bonus_and_adds_qiankun_bonus(skills, hp, bonus):
    enemy = unit("敌", side="defender")
    plain = unit(qiannv.YAN, skills["qn_qiankun"])
    base = hit(plain, [plain], [enemy])
    yan = unit(qiannv.YAN, skills["qn_qiankun"], skills["qn_tiandi"], hp=hp)
    assert reduced(yan) == pytest.approx(920)
    enemy.status_effects["stunned"] = {"active": 1, "pending": 0}
    event = hit(yan, [yan], [enemy])
    assert event["skills"] == ["乾坤借法"]
    assert event["damage"] == pytest.approx(base["damage"] * (1.25 + bonus), abs=2)
    assert event["additional_attacks"][0]["damage"] == pytest.approx(
        base["additional_attacks"][0]["damage"] * (1 + bonus), abs=2
    )


def test_tiandi_guards_each_target_independently_once_per_action(skills):
    yan = unit(qiannv.YAN, skills["qn_tiandi"], hp=1500)
    ning, nie = unit(qiannv.NING), unit(qiannv.NIE)
    team = [yan, ning, nie]
    action = {}
    rng = random.Random(1)
    assert qiannv.redirect_target(ning, team, rng, action) is yan
    assert qiannv.redirect_target(nie, team, rng, action) is nie
    assert qiannv.redirect_target(ning, team, rng, action) is yan
    assert qiannv.redirect_target(yan, team, rng, action) is yan
    yan.hp = 0
    assert qiannv.redirect_target(ning, team, rng, action) is ning


class GuaranteedGuard(random.Random):
    def random(self):
        return 0.10


def test_guard_redirects_attack_before_damage_and_control(skills, monkeypatch):
    from battle.simulation import target_selection

    def run(redirect):
        yan = unit(qiannv.YAN, skills["qn_tiandi"], side="defender")
        yan.defense = yan.defense_attr = 2000
        yan.guest_id = 23
        ning = unit(qiannv.NING, side="defender")
        ning.guest_id = 42
        enemy = unit("妖", dict(skills["qn_bailing"], targets=1))
        monkeypatch.setattr(target_selection, "select_target_with_priority", lambda *a, **kw: ning if redirect else yan)
        event = perform_attack(enemy, [enemy], [ning, yan], GuaranteedGuard())
        assert ning.hp == 100_000 and not ning.status_effects
        assert "bound" in yan.status_effects
        segments = [event, *event["additional_attacks"]]
        for segment in segments:
            assert segment["target"] == yan.name
            assert segment["target_guest_id"] == yan.guest_id
            assert segment["target_template_key"] == qiannv.YAN
            assert segment["target_state"]["current"] == segment["target_hp_after"]
            if redirect:
                (passive,) = segment["passive_events_before"]
                assert passive["original_target_guest_id"] == ning.guest_id
                assert passive["effect"] == "天地无极" and ning.name in passive["message"]
                assert "lost" not in passive and "damage" not in passive
        assert sum(s["applied_damage"] for s in segments) == 100_000 - yan.hp
        return yan.hp

    assert run(True) == run(False)


def test_guard_aoe_and_death_mid_attack(skills, monkeypatch):
    from battle.simulation import target_selection

    yan = unit(qiannv.YAN, skills["qn_tiandi"], side="defender", hp=1)
    ning = unit(qiannv.NING, side="defender")
    nie = unit(qiannv.NIE, side="defender")
    actor = unit("敌", skills["qn_qiankun"])
    monkeypatch.setattr(target_selection, "select_target_with_priority", lambda *a, **kw: ning)
    event = perform_attack(actor, [actor], [ning, nie, yan], GuaranteedGuard())
    assert event["target"] == yan.name and event["kills"] == 1
    assert [hit["target"] for hit in event["additional_targets"]] == [nie.name]
    assert event["additional_attacks"][0]["target"] == ning.name
    assert ning.hp < ning.max_hp and nie.hp < nie.max_hp and yan.hp == 0


def test_bailing_bond_and_control_immunity(skills):
    nie = unit(qiannv.NIE, skills["qn_bailing"])
    ning = unit(qiannv.NING)
    target = unit("敌", side="defender")
    for seed in range(100):
        target.status_effects.clear()
        alone = hit(nie, [nie], [target], seed)
        target.status_effects.clear()
        target.hp = 100000
        paired = hit(nie, [nie, ning], [target], seed)
        if paired["status_inflicted"] and not alone["status_inflicted"]:
            break
    assert paired["status_inflicted"] == ["束缚"] and not alone["status_inflicted"]
    assert handle_pre_action_status(target, [])
    consume_active_status_effects(target, capture_active_status_effects(target))
    assert hit(nie, [nie, ning], [target], seed)["status_inflicted"] == []
    consume_active_status_effects(target, {})
    assert hit(nie, [nie, ning], [target], seed)["status_inflicted"] == ["束缚"]


def test_wedding_judge_and_black_mountain_thresholds(skills):
    boss = unit("task_qn_black", skills["city_felling_strike"], skills["qn_black_elite"], hp=49_999)
    judge = unit("task_qn_judge", skills["qn_judge"])
    defenders = [unit(str(i), side="defender") for i in range(4)]
    qiannv.protect_black_mountain([boss, judge])
    assert reduced(boss) == 850
    event = hit(boss, [boss, judge], defenders)
    assert event["skills"] == ["倾城一击"]
    assert len(event["additional_targets"]) == 2
    boss.current_round = 3
    assert reduced(boss) == 1000
    boss.hp = 29_999
    assert len(hit(boss, [boss, judge], defenders)["additional_targets"]) == 1
    assert not hit(boss, [boss, judge], defenders)["additional_targets"]


def test_wedding_judge_covers_priority_phase_and_first_two_standard_rounds(skills):
    from battle.constants import get_battle_config
    from battle.simulation import simulate_battle

    boss = unit("task_qn_black", skills["qn_black_elite"], side="defender", hp=200_000)
    boss.max_hp = 200_000
    judge = unit("task_qn_judge", skills["qn_judge"], side="defender", hp=200_000)
    judge.max_hp = 200_000
    vanguard = unit("先攻先锋", side="attacker", hp=200_000)
    vanguard.max_hp = 200_000
    vanguard.priority = -1
    simulate_battle(
        [vanguard],
        [boss, judge],
        rng=random.Random(42),
        seed=42,
        travel_seconds=0,
        config=get_battle_config("task1"),
        max_rounds=1,
    )
    assert boss.battle_state["qn_judge"] == 3
    for round_no in (1, 2, 3):
        boss.current_round = round_no
        assert reduced(boss) == 850
    boss.current_round = 4
    assert reduced(boss) == 1000


@pytest.mark.parametrize("key,expected", [("qn_tree", 12000), ("qn_tree_elite", 6000)])
def test_tree_drain(skills, key, expected):
    tree = unit("task_qn_tree", skills[key], hp=1000)
    qiannv.tree_drain(tree, 100_000, [])
    assert tree.hp == 1000 + expected


def test_guard_report_survives_compaction_as_part_of_the_attack(skills, monkeypatch):
    from django.template.loader import render_to_string

    from battle.report_compaction import compact_rounds_for_storage
    from battle.report_presentation import build_rounds_display
    from battle.simulation import target_selection
    from battle.simulation.battle_flow import _append_attack_event

    yan = unit(qiannv.YAN, skills["qn_tiandi"], skills["qn_qiankun"], side="defender")
    yan.name = "燕赤霞"
    nie = unit(qiannv.NIE, side="defender")
    nie.name = "聂小倩"
    enemy = unit("黑山老妖")
    monkeypatch.setattr(target_selection, "select_target_with_priority", lambda *a, **kw: nie)
    event = perform_attack(enemy, [enemy], [nie, yan], GuaranteedGuard())
    events = []
    _append_attack_event(events, event)
    rounds = compact_rounds_for_storage([{"round": 1, "events": events}])
    row = build_rounds_display(rounds, {}, left_side="attacker")[0]
    assert not row["right_events"]
    (attack,) = row["left_events"]
    assert attack["target"] == yan.name
    assert attack["applied_damage"] == yan.max_hp - yan.hp
    html = render_to_string(
        "battle/partials/attack_action_details.html",
        {
            "event": attack,
            "attack": attack,
            "round": row,
            "my_side": "attacker",
            "is_spectator": False,
        },
    )
    assert "天地无极" in html and "替聂小倩挡刀" in html
    assert 'class="event-target-name">燕赤霞<' in html
    assert html.count('class="event-damage-value"') == 1

    assert "剑气护体" in html and "减伤5%" in html
    assert html.index("替聂小倩挡刀") < html.index("event-damage-value") < html.index("剑气护体")


def test_bailing_lowers_weight_at_battle_start(skills):
    from battle.constants import get_battle_config
    from battle.simulation import simulate_battle

    nie = unit(qiannv.NIE, skills["qn_bailing"])
    ally = unit("队友")
    result = simulate_battle(
        [nie, ally],
        [unit("敌", side="defender")],
        rng=random.Random(42),
        seed=42,
        travel_seconds=0,
        config=get_battle_config("task1"),
        max_rounds=3,
    )
    assert nie.battle_modifiers["target_weight_multiplier"] == pytest.approx(0.8)
    assert ally.battle_modifiers.get("target_weight_multiplier", 1) == 1
    assert str(result.rounds).count("幽魂隐踪") == 1


def test_sword_qi_requires_guard_damage_and_caps_at_three(skills, monkeypatch):
    from battle.simulation import attack_execution, target_selection

    yan = unit(qiannv.YAN, skills["qn_tiandi"], skills["qn_qiankun"], side="defender")
    ning = unit(qiannv.NING, side="defender")
    enemy = unit("敌")

    def strike(target):
        monkeypatch.setattr(target_selection, "select_target_with_priority", lambda *a, **kw: target)
        return perform_attack(enemy, [enemy], [ning, yan], GuaranteedGuard())

    strike(yan)
    with monkeypatch.context() as patch:
        patch.setattr(attack_execution, "calculate_dodge_chance", lambda _: 1)
        assert strike(ning)["is_dodge"]
    qiannv.gain_sword_qi(yan, 0, [])
    assert "qn_sword_qi" not in yan.battle_state
    for level in (1, 2, 3, 3):
        event = strike(ning)
        assert event["target"] == yan.name and event["applied_damage"] > 0
        assert yan.battle_state["qn_sword_qi"] == level
        assert reduced(yan) == pytest.approx(920 * (1 - 0.05 * level))
    assert not event.get("passive_events_after")
    assert ning.hp == ning.max_hp


def test_sword_qi_consumed_once_for_all_targets_without_boosting_normal_attack(skills):
    def run(stacks):
        yan = unit(qiannv.YAN, skills["qn_tiandi"], skills["qn_qiankun"])
        for _ in range(stacks):
            qiannv.gain_sword_qi(yan, 1, [])
        targets = [unit(str(i), side="defender") for i in range(3)]
        event = hit(yan, [yan], targets)
        assert "qn_sword_qi" not in yan.battle_state
        assert reduced(yan) == pytest.approx(920)
        return event

    base, boosted = run(0), run(3)
    assert len(boosted["additional_targets"]) == 2
    assert (
        sum(e["effect"] == "乾坤借法" and "消耗3层剑气" in e["message"] for e in boosted["passive_events_before"]) == 1
    )
    for plain, burst in zip([base, *base["additional_targets"]], [boosted, *boosted["additional_targets"]]):
        assert burst["damage"] == pytest.approx(plain["damage"] * 1.30, abs=2)
    assert boosted["additional_attacks"][0]["damage"] == base["additional_attacks"][0]["damage"]


@pytest.mark.django_db
def test_migration_0117_renames_qn_qiankun_to_jiefa():
    import importlib
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guests.models import Skill

    migration = importlib.import_module("guests.migrations.0117_rename_qn_qiankun_to_jiefa")
    Skill.objects.update_or_create(
        key="qn_qiankun",
        defaults={"name": "乾坤正法", "description": "御剑催动乾坤正法横扫三名敌人", "kind": "active"},
    )
    schema = SimpleNamespace(connection=connection)
    migration.apply_rename_qn_qiankun(apps, schema)
    migration.apply_rename_qn_qiankun(apps, schema)

    skill = Skill.objects.get(key="qn_qiankun")
    assert skill.name == "乾坤借法"
    assert "乾坤借法" in skill.description
    assert "乾坤正法" not in skill.description
