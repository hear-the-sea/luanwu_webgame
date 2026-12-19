"""孙阿牛「蛮牛冲撞」、小美「弱点攻势」与战斗引擎 v17 统一施法者回合计时全覆盖测试。"""

from __future__ import annotations

import copy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.template.loader import render_to_string

from battle.combatants_pkg.core import Combatant
from battle.combatants_pkg.guest_builder import _serialize_skill
from battle.modifier_evaluation import adjust_arena_coop_damage
from battle.random_context import (
    CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS,
    CURRENT_BATTLE_ENGINE_VERSION,
    SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS,
    TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS,
    WALL_DEFENSE_CONSTANT_V16_ENGINE_VERSIONS,
)
from battle.report_compaction import compact_rounds_for_storage
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    LUCK_HARD_CAP,
    SUN_ANIU_SKILL_KEY,
    SUN_ANIU_TEMPLATE_KEY,
    XIAOMEI_SKILL_KEY,
    XIAOMEI_TEMPLATE_KEY,
    advance_caster_support_effects_on_turn_start,
    advance_dead_caster_support_effects_on_round_end,
    advance_support_effects_for_round,
    apply_support_incoming_damage,
    execute_support_active_skill,
    get_effective_luck,
    resolve_pavilion_escort_damage_share,
    select_lowest_hp_enemy_target,
)
from battle.utils.status_effects import apply_status_effect
from battle.view_helpers import build_rounds_display
from core.exceptions import GuestError
from core.utils.yaml_validators import validate_all_configs, validate_guest_skills
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0116 = import_module("guests.migrations.0116_sun_aniu_xiaomei_exclusive_skills")


class _FixedRng:
    def __init__(self, value: float = 0.0):
        self.value = value

    def random(self) -> float:
        return self.value

    def uniform(self, a: float, b: float) -> float:
        return (a + b) / 2.0

    def choice(self, seq):
        return seq[0]

    def shuffle(self, seq) -> None:
        return None


def _yaml_skill(key: str, *, trigger_chance: float | None = None) -> dict:
    rows = yaml.safe_load((DATA / "guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
    row = next(item for item in rows if item["key"] == key)
    fake_model = SimpleNamespace(
        key=row["key"],
        name=row["name"],
        base_power=row.get("base_power", 100),
        kind=row.get("kind", "active"),
        status_effect=row.get("status_effect", ""),
        status_probability=row.get("status_probability", 0.0),
        status_duration=row.get("status_duration", 1),
        damage_formula=row.get("damage_formula") or {},
        targets=row.get("targets", 1),
        passive_config=row.get("passive_config") or {},
    )
    payload = _serialize_skill(fake_model)
    if trigger_chance is not None:
        payload["trigger_chance"] = trigger_chance
    return payload


def _make_unit(
    name: str,
    *,
    side: str = "attacker",
    template_key: str = "tpl_unit",
    kind: str = "guest",
    rarity: str = "blue",
    attack: float = 300,
    defense: float = 150,
    force: int = 300,
    intellect: int = 300,
    agility: float = 200,
    luck: int = 100,
    hp: int = 20000,
    max_hp: int | None = None,
    skills: list[dict] | None = None,
    guest_id: int | None = 1,
    slot: int = 1,
    is_boss: bool = False,
) -> Combatant:
    full_hp = max_hp if max_hp is not None else hp
    return Combatant(
        name=name,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=full_hp,
        initial_hp=full_hp,
        side=side,
        rarity=rarity,
        luck=luck,
        agility=agility,
        priority=0,
        kind=kind,
        troop_strength=500 if kind == "troop" else 0,
        skills=copy.deepcopy(skills or []),
        template_key=template_key,
        force_attr=force,
        intellect_attr=intellect,
        defense_attr=int(defense),
        guest_id=guest_id if kind == "guest" else None,
        combatant_slot=slot,
        is_boss=is_boss,
        level=40,
    )


def test_v17_version_registry_and_yaml_schema_contract():
    assert CURRENT_BATTLE_ENGINE_VERSION == "17"
    assert "17" in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS
    assert "16" not in CASTER_TURN_ROUND_DURATION_V17_ENGINE_VERSIONS
    assert "17" in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    assert "17" in WALL_DEFENSE_CONSTANT_V16_ENGINE_VERSIONS
    assert "17" not in TROOP_GROUP_DAMAGE_BONUS_ENGINE_VERSIONS

    assert validate_all_configs(DATA).errors == []

    original = yaml.safe_load((DATA / "guests/original.yaml").read_text(encoding="utf-8"))["heroes"]
    sun = next(row for row in original["green"] if row["key"] == SUN_ANIU_TEMPLATE_KEY)
    xiaomei = next(row for row in original["blue"] if row["key"] == XIAOMEI_TEMPLATE_KEY)
    assert sun["skills"] == [SUN_ANIU_SKILL_KEY]
    assert xiaomei["skills"] == [XIAOMEI_SKILL_KEY]

    skills = {
        row["key"]: row for row in yaml.safe_load((DATA / "guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
    }
    sun_skill = skills[SUN_ANIU_SKILL_KEY]
    assert (sun_skill["name"], sun_skill["rarity"], sun_skill["kind"], sun_skill["targets"]) == (
        "蛮牛冲撞",
        "green",
        "active",
        1,
    )
    assert sun_skill["damage_formula"]["base"] == 1800
    assert "运势提升80" in sun_skill["description"]
    assert sun_skill["damage_formula"]["ally"]["force"] > 0

    xm_skill = skills[XIAOMEI_SKILL_KEY]
    assert (xm_skill["name"], xm_skill["rarity"], xm_skill["kind"], xm_skill["targets"]) == (
        "弱点攻势",
        "blue",
        "active",
        1,
    )
    assert xm_skill["damage_formula"]["ally"]["intellect"] > 0
    assert xm_skill["passive_config"]["active"] == {
        "target_priority": "lowest_hp_guest",
        "support_effect": XIAOMEI_SKILL_KEY,
        "support_params": {
            "duration_rounds": 1,
            "weight_mult": 10.0,
            "vuln_bonus": 0.1,
            "bond_vuln_bonus": 0.2,
        },
    }

    bad_doc = {
        "skills": [
            {
                "key": "bad_weak_point",
                "name": "错误弱点",
                "rarity": "blue",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "target_priority": "invalid_priority",
                        "support_effect": XIAOMEI_SKILL_KEY,
                        "support_params": {"vuln_bonus": 1.5, "bond_vuln_bonus": 0.0},
                    }
                },
            }
        ]
    }
    res = validate_guest_skills(bad_doc)
    assert not res.is_valid
    assert len(res.errors) >= 3


def test_sun_aniu_bull_charge_force_damage_and_xiaomei_luck_bond():
    sun_skill = _yaml_skill(SUN_ANIU_SKILL_KEY, trigger_chance=1.0)
    xm_skill = _yaml_skill(XIAOMEI_SKILL_KEY, trigger_chance=1.0)

    sun = _make_unit(
        "孙阿牛",
        template_key=SUN_ANIU_TEMPLATE_KEY,
        rarity="green",
        force=420,
        defense=240,
        luck=80,
        skills=[sun_skill],
        guest_id=10,
    )
    xiaomei = _make_unit(
        "小美",
        template_key=XIAOMEI_TEMPLATE_KEY,
        intellect=400,
        luck=120,
        skills=[xm_skill],
        guest_id=11,
        slot=2,
    )

    # 无小美时保持基础运势；小美存活时 +80；小美阵亡立刻失效；运势上限 300
    assert get_effective_luck(sun, allies=[sun]) == pytest.approx(80.0)
    assert get_effective_luck(sun, allies=[sun, xiaomei]) == pytest.approx(160.0)

    xiaomei.hp = 0
    assert get_effective_luck(sun, allies=[sun, xiaomei]) == pytest.approx(80.0)

    # 品阶转换后的孙阿牛与小美（template_key 为 guest_rarity_conversion_*，携带专属技能）同样触发联动
    conv_sun = _make_unit(
        "紫孙阿牛",
        template_key="guest_rarity_conversion_101",
        luck=270,
        skills=[sun_skill],
        guest_id=12,
    )
    conv_xm = _make_unit(
        "紫小美",
        template_key="guest_rarity_conversion_102",
        skills=[xm_skill],
        guest_id=13,
        slot=2,
    )
    assert get_effective_luck(conv_sun, allies=[conv_sun, conv_xm]) == pytest.approx(LUCK_HARD_CAP)

    # 武力越高，「蛮牛冲撞」爆发段伤害越高
    low_force_sun = _make_unit(
        "低武阿牛",
        template_key=SUN_ANIU_TEMPLATE_KEY,
        attack=200,
        force=150,
        defense=100,
        skills=[sun_skill],
        guest_id=20,
    )
    high_force_sun = _make_unit(
        "高武阿牛",
        template_key=SUN_ANIU_TEMPLATE_KEY,
        attack=200,
        force=450,
        defense=100,
        skills=[sun_skill],
        guest_id=21,
    )
    dummy1 = _make_unit("木桩甲", side="defender", defense=120, agility=1, hp=30000, guest_id=90)
    dummy2 = _make_unit("木桩乙", side="defender", defense=120, agility=1, hp=30000, guest_id=91)
    ev_low = perform_attack(low_force_sun, [low_force_sun], [dummy1], _FixedRng(0.5))
    ev_high = perform_attack(high_force_sun, [high_force_sun], [dummy2], _FixedRng(0.5))
    assert ev_low is not None and ev_high is not None
    assert ev_low["skills"] == ["蛮牛冲撞"]
    assert ev_high["skills"] == ["蛮牛冲撞"]
    assert ev_high["damage"] > ev_low["damage"]


def test_xiaomei_weak_point_assault_targeting_weight_vulnerability_bond_and_report():
    xm_skill = _yaml_skill(XIAOMEI_SKILL_KEY, trigger_chance=1.0)
    sun_skill = _yaml_skill(SUN_ANIU_SKILL_KEY, trigger_chance=0.0)
    ceyin_skill = _yaml_skill("ceyin_heji", trigger_chance=1.0)

    # 1. 优先锁定生命值最低的敌方门客（即便护院血量更低）；无敌方门客时回退到最低血量护院
    enemy_high = _make_unit("敌高血门客", side="defender", hp=9000, max_hp=10000, guest_id=101, slot=1)
    enemy_low = _make_unit("敌低血门客", side="defender", hp=4000, max_hp=10000, guest_id=102, slot=2)
    enemy_troop = _make_unit("残血刀客", side="defender", kind="troop", hp=800, max_hp=5000, guest_id=None, slot=3)
    assert select_lowest_hp_enemy_target([enemy_high, enemy_low, enemy_troop]) is enemy_low
    assert select_lowest_hp_enemy_target([enemy_troop]) is enemy_troop

    # 2. 单人释放：×10 受击权重 + 10% 易伤，且小美自身智力爆发打向同一目标并立刻吃 10% 易伤
    xm_solo = _make_unit(
        "小美",
        template_key=XIAOMEI_TEMPLATE_KEY,
        attack=180,
        intellect=400,
        agility=300,
        skills=[xm_skill],
        guest_id=1,
        slot=1,
    )
    xm_solo.current_round = 1
    e_hi_1 = _make_unit(
        "敌高血", side="defender", defense=150, intellect=100, agility=1, hp=30000, guest_id=201, slot=1
    )
    e_lo_1 = _make_unit(
        "敌低血", side="defender", defense=150, intellect=100, agility=1, hp=15000, guest_id=202, slot=2
    )
    ev_solo = perform_attack(xm_solo, [xm_solo], [e_hi_1, e_lo_1], _FixedRng(0.5))
    assert ev_solo is not None
    assert ev_solo["target"] == "敌低血"
    assert ev_solo["skills"] == ["弱点攻势"]
    assert ev_solo["support_active_events_before"][0]["target_name"] == "敌低血"
    assert "易伤+10%" in ev_solo["support_active_events_before"][0]["detail_message"]
    assert e_lo_1.battle_modifiers["target_weight_multiplier"] == pytest.approx(10.0)
    assert adjust_arena_coop_damage(xm_solo, e_lo_1, 1000.0) == pytest.approx(1100.0)

    # 3. 孙阿牛同队存活：易伤提升至 20%，小美自身爆发伤害同步按 1.20 / 1.10 放大！
    xm_bond = _make_unit(
        "小美",
        template_key=XIAOMEI_TEMPLATE_KEY,
        attack=180,
        intellect=400,
        agility=300,
        skills=[xm_skill],
        guest_id=2,
        slot=1,
    )
    sun_ally = _make_unit(
        "孙阿牛",
        template_key=SUN_ANIU_TEMPLATE_KEY,
        rarity="green",
        skills=[sun_skill],
        guest_id=3,
        slot=2,
    )
    xm_bond.current_round = 1
    e_hi_2 = _make_unit(
        "敌高血", side="defender", defense=150, intellect=100, agility=1, hp=30000, guest_id=203, slot=1
    )
    e_lo_2 = _make_unit(
        "敌低血", side="defender", defense=150, intellect=100, agility=1, hp=15000, guest_id=204, slot=2
    )
    ev_bond = perform_attack(xm_bond, [xm_bond, sun_ally], [e_hi_2, e_lo_2], _FixedRng(0.5))
    assert ev_bond is not None
    assert ev_bond["target"] == "敌低血"
    assert "孙阿牛同阵呼应" in ev_bond["support_active_events_before"][0]["detail_message"]
    assert "易伤+20%" in ev_bond["support_active_events_before"][0]["detail_message"]
    assert adjust_arena_coop_damage(xm_bond, e_lo_2, 1000.0) == pytest.approx(1200.0)
    assert ev_bond["damage"] > ev_solo["damage"]
    assert ev_bond["damage"] == pytest.approx(ev_solo["damage"] * (1.20 / 1.10), abs=2)

    # 4. 易伤不受 0.45 减伤底线拦截，且与【策印合击】权重源独立共存、互不覆盖
    e_lo_2.battle_modifiers["incoming_damage_multiplier"] = 0.45
    assert adjust_arena_coop_damage(xm_bond, e_lo_2, 1000.0) == pytest.approx(540.0)
    e_lo_2.battle_modifiers.pop("incoming_damage_multiplier", None)

    strategist = _make_unit("军师", intellect=500, skills=[ceyin_skill], guest_id=4, slot=3)
    strategist.current_round = 1
    e_lo_2.attack = 999  # 让策印也选中 e_lo_2
    execute_support_active_skill(strategist, ceyin_skill, attacker_team=[xm_bond, strategist], defender_team=[e_lo_2])
    assert e_lo_2.battle_modifiers["target_weight_multiplier_sources"] == {
        "xiaomei_weak_point": pytest.approx(10.0),
        "ceyin_mark": pytest.approx(10.0),
    }
    assert e_lo_2.battle_modifiers["target_weight_multiplier"] == pytest.approx(100.0)
    # 小美下回合行动开始：仅清除弱点攻势权重，完整保留策印 ×10！
    advance_caster_support_effects_on_turn_start(xm_bond, [xm_bond, strategist], [e_lo_2], round_no=2)
    assert e_lo_2.battle_modifiers["target_weight_multiplier"] == pytest.approx(10.0)
    assert "_xiaomei_weak_point" not in e_lo_2.battle_state
    assert "_ceyin_mark" in e_lo_2.battle_state

    # 5. 战报压缩与 HTML 渲染正常展示内联弱点攻势提示
    rounds = [{"round": 1, "lineups": {"attacker": [], "defender": []}, "events": [ev_bond]}]
    compacted = compact_rounds_for_storage(rounds)
    assert compacted[0]["events"][0]["support_active_events_before"][0]["effect"] == "弱点攻势"
    display = build_rounds_display(rounds, {})
    html = render_to_string(
        "battle/partials/round_event_list.html",
        {
            "events": display[0]["left_events"],
            "event_list_class": "attacker",
            "round": display[0],
            "my_side": "attacker",
            "is_spectator": False,
        },
    )
    assert "弱点攻势" in html
    assert "孙阿牛同阵呼应" in html
    assert "易伤+20%" in html


def test_v17_unified_caster_turn_round_duration_and_v16_replay_isolation():
    xm_skill = _yaml_skill(XIAOMEI_SKILL_KEY, trigger_chance=1.0)
    ceyin_skill = _yaml_skill("ceyin_heji", trigger_chance=1.0)
    zhinv_skill = _yaml_skill("zhinv_cloud_brocade", trigger_chance=1.0)
    liang_skill = _yaml_skill("liang_shanbo_pavilion_escort", trigger_chance=1.0)

    # ---- 场景 1：完整 simulate_battle 验证小美 1 回合（R1 施放到 R2 小美行动开始前）----
    # 行动顺序：高速队友(300) -> 小美(200) -> 低速队友(100) -> 敌木桩(10)
    # R1: 高速队友无易伤 -> 小美上 10% 易伤 -> 低速队友吃 10% 易伤
    # R2: 高速队友(小美行动前)吃 10% 易伤 -> 小美被眩晕，但行动开始时仍到期清除 R1 易伤 -> 低速队友(小美行动后)无易伤！
    fast_ally = _make_unit("高速队友", attack=400, agility=300, luck=1, skills=[], guest_id=1, slot=1)
    xiaomei = _make_unit(
        "小美",
        template_key=XIAOMEI_TEMPLATE_KEY,
        attack=100,
        intellect=200,
        agility=200,
        luck=300,
        skills=[xm_skill],
        guest_id=2,
        slot=2,
    )
    slow_ally = _make_unit("低速队友", attack=400, agility=100, luck=1, skills=[], guest_id=3, slot=3)
    enemy = _make_unit(
        "大血木桩",
        side="defender",
        attack=10,
        defense=100,
        intellect=100,
        agility=10,
        luck=1,
        hp=100000,
        max_hp=100000,
        skills=[],
        guest_id=9,
        slot=1,
    )
    # 在 R1 结束后给小美挂 1 次眩晕（pending=1，R2 行动时触发眩晕跳过出手，但不放技能也不会阻断旧易伤到期）
    # 直接通过两轮手工推进完整复现战斗循环，精确断言每个时间点易伤倍率与受击伤害！
    team_atk = [fast_ally, xiaomei, slow_ally]
    team_dfd = [enemy]

    # Round 1
    prepare_combatants_for_round(team_atk, team_dfd, round_no=1, battle_engine_version="17")
    r1_fast = perform_attack(fast_ally, team_atk, team_dfd, _FixedRng(0.5), battle_engine_version="17")
    assert "_xiaomei_weak_point" not in enemy.battle_state
    perform_attack(xiaomei, team_atk, team_dfd, _FixedRng(0.5), battle_engine_version="17")
    assert "_xiaomei_weak_point" in enemy.battle_state
    r1_slow = perform_attack(slow_ally, team_atk, team_dfd, _FixedRng(0.5), battle_engine_version="17")
    apply_status_effect(xiaomei, "stunned", 1, defer=True)
    advance_dead_caster_support_effects_on_round_end(team_atk, team_dfd, round_no=1, battle_engine_version="17")
    assert "_xiaomei_weak_point" in enemy.battle_state

    # Round 2：回合初不清除；高速队友行动时仍享受 10% 易伤！
    prepare_combatants_for_round(team_atk, team_dfd, round_no=2, battle_engine_version="17")
    assert "_xiaomei_weak_point" in enemy.battle_state
    r2_fast = perform_attack(fast_ally, team_atk, team_dfd, _FixedRng(0.5), battle_engine_version="17")
    assert r1_fast is not None and r1_slow is not None and r2_fast is not None
    assert r2_fast["damage"] > r1_fast["damage"]
    assert r2_fast["damage"] == r1_slow["damage"]

    # Round 2 小美行动开始（即便受控）：到期清除！随后低速队友不再享受易伤
    advance_caster_support_effects_on_turn_start(xiaomei, team_atk, team_dfd, round_no=2, battle_engine_version="17")
    assert "_xiaomei_weak_point" not in enemy.battle_state
    assert "target_weight_multiplier" not in enemy.battle_modifiers
    r2_slow = perform_attack(slow_ally, team_atk, team_dfd, _FixedRng(0.5), battle_engine_version="17")
    assert r2_slow is not None
    assert r2_slow["damage"] == r1_fast["damage"]

    # ---- 场景 2：simulate_battle 端到端验证小美在 R2 被控跳过行动时，R1 易伤仍在小美 R2 行动开始时按期清除 ----
    stun_skill = {
        "key": "test_stun_on_xm",
        "name": "精准震慑",
        "kind": "active",
        "targets": 1,
        "trigger_chance": 1.0,
        "target_priority": "lowest_hp_ratio",
        "damage_formula": {"base": 1, "ally": {}, "enemy": {}},
        "status_effect": "stunned",
        "status_probability": 1.0,
        "status_duration": 1,
    }
    xm_sim = _make_unit(
        "小美",
        template_key=XIAOMEI_TEMPLATE_KEY,
        attack=100,
        intellect=200,
        agility=200,
        luck=300,
        hp=10000,
        max_hp=20000,
        skills=[xm_skill],
        guest_id=21,
        slot=2,
    )
    fast_sim = _make_unit("快刀", attack=400, agility=300, luck=1, guest_id=20, slot=1)
    slow_sim = _make_unit("慢刀", attack=400, agility=100, luck=1, guest_id=22, slot=3)
    enemy_sim = _make_unit(
        "沙袋",
        side="defender",
        attack=10,
        defense=100,
        intellect=0,
        agility=150,
        luck=300,
        hp=100000,
        skills=[stun_skill],
        guest_id=29,
    )
    sim = simulate_battle(
        [fast_sim, xm_sim, slow_sim],
        [enemy_sim],
        _FixedRng(0.5),
        seed=42,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version="17",
    )
    r1_events = sim.rounds[0]["events"]
    r2_events = sim.rounds[1]["events"]
    r1_fast_dmg = next(ev["damage"] for ev in r1_events if ev.get("actor") == "快刀")
    r1_slow_dmg = next(ev["damage"] for ev in r1_events if ev.get("actor") == "慢刀")
    r2_fast_dmg = next(ev["damage"] for ev in r2_events if ev.get("actor") == "快刀")
    r2_slow_dmg = next(ev["damage"] for ev in r2_events if ev.get("actor") == "慢刀")
    # 小美 R2 确实被眩晕跳过行动
    assert any(ev.get("actor") == "小美" and ev.get("status") == "stunned" for ev in r2_events)
    # R1 快刀无易伤；R1 慢刀吃 10% 易伤；R2 快刀在小美行动前仍吃 10% 易伤；
    # R2 小美行动开始（虽被晕）已到期清除易伤，故 R2 慢刀恢复基础伤害！
    assert r1_slow_dmg > r1_fast_dmg
    assert r2_fast_dmg == r1_slow_dmg
    assert r2_slow_dmg == r1_fast_dmg

    # ---- 场景 3：施法者阵亡兜底（小美 R1 施放后阵亡 -> R2 快攻队友仍享受 -> R2 回合末自动消散，不泄露至 R3）----
    xm_dead = _make_unit("小美", template_key=XIAOMEI_TEMPLATE_KEY, skills=[xm_skill], guest_id=30)
    target_dead = _make_unit("敌目标", side="defender", hp=20000, guest_id=31)
    xm_dead.current_round = 1
    execute_support_active_skill(xm_dead, xm_skill, attacker_team=[xm_dead], defender_team=[target_dead])
    xm_dead.hp = 0
    advance_dead_caster_support_effects_on_round_end([xm_dead], [target_dead], round_no=1, battle_engine_version="17")
    assert "_xiaomei_weak_point" in target_dead.battle_state
    advance_support_effects_for_round([xm_dead], [target_dead], round_no=2, battle_engine_version="17")
    assert "_xiaomei_weak_point" in target_dead.battle_state
    advance_dead_caster_support_effects_on_round_end([xm_dead], [target_dead], round_no=2, battle_engine_version="17")
    assert "_xiaomei_weak_point" not in target_dead.battle_state
    assert "target_weight_multiplier" not in target_dead.battle_modifiers

    # ---- 场景 4：策印合击 / 织女云锦护佑 / 梁山伯长亭相护统一走 v17 施法者回合计时，同时 v16 保持回合初递减 ----
    for version in ("16", "17"):
        strat = _make_unit("军师", intellect=500, skills=[ceyin_skill], guest_id=40, slot=1)
        zhinv = _make_unit("织女", template_key="orig_zhinv", intellect=400, skills=[zhinv_skill], guest_id=41, slot=2)
        liang = _make_unit(
            "梁山伯",
            template_key="orig_liang_shanbo",
            hp=10000,
            max_hp=10000,
            skills=[liang_skill],
            guest_id=42,
            slot=3,
        )
        ally = _make_unit("脆皮队友", defense=50, hp=5000, max_hp=10000, guest_id=43, slot=4)
        foe = _make_unit("敌主将", side="defender", attack=800, hp=20000, guest_id=49, slot=1)
        atk_t = [strat, zhinv, liang, ally]
        dfd_t = [foe]

        strat.current_round = zhinv.current_round = liang.current_round = 1
        execute_support_active_skill(strat, ceyin_skill, attacker_team=atk_t, defender_team=dfd_t)
        execute_support_active_skill(zhinv, zhinv_skill, attacker_team=atk_t, defender_team=dfd_t)
        execute_support_active_skill(liang, liang_skill, attacker_team=atk_t, defender_team=dfd_t)

        # R2 回合初 + 施法者回合开始：v16 与 v17 在 R2 均仍有效
        advance_support_effects_for_round(atk_t, dfd_t, round_no=2, battle_engine_version=version)
        for caster in (strat, zhinv, liang):
            advance_caster_support_effects_on_turn_start(
                caster, atk_t, dfd_t, round_no=2, battle_engine_version=version
            )
        assert "_ceyin_mark" in foe.battle_state
        assert apply_support_incoming_damage(ally, 1000.0, battle_engine_version=version) == pytest.approx(900.0)
        assert (
            resolve_pavilion_escort_damage_share(ally, 100, target_team=atk_t, battle_engine_version=version)[3] == 25
        )

        # R3 回合初（施法者尚未行动）：v16 已在回合初到期；v17 仍有效，直至 R3 施法者行动开始时到期！
        advance_support_effects_for_round(atk_t, dfd_t, round_no=3, battle_engine_version=version)
        if version == "16":
            assert "_ceyin_mark" not in foe.battle_state
            assert apply_support_incoming_damage(ally, 1000.0, battle_engine_version=version) == pytest.approx(1000.0)
            assert (
                resolve_pavilion_escort_damage_share(ally, 100, target_team=atk_t, battle_engine_version=version)[3]
                == 0
            )
        else:
            assert "_ceyin_mark" in foe.battle_state
            assert apply_support_incoming_damage(ally, 1000.0, battle_engine_version=version) == pytest.approx(900.0)
            assert (
                resolve_pavilion_escort_damage_share(ally, 100, target_team=atk_t, battle_engine_version=version)[3]
                == 25
            )

            for caster in (strat, zhinv, liang):
                advance_caster_support_effects_on_turn_start(
                    caster, atk_t, dfd_t, round_no=3, battle_engine_version="17"
                )
            assert "_ceyin_mark" not in foe.battle_state
            assert "target_weight_multiplier" not in foe.battle_modifiers
            assert apply_support_incoming_damage(ally, 1000.0, battle_engine_version=version) == pytest.approx(1000.0)
            assert (
                resolve_pavilion_escort_damage_share(ally, 100, target_team=atk_t, battle_engine_version=version)[3]
                == 0
            )


@pytest.mark.django_db
def test_sun_aniu_xiaomei_unforgettable_and_migration_0116_backfill(django_user_model):
    assert is_unforgettable_skill(SUN_ANIU_SKILL_KEY) is True
    assert is_unforgettable_skill(XIAOMEI_SKILL_KEY) is True

    sun_tpl, _ = GuestTemplate.objects.update_or_create(
        key=SUN_ANIU_TEMPLATE_KEY,
        defaults={
            "name": "孙阿牛",
            "rarity": GuestRarity.GREEN,
            "archetype": "military",
            "base_attack": 41,
            "base_defense": 30,
            "base_hp": 400,
        },
    )
    sun_tpl.initial_skills.clear()
    xm_tpl, _ = GuestTemplate.objects.update_or_create(
        key=XIAOMEI_TEMPLATE_KEY,
        defaults={
            "name": "小美",
            "rarity": GuestRarity.BLUE,
            "archetype": "civil",
            "base_attack": 20,
            "base_defense": 17,
            "base_intellect": 40,
            "base_hp": 600,
        },
    )
    xm_tpl.initial_skills.clear()
    conv_sun_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_blue_{sun_tpl.pk}",
        defaults={
            "name": "孙阿牛",
            "rarity": GuestRarity.BLUE,
            "archetype": "military",
            "base_attack": 50,
            "base_defense": 35,
            "base_hp": 600,
        },
    )
    conv_sun_tpl.initial_skills.clear()
    conv_xm_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_purple_{xm_tpl.pk}",
        defaults={
            "name": "小美",
            "rarity": GuestRarity.PURPLE,
            "archetype": "civil",
            "base_attack": 30,
            "base_defense": 25,
            "base_intellect": 55,
            "base_hp": 900,
        },
    )
    conv_xm_tpl.initial_skills.clear()
    extra_book_skill, _ = Skill.objects.update_or_create(
        key="test_existing_book_skill",
        defaults={"name": "既有技能书", "kind": "active"},
    )

    user = django_user_model.objects.create_user(username="sun_xm_migration_tester", password="pass123")
    manor = ensure_manor(user)
    sun_guest = Guest.objects.create(
        manor=manor,
        template=sun_tpl,
        level=20,
        status=GuestStatus.IDLE,
    )
    xm_guest = Guest.objects.create(
        manor=manor,
        template=xm_tpl,
        level=20,
        status=GuestStatus.IDLE,
    )
    conv_sun_guest = Guest.objects.create(
        manor=manor,
        template=conv_sun_tpl,
        level=20,
        status=GuestStatus.IDLE,
    )
    conv_xm_guest = Guest.objects.create(
        manor=manor,
        template=conv_xm_tpl,
        level=20,
        status=GuestStatus.IDLE,
    )
    GuestSkill.objects.create(guest=xm_guest, skill=extra_book_skill, source=GuestSkill.Source.BOOK)

    schema = SimpleNamespace(connection=connection)
    # 连续执行两次验证幂等性
    migration_0116.apply_sun_aniu_xiaomei_exclusive_skills(apps, schema)
    migration_0116.apply_sun_aniu_xiaomei_exclusive_skills(apps, schema)

    sun_skill = Skill.objects.get(key=SUN_ANIU_SKILL_KEY)
    xm_skill = Skill.objects.get(key=XIAOMEI_SKILL_KEY)
    assert sun_skill.name == "蛮牛冲撞"
    assert xm_skill.name == "弱点攻势"

    assert list(sun_tpl.initial_skills.values_list("key", flat=True)) == [SUN_ANIU_SKILL_KEY]
    assert list(conv_sun_tpl.initial_skills.values_list("key", flat=True)) == [SUN_ANIU_SKILL_KEY]
    assert list(xm_tpl.initial_skills.values_list("key", flat=True)) == [XIAOMEI_SKILL_KEY]
    assert list(conv_xm_tpl.initial_skills.values_list("key", flat=True)) == [XIAOMEI_SKILL_KEY]

    assert GuestSkill.objects.filter(guest=sun_guest, skill=sun_skill, source=GuestSkill.Source.TEMPLATE).exists()
    assert GuestSkill.objects.filter(guest=conv_sun_guest, skill=sun_skill, source=GuestSkill.Source.TEMPLATE).exists()
    assert GuestSkill.objects.filter(guest=xm_guest, skill=xm_skill, source=GuestSkill.Source.TEMPLATE).exists()
    assert GuestSkill.objects.filter(guest=conv_xm_guest, skill=xm_skill, source=GuestSkill.Source.TEMPLATE).exists()
    # 玩家原本学习过的技能书完整保留
    assert GuestSkill.objects.filter(guest=xm_guest, skill=extra_book_skill, source=GuestSkill.Source.BOOK).exists()

    # 不可遗忘拦截
    sun_gs = GuestSkill.objects.get(guest=sun_guest, skill=sun_skill)
    xm_gs = GuestSkill.objects.get(guest=xm_guest, skill=xm_skill)
    with pytest.raises(GuestError, match="专属技能「蛮牛冲撞」不可遗忘"):
        forget_guest_skill(sun_guest, sun_gs.pk)
    with pytest.raises(GuestError, match="专属技能「弱点攻势」不可遗忘"):
        forget_guest_skill(xm_guest, xm_gs.pk)
