"""九峰匪患蓝色器械「机关牛」与「机关牛图纸」配置、掉落、锻造与 0370 数据迁移回归测试。"""

from __future__ import annotations

from fractions import Fraction
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection, transaction

from core.game_data.equipment_value import item_power
from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services import luanwu_shop
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings import forge_blueprints
from gameplay.services.inventory.core import add_items_to_inventory_locked
from gameplay.services.manor.core import ensure_manor
from guests.models import GearSlot, GearTemplate
from tests.mission_reward_content_helpers import assert_random_group_contract, mission_reward_payload, reward_item_keys

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


def test_jiguanniu_equipment_blueprint_recipe_chest_and_guild_boxes_contracts() -> None:
    items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")
    recipes = {
        row["blueprint_key"]: row
        for row in yaml.safe_load((DATA_DIR / "forge_blueprints.yaml").read_text(encoding="utf-8"))["recipes"]
    }
    missions = {
        row["key"]: row
        for row in yaml.safe_load((DATA_DIR / "mission_templates.yaml").read_text(encoding="utf-8"))["missions"]
    }

    equip = items["equip_jiguanniu"]
    assert equip["name"] == "机关牛"
    assert equip["effect_type"] == "equip_device"
    assert equip["category"] == "equipment"
    assert equip["subcategory"] == "equip_device"
    assert equip["rarity"] == "blue"
    assert equip["tradeable"] is True
    assert equip["price"] == 6000
    assert equip["storage_space"] == 100
    assert equip["image"] == "equip_jiguanniu.png"
    assert equip["effect_payload"] == {
        "hp": 360,
        "defense": 11,
        "force": 16,
        "troop_stat_bonus": {"dao": {"attack_pct": 0.005, "defense_pct": 0.025, "hp_pct": 0.005}},
        "required_level": 35,
    }
    score = item_power(equip["effect_payload"], archetype="neutral", stage=None)
    assert 1100.0 <= score <= 1550.0

    bp = items["blueprint_jiguanniu"]
    assert bp["name"] == "机关牛图纸"
    assert bp["effect_type"] == "tool"
    assert bp["category"] == "blueprint_fragment"
    assert bp["subcategory"] == "forge_blueprint"
    assert bp["rarity"] == "blue"
    assert bp["tradeable"] is True
    assert bp["price"] == 2000
    assert bp["storage_space"] == 75
    assert bp["is_usable"] is False
    assert bp["image"] == "blueprint_jiguanniu.png"

    assert (DATA_DIR / "images" / "items" / equip["image"]).is_file()
    assert (DATA_DIR / "images" / "items" / bp["image"]).is_file()

    recipe = recipes["blueprint_jiguanniu"]
    assert recipe["result_item_key"] == "equip_jiguanniu"
    assert recipe["required_forging"] == 8
    assert recipe["quantity_out"] == 1
    assert recipe["costs"]["experience_pineapple"] == 30
    assert recipe["costs"]["earth_stone"] == 2
    assert "gaolu" not in recipe["costs"]

    jiufeng_payload = mission_reward_payload(missions["jiufeng_feihuan"])
    assert_random_group_contract(jiufeng_payload, {"blueprint_jiguanniu": 1}, quantity=1)
    groups_by_label = {group.get("label"): group for group in jiufeng_payload["random_item_groups"]}
    assert groups_by_label["机关牛图纸"]["chance"] == 0.3
    assert groups_by_label["九峰靴驹"]["chance"] == 0.77

    expected_guild_boxes = [
        ("guild_mechanism_blueprint_box_1", {"green": Fraction(1)}, False),
        ("guild_mechanism_blueprint_box_2", {"green": Fraction(9, 10), "blue": Fraction(1, 10)}, True),
        ("guild_mechanism_blueprint_box_3", {"blue": Fraction(9, 10), "purple": Fraction(1, 10)}, True),
        ("guild_mechanism_blueprint_box_4", {"purple": Fraction(1)}, False),
        ("guild_mechanism_blueprint_box_5", {"purple": Fraction(9, 10), "orange": Fraction(1, 10)}, False),
    ]
    for box_key, expected_odds, should_contain in expected_guild_boxes:
        choices = items[box_key]["effect_payload"]["random_item_groups"][0]["choices"]
        total_weight = sum(choice["weight"] for choice in choices)
        by_rarity: dict[str, int] = {}
        for choice in choices:
            rarity = items[choice["item_key"]]["rarity"]
            by_rarity[rarity] = by_rarity.get(rarity, 0) + choice["weight"]
        assert {r: Fraction(w, total_weight) for r, w in by_rarity.items()} == expected_odds, box_key
        choice_keys = {choice["item_key"] for choice in choices}
        assert ("blueprint_jiguanniu" in choice_keys) is should_contain, box_key


@pytest.mark.django_db
def test_migration_0370_syncs_jiguanniu_items_gear_chests_and_forge_idempotently(
    django_user_model, monkeypatch
) -> None:
    migration = import_module("gameplay.migrations.0370_jiufeng_jiguanniu_device_and_blueprint")

    ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_jiufeng_feihuan",
        defaults={
            "name": "九峰匪患宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "rarity": "blue",
            "is_usable": True,
            "image": "items/keep_jiufeng_chest.webp",
            "effect_payload": {"mission_reward_version": 1, "item_rewards": [], "random_item_groups": []},
        },
    )
    for box_key, rarity in (
        ("guild_mechanism_blueprint_box_2", "green"),
        ("guild_mechanism_blueprint_box_3", "blue"),
    ):
        ItemTemplate.objects.update_or_create(
            key=box_key,
            defaults={
                "name": box_key,
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "rarity": rarity,
                "is_usable": True,
                "image": f"items/keep_{box_key}.webp",
                "effect_payload": {"random_item_groups": [{"chance": 1, "choices": []}]},
            },
        )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.apply_jiufeng_jiguanniu_device_and_blueprint(apps, schema)

    equip_tpl = ItemTemplate.objects.get(key="equip_jiguanniu")
    assert equip_tpl.name == "机关牛"
    assert equip_tpl.rarity == "blue"
    assert equip_tpl.effect_type == "equip_device"
    assert equip_tpl.price == 6000
    assert equip_tpl.storage_space == 100
    assert equip_tpl.image.name.startswith("items/")
    assert equip_tpl.effect_payload == {
        **migration.EQUIPMENT_PAYLOADS["equip_jiguanniu"],
        "troop_stat_bonus": {"dao": {"attack_pct": 0.005, "defense_pct": 0.025, "hp_pct": 0.005}},
    }

    bp_tpl = ItemTemplate.objects.get(key="blueprint_jiguanniu")
    assert bp_tpl.name == "机关牛图纸"
    assert bp_tpl.rarity == "blue"
    assert bp_tpl.price == 2000
    assert bp_tpl.storage_space == 75
    assert bp_tpl.image.name.startswith("items/")

    gear_tpl = GearTemplate.objects.get(key="equip_jiguanniu")
    assert gear_tpl.slot == GearSlot.DEVICE
    assert gear_tpl.rarity == "blue"
    assert gear_tpl.required_level == 35
    assert gear_tpl.extra_stats == {"hp": 360, "defense": 11, "force": 16}

    jiufeng_chest = ItemTemplate.objects.get(key="mission_chest_v3_jiufeng_feihuan")
    assert jiufeng_chest.image.name == "items/keep_jiufeng_chest.webp"
    assert "blueprint_jiguanniu" in reward_item_keys(jiufeng_chest.effect_payload)

    for box_key in ("guild_mechanism_blueprint_box_2", "guild_mechanism_blueprint_box_3"):
        box_obj = ItemTemplate.objects.get(key=box_key)
        assert box_obj.image.name == f"items/keep_{box_key}.webp"
        assert "blueprint_jiguanniu" in reward_item_keys(box_obj.effect_payload)

    # 验证动态乱舞商城池与铁匠铺蓝图合成闭环（补齐其余 37 张历史图纸与装备模板，不覆盖 0370 产出的机关牛记录）
    catalog_items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")
    forge_config = forge_service.load_forge_blueprint_config()
    for recipe_entry in forge_config["recipes"]:
        for tpl_key in (recipe_entry["blueprint_key"], recipe_entry["result_item_key"]):
            if tpl_key in {"equip_jiguanniu", "blueprint_jiguanniu"}:
                continue
            entry = catalog_items[tpl_key]
            ItemTemplate.objects.get_or_create(
                key=tpl_key,
                defaults={
                    "name": entry["name"],
                    "effect_type": entry["effect_type"],
                    "rarity": entry["rarity"],
                    "tradeable": bool(entry.get("tradeable", True)),
                },
            )
    assert "blueprint_jiguanniu" in luanwu_shop._get_device_blueprint_buckets().get("blue", [])

    user = django_user_model.objects.create_user(username="jiguanniu_forge_tester")
    manor = ensure_manor(user)
    recipe_index = forge_blueprints.build_blueprint_recipe_index(forge_config)
    recipe = recipe_index["blueprint_jiguanniu"]
    for item_key in recipe["costs"]:
        ItemTemplate.objects.get_or_create(
            key=item_key,
            defaults={"name": item_key, "effect_type": ItemTemplate.EffectType.RESOURCE, "rarity": "blue"},
        )
    monkeypatch.setattr(forge_blueprints.technology_service, "get_player_technology_level", lambda *_: 8)
    with transaction.atomic():
        add_items_to_inventory_locked(manor, {"blueprint_jiguanniu": 1, **recipe["costs"]})

    forge_blueprints.synthesize_equipment_with_blueprint(manor, "blueprint_jiguanniu", 1, recipe_index=recipe_index)
    assert not InventoryItem.objects.filter(manor=manor, template__key="blueprint_jiguanniu", quantity__gt=0).exists()
    assert (
        InventoryItem.objects.filter(
            manor=manor,
            template__effect_type="equip_device",
            quantity__gt=0,
        ).count()
        == 1
    )
