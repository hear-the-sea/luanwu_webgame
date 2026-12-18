"""通用紫色被动技能「以逸待劳」（速度差压制）与技能书《以逸待劳》秘术全覆盖测试。"""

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
from battle.modifier_evaluation import adjust_arena_coop_damage
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.simulation.battle_flow import simulate_battle
from battle.simulation.damage_application import apply_damage_results
from battle.simulation.damage_calculation import calculate_attack_damage
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    DIAOCHAN_BIYUE_SKILL_KEY,
    DIAOCHAN_TEMPLATE_KEY,
    GLOBAL_NON_BOSS_INCOMING_DR_FLOOR,
    YIYI_DAILAO_SKILL_KEY,
    get_effective_agility,
    get_yiyi_dailao_damage_multiplier,
)
from core.exceptions import GuestNotRequirementError
from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators import validate_all_configs, validate_guest_skills
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill, learn_guest_skill

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0384 = import_module("gameplay.migrations.0384_yiyi_dailao_passive_skill_and_book")


def _skill_payload(skill_key: str) -> dict:
    skills = {
        row["key"]: row for row in yaml.safe_load((DATA / "guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
    }
    return dict(skills[skill_key])


def _make_combatant(
    *,
    name: str,
    side: str,
    agility: int = 200,
    attack: int = 500,
    defense: int = 200,
    hp: int = 20000,
    max_hp: int = 20000,
    kind: str = "guest",
    is_boss: bool = False,
    troop_strength: int = 0,
    unit_attack: float = 0,
    unit_defense: float = 0,
    unit_hp: int = 0,
    skills: list[dict] | None = None,
    template_key: str = "dummy",
    current_round: int = 1,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        rarity="purple",
        priority=0,
        kind=kind,
        is_boss=is_boss,
        troop_strength=troop_strength,
        initial_troop_strength=troop_strength,
        unit_attack=unit_attack,
        unit_defense=unit_defense,
        unit_hp=unit_hp,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=max_hp,
        initial_hp=max_hp,
        agility=agility,
        luck=100,
        force_attr=attack,
        intellect_attr=300,
        defense_attr=defense,
        skills=list(skills or []),
        template_key=template_key,
        current_round=current_round,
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


def test_yiyi_dailao_yaml_and_item_book_contract():
    assert validate_all_configs(DATA).errors == []

    skill = _skill_payload(YIYI_DAILAO_SKILL_KEY)
    assert (skill["name"], skill["rarity"], skill["kind"]) == ("以逸待劳", "purple", "passive")
    assert skill["required_level"] == 50
    assert skill["required_defense"] == 220
    assert skill["passive_config"]["speed_suppression"] == {"scale": 0.55, "max_reduction": 0.36}
    assert is_unforgettable_skill(YIYI_DAILAO_SKILL_KEY) is False

    items = {row["key"]: row for row in load_item_templates_payload(DATA / "item_templates.yaml")["items"]}
    book = items["book_yiyi_dailao"]
    assert book["name"] == "《以逸待劳》秘术"
    assert book["effect_type"] == "skill_book"
    assert book["rarity"] == "purple"
    assert book["price"] == 680000
    assert book["tradeable"] is True
    assert book["effect_payload"] == {"skill_key": YIYI_DAILAO_SKILL_KEY, "skill_name": "以逸待劳"}

    box_keys = {c["item_key"] for c in items["passive_skill_book_box"]["effect_payload"]["skill_book_choices"]}
    assert "book_yiyi_dailao" in box_keys

    # YAML 校验器拒绝非法 speed_suppression 参数
    bad_payload = {
        "skills": [
            {
                "key": "bad_speed_skill",
                "name": "非法速压",
                "rarity": "purple",
                "kind": "passive",
                "passive_config": {
                    "triggers": [],
                    "speed_suppression": {"scale": -0.1, "max_reduction": 1.5, "foo": 1},
                },
            }
        ]
    }
    bad_res = validate_guest_skills(bad_payload)
    assert len(bad_res.errors) == 3


def test_yiyi_dailao_speed_ratio_curve_cap_floor_and_true_damage_exclusion():
    yiyi = _skill_payload(YIYI_DAILAO_SKILL_KEY)
    defender = _make_combatant(name="重坦", side="defender", agility=200, skills=[yiyi])
    plain_defender = _make_combatant(name="无被动重坦", side="defender", agility=200, skills=[])

    # 1. 同速、低速与护院攻击不触发减伤
    for agi in (10, 150, 200):
        slow_enemy = _make_combatant(name="慢敌", side="attacker", agility=agi)
        assert get_yiyi_dailao_damage_multiplier(slow_enemy, defender) == pytest.approx(1.0)
        assert adjust_arena_coop_damage(slow_enemy, defender, 1000.0) == pytest.approx(1000.0)

    # 2. 速度高于自身时精确按 (A - D) / A * 0.55 减伤，最高 36%
    enemy_15x = _make_combatant(name="中快敌", side="attacker", agility=300)  # (300-200)/300 * 0.55 = 18.333%
    assert get_yiyi_dailao_damage_multiplier(enemy_15x, defender) == pytest.approx(1.0 - (100 / 300) * 0.55)
    assert adjust_arena_coop_damage(enemy_15x, defender, 1000.0) == pytest.approx(1000.0 * (1.0 - (100 / 300) * 0.55))

    enemy_2x = _make_combatant(name="高速敌", side="attacker", agility=400)  # (400-200)/400 * 0.55 = 27.5%
    assert get_yiyi_dailao_damage_multiplier(enemy_2x, defender) == pytest.approx(0.725)
    assert adjust_arena_coop_damage(enemy_2x, defender, 1000.0) == pytest.approx(725.0)

    enemy_3x = _make_combatant(name="极速敌", side="attacker", agility=600)  # 36.67% -> 封顶 36%
    assert get_yiyi_dailao_damage_multiplier(enemy_3x, defender) == pytest.approx(0.64)
    assert adjust_arena_coop_damage(enemy_3x, defender, 1000.0) == pytest.approx(640.0)

    # 3. 普攻与主动技能伤害均按速度差减伤，且被动真伤不吃减伤
    burst_skill = {
        "key": "test_high_speed_burst",
        "name": "疾风斩",
        "kind": "active",
        "targets": 1,
        "damage_formula": {"base": 3000, "ally": {"agility": 2.0}, "enemy": {}},
    }
    base_normal = calculate_attack_damage(enemy_2x, plain_defender, [], _FixedRng(), round_priority=0)
    yiyi_normal = calculate_attack_damage(enemy_2x, defender, [], _FixedRng(), round_priority=0)
    assert yiyi_normal.damage == pytest.approx(base_normal.damage * 0.725, abs=1)

    base_burst = calculate_attack_damage(
        enemy_2x, plain_defender, [burst_skill], _FixedRng(), round_priority=0, damage_component="burst"
    )
    yiyi_burst = calculate_attack_damage(
        enemy_2x, defender, [burst_skill], _FixedRng(), round_priority=0, damage_component="burst"
    )
    assert yiyi_burst.damage == pytest.approx(base_burst.damage * 0.725, abs=1)

    enemy_2x.battle_modifiers["true_damage_ratio_sources"] = {"td": {"value": 0.1}}  # 2000 真伤
    yiyi_with_td = calculate_attack_damage(enemy_2x, defender, [], _FixedRng(), round_priority=0)
    assert yiyi_with_td.damage == pytest.approx(yiyi_normal.damage + 2000, abs=1)

    # 4. 与铁壁心法叠加受非 Boss 0.45 全局减伤底线约束（0.70 * 0.64 = 0.448 -> 0.45）
    defender.battle_modifiers["incoming_damage_multiplier"] = 0.70
    assert adjust_arena_coop_damage(enemy_3x, defender, 1000.0) == pytest.approx(
        1000.0 * GLOBAL_NON_BOSS_INCOMING_DR_FLOOR
    )

    # Boss 单位不受非 Boss 底线限制
    boss_def = _make_combatant(name="首领", side="defender", agility=200, is_boss=True, skills=[yiyi])
    boss_def.battle_modifiers["incoming_damage_multiplier"] = 0.70
    assert adjust_arena_coop_damage(enemy_3x, boss_def, 1000.0) == pytest.approx(1000.0 * 0.70 * 0.64)


def test_yiyi_dailao_reacts_to_diaochan_biyue_effective_agility_and_v14_isolation():
    yiyi = _skill_payload(YIYI_DAILAO_SKILL_KEY)
    biyue = _skill_payload(DIAOCHAN_BIYUE_SKILL_KEY)

    # 原始敏捷同为 200：第 1 回合不触发以逸待劳
    diaochan = _make_combatant(
        name="貂蝉",
        side="attacker",
        template_key=DIAOCHAN_TEMPLATE_KEY,
        hp=500,
        max_hp=10000,
        agility=200,
        skills=[biyue],
        current_round=1,
    )
    diaochan_ally = _make_combatant(name="队友", side="attacker", hp=20000, max_hp=20000, current_round=1)
    defender = _make_combatant(name="慢坦", side="defender", agility=200, skills=[yiyi], current_round=1)

    assert get_yiyi_dailao_damage_multiplier(diaochan, defender) == pytest.approx(1.0)

    # 第 1 回合貂蝉触发闭月 -> 第 2 回合有效敏捷翻倍至 400 -> 攻击 200 敏慢坦时实时触发 27.5% 减伤！
    apply_damage_results(
        defender,
        diaochan,
        5000,
        random.Random(1),
        actor_team=[defender],
        target_team=[diaochan, diaochan_ally],
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    prepare_combatants_for_round([diaochan, diaochan_ally], [defender], round_no=2)
    assert get_effective_agility(diaochan) == pytest.approx(400.0)
    assert get_yiyi_dailao_damage_multiplier(diaochan, defender) == pytest.approx(0.725)
    # 闭月下次行动 +20% 增伤与以逸待劳 -27.5% 减伤精确叠加：1000 * 1.2 * 0.725 = 870
    assert adjust_arena_coop_damage(diaochan, defender, 1000.0) == pytest.approx(870.0)

    # v14 历史回放隔离：不触发以逸待劳
    fast_v14 = _make_combatant(name="旧版快敌", side="attacker", agility=600)
    assert get_yiyi_dailao_damage_multiplier(fast_v14, defender, battle_engine_version="14") == pytest.approx(1.0)
    assert adjust_arena_coop_damage(fast_v14, defender, 1000.0, battle_engine_version="14") == pytest.approx(1000.0)

    # 端到端完整战斗模拟正常执行
    sim = simulate_battle(
        [diaochan, diaochan_ally],
        [defender],
        random.Random(5),
        seed=5,
        travel_seconds=0,
        config={"max_rounds": 4},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert sim.rounds


@pytest.mark.django_db
def test_migration_0384_idempotent_skill_book_learning_forgetting_and_rebirth(django_user_model):
    user = django_user_model.objects.create_user(username="yiyi_book_user", password="pass123")
    manor = ensure_manor(user)

    ItemTemplate.objects.update_or_create(
        key="book_comrade_command",
        defaults={
            "name": "《同袍号令》秘术",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "rarity": "purple",
            "image": "items/skill3_ref.webp",
        },
    )
    ItemTemplate.objects.update_or_create(
        key="passive_skill_book_box",
        defaults={
            "name": "被动技能宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "rarity": "purple",
            "effect_payload": {"skill_book_chance": 1, "skill_book_choices": []},
        },
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_0384.apply_yiyi_dailao_skill_and_book(apps, schema_editor)
    migration_0384.apply_yiyi_dailao_skill_and_book(apps, schema_editor)

    skill = Skill.objects.get(key=YIYI_DAILAO_SKILL_KEY)
    assert (skill.name, skill.rarity, skill.kind) == ("以逸待劳", "purple", "passive")
    assert skill.required_level == 50
    assert skill.required_defense == 220

    book_tpl = ItemTemplate.objects.get(key="book_yiyi_dailao")
    assert book_tpl.name == "《以逸待劳》秘术"
    assert book_tpl.image.name == "items/skill3_ref.webp"
    assert book_tpl.effect_payload["skill_key"] == YIYI_DAILAO_SKILL_KEY

    box_tpl = ItemTemplate.objects.get(key="passive_skill_book_box")
    box_keys = {c["item_key"] for c in box_tpl.effect_payload["skill_book_choices"]}
    assert "book_yiyi_dailao" in box_keys

    # 学习门槛校验 + 正常学习 + 可正常遗忘（非不可遗忘）+ 重生清空
    tpl, _ = GuestTemplate.objects.get_or_create(
        key="test_yiyi_guest_tpl",
        defaults={"name": "守阵将", "rarity": GuestRarity.PURPLE, "archetype": "military"},
    )
    low_guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=30,
        force=200,
        intellect=100,
        defense_stat=120,
        agility=100,
        status=GuestStatus.IDLE,
    )
    ready_guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=60,
        force=260,
        intellect=120,
        defense_stat=260,
        agility=110,
        status=GuestStatus.IDLE,
    )
    book_item = InventoryItem.objects.create(
        manor=manor,
        template=book_tpl,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    with pytest.raises(GuestNotRequirementError):
        learn_guest_skill(low_guest, skill, book_item)

    learn_guest_skill(ready_guest, skill, book_item)
    book_item.refresh_from_db()
    assert book_item.quantity == 1
    gs = ready_guest.guest_skills.get(skill=skill)
    forget_guest_skill(ready_guest, gs.pk)
    assert not ready_guest.guest_skills.filter(skill=skill).exists()

    # 再学一次并验证重生卡可清空通用技能
    learn_guest_skill(ready_guest, skill, book_item)
    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_yiyi_rebirth_card",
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
    use_guest_rebirth_card(manor, rebirth_item, ready_guest.pk)
    assert not ready_guest.guest_skills.filter(skill=skill).exists()


@pytest.mark.django_db
def test_migration_0384_falls_back_to_purple_book_webp_when_no_reference_exists():
    ItemTemplate.objects.filter(
        key__in=("book_comrade_command", "book_desperate_beast", "book_bloodthirsty_fury", "book_yiyi_dailao")
    ).delete()
    schema_editor = SimpleNamespace(connection=connection)
    migration_0384.apply_yiyi_dailao_skill_and_book(apps, schema_editor)

    book_tpl = ItemTemplate.objects.get(key="book_yiyi_dailao")
    assert book_tpl.image.name == "items/skill3.webp"


def test_book_yiyi_dailao_in_auction_house_with_generous_supply():
    from trade.services.auction_config import get_auction_config, reload_auction_config, select_round_lineup

    reload_auction_config()
    config = get_auction_config()
    by_key = {item.item_key: item for item in config.items if item.enabled}
    assert "book_yiyi_dailao" in by_key

    cfg = by_key["book_yiyi_dailao"]
    assert cfg.slots == 1
    assert cfg.quantity_per_slot == 6
    assert cfg.bundle_quantity == 1
    assert cfg.starting_price == 6
    assert cfg.min_increment == 1
    assert cfg.tier == "standard"
    assert cfg.slot_label == "兵法秘术"
    assert cfg.pool == "daily_bundle"
    assert cfg.weight == 3

    # 在机关秘术场与群英养成场均为偏好高权重拍品，多轮抽选高概率出现
    enabled_items = [item for item in config.items if item.enabled]
    hit_craft = sum(
        1
        for seed in range(40)
        if any(
            it.item_key == "book_yiyi_dailao"
            for it in select_round_lineup(
                enabled_items, pools=config.pools, themes=config.themes, round_number=2, rng=random.Random(seed)
            )[1]
        )
    )
    hit_hero = sum(
        1
        for seed in range(40)
        if any(
            it.item_key == "book_yiyi_dailao"
            for it in select_round_lineup(
                enabled_items, pools=config.pools, themes=config.themes, round_number=3, rng=random.Random(seed)
            )[1]
        )
    )
    assert hit_craft >= 28
    assert hit_hero >= 32
