"""「凝锋滞影」反敏主动技能、迟缓状态、拍卖行/竞技场兑换及迁移测试。"""

from __future__ import annotations

import importlib
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from battle.combatants_pkg.core import Combatant
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.simulation.damage_calculation import (
    calculate_attack_damage,
    get_agility_suppression_damage_multiplier,
    process_status_effects,
    status_chance_multiplier,
    with_agility_suppression_status,
)
from battle.simulation.target_selection import select_attack_targets
from battle.skills import skill_damage_bonus
from battle.support_effects import (
    cleanse_unit_negative_statuses,
    get_effective_agility,
    get_yiyi_dailao_damage_multiplier,
    select_highest_agility_enemy_target,
)
from battle.utils.status_effects import (
    CONTROL_STATUS_EFFECTS,
    STATUS_DEFINITIONS,
    apply_status_effect,
    get_agility_multiplier,
    handle_pre_action_status,
)
from core.utils.yaml_validators.base import ValidationResult
from core.utils.yaml_validators.production import _validate_passive_config
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.arena.core import exchange_arena_reward
from gameplay.services.arena.rewards import get_arena_reward_definition
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestArchetype, GuestSkill, GuestTemplate, Skill
from trade.services.auction_config import get_auction_config, reload_auction_config

migration_0391 = importlib.import_module("gameplay.migrations.0391_ningfeng_zhiying_skill_and_book")

NINGFENG_SKILL = {
    "key": "ningfeng_zhiying",
    "name": "凝锋滞影",
    "kind": "active",
    "targets": 1,
    "damage_formula": {
        "base": 950,
        "ally": {"intellect": 8.6, "defense": 2.2, "luck": 0.4},
        "enemy": {"defense": 0.2, "intellect": 0.25},
    },
    "target_priority": "highest_agility",
    "target_priority_chance": 0.5,
    "passive_config": {
        "active": {
            "target_priority": "highest_agility",
            "target_priority_chance": 0.5,
        },
        "agility_suppression": {
            "enemy_agility_cap": 700,
            "scale": 1.0,
            "max_bonus": 0.60,
            "base_slow_chance": 0.20,
            "fast_slow_chance": 0.50,
            "slow_duration": 2,
        },
    },
}


def _make_unit(
    name: str,
    *,
    side: str = "attacker",
    kind: str = "guest",
    agility: int = 280,
    intellect: int = 350,
    defense: int = 300,
    luck: int = 50,
    hp: int = 50000,
    priority: int = 0,
    troop_strength: int = 0,
    slot: int = 0,
    skills: list[dict] | None = None,
    battle_state: dict | None = None,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        kind=kind,
        rarity="purple",
        priority=priority,
        troop_strength=troop_strength,
        attack=500,
        defense=defense,
        hp=hp,
        max_hp=hp,
        agility=agility,
        luck=luck,
        force_attr=200,
        intellect_attr=intellect,
        skills=list(skills or []),
        combatant_slot=slot,
        battle_state=dict(battle_state or {}),
    )


def test_slowed_status_definition_multiplier_refresh_cleanse_and_non_control():
    assert "slowed" in STATUS_DEFINITIONS
    assert "slowed" not in CONTROL_STATUS_EFFECTS
    assert STATUS_DEFINITIONS["slowed"]["skip_action"] is False
    assert STATUS_DEFINITIONS["slowed"]["agility_multiplier"] == pytest.approx(0.70)

    target = _make_unit("高敏敌", side="defender", agility=500)
    assert apply_status_effect(target, "slowed", 2, defer=False) is True
    assert target.agility == 500  # 不改写原始属性
    assert get_agility_multiplier(target) == pytest.approx(0.70)
    assert get_effective_agility(target) == pytest.approx(350.0)

    # 软减益不跳过回合
    events: list[dict] = []
    assert handle_pre_action_status(target, events) is False
    assert events == []

    # 不叠加，重复施加仅刷新持续回合
    apply_status_effect(target, "slowed", 1, defer=False)
    assert get_effective_agility(target) == pytest.approx(350.0)
    assert target.status_effects["slowed"]["active"] == 2

    # 联动以逸待劳减伤（被迟缓后有效敏捷从 500 降到 350）
    defender = _make_unit(
        "守将",
        side="attacker",
        agility=250,
        skills=[
            {
                "key": "yiyi_dailao",
                "kind": "passive",
                "passive_config": {"speed_suppression": {"scale": 0.55, "max_reduction": 0.36}},
            }
        ],
    )
    unslowed = _make_unit("未迟缓", side="defender", agility=500)
    assert get_yiyi_dailao_damage_multiplier(target, defender) > get_yiyi_dailao_damage_multiplier(unslowed, defender)

    # 可被净化清除
    cleansed = cleanse_unit_negative_statuses(target)
    assert "迟缓" in cleansed
    assert get_effective_agility(target) == pytest.approx(500.0)


def test_slowed_stacks_multiplicatively_with_diaochan_biyue_boost():
    diaochan = _make_unit(
        "貂蝉",
        side="defender",
        agility=400,
        battle_state={"_diaochan_biyue_agility": {"round": 1, "multiplier": 2.0}},
    )
    diaochan.current_round = 1
    assert get_effective_agility(diaochan) == pytest.approx(800.0)

    apply_status_effect(diaochan, "slowed", 2, defer=False)
    assert get_effective_agility(diaochan) == pytest.approx(560.0)


def test_agility_suppression_damage_multiplier_cap_and_troop_behavior():
    caster = _make_unit("文将", agility=280, intellect=841, defense=310, luck=50)
    slower = _make_unit("慢将", side="defender", agility=220, defense=450, intellect=350)
    equal = _make_unit("同速", side="defender", agility=280, defense=450, intellect=350)
    mid_fast = _make_unit("中敏", side="defender", agility=450, defense=450, intellect=350)
    ultra_fast = _make_unit("极速", side="defender", agility=900, defense=450, intellect=350)
    troop = _make_unit("护院", side="defender", kind="troop", agility=0)

    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, caster, slower) == pytest.approx(1.0)
    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, caster, equal) == pytest.approx(1.0)
    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, caster, troop) == pytest.approx(1.0)
    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, caster, mid_fast) == pytest.approx(
        1.0 + (450 - 280) / 450
    )
    # 900 敏捷按 700 封顶计算 -> (700 - 280) / 700 = 0.60
    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, caster, ultra_fast) == pytest.approx(1.60)

    # 验证满增伤数值靠近并略高于梵天真火基准（13,626）
    base_bonus = skill_damage_bonus([NINGFENG_SKILL], caster, ultra_fast)
    assert base_bonus == pytest.approx(8707.1)
    assert base_bonus * 1.60 == pytest.approx(13931.36)

    # 端到端 burst 伤害路径验证：同随机种子下满增伤倍率保持 1.60
    eq_target = _make_unit("同速对照", side="defender", agility=280, defense=450, intellect=350)
    d_eq = calculate_attack_damage(
        caster,
        eq_target,
        [NINGFENG_SKILL],
        random.Random(42),
        round_priority=0,
        damage_component="burst",
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    d_fast = calculate_attack_damage(
        caster,
        ultra_fast,
        [NINGFENG_SKILL],
        random.Random(42),
        round_priority=0,
        damage_component="burst",
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert d_fast.damage / d_eq.damage == pytest.approx(1.60, rel=1e-3)

    # 施法者敏捷高于 700 封顶值时无增伤，但迟缓概率仍按真实敏捷差判定
    super_caster = _make_unit("极速文将", agility=750, intellect=841, defense=310, luck=50)
    assert get_agility_suppression_damage_multiplier(NINGFENG_SKILL, super_caster, ultra_fast) == pytest.approx(1.0)
    assert with_agility_suppression_status([NINGFENG_SKILL], super_caster, ultra_fast)[0][
        "status_probability"
    ] == pytest.approx(0.50)

    # 配置显式 None 概率值时应安全回落为 0，不抛出 TypeError
    none_chance_skill = {
        **NINGFENG_SKILL,
        "passive_config": {
            **NINGFENG_SKILL["passive_config"],
            "agility_suppression": {
                **NINGFENG_SKILL["passive_config"]["agility_suppression"],
                "base_slow_chance": None,
                "fast_slow_chance": None,
            },
        },
    }
    assert with_agility_suppression_status([none_chance_skill], caster, ultra_fast) == [none_chance_skill]


def test_agility_suppression_slow_chance_respects_kind_resist_and_preemptive():
    caster = _make_unit("文将", agility=280, intellect=500)
    fast = _make_unit("高速将", side="defender", agility=500, intellect=300)
    slow = _make_unit("低速将", side="defender", agility=200, intellect=300)
    troop = _make_unit("小兵", side="defender", kind="troop", agility=0)

    fast_skills = with_agility_suppression_status([NINGFENG_SKILL], caster, fast)
    assert fast_skills[0]["status_effect"] == "slowed"
    assert fast_skills[0]["status_probability"] == pytest.approx(0.50)
    assert fast_skills[0]["status_duration"] == 2
    assert "status_effect" not in NINGFENG_SKILL  # 不污染共享模板

    slow_skills = with_agility_suppression_status([NINGFENG_SKILL], caster, slow)
    assert slow_skills[0]["status_probability"] == pytest.approx(0.20)

    # 对小兵不注入迟缓
    assert with_agility_suppression_status([NINGFENG_SKILL], caster, troop) == [NINGFENG_SKILL]

    # 校验智力抗性与先手折减透传进 process_status_effects
    preemptive_caster = _make_unit("先手文将", agility=280, intellect=500, priority=-1)
    normal_mult = status_chance_multiplier(preemptive_caster, fast, CURRENT_BATTLE_ENGINE_VERSION, round_priority=0)
    preemptive_mult = status_chance_multiplier(
        preemptive_caster, fast, CURRENT_BATTLE_ENGINE_VERSION, round_priority=-1
    )
    assert normal_mult < 1.0
    assert preemptive_mult < normal_mult

    # 刚好落在阈值内/外验证确实乘了 status_chance_multiplier
    hit_threshold = 0.50 * preemptive_mult
    assert process_status_effects(
        preemptive_caster,
        _make_unit("高速将A", side="defender", agility=500, intellect=300),
        [NINGFENG_SKILL],
        SimpleNamespace(random=lambda: hit_threshold - 1e-6),  # type: ignore[arg-type]
        phase="inflict",
        round_priority=-1,
    ) == ["迟缓"]
    assert (
        process_status_effects(
            preemptive_caster,
            _make_unit("高速将B", side="defender", agility=500, intellect=300),
            [NINGFENG_SKILL],
            SimpleNamespace(random=lambda: hit_threshold + 1e-6),  # type: ignore[arg-type]
            phase="inflict",
            round_priority=-1,
        )
        == []
    )


def test_highest_agility_targeting_skips_untargetable_and_triggers_about_half():
    actor = _make_unit("文将", side="attacker", agility=260, skills=[NINGFENG_SKILL])
    hidden_fast = _make_unit(
        "隐匿高敏",
        side="defender",
        agility=700,
        slot=0,
        battle_state={"_diaochan_biyue_shield": {"round": 0}},
    )
    visible_fast = _make_unit("可见次高敏", side="defender", agility=520, slot=1)
    slow_guest = _make_unit("慢速门客", side="defender", agility=200, slot=2)

    # 先验证 select_highest_agility_enemy_target 直接跳过不可选中单位（含闭月）
    assert select_highest_agility_enemy_target([hidden_fast, visible_fast, slow_guest]) is visible_fast

    # 无存活门客时回退到存活小兵
    troop = _make_unit("护院", side="defender", kind="troop", agility=0, troop_strength=100, slot=0)
    assert select_highest_agility_enemy_target([troop]) is troop

    # 验证约 50% 锁定最高有效敏捷门客（高于 1/2=50% 基准加上随机命中部分）
    visible_only = [visible_fast, slow_guest]
    hits = 0
    for seed in range(400):
        selection = select_attack_targets(
            actor,
            [actor],
            visible_only,
            random.Random(seed),
            lambda _actor, _rng: [NINGFENG_SKILL],
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        )
        assert selection is not None
        if selection.engaged_targets[0] is visible_fast:
            hits += 1
    # 50% 强制锁高敏 + 50% 随机(50%命中) ≈ 75%
    assert 260 <= hits <= 340


def test_yaml_validator_accepts_skill_and_rejects_bad_agility_suppression():
    data = yaml.safe_load(Path("data/guest_skills.yaml").read_text(encoding="utf-8"))
    by_key = {entry["key"]: entry for entry in data["skills"]}
    assert "ningfeng_zhiying" in by_key
    skill = by_key["ningfeng_zhiying"]

    result = ValidationResult()
    _validate_passive_config(
        skill["passive_config"],
        result=result,
        file="data/guest_skills.yaml",
        path="skills[ningfeng_zhiying].passive_config",
        kind=skill["kind"],
    )
    assert result.errors == []

    bad = ValidationResult()
    _validate_passive_config(
        {
            "active": {"target_priority": "highest_agility", "target_priority_chance": 1.5},
            "agility_suppression": {"enemy_agility_cap": -10, "max_bonus": 3.0, "slow_duration": 0},
        },
        result=bad,
        file="data/guest_skills.yaml",
        path="bad",
        kind="active",
    )
    assert len(bad.errors) == 4


@pytest.mark.django_db
def test_auction_and_arena_reward_channels_for_ningfeng_zhiying(django_user_model):
    reload_auction_config()
    auction_cfg = get_auction_config()
    by_key = {item.item_key: item for item in auction_cfg.items if item.enabled}
    assert "book_ningfeng_zhiying" in by_key
    entry = by_key["book_ningfeng_zhiying"]
    assert entry.pool == "daily_bundle"
    assert entry.starting_price == 8
    assert entry.quantity_per_slot == 4

    reward = get_arena_reward_definition("ningfeng_zhiying_book_exchange")
    assert reward is not None
    assert reward.cost_coins == 10000
    assert reward.items == {"book_ningfeng_zhiying": 1}

    schema_editor = SimpleNamespace(connection=connection)
    migration_0391.apply_ningfeng_zhiying_skill_and_book(apps, schema_editor)
    user = django_user_model.objects.create_user(username="nf_arena_user", password="pw")
    manor = ensure_manor(user)
    manor.arena_coins = 12000
    manor.save(update_fields=["arena_coins"])
    result = exchange_arena_reward(manor, "ningfeng_zhiying_book_exchange", quantity=1)
    manor.refresh_from_db()
    assert result.total_cost == 10000
    assert result.granted_items == {"book_ningfeng_zhiying": 1}
    assert manor.arena_coins == 2000
    assert InventoryItem.objects.get(manor=manor, template__key="book_ningfeng_zhiying").quantity == 1


@pytest.mark.django_db
def test_migration_0391_idempotent_and_safe_revert(django_user_model):
    schema_editor = SimpleNamespace(connection=connection)
    migration_0391.apply_ningfeng_zhiying_skill_and_book(apps, schema_editor)
    migration_0391.apply_ningfeng_zhiying_skill_and_book(apps, schema_editor)

    skill = Skill.objects.get(key="ningfeng_zhiying")
    book = ItemTemplate.objects.get(key="book_ningfeng_zhiying")
    assert skill.kind == "active"
    assert skill.required_level == 48
    assert skill.required_intellect == 200
    assert skill.required_defense == 65
    assert book.tradeable is True
    assert book.price == 550000
    assert book.storage_space == 100
    assert book.effect_payload == {"skill_key": "ningfeng_zhiying", "skill_name": "凝锋滞影"}

    # 有玩家持有/学习时，回滚不应删除被引用的记录
    user = django_user_model.objects.create_user(username="nf_user", password="pw")
    manor = ensure_manor(user)
    tpl = GuestTemplate.objects.create(
        key="nf_tpl",
        name="测试门客",
        rarity="purple",
        archetype=GuestArchetype.CIVIL,
        base_attack=10,
        base_defense=10,
        base_hp=100,
        base_intellect=100,
        base_agility=50,
    )
    guest = Guest.objects.create(manor=manor, template=tpl, custom_name="测试员")
    GuestSkill.objects.create(guest=guest, skill=skill, source=GuestSkill.Source.BOOK)
    InventoryItem.objects.create(manor=manor, template=book, quantity=1)

    migration_0391.revert_ningfeng_zhiying_skill_and_book(apps, schema_editor)
    assert Skill.objects.filter(key="ningfeng_zhiying").exists()
    assert ItemTemplate.objects.filter(key="book_ningfeng_zhiying").exists()

    # 清除引用后回滚应彻底删除
    GuestSkill.objects.filter(skill=skill).delete()
    InventoryItem.objects.filter(template=book).delete()
    migration_0391.revert_ningfeng_zhiying_skill_and_book(apps, schema_editor)
    assert not Skill.objects.filter(key="ningfeng_zhiying").exists()
    assert not ItemTemplate.objects.filter(key="book_ningfeng_zhiying").exists()
