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
            "blueprint_tongchanjiguan": 5,
            "blueprint_xiaoxingjiguanshu": 5,
            "blueprint_jiguanquan": 5,
            "blueprint_mujiaxi": 5,
            "blueprint_jixiemao": 4,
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
    assert missions["jingyanggang"]["enemy_technology"] == {
        "level": 2,
        "guest_level": 36,
        "guest_bonus": 0.0,
    }
    assert missions["huashan_lunjian"]["enemy_technology"] == {
        "level": 3,
        "guest_level": 30,
        "guest_bonus": 0.12,
    }
    assert missions["fugui_shanzhuang"]["enemy_technology"] == {
        "level": 4,
        "guest_level": 62,
        "guest_bonus": 0.2,
    }
    assert missions["yingxiong_jiumei"]["enemy_technology"] == {
        "level": 3,
        "guest_level": 24,
        "guest_bonus": 0.1,
    }
    assert missions["yingxiong_jiumei"]["enemy_troops"] == {"dao_ke": 180}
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


def test_peaches_are_concentrated_in_the_daily_peach_mission_and_biwu_requires_ticket_for_purple_jiguanxiong_blueprint():
    missions = _missions()

    for mission_key in JUNIOR_ORDER[:-1]:
        assert "experience_peach" not in reward_item_keys(mission_reward_payload(missions[mission_key]))
    assert_fixed_reward(mission_reward_payload(missions["taozi_fenban"]), "experience_peach", 15)
    assert not any(
        key.startswith("equip_") for key in reward_item_keys(mission_reward_payload(missions["taozi_fenban"]))
    )
    assert missions["biwu_zhaoqin"]["entry_cost"] == {"biwu_zhaoqin_ticket": 1}
    biwu_payload = mission_reward_payload(missions["biwu_zhaoqin"])
    assert_random_group_contract(biwu_payload, {"blueprint_jiguanxiong": 1}, quantity=1)
    biwu_bp_group = next(g for g in biwu_payload["random_item_groups"] if g.get("label") == "blueprint_jiguanxiong")
    assert biwu_bp_group["chance"] == 0.2
    sishui_payload = mission_reward_payload(missions["sishui_huaxiong_chengwei"])
    assert "blueprint_jiguanxiong" not in reward_item_keys(sishui_payload)
    assert "blueprint_xuanwujigui" in reward_item_keys(sishui_payload)


def test_jiguanxiong_is_purple_device_with_aligned_blueprint_recipe_guild_boxes_and_ticket():
    from fractions import Fraction

    items = {row["key"]: row for row in load_item_templates_payload(DATA_DIR / "item_templates.yaml")["items"]}
    recipes = {
        row["blueprint_key"]: row
        for row in yaml.safe_load((DATA_DIR / "forge_blueprints.yaml").read_text(encoding="utf-8"))["recipes"]
    }

    equip = items["equip_jiguanxiong"]
    assert equip["effect_type"] == "equip_device"
    assert equip["rarity"] == "purple"
    assert equip["price"] == 16000
    assert equip["storage_space"] == 150
    assert equip["effect_payload"] == {
        "troop_stat_bonus": {"quan": {"attack_pct": 0.015, "hp_pct": 0.01}},
        "required_level": 50,
        "hp": 390,
        "force": 26,
        "defense": 13,
        "agility": 7,
    }

    bp = items["blueprint_jiguanxiong"]
    assert bp["rarity"] == "purple"
    assert bp["price"] == 6000
    assert bp["storage_space"] == 125

    recipe = recipes["blueprint_jiguanxiong"]
    assert recipe["result_item_key"] == "equip_jiguanxiong"
    assert recipe["required_forging"] == 10
    assert recipe["costs"]["gaolu"] == 3
    assert recipe["costs"]["xuan_tie_essence"] == 7
    assert recipe["costs"]["experience_watermelon"] == 50
    assert "wood_essence" not in recipe["costs"]
    assert "copper_essence" not in recipe["costs"]

    ticket = items["biwu_zhaoqin_ticket"]
    assert ticket["name"] == "比武招亲门票"
    assert ticket["effect_type"] == "resource"
    assert ticket["category"] == "material_token"
    assert ticket["subcategory"] == "quest_token"
    assert ticket["rarity"] == "blue"
    assert ticket["tradeable"] is True
    assert ticket["storage_space"] == 10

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
        if box_key in {
            "guild_mechanism_blueprint_box_3",
            "guild_mechanism_blueprint_box_4",
            "guild_mechanism_blueprint_box_5",
        }:
            assert "blueprint_jiguanxiong" in choice_keys
        else:
            assert "blueprint_jiguanxiong" not in choice_keys


@pytest.mark.django_db
def test_migration_0351_syncs_jiguanxiong_purple_worn_guest_boxes_and_biwu_ticket_idempotently(django_user_model):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate, MissionTemplate
    from gameplay.services.manor.core import ensure_manor
    from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestArchetype, GuestRarity, GuestTemplate

    migration = import_module("gameplay.migrations.0351_jiguanxiong_purple_and_biwu_ticket")
    user = django_user_model.objects.create_user(username="mig_0351_tester")
    manor = ensure_manor(user)

    ItemTemplate.objects.filter(key="biwu_zhaoqin_ticket").delete()
    ItemTemplate.objects.update_or_create(
        key="equip_jiguanxiong",
        defaults={
            "name": "机关熊",
            "effect_type": "equip_device",
            "rarity": "green",
            "price": 2000,
            "storage_space": 75,
            "tradeable": True,
            "image": "items/keep_equip_jiguanxiong.webp",
            "effect_payload": {
                "troop_stat_bonus": {"quan": {"attack_pct": 0.005}},
                "required_level": 15,
                "hp": 260,
                "force": 14,
                "defense": 6,
                "agility": 4,
            },
        },
    )
    ItemTemplate.objects.update_or_create(
        key="blueprint_jiguanxiong",
        defaults={
            "name": "机关熊图纸",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "green",
            "price": 1000,
            "storage_space": 50,
            "tradeable": True,
            "image": "items/keep_bp_jiguanxiong.webp",
        },
    )
    ItemTemplate.objects.update_or_create(
        key="guild_mechanism_blueprint_box_1",
        defaults={
            "name": "帮会机关兽图纸宝箱·初阶",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "rarity": "green",
            "is_usable": True,
            "effect_payload": {
                "random_item_groups": [
                    {
                        "chance": 1,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": "blueprint_jiguanxiong", "weight": 1}],
                    }
                ]
            },
        },
    )
    ItemTemplate.objects.update_or_create(
        key="guild_mechanism_blueprint_box_4",
        defaults={
            "name": "帮会机关兽图纸宝箱·珍藏",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "rarity": "purple",
            "is_usable": True,
            "effect_payload": {
                "random_item_groups": [
                    {
                        "chance": 1,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": "blueprint_taotieding", "weight": 1}],
                    }
                ]
            },
        },
    )
    MissionTemplate.objects.update_or_create(
        key="biwu_zhaoqin",
        defaults={
            "name": "比武招亲",
            "difficulty": MissionTemplate.Difficulty.JUNIOR,
            "entry_cost": {},
        },
    )

    guest_tpl, _ = GuestTemplate.objects.update_or_create(
        key="mig_0351_guest_tpl",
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
        force=88,
        intellect=40,
        defense_stat=73,
        agility=47,
        hp_bonus=260,
        current_hp=10000,
    )
    gear_tpl, _ = GearTemplate.objects.update_or_create(
        key="equip_jiguanxiong",
        defaults={
            "name": "机关熊",
            "slot": GearSlot.DEVICE,
            "rarity": GuestRarity.GREEN,
            "required_level": 15,
            "extra_stats": {"hp": 260, "force": 14, "defense": 6, "agility": 4},
        },
    )
    GearItem.objects.create(manor=manor, template=gear_tpl, guest=guest)

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.apply_jiguanxiong_purple_and_biwu_ticket(apps, schema)

    equip_item = ItemTemplate.objects.get(key="equip_jiguanxiong")
    assert (equip_item.rarity, equip_item.price, equip_item.storage_space) == ("purple", 16000, 150)
    assert equip_item.effect_payload["required_level"] == 50
    assert equip_item.effect_payload["troop_stat_bonus"] == {"quan": {"attack_pct": 0.015, "hp_pct": 0.01}}
    assert equip_item.image.name == "items/keep_equip_jiguanxiong.webp"

    bp_item = ItemTemplate.objects.get(key="blueprint_jiguanxiong")
    assert (bp_item.rarity, bp_item.price, bp_item.storage_space) == ("purple", 6000, 125)
    assert bp_item.image.name == "items/keep_bp_jiguanxiong.webp"

    box1 = ItemTemplate.objects.get(key="guild_mechanism_blueprint_box_1")
    box4 = ItemTemplate.objects.get(key="guild_mechanism_blueprint_box_4")
    assert "blueprint_jiguanxiong" not in reward_item_keys(box1.effect_payload)
    assert "blueprint_jiguanxiong" in reward_item_keys(box4.effect_payload)

    ticket = ItemTemplate.objects.get(key="biwu_zhaoqin_ticket")
    assert ticket.name == "比武招亲门票"
    assert (ticket.rarity, ticket.price, ticket.storage_space, ticket.tradeable) == ("blue", 1000, 10, True)
    assert ticket.image.name.startswith("items/")

    biwu = MissionTemplate.objects.get(key="biwu_zhaoqin")
    assert biwu.entry_cost == {"biwu_zhaoqin_ticket": 1}

    gear_tpl.refresh_from_db()
    assert (gear_tpl.rarity, gear_tpl.required_level) == ("purple", 50)
    assert gear_tpl.extra_stats == {"hp": 390, "force": 26, "defense": 13, "agility": 7}

    guest.refresh_from_db()
    assert guest.force == 88 + (26 - 14)
    assert guest.defense_stat == 73 + (13 - 6)
    assert guest.agility == 47 + (7 - 4)
    assert guest.hp_bonus == 390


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


@pytest.mark.django_db
def test_migration_0342_syncs_green_device_blueprint_and_taotieding_prices_and_fruit_synthesis(
    django_user_model, monkeypatch
):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.services.buildings import forge as forge_service
    from gameplay.services.buildings import forge_blueprints
    from gameplay.services.inventory.core import add_items_to_inventory_locked
    from gameplay.services.manor.core import ensure_manor

    migration = import_module("gameplay.migrations.0342_sync_device_blueprint_and_taotieding_prices")
    for key in ("blueprint_xiaoxingjiguanshu", "blueprint_tongchanjiguan", "blueprint_jiguanxiong"):
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={"name": key, "effect_type": ItemTemplate.EffectType.TOOL, "rarity": "green", "price": 18000},
        )
    ItemTemplate.objects.update_or_create(
        key="equip_taotieding",
        defaults={"name": "饕餮鼎", "effect_type": "equip_device", "rarity": "purple", "price": 0},
    )
    ItemTemplate.objects.update_or_create(
        key="affix_force__equip_taotieding",
        defaults={"name": "勇武·饕餮鼎", "effect_type": "equip_device", "rarity": "purple", "price": 0},
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.sync_device_blueprint_and_taotieding_prices(apps, schema)

    for key in ("blueprint_xiaoxingjiguanshu", "blueprint_tongchanjiguan", "blueprint_jiguanxiong"):
        assert ItemTemplate.objects.get(key=key).price == 1000
    assert ItemTemplate.objects.get(key="equip_taotieding").price == 16000
    assert ItemTemplate.objects.get(key="affix_force__equip_taotieding").price == 16000

    # 验证绿色机关兽合成真实要求并扣除 20 个经验桃子
    user = django_user_model.objects.create_user(username="mig_0342_synth_tester")
    manor = ensure_manor(user)
    recipe_index = forge_blueprints.build_blueprint_recipe_index(forge_service.load_forge_blueprint_config())
    recipe = recipe_index["blueprint_xiaoxingjiguanshu"]
    assert recipe["costs"]["experience_peach"] == 20
    assert recipe_index["blueprint_jixiemao"]["costs"]["experience_pineapple"] == 30
    assert recipe_index["blueprint_taotieding"]["costs"]["experience_watermelon"] == 50
    assert recipe_index["blueprint_feiyuan"]["costs"]["experience_watermelon"] == 60
    assert recipe_index["blueprint_chixiaojifeng"]["costs"]["experience_watermelon"] == 60
    assert recipe_index["blueprint_mojiajiguanren"]["costs"]["experience_watermelon"] == 60

    monkeypatch.setattr(forge_blueprints.technology_service, "get_player_technology_level", lambda *_: 10)
    needed_keys = {"blueprint_xiaoxingjiguanshu", "equip_xiaoxingjiguanshu", *recipe["costs"].keys()}
    for item_key in needed_keys:
        if not ItemTemplate.objects.filter(key=item_key).exists():
            eff = "equip_device" if item_key.startswith("equip_") else ItemTemplate.EffectType.RESOURCE
            ItemTemplate.objects.create(key=item_key, name=item_key, effect_type=eff, rarity="green")

    from django.db import transaction

    with transaction.atomic():
        add_items_to_inventory_locked(
            manor,
            {"blueprint_xiaoxingjiguanshu": 1, **{k: v for k, v in recipe["costs"].items() if k != "experience_peach"}},
        )
        add_items_to_inventory_locked(manor, {"experience_peach": 19})

    from core.exceptions import ForgeOperationError

    with pytest.raises(ForgeOperationError, match="不足"):
        forge_blueprints.synthesize_equipment_with_blueprint(
            manor, "blueprint_xiaoxingjiguanshu", 1, recipe_index=recipe_index
        )

    with transaction.atomic():
        add_items_to_inventory_locked(manor, {"experience_peach": 1})

    result = forge_blueprints.synthesize_equipment_with_blueprint(
        manor, "blueprint_xiaoxingjiguanshu", 1, recipe_index=recipe_index
    )
    assert result["result_key"] == "equip_xiaoxingjiguanshu"
    assert not InventoryItem.objects.filter(manor=manor, template__key="experience_peach", quantity__gt=0).exists()


@pytest.mark.django_db
def test_migration_0394_rebalances_junior_missions_and_chests_idempotently():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate, MissionTemplate

    migration = import_module("gameplay.migrations.0394_rebalance_junior_missions_and_chests")

    for key, fields in migration.PREVIOUS_MISSION_UPDATES.items():
        defaults = {"name": key, "difficulty": MissionTemplate.Difficulty.JUNIOR, **fields}
        MissionTemplate.objects.update_or_create(key=key, defaults=defaults)

    unrelated = MissionTemplate.objects.create(
        key="unrelated_0394_mission",
        name="保留任务",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
        enemy_technology={"level": 1, "guest_level": 5, "guest_bonus": 0.0},
    )

    jy_chest, _ = ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_jingyanggang",
        defaults={
            "name": "景阳冈宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "is_usable": True,
            "effect_payload": {
                "item_rewards": [{"item_key": "zhixuesan", "min_quantity": 2, "max_quantity": 2}],
                "random_item_groups": [
                    {
                        "label": "jingyang_equipment_pool",
                        "chance": 0.6,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": "equip_caomao", "weight": 1}],
                    },
                    {
                        "label": "木甲犀图纸",
                        "chance": 0.25,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": "blueprint_mujiaxi", "weight": 1}],
                    },
                ],
            },
        },
    )
    qx_chest, _ = ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_qiuxi_duan_queqiao",
        defaults={
            "name": "望川鹊影宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "is_usable": True,
            "effect_payload": {
                "item_rewards": [{"item_key": "zhixuesan", "min_quantity": 2, "max_quantity": 2}],
                "random_item_groups": [
                    {
                        "label": "niulang_guest_card",
                        "chance": 0.1,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": "niulang_guest_card", "weight": 1}],
                    }
                ],
            },
        },
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.apply_junior_missions_and_chests(apps, schema)

    for key, fields in migration.MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, value in fields.items():
            assert getattr(mission, field) == value

    unrelated.refresh_from_db()
    assert unrelated.enemy_technology == {"level": 1, "guest_level": 5, "guest_bonus": 0.0}

    jy_chest.refresh_from_db()
    assert "blueprint_mujiaxi" not in reward_item_keys(jy_chest.effect_payload)
    assert "equip_caomao" in reward_item_keys(jy_chest.effect_payload)

    qx_chest.refresh_from_db()
    qx_groups = {g["label"]: g for g in qx_chest.effect_payload["random_item_groups"]}
    assert set(qx_groups) == {"niulang_guest_card", "fangdajing", "recruitment_speedup_card"}
    assert qx_groups["fangdajing"] == {
        "label": "fangdajing",
        "chance": 0.2,
        "min_quantity": 1,
        "max_quantity": 2,
        "choices": [{"item_key": "fangdajing", "weight": 1}],
    }
    assert qx_groups["recruitment_speedup_card"] == {
        "label": "recruitment_speedup_card",
        "chance": 0.1,
        "min_quantity": 1,
        "max_quantity": 1,
        "choices": [{"item_key": "recruitment_speedup_card", "weight": 1}],
    }

    for _ in range(2):
        migration.revert_junior_missions_and_chests(apps, schema)

    for key, fields in migration.PREVIOUS_MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, value in fields.items():
            assert getattr(mission, field) == value

    jy_chest.refresh_from_db()
    jy_bp_groups = [g for g in jy_chest.effect_payload["random_item_groups"] if g["label"] == "木甲犀图纸"]
    assert len(jy_bp_groups) == 1
    assert jy_bp_groups[0]["chance"] == 0.25

    qx_chest.refresh_from_db()
    assert [g["label"] for g in qx_chest.effect_payload["random_item_groups"]] == ["niulang_guest_card"]
