"""战斗引擎 v13 先攻门客仅先攻回合 0.8 伤害衰减与历史版本回放兼容测试。"""

from __future__ import annotations

import copy
import random

import pytest

from battle.combatants_pkg.core import Combatant
from battle.random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS,
    STAT_BALANCE_V11_ENGINE_VERSIONS,
    TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS,
)
from battle.simulation import simulate_battle
from battle.simulation.damage_calculation import calculate_attack_damage


class _FixedRng:
    def __init__(self, value: float = 0.9):
        self.value = value

    def uniform(self, a: float, b: float) -> float:
        return (a + b) / 2.0

    def random(self) -> float:
        return self.value


SHENYI_POXU = {
    "key": "shenyi_poxu",
    "name": "神意破虚",
    "kind": "active",
    "trigger_chance": 1.0,
    "damage_formula": {
        "base": 3500,
        "ally_min": {"stats": ["force", "intellect"], "coefficient": 24},
    },
    "targets": 1,
}


def _make_guest(
    *,
    name: str,
    side: str = "attacker",
    attack: int = 600,
    defense: int = 300,
    force: int = 600,
    intellect: int = 600,
    agility: int = 400,
    hp: int = 100_000,
    priority: int = 0,
    skills: list[dict] | None = None,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        kind="guest",
        rarity="orange",
        troop_strength=0,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=hp,
        initial_hp=hp,
        agility=agility,
        luck=200,
        priority=priority,
        force_attr=force,
        intellect_attr=intellect,
        defense_attr=defense,
        skills=list(skills or []),
    )


def test_v13_version_registry_preserves_prior_engine_rules():
    assert CURRENT_BATTLE_ENGINE_VERSION == "17"
    assert "13" in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "14" in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "15" in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "16" in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "17" in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "12" not in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "11" not in PREEMPTIVE_PHASE_ONLY_DAMAGE_V13_ENGINE_VERSIONS
    assert "13" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "14" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "15" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "16" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "17" in STAT_BALANCE_V11_ENGINE_VERSIONS
    assert "13" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "14" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "15" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "16" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS
    assert "17" in TROOP_WEIGHTED_TARGETING_V12_ENGINE_VERSIONS


def test_v13_preemptive_penalty_applies_only_in_preemptive_phase_with_08_ratio():
    vanguard = _make_guest(name="先攻门客", priority=-1, force=648, intellect=648, attack=648)
    main_force = _make_guest(name="主力门客", priority=0, force=648, intellect=648, attack=648)
    target = _make_guest(name="目标门客", side="defender", defense=400, intellect=312)

    # 普攻：v13 先攻回合为 0.8 倍，普通回合恢复 1.0 倍（与普通主力一致）
    main_normal = calculate_attack_damage(
        main_force, target, [], _FixedRng(), round_priority=0, battle_engine_version="13"
    )
    v13_preempt_normal = calculate_attack_damage(
        vanguard, target, [], _FixedRng(), round_priority=-1, battle_engine_version="13"
    )
    v13_standard_normal = calculate_attack_damage(
        vanguard, target, [], _FixedRng(), round_priority=0, battle_engine_version="13"
    )
    assert v13_preempt_normal.damage == pytest.approx(main_normal.damage * 0.8, abs=1)
    assert v13_standard_normal.damage == main_normal.damage

    # 技能爆发（神意破虚）：v13 先攻回合为 0.8 倍，普通回合恢复 1.0 倍
    main_burst = calculate_attack_damage(
        main_force,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=0,
        battle_engine_version="13",
        damage_component="burst",
    )
    v13_preempt_burst = calculate_attack_damage(
        vanguard,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=-1,
        battle_engine_version="13",
        damage_component="burst",
    )
    v13_standard_burst = calculate_attack_damage(
        vanguard,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=0,
        battle_engine_version="13",
        damage_component="burst",
    )
    assert v13_preempt_burst.damage == pytest.approx(main_burst.damage * 0.8, abs=1)
    assert v13_standard_burst.damage == main_burst.damage

    # 旧版本回放兼容性：v12 在普通回合仍维持全程 0.7 倍，v10 维持全程 0.8 倍
    v12_standard_burst = calculate_attack_damage(
        vanguard,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=0,
        battle_engine_version="12",
        damage_component="burst",
    )
    v10_main_burst = calculate_attack_damage(
        main_force,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=0,
        battle_engine_version="10",
        damage_component="burst",
    )
    v10_standard_burst = calculate_attack_damage(
        vanguard,
        target,
        [SHENYI_POXU],
        _FixedRng(),
        round_priority=0,
        battle_engine_version="10",
        damage_component="burst",
    )
    assert v12_standard_burst.damage == pytest.approx(main_burst.damage * 0.7, abs=1)
    assert v10_standard_burst.damage == pytest.approx(v10_main_burst.damage * 0.8, abs=1)


def test_v13_higher_stat_vanguard_outdamages_lower_stat_main_force_in_normal_rounds():
    chu_liuxiang = _make_guest(
        name="楚留香",
        force=648,
        intellect=648,
        attack=648,
        agility=688,
        priority=-1,
        skills=[SHENYI_POXU],
    )
    sao_di_seng = _make_guest(
        name="扫地僧",
        force=612,
        intellect=612,
        attack=611,
        agility=405,
        priority=0,
        skills=[SHENYI_POXU],
    )
    boss = _make_guest(
        name="张飞",
        side="defender",
        attack=100,
        defense=1000,
        force=800,
        intellect=312,
        agility=200,
        hp=999_999,
        priority=0,
    )

    result_v13 = simulate_battle(
        [copy.deepcopy(chu_liuxiang), copy.deepcopy(sao_di_seng)],
        [copy.deepcopy(boss)],
        random.Random(7),
        seed=7,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="13",
    )
    # Round 1 为先锋阶段（priority=-1）：只有楚留香行动，神意破虚吃 0.8 倍折减
    preempt_round = result_v13.rounds[0]
    assert preempt_round["priority"] == -1
    chu_r1_burst = next(
        ev["raw_damage"]
        for ev in preempt_round["events"]
        if ev.get("actor") == "楚留香" and ev.get("attack_phase") == "burst"
    )

    # Round 2 为普通回合（priority=0）：楚留香恢复 100%，神意破虚爆发高于属性较低的扫地僧
    normal_round = result_v13.rounds[1]
    assert normal_round.get("priority", 0) == 0
    chu_r2_burst = next(
        ev["raw_damage"]
        for ev in normal_round["events"]
        if ev.get("actor") == "楚留香" and ev.get("attack_phase") == "burst"
    )
    sds_r2_burst = next(
        ev["raw_damage"]
        for ev in normal_round["events"]
        if ev.get("actor") == "扫地僧" and ev.get("attack_phase") == "burst"
    )

    assert chu_r1_burst == pytest.approx(chu_r2_burst * 0.8, abs=1)
    assert chu_r2_burst > sds_r2_burst
    assert chu_r2_burst / sds_r2_burst == pytest.approx((3500 + 24 * 648) / (3500 + 24 * 612), abs=1e-3)

    # 对比 v12 回放：普通回合楚留香仍吃 0.7 倍，低于扫地僧且回放确定性不受影响
    result_v12_a = simulate_battle(
        [copy.deepcopy(chu_liuxiang), copy.deepcopy(sao_di_seng)],
        [copy.deepcopy(boss)],
        random.Random(7),
        seed=7,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="12",
    )
    result_v12_b = simulate_battle(
        [copy.deepcopy(chu_liuxiang), copy.deepcopy(sao_di_seng)],
        [copy.deepcopy(boss)],
        random.Random(7),
        seed=7,
        travel_seconds=0,
        config={"max_rounds": 3},
        battle_engine_version="12",
    )
    assert result_v12_a.rounds == result_v12_b.rounds
    v12_normal_round = result_v12_a.rounds[1]
    v12_chu_r2_burst = next(
        ev["raw_damage"]
        for ev in v12_normal_round["events"]
        if ev.get("actor") == "楚留香" and ev.get("attack_phase") == "burst"
    )
    v12_sds_r2_burst = next(
        ev["raw_damage"]
        for ev in v12_normal_round["events"]
        if ev.get("actor") == "扫地僧" and ev.get("attack_phase") == "burst"
    )
    assert v12_chu_r2_burst == pytest.approx(chu_r2_burst * 0.7, abs=1)
    assert v12_sds_r2_burst == sds_r2_burst
    assert v12_chu_r2_burst < v12_sds_r2_burst
