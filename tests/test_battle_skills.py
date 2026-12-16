import random
from types import SimpleNamespace

import pytest

from battle.combat_math import SLAUGHTER_MULTIPLIER, effective_attack_value, effective_defense_value, troop_unit_hp
from battle.combatants_pkg.guest_builder import serialize_skills
from battle.simulation.constants import (
    GUEST_SKILL_VS_GUEST_MULTIPLIER,
    GUEST_SKILL_VS_TROOP_MULTIPLIER,
    GUEST_VS_GUEST_DAMAGE_MULTIPLIER,
)
from battle.simulation.damage_calculation import calculate_attack_damage, process_status_effects
from battle.skills import apply_skill_statuses, skill_damage_bonus, trigger_skills
from battle.status_manager import prepare_combatants_for_round
from battle.utils.status_effects import (
    capture_active_status_effects,
    consume_active_status_effects,
    get_damage_penalty,
    handle_pre_action_status,
)
from core.exceptions import GameError


def make_unit(**kwargs):
    defaults = {
        "name": "Tester",
        "attack": 200,
        "defense": 100,
        "hp": 1000,
        "max_hp": 1000,
        "side": "attacker",
        "rarity": "legendary",
        "luck": 500,
        "agility": 120,
        "priority": 0,
        "kind": "guest",
        "troop_strength": 0,
        "initial_troop_strength": 0,
        "unit_attack": 0,
        "unit_defense": 0,
        "unit_hp": 0,
        "status_effects": {},
        "skills": [],
        "has_acted_this_round": False,
        "current_round": 0,
        "last_round_acted": 0,
        "troop_class": "",
        "tech_effects": {},
    }
    defaults.update(kwargs)
    if defaults["initial_troop_strength"] == 0 and defaults["troop_strength"]:
        defaults["initial_troop_strength"] = defaults["troop_strength"]
    return SimpleNamespace(**defaults)


class FixedRng:
    def uniform(self, _a, _b):
        return 1.0

    def random(self):
        return 1.0


class _SkillCollection:
    def __init__(self, skills):
        self._skills = skills

    def all(self):
        return list(self._skills)


def test_trigger_skills_allows_only_one_active():
    """
    测试技能触发规则：
    - 所有技能的触发率由运势决定：0.95 * (luck * 660) / (300 * (luck + 360))，上限95%
    - 主动技能最多触发1个
    - 被动技能可以全部触发

    使用 luck=300 确保触发率达到95%上限，配合固定种子保证测试稳定性。
    """
    attacker = make_unit(
        luck=300,  # 高运势确保95%触发率：0.95 * (300 * 660) / (300 * 660) = 95%
        skills=[
            {"name": "Active A", "kind": "active"},
            {"name": "Active B", "kind": "active"},
            {"name": "Passive Spur", "kind": "passive"},
        ],
    )
    rng = random.Random(0)

    triggered = trigger_skills(attacker, rng)

    actives = [skill for skill in triggered if skill["kind"] == "active"]
    passives = [skill for skill in triggered if skill["kind"] == "passive"]
    assert len(actives) == 1  # 最多1个主动技能
    assert len(passives) == 1  # 被动技能触发


def test_skill_trigger_chance_hyperbolic_curve_anchors_and_diminishing_returns():
    from core.game_data.equipment_value import skill_trigger_chance

    # 下限与上限
    assert skill_trigger_chance(0) == pytest.approx(0.05)
    assert skill_trigger_chance(1) == pytest.approx(0.05)
    assert skill_trigger_chance(300) == pytest.approx(0.95)
    assert skill_trigger_chance(500) == pytest.approx(0.95)

    # 关键锚点（K=360，300 封顶 95%）
    assert skill_trigger_chance(50) == pytest.approx(0.95 * (50 * 660) / (300 * 410))
    assert skill_trigger_chance(120) == pytest.approx(0.5225)
    assert skill_trigger_chance(145) == pytest.approx(0.95 * (145 * 660) / (300 * 505))

    # 前期边际收益严格大于中期与后期
    gain_early = skill_trigger_chance(70) - skill_trigger_chance(50)
    gain_mid = skill_trigger_chance(160) - skill_trigger_chance(140)
    gain_late = skill_trigger_chance(280) - skill_trigger_chance(260)
    assert gain_early > gain_mid > gain_late > 0


def test_trigger_skills_uses_canonical_luck_curve():
    from core.game_data.equipment_value import skill_trigger_chance

    class _ThresholdRng:
        def __init__(self, value: float):
            self._value = value

        def random(self) -> float:
            return self._value

        def choice(self, seq):
            return seq[0]

    attacker = make_unit(luck=120, skills=[{"name": "Active A", "kind": "active"}])
    expected = skill_trigger_chance(120)
    assert len(trigger_skills(attacker, _ThresholdRng(expected - 1e-6))) == 1
    assert trigger_skills(attacker, _ThresholdRng(expected + 1e-6)) == []


def test_serialize_skills_preserves_passive_config_for_template_skills():
    passive_skill = SimpleNamespace(
        key="gl_top_nine_yang_guard",
        name="九阳护体",
        base_power=0,
        base_probability=0.75,
        kind="passive",
        status_effect="",
        status_probability=0.0,
        status_duration=1,
        damage_formula={},
        targets=1,
        passive_config={
            "triggers": [
                {
                    "timing": "action_before",
                    "effects": [{"type": "heal_ratio", "value": 0.05, "max_hp_based": True}],
                }
            ]
        },
    )
    guest = SimpleNamespace(
        pk=None,
        template=SimpleNamespace(initial_skills=_SkillCollection([passive_skill])),
    )

    payload = serialize_skills(guest)

    assert payload[0]["kind"] == "passive"
    assert "probability" not in payload[0]
    assert payload[0]["passive_config"]["triggers"][0]["timing"] == "action_before"


def test_skill_damage_bonus_uses_calculator(monkeypatch):
    attacker = make_unit(attack=300, force_attr=200)
    target = make_unit(defense=150)
    skill = {
        "name": "Formula",
        "damage_formula": {
            "base": 10,
            "ally": {"force": 0.1},
            "enemy": {"defense": 0.05},
        },
    }
    bonus = skill_damage_bonus([skill], attacker, target)
    expected = 10 + 0.1 * attacker.force_attr - 0.05 * target.defense
    assert bonus == pytest.approx(expected)


@pytest.mark.parametrize("force,intellect", [(400, 400), (600, 400), (400, 600), (900, 400)])
def test_minimum_attribute_formula_rewards_balanced_stats(force, intellect):
    actor = make_unit(force_attr=force, intellect_attr=intellect)
    target = make_unit(defense=150)
    skill = {
        "damage_formula": {
            "base": 5000,
            "ally_min": {"stats": ["force", "intellect"], "coefficient": 15},
            "enemy": {"defense": 0.3},
        }
    }
    bonus = skill_damage_bonus([skill], actor, target)
    assert bonus == pytest.approx(5000 + 7.5 * force + 7.5 * intellect - 7.5 * abs(force - intellect) - 45)
    assert bonus == pytest.approx(10955)


@pytest.mark.parametrize("kind", ["guest", "troop"])
def test_minimum_formula_uses_unit_defense_and_target_specific_skill_multiplier(kind):
    actor = make_unit(attack=0, force_attr=500, intellect_attr=400)
    target = make_unit(
        kind=kind,
        side="defender",
        defense=10000,
        unit_defense=2.5,
        troop_strength=200 if kind == "troop" else 0,
        unit_hp=10,
    )
    skill = {
        "damage_formula": {
            "base": 5000,
            "ally_min": {"stats": ["force", "intellect"], "coefficient": 15},
            "enemy": {"defense": 0.3},
        }
    }
    defense = 2.5 if kind == "troop" else 10000
    result = calculate_attack_damage(actor, target, skills=[skill], rng=FixedRng(), round_priority=0)
    skill_multiplier = 1.4 if kind == "troop" else 1.60
    assert result.damage == int((5000 + 15 * 400 - 0.3 * defense) * skill_multiplier)


def test_minimum_formula_adds_to_existing_linear_terms():
    actor = make_unit(force_attr=100, intellect_attr=40)
    target = make_unit(defense=50)
    skill = {
        "damage_formula": {
            "base": 10,
            "ally": {"force": 2},
            "enemy": {"defense": 0.5},
            "ally_min": {"stats": ["force", "intellect"], "coefficient": 3},
        }
    }
    assert skill_damage_bonus([skill], actor, target) == 305


@pytest.mark.parametrize(
    "term",
    [
        None,
        {},
        {"stats": ["force", "force"], "coefficient": 14},
        {"stats": ["force", "unknown"], "coefficient": 14},
        {"stats": ["force", "intellect"], "coefficient": True},
        {"stats": ["force", "intellect"], "coefficient": float("inf")},
        {"stats": ["force", "intellect"], "coefficient": "14"},
    ],
)
def test_minimum_formula_rejects_invalid_schema_in_runtime_and_yaml(term):
    from battle.utils.battle_calculator import calculate_skill_bonus
    from core.utils.yaml_validators import validate_guest_skills

    skill = {"key": "formula_test", "name": "公式测试", "rarity": "purple", "damage_formula": {"ally_min": term}}
    assert not validate_guest_skills({"skills": [skill]}).is_valid
    with pytest.raises(ValueError):
        calculate_skill_bonus(skill, make_unit(), make_unit())


def test_minimum_formula_yaml_accepts_valid_schema():
    from core.utils.yaml_validators import validate_guest_skills

    skill = {
        "key": "formula_test",
        "name": "公式测试",
        "rarity": "purple",
        "damage_formula": {"ally_min": {"stats": ["force", "intellect"], "coefficient": 14}},
    }
    assert validate_guest_skills({"skills": [skill]}).is_valid


def test_apply_skill_statuses_respects_pending(monkeypatch):
    target = make_unit(status_effects={}, has_acted_this_round=True)
    skills = [
        {
            "name": "Stun",
            "status_effect": "stunned",
            "status_probability": 1.0,
            "status_duration": 2,
        }
    ]
    rng = random.Random(0)

    inflicted = apply_skill_statuses(skills, target, rng)

    assert inflicted == ["眩晕"]
    payload = target.status_effects["stunned"]
    assert payload["pending"] == 2  # deferred because unit already acted
    assert payload["active"] == 0


def test_prepare_combatants_for_round_promotes_pending():
    stunned = {"active": 0, "pending": 2}
    frozen = {"active": 1, "pending": 0}
    ally = make_unit(status_effects={"stunned": stunned, "frozen": frozen}, has_acted_this_round=True)
    enemy = make_unit(status_effects={}, has_acted_this_round=True)

    prepare_combatants_for_round([ally], [enemy], round_no=3, promote_pending=True)

    assert ally.has_acted_this_round is False
    assert enemy.has_acted_this_round is False
    assert ally.current_round == 3
    assert enemy.current_round == 3
    assert ally.status_effects["stunned"]["active"] == 2
    assert ally.status_effects["stunned"]["pending"] == 0


def test_weakened_duration_one_affects_exactly_one_action_opportunity():
    actor = make_unit(status_effects={"weakened": {"active": 1, "pending": 0}})

    active_at_start = capture_active_status_effects(actor)

    assert get_damage_penalty(actor) == pytest.approx(0.3)
    consume_active_status_effects(actor, active_at_start)
    assert get_damage_penalty(actor) == 0
    assert "weakened" not in actor.status_effects


def test_weakened_duration_two_affects_two_action_opportunities():
    actor = make_unit(status_effects={"weakened": {"active": 2, "pending": 0}})

    first_action = capture_active_status_effects(actor)
    consume_active_status_effects(actor, first_action)
    assert actor.status_effects["weakened"]["active"] == 1

    second_action = capture_active_status_effects(actor)
    consume_active_status_effects(actor, second_action)
    assert "weakened" not in actor.status_effects


def test_pending_status_only_starts_consuming_on_next_action():
    actor = make_unit(status_effects={"weakened": {"active": 0, "pending": 1}})

    current_action = capture_active_status_effects(actor)
    consume_active_status_effects(actor, current_action)
    assert actor.status_effects["weakened"]["pending"] == 1

    prepare_combatants_for_round([actor], [], round_no=2, promote_pending=True)
    next_action = capture_active_status_effects(actor)
    assert get_damage_penalty(actor) == pytest.approx(0.3)
    consume_active_status_effects(actor, next_action)
    assert "weakened" not in actor.status_effects


def test_control_status_is_consumed_once_when_action_is_skipped():
    actor = make_unit(status_effects={"stunned": {"active": 2, "pending": 0}}, current_round=1)
    events = []
    active_at_start = capture_active_status_effects(actor)

    assert handle_pre_action_status(actor, events) is True
    assert actor.status_effects["stunned"]["active"] == 2

    consume_active_status_effects(actor, active_at_start)
    consume_active_status_effects(actor, active_at_start)
    assert actor.status_effects["stunned"]["active"] == 1


def test_effective_defense_value_guest_vs_troop_uses_unit_stat():
    troop = make_unit(kind="troop", defense=360, troop_strength=180, initial_troop_strength=180, unit_defense=30)
    guest = make_unit(kind="guest")
    value = effective_defense_value(troop, guest)
    import math

    expected = max(1.0, 30 * max(1.0, math.sqrt(180) / 2.0))
    assert value == pytest.approx(expected)


def test_effective_defense_value_troop_vs_troop_scales():
    troop = make_unit(kind="troop", defense=360, troop_strength=180, initial_troop_strength=180, unit_defense=30)
    attacker = make_unit(kind="troop", troop_strength=120, initial_troop_strength=120)
    value = effective_defense_value(troop, attacker)
    import math

    expected = max(1.0, 30 * max(1.0, math.sqrt(180) / 2.0))
    assert value == pytest.approx(expected)


def test_effective_attack_value_troop_vs_guest_uses_full_strength_multiplier():
    troop = make_unit(kind="troop", unit_attack=50, troop_strength=100, initial_troop_strength=100)
    guest = make_unit(kind="guest")
    value = effective_attack_value(troop, guest)
    expected = max(1.0, 50 * max(1.0, 100 / 1.0))
    assert value == pytest.approx(expected)


def test_effective_attack_value_troop_vs_troop_uses_standard_multiplier():
    troop = make_unit(kind="troop", unit_attack=40, troop_strength=120, initial_troop_strength=120)
    enemy = make_unit(kind="troop")
    value = effective_attack_value(troop, enemy)
    expected = max(1.0, 40 * max(1.0, 120 / 1.0))
    assert value == pytest.approx(expected)


def test_troop_unit_hp_prefers_explicit_unit_hp():
    troop = make_unit(kind="troop", unit_hp=80)
    assert troop_unit_hp(troop) == 80


def test_troop_unit_hp_falls_back_to_average():
    troop = make_unit(kind="troop", unit_hp=0, max_hp=500, troop_strength=50, initial_troop_strength=50)
    troop.unit_hp = None
    assert troop_unit_hp(troop) == max(1, int(500 / 50))


def test_effective_attack_value_rejects_invalid_current_troop_strength():
    troop = make_unit(kind="troop", unit_attack=40, troop_strength="bad", initial_troop_strength=120)
    enemy = make_unit(kind="troop")

    with pytest.raises(GameError, match="战斗数据异常，请稍后重试"):
        effective_attack_value(troop, enemy)


def test_effective_defense_value_rejects_invalid_unit_defense():
    troop = make_unit(kind="troop", defense=360, troop_strength=180, initial_troop_strength=180, unit_defense="bad")
    attacker = make_unit(kind="troop", troop_strength=120, initial_troop_strength=120)

    with pytest.raises(GameError, match="数据异常，请稍后重试"):
        effective_defense_value(troop, attacker)


def test_troop_unit_hp_rejects_invalid_max_hp():
    troop = make_unit(kind="troop", unit_hp=None, max_hp="bad", troop_strength=50, initial_troop_strength=50)

    with pytest.raises(GameError, match="数据异常，请稍后重试"):
        troop_unit_hp(troop)


def test_guest_vs_troop_normal_attack_uses_slaughter_multiplier():
    actor = make_unit(kind="guest", attack=1000, priority=0)
    target = make_unit(kind="troop", side="defender", unit_defense=10, troop_strength=200, unit_hp=10)
    rng = FixedRng()

    result = calculate_attack_damage(actor, target, skills=[], rng=rng, round_priority=0, battle_engine_version="10")

    reduction = target.unit_defense / (target.unit_defense + 50)
    base_damage = actor.attack * (1 - reduction)
    expected = int(base_damage * SLAUGHTER_MULTIPLIER)
    assert result.damage == expected


def test_guest_vs_troop_damage_keeps_fractional_unit_defense_until_damage_rounding():
    actor = make_unit(kind="guest", attack=1000, priority=0)
    target = make_unit(kind="troop", side="defender", unit_defense=2.5, troop_strength=200, unit_hp=10)
    rng = FixedRng()

    result = calculate_attack_damage(actor, target, skills=[], rng=rng, round_priority=0, battle_engine_version="10")

    reduction = target.unit_defense / (target.unit_defense + 50)
    base_damage = actor.attack * (1 - reduction)
    assert result.damage == int(base_damage * SLAUGHTER_MULTIPLIER)


def test_guest_vs_troop_skill_damage_uses_three_times_skill_multiplier():
    actor = make_unit(kind="guest", attack=1000, priority=0)
    target = make_unit(kind="troop", side="defender", unit_defense=10, troop_strength=200, unit_hp=10)
    skill = {"name": "Flat Bonus", "damage_formula": {"base": 2000}}
    rng = FixedRng()

    result = calculate_attack_damage(
        actor, target, skills=[skill], rng=rng, round_priority=0, battle_engine_version="10"
    )

    reduction = target.unit_defense / (target.unit_defense + 50)
    base_damage = actor.attack * (1 - reduction)
    expected = int(base_damage * SLAUGHTER_MULTIPLIER + 2000 * GUEST_SKILL_VS_TROOP_MULTIPLIER)
    assert result.damage == expected


def test_guest_vs_guest_normal_attack_uses_fifteen_times_multiplier():
    actor = make_unit(kind="guest", attack=1000, priority=0)
    target = make_unit(kind="guest", side="defender", defense=300)
    rng = FixedRng()

    result = calculate_attack_damage(actor, target, skills=[], rng=rng, round_priority=0, battle_engine_version="10")

    reduction = target.defense / (target.defense + 600)
    base_damage = actor.attack * (1 - reduction)
    assert GUEST_VS_GUEST_DAMAGE_MULTIPLIER == 15.0
    expected = int(base_damage * GUEST_VS_GUEST_DAMAGE_MULTIPLIER)
    assert result.damage == expected


def test_guest_vs_guest_skill_damage_uses_independent_skill_multiplier():
    actor = make_unit(kind="guest", attack=1000, priority=0)
    target = make_unit(kind="guest", side="defender", defense=300)
    skill = {"name": "Flat Bonus", "damage_formula": {"base": 2000}}
    rng = FixedRng()

    result = calculate_attack_damage(
        actor, target, skills=[skill], rng=rng, round_priority=0, battle_engine_version="10"
    )

    reduction = target.defense / (target.defense + 600)
    base_damage = actor.attack * (1 - reduction)
    assert GUEST_VS_GUEST_DAMAGE_MULTIPLIER == 15.0
    assert GUEST_SKILL_VS_GUEST_MULTIPLIER == 2.0
    expected = int(base_damage * GUEST_VS_GUEST_DAMAGE_MULTIPLIER + 2000 * GUEST_SKILL_VS_GUEST_MULTIPLIER)
    assert result.damage == expected


def test_process_status_effects_damage_penalty_requires_damage_argument():
    actor = make_unit()
    target = make_unit(side="defender")
    rng = FixedRng()

    with pytest.raises(AssertionError, match="damage_penalty phase requires 'damage'"):
        process_status_effects(actor, target, [], rng, phase="damage_penalty")


def test_process_status_effects_damage_penalty_applies_penalty_without_rng(monkeypatch):
    actor = make_unit(status_effects={"morale_down": {"active": 2, "pending": 0}})
    target = make_unit(side="defender")
    calls = {"random": 0}

    class _CountingRng(FixedRng):
        def random(self):
            calls["random"] += 1
            return super().random()

    monkeypatch.setattr("battle.simulation.damage_calculation.get_damage_penalty", lambda _actor: 0.25)

    damage = process_status_effects(actor, target, [], _CountingRng(), phase="damage_penalty", damage=100)

    assert damage == 75
    assert calls["random"] == 0


def test_process_status_effects_keeps_fractional_damage_until_finalization(monkeypatch):
    actor = make_unit(status_effects={"morale_down": {"active": 2, "pending": 0}})
    target = make_unit(side="defender")

    monkeypatch.setattr("battle.simulation.damage_calculation.get_damage_penalty", lambda _actor: 0.25)

    damage = process_status_effects(actor, target, [], FixedRng(), phase="damage_penalty", damage=101.5)

    assert damage == pytest.approx(76.125)
