from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from core.game_data.item_catalog import load_item_templates_payload
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
JUNIOR_ORDER = [
    "jingyanggang",
    "huashan_lunjian",
    "fugui_shanzhuang",
    "yingxiong_jiumei",
    "wulongshan",
    "wagangzhai",
    "biwu_zhaoqin",
    "jiguanshou_chuxian",
    "taozi_fenban",
]
EQUIPMENT_POOLS = {
    "jingyanggang": (
        "jingyang_equipment_pool",
        0.40,
        [
            "equip_caomao",
            "equip_suoyi",
            "equip_caoxie",
            "equip_tiejian",
            "equip_hupixue",
            "equip_chibiao",
            "equip_taxuema",
            "equip_qingcongma",
        ],
    ),
    "huashan_lunjian": (
        "huashan_equipment_pool",
        0.40,
        [
            "equip_xiaomaolv",
            "equip_cubujia",
            "equip_zhubiankui",
            "equip_mabuxue",
            "equip_changbian",
            "equip_qingtengguan",
            "equip_qingzhujia",
            "equip_zhuyelu",
        ],
    ),
    "fugui_shanzhuang": (
        "fugui_equipment_pool",
        0.38,
        [
            "equip_fudai",
            "equip_luopan",
            "equip_qingtongsuanchou",
            "equip_yupei",
            "equip_zhujian",
            "equip_moyuyan",
            "equip_tongjing",
            "equip_taomujian",
        ],
    ),
    "yingxiong_jiumei": (
        "yingxiong_jiumei_equipment_pool",
        0.60,
        [
            "equip_niupimao",
            "equip_tongling",
            "equip_nichangyuyi",
            "equip_nichangwuxie",
        ],
    ),
    "wulongshan": (
        "wulong_equipment_pool",
        0.40,
        [
            "equip_huwenkui",
            "equip_yanlingmao",
            "equip_baoutoukui",
            "equip_tiegugun",
            "equip_shushengzhesan",
            "equip_youxiaxue",
            "equip_tayunxue",
            "equip_mengguma",
        ],
    ),
    "wagangzhai": (
        "wagang_equipment_pool",
        0.40,
        [
            "equip_shanwenjia",
            "equip_tiexianjia",
            "equip_suozijia",
            "equip_xuantiejia",
            "equip_pofengji",
            "equip_tongshanchui",
            "equip_xiliangma",
            "equip_qingzongma",
        ],
    ),
    "biwu_zhaoqin": (
        "biwu_equipment_pool",
        0.40,
        [
            "equip_yemantoukie",
            "equip_yemankandao",
            "equip_jifengxue",
            "equip_hushenfu",
            "equip_taomupai",
            "equip_tanmunianzhu",
            "equip_tiehufu",
            "equip_yiqiyaopai",
        ],
    ),
    "jiguanshou_chuxian": (
        "机关入门",
        0.30,
        {
            "blueprint_tongchanjiguan": 4,
            "blueprint_xiaoxingjiguanshu": 4,
            "blueprint_jixiemao": 2,
        },
    ),
}


def _missions() -> dict[str, dict]:
    payload = yaml.safe_load((DATA_DIR / "mission_templates.yaml").read_text(encoding="utf-8"))
    return {row["key"]: row for row in payload["missions"]}


def test_junior_missions_follow_the_validated_progression_order_and_entry_difficulty():
    missions = _missions()

    assert [
        key
        for key, _mission in sorted(
            ((key, missions[key]) for key in JUNIOR_ORDER),
            key=lambda row: row[1]["display_order"],
        )
    ] == JUNIOR_ORDER
    assert missions["jingyanggang"]["enemy_technology"]["guest_level"] == 8
    assert missions["huashan_lunjian"]["enemy_technology"] == {
        "level": 2,
        "guest_level": 20,
        "guest_bonus": 0.08,
    }
    assert [row["key"] for row in missions["huashan_lunjian"]["enemy_guests"]] == [
        "task_huashan_jianwang",
        "task_huashan_jianjing",
        "task_huashan_audience_a",
    ]


def test_junior_mission_rewards_use_one_equipment_pick_per_pool():
    missions = _missions()

    for mission_key, (_pool_key, _legacy_chance, choices) in EQUIPMENT_POOLS.items():
        payload = mission_reward_payload(missions[mission_key])
        assert_random_group_contract(
            payload,
            choices if isinstance(choices, dict) else dict.fromkeys(choices, 1),
            quantity=1,
            check_weights=not isinstance(choices, dict),
        )


def test_junior_mission_fixed_rewards_and_attempt_limits_match_balance_budget():
    missions = _missions()
    expected = {
        "jingyanggang": (8000, 3, 3),
        "huashan_lunjian": (9000, 3, 3),
        "fugui_shanzhuang": (14000, 3, 3),
        "yingxiong_jiumei": (15000, 3, 3),
        "wulongshan": (16000, 3, 3),
        "wagangzhai": (20000, 3, 3),
        "biwu_zhaoqin": (20000, 3, 3),
        "jiguanshou_chuxian": (22000, 2, 1),
        "taozi_fenban": (0, 1, 0),
    }

    for mission_key, (silver, daily_limit, card_limit) in expected.items():
        mission = missions[mission_key]
        assert mission["drop_table"].get("silver", 0) == silver
        assert mission["daily_limit"] == daily_limit
        assert mission.get("mission_card_daily_limit", 5) == card_limit


def test_peaches_are_concentrated_in_the_daily_peach_mission_and_biwu_drops_green_jiguanxiong_blueprint():
    missions = _missions()

    for mission_key in JUNIOR_ORDER[:-1]:
        assert "experience_peach" not in reward_item_keys(mission_reward_payload(missions[mission_key]))
    assert_fixed_reward(mission_reward_payload(missions["taozi_fenban"]), "experience_peach", 15)
    assert not any(
        key.startswith("equip_") for key in reward_item_keys(mission_reward_payload(missions["taozi_fenban"]))
    )
    biwu_payload = mission_reward_payload(missions["biwu_zhaoqin"])
    assert_random_group_contract(biwu_payload, {"blueprint_jiguanxiong": 1}, quantity=1)
    biwu_bp_group = next(g for g in biwu_payload["random_item_groups"] if g.get("label") == "blueprint_jiguanxiong")
    assert biwu_bp_group["chance"] == 0.2
    sishui_payload = mission_reward_payload(missions["sishui_huaxiong_chengwei"])
    assert "blueprint_jiguanxiong" not in reward_item_keys(sishui_payload)
    assert "blueprint_xuanwujigui" in reward_item_keys(sishui_payload)


def test_jiguanxiong_is_green_device_with_aligned_blueprint_recipe_and_guild_boxes():
    from fractions import Fraction

    items = {row["key"]: row for row in load_item_templates_payload(DATA_DIR / "item_templates.yaml")["items"]}
    recipes = {
        row["blueprint_key"]: row
        for row in yaml.safe_load((DATA_DIR / "forge_blueprints.yaml").read_text(encoding="utf-8"))["recipes"]
    }

    equip = items["equip_jiguanxiong"]
    assert equip["effect_type"] == "equip_device"
    assert equip["rarity"] == "green"
    assert equip["price"] == 2000
    assert equip["storage_space"] == 75
    assert equip["effect_payload"] == {
        "troop_stat_bonus": {"quan": {"attack_pct": 0.005}},
        "required_level": 15,
        "hp": 260,
        "force": 14,
        "defense": 6,
        "agility": 4,
    }

    bp = items["blueprint_jiguanxiong"]
    assert bp["rarity"] == "green"
    assert bp["price"] == 18000
    assert bp["storage_space"] == 50

    recipe = recipes["blueprint_jiguanxiong"]
    assert recipe["result_item_key"] == "equip_jiguanxiong"
    assert recipe["required_forging"] == 6
    assert "gaolu" not in recipe["costs"]
    assert "xuan_tie_essence" not in recipe["costs"]

    expected_guild_boxes = [
        ("guild_mechanism_blueprint_box_1", {"green": Fraction(1)}),
        ("guild_mechanism_blueprint_box_2", {"green": Fraction(9, 10), "blue": Fraction(1, 10)}),
        ("guild_mechanism_blueprint_box_3", {"blue": Fraction(9, 10), "purple": Fraction(1, 10)}),
        ("guild_mechanism_blueprint_box_4", {"purple": Fraction(1)}),
        ("guild_mechanism_blueprint_box_5", {"purple": Fraction(9, 10), "orange": Fraction(1, 10)}),
    ]
    for box_key, expected_odds in expected_guild_boxes:
        choices = items[box_key]["effect_payload"]["random_item_groups"][0]["choices"]
        total_w = sum(c["weight"] for c in choices)
        by_rarity: dict[str, int] = {}
        for choice in choices:
            r = items[choice["item_key"]]["rarity"]
            by_rarity[r] = by_rarity.get(r, 0) + choice["weight"]
        assert {r: Fraction(w, total_w) for r, w in by_rarity.items()} == expected_odds, box_key
        choice_keys = {c["item_key"] for c in choices}
        if box_key in {"guild_mechanism_blueprint_box_1", "guild_mechanism_blueprint_box_2"}:
            assert "blueprint_jiguanxiong" in choice_keys
        else:
            assert "blueprint_jiguanxiong" not in choice_keys


@pytest.mark.django_db
def test_migration_0341_syncs_jiguanxiong_templates_worn_guest_and_chests_idempotently(django_user_model):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate
    from gameplay.services.manor.core import ensure_manor
    from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestArchetype, GuestRarity, GuestTemplate

    migration = import_module("gameplay.migrations.0341_jiguanxiong_green_device_and_biwu_drop")
    user = django_user_model.objects.create_user(username="mig_0341_tester")
    manor = ensure_manor(user)

    ItemTemplate.objects.update_or_create(
        key="equip_jiguanxiong",
        defaults={
            "name": "机关熊",
            "effect_type": "equip_device",
            "rarity": "purple",
            "price": 16000,
            "storage_space": 150,
            "tradeable": True,
            "image": "items/keep_equip_jiguanxiong.webp",
            "effect_payload": {
                "troop_stat_bonus": {"quan": {"attack_pct": 0.01}},
                "required_level": 50,
                "hp": 390,
                "force": 26,
                "defense": 13,
                "agility": 7,
            },
        },
    )
    ItemTemplate.objects.update_or_create(
        key="blueprint_jiguanxiong",
        defaults={
            "name": "机关熊图纸",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "purple",
            "price": 6000,
            "storage_space": 125,
            "tradeable": True,
            "image": "items/keep_bp_jiguanxiong.webp",
        },
    )
    ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_biwu_zhaoqin",
        defaults={
            "name": "比武招亲宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "rarity": "green",
            "is_usable": True,
            "effect_payload": {"mission_reward_version": 1, "item_rewards": [], "random_item_groups": []},
        },
    )

    guest_tpl, _ = GuestTemplate.objects.update_or_create(
        key="mig_0341_guest_tpl",
        defaults={
            "name": "测试门客",
            "archetype": GuestArchetype.MILITARY,
            "rarity": GuestRarity.BLUE,
            "base_attack": 50,
            "base_intellect": 30,
            "base_defense": 40,
            "base_agility": 30,
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=guest_tpl,
        level=50,
        force=100,
        intellect=40,
        defense_stat=80,
        agility=50,
        hp_bonus=390,
        current_hp=5000,
    )
    gear_tpl, _ = GearTemplate.objects.update_or_create(
        key="equip_jiguanxiong",
        defaults={
            "name": "机关熊",
            "slot": GearSlot.DEVICE,
            "rarity": GuestRarity.PURPLE,
            "required_level": 50,
            "extra_stats": {"hp": 390, "force": 26, "defense": 13, "agility": 7},
        },
    )
    GearItem.objects.create(manor=manor, template=gear_tpl, guest=guest)

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.apply_jiguanxiong_green_device_and_biwu_drop(apps, schema)

    equip_item = ItemTemplate.objects.get(key="equip_jiguanxiong")
    assert (equip_item.rarity, equip_item.price, equip_item.storage_space) == ("green", 2000, 75)
    assert equip_item.effect_payload["required_level"] == 15
    assert equip_item.effect_payload["troop_stat_bonus"] == {"quan": {"attack_pct": 0.005}}
    assert equip_item.image.name == "items/keep_equip_jiguanxiong.webp"

    bp_item = ItemTemplate.objects.get(key="blueprint_jiguanxiong")
    assert (bp_item.rarity, bp_item.price, bp_item.storage_space) == ("green", 18000, 50)
    assert bp_item.image.name == "items/keep_bp_jiguanxiong.webp"

    biwu_chest = ItemTemplate.objects.get(key="mission_chest_v3_biwu_zhaoqin")
    assert "blueprint_jiguanxiong" in reward_item_keys(biwu_chest.effect_payload)

    gear_tpl.refresh_from_db()
    assert (gear_tpl.rarity, gear_tpl.required_level) == ("green", 15)
    assert gear_tpl.extra_stats == {"hp": 260, "force": 14, "defense": 6, "agility": 4}

    guest.refresh_from_db()
    assert guest.force == 100 - (26 - 14)
    assert guest.defense_stat == 80 - (13 - 6)
    assert guest.agility == 50 - (7 - 4)
    assert guest.hp_bonus == 260


def test_jiguan_chuniao_has_a_separate_target_blueprint_without_duplicate_extra_pool_entries():
    payload = mission_reward_payload(_missions()["jiguan_chuniao"])
    main_key = "blueprint_jiguanchuniao"
    assert_random_group_contract(payload, {main_key: 1}, quantity=1)
    extra_keys = {"blueprint_jixiemao", "blueprint_kuileimuren", "blueprint_qingji"}
    assert_random_group_contract(payload, dict.fromkeys(extra_keys, 1), quantity=1)
    assert main_key not in {row["item_key"] for row in payload["item_rewards"]}
    assert (
        sum(choice["item_key"] == main_key for group in payload["random_item_groups"] for choice in group["choices"])
        == 1
    )
    assert "blueprint_material_support" not in payload
    assert "blueprint_forging_requirements" not in payload
