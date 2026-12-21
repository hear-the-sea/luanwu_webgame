from importlib import import_module
from pathlib import Path

import yaml
from PIL import Image

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.item_categories import resolve_item_taxonomy

ROOT = Path(__file__).resolve().parents[1]
rules = import_module("gameplay.migrations.0202_custom_guest_items_and_templates")
base_rules = import_module("gameplay.migrations.0203_custom_guest_orange_civil_base")
copy_rules = import_module("gameplay.migrations.0242_player_facing_mission_item_copy")
dark_sword_rules = import_module("gameplay.migrations.0293_custom_guest_dark_swords")
polish_376 = import_module("gameplay.migrations.0376_polish_item_descriptions")
POST_0376_DESCRIPTION_UPDATES = {
    "millennium_zhuguo": "悬崖绝壁间千年方熟的赤红灵果，服下可将专属门客的四维成长倾向重归均衡，且完好保留现有稀有度与强化成果。",
}


def test_custom_guest_catalog_matches_migration_and_generated_images():
    items = {row["key"]: row for row in load_item_templates_payload((ROOT / "data/item_templates.yaml"))["items"]}
    for key, defaults in rules.ITEM_DEFAULTS.items():
        merged = {
            "key": key,
            **defaults,
            "effect_type": "tool",
            "image": f"{key}.png",
            "price": 0,
            "storage_space": 1,
            "is_usable": key == "custom_guest_card",
            **copy_rules.ITEM_UPDATES.get(key, {}),
        }
        if key in polish_376.ITEM_DESCRIPTION_UPDATES:
            merged["description"] = polish_376.ITEM_DESCRIPTION_UPDATES[key][1]
        if key in POST_0376_DESCRIPTION_UPDATES:
            merged["description"] = POST_0376_DESCRIPTION_UPDATES[key]
        category, subcategory = resolve_item_taxonomy(
            key=key,
            effect_type=merged["effect_type"],
            effect_payload=merged.get("effect_payload"),
        )
        expected = {**merged, "category": category, "subcategory": subcategory}
        assert items[key] == expected
        with Image.open(ROOT / "data/images/items" / expected["image"]) as image:
            image.verify()
    approved_sources_by_material = {
        "yijinjing": {
            "mission_chest_v3_baimenlou_mingyun_jueze",
            "mission_chest_v3_fengbang_tianmen",
            "mission_chest_v3_huashan_lunjian_advanced",
            "mission_chest_v3_tiangong_weicheng",
            "mission_chest_v3_xisui_yougu",
            "mission_chest_v3_yaolu_hujing",
            "mission_chest_v3_yijin_mijing",
            "mission_chest_v3_zhanlong_changban_duanqiao",
            "mission_chest_v3_zhanlong_changban_tuwei",
            "mission_chest_v3_zhanlong_wuhu_shizhen",
            "mission_chest_v3_zhuolu_zhongyuan",
        },
        "millennium_zhuguo": {
            "mission_chest_v3_yaolu_hujing",
            "mission_chest_v3_xisui_yougu",
            "mission_chest_v3_yijin_mijing",
            "mission_chest_v3_kunlun_fengtian_tan",
        },
    }
    for material, approved_sources in approved_sources_by_material.items():
        sources = {
            item["key"]
            for item in items.values()
            if item["key"] not in rules.ITEM_DEFAULTS and material in repr(item.get("effect_payload", {}))
        }
        assert sources == approved_sources


def test_custom_guest_template_catalog_matches_migration_and_standard_hp():
    heroes = yaml.safe_load((ROOT / "data/guests/custom.yaml").read_text())["heroes"]
    for rarity, entries in heroes.items():
        assert len(entries) == 1
        row = entries[0]
        defaults = {
            **rules.TEMPLATE_DEFAULTS[row["key"]],
            **{field: base_rules.BASE_STATS[stat] for stat, field in base_rules.TEMPLATE_FIELDS.items()},
        }
        assert not row["recruitable"]
        assert defaults["rarity"] == rarity
        assert row["attribute_weights"] == defaults["attribute_weights"]
        assert row["growth_range"] == defaults["growth_range"]
        mapping = {
            "force": "base_attack",
            "intellect": "base_intellect",
            "defense": "base_defense",
            "agility": "base_agility",
            "luck": "base_luck",
            "base_hp": "base_hp",
        }
        for key, field in mapping.items():
            assert row["custom_stats"][key] == defaults[field]
        assert defaults["base_hp"] == {"green": 400, "blue": 600, "purple": 800, "orange": 1000}[rarity]


def test_dark_sword_devour_items_match_migration():
    items = {row["key"]: row for row in load_item_templates_payload((ROOT / "data/item_templates.yaml"))["items"]}
    assert set(dark_sword_rules.ITEM_DEFAULTS) == {
        "dark_sword_force",
        "dark_sword_intellect",
        "dark_sword_defense",
        "dark_sword_agility",
    }
    for key, defaults in dark_sword_rules.ITEM_DEFAULTS.items():
        merged = {
            "key": key,
            **defaults,
            "effect_type": "tool",
            "image": f"{key}.png",
            "price": 0,
            "storage_space": 1,
            "is_usable": False,
        }
        if key in polish_376.ITEM_DESCRIPTION_UPDATES:
            merged["description"] = polish_376.ITEM_DESCRIPTION_UPDATES[key][1]
        category, subcategory = resolve_item_taxonomy(
            key=key,
            effect_type=merged["effect_type"],
            effect_payload=merged.get("effect_payload"),
        )
        expected = {**merged, "category": category, "subcategory": subcategory}
        assert items[key] == expected
