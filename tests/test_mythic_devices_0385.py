"""10 件新增器械（机关犬/木甲犀/指南车/铁臂螳螂/睚眦/毕方/穷奇/霸下/白泽/朱厌）配置、平衡、战斗光环与 0385 迁移回归测试。"""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import FileSystemStorage
from django.db import connection, transaction
from PIL import Image

from battle.combatants_pkg.troop_device_bonuses import (
    ALLOWED_TROOP_CLASSES,
    MAX_EFFECTIVE_COPIES_PER_TEMPLATE,
    build_troop_device_bonus_summary,
)
from core.game_data.equipment_value import DEFENSE_HP_PER_POINT, item_power
from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services import luanwu_shop
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings import forge_blueprints
from gameplay.services.inventory.core import add_items_to_inventory_locked
from gameplay.services.manor.core import ensure_manor
from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestArchetype, GuestRarity, GuestTemplate
from tests.mission_reward_content_helpers import assert_random_group_contract, mission_reward_payload, reward_item_keys

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
migration_0385 = import_module("gameplay.migrations.0385_mythic_devices_and_blueprints")


def _load_yaml(relative_path: str) -> dict:
    return yaml.safe_load((DATA_DIR / relative_path).read_text(encoding="utf-8"))


def test_new_mythic_devices_yaml_assets_budgets_and_troop_balance_contracts() -> None:
    items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")
    recipes = {row["blueprint_key"]: row for row in _load_yaml("forge_blueprints.yaml")["recipes"]}
    missions = {row["key"]: row for row in _load_yaml("mission_templates.yaml")["missions"]}
    guild_rules = _load_yaml("guild_rules.yaml")
    coop_rules = _load_yaml("arena_coop_rules.yaml")
    auction_cfg = _load_yaml("auction_items.yaml")

    expected_meta = {
        "equip_jiguanquan": ("机关犬", "green", 2000, 75, 1000, 50, 6, 12, (820.0, 1000.0)),
        "equip_mujiaxi": ("木甲犀", "green", 2000, 75, 1000, 50, 6, 18, (940.0, 1140.0)),
        "equip_zhinanche": ("指南车", "blue", 6000, 100, 2000, 75, 8, 35, (1250.0, 1520.0)),
        "equip_tiebitanglang": ("铁臂螳螂", "blue", 6000, 100, 2000, 75, 8, 35, (1250.0, 1520.0)),
        "equip_yazi": ("睚眦", "purple", 16000, 150, 6000, 125, 10, 50, (1750.0, 2150.0)),
        "equip_bifang": ("毕方", "purple", 16000, 150, 6000, 125, 10, 55, (1950.0, 2320.0)),
        "equip_qiongqi": ("穷奇", "orange", 52000, 200, 20000, 200, 10, 70, (2150.0, 2500.0)),
        "equip_baxia": ("霸下", "orange", 52000, 200, 20000, 200, 10, 70, (2350.0, 2800.0)),
        "equip_baize": ("白泽", "orange", 52000, 200, 20000, 200, 10, 75, (2350.0, 2800.0)),
        "equip_zhuyan": ("朱厌", "orange", 52000, 200, 20000, 200, 10, 80, (2400.0, 2850.0)),
    }

    # 1. 10 件器械 + 10 张图纸模板、图标文件、配方与静态预算契约
    for equip_key, (
        name,
        rarity,
        price,
        space,
        bp_price,
        bp_space,
        forging_lv,
        req_lv,
        score_band,
    ) in expected_meta.items():
        bp_key = equip_key.replace("equip_", "blueprint_", 1)
        equip = items[equip_key]
        assert equip["name"] == name
        assert equip["effect_type"] == "equip_device"
        assert equip["category"] == "equipment"
        assert equip["subcategory"] == "equip_device"
        assert equip["rarity"] == rarity
        assert equip["tradeable"] is True
        assert equip["price"] == price
        assert equip["storage_space"] == space
        assert equip["image"] == f"{equip_key}.png"
        # 基础四维/等级沿用 0385 基准，troop_stat_bonus 已在 0393 按兵种特点与防御折价补偿逐件调优。
        expected_bonuses_0393 = {
            "equip_jiguanquan": {"dao": {"attack_pct": 0.008}},
            "equip_mujiaxi": {"qiang": {"hp_pct": 0.005, "defense_pct": 0.015}},
            "equip_zhinanche": {tc: {"defense_pct": 0.015, "hp_pct": 0.005} for tc in migration_0385.ALL_TROOP_CLASSES},
            "equip_tiebitanglang": {"jian": {"hp_pct": 0.015}},
            "equip_yazi": {"dao": {"attack_pct": 0.02, "defense_pct": 0.01, "hp_pct": 0.008}},
            "equip_bifang": {"gong": {"attack_pct": 0.02, "hp_pct": 0.01}},
            "equip_qiongqi": {"dao": {"attack_pct": 0.045}},
            "equip_baxia": {"qiang": {"attack_pct": 0.015, "defense_pct": 0.04, "hp_pct": 0.02}},
            "equip_baize": {"jian": {"attack_pct": 0.03, "defense_pct": 0.02, "hp_pct": 0.01}},
            "equip_zhuyan": {"quan": {"attack_pct": 0.01, "defense_pct": 0.04, "hp_pct": 0.02}},
        }
        expected_payload = {
            **migration_0385.EQUIPMENT_PAYLOADS[equip_key],
            "troop_stat_bonus": expected_bonuses_0393[equip_key],
        }
        assert equip["effect_payload"] == expected_payload
        assert equip["effect_payload"]["required_level"] == req_lv

        score = item_power(equip["effect_payload"], archetype="neutral", stage=None)
        assert score_band[0] <= score <= score_band[1], (equip_key, score)

        bp = items[bp_key]
        assert bp["name"] == f"{name}图纸"
        assert bp["effect_type"] == "tool"
        assert bp["category"] == "blueprint_fragment"
        assert bp["subcategory"] == "forge_blueprint"
        assert bp["rarity"] == rarity
        assert bp["tradeable"] is True
        assert bp["price"] == bp_price
        assert bp["storage_space"] == bp_space
        assert bp["is_usable"] is False
        assert bp["image"] == f"{bp_key}.png"

        for img_name in (equip["image"], bp["image"]):
            img_path = DATA_DIR / "images" / "items" / img_name
            assert img_path.is_file(), img_path
            with Image.open(img_path) as image:
                image.verify()

        recipe = recipes[bp_key]
        assert recipe["result_item_key"] == equip_key
        assert recipe["required_forging"] == forging_lv
        assert recipe["quantity_out"] == 1

    # 2. 终局橙器械反膨胀校验：新橙不碾压 Lv80 墨家机关人（武/综合）与 Lv65 飞鸢（文/运势）
    mojia_mil = item_power(items["equip_mojiajiguanren"]["effect_payload"], archetype="military", stage="late")
    feiyuan_civ = item_power(items["equip_feiyuan"]["effect_payload"], archetype="civil", stage="late")
    for orange_key in ("equip_qiongqi", "equip_baxia", "equip_baize", "equip_zhuyan"):
        payload = items[orange_key]["effect_payload"]
        assert item_power(payload, archetype="military", stage="late") < mojia_mil, orange_key
        assert item_power(payload, archetype="civil", stage="late") < feiyuan_civ, orange_key
        # 不侵占全局 effective_hp（现有 Top3 门槛 910）与 luck（现有 Top3 门槛 18）
        ehp = int(payload.get("hp", 0)) + int(payload.get("defense", 0)) * int(DEFENSE_HP_PER_POINT)
        assert ehp <= 910, (orange_key, ehp)
        assert int(payload.get("luck", 0)) <= 16, orange_key

    # 3. 28 件器械在五大战斗兵种上的理论满配光环均衡校验（按真实满科技 1000 兵力 TvT 减伤公式评估，极差 <= 5%）
    import math

    from battle.combat_math import TROOP_DEFENSE_SQRT_DIVISOR
    from battle.simulation.constants import DEFAULT_DEFENSE_CONSTANT, HARDCAP
    from battle.simulation.damage_calculation import _apply_softcap

    troops_by_key = {row["key"]: row for row in _load_yaml("troop_templates.yaml")["troops"]}
    top_troop_specs = {
        "dao": ("dao_sheng", 1.0, 1.0, 1.0),
        "qiang": ("qiang_wang", 1.0, 1.0, 1.0),
        "jian": ("jian_sheng", 1.0, 1.0, 1.0),
        "quan": ("quan_sheng", 1.5, 1.0, 1.5),
        "gong": ("arrow_god", 1.0, 1.0, 1.0),
    }
    all_devices = [row for row in items.values() if row.get("effect_type") == "equip_device"]
    assert len(all_devices) == 28
    eff_totals_by_class: dict[str, float] = {}
    for tc, (troop_key, atk_tech, def_tech, hp_tech) in top_troop_specs.items():
        stat_totals: dict[str, float] = defaultdict(float)
        for dev in all_devices:
            tsb = (dev["effect_payload"].get("troop_stat_bonus") or {}).get(tc) or {}
            for st in ("attack_pct", "defense_pct", "hp_pct"):
                stat_totals[st] += float(tsb.get(st, 0.0)) * MAX_EFFECTIVE_COPIES_PER_TEMPLATE
        troop = troops_by_key[troop_key]
        base_def = troop["base_defense"] * (1.0 + def_tech)

        def _tvt_power(atk_pct: float, def_pct: float, hp_pct: float, _troop=troop, _base_def=base_def) -> float:
            atk = _troop["base_attack"] * (1.0 + atk_tech) * (1.0 + atk_pct)
            hp = _troop["base_hp"] * (1.0 + hp_tech) * (1.0 + hp_pct)
            eff_def = _base_def * (1.0 + def_pct) * max(1.0, math.sqrt(1000) / TROOP_DEFENSE_SQRT_DIVISOR)
            dr = min(HARDCAP, _apply_softcap(eff_def / (eff_def + DEFAULT_DEFENSE_CONSTANT)))
            return atk * hp / (1.0 - dr)

        eff_totals_by_class[tc] = round(
            _tvt_power(stat_totals["attack_pct"], stat_totals["defense_pct"], stat_totals["hp_pct"])
            / _tvt_power(0.0, 0.0, 0.0),
            6,
        )
        assert stat_totals["attack_pct"] <= 0.60 + 1e-9, (tc, stat_totals)
    assert (
        max(eff_totals_by_class.values()) / min(eff_totals_by_class.values()) - 1.0 <= 0.05 + 1e-9
    ), eff_totals_by_class

    # 4. 个人任务宝箱投放契约
    assert_random_group_contract(
        mission_reward_payload(missions["jiguanshou_chuxian"], items),
        {
            "blueprint_tongchanjiguan": 5,
            "blueprint_xiaoxingjiguanshu": 5,
            "blueprint_jiguanquan": 5,
            "blueprint_mujiaxi": 5,
            "blueprint_jixiemao": 4,
        },
        quantity=1,
    )
    assert_random_group_contract(
        mission_reward_payload(missions["wulongshan"], items), {"blueprint_jiguanquan": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["jingyanggang"], items), {"blueprint_mujiaxi": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["shanhaiguan"], items), {"blueprint_zhinanche": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["shiren_daochang"], items), {"blueprint_tiebitanglang": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["zhuiji_manzu"], items), {"blueprint_yazi": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["guandu_zhizhan"], items), {"blueprint_bifang": 1}, quantity=1
    )
    assert_random_group_contract(
        mission_reward_payload(missions["tiangong_weicheng"], items),
        {"blueprint_qiongqi": 1, "blueprint_baxia": 1},
        quantity=1,
    )
    assert_random_group_contract(
        mission_reward_payload(missions["shier_xianyin"], items),
        {"blueprint_baize": 1, "blueprint_zhuyan": 1},
        quantity=1,
    )

    # 5. 帮会机关兽图纸宝箱 1~5 阶严格维持 100% / 90:10 比例且覆盖全部新图纸
    expected_box_odds = [
        ("guild_mechanism_blueprint_box_1", {"green": Fraction(1)}, {"blueprint_jiguanquan", "blueprint_mujiaxi"}),
        (
            "guild_mechanism_blueprint_box_2",
            {"green": Fraction(9, 10), "blue": Fraction(1, 10)},
            {"blueprint_jiguanquan", "blueprint_mujiaxi", "blueprint_zhinanche", "blueprint_tiebitanglang"},
        ),
        (
            "guild_mechanism_blueprint_box_3",
            {"blue": Fraction(9, 10), "purple": Fraction(1, 10)},
            {"blueprint_zhinanche", "blueprint_tiebitanglang", "blueprint_yazi", "blueprint_bifang"},
        ),
        ("guild_mechanism_blueprint_box_4", {"purple": Fraction(1)}, {"blueprint_yazi", "blueprint_bifang"}),
        (
            "guild_mechanism_blueprint_box_5",
            {"purple": Fraction(9, 10), "orange": Fraction(1, 10)},
            {
                "blueprint_yazi",
                "blueprint_bifang",
                "blueprint_qiongqi",
                "blueprint_baxia",
                "blueprint_baize",
                "blueprint_zhuyan",
            },
        ),
    ]
    for box_key, expected_odds, required_keys in expected_box_odds:
        choices = items[box_key]["effect_payload"]["random_item_groups"][0]["choices"]
        total_w = sum(c["weight"] for c in choices)
        by_rar: dict[str, int] = {}
        for c in choices:
            r = items[c["item_key"]]["rarity"]
            by_rar[r] = by_rar.get(r, 0) + c["weight"]
        assert {r: Fraction(w, total_w) for r, w in by_rar.items()} == expected_odds, box_key
        assert required_keys <= {c["item_key"] for c in choices}, box_key

    # 6. 帮会橙图池、协作竞技场与拍卖行稀缺轮换池权重守恒
    orange_bps = {
        "blueprint_feiyuan",
        "blueprint_chixiaojifeng",
        "blueprint_mojiajiguanren",
        "blueprint_qiongqi",
        "blueprint_baxia",
        "blueprint_baize",
        "blueprint_zhuyan",
    }
    assert set(guild_rules["blueprint_rewards"]["choices"]["orange"]) == orange_bps
    assert {row["item_key"] for row in coop_rules["rare_drop"]["item_choices"]} == orange_bps

    rare_items = [row for row in auction_cfg["items"] if row.get("pool") == "rare_rotation" and row.get("enabled")]
    bp_rare_weight = sum(row["weight"] for row in rare_items if row["item_key"].startswith("blueprint_"))
    book_rare_weight = sum(row["weight"] for row in rare_items if row["item_key"].startswith("book_"))
    assert orange_bps <= {row["item_key"] for row in rare_items}
    assert (bp_rare_weight, book_rare_weight) == (8, 6)


@pytest.mark.django_db
def test_migration_0385_idempotent_forge_luanwu_and_battle_aura_integration(
    django_user_model, tmp_path, monkeypatch
) -> None:
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0385, "default_storage", storage)

    # 清理初始化迁移已写入的新模板，模拟 0385 首次执行 + 二次幂等重入
    GearTemplate.objects.filter(key__in=migration_0385.NEW_EQUIPMENT_KEYS).delete()
    ItemTemplate.objects.filter(key__in=migration_0385.NEW_ITEM_KEYS).delete()

    # 预置待同步宝箱（带线上图标路径），验证迁移不覆盖宝箱原图
    for chest_key in migration_0385.UPDATED_CHEST_KEYS:
        ItemTemplate.objects.update_or_create(
            key=chest_key,
            defaults={
                "name": chest_key,
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "rarity": "purple",
                "is_usable": True,
                "image": f"items/keep_0385_{chest_key}.webp",
                "effect_payload": {"random_item_groups": [{"chance": 1, "choices": []}]},
            },
        )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0385.apply_mythic_devices_and_blueprints(apps, schema)

    # 验证 20 个新模板、WebP 图标和 10 个 GearTemplate 完整写入
    for key in migration_0385.NEW_ITEM_KEYS:
        tpl = ItemTemplate.objects.get(key=key)
        assert tpl.image.name.startswith("items/") and tpl.image.name.endswith(".webp")
        with storage.open(tpl.image.name, "rb") as stream, Image.open(stream) as img:
            assert img.format == "WEBP"
            img.verify()

    expected_bonuses_0393 = {
        "equip_jiguanquan": {"dao": {"attack_pct": 0.008}},
        "equip_mujiaxi": {"qiang": {"hp_pct": 0.005, "defense_pct": 0.015}},
        "equip_zhinanche": {tc: {"defense_pct": 0.015, "hp_pct": 0.005} for tc in migration_0385.ALL_TROOP_CLASSES},
        "equip_tiebitanglang": {"jian": {"hp_pct": 0.015}},
        "equip_yazi": {"dao": {"attack_pct": 0.02, "defense_pct": 0.01, "hp_pct": 0.008}},
        "equip_bifang": {"gong": {"attack_pct": 0.02, "hp_pct": 0.01}},
        "equip_qiongqi": {"dao": {"attack_pct": 0.045}},
        "equip_baxia": {"qiang": {"attack_pct": 0.015, "defense_pct": 0.04, "hp_pct": 0.02}},
        "equip_baize": {"jian": {"attack_pct": 0.03, "defense_pct": 0.02, "hp_pct": 0.01}},
        "equip_zhuyan": {"quan": {"attack_pct": 0.01, "defense_pct": 0.04, "hp_pct": 0.02}},
    }
    for equip_key in migration_0385.NEW_EQUIPMENT_KEYS:
        item_tpl = ItemTemplate.objects.get(key=equip_key)
        expected_base = migration_0385.EQUIPMENT_PAYLOADS[equip_key]
        expected_payload = {
            **expected_base,
            "troop_stat_bonus": expected_bonuses_0393[equip_key],
        }
        assert item_tpl.effect_payload == expected_payload
        gear_tpl = GearTemplate.objects.get(key=equip_key)
        assert gear_tpl.slot == GearSlot.DEVICE
        assert gear_tpl.required_level == expected_base["required_level"]

    for chest_key in migration_0385.UPDATED_CHEST_KEYS:
        chest = ItemTemplate.objects.get(key=chest_key)
        assert chest.image.name == f"items/keep_0385_{chest_key}.webp"
        assert reward_item_keys(chest.effect_payload)

    # 补齐其余图纸关联模板以验证乱舞商城动态池与铁匠铺合成闭环
    catalog_items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")
    forge_config = forge_service.load_forge_blueprint_config()
    for recipe_entry in forge_config["recipes"]:
        for tpl_key in (recipe_entry["blueprint_key"], recipe_entry["result_item_key"]):
            if tpl_key in migration_0385.NEW_ITEM_KEYS:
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
    forge_service.clear_forge_blueprint_cache()
    buckets = luanwu_shop._get_device_blueprint_buckets()
    assert {"blueprint_jiguanquan", "blueprint_mujiaxi"} <= set(buckets.get("green", []))
    assert {"blueprint_zhinanche", "blueprint_tiebitanglang"} <= set(buckets.get("blue", []))
    assert {"blueprint_yazi", "blueprint_bifang"} <= set(buckets.get("purple", []))
    assert "orange" not in buckets

    # 验证代表性新图纸（指南车、穷奇）在铁匠铺正常打造
    user = django_user_model.objects.create_user(username="mythic_device_forge_tester")
    manor = ensure_manor(user)
    recipe_index = forge_blueprints.build_blueprint_recipe_index(forge_config)
    monkeypatch.setattr(forge_blueprints.technology_service, "get_player_technology_level", lambda *_: 10)
    for bp_key, equip_key in (("blueprint_zhinanche", "equip_zhinanche"), ("blueprint_qiongqi", "equip_qiongqi")):
        recipe = recipe_index[bp_key]
        for cost_key in recipe["costs"]:
            entry = catalog_items[cost_key]
            ItemTemplate.objects.get_or_create(
                key=cost_key,
                defaults={"name": entry["name"], "effect_type": entry["effect_type"], "rarity": entry["rarity"]},
            )
        with transaction.atomic():
            add_items_to_inventory_locked(manor, {bp_key: 1, **recipe["costs"]})
        forge_blueprints.synthesize_equipment_with_blueprint(manor, bp_key, 1, recipe_index=recipe_index)
        assert not InventoryItem.objects.filter(manor=manor, template__key=bp_key, quantity__gt=0).exists()
        assert InventoryItem.objects.filter(
            manor=manor,
            template__effect_type="equip_device",
            quantity__gt=0,
        ).exists()

    # 验证战斗全队兵种光环结算：指南车全通用防御（含嗜血铁骑）+ 穷奇刀攻 + 同模板5份上限
    guest_tpl = GuestTemplate.objects.create(
        key="mythic_device_aura_tester_tpl",
        name="演武测试将",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.ORANGE,
        base_attack=120,
        base_intellect=100,
        base_defense=100,
        base_agility=90,
        base_luck=80,
        base_hp=1600,
        default_gender="unknown",
        default_morality=50,
    )
    guests = [
        Guest.objects.create(
            manor=manor,
            template=guest_tpl,
            level=80,
            force=150,
            intellect=100,
            defense_stat=120,
            agility=100,
            luck=80,
            current_hp=8000,
        )
        for _ in range(6)
    ]
    zhinanche_gear = GearTemplate.objects.get(key="equip_zhinanche")
    qiongqi_gear = GearTemplate.objects.get(key="equip_qiongqi")
    for g in guests:
        GearItem.objects.create(manor=manor, guest=g, template=zhinanche_gear)
        GearItem.objects.create(manor=manor, guest=g, template=qiongqi_gear)

    summary = build_troop_device_bonus_summary(guests)
    # 6 名门客穿戴同款，严格封顶 5 份：指南车全军防 +7.5% / 全军血 +2.5%，穷奇刀攻 +22.5%
    assert summary.all_troop_bonuses == {
        "defense": {"flat": 0, "pct": 0.075},
        "hp": {"flat": 0, "pct": 0.025},
    }
    assert summary.bonuses["dao"]["attack"]["pct"] == pytest.approx(0.225)
    for tc in ALLOWED_TROOP_CLASSES:
        assert summary.bonuses[tc]["defense"]["pct"] == pytest.approx(0.075)
        assert summary.bonuses[tc]["hp"]["pct"] == pytest.approx(0.025)
    by_key = {row["template_key"]: row for row in summary.devices}
    assert by_key["equip_zhinanche"]["equipped_count"] == 6
    assert by_key["equip_zhinanche"]["effective_count"] == 5
    assert by_key["equip_zhinanche"]["capped"] is True
