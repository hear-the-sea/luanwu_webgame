"""终极双皇冠副本「昆仑封天坛」、太古六圣机制、昆仑封天宝箱及旧宝箱至宝归位回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import FileSystemStorage
from django.db import connection
from PIL import Image

from battle.combatants_pkg import (
    assign_agility_based_priorities,
    build_guest_combatants,
    build_named_ai_guests,
    build_troop_combatants,
    clear_guest_template_cache,
)
from battle.simulation.battle_flow import simulate_battle
from core.game_data.item_catalog import load_item_templates_payload
from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels
from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.services.inventory.random_source import inventory_random
from gameplay.services.inventory.use import use_inventory_item
from guests.models import GuestTemplate, Skill
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0303 = import_module("gameplay.migrations.0303_kunlun_fengtian_tan_mission")
migration_0306 = import_module("gameplay.migrations.0306_rebalance_kunlun_fengtian_tan")
migration_0308 = import_module("gameplay.migrations.0308_tune_kunlun_endgame_difficulty")
migration_0309 = import_module("gameplay.migrations.0309_tune_kunlun_v13_agility_and_bonus")


def _yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_kunlun_fengtian_tan_yaml_and_migrated_relic_exclusivity():
    missions = {row["key"]: row for row in _yaml("mission_templates.yaml")["missions"]}
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    guests = _yaml("guests/kunlun_fengtian.yaml")["heroes"]["orange"]

    mission = missions["kunlun_fengtian_tan"]
    assert mission["name"] == "昆仑封天坛"
    assert mission["difficulty"] == "advanced"
    assert mission["display_order"] == 1000
    assert mission["available_weekdays"] == []
    assert mission["daily_limit"] == 1
    assert mission["mission_card_daily_limit"] == 0
    assert mission["base_travel_time"] == 1200
    assert mission["battle_type"] == "task1"
    assert [row["key"] for row in mission["enemy_guests"]] == list(migration_0303.GUEST_KEYS)
    assert mission["enemy_troops"] == {"dao_sheng": 5800}
    assert mission["enemy_technology"] == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.24,
    }
    assert mission["drop_table"] == {
        "silver": 300000,
        "mission_chest_v3_kunlun_fengtian_tan": 1,
    }

    chest = items["mission_chest_v3_kunlun_fengtian_tan"]
    assert chest["name"] == "昆仑封天宝箱"
    assert chest["rarity"] == "orange"
    assert chest["tradeable"] is False
    assert chest["storage_space"] == 5

    payload = mission_reward_payload(mission, items)
    assert_fixed_reward(payload, "xisuidan", 1)
    assert_fixed_reward(payload, "chunqiu_coin", 3)
    assert "yijinjing" not in reward_item_keys(payload)
    assert "super_guest_summon_card" not in reward_item_keys(payload)

    assert_random_group_contract(
        payload,
        {"equip_shandianqiulongju": 1, "equip_jinjingbailongju": 1, "equip_jianghuling": 1},
        quantity=1,
    )
    assert_random_group_contract(
        payload,
        {
            "equip_chuanguoyuxi": 2,
            "equip_qilin": 2,
            "equip_qingluan": 2,
            "equip_taixudiguan": 2,
            "equip_wujixingxue": 2,
            "equip_chiyoujia": 1,
        },
        quantity=1,
    )
    assert_random_group_contract(
        payload,
        {
            "dark_sword_force": 1,
            "dark_sword_intellect": 1,
            "dark_sword_defense": 1,
            "dark_sword_agility": 1,
        },
        quantity=1,
    )
    assert_random_group_contract(payload, {"millennium_zhuguo": 1}, quantity=1)
    assert_random_group_contract(payload, {"soul_container": 1}, quantity=1)
    assert_random_group_contract(payload, {"super_guest_disguise_card": 1}, quantity=1)
    assert_random_group_contract(payload, {"book_shenyi_poxu": 1}, quantity=1)

    # 技能书仅投放《神意破虚》秘笈一本，且全仓仅由昆仑封天宝箱产出，系数上调为 24
    skill_books = {key for key in reward_item_keys(payload) if items[key]["effect_type"] == "skill_book"}
    assert skill_books == {"book_shenyi_poxu"}
    book_sources = {
        row["key"]
        for row in items.values()
        if row["key"] != "book_shenyi_poxu" and "book_shenyi_poxu" in repr(row.get("effect_payload", {}))
    }
    assert book_sources == {"mission_chest_v3_kunlun_fengtian_tan"}
    skills_by_key = {row["key"]: row for row in _yaml("guest_skills.yaml")["skills"]}
    assert skills_by_key["shenyi_poxu"]["damage_formula"] == {
        "base": 3500,
        "ally_min": {"stats": ["force", "intellect"], "coefficient": 24},
    }

    # 迁入至宝与三件绝版顶橙在全部活跃 v3 任务宝箱中仅由昆仑封天坛产出（周天星盘下放至天工围城）
    exclusive_relics = (
        "equip_chuanguoyuxi",
        "equip_qilin",
        "equip_qingluan",
        "equip_taixudiguan",
        "equip_wujixingxue",
        "equip_shandianqiulongju",
        "equip_jinjingbailongju",
        "equip_jianghuling",
    )
    for relic_key in exclusive_relics:
        v3_sources = [
            m_key
            for m_key in missions
            if f"mission_chest_v3_{m_key}" in items
            and relic_key in reward_item_keys(mission_reward_payload(missions[m_key], items))
        ]
        assert v3_sources == ["kunlun_fengtian_tan"], (relic_key, v3_sources)

    # 官渡之战由赏善罚恶令补位
    guandu_keys = reward_item_keys(mission_reward_payload(missions["guandu_zhizhan"], items))
    assert "equip_chuanguoyuxi" not in guandu_keys
    assert "equip_shangshanfaeling" in guandu_keys

    # 六圣敌将模板全部非招募、头像文件存在且文案完整，基础敏捷已适配 v13
    assert len(guests) == 6
    expected_agility = {
        "task_kunlun_xuanyuan": 240,
        "task_kunlun_fuxi": 224,
        "task_kunlun_nvwa": 195,
        "task_kunlun_shennong": 162,
        "task_kunlun_lier": 310,
        "task_kunlun_sunwu": 248,
    }
    for hero in guests:
        assert hero["recruitable"] is False
        assert len(hero["flavor"]) >= 100
        assert (DATA / "images" / "guests" / hero["avatar"]).is_file()
        assert hero["custom_stats"]["agility"] == expected_agility[hero["key"]]


@pytest.fixture
def kunlun_content(db, tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0303, "default_storage", storage)
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    needed_rewards = (
        "xisuidan",
        "chunqiu_coin",
        "equip_shandianqiulongju",
        "equip_jinjingbailongju",
        "equip_jianghuling",
        "equip_chuanguoyuxi",
        "equip_qilin",
        "equip_qingluan",
        "equip_taixudiguan",
        "equip_wujixingxue",
        "equip_zhoutianxingpan",
        "equip_chiyoujia",
        "dark_sword_force",
        "dark_sword_intellect",
        "dark_sword_defense",
        "dark_sword_agility",
        "millennium_zhuguo",
        "soul_container",
        "super_guest_disguise_card",
        "book_shenyi_poxu",
    )
    for key in needed_rewards:
        entry = items[key]
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": entry["name"],
                "description": entry.get("description", ""),
                "effect_type": entry["effect_type"],
                "rarity": entry.get("rarity", "orange"),
                "tradeable": bool(entry.get("tradeable", False)),
                "price": int(entry.get("price") or 0),
                "storage_space": int(entry.get("storage_space") or 1),
                "is_usable": bool(entry.get("is_usable", False)),
                "effect_payload": entry.get("effect_payload") or {},
            },
        )
    for old_key, old_relic in (
        ("mission_chest_v3_fengbang_tianmen", "equip_zhoutianxingpan"),
        ("mission_chest_v3_zhuolu_zhongyuan", "equip_qilin"),
        ("mission_chest_v3_guandu_zhizhan", "equip_chuanguoyuxi"),
        ("mission_chest_v3_zhanlong_wuhu_shizhen", "equip_chuanguoyuxi"),
        ("guild_skill_book_box_master", "book_shenyi_poxu"),
    ):
        ItemTemplate.objects.update_or_create(
            key=old_key,
            defaults={
                "name": old_key,
                "effect_type": "loot_box",
                "rarity": "purple",
                "storage_space": 5,
                "is_usable": True,
                "image": f"items/preserved_{old_key}.webp",
                "effect_payload": {
                    "mission_reward_version": 1,
                    "random_item_groups": [
                        {"label": "旧池", "chance": 0.1, "choices": [{"item_key": old_relic, "weight": 1}]}
                    ],
                },
            },
        )
    migration_0303.sync_kunlun_fengtian_tan(apps, SimpleNamespace(connection=connection))
    return storage


@pytest.mark.django_db
def test_0303_migration_is_idempotent_stores_webp_and_syncs_old_chests(kunlun_content):
    unrelated = MissionTemplate.objects.create(key="kunlun_unrelated", name="保留任务", daily_limit=7)
    counts = (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    for _ in range(2):
        migration_0303.sync_kunlun_fengtian_tan(apps, SimpleNamespace(connection=connection))

    assert counts == (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    unrelated.refresh_from_db()
    assert (unrelated.name, unrelated.daily_limit) == ("保留任务", 7)

    chest = ItemTemplate.objects.get(key="mission_chest_v3_kunlun_fengtian_tan")
    assert (chest.category, chest.subcategory) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )
    stored_paths = [str(chest.image)] + [
        str(GuestTemplate.objects.get(key=key).avatar) for key in migration_0303.GUEST_KEYS
    ]
    for stored_path in stored_paths:
        assert stored_path.endswith(".webp")
        with kunlun_content.open(stored_path, "rb") as stream, Image.open(stream) as image:
            assert image.format == "WEBP"
            image.verify()

    for old_key, removed_key in (
        ("mission_chest_v3_fengbang_tianmen", "equip_zhoutianxingpan"),
        ("mission_chest_v3_fengbang_tianmen", "book_shenyi_poxu"),
        ("mission_chest_v3_zhuolu_zhongyuan", "equip_qilin"),
        ("mission_chest_v3_guandu_zhizhan", "equip_chuanguoyuxi"),
        ("mission_chest_v3_zhanlong_wuhu_shizhen", "equip_chuanguoyuxi"),
        ("guild_skill_book_box_master", "book_shenyi_poxu"),
    ):
        obj = ItemTemplate.objects.get(key=old_key)
        assert str(obj.image) == f"items/preserved_{old_key}.webp"
        assert removed_key not in repr(obj.effect_payload)

    shenyi = Skill.objects.get(key="shenyi_poxu")
    assert shenyi.damage_formula == {"base": 3500, "ally_min": {"stats": ["force", "intellect"], "coefficient": 24}}


@pytest.mark.django_db
def test_kunlun_chest_real_use_grants_guaranteed_and_rare_rewards(kunlun_content, manor_with_user, monkeypatch):
    manor, _ = manor_with_user
    box = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_kunlun_fengtian_tan"),
        quantity=1,
    )
    # 7 个概率组全部命中
    monkeypatch.setattr(inventory_random, "random", lambda: 0.001)
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)

    use_inventory_item(box, manor)
    assert not InventoryItem.objects.filter(pk=box.pk).exists()
    assert InventoryItem.objects.get(manor=manor, template__key="xisuidan").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="chunqiu_coin").quantity == 3
    assert InventoryItem.objects.get(manor=manor, template__key="millennium_zhuguo").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="soul_container").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="super_guest_disguise_card").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="book_shenyi_poxu").quantity == 1
    assert not InventoryItem.objects.filter(manor=manor, template__key="super_guest_summon_card").exists()


@pytest.mark.django_db
def test_kunlun_six_sages_mechanics_fire_in_real_battle(kunlun_content):
    clear_guest_template_cache()
    mission = MissionTemplate.objects.get(key="kunlun_fengtian_tan")
    tech = mission.enemy_technology
    enemies = build_named_ai_guests(mission.enemy_guests, level=tech["guest_level"], rng=Random(17))
    boss_units = build_guest_combatants(
        enemies, "defender", limit=len(enemies), stat_bonuses=get_guest_stat_bonuses(tech)
    )
    assert [unit.template_key for unit in boss_units] == list(migration_0303.GUEST_KEYS)
    troop_defenders = build_troop_combatants(
        mission.enemy_troops, "defender", tech_levels=resolve_enemy_tech_levels(tech)
    )
    assert sum(unit.initial_troop_strength for unit in troop_defenders) == 5800

    # 将轩辕与女娲压至低血线以验证龙脉护体狂暴与五色补天回血，同时验证先天八卦反震与兵法十三篇
    xuanyuan = next(u for u in boss_units if u.template_key == "task_kunlun_xuanyuan")
    nvwa = next(u for u in boss_units if u.template_key == "task_kunlun_nvwa")
    xuanyuan.hp = int(xuanyuan.max_hp * 0.34)
    nvwa.hp = int(nvwa.max_hp * 0.34)
    xuanyuan.agility = 9999

    attackers = build_guest_combatants(
        build_named_ai_guests([{"key": "task_kunlun_shennong"}] * 4, level=100, rng=Random(29)),
        "attacker",
        limit=4,
    )
    for idx, unit in enumerate(attackers):
        unit.name = f"演武主力{idx}"
        unit.hp = 500000
        unit.max_hp = 500000
        unit.attack = 300
        unit.skills = []
    assign_agility_based_priorities(attackers, boss_units + troop_defenders)
    result = simulate_battle(
        attackers, boss_units + troop_defenders, Random(11), seed=11, travel_seconds=0, config={}, max_rounds=6
    )
    assert result.rounds
    all_events = [event for round_row in result.rounds for event in round_row.get("events", [])]
    passive_effects = {event.get("effect") for event in all_events if event.get("type") == "passive"}
    assert {"先天八卦阵", "兵法十三篇", "五色补天", "龙脉护体"} <= passive_effects
    sword_skill = next(s for s in xuanyuan.skills if s["key"] == "kunlun_xuanyuan_sword")
    assert sword_skill["targets"] == 4


@pytest.mark.django_db
def test_0306_rebalance_migration_updates_existing_rows_idempotently(kunlun_content):
    mission = MissionTemplate.objects.get(key="kunlun_fengtian_tan")
    shennong = GuestTemplate.objects.get(key="task_kunlun_shennong")
    sunwu_skill = Skill.objects.get(key="kunlun_sunwu_art_of_war")
    original_avatar = str(shennong.avatar)

    # 模拟旧版 0303 线上数据，验证 0306 能正确下调并保持幂等、不破坏头像与掉落
    mission.enemy_troops = {"dao_sheng": 1350, "qiang_wang": 1350}
    mission.enemy_technology = {"level": 10, "guest_level": 100, "guest_bonus": 0.95, "levels": {"wolf_force": 10}}
    mission.save(update_fields=["enemy_troops", "enemy_technology"])
    shennong.base_hp = 299000
    shennong.save(update_fields=["base_hp"])
    sunwu_skill.passive_config = {"triggers": []}
    sunwu_skill.save(update_fields=["passive_config"])

    for _ in range(2):
        migration_0306.rebalance_kunlun_fengtian_tan(apps, SimpleNamespace(connection=connection))

    mission.refresh_from_db()
    shennong.refresh_from_db()
    sunwu_skill.refresh_from_db()
    assert sum(mission.enemy_troops.values()) == 5800
    assert mission.enemy_technology == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.24,
    }
    assert "五千八百天兵精锐" in mission.description
    assert mission.drop_table == {"silver": 300000, "mission_chest_v3_kunlun_fengtian_tan": 1}
    assert shennong.base_hp == 80000
    assert str(shennong.avatar) == original_avatar
    assert "12%" in sunwu_skill.description


@pytest.mark.django_db
def test_0308_tune_kunlun_endgame_difficulty_is_idempotent(kunlun_content):
    mission = MissionTemplate.objects.get(key="kunlun_fengtian_tan")
    shennong = GuestTemplate.objects.get(key="task_kunlun_shennong")
    sunwu = GuestTemplate.objects.get(key="task_kunlun_sunwu")
    original_avatar = str(shennong.avatar)
    original_attack = shennong.base_attack

    # 模拟线上已执行 0306 的数据，验证 0308 能幂等回调至 A3.5 严苛毕业档且不破坏头像、四维与掉落
    mission.enemy_troops = {"dao_sheng": 780, "qiang_wang": 780}
    mission.enemy_technology = {"level": 10, "guest_level": 100, "guest_bonus": 0.58}
    mission.description = "旧文案：四千六百天兵精锐"
    mission.save(update_fields=["enemy_troops", "enemy_technology", "description"])
    shennong.base_hp = 126000
    shennong.save(update_fields=["base_hp"])
    sunwu.base_hp = 108000
    sunwu.save(update_fields=["base_hp"])

    for _ in range(2):
        migration_0308.tune_kunlun_endgame_difficulty(apps, SimpleNamespace(connection=connection))

    mission.refresh_from_db()
    shennong.refresh_from_db()
    sunwu.refresh_from_db()
    assert sum(mission.enemy_troops.values()) == 5800
    assert mission.enemy_technology == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.24,
    }
    assert "五千八百天兵精锐" in mission.description
    assert "五千八百天兵精锐" in sunwu.flavor
    assert mission.drop_table == {"silver": 300000, "mission_chest_v3_kunlun_fengtian_tan": 1}
    assert shennong.base_hp == 80000
    assert sunwu.base_hp == 69000
    assert shennong.base_attack == original_attack
    assert str(shennong.avatar) == original_avatar


@pytest.mark.django_db
def test_0309_tune_kunlun_v13_agility_and_bonus_is_idempotent(kunlun_content):
    mission = MissionTemplate.objects.get(key="kunlun_fengtian_tan")
    lier = GuestTemplate.objects.get(key="task_kunlun_lier")
    sunwu = GuestTemplate.objects.get(key="task_kunlun_sunwu")
    xuanyuan = GuestTemplate.objects.get(key="task_kunlun_xuanyuan")
    fuxi = GuestTemplate.objects.get(key="task_kunlun_fuxi")
    nvwa = GuestTemplate.objects.get(key="task_kunlun_nvwa")
    shennong = GuestTemplate.objects.get(key="task_kunlun_shennong")
    original_avatar = str(lier.avatar)
    original_lier_hp = lier.base_hp
    original_xuanyuan_attack = xuanyuan.base_attack

    # 模拟线上已执行 0308 的旧数值，验证 0309 幂等回调至方案 A 且不破坏血量、头像、天兵与掉落
    mission.enemy_technology = {
        "level": 10,
        "levels": {
            "wolf_force": 5,
            "wolf_defense": 5,
            "wolf_hp": 5,
            "wolf_agility": 5,
            "wolf_berserk": 2,
        },
        "guest_level": 100,
        "guest_bonus": 0.70,
    }
    mission.save(update_fields=["enemy_technology"])
    old_agilities = {
        lier: 405,
        sunwu: 333,
        xuanyuan: 324,
        fuxi: 305,
        nvwa: 269,
        shennong: 228,
    }
    for obj, old_agi in old_agilities.items():
        obj.base_agility = old_agi
        obj.save(update_fields=["base_agility"])

    for _ in range(2):
        migration_0309.tune_kunlun_v13_agility_and_bonus(apps, SimpleNamespace(connection=connection))

    mission.refresh_from_db()
    for obj in old_agilities:
        obj.refresh_from_db()

    assert sum(mission.enemy_troops.values()) == 5800
    assert mission.enemy_technology == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.24,
    }
    assert mission.drop_table == {"silver": 300000, "mission_chest_v3_kunlun_fengtian_tan": 1}
    assert lier.base_agility == 310
    assert sunwu.base_agility == 248
    assert xuanyuan.base_agility == 240
    assert fuxi.base_agility == 224
    assert nvwa.base_agility == 195
    assert shennong.base_agility == 162
    assert (
        lier.base_agility
        > sunwu.base_agility
        > xuanyuan.base_agility
        > fuxi.base_agility
        > nvwa.base_agility
        > shennong.base_agility
    )
    assert lier.base_hp == original_lier_hp
    assert xuanyuan.base_attack == original_xuanyuan_attack
    assert str(lier.avatar) == original_avatar
