"""护院装备自产经济闭环回归测试（冶炼坊、铁匠铺、商铺应急价与 0372 迁移）。"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.models import ItemTemplate

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
HORSE_KEYS = frozenset({"equip_zaohongma", "equip_huangbiaoma", "equip_dawanma"})


def test_smithy_metals_faster_and_non_inflationary():
    smithy = yaml.safe_load((DATA_DIR / "smithy_production.yaml").read_text(encoding="utf-8"))["production"]
    items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")

    assert smithy["tong"]["cost_type"] == "silver"
    assert smithy["tong"]["cost_amount"] == 15
    assert smithy["tong"]["base_duration"] == 30
    assert smithy["xi"]["cost_type"] == "tong"
    assert smithy["xi"]["cost_amount"] == 3
    assert smithy["xi"]["base_duration"] == 60
    assert smithy["tie"]["cost_type"] == "xi"
    assert smithy["tie"]["cost_amount"] == 3
    assert smithy["tie"]["base_duration"] == 90

    # 保持金属回收价不变，保护老玩家库存与任务宝箱价值。
    assert (items["tong"]["price"], items["xi"]["price"], items["tie"]["price"]) == (50, 150, 500)

    # 满级双队列（4x 吞吐）卖金属每小时净银不得失控印钞（严格低于 20,000/h）。
    tong_net_h = (50 - 15) * 3600 / (30 / 4)
    xi_chain = 3 * 30 + 60
    xi_net_h = (150 - 3 * 15) * 3600 / (xi_chain / 4)
    tie_chain = 3 * xi_chain + 90
    tie_net_h = (500 - 9 * 15) * 3600 / (tie_chain / 4)
    assert max(tong_net_h, xi_net_h, tie_net_h) < 20_000


def test_troop_gear_forge_tiers_aligned_and_self_craft_beats_shop():
    items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")
    troops = yaml.safe_load((DATA_DIR / "troop_templates.yaml").read_text(encoding="utf-8"))["troops"]
    forge = yaml.safe_load((DATA_DIR / "forge_equipment.yaml").read_text(encoding="utf-8"))["equipment"]
    shop = {
        row["item_key"]: row
        for row in yaml.safe_load((DATA_DIR / "shop_items.yaml").read_text(encoding="utf-8"))["items"]
    }

    expected_by_tier = {
        1: (1, 45, {"tong": 1}, 70, 300),
        2: (3, 75, {"xi": 1}, 210, 750),
        3: (5, 105, {"tie": 1}, 620, 1800),
        4: (7, 150, {"tie": 1, "xi": 1}, 820, 2800),
    }
    tech_to_tier = {1: 1, 3: 2, 5: 3, 7: 4}
    metal_prices = {"tong": items["tong"]["price"], "xi": items["xi"]["price"], "tie": items["tie"]["price"]}

    checked_keys: set[str] = set()
    for troop in troops:
        recruit = troop.get("recruit") or {}
        if recruit.get("guild_only"):
            continue
        tier = tech_to_tier.get(int(recruit.get("tech_level", 0)))
        if tier is None:
            continue
        req_lv, dur, mats, sell_price, buy_price = expected_by_tier[tier]
        for eq_key in recruit.get("equipment") or []:
            if eq_key in HORSE_KEYS:
                continue
            checked_keys.add(eq_key)
            cfg = forge[eq_key]
            assert cfg["required_forging"] == req_lv, eq_key
            assert cfg["base_duration"] == dur, eq_key
            assert cfg["materials"] == mats, eq_key

            mat_value = sum(metal_prices[k] * v for k, v in mats.items())
            shop_entry = shop[eq_key]
            assert shop_entry["price"] == sell_price, eq_key
            assert shop_entry["buy_price"] == buy_price, eq_key
            assert items[eq_key]["price"] == sell_price, eq_key
            # 成品回收价高于原料卖价（消灭倒挂），商铺直购价达到料价 3 倍以上（强激励自产与交易行流通）。
            assert sell_price > mat_value, eq_key
            assert buy_price >= mat_value * 3, eq_key
            assert sell_price < buy_price, eq_key

    assert len(checked_keys) == 32

    # 马匹与畜牧配置保持不变。
    assert (shop["equip_zaohongma"]["price"], shop["equip_zaohongma"]["buy_price"]) == (620, 1240)
    assert (shop["equip_huangbiaoma"]["price"], shop["equip_huangbiaoma"]["buy_price"]) == (976, 1952)
    assert (shop["equip_dawanma"]["price"], shop["equip_dawanma"]["buy_price"]) == (1500, 3000)


@pytest.mark.django_db
def test_migration_0372_syncs_and_reverts_troop_gear_prices_including_affix_variants():
    migration = importlib.import_module("gameplay.migrations.0372_rebalance_troop_gear_self_crafting_prices")
    items = load_item_templates_by_key(DATA_DIR / "item_templates.yaml")

    assert len(migration.TROOP_GEAR_PRICE_UPDATES) == 32
    for key, (_old_price, new_price) in migration.TROOP_GEAR_PRICE_UPDATES.items():
        assert items[key]["price"] == new_price

    base_tpl, _ = ItemTemplate.objects.update_or_create(
        key="equip_baihongkui",
        defaults={
            "name": "白虹盔",
            "effect_type": "equip_helmet",
            "rarity": "green",
            "price": 3000,
            "effect_payload": {"required_level": 10},
        },
    )
    affix_tpl, _ = ItemTemplate.objects.update_or_create(
        key="equip_baihongkui__affix_force",
        defaults={
            "name": "力量之白虹盔",
            "effect_type": "equip_helmet",
            "rarity": "green",
            "price": 3000,
            "effect_payload": {
                "required_level": 10,
                "equipment_base_key": "equip_baihongkui",
                "equipment_affix": "force",
            },
        },
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration.apply_troop_gear_prices(apps, schema_editor)
    base_tpl.refresh_from_db()
    affix_tpl.refresh_from_db()
    assert base_tpl.price == 820
    assert affix_tpl.price == 820

    migration.revert_troop_gear_prices(apps, schema_editor)
    base_tpl.refresh_from_db()
    affix_tpl.refresh_from_db()
    assert base_tpl.price == 3000
    assert affix_tpl.price == 3000

    migration.apply_troop_gear_prices(apps, schema_editor)
    base_tpl.refresh_from_db()
    affix_tpl.refresh_from_db()
    assert base_tpl.price == 820
    assert affix_tpl.price == 820
