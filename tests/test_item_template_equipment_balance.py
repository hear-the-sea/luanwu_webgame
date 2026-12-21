from __future__ import annotations

from pathlib import Path

import yaml

from core.config import GUEST
from core.game_data.equipment_value import item_power
from core.game_data.item_catalog import load_item_templates_by_key

ITEM_TEMPLATES_PATH = Path(__file__).resolve().parent.parent / "data" / "item_templates.yaml"
FORGE_EQUIPMENT_PATH = Path(__file__).resolve().parent.parent / "data" / "forge_equipment.yaml"
FORGE_BLUEPRINTS_PATH = Path(__file__).resolve().parent.parent / "data" / "forge_blueprints.yaml"
FORGE_MATERIAL_KEYS = {
    "zitanmu",
    "heiyuanshi",
    "jingangmei",
    "tiemu",
    "shuiqumu",
    "paozi",
    "zaozi",
    "gaolu",
}
ELEMENT_STONE_KEYS = {"air_stone", "earth_stone", "fire_stone", "water_stone"}
MIN_FORGE_MATERIAL_TOTAL = {
    ("green", "device"): 14,
    ("blue", "set"): 13,
    ("blue", "device"): 21,
    ("purple", "set"): 24,
    ("purple", "device"): 38,
    ("orange", "device"): 90,
}
DEVICE_EXP_FRUIT_REQUIREMENTS = {
    "green": ("experience_peach", 20),
    "blue": ("experience_pineapple", 30),
    "purple": ("experience_watermelon", 50),
    "orange": ("experience_watermelon", 60),
}
MAX_RECIPE_COST_KINDS = {
    "green": 10,
    "blue": 11,
    "purple": 13,
    "orange": 16,
}
MIN_ELEMENT_STONE_TOTAL = {"green": 1, "blue": 1, "purple": 2, "orange": 5}
SUPPORTED_EQUIPMENT_STATS = {"hp", "force", "intellect", "defense", "agility", "luck", "troop_capacity"}
RARITY_ORDER = ("black", "green", "blue", "purple", "orange")
# Role-specialized shoes/mounts trade breadth for a core stat; no forced inflation.
# Shoes are the only slot where the canonical value table can show a real
# rarity regression: orange speed shoes spend their budget on agility, whose
# linear value is intentionally low because the vanguard threshold is an
# option, not a per-point stat.  Keep the guard but allow that role trade.
MIN_RARITY_SCORE_RATIO = 0.95
SLOT_MIN_RARITY_SCORE_RATIO = {"shoes": 0.75}
SLOT_CAPACITY = {
    "helmet": 1,
    "armor": 1,
    "shoes": 1,
    "weapon": 1,
    "mount": 1,
    "ornament": 3,
    "device": 3,
}
MAX_DIRECT_TROOP_CAPACITY = 500
# 2026-11-23 收敛运势槽位（主产饰品、副产坐骑/器械、少量武器与护甲，头/鞋清零）后，11 槽最高直接运势为 220。
MAX_DIRECT_LUCK = 220
# 摇光铠甲强化先手属性；当前装备组合最高直接敏捷为285。
MAX_DIRECT_AGILITY = 285
# 按当前 DEFENSE_TO_HP_MULTIPLIER=50 计算，无前缀、无套装的 11 槽最高直接有效生命为 17790。
MAX_DIRECT_EFFECTIVE_HP = 18000
MAX_ORANGE_NON_HP_ATTRIBUTE_SUM = 130
ALL_DEVICE_TROOP_CLASSES = ("dao", "qiang", "jian", "quan", "gong", "scout")
DEVICE_TROOP_BONUS_DESIGN = {
    "equip_taotieding": {
        troop_class: {"attack_pct": 0.005, "defense_pct": 0.01, "hp_pct": 0.005}
        for troop_class in ALL_DEVICE_TROOP_CLASSES
    },
    "equip_xiaoxingjiguanshu": {troop_class: {"hp_pct": 0.005} for troop_class in ALL_DEVICE_TROOP_CLASSES},
    "equip_tongchanjiguan": {troop_class: {"attack_pct": 0.005} for troop_class in ALL_DEVICE_TROOP_CLASSES},
    "equip_jixiemao": {"gong": {"hp_pct": 0.015}},
    "equip_jiguanchuniao": {"gong": {"attack_pct": 0.015}},
    "equip_kuileimuren": {"qiang": {"hp_pct": 0.015, "defense_pct": 0.01}},
    "equip_qingji": {"jian": {"attack_pct": 0.015}},
    "equip_jiguanniu": {"dao": {"attack_pct": 0.005, "defense_pct": 0.025, "hp_pct": 0.005}},
    "equip_jiguanxiong": {"quan": {"attack_pct": 0.015, "hp_pct": 0.01}},
    "equip_muniuliuma": {troop_class: {"hp_pct": 0.01} for troop_class in ALL_DEVICE_TROOP_CLASSES},
    "equip_kuileiren": {"jian": {"attack_pct": 0.015, "defense_pct": 0.01, "hp_pct": 0.012}},
    "equip_xuanwujigui": {"qiang": {"attack_pct": 0.005, "defense_pct": 0.025, "hp_pct": 0.018}},
    "equip_feiyuan": {troop_class: {"attack_pct": 0.015, "hp_pct": 0.005} for troop_class in ALL_DEVICE_TROOP_CLASSES},
    "equip_chixiaojifeng": {"gong": {"attack_pct": 0.04, "hp_pct": 0.005}},
    "equip_mojiajiguanren": {
        troop_class: {"attack_pct": 0.015, "defense_pct": 0.02, "hp_pct": 0.015}
        for troop_class in ALL_DEVICE_TROOP_CLASSES
    },
    "equip_qingtongzhijiaodoushi": {"quan": {"attack_pct": 0.005, "defense_pct": 0.005}},
    "equip_baiyinzhijiaodoushi": {"quan": {"attack_pct": 0.01, "defense_pct": 0.01}},
    "equip_huangjinzhijiaodoushi": {"quan": {"attack_pct": 0.015, "defense_pct": 0.02, "hp_pct": 0.005}},
    "equip_jiguanquan": {"dao": {"attack_pct": 0.008}},
    "equip_mujiaxi": {"qiang": {"hp_pct": 0.005, "defense_pct": 0.015}},
    "equip_zhinanche": {
        troop_class: {"defense_pct": 0.015, "hp_pct": 0.005} for troop_class in ALL_DEVICE_TROOP_CLASSES
    },
    "equip_tiebitanglang": {"jian": {"hp_pct": 0.015}},
    "equip_yazi": {"dao": {"attack_pct": 0.02, "defense_pct": 0.01, "hp_pct": 0.008}},
    "equip_bifang": {"gong": {"attack_pct": 0.02, "hp_pct": 0.01}},
    "equip_qiongqi": {"dao": {"attack_pct": 0.045}},
    "equip_baxia": {"qiang": {"attack_pct": 0.015, "defense_pct": 0.04, "hp_pct": 0.02}},
    "equip_baize": {"jian": {"attack_pct": 0.03, "defense_pct": 0.02, "hp_pct": 0.01}},
    "equip_zhuyan": {"quan": {"attack_pct": 0.01, "defense_pct": 0.04, "hp_pct": 0.02}},
    "equip_ruixue_sleigh": {troop_class: {"defense_pct": 0.01} for troop_class in ALL_DEVICE_TROOP_CLASSES},
}

EQUIPMENT_STORAGE_BY_RARITY = {"black": 50, "green": 75, "blue": 100, "purple": 150, "orange": 200}
MOUNT_STORAGE_BY_RARITY = {"black": 75, "green": 100, "blue": 125, "purple": 175, "orange": 250}
CONSUMABLE_STORAGE_BY_RARITY = {"black": 2, "green": 5, "blue": 10, "purple": 20, "orange": 40}
TOOL_STORAGE_BY_RARITY = {"black": 5, "green": 10, "blue": 25, "purple": 50, "orange": 100}
BLUEPRINT_STORAGE_BY_RARITY = {"black": 25, "green": 50, "blue": 75, "purple": 125, "orange": 200}
GUEST_ITEM_STORAGE_BY_RARITY = {"black": 50, "green": 75, "blue": 100, "purple": 150, "orange": 200}
LOOT_BOX_STORAGE_BY_RARITY = {"black": 10, "green": 25, "blue": 50, "purple": 100, "orange": 150}
RESOURCE_STORAGE = {
    "grain": 1,
    "tong": 2,
    "xi": 3,
    "tie": 5,
    "gold_bar": 250,
    "red_ruby": 150,
    "chunqiu_coin": 150,
    "haorenka": 100,
    "wood_essence": 5,
    "copper_essence": 5,
    "iron_essence": 10,
    "xuan_tie_essence": 10,
    "fire_stone": 10,
    "water_stone": 10,
    "earth_stone": 10,
    "air_stone": 10,
    "zitanmu": 5,
    "heiyuanshi": 5,
    "jingangmei": 5,
    "tiemu": 5,
    "shuiqumu": 2,
    "paozi": 2,
    "zaozi": 2,
    "gaolu": 20,
    "ji": 5,
    "ya": 5,
    "e": 10,
    "zhu": 15,
    "niu": 20,
    "wanyin_flag_fragment": 10,
    "yuxu_broken_seal": 20,
    "sishui_battle_report": 10,
    "hulao_war_banner": 15,
    "biwu_zhaoqin_ticket": 10,
}
RESOURCE_PACK_STORAGE = {
    "resource_pack_silver": 25,
    "resource_pack_grain": 25,
    "resource_pack_mixed": 50,
    "resource_pack_advanced": 100,
}
STRATEGIC_ITEM_STORAGE = {
    "li_plum": 25,
    "li_clan_card": 25,
    "zhang_clan_card": 25,
    "villain_card": 25,
    "custom_guest_card": 1,
    "chiyou_card": 25,
    "yijinjing": 1,
    "millennium_zhuguo": 1,
    "dark_sword_force": 1,
    "dark_sword_intellect": 1,
    "dark_sword_defense": 1,
    "dark_sword_agility": 1,
    "zhuxian_sword_intent": 1,
    "xuanyuan_sword_intent": 1,
    "hulao_halberd_fragment": 1,
    "baimenlou_dragon_fragment": 1,
    "guandu_emperor_fragment": 1,
    "huashan_sword_fragment": 1,
    "tiangong_moshou_fragment": 1,
    "peace_shield_small": 25,
    "peace_shield_medium": 50,
    "peace_shield_large": 100,
    "xisuidan": 150,
    "soul_container": 200,
    "zhanlong_white_horse_token": 10,
    "zhanlong_changban_guard_token": 10,
    "zhanlong_dangyang_valor_letter": 10,
    "mingjiao_fire_seed": 1,
    "mingjiao_holy_fire_token": 1,
    "xiaozhao_recruit_scroll": 150,
    "sengoku_card_oda_nobunaga": 1,
    "sengoku_card_tokugawa_ieyasu": 1,
    "sengoku_card_uesugi_kenshin": 1,
    "sengoku_card_toyotomi_hideyoshi": 1,
    "sengoku_card_takeda_shingen": 1,
    "sengoku_card_sanada_yukimura": 1,
    "sengoku_card_otani_yoshitsugu": 1,
    "sengoku_card_mori_motonari": 1,
    "sengoku_card_sanada_masayuki": 1,
    "sengoku_card_ishida_mitsunari": 1,
    # 0391 迁移与 data/items/skill_books.yaml 明确将其仓储占用设为 100
    "book_ningfeng_zhiying": 100,
}


def _load_item_templates() -> dict[str, dict]:
    return load_item_templates_by_key(ITEM_TEMPLATES_PATH)


def _load_forge_equipment() -> dict[str, dict]:
    payload = yaml.safe_load(FORGE_EQUIPMENT_PATH.read_text(encoding="utf-8"))
    return payload["equipment"]


def _load_forge_blueprints() -> list[dict]:
    payload = yaml.safe_load(FORGE_BLUEPRINTS_PATH.read_text(encoding="utf-8"))
    return payload["recipes"]


def _expected_storage_space(key: str, item: dict) -> int:
    if key in RESOURCE_STORAGE:
        return RESOURCE_STORAGE[key]
    if key in RESOURCE_PACK_STORAGE:
        return RESOURCE_PACK_STORAGE[key]
    if key in STRATEGIC_ITEM_STORAGE:
        return STRATEGIC_ITEM_STORAGE[key]

    rarity = str(item["rarity"])
    effect_type = str(item["effect_type"])
    if effect_type == "equip_mount":
        return MOUNT_STORAGE_BY_RARITY[rarity]
    if effect_type.startswith("equip_"):
        return EQUIPMENT_STORAGE_BY_RARITY[rarity]
    if effect_type in {"medicine", "experience_items"}:
        return CONSUMABLE_STORAGE_BY_RARITY[rarity]
    if effect_type == "loot_box":
        if (item.get("effect_payload") or {}).get("mission_reward_version") == 1:
            return 5
        return LOOT_BOX_STORAGE_BY_RARITY[rarity]
    if effect_type == "skill_book" or key.startswith("blueprint_"):
        return BLUEPRINT_STORAGE_BY_RARITY[rarity]
    if key.endswith(("_guest_card", "_guest_scroll")):
        return GUEST_ITEM_STORAGE_BY_RARITY[rarity]
    if effect_type == "tool":
        return TOOL_STORAGE_BY_RARITY[rarity]
    raise AssertionError(f"未定义容量规则: {key} ({effect_type})")


def _iter_loot_box_item_keys(item: dict) -> list[tuple[str, str]]:
    payload = item.get("effect_payload") or {}
    refs: list[tuple[str, str]] = []
    for field in ("gear_keys", "skill_book_keys"):
        for key in payload.get(field) or []:
            refs.append((field, str(key)))
    for field in ("gear_choices", "skill_book_choices"):
        for choice in payload.get(field) or []:
            if isinstance(choice, dict) and choice.get("item_key"):
                refs.append((field, str(choice["item_key"])))
    for reward in payload.get("item_rewards") or []:
        if isinstance(reward, dict) and reward.get("item_key"):
            refs.append(("item_rewards", str(reward["item_key"])))
    for group in payload.get("random_item_groups") or []:
        if not isinstance(group, dict):
            continue
        for choice in group.get("choices") or []:
            if isinstance(choice, dict) and choice.get("item_key"):
                refs.append(("random_item_groups", str(choice["item_key"])))
    return refs


def _equipment_score(effect_payload: dict) -> float:
    """Canonical neutral HP-equivalent item budget (no level scaling)."""

    return item_power(effect_payload, archetype="neutral", stage=None)


def _iter_equipment_items(items: dict[str, dict]):
    for key, item in items.items():
        effect_type = str(item.get("effect_type") or "")
        if effect_type.startswith("equip_"):
            yield key, item


def test_device_troop_bonuses_match_approved_design_and_never_grant_agility():
    items = _load_item_templates()
    device_keys = {key for key, item in items.items() if item.get("effect_type") == "equip_device"}

    actual = {key: items[key]["effect_payload"].get("troop_stat_bonus") for key in DEVICE_TROOP_BONUS_DESIGN}

    assert device_keys == set(DEVICE_TROOP_BONUS_DESIGN)
    assert actual == DEVICE_TROOP_BONUS_DESIGN
    for bonus_by_class in actual.values():
        assert bonus_by_class is not None
        for stat_bonus in bonus_by_class.values():
            affected_stats = {key.removesuffix("_pct").removesuffix("_flat") for key in stat_bonus}
            assert affected_stats and affected_stats <= {"attack", "defense", "hp"}
            assert "agility" not in affected_stats


def _top_slot_total(items: dict[str, dict], stat: str) -> int:
    total = 0
    for slot, capacity in SLOT_CAPACITY.items():
        slot_values = []
        for _key, item in _iter_equipment_items(items):
            effect_type = str(item.get("effect_type") or "")
            if effect_type != f"equip_{slot}":
                continue
            payload = item.get("effect_payload") or {}
            slot_values.append(int(payload.get(stat, 0) or 0))
        total += sum(sorted(slot_values, reverse=True)[:capacity])
    return total


def _top_effective_hp_total(items: dict[str, dict]) -> int:
    total = 0
    for slot, capacity in SLOT_CAPACITY.items():
        slot_values = []
        for _key, item in _iter_equipment_items(items):
            effect_type = str(item.get("effect_type") or "")
            if effect_type != f"equip_{slot}":
                continue
            payload = item.get("effect_payload") or {}
            hp = int(payload.get("hp", 0) or 0)
            defense = int(payload.get("defense", 0) or 0)
            slot_values.append(hp + defense * int(GUEST.DEFENSE_TO_HP_MULTIPLIER))
        total += sum(sorted(slot_values, reverse=True)[:capacity])
    return total


def _non_hp_attribute_sum(effect_payload: dict) -> int:
    # Troops have an independent budget; level is metadata, not an attribute.
    return sum(int(effect_payload.get(stat, 0)) for stat in ("force", "intellect", "defense", "agility", "luck"))


def test_equipment_payload_uses_supported_stats_only():
    items = _load_item_templates()

    invalid_stats_by_item: dict[str, list[str]] = {}
    for key, item in _iter_equipment_items(items):
        payload = item.get("effect_payload") or {}
        invalid_stats = [
            stat
            for stat, value in payload.items()
            if isinstance(value, (int, float)) and stat not in SUPPORTED_EQUIPMENT_STATS | {"required_level"}
        ]
        if invalid_stats:
            invalid_stats_by_item[key] = sorted(invalid_stats)

    assert invalid_stats_by_item == {}


def test_loot_box_item_references_exist():
    items = _load_item_templates()
    known_keys = set(items)

    missing_refs: dict[str, list[str]] = {}
    for key, item in items.items():
        if item.get("effect_type") != "loot_box":
            continue
        missing = [ref_key for _field, ref_key in _iter_loot_box_item_keys(item) if ref_key not in known_keys]
        if missing:
            missing_refs[key] = sorted(set(missing))

    assert missing_refs == {}


def test_work_chests_include_tool_item_reward_ranges():
    items = _load_item_templates()
    expected = {
        "work_chest_small": {
            "fangdajing": (0, 2),
        },
        "work_chest_medium": {
            "fangdajing": (1, 2),
        },
        "work_chest_large": {
            "fangdajing": (1, 3),
        },
    }

    actual = {}
    for chest_key in expected:
        rewards = items[chest_key]["effect_payload"].get("item_rewards") or []
        actual[chest_key] = {
            str(reward.get("item_key")): (
                int(reward.get("min_quantity")),
                int(reward.get("max_quantity")),
            )
            for reward in rewards
            if isinstance(reward, dict)
        }

    assert actual == expected


def test_work_chests_include_forge_material_and_currency_random_groups():
    items = _load_item_templates()
    expected = {
        "work_chest_small": [
            (0.80, 1, 2, {"shuiqumu": 5, "paozi": 3, "zaozi": 3}),
            (0.20, 1, 1, {"tiemu": 4, "zitanmu": 3, "heiyuanshi": 3, "jingangmei": 2}),
        ],
        "work_chest_medium": [
            (1.00, 1, 2, {"shuiqumu": 5, "paozi": 3, "zaozi": 3}),
            (0.70, 1, 2, {"tiemu": 4, "zitanmu": 3, "heiyuanshi": 3, "jingangmei": 2}),
            (0.03, 1, 1, {"gaolu": 1}),
        ],
        "work_chest_large": [
            (1.00, 2, 3, {"shuiqumu": 5, "paozi": 3, "zaozi": 3}),
            (1.00, 1, 2, {"tiemu": 4, "zitanmu": 3, "heiyuanshi": 3, "jingangmei": 2}),
            (0.12, 1, 1, {"gaolu": 1}),
            (0.10, 1, 1, {"chunqiu_coin": 1}),
            (0.01, 10, 10, {"chunqiu_coin": 1}),
        ],
    }

    actual = {}
    for chest_key in expected:
        groups = items[chest_key]["effect_payload"].get("random_item_groups") or []
        actual[chest_key] = [
            (
                float(group["chance"]),
                int(group["min_quantity"]),
                int(group["max_quantity"]),
                {str(choice["item_key"]): int(choice["weight"]) for choice in group["choices"]},
            )
            for group in groups
            if not any(choice["item_key"] == "mission_card" for choice in group["choices"])
        ]

    assert actual == expected


def test_work_chests_include_starter_equipment_rewards():
    items = _load_item_templates()
    expected_gear_keys = {
        "equip_caomao",
        "equip_suoyi",
        "equip_caoxie",
        "equip_tiejian",
        "equip_cubujia",
        "equip_zhubiankui",
        "equip_mabuxue",
        "equip_qingcongma",
        "equip_xiaomaolv",
    }

    for chest_key in ("work_chest_small", "work_chest_medium", "work_chest_large"):
        actual_gear_keys = set(items[chest_key]["effect_payload"].get("gear_keys") or [])
        assert expected_gear_keys <= actual_gear_keys, chest_key


def test_blueprint_material_costs_enforce_collection_gates():
    items = _load_item_templates()
    recipes = _load_forge_blueprints()
    assert len(recipes) == 52

    orange_gaolu_costs = {
        "blueprint_feiyuan": 7,
        "blueprint_chixiaojifeng": 8,
        "blueprint_mojiajiguanren": 10,
        "blueprint_qiongqi": 8,
        "blueprint_baxia": 8,
        "blueprint_baize": 8,
        "blueprint_zhuyan": 9,
    }
    for recipe in recipes:
        blueprint_key = str(recipe["blueprint_key"])
        result_item = items[str(recipe["result_item_key"])]
        rarity = str(result_item["rarity"])
        kind = "device" if result_item["effect_type"] == "equip_device" else "set"
        costs = recipe["costs"]
        if blueprint_key == "blueprint_chiyoujia":
            assert result_item["rarity"] == "orange"
            assert costs == {
                "equip_tianshukaijia": 1,
                "equip_tianxuankaijia": 1,
                "equip_tianjikaijia": 1,
                "equip_yaoguangkaijia": 1,
                "equip_tianquankaijia": 1,
                "equip_yuhengkaijia": 1,
                "equip_kaiyangkaijia": 1,
            }
            continue
        material_costs = {key: int(costs[key]) for key in FORGE_MATERIAL_KEYS if key in costs}
        stone_costs = {key: int(costs[key]) for key in ELEMENT_STONE_KEYS if key in costs}

        assert len(material_costs) >= 2, blueprint_key
        max_cost_kinds = MAX_RECIPE_COST_KINDS[rarity] + (
            1 if kind == "device" and rarity in {"purple", "orange"} else 0
        )
        assert len(costs) <= max_cost_kinds, blueprint_key
        assert sum(material_costs.values()) >= MIN_FORGE_MATERIAL_TOTAL[(rarity, kind)], blueprint_key
        assert sum(stone_costs.values()) >= MIN_ELEMENT_STONE_TOTAL[rarity], blueprint_key
        assert "chunqiu_coin" not in costs, blueprint_key

        if rarity in {"green", "blue"}:
            assert "gaolu" not in costs, blueprint_key
        elif rarity == "purple":
            assert int(costs.get("gaolu", 0)) >= 1, blueprint_key
            assert "wood_essence" not in costs and "copper_essence" not in costs, blueprint_key
            assert int(costs.get("xuan_tie_essence", 0)) >= 3, blueprint_key
        else:
            assert int(costs["gaolu"]) == orange_gaolu_costs[blueprint_key], blueprint_key
            assert "wood_essence" not in costs and "copper_essence" not in costs, blueprint_key
            assert int(costs.get("xuan_tie_essence", 0)) >= 10, blueprint_key

        if kind == "device" and rarity in DEVICE_EXP_FRUIT_REQUIREMENTS:
            fruit_key, expected_fruit_qty = DEVICE_EXP_FRUIT_REQUIREMENTS[rarity]
            assert int(costs.get(fruit_key, 0)) == expected_fruit_qty, blueprint_key
            expected_gold_bars = {"green": 0, "blue": 0, "purple": 2, "orange": 4}[rarity]
            assert int(costs.get("gold_bar", 0)) == expected_gold_bars, blueprint_key
        else:
            for fruit_key, _qty in DEVICE_EXP_FRUIT_REQUIREMENTS.values():
                assert fruit_key not in costs, blueprint_key
            assert "gold_bar" not in costs, blueprint_key

    for bp_key in ("blueprint_xiaoxingjiguanshu", "blueprint_tongchanjiguan"):
        assert int(items[bp_key]["price"]) == 1000, bp_key
    assert int(items["blueprint_jiguanxiong"]["price"]) == 6000
    assert int(items["equip_taotieding"]["price"]) == 16000

    representative_costs = {
        "blueprint_xiaoweikaijia": {
            "tiemu": 4,
            "heiyuanshi": 5,
            "jingangmei": 3,
            "zaozi": 6,
            "earth_stone": 3,
        },
        "blueprint_huxianpao": {
            "zitanmu": 7,
            "shuiqumu": 10,
            "paozi": 7,
            "gaolu": 2,
            "water_stone": 3,
        },
        "blueprint_taotieding": {
            "tiemu": 7,
            "heiyuanshi": 10,
            "jingangmei": 6,
            "zaozi": 12,
            "gaolu": 4,
            "fire_stone": 3,
            "earth_stone": 3,
        },
        "blueprint_feiyuan": {
            "zitanmu": 16,
            "shuiqumu": 27,
            "tiemu": 10,
            "paozi": 20,
            "zaozi": 10,
            "gaolu": 7,
            "air_stone": 4,
            "water_stone": 3,
        },
        "blueprint_chixiaojifeng": {
            "zitanmu": 14,
            "shuiqumu": 12,
            "tiemu": 12,
            "heiyuanshi": 14,
            "jingangmei": 11,
            "paozi": 12,
            "zaozi": 15,
            "gaolu": 8,
            "fire_stone": 5,
            "air_stone": 3,
        },
        "blueprint_mojiajiguanren": {
            "zitanmu": 14,
            "shuiqumu": 16,
            "tiemu": 16,
            "heiyuanshi": 16,
            "jingangmei": 12,
            "paozi": 14,
            "zaozi": 18,
            "gaolu": 10,
            "earth_stone": 3,
            "fire_stone": 3,
            "water_stone": 3,
        },
    }
    recipes_by_key = {str(recipe["blueprint_key"]): recipe for recipe in recipes}
    balanced_cost_keys = FORGE_MATERIAL_KEYS | ELEMENT_STONE_KEYS
    for blueprint_key, expected_costs in representative_costs.items():
        actual_costs = {
            key: int(value)
            for key, value in recipes_by_key[blueprint_key]["costs"].items()
            if key in balanced_cost_keys
        }
        assert actual_costs == expected_costs, blueprint_key


def test_forgeable_equipment_progresses_with_recipe_tier():
    items = _load_item_templates()
    forge_equipment = _load_forge_equipment()
    forgeable_lines = {
        "helmet": ["equip_bumao", "equip_niupimao", "equip_tieyekui", "equip_yulindin", "equip_baihongkui"],
        "armor": ["equip_bupao", "equip_shengpijia", "equip_housipao", "equip_shapijia"],
        "shoes": ["equip_buxie", "equip_yangpixue", "equip_gangpianxue", "equip_yanyuxue"],
        "sword": ["equip_duanjian", "equip_changjian", "equip_qingmangjian", "equip_duanmajian"],
        "dao": ["equip_duandao", "equip_dakandao", "equip_tongchangdao", "equip_jingtiedao"],
        "spear": ["equip_changqiang", "equip_baoweiqiang", "equip_hutoumao", "equip_pansheqiang"],
        "bow": ["equip_changgong", "equip_fanqugong", "equip_tietaigong", "equip_shenbigong"],
        "whip": [
            "equip_changbian",
            "equip_niupibian",
            "equip_jicibian",
            "equip_jiulonggangbian",
            "equip_mingshejiebian",
        ],
    }

    for line_name, keys in forgeable_lines.items():
        required_forging_levels = [int(forge_equipment[key]["required_forging"]) for key in keys]
        assert required_forging_levels == sorted(required_forging_levels), line_name

        scores = [_equipment_score(items[key]["effect_payload"]) for key in keys]
        # Same-quality recipes can exchange HP and agility without a raw-score upgrade.
        equip_levels = [items[key]["effect_payload"]["required_level"] for key in keys]
        assert equip_levels[-1] >= equip_levels[0], f"{line_name}: {equip_levels}"
        assert scores[-1] > scores[0], f"{line_name}: {scores}"


def test_forgeable_weapon_lines_have_distinct_secondary_roles():
    items = _load_item_templates()

    sword = items["equip_duanmajian"]["effect_payload"]
    dao = items["equip_jingtiedao"]["effect_payload"]
    spear = items["equip_pansheqiang"]["effect_payload"]
    bow = items["equip_shenbigong"]["effect_payload"]
    whip = items["equip_mingshejiebian"]["effect_payload"]

    assert sword.get("agility", 0) > 0
    assert sword.get("hp", 0) == 0
    assert sword.get("troop_capacity", 0) == 0

    assert dao.get("hp", 0) > 0
    assert dao.get("troop_capacity", 0) == 0

    assert spear.get("troop_capacity", 0) > 0
    assert spear.get("agility", 0) > 0

    assert bow.get("agility", 0) > 0
    assert bow.get("force", 0) > 0

    assert whip.get("luck", 0) > 0
    assert whip.get("agility", 0) > 0


def test_equipment_sets_use_consistent_bonus_definition_per_set():
    items = _load_item_templates()

    def _normalize_set_bonus(raw):
        if isinstance(raw, list):
            return [
                {"pieces": entry.get("pieces"), "bonus": entry.get("bonus")} for entry in raw if isinstance(entry, dict)
            ]
        if isinstance(raw, dict):
            return {"pieces": raw.get("pieces"), "bonus": raw.get("bonus")}
        return {"pieces": None, "bonus": None}

    set_bonus_by_key: dict[str, dict] = {}
    inconsistent_sets: dict[str, list[str]] = {}
    for key, item in _iter_equipment_items(items):
        payload = item.get("effect_payload") or {}
        set_key = str(payload.get("set_key") or "")
        if not set_key:
            continue

        normalized = _normalize_set_bonus(payload.get("set_bonus"))
        current = set_bonus_by_key.get(set_key)
        if current is None:
            set_bonus_by_key[set_key] = normalized
            continue
        if current != normalized:
            inconsistent_sets.setdefault(set_key, []).append(key)

    assert inconsistent_sets == {}


def test_equipment_rarity_progression_preserves_role_budget_without_inflation():
    items = _load_item_templates()

    scores_by_slot_and_rarity: dict[str, dict[str, list[float]]] = {}
    for _key, item in _iter_equipment_items(items):
        effect_type = str(item.get("effect_type") or "")
        slot = effect_type.removeprefix("equip_")
        rarity = str(item.get("rarity") or "")
        slot_scores = scores_by_slot_and_rarity.setdefault(slot, {})
        slot_scores.setdefault(rarity, []).append(_equipment_score(item.get("effect_payload") or {}))

    for slot, rarity_map in scores_by_slot_and_rarity.items():
        previous_average: float | None = None
        previous_rarity: str | None = None
        for rarity in RARITY_ORDER:
            scores = rarity_map.get(rarity)
            if not scores:
                continue

            average_score = sum(scores) / len(scores)
            if previous_average is not None and previous_rarity is not None:
                ratio = average_score / previous_average
                min_ratio = SLOT_MIN_RARITY_SCORE_RATIO.get(slot, MIN_RARITY_SCORE_RATIO)
                assert ratio >= min_ratio, f"{slot}: {previous_rarity} -> {rarity} = {ratio:.3f}"
            previous_average = average_score
            previous_rarity = rarity


def test_multi_slot_direct_stat_caps_remain_bounded():
    items = _load_item_templates()

    assert _top_slot_total(items, "troop_capacity") <= MAX_DIRECT_TROOP_CAPACITY
    assert _top_slot_total(items, "luck") <= MAX_DIRECT_LUCK
    assert _top_slot_total(items, "agility") <= MAX_DIRECT_AGILITY
    assert _top_effective_hp_total(items) <= MAX_DIRECT_EFFECTIVE_HP


def test_orange_equipment_non_hp_attribute_sum_stays_within_target_band():
    items = _load_item_templates()

    over_budget = {}
    for key, item in _iter_equipment_items(items):
        if item.get("rarity") != "orange":
            continue
        payload = item.get("effect_payload") or {}
        total = _non_hp_attribute_sum(payload)
        if total > MAX_ORANGE_NON_HP_ATTRIBUTE_SUM:
            over_budget[key] = total

    assert over_budget == {}


def test_all_item_templates_define_explicit_positive_storage_space():
    items = _load_item_templates()

    missing = sorted(key for key, item in items.items() if "storage_space" not in item)
    invalid = {
        key: item.get("storage_space")
        for key, item in items.items()
        if "storage_space" in item
        and (
            not isinstance(item["storage_space"], int)
            or isinstance(item["storage_space"], bool)
            or item["storage_space"] < 1
        )
    }

    assert missing == []
    assert invalid == {}


def test_item_template_storage_space_matches_treasury_balance_matrix():
    items = _load_item_templates()

    mismatches = {
        key: {"actual": item.get("storage_space"), "expected": _expected_storage_space(key, item)}
        for key, item in items.items()
        if item.get("storage_space") != _expected_storage_space(key, item)
    }

    assert mismatches == {}


def test_tuwujian_is_orange_anti_sorcery_sword():
    items = _load_item_templates()

    tuwujian = items["equip_tuwujian"]

    assert tuwujian["name"] == "屠巫剑"
    assert tuwujian["effect_type"] == "equip_weapon"
    assert tuwujian["rarity"] == "orange"
    assert tuwujian["tradeable"] is True
    assert tuwujian["price"] == 52000
    assert tuwujian["storage_space"] == 200
    assert tuwujian["effect_payload"] == {
        "hp": 180,
        "defense": 6,
        "force": 72,
        "intellect": 10,
        "agility": 14,
        "required_level": 65,
    }


def test_huihugong_is_entry_level_orange_bow_below_qiankunshengong():
    items = _load_item_templates()

    huihugong = items["equip_huihugong"]

    assert huihugong["name"] == "挥弧弓"
    assert huihugong["effect_type"] == "equip_weapon"
    assert huihugong["rarity"] == "orange"
    assert huihugong["tradeable"] is True
    assert huihugong["price"] == 48000
    assert huihugong["storage_space"] == 200
    assert huihugong["effect_payload"] == {
        "required_level": 65,
        "hp": 120,
        "defense": 5,
        "force": 35,
        "agility": 20,
        "troop_capacity": 30,
    }
    huihu_score = _equipment_score(huihugong["effect_payload"])
    shuanghua_score = _equipment_score(items["equip_shuanghuagong"]["effect_payload"])
    qiankun_score = _equipment_score(items["equip_qiankunshengong"]["effect_payload"])
    assert shuanghua_score < huihu_score < qiankun_score
