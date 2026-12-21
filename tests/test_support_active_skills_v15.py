"""战斗引擎 v15 辅助类主动技能（策印合击、奇正相生）完整单元测试与回归验证。"""

from __future__ import annotations

import copy
import importlib
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.template.loader import render_to_string

from battle.combatants_pkg.core import Combatant
from battle.combatants_pkg.guest_builder import _serialize_skill
from battle.modifier_evaluation import adjust_arena_coop_damage
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION, SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.skills import trigger_skills
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    capture_active_support_effects,
    consume_active_support_effects,
    execute_support_active_skill,
    get_effective_luck,
)
from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators import validate_guest_skills, validate_item_templates
from gameplay.services.arena.coop_damage import aggregate_event_damage

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = importlib.import_module("gameplay.migrations.0322_support_active_skills_and_books")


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


def _yaml_skill(key: str) -> dict:
    rows = yaml.safe_load((ROOT / "data/guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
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
    return _serialize_skill(fake_model)


def _make_guest(
    name: str,
    *,
    side: str = "attacker",
    attack: float = 500,
    defense: float = 300,
    force: int = 500,
    intellect: int = 300,
    agility: float = 250,
    luck: int = 200,
    hp: int = 20000,
    max_hp: int | None = None,
    skills: list[dict] | None = None,
    guest_id: int = 1,
    owner_entry_id: int | None = None,
    slot: int = 1,
    is_boss: bool = False,
    template_key: str = "tpl_unit",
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
        rarity="purple",
        luck=luck,
        agility=agility,
        priority=0,
        kind="guest",
        troop_strength=0,
        skills=copy.deepcopy(skills or []),
        template_key=template_key,
        force_attr=force,
        intellect_attr=intellect,
        defense_attr=int(defense),
        guest_id=guest_id,
        owner_entry_id=owner_entry_id,
        combatant_slot=slot,
        is_boss=is_boss,
        level=80,
    )


# ============ 版本与配置 Schema 校验 ============


def test_v15_version_registry_and_legacy_v14_replay_isolation():
    assert CURRENT_BATTLE_ENGINE_VERSION == "17"
    assert "15" in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    assert "16" in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    assert "17" in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS
    assert "14" not in SUPPORT_ACTIVE_SKILLS_V15_ENGINE_VERSIONS

    ceyin = _yaml_skill("ceyin_heji")
    qizheng = _yaml_skill("qizheng_xiangsheng")
    caster = _make_guest("军师", intellect=600, luck=300, skills=[ceyin, qizheng])

    # v14 历史回放中辅助主动技能不会参与触发，确保旧战报序列不受影响。
    assert trigger_skills(caster, _FixedRng(0.0), battle_engine_version="14") == []
    assert len(trigger_skills(caster, _FixedRng(0.0), battle_engine_version="15")) == 1

    # 无辅助技能的常规战斗在 v14 与 v15 下结果完全一致。
    fire = _yaml_skill("brahma_true_fire")
    atk_v14 = [_make_guest("攻客", side="attacker", skills=[fire], guest_id=1)]
    dfd_v14 = [_make_guest("守客", side="defender", skills=[fire], guest_id=2)]
    atk_v15 = copy.deepcopy(atk_v14)
    dfd_v15 = copy.deepcopy(dfd_v14)

    res_v14 = simulate_battle(
        atk_v14,
        dfd_v14,
        random.Random(20261207),
        seed=20261207,
        travel_seconds=0,
        config={"max_rounds": 10},
        battle_engine_version="14",
    )
    res_v15 = simulate_battle(
        atk_v15,
        dfd_v15,
        random.Random(20261207),
        seed=20261207,
        travel_seconds=0,
        config={"max_rounds": 10},
        battle_engine_version="15",
    )
    assert res_v14.winner == res_v15.winner
    assert res_v14.rounds == res_v15.rounds


def test_yaml_configs_and_schema_validation_for_support_active_skills():
    skills_doc = yaml.safe_load((ROOT / "data/guest_skills.yaml").read_text(encoding="utf-8"))
    items_doc = load_item_templates_payload((ROOT / "data/item_templates.yaml"))
    assert validate_guest_skills(skills_doc).is_valid
    assert validate_item_templates(items_doc).is_valid

    skills_by_key = {row["key"]: row for row in skills_doc["skills"]}
    assert skills_by_key["ceyin_heji"]["damage_formula"] == {
        "base": 300,
        "ally": {"intellect": 5.0},
        "enemy": {"defense": 0.15, "intellect": 0.15},
    }
    assert skills_by_key["qizheng_xiangsheng"]["required_level"] == 60
    assert skills_by_key["qizheng_xiangsheng"]["required_defense"] == 180
    assert "required_intellect" not in skills_by_key["qizheng_xiangsheng"]

    # 校验非法 support_effect / cooldown_rounds / support_params 会被 Schema 拦截。
    invalid_doc = {
        "skills": [
            {
                "key": "bad_support",
                "name": "错误技能",
                "rarity": "purple",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "support_effect": "unknown_mode",
                        "cooldown_rounds": -1,
                        "normal_round_only": "yes",
                        "support_params": {"max_charges": 0, "zheng_dr_mult": 1.5},
                    }
                },
            }
        ]
    }
    invalid_res = validate_guest_skills(invalid_doc)
    assert not invalid_res.is_valid
    assert len(invalid_res.errors) >= 5


@pytest.mark.django_db
def test_migration_0322_syncs_skills_and_books_and_allows_military_to_learn_qizheng(django_user_model):
    from django.apps import apps
    from django.db import connection

    from core.exceptions import GuestNotRequirementError
    from gameplay.models import InventoryItem, ItemTemplate
    from guests.models import GuestSkill, Skill
    from guests.services.skills import learn_guest_skill
    from tests.test_equipment_template_sync import _create_guest

    ItemTemplate.objects.create(key="book_comrade_command", name="ref", image="items/skill3_ref.webp")
    MIGRATION.add_support_active_skills_and_books(apps, SimpleNamespace(connection=connection))
    MIGRATION.add_support_active_skills_and_books(apps, SimpleNamespace(connection=connection))

    ceyin = Skill.objects.get(key="ceyin_heji")
    qizheng = Skill.objects.get(key="qizheng_xiangsheng")
    book_ceyin = ItemTemplate.objects.get(key="book_ceyin_heji")
    book_qz = ItemTemplate.objects.get(key="book_qizheng_xiangsheng")
    assert book_ceyin.image.name == "items/skill3_ref.webp"
    assert book_qz.image.name == "items/skill3_ref.webp"
    assert book_ceyin.effect_type == ItemTemplate.EffectType.SKILL_BOOK
    assert book_ceyin.category == "guest_growth"
    assert book_ceyin.subcategory == "skill_book"
    assert book_ceyin.is_usable is False
    assert book_qz.effect_type == ItemTemplate.EffectType.SKILL_BOOK
    assert book_qz.category == "guest_growth"
    assert book_qz.subcategory == "skill_book"
    assert book_qz.is_usable is False

    # 武门客（低智力 130，高防御 220，60级）可以正常学习【奇正相生】，但无法学习【策印合击】。
    manor, warrior = _create_guest(django_user_model, "support_warrior_learner")
    warrior.level = 60
    warrior.force = 420
    warrior.intellect = 130
    warrior.defense_stat = 220
    warrior.agility = 200
    warrior.save(update_fields=["level", "force", "intellect", "defense_stat", "agility"])

    inv_qz = InventoryItem.objects.create(
        manor=manor,
        template=book_qz,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    inv_cy = InventoryItem.objects.create(
        manor=manor,
        template=book_ceyin,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    from guests.views.roster import _build_skill_books_context

    books_ctx = {row["skill_key"]: row for row in _build_skill_books_context(manor, warrior, [], [])}
    assert books_ctx["qizheng_xiangsheng"]["can_learn"] is True
    assert books_ctx["qizheng_xiangsheng"]["skill_name"] == "奇正相生"
    assert books_ctx["ceyin_heji"]["can_learn"] is False
    assert any("智力" in item for item in books_ctx["ceyin_heji"]["unmet_requirements"])

    learned = learn_guest_skill(warrior, qizheng, inv_qz)
    assert learned.source == GuestSkill.Source.BOOK
    assert GuestSkill.objects.filter(guest=warrior, skill=qizheng).exists()
    inv_qz.refresh_from_db()
    assert inv_qz.quantity == 1

    with pytest.raises(GuestNotRequirementError):
        learn_guest_skill(warrior, ceyin, inv_cy)

    # 文门客（55级，智力 300，敏捷 150，防御 190）同时可学【策印合击】与【奇正相生】并消耗仓库库存。
    manor2, strategist = _create_guest(django_user_model, "support_civil_learner")
    strategist.level = 60
    strategist.force = 120
    strategist.intellect = 300
    strategist.defense_stat = 190
    strategist.agility = 150
    strategist.save(update_fields=["level", "force", "intellect", "defense_stat", "agility"])
    inv_cy2 = InventoryItem.objects.create(
        manor=manor2,
        template=book_ceyin,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    inv_qz2 = InventoryItem.objects.create(
        manor=manor2,
        template=book_qz,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    learn_guest_skill(strategist, ceyin, inv_cy2)
    learn_guest_skill(strategist, qizheng, inv_qz2)
    assert GuestSkill.objects.filter(guest=strategist, skill=ceyin).exists()
    assert GuestSkill.objects.filter(guest=strategist, skill=qizheng).exists()
    assert not InventoryItem.objects.filter(pk=inv_cy2.pk).exists()
    assert not InventoryItem.objects.filter(pk=inv_qz2.pk).exists()


# ============ 【策印合击】核心机制测试 ============


def test_ceyin_and_qizheng_trigger_in_preemptive_round_and_ceyin_keeps_stronger_snapshot():
    ceyin = _yaml_skill("ceyin_heji")
    qizheng = _yaml_skill("qizheng_xiangsheng")
    weak_caster = _make_guest("弱军师", intellect=300, luck=300, skills=[ceyin], guest_id=10, owner_entry_id=10)
    strong_caster = _make_guest("强军师", intellect=620, luck=300, skills=[ceyin], guest_id=11, owner_entry_id=11)
    qz_caster = _make_guest("奇正先锋", intellect=500, luck=300, skills=[qizheng], guest_id=12, owner_entry_id=12)
    weak_caster.current_round = 1
    strong_caster.current_round = 1
    qz_caster.current_round = 1

    # 先锋回合（priority=-1）允许释放【策印合击】与【奇正相生】；显式配置 normal_round_only=True 的技能仍会被拦截。
    assert [
        s["key"] for s in trigger_skills(strong_caster, _FixedRng(0.0), round_priority=-1, battle_engine_version="15")
    ] == ["ceyin_heji"]
    assert [
        s["key"] for s in trigger_skills(qz_caster, _FixedRng(0.0), round_priority=-1, battle_engine_version="15")
    ] == ["qizheng_xiangsheng"]
    restricted = copy.deepcopy(ceyin)
    restricted["normal_round_only"] = True
    restricted_caster = _make_guest("受限军师", intellect=620, luck=300, skills=[restricted], guest_id=13)
    assert trigger_skills(restricted_caster, _FixedRng(0.0), round_priority=-1, battle_engine_version="15") == []
    assert len(trigger_skills(restricted_caster, _FixedRng(0.0), round_priority=0, battle_engine_version="15")) == 1

    # 敌方首领处于 0.45 重度护阵减伤时，优先标记未处于重度减伤的最高攻护卫。
    boss = _make_guest(
        "张无忌", side="defender", attack=1200, defense=500, intellect=600, guest_id=90, is_boss=True, slot=1
    )
    boss.battle_modifiers["incoming_damage_multiplier"] = 0.45
    guard_hi = _make_guest("杨逍", side="defender", attack=900, defense=400, intellect=300, guest_id=91, slot=2)
    guard_lo = _make_guest("小卒", side="defender", attack=600, defense=300, intellect=200, guest_id=92, slot=3)

    events1 = execute_support_active_skill(
        strong_caster, ceyin, attacker_team=[strong_caster, weak_caster], defender_team=[boss, guard_hi, guard_lo]
    )
    assert len(events1) == 1
    assert events1[0]["skill_label"] == "主动技能"
    assert guard_hi.battle_modifiers["target_weight_multiplier"] == pytest.approx(10.0)
    assert "_ceyin_mark" not in boss.battle_state
    assert guard_hi.battle_state["_ceyin_mark"]["source_intellect"] == 620.0
    assert guard_hi.battle_state["_ceyin_mark"]["charges"] == 4

    # 消耗 2 层后，低智军师重复施加：权重不叠乘、保留 620 高智快照、补满 4 层！
    guard_hi.battle_state["_ceyin_mark"]["charges"] = 2
    execute_support_active_skill(
        weak_caster, ceyin, attacker_team=[strong_caster, weak_caster], defender_team=[boss, guard_hi, guard_lo]
    )
    assert guard_hi.battle_modifiers["target_weight_multiplier"] == pytest.approx(10.0)
    assert guard_hi.battle_state["_ceyin_mark"]["source_intellect"] == 620.0
    assert guard_hi.battle_state["_ceyin_mark"]["source_guest_id"] == 11
    assert guard_hi.battle_state["_ceyin_mark"]["charges"] == 4

    # v15 历史规则：持续 2 回合在回合初递减（R1 施放，R2 剩余 1 回合仍在，R3 回合初归零并清除权重）。
    prepare_combatants_for_round(
        [strong_caster, weak_caster],
        [boss, guard_hi, guard_lo],
        round_no=2,
        battle_engine_version="15",
    )
    assert guard_hi.battle_modifiers["target_weight_multiplier"] == pytest.approx(10.0)
    prepare_combatants_for_round(
        [strong_caster, weak_caster],
        [boss, guard_hi, guard_lo],
        round_no=3,
        battle_engine_version="15",
    )
    assert "target_weight_multiplier" not in guard_hi.battle_modifiers
    assert "_ceyin_mark" not in guard_hi.battle_state


def test_ceyin_detonation_caps_charges_skips_reactions_and_attributes_coop_damage_to_caster():
    ceyin = _yaml_skill("ceyin_heji")
    fire = _yaml_skill("brahma_true_fire")
    caster = _make_guest("施印军师", intellect=600, luck=300, skills=[ceyin], guest_id=101, owner_entry_id=5, slot=1)
    ally_dps = _make_guest(
        "猛将队友", attack=500, intellect=200, luck=300, skills=[fire], guest_id=102, owner_entry_id=1, slot=2
    )
    enemy = _make_guest(
        "敌方主将",
        side="defender",
        attack=800,
        defense=400,
        intellect=300,
        hp=80000,
        max_hp=80000,
        guest_id=201,
        slot=1,
        template_key="enemy_boss_tpl",
        is_boss=True,
    )
    # 给敌方挂 100% 触发反击 + 反震，验证策印引爆绝不触发二次反伤/反击！
    enemy.battle_modifiers["reflect_ratio"] = 0.25
    enemy.battle_modifiers["reflect_cap"] = 9999
    enemy.battle_modifiers["counter_sources"] = {
        "test_counter": {"chance": 1.0, "damage_multiplier": 1.0, "scale_stat": "attack", "max_per_action": 1}
    }
    caster.current_round = 1
    ally_dps.current_round = 1

    # 军师挂策印并顺手完成普攻（引爆第 1 层）。
    ev_caster = perform_attack(
        caster, [caster, ally_dps], [enemy], _FixedRng(0.0), round_priority=0, battle_engine_version="15"
    )
    assert ev_caster is not None
    followups = [a for a in (ev_caster.get("additional_attacks") or []) if a.get("support_followup")]
    assert len(followups) == 1
    det = followups[0]
    # 600 智打 400 防 300 智：bonus = 300 + 3000 - 60 - 45 = 3195; mult = 1.6 * (1 - 300/1500) = 1.28 -> 4089
    assert det["damage"] == int(3195 * 1.6 * (1.0 - 300.0 / 1500.0))
    assert det["actor_guest_id"] == 101
    assert det["actor_owner_entry_id"] == 5
    assert det["reflect_damage"] == 0
    assert det["counter_damage"] == 0
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 3

    # 队友放爆发技能 + 普攻（两段命中同一目标），本次行动严格只消耗 1 层策印！
    ev_ally = perform_attack(
        ally_dps, [caster, ally_dps], [enemy], _FixedRng(0.0), round_priority=0, battle_engine_version="15"
    )
    assert ev_ally is not None
    ally_followups = [a for a in (ev_ally.get("additional_attacks") or []) if a.get("support_followup")]
    assert len(ally_followups) == 1
    assert ally_followups[0]["actor_owner_entry_id"] == 5
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 2

    # 验证共斗伤害汇总自动把队友引爆的策印伤害归到施印军师玩家（owner_entry_id=5）名下。
    coop_rows = aggregate_event_damage(
        [{"round": 1, "events": [ev_caster, ev_ally]}],
        boss_template_key="enemy_boss_tpl",
    )
    assert coop_rows[5]["total_damage"] >= det["applied_damage"] + ally_followups[0]["applied_damage"]

    # 先锋回合（round_priority=-1 且攻击者 priority=-1）引爆策印同步吃 0.8 倍先攻伤害衰减。
    vanguard = _make_guest("先锋军师", intellect=600, luck=300, skills=[ceyin], guest_id=109, slot=9)
    vanguard.priority = -1
    vanguard.current_round = 1
    vanguard_target = _make_guest(
        "敌方先锋靶", side="defender", attack=800, defense=400, intellect=300, hp=80000, max_hp=80000, guest_id=209
    )
    ev_preempt = perform_attack(
        vanguard, [vanguard], [vanguard_target], _FixedRng(0.0), round_priority=-1, battle_engine_version="15"
    )
    assert ev_preempt is not None
    preempt_det = next(a for a in (ev_preempt.get("additional_attacks") or []) if a.get("support_followup"))
    assert preempt_det["damage"] == int(3195 * 1.6 * (1.0 - 300.0 / 1500.0) * 0.8)

    # 耗尽剩余 2 层后，第 5 次行动不再引爆。
    for _ in range(2):
        ev = perform_attack(
            ally_dps, [caster, ally_dps], [enemy], _FixedRng(0.5), round_priority=0, battle_engine_version="15"
        )
        assert any(a.get("support_followup") for a in (ev.get("additional_attacks") or []))
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 0

    ev_fifth = perform_attack(
        ally_dps, [caster, ally_dps], [enemy], _FixedRng(0.5), round_priority=0, battle_engine_version="15"
    )
    assert not any(a.get("support_followup") for a in (ev_fifth.get("additional_attacks") or []))


def test_ceyin_has_2_round_cooldown_and_troop_attacks_trigger_detonation():
    ceyin = _yaml_skill("ceyin_heji")
    fire = _yaml_skill("brahma_true_fire")

    # 1. 验证 2 回合冷却：R1 施放后，R2/R3 跳过策印自动让位给同门客携带的梵天真火，R4 再次就绪。
    caster = _make_guest(
        "策印军师", intellect=600, luck=300, skills=[ceyin, fire], guest_id=501, owner_entry_id=8, slot=1
    )
    enemy = _make_guest(
        "敌方主将",
        side="defender",
        attack=800,
        defense=400,
        intellect=300,
        hp=120000,
        max_hp=120000,
        guest_id=601,
        slot=1,
        template_key="enemy_boss_tpl",
        is_boss=True,
    )
    caster.current_round = 1
    execute_support_active_skill(caster, ceyin, attacker_team=[caster], defender_team=[enemy])
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 4

    caster.current_round = 2
    r2_skills = trigger_skills(
        caster,
        _FixedRng(0.0),
        round_priority=0,
        battle_engine_version="17",
        attacker_team=[caster],
        defender_team=[enemy],
    )
    assert [s["key"] for s in r2_skills] == ["brahma_true_fire"]
    caster.current_round = 3
    r3_skills = trigger_skills(
        caster,
        _FixedRng(0.0),
        round_priority=0,
        battle_engine_version="17",
        attacker_team=[caster],
        defender_team=[enemy],
    )
    assert [s["key"] for s in r3_skills] == ["brahma_true_fire"]
    caster.current_round = 4
    r4_skills = trigger_skills(
        caster,
        _FixedRng(0.0),
        round_priority=0,
        battle_engine_version="17",
        attacker_team=[caster],
        defender_team=[enemy],
    )
    assert any(s["key"] == "ceyin_heji" for s in r4_skills)

    # 2. 单队护院（<1000）命中带策印敌人 -> 引爆 1 层，伤害归属施印军师且不触发反伤。
    small_troop = Combatant(
        name="精锐刀客",
        attack=180,
        defense=80,
        hp=15000,
        max_hp=15000,
        initial_hp=15000,
        side="attacker",
        rarity="gray",
        luck=10,
        agility=150,
        priority=0,
        kind="troop",
        troop_strength=300,
        initial_troop_strength=300,
        unit_attack=30,
        unit_defense=15,
        unit_hp=50,
        skills=[],
        template_key="dao_ke",
    )
    # 2.5 历史战报回放隔离：v15 / v16 下护院命中绝不引爆策印，不消耗层数。
    for legacy_version in ("15", "16"):
        ev_legacy_troop = perform_attack(
            small_troop,
            [caster, small_troop],
            [enemy],
            _FixedRng(0.5),
            round_priority=0,
            battle_engine_version=legacy_version,
        )
        assert ev_legacy_troop is not None
        assert not any(a.get("support_followup") for a in (ev_legacy_troop.get("additional_attacks") or []))
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 4

    small_troop.current_round = 1
    ev_small = perform_attack(
        small_troop, [caster, small_troop], [enemy], _FixedRng(0.5), round_priority=0, battle_engine_version="17"
    )
    assert ev_small is not None
    small_followups = [a for a in (ev_small.get("additional_attacks") or []) if a.get("support_followup")]
    assert len(small_followups) == 1
    assert small_followups[0]["actor"] == "策印军师"
    assert small_followups[0]["actor_guest_id"] == 501
    assert small_followups[0]["actor_owner_entry_id"] == 8
    assert small_followups[0]["damage"] == int(3195 * 1.6 * (1.0 - 300.0 / 1500.0))
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 3

    # 3. 满千分队护院（>=1000，分 2 段出手命中同一目标）-> 每次行动仍严格至多引爆 1 层！
    grouped_troop = Combatant(
        name="大队刀圣",
        attack=240,
        defense=120,
        hp=60000,
        max_hp=60000,
        initial_hp=60000,
        side="attacker",
        rarity="gray",
        luck=10,
        agility=150,
        priority=0,
        kind="troop",
        troop_strength=1200,
        initial_troop_strength=1200,
        unit_attack=35,
        unit_defense=18,
        unit_hp=50,
        skills=[],
        template_key="dao_sheng",
    )
    grouped_troop.current_round = 1
    ev_grouped = perform_attack(
        grouped_troop, [caster, grouped_troop], [enemy], _FixedRng(0.5), round_priority=0, battle_engine_version="17"
    )
    assert ev_grouped is not None
    grouped_followups = [a for a in (ev_grouped.get("additional_attacks") or []) if a.get("support_followup")]
    assert len(grouped_followups) == 1
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 2

    # 4. 城防箭塔（kind="city_defense"）命中带策印目标绝不引爆策印。
    tower = Combatant(
        name="箭塔",
        attack=800,
        defense=100,
        hp=10000,
        max_hp=10000,
        initial_hp=10000,
        side="attacker",
        rarity="city_defense",
        luck=0,
        agility=0,
        priority=0,
        kind="city_defense",
        troop_strength=1,
        initial_troop_strength=1,
        skills=[],
        template_key="arrow_tower",
    )
    tower.current_round = 1
    ev_tower = perform_attack(
        tower, [caster, tower], [enemy], _FixedRng(0.5), round_priority=0, battle_engine_version="17"
    )
    assert ev_tower is not None
    assert not any(a.get("support_followup") for a in (ev_tower.get("additional_attacks") or []))
    assert enemy.battle_state["_ceyin_mark"]["charges"] == 2


@pytest.mark.django_db
def test_migration_0369_updates_and_reverts_ceyin_skill_cooldown():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guests.models import Skill

    Skill.objects.update_or_create(
        key="ceyin_heji",
        defaults={
            "name": "策印合击",
            "rarity": "purple",
            "kind": "active",
            "description": "旧文案",
            "passive_config": {"active": {"support_effect": "ceyin_heji"}},
        },
    )
    mig = import_module("gameplay.migrations.0369_ceyin_heji_cooldown_and_troop_trigger")
    schema_editor = SimpleNamespace(connection=connection)
    mig.apply_ceyin_update(apps, schema_editor)

    updated = Skill.objects.get(key="ceyin_heji")
    assert updated.passive_config["active"]["cooldown_rounds"] == 2
    assert "2回合冷却" in updated.description
    assert "门客或护院攻击" in updated.description

    mig.revert_ceyin_update(apps, schema_editor)
    reverted = Skill.objects.get(key="ceyin_heji")
    assert "cooldown_rounds" not in reverted.passive_config["active"]


# ============ 【奇正相生】核心机制测试 ============


def test_qizheng_unique_team_slots_no_reheal_while_in_zheng_and_cooldown_2_rounds():
    qizheng = _yaml_skill("qizheng_xiangsheng")
    fire = _yaml_skill("brahma_true_fire")

    caster1 = _make_guest("军师甲", intellect=600, luck=300, skills=[qizheng, fire], guest_id=1, slot=1)
    caster2 = _make_guest("武辅乙", force=450, intellect=240, luck=300, skills=[qizheng], guest_id=2, slot=2)
    carry = _make_guest("主力武核", force=700, intellect=200, luck=100, hp=20000, max_hp=20000, guest_id=3, slot=3)
    tank = _make_guest("前排肉盾", force=400, intellect=200, defense=600, hp=12000, max_hp=30000, guest_id=4, slot=4)
    team = [caster1, caster2, carry, tank]
    caster1.current_round = 1
    caster2.current_round = 1

    # R1：军师甲施放奇正相生 -> carry 得【出奇】，tank（40% 血最低）得【守正】+ 回血！
    ev1 = execute_support_active_skill(caster1, qizheng, attacker_team=team, defender_team=[])
    assert len(ev1) == 2
    assert ev1[0]["effect"] == "奇正相生·出奇"
    assert ev1[0]["unit"] == "主力武核"
    assert ev1[1]["effect"] == "奇正相生·守正"
    assert ev1[1]["unit"] == "前排肉盾"
    # 600智：min(1200 + 6000, 30000 * 0.16) = min(7200, 4800) = 4800
    assert ev1[1]["healed"] == 4800
    assert tank.hp == 16800
    # 出奇运势：min(50, 20 + 600*0.05) = 50 -> 有效运势 150
    assert get_effective_luck(carry) == pytest.approx(150.0)
    # 出奇增伤对门客 +18%、对护院减半 +9%
    enemy_guest = _make_guest("敌门客", side="defender", guest_id=99)
    enemy_troop = SimpleNamespace(kind="troop", battle_modifiers={}, battle_state={})
    assert adjust_arena_coop_damage(carry, enemy_guest, 1000.0) == pytest.approx(1180.0)
    assert adjust_arena_coop_damage(carry, enemy_troop, 1000.0) == pytest.approx(1090.0)
    # 守正减伤 -20%；叠加铁壁(0.70) 后为 0.56，再叠加更高减伤也不低于 0.45 全局底线！
    assert adjust_arena_coop_damage(enemy_guest, tank, 1000.0) == pytest.approx(800.0)
    tank.battle_modifiers["incoming_damage_multiplier"] = 0.50
    assert adjust_arena_coop_damage(enemy_guest, tank, 1000.0) == pytest.approx(450.0)
    tank.battle_modifiers.clear()

    # 军师甲进入 2 回合冷却：R2、R3 无法触发奇正相生，但不影响正常触发同门客携带的梵天真火；R4 再次就绪！
    caster1.current_round = 2
    r2_skills = trigger_skills(caster1, _FixedRng(0.0), round_priority=0, battle_engine_version="15")
    assert [s["key"] for s in r2_skills] == ["brahma_true_fire"]
    caster1.current_round = 3
    r3_skills = trigger_skills(caster1, _FixedRng(0.0), round_priority=0, battle_engine_version="15")
    assert [s["key"] for s in r3_skills] == ["brahma_true_fire"]
    caster1.current_round = 4
    r4_skills = trigger_skills(caster1, _FixedRng(0.0), round_priority=0, battle_engine_version="15")
    assert any(s["key"] == "qizheng_xiangsheng" for s in r4_skills)

    # 验证核心规则：处于【守正】状态的肉盾再次被【守正】选中时，不能再次回血！
    caster2.current_round = 2
    tank.hp = 14000
    ev2 = execute_support_active_skill(caster2, qizheng, attacker_team=team, defender_team=[])
    assert ev2[1]["unit"] == "前排肉盾"
    assert ev2[1].get("healed", 0) == 0
    assert tank.hp == 14000

    # 验证阵营唯一 1 个出奇 + 1 个守正：当另一名队友血量更低时，守正自动转移并清除肉盾身上的旧守正！
    caster1.current_round = 4
    carry.hp = 4000  # 20% 血低于肉盾
    ev3 = execute_support_active_skill(caster1, qizheng, attacker_team=team, defender_team=[])
    assert ev3[1]["unit"] == "主力武核"
    assert ev3[1]["healed"] > 0
    assert "_qizheng_zheng" not in tank.battle_state
    assert "_qizheng_zheng" in carry.battle_state
    zheng_holders = [u for u in team if "_qizheng_zheng" in u.battle_state]
    qi_holders = [u for u in team if "_qizheng_qi" in u.battle_state]
    assert len(zheng_holders) == 1
    assert len(qi_holders) == 1

    # 同回合防乒乓：R4 刚奶过 carry，同回合 caster2 再放即使转移回肉盾也不在同回合二次刷血。
    caster2.current_round = 4
    tank.hp = 2000  # 切回肉盾最低血
    ev4 = execute_support_active_skill(caster2, qizheng, attacker_team=team, defender_team=[])
    assert ev4[1]["unit"] == "前排肉盾"
    assert ev4[1].get("healed", 0) == 0
    assert "_qizheng_zheng" not in carry.battle_state
    assert "_qizheng_zheng" in tank.battle_state


def test_qizheng_pending_promotion_and_action_consumption():
    qizheng = _yaml_skill("qizheng_xiangsheng")
    caster = _make_guest("军师", intellect=600, guest_id=1, slot=1)
    carry = _make_guest("已行动主C", force=700, hp=15000, max_hp=20000, guest_id=2, slot=2)
    carry.has_acted_this_round = True
    caster.current_round = 1

    execute_support_active_skill(caster, qizheng, attacker_team=[caster, carry], defender_team=[])
    # 本回合已行动，进入 pending，不浪费在当回合。
    assert carry.battle_state["_qizheng_qi"]["active"] == 0
    assert carry.battle_state["_qizheng_qi"]["pending"] == 2

    # 下一回合晋升为 active=2，行动 2 次后精准消散。
    prepare_combatants_for_round([caster, carry], [], round_no=2)
    assert carry.battle_state["_qizheng_qi"]["active"] == 2
    for expected_left in (1, 0):
        cap = capture_active_support_effects(carry)
        consume_active_support_effects(carry, cap)
        if expected_left:
            assert carry.battle_state["_qizheng_qi"]["active"] == expected_left
        else:
            assert "_qizheng_qi" not in carry.battle_state


# ============ 战报模板渲染测试 ============


def test_battle_report_templates_render_support_active_events_and_ceyin_followup():
    from battle.report_events import group_action_recovery_events, group_inline_support_events
    from battle.view_helpers import build_rounds_display

    passive_html = render_to_string(
        "battle/partials/passive_event_summary.html",
        {
            "passive_event": {
                "unit": "主力武核",
                "skill_label": "主动技能",
                "effect": "奇正相生·守正",
                "message": "由 军师甲 施展：所受伤害-20%（持续 2 次行动）",
                "healed": 4800,
                "unit_state": {"hp": 16800, "max_hp": 30000, "kind": "guest", "side": "attacker"},
            },
            "visible_side": "attacker",
            "spectator": False,
        },
    )
    assert "主动技能：" in passive_html
    assert "奇正相生·守正" in passive_html
    assert "由 军师甲 施展" in passive_html
    assert "恢复 +4800 生命" in passive_html

    followup_html = render_to_string(
        "battle/partials/attack_damage_summary.html",
        {
            "attack": {
                "actor": "施印军师",
                "target": "敌方主将",
                "skills": ["策印合击"],
                "damage": 4089,
                "kills": 0,
                "support_followup": True,
                "side": "attacker",
            },
            "event": {"actor": "猛将队友", "side": "attacker"},
            "round": {"priority": 0},
            "visible_side": "attacker",
            "spectator": False,
        },
    )
    assert "施印军师【策印合击】引爆" in followup_html
    assert "4089" in followup_html

    # 端到端实战战报：验证辅助主动技能渲染为 event-support-active-row（绝不被 JS 被动折叠隐藏）
    # 且行动前恢复分组不会错误吞并紧随其后的辅助主动技能事件。
    ceyin = _yaml_skill("ceyin_heji")
    qizheng = _yaml_skill("qizheng_xiangsheng")
    atk = [
        _make_guest(
            "施印军师", side="attacker", intellect=600, agility=320, luck=300, skills=[ceyin], guest_id=1, slot=1
        ),
        _make_guest(
            "奇正军师", side="attacker", intellect=560, agility=300, luck=300, skills=[qizheng], guest_id=2, slot=2
        ),
        _make_guest(
            "前排重盾", side="attacker", force=450, defense=500, hp=15000, max_hp=25000, agility=220, guest_id=3, slot=3
        ),
        _make_guest("主力武核", side="attacker", force=720, agility=260, luck=200, guest_id=4, slot=4),
    ]
    dfd = [
        _make_guest(
            "敌方武核",
            side="defender",
            attack=850,
            defense=360,
            intellect=260,
            hp=35000,
            max_hp=35000,
            guest_id=11,
            slot=1,
        ),
        _make_guest(
            "敌方护卫",
            side="defender",
            attack=500,
            defense=420,
            intellect=220,
            hp=35000,
            max_hp=35000,
            guest_id=12,
            slot=2,
        ),
    ]
    sim = simulate_battle(
        atk,
        dfd,
        _FixedRng(0.0),
        seed=1,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version="15",
    )
    display_rounds = build_rounds_display(sim.rounds, {})
    r1 = display_rounds[0]
    rendered = render_to_string(
        "battle/partials/round_event_list.html",
        {
            "events": r1["left_events"],
            "event_list_class": "attacker",
            "round": r1,
            "my_side": "attacker",
            "is_spectator": False,
        },
    )
    assert 'class="event-support-active-row"' not in rendered
    assert 'class="event-target-summary event-damage-summary event-support-active-entry"' in rendered
    assert 'class="event-passive-row"' not in rendered
    assert "策印合击" in rendered
    assert "奇正相生·出奇" in rendered
    assert "奇正相生·守正" in rendered
    assert "由 奇正军师 施展" not in rendered
    assert "施印军师【策印合击】引爆" in rendered
    # 策印合击与奇正相生均合并在施法者自己的行动条内，不额外占用独立行动条，且显示在普通攻击上方。
    assert not any(ev.get("type") == "passive" and ev.get("skill_label") == "主动技能" for ev in r1["left_events"])
    ceyin_action = next(ev for ev in r1["left_events"] if ev.get("actor") == "施印军师")
    assert [ev["effect"] for ev in ceyin_action["support_active_events_before"]] == ["策印合击"]
    assert ceyin_action["support_active_events_before"][0]["target_name"] == "敌方武核"
    ceyin_block = rendered[rendered.index("施印军师") : rendered.index("奇正军师")]
    assert ceyin_block.index("策印合击") < ceyin_block.index("普通攻击：")
    assert (
        '对<strong class="event-target-name">敌方武核</strong>施展<span class="event-active-skill">策印合击</span>：施加策印（受击权重×10，持续 2 回合，上限 4 层）'
        in ceyin_block
    )

    qizheng_action = next(ev for ev in r1["left_events"] if ev.get("actor") == "奇正军师")
    assert [ev["effect"] for ev in qizheng_action["support_active_events_before"]] == [
        "奇正相生·出奇",
        "奇正相生·守正",
    ]
    assert rendered.index("奇正相生·出奇") < rendered.index("奇正相生·守正")
    qizheng_block = rendered[rendered.index("奇正军师") :]
    assert qizheng_block.index("奇正相生·出奇") < qizheng_block.index("普通攻击：")
    assert qizheng_block.index("奇正相生·守正") < qizheng_block.index("普通攻击：")
    assert (
        '对<strong class="event-target-name">主力武核</strong>施展<span class="event-active-skill">奇正相生·出奇</span>：运势+'
        in qizheng_block
    )
    assert (
        '对<strong class="event-target-name">前排重盾</strong>施展<span class="event-active-skill">奇正相生·守正</span>：所受伤害-20%'
        in qizheng_block
    )

    from django.template import Context, Engine

    debugger_engine = Engine(
        dirs=[str(ROOT / "battle_debugger" / "templates"), str(ROOT / "battle" / "templates")],
        libraries={"battle_report": "battle.templatetags.battle_report"},
    )
    debugger_rendered = debugger_engine.get_template("battle_debugger/partials/event_list.html").render(
        Context({"round": sim.rounds[0], "side": "attacker", "side_name": "attacker"})
    )
    assert (
        '对<strong class="event-target-name">敌方武核</strong>施展<span class="event-active-skill">策印合击</span>：施加策印（受击权重×10，持续 2 回合，上限 4 层）'
        in debugger_rendered
    )
    assert (
        '对<strong class="event-target-name">主力武核</strong>施展<span class="event-active-skill">奇正相生·出奇</span>'
        in debugger_rendered
    )
    assert (
        '对<strong class="event-target-name">前排重盾</strong>施展<span class="event-active-skill">奇正相生·守正</span>'
        in debugger_rendered
    )
    assert "施印军师【策印合击】引爆" in debugger_rendered

    # 兼容历史已入库的旧版 v15 战报：独立奇正相生与策印合击条目自动并入施法者行动条。
    legacy_events = [
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": "attacker",
            "unit": "主力武核",
            "effect": "奇正相生·出奇",
            "message": "由 奇正军师 施展：运势+48，伤害+17%（持续 2 次行动）",
            "source_guest_id": 2,
            "order": 1,
        },
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": "attacker",
            "unit": "前排重盾",
            "effect": "奇正相生·守正",
            "message": "由 奇正军师 施展：所受伤害-20%（持续 2 次行动）",
            "healed": 4000,
            "source_guest_id": 2,
            "order": 2,
        },
        {"actor": "奇正军师", "actor_guest_id": 2, "target": "敌方武核", "side": "attacker", "damage": 400, "order": 3},
        {
            "type": "passive",
            "skill_label": "主动技能",
            "side": "attacker",
            "unit": "施印军师",
            "effect": "策印合击",
            "message": "标记 敌方武核（集火 2 回合，上限 4 层）",
            "order": 4,
        },
        {"actor": "施印军师", "target": "敌方武核", "side": "attacker", "damage": 350, "order": 5},
    ]
    merged_legacy = group_inline_support_events(legacy_events)
    assert len(merged_legacy) == 2
    assert merged_legacy[0]["actor"] == "奇正军师"
    assert merged_legacy[0]["order"] == 1
    assert [ev["detail_message"] for ev in merged_legacy[0]["support_active_events_before"]] == [
        "运势+48，伤害+17%（持续 2 次行动）",
        "所受伤害-20%（持续 2 次行动）",
    ]
    assert merged_legacy[1]["actor"] == "施印军师"
    assert merged_legacy[1]["order"] == 2
    assert merged_legacy[1]["support_active_events_before"][0]["target_name"] == "敌方武核"
    assert merged_legacy[1]["support_active_events_before"][0]["detail_message"] == "施加策印（集火 2 回合，上限 4 层）"

    # 五气朝元回血后紧跟独立策印合击时：完整展示链先归并策印、再归并五气朝元；单独调用恢复分组也不误吞主动技能。
    mixed = [
        {"type": "heal", "effect": "五气朝元", "side": "attacker", "unit": "施印军师", "healed": 500, "order": 1},
        {
            "type": "passive",
            "skill_label": "主动技能",
            "effect": "策印合击",
            "side": "attacker",
            "unit": "施印军师",
            "message": "标记 敌方武核（集火 2 回合，上限 4 层）",
            "order": 2,
        },
        {"actor": "施印军师", "target": "敌方武核", "side": "attacker", "damage": 400, "order": 3},
    ]
    grouped_full = group_action_recovery_events(group_inline_support_events(mixed))
    assert len(grouped_full) == 1
    assert grouped_full[0]["action_recovery_events_before"][0]["effect"] == "五气朝元"
    assert grouped_full[0]["support_active_events_before"][0]["effect"] == "策印合击"
    grouped = group_action_recovery_events(mixed)
    assert len(grouped) == 3
    assert grouped[1]["effect"] == "策印合击"
    assert "action_recovery_events_before" not in grouped[2]


def test_support_active_skill_edge_cases_dr_floor_pending_zheng_luck_zero_and_no_valid_target():
    ceyin = _yaml_skill("ceyin_heji")
    qizheng = _yaml_skill("qizheng_xiangsheng")
    fire = _yaml_skill("brahma_true_fire")

    # 1. 目标既有减伤已低于 0.45 时，【守正】绝不可反向放大伤害
    enemy = _make_guest("敌方攻手", side="defender", guest_id=301)
    tank = _make_guest("超重甲肉盾", side="attacker", defense=600, hp=10000, max_hp=20000, guest_id=302)
    tank.battle_modifiers["incoming_damage_multiplier"] = 0.30
    tank.battle_state["_qizheng_zheng"] = {"dr_mult": 0.80, "active": 2, "pending": 0}
    assert adjust_arena_coop_damage(enemy, tank, 1000.0) == pytest.approx(300.0)

    # 2. 【守正】挂给已行动队友（pending=2）时，当回合剩余受击立即生效减伤
    tank.battle_modifiers.clear()
    tank.battle_state["_qizheng_zheng"] = {"dr_mult": 0.80, "active": 0, "pending": 2}
    assert adjust_arena_coop_damage(enemy, tank, 1000.0) == pytest.approx(800.0)

    # 3. 施法者自身血线最低给自己挂/刷新【守正】时进入 pending，本回合结算后仍完整保留 2 次行动
    caster = _make_guest("低血军师", intellect=500, hp=5000, max_hp=20000, skills=[qizheng], guest_id=303, slot=1)
    ally = _make_guest("满血武核", force=700, hp=20000, max_hp=20000, guest_id=304, slot=2)
    caster.current_round = 1
    caster.battle_state["_qizheng_zheng"] = {"dr_mult": 0.80, "active": 1, "pending": 0}
    cap = capture_active_support_effects(caster)
    execute_support_active_skill(caster, qizheng, attacker_team=[caster, ally], defender_team=[enemy])
    consume_active_support_effects(caster, cap)
    prepare_combatants_for_round([caster, ally], [enemy], round_no=2)
    assert caster.battle_state["_qizheng_zheng"]["active"] == 2

    # 4. luck == 0 必须按 1.0 下限处理，不得误退回 50.0
    zero_luck = _make_guest("零运门客", luck=0, guest_id=305)
    assert get_effective_luck(zero_luck) == pytest.approx(1.0)

    # 5. 无合法目标时（单挑无队友的奇正 / 对纯护院的策印），辅助主动不占用主动位，让位给输出主动技能
    solo_caster = _make_guest("独行军师", intellect=600, luck=300, skills=[qizheng, fire], guest_id=306)
    solo_triggered = trigger_skills(
        solo_caster,
        _FixedRng(0.0),
        battle_engine_version="15",
        attacker_team=[solo_caster],
        defender_team=[enemy],
    )
    assert [s["key"] for s in solo_triggered] == ["brahma_true_fire"]

    troop_only = Combatant(
        name="敌方刀兵",
        attack=200,
        defense=100,
        hp=5000,
        max_hp=5000,
        initial_hp=5000,
        side="defender",
        rarity="gray",
        luck=10,
        agility=100,
        priority=0,
        kind="troop",
        troop_strength=500,
        skills=[],
        template_key="blade",
    )
    ceyin_caster = _make_guest("打兵军师", intellect=600, luck=300, skills=[ceyin, fire], guest_id=307)
    vs_troop_triggered = trigger_skills(
        ceyin_caster,
        _FixedRng(0.0),
        battle_engine_version="15",
        attacker_team=[ceyin_caster],
        defender_team=[troop_only],
    )
    assert [s["key"] for s in vs_troop_triggered] == ["brahma_true_fire"]

    # 6. Schema 严格拦截未知 support_params、0 值除数/权重、倒挂上下限与被动技能误挂 support_effect
    strict_bad_doc = {
        "skills": [
            {
                "key": "bad_ceyin_params",
                "name": "错误策印",
                "rarity": "purple",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "support_effect": "ceyin_heji",
                        "support_params": {"weight_mult": 0, "typo_key": 1},
                    }
                },
            },
            {
                "key": "bad_qizheng_params",
                "name": "错误奇正",
                "rarity": "purple",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "support_effect": "qizheng_xiangsheng",
                        "support_params": {"qi_dmg_int_div": 0, "qi_dmg_base": 0.3, "qi_dmg_cap": 0.2},
                    }
                },
            },
            {
                "key": "bad_passive_support",
                "name": "被动误挂辅助",
                "rarity": "purple",
                "kind": "passive",
                "passive_config": {
                    "active": {"support_effect": "ceyin_heji"},
                },
            },
        ]
    }
    strict_res = validate_guest_skills(strict_bad_doc)
    assert not strict_res.is_valid
    assert len(strict_res.errors) >= 5


def test_ceyin_detonation_actor_defeated_reflects_caster_state_not_triggering_attacker():
    from battle.simulation.support_followup import try_trigger_ceyin_detonation

    ceyin = _yaml_skill("ceyin_heji")
    strategist = _make_guest("施印军师", intellect=600, hp=15000, max_hp=20000, skills=[ceyin], guest_id=401, slot=1)
    dead_trigger = _make_guest("阵亡触发者", force=500, hp=0, max_hp=20000, guest_id=402, slot=2)
    enemy = _make_guest("敌方武核", side="defender", hp=20000, max_hp=20000, guest_id=403, slot=1)
    strategist.current_round = 1
    dead_trigger.current_round = 1

    execute_support_active_skill(
        strategist,
        ceyin,
        attacker_team=[strategist, dead_trigger],
        defender_team=[enemy],
    )
    detonation = try_trigger_ceyin_detonation(
        dead_trigger,
        [enemy],
        _FixedRng(0.5),
        attacker_team=[strategist, dead_trigger],
        defender_team=[enemy],
        battle_engine_version="17",
    )
    assert detonation is not None
    assert detonation["actor"] == "施印军师"
    assert detonation["actor_defeated"] is False

    # 若施法军师已阵亡，则引爆战报如实标记 actor_defeated=True
    strategist.hp = 0
    detonation_dead_caster = try_trigger_ceyin_detonation(
        dead_trigger,
        [enemy],
        _FixedRng(0.5),
        attacker_team=[strategist, dead_trigger],
        defender_team=[enemy],
        battle_engine_version="17",
    )
    assert detonation_dead_caster is not None
    assert detonation_dead_caster["actor_defeated"] is True
