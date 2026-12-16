"""战斗引擎 v14 护院五气朝元大兵力双曲软上限衰减与历史版本回放兼容测试。"""

from __future__ import annotations

import copy
import random
from types import SimpleNamespace

import pytest

from battle.combatants_pkg.core import Combatant
from battle.random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS,
    GONG_MELEE_BASE_RATIO_ENGINE_VERSIONS,
    GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS,
    GROUPED_ATTACK_ENGINE_VERSIONS,
    GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS,
    GUEST_BURST_ENGINE_VERSIONS,
    GUEST_TROOP_BALANCE_ENGINE_VERSIONS,
    PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS,
    STAT_BALANCE_V11_ENGINE_VERSIONS,
    TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS,
    TROOP_FIRST_ENGINE_VERSIONS,
    TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS,
    TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS,
    VANGUARD_20_PERCENT_ENGINE_VERSIONS,
)
from battle.simulation import simulate_battle
from battle.simulation.damage_calculation import calculate_attack_damage
from battle.status_manager import (
    BATTLE_HEAL_EXCESS_DECAY_CONSTANT,
    BATTLE_HEAL_FULL_STRENGTH_THRESHOLD,
    apply_battle_heal,
    effective_battle_heal_strength,
    try_trigger_battle_heal_on_action,
)


class _AlwaysTriggerRng:
    def random(self) -> float:
        return 0.0


def _make_quan_troop(
    *,
    side: str = "attacker",
    current_strength: int = 5000,
    initial_strength: int = 8000,
    unit_hp: float = 130.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        name="拳圣",
        side=side,
        kind="troop",
        troop_class="quan",
        hp=int(current_strength * unit_hp),
        max_hp=int(initial_strength * unit_hp),
        troop_strength=current_strength,
        initial_troop_strength=initial_strength,
        unit_hp=unit_hp,
        tech_effects={"battle_heal_chance": 1.0, "battle_heal_amount": 0.10},
    )


def test_v14_version_registry_preserves_prior_rules_and_isolates_v13():
    assert CURRENT_BATTLE_ENGINE_VERSION == "17"
    assert "14" in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "15" in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "16" in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "17" in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "13" not in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "12" not in TROOP_BATTLE_HEAL_DECAY_V14_ENGINE_VERSIONS
    assert "14" in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS
    assert "15" in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS
    assert "16" in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS
    assert "17" in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS
    assert "13" not in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS
    assert "10" not in GONG_MELEE_BASE_RATIO_V14_ENGINE_VERSIONS

    for inherited in (
        GROUPED_ATTACK_ENGINE_VERSIONS,
        TROOP_FIRST_ENGINE_VERSIONS,
        GUEST_TROOP_BALANCE_ENGINE_VERSIONS,
        GUEST_BURST_ENGINE_VERSIONS,
        DEFERRED_QIANG_WANG_COUNTER_ENGINE_VERSIONS,
        GUEST_ACTION_CONSISTENCY_ENGINE_VERSIONS,
        VANGUARD_20_PERCENT_ENGINE_VERSIONS,
        GONG_MELEE_BASE_RATIO_ENGINE_VERSIONS,
        STAT_BALANCE_V11_ENGINE_VERSIONS,
        TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS,
        PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS,
    ):
        assert "14" in inherited
        assert "15" in inherited
        assert "16" in inherited
        assert "17" in inherited
    assert "14" not in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS
    assert "15" not in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS
    assert "16" not in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS
    assert "17" not in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS


def test_effective_battle_heal_strength_curve_is_continuous_monotonic_and_bounded():
    assert BATTLE_HEAL_FULL_STRENGTH_THRESHOLD == 1000.0
    assert BATTLE_HEAL_EXCESS_DECAY_CONSTANT == 1000.0

    # 1000 名以内全额计算
    assert effective_battle_heal_strength(0.0) == 0.0
    assert effective_battle_heal_strength(500.0) == 500.0
    assert effective_battle_heal_strength(1000.0) == 1000.0

    # 超过 1000 名按双曲软上限平滑递减，等效上限 2000 名
    assert effective_battle_heal_strength(2000.0) == pytest.approx(1500.0)
    assert effective_battle_heal_strength(3000.0) == pytest.approx(1000.0 + 2000.0 / 3.0)
    assert effective_battle_heal_strength(5000.0) == pytest.approx(1800.0)
    assert effective_battle_heal_strength(8000.0) == pytest.approx(1875.0)
    assert effective_battle_heal_strength(10000.0) == pytest.approx(1900.0)

    samples = [100.0, 500.0, 1000.0, 1001.0, 2000.0, 5000.0, 10000.0, 100000.0]
    values = [effective_battle_heal_strength(x) for x in samples]
    assert all(a < b for a, b in zip(values, values[1:]))
    assert all(v < 2000.0 for v in values)


@pytest.mark.parametrize(
    ("side", "current_strength", "expected_v14", "expected_v13"),
    [
        ("attacker", 500, 50, 50),
        ("defender", 500, 65, 65),
        ("attacker", 1000, 100, 100),
        ("defender", 1000, 130, 130),
        ("attacker", 2000, 150, 200),
        ("defender", 2000, 195, 260),
        ("attacker", 5000, 180, 500),
        ("defender", 5000, 234, 650),
        ("attacker", 10000, 190, 1000),
        ("defender", 10000, 247, 1300),
    ],
)
def test_v14_troop_battle_heal_decays_above_1000_and_preserves_v13(
    side: str,
    current_strength: int,
    expected_v14: int,
    expected_v13: int,
):
    initial_strength = current_strength + 2000
    troop_v14 = _make_quan_troop(side=side, current_strength=current_strength, initial_strength=initial_strength)
    troop_v13 = _make_quan_troop(side=side, current_strength=current_strength, initial_strength=initial_strength)

    event_v14 = try_trigger_battle_heal_on_action(troop_v14, _AlwaysTriggerRng(), battle_engine_version="14")
    event_v13 = try_trigger_battle_heal_on_action(troop_v13, _AlwaysTriggerRng(), battle_engine_version="13")

    assert event_v14 is not None
    assert event_v13 is not None
    assert event_v14["heal_strength"] == expected_v14
    assert event_v14["healed"] == int(expected_v14 * 130.0)
    assert troop_v14.troop_strength == current_strength + expected_v14
    assert event_v13["heal_strength"] == expected_v13
    assert troop_v13.troop_strength == current_strength + expected_v13


def test_v14_troop_heal_respects_initial_strength_cap_and_does_not_affect_guests():
    # 距离满编只差 40 人时，v14 同样不得超出初始兵力
    near_full = _make_quan_troop(side="defender", current_strength=4960, initial_strength=5000)
    heals = apply_battle_heal([near_full], _AlwaysTriggerRng(), battle_engine_version="14")
    assert len(heals) == 1
    assert heals[0]["heal_strength"] == 40
    assert near_full.troop_strength == 5000
    assert near_full.hp == near_full.max_hp

    # 门客分支不受护院人数衰减影响
    guest = SimpleNamespace(
        name="武宗门客",
        side="attacker",
        kind="guest",
        troop_class="",
        hp=50_000,
        max_hp=100_000,
        tech_effects={"battle_heal_chance": 1.0, "battle_heal_amount": 0.10},
    )
    guest_heals = apply_battle_heal([guest], _AlwaysTriggerRng(), battle_engine_version="14")
    assert len(guest_heals) == 1
    assert guest_heals[0]["healed"] == 5000
    assert guest.hp == 55_000


def test_v14_simulate_battle_caps_large_quan_heal_while_v13_replay_is_deterministic():
    def _build_pair():
        attacker = Combatant(
            name="枪王",
            side="attacker",
            kind="troop",
            rarity="troop",
            attack=44 * 5000,
            defense=20 * 5000,
            hp=144 * 5000,
            max_hp=144 * 5000,
            initial_hp=144 * 5000,
            agility=50,
            luck=30,
            priority=0,
            troop_strength=5000,
            initial_troop_strength=5000,
            unit_attack=44,
            unit_defense=20,
            unit_hp=144,
            template_key="qiang_wang",
            troop_class="qiang",
            tech_effects={},
        )
        defender = Combatant(
            name="拳圣",
            side="defender",
            kind="troop",
            rarity="troop",
            attack=40 * 5000,
            defense=14 * 5000,
            hp=130 * 5000,
            max_hp=130 * 5000,
            initial_hp=130 * 5000,
            agility=38,
            luck=30,
            priority=0,
            troop_strength=5000,
            initial_troop_strength=5000,
            unit_attack=40,
            unit_defense=14,
            unit_hp=130,
            template_key="quan_sheng",
            troop_class="quan",
            tech_effects={"battle_heal_chance": 1.0, "battle_heal_amount": 0.10},
        )
        return [attacker], [defender]

    atk_v14, def_v14 = _build_pair()
    res_v14 = simulate_battle(
        atk_v14,
        def_v14,
        random.Random(2026),
        seed=2026,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="14",
    )
    atk_v13_a, def_v13_a = _build_pair()
    res_v13_a = simulate_battle(
        atk_v13_a,
        def_v13_a,
        random.Random(2026),
        seed=2026,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="13",
    )
    atk_v13_b, def_v13_b = copy.deepcopy(_build_pair())
    res_v13_b = simulate_battle(
        atk_v13_b,
        def_v13_b,
        random.Random(2026),
        seed=2026,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="13",
    )

    # 历史版本 v13 回放严格确定性一致
    assert res_v13_a.rounds == res_v13_b.rounds

    v14_heals = [
        ev["heal_strength"]
        for rnd in res_v14.rounds
        for ev in rnd.get("events", [])
        if ev.get("type") == "heal" and ev.get("effect") == "五气朝元"
    ]
    v13_heals = [
        ev["heal_strength"]
        for rnd in res_v13_a.rounds
        for ev in rnd.get("events", [])
        if ev.get("type") == "heal" and ev.get("effect") == "五气朝元"
    ]
    assert v14_heals and v13_heals
    # 5000 防守拳圣在 v14 下单次复活严格低于 260，而 v13 第一口即超过 500
    assert max(v14_heals) < 260
    assert v13_heals[0] > 500
    assert v14_heals[0] < v13_heals[0]


def test_v14_gong_melee_base_ratio_is_08_and_preserves_v10_to_v13_and_v9():
    class _FixedRng:
        def uniform(self, a: float, b: float) -> float:
            return (a + b) / 2.0

        def random(self) -> float:
            return 0.99

    archer = Combatant(
        name="箭神",
        side="attacker",
        kind="troop",
        rarity="troop",
        attack=30 * 500,
        defense=12 * 500,
        hp=90 * 500,
        max_hp=90 * 500,
        initial_hp=90 * 500,
        agility=18,
        luck=30,
        priority=-2,
        troop_strength=500,
        initial_troop_strength=500,
        unit_attack=30,
        unit_defense=12,
        unit_hp=90,
        template_key="arrow_god",
        troop_class="gong",
        tech_effects={"melee_attack_bonus": 1.0, "extra_range_damage": 0.85},
    )
    target = Combatant(
        name="靶子",
        side="defender",
        kind="guest",
        rarity="orange",
        attack=100,
        defense=0,
        hp=1_000_000,
        max_hp=1_000_000,
        initial_hp=1_000_000,
        agility=10,
        luck=30,
        priority=0,
        troop_strength=0,
    )

    v14_melee = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=0, battle_engine_version="14")
    v13_melee = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=0, battle_engine_version="13")
    v10_melee = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=0, battle_engine_version="10")
    v9_melee = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=0, battle_engine_version="9")
    v14_ranged = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=-1, battle_engine_version="14")
    v13_ranged = calculate_attack_damage(archer, target, [], _FixedRng(), round_priority=-1, battle_engine_version="13")

    # 30 * 500 = 15000；满级短刃杀法 (+100%) 叠乘在近战基础倍率之上
    assert v14_melee.damage == 24000  # 15000 * 0.8 * 2.0
    assert v13_melee.damage == 15000  # 15000 * 0.5 * 2.0
    assert v10_melee.damage == 15000  # 15000 * 0.5 * 2.0
    assert v9_melee.damage == 30000  # 15000 * 1.0 * 2.0
    # 远程回合不受近战基础倍率影响
    assert v14_ranged.damage == 15000
    assert v13_ranged.damage == 15000
