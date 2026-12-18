"""高级防守任务「天工围城」、公输班攻城机制、墨守云履与跨任务交换回归测试。"""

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
from core.game_data.equipment_value import item_power
from core.game_data.item_catalog import load_item_templates_payload
from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels
from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.services.inventory.random_source import inventory_random
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from guests.models import GearTemplate, GuestTemplate, Skill
from scripts.analysis.rate_mission_difficulty import build_city_defense_benchmark
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0348 = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")


def _yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_tiangong_weicheng_yaml_equipment_budget_and_cross_mission_swaps():
    missions = {row["key"]: row for row in _yaml("mission_templates.yaml")["missions"]}
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    guests_payload = _yaml("guests/tiangong_weicheng.yaml")["heroes"]
    guests = [hero for rows in guests_payload.values() for hero in rows]

    # 1. 任务本体配置契约：高级防守本、无门槛、混编兵力、含城防提示文案
    mission = missions["tiangong_weicheng"]
    assert mission["name"] == "天工围城"
    assert mission["difficulty"] == "advanced"
    assert mission["is_defense"] is True
    assert mission["guest_only"] is False
    assert mission["available_weekdays"] == []
    assert mission["entry_cost"] == {}
    assert mission["daily_limit"] == 1
    assert mission["mission_card_daily_limit"] == 2
    assert mission["base_travel_time"] == 1800
    assert mission["battle_type"] == "task1"
    assert "城墙" in mission["description"] and "箭塔" in mission["description"]
    assert "公输班" in mission["description"] and "墨守云履" in mission["description"]
    assert [row["key"] for row in mission["enemy_guests"]] == [
        "task_tiangong_gongshuban",
        "task_tiangong_ram_captain",
        "task_tiangong_vanguard",
        "task_tiangong_crossbowman",
        "task_tiangong_crossbowman",
    ]
    assert mission["enemy_troops"] == {
        "dao_sheng": 1850,
        "qiang_wang": 1850,
        "arrow_god": 1650,
        "bloodthirsty_cavalry": 1250,
    }
    assert mission["enemy_technology"] == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.43,
    }
    assert mission["drop_table"] == {
        "silver": 140000,
        "mission_chest_v3_tiangong_weicheng": 1,
    }

    # 2. 四位敌将模板与美术素材完整
    assert len(guests) == 4
    for hero in guests:
        assert hero["recruitable"] is False
        assert len(hero["flavor"]) >= 100
        avatar_path = DATA / "images" / "guests" / hero["avatar"]
        assert avatar_path.is_file()
        with Image.open(avatar_path) as img:
            img.verify()

    # 3. 新装备「墨守云履」严格处于 T1 次毕业定位（紫靴天机履 < 墨守云履 < T0无极行靴），头鞋零运势
    moshou = items["equip_moshouyunlv"]
    assert moshou["effect_type"] == "equip_shoes"
    assert moshou["rarity"] == "orange"
    assert moshou["tradeable"] is True
    assert moshou["storage_space"] == 200
    assert moshou["effect_payload"] == migration_0348.EQUIPMENT_PAYLOADS["equip_moshouyunlv"]
    assert "luck" not in moshou["effect_payload"]
    with Image.open(DATA / "images" / "items" / moshou["image"]) as img:
        img.verify()

    tianjilu_power = item_power(items["equip_tianjilu"]["effect_payload"], archetype="civil", stage="late")
    moshou_power = item_power(moshou["effect_payload"], archetype="civil", stage="late")
    wuji_power = item_power(items["equip_wujixingxue"]["effect_payload"], archetype="civil", stage="late")
    assert tianjilu_power < moshou_power < wuji_power

    # 4. 60片保底碎片「墨守云履残卷」契约
    fragment = items["tiangong_moshou_fragment"]
    assert fragment["tradeable"] is False
    assert fragment["storage_space"] == 1
    assert fragment["is_usable"] is True
    assert fragment["effect_payload"]["action"] == "synthesize_item"
    assert fragment["effect_payload"]["result_item_key"] == "equip_moshouyunlv"
    assert fragment["effect_payload"]["required_items"] == {"tiangong_moshou_fragment": 59}
    with Image.open(DATA / "images" / "items" / fragment["image"]) as img:
        img.verify()

    # 5. 天工围城宝箱与跨任务交换契约（官渡之战保持原样）
    payload = mission_reward_payload(mission, items)
    assert_fixed_reward(payload, "tiangong_moshou_fragment", 1)
    assert_random_group_contract(
        payload,
        {
            "equip_tatianxue": 1,
            "equip_moshouyunlv": 1,
            "equip_longhuangguan": 1,
            "equip_jinsirujia": 1,
            "equip_zhoutianxingpan": 1,
        },
        quantity=1,
    )
    assert_random_group_contract(
        payload,
        {
            "equip_tianjiguan": 1,
            "equip_tianjilu": 1,
            "equip_bawangkui": 1,
            "equip_zhurixue": 1,
        },
        quantity=1,
    )
    assert "equip_longhuangguan" not in reward_item_keys(mission_reward_payload(missions["zhuolu_zhongyuan"], items))
    assert "equip_changshengjian" in reward_item_keys(mission_reward_payload(missions["fengbang_tianmen"], items))
    assert "equip_taiqingyuce" not in reward_item_keys(mission_reward_payload(missions["fengbang_tianmen"], items))
    kunlun_keys = reward_item_keys(mission_reward_payload(missions["kunlun_fengtian_tan"], items))
    assert {"equip_taixudiguan", "equip_wujixingxue"} <= kunlun_keys
    assert "equip_zhoutianxingpan" not in kunlun_keys


@pytest.fixture
def tiangong_content(db, tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0348, "default_storage", storage)
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}

    # 预先种入天工围城宝箱会发放的既有道具与三个待交换旧宝箱（带既有图标路径）
    reward_deps = (
        "buxuedan",
        "tong",
        "xi",
        "tie",
        "experience_watermelon",
        "yijinjing",
        "chunqiu_coin",
        "xisuidan",
        "xuan_tie_essence",
        "fire_stone",
        "water_stone",
        "earth_stone",
        "air_stone",
        "equip_tianjiguan",
        "equip_tianjilu",
        "equip_bawangkui",
        "equip_zhurixue",
        "equip_tatianxue",
        "equip_longhuangguan",
        "equip_jinsirujia",
        "equip_zhoutianxingpan",
        "blueprint_qiongqi",
        "blueprint_baxia",
    )
    for key in reward_deps:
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

    for key in migration_0348.UPDATED_MISSION_CHEST_KEYS:
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": items[key]["name"],
                "description": "旧宝箱描述",
                "effect_type": "loot_box",
                "rarity": items[key]["rarity"],
                "storage_space": 5,
                "is_usable": True,
                "image": f"items/preserved_0348_{key}.webp",
                "effect_payload": {"legacy": True},
            },
        )
    MissionTemplate.objects.update_or_create(
        key="kunlun_fengtian_tan",
        defaults={
            "name": "昆仑封天坛",
            "difficulty": "advanced",
            "description": "旧文案：周天星盘",
        },
    )

    migration_0348.apply_tiangong_weicheng_mission(apps, SimpleNamespace(connection=connection))
    return storage


@pytest.mark.django_db
def test_0348_migration_is_idempotent_stores_webp_and_reverts_cleanly(tiangong_content):
    unrelated = MissionTemplate.objects.create(key="tiangong_unrelated", name="保留任务", daily_limit=5)
    counts = (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GearTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )

    # 二次执行幂等
    migration_0348.apply_tiangong_weicheng_mission(apps, SimpleNamespace(connection=connection))
    assert counts == (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GearTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    unrelated.refresh_from_db()
    assert (unrelated.name, unrelated.daily_limit) == ("保留任务", 5)

    # 新装备 ItemTemplate + GearTemplate 同步完整
    moshou_item = ItemTemplate.objects.get(key="equip_moshouyunlv")
    moshou_gear = GearTemplate.objects.get(key="equip_moshouyunlv")
    assert moshou_gear.slot == "shoes"
    assert moshou_gear.extra_stats["defense"] == 23
    assert moshou_gear.extra_stats["intellect"] == 30
    assert moshou_gear.extra_stats["agility"] == 16
    assert moshou_gear.extra_stats["troop_capacity"] == 16
    assert moshou_gear.extra_stats["hp"] == 240
    assert moshou_item.category == ItemCategoryKey.EQUIPMENT
    assert moshou_item.subcategory == ItemSubcategoryKey.EQUIP_SHOES

    # 新生成的压缩 WebP 图标与头像均可读
    stored_paths = [str(ItemTemplate.objects.get(key=key).image) for key in migration_0348.NEW_ITEM_KEYS] + [
        str(GuestTemplate.objects.get(key=key).avatar) for key in migration_0348.GUEST_KEYS
    ]
    for stored_path in stored_paths:
        assert stored_path.endswith(".webp")
        with tiangong_content.open(stored_path, "rb") as stream, Image.open(stream) as image:
            assert image.format == "WEBP"
            image.verify()

    # 三个交换旧宝箱保留原图标路径并更新配置
    for key in migration_0348.UPDATED_MISSION_CHEST_KEYS:
        obj = ItemTemplate.objects.get(key=key)
        assert str(obj.image) == f"items/preserved_0348_{key}.webp"
    assert "equip_longhuangguan" not in repr(
        ItemTemplate.objects.get(key="mission_chest_v3_zhuolu_zhongyuan").effect_payload
    )
    assert "equip_changshengjian" in repr(
        ItemTemplate.objects.get(key="mission_chest_v3_fengbang_tianmen").effect_payload
    )
    assert "equip_taixudiguan" in repr(
        ItemTemplate.objects.get(key="mission_chest_v3_kunlun_fengtian_tan").effect_payload
    )
    assert "太虚帝冠、无极行靴" in MissionTemplate.objects.get(key="kunlun_fengtian_tan").description

    # 反向迁移完整回滚
    migration_0348.revert_tiangong_weicheng_mission(apps, SimpleNamespace(connection=connection))
    assert not MissionTemplate.objects.filter(key="tiangong_weicheng").exists()
    assert not ItemTemplate.objects.filter(key__in=migration_0348.NEW_ITEM_KEYS).exists()
    assert not GearTemplate.objects.filter(key="equip_moshouyunlv").exists()
    assert not GuestTemplate.objects.filter(key__in=migration_0348.GUEST_KEYS).exists()
    assert not Skill.objects.filter(key__in=migration_0348.SKILL_KEYS).exists()
    assert "equip_longhuangguan" in repr(
        ItemTemplate.objects.get(key="mission_chest_v3_zhuolu_zhongyuan").effect_payload
    )
    assert "equip_taiqingyuce" in repr(ItemTemplate.objects.get(key="mission_chest_v3_fengbang_tianmen").effect_payload)
    assert "equip_zhoutianxingpan" in repr(
        ItemTemplate.objects.get(key="mission_chest_v3_kunlun_fengtian_tan").effect_payload
    )
    assert "周天星盘" in MissionTemplate.objects.get(key="kunlun_fengtian_tan").description


@pytest.mark.django_db
def test_tiangong_chest_open_and_60_piece_fragment_synthesis(tiangong_content, django_user_model, monkeypatch):
    manor = ensure_manor(django_user_model.objects.create_user(username="tiangong_chest_tester"))
    box = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_tiangong_weicheng"),
        quantity=1,
    )
    monkeypatch.setattr(inventory_random, "random", lambda: 0.001)
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)
    result = use_inventory_item(box, manor)
    assert result["rewards"]
    assert InventoryItem.objects.get(manor=manor, template__key="tiangong_moshou_fragment").quantity == 1

    # 凑齐 60 片墨守云履残卷合成成品墨守云履
    frag_item = InventoryItem.objects.get(manor=manor, template__key="tiangong_moshou_fragment")
    frag_item.quantity = 60
    frag_item.save(update_fields=["quantity"])
    synth_result = use_inventory_item(frag_item, manor)
    assert synth_result["result_item_key"] == "equip_moshouyunlv"
    assert synth_result["items"]
    assert not InventoryItem.objects.filter(manor=manor, template__key="tiangong_moshou_fragment").exists()
    moshou_rows = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.key == "equip_moshouyunlv"
        or (row.template.effect_payload or {}).get("equipment_base_key") == "equip_moshouyunlv"
    ]
    assert sum(row.quantity for row in moshou_rows) >= 1


@pytest.mark.django_db
def test_tiangong_defense_battle_wall_tower_and_gongshuban_mechanics(tiangong_content):
    clear_guest_template_cache()
    mission = MissionTemplate.objects.get(key="tiangong_weicheng")
    tech = mission.enemy_technology

    # 攻方：公输班攻城大阵 + 6600 混编精锐
    enemies = build_named_ai_guests(mission.enemy_guests, level=tech["guest_level"], rng=Random(19))
    attackers = build_guest_combatants(
        enemies, "attacker", limit=len(enemies), stat_bonuses=get_guest_stat_bonuses(tech)
    )
    attackers += build_troop_combatants(mission.enemy_troops, "attacker", tech_levels=resolve_enemy_tech_levels(tech))
    gongshuban = next(u for u in attackers if u.template_key == "task_tiangong_gongshuban")
    gongshuban.hp = int(gongshuban.max_hp * 0.34)
    gongshuban.agility = 9999

    # 守方：4 名高血量测试守将 + 满级城墙与箭塔
    defenders = build_guest_combatants(
        build_named_ai_guests([{"key": "task_tiangong_ram_captain"}] * 4, level=100, rng=Random(23)),
        "defender",
        limit=4,
    )
    for idx, unit in enumerate(defenders):
        unit.name = f"墨门守将{idx}"
        unit.hp = 400000
        unit.max_hp = 400000
        unit.attack = 320
        unit.skills = []
    city_defenses = build_city_defense_benchmark(10, side="defender")
    wall = next(u for u in city_defenses if u.template_key == "wall")
    tower = next(u for u in city_defenses if u.template_key == "arrow_tower")
    defenders += city_defenses

    assign_agility_based_priorities(attackers, defenders)
    result = simulate_battle(attackers, defenders, Random(13), seed=13, travel_seconds=0, config={}, max_rounds=6)
    assert result.rounds

    all_events = [event for round_row in result.rounds for event in round_row.get("events", [])]
    # 1. 公输班血线低于35%触发「云梯再变」，将「九变机括」目标从2升至3
    passive_effects = {event.get("effect") for event in all_events if event.get("type") == "passive"}
    assert "云梯再变" in passive_effects
    nine_changes = next(s for s in gongshuban.skills if s["key"] == "tiangong_nine_changes")
    assert nine_changes["targets"] == 3

    # 2. 城墙真实承伤拦截，箭塔先手齐射参与防守战斗
    assert wall.hp < wall.initial_hp
    tower_actions = [event for event in all_events if event.get("actor") == tower.name]
    assert tower_actions
