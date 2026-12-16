"""战斗引擎 v12 保守锁敌加权机制与 v11 历史战报兼容性测试。"""

from __future__ import annotations

import copy
import random

import pytest

from battle.combatants_pkg.core import Combatant
from battle.random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    STAT_BALANCE_V11_ENGINE_VERSIONS,
    TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS,
)
from battle.simulation import simulate_battle
from battle.simulation.constants import V12_TROOP_TARGET_REFERENCE_FLOOR, V12_TROOP_TARGET_WEIGHT_EXPONENT
from battle.simulation.target_selection import (
    _effective_target_weight,
    _troop_strength_reference,
    select_attack_targets,
    select_target_with_priority,
)


def _unit(name: str, kind: str = "guest", side: str = "defender", **overrides) -> Combatant:
    troop_strength = overrides.pop("troop_strength", 200 if kind == "troop" else 0)
    values = dict(
        name=name,
        kind=kind,
        side=side,
        attack=500,
        defense=100,
        hp=max(10, troop_strength * 50) if kind == "troop" else 100_000,
        max_hp=max(10, troop_strength * 50) if kind == "troop" else 100_000,
        initial_hp=max(10, troop_strength * 50) if kind == "troop" else 100_000,
        rarity="purple",
        luck=0,
        agility=100,
        priority=0,
        troop_strength=troop_strength,
        initial_troop_strength=troop_strength,
        unit_attack=10,
        unit_defense=10,
        unit_hp=50,
    )
    values.update(overrides)
    return Combatant(**values)


def test_v12_version_registry_and_weight_formula_preserve_balanced_stacks():
    assert CURRENT_BATTLE_ENGINE_VERSION == "17"
    assert "12" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "13" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "14" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "15" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "16" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "17" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "12" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "13" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "14" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "15" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "16" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "17" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "11" not in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS

    guest = _unit("门客")
    main_a = _unit("刀圣", "troop", troop_strength=1000, troop_class="dao")
    main_b = _unit("枪王", "troop", troop_strength=1000, troop_class="qiang")
    fodder = _unit("探子炮灰", "troop", troop_strength=1, troop_class="")

    # 正常满编均分队列：参考值为 1000，每队主力权重严格等于 1.0，与门客同权
    ref_balanced = _troop_strength_reference([guest, main_a, main_b])
    assert ref_balanced == 1000.0
    assert _effective_target_weight(guest, ref_balanced) == 1.0
    assert _effective_target_weight(main_a, ref_balanced) == 1.0
    assert _effective_target_weight(main_b, ref_balanced) == 1.0

    # 1 兵炮灰权重按 (1/1000)**0.40 温和衰减，而非直接归零
    fodder_weight = _effective_target_weight(fodder, ref_balanced)
    assert fodder_weight == pytest.approx((1 / 1000) ** V12_TROOP_TARGET_WEIGHT_EXPONENT)
    assert 0.0 < fodder_weight < 0.1

    # 即使全场仅带 1 兵炮灰，仍受 V12_TROOP_TARGET_REFERENCE_FLOOR 约束
    ref_fodder_only = _troop_strength_reference([guest, fodder])
    assert ref_fodder_only == float(V12_TROOP_TARGET_REFERENCE_FLOOR)
    assert _effective_target_weight(fodder, ref_fodder_only) == pytest.approx(
        (1 / V12_TROOP_TARGET_REFERENCE_FLOOR) ** V12_TROOP_TARGET_WEIGHT_EXPONENT
    )


def test_v12_reduces_one_soldier_fodder_absorption_in_primary_counter_and_aoe_selection():
    # 刀圣（克制剑系）面对 1 队 1000 兵刀圣 + 4 队 1 兵剑系炮灰
    attacker_troop = _unit("敌方刀圣", "troop", "attacker", troop_strength=1000, troop_class="dao")
    main_guard = _unit("主力刀圣", "troop", "defender", troop_strength=1000, troop_class="dao")
    sword_fodders = [_unit(f"剑炮灰{i}", "troop", "defender", troop_strength=1, troop_class="jian") for i in range(4)]
    opponents = [main_guard, *sword_fodders]

    v11_hits_main = sum(
        select_target_with_priority(attacker_troop, opponents, random.Random(1000 + i), battle_engine_version="11")
        is main_guard
        for i in range(2000)
    )
    v12_hits_main = sum(
        select_target_with_priority(attacker_troop, opponents, random.Random(1000 + i), battle_engine_version="12")
        is main_guard
        for i in range(2000)
    )
    # v11 下 60% 克制 + 4/5 随机几乎全砍进 1 兵剑系炮灰；v12 下主力承担绝大多数火力，炮灰仅保留温和挡刀
    assert v11_hits_main / 2000 < 0.15
    assert v12_hits_main / 2000 > 0.65
    assert v12_hits_main / 2000 < 0.98

    # Boss 4 目标 AOE 扩展目标面对 4 门客 + 10 个 1 兵炮灰
    boss = _unit("敌方圣贤", "guest", "attacker")
    guests = [_unit(f"门客{i}", "guest", "defender") for i in range(4)]
    fodders = [_unit(f"炮灰{i}", "troop", "defender", troop_strength=1) for i in range(10)]
    aoe_skill = [{"key": "aoe", "kind": "active", "targets": 4}]

    def avg_guest_targets(version: str) -> float:
        total = 0
        for i in range(1000):
            sel = select_attack_targets(
                boss,
                [boss],
                [*guests, *fodders],
                random.Random(5000 + i),
                lambda *_: aoe_skill,
                battle_engine_version=version,
            )
            assert sel is not None
            total += sum(1 for unit in sel.engaged_targets if unit.kind == "guest")
        return total / 1000

    v11_guest_hits = avg_guest_targets("11")
    v12_guest_hits = avg_guest_targets("12")
    assert v12_guest_hits > v11_guest_hits + 0.8


def test_v11_battle_replay_remains_deterministic_and_unchanged():
    def make_teams():
        attackers = [
            _unit("攻方主将", "guest", "attacker", attack=900, defense=200),
            _unit("攻方刀圣", "troop", "attacker", troop_strength=800, troop_class="dao", attack=16000, unit_attack=20),
        ]
        defenders = [
            _unit("守方主将", "guest", "defender", attack=850, defense=200),
            _unit(
                "守方主力", "troop", "defender", troop_strength=800, troop_class="qiang", attack=16000, unit_attack=20
            ),
            _unit("守方炮灰", "troop", "defender", troop_strength=1, troop_class="jian", attack=6, unit_attack=6),
        ]
        return attackers, defenders

    a1, d1 = make_teams()
    a2, d2 = copy.deepcopy(a1), copy.deepcopy(d1)
    r1 = simulate_battle(a1, d1, random.Random(42), seed=42, travel_seconds=0, config={}, battle_engine_version="11")
    r2 = simulate_battle(a2, d2, random.Random(42), seed=42, travel_seconds=0, config={}, battle_engine_version="11")
    assert r1.winner == r2.winner
    assert r1.rounds == r2.rounds

    # 纯门客（无护院）战斗下，v12 与 v11 的战报及 RNG 消耗应 100% 一致
    g_atk = [_unit(f"攻客{i}", "guest", "attacker", attack=900, defense=200) for i in range(3)]
    g_def = [_unit(f"守客{i}", "guest", "defender", attack=850, defense=200) for i in range(3)]
    r_v11 = simulate_battle(
        copy.deepcopy(g_atk),
        copy.deepcopy(g_def),
        random.Random(99),
        seed=99,
        travel_seconds=0,
        config={},
        battle_engine_version="11",
    )
    r_v12 = simulate_battle(
        copy.deepcopy(g_atk),
        copy.deepcopy(g_def),
        random.Random(99),
        seed=99,
        travel_seconds=0,
        config={},
        battle_engine_version="12",
    )
    assert r_v11.winner == r_v12.winner
    assert r_v11.rounds == r_v12.rounds
