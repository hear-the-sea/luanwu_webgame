"""门客召唤卷轴降价、银库/粮仓前期提速曲线与迁移 0329 回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.constants import BUILDING_MAX_LEVELS, BuildingKeys
from gameplay.models import Building, BuildingType, ItemTemplate
from gameplay.services.manor.core import calculate_building_capacity, ensure_manor
from trade.services.shop_config import get_buy_price, reload_shop_config

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0329 = import_module("gameplay.migrations.0329_lower_guest_scroll_prices_and_boost_storage_curve")


def test_scroll_prices_in_yaml_match_0329_and_avoid_arbitrage():
    items = {entry["key"]: entry for entry in load_item_templates_payload((DATA / "item_templates.yaml"))["items"]}
    luanwu = {entry["key"]: entry for entry in yaml.safe_load((DATA / "luanwu_shop.yaml").read_text())["items"]}

    for key, (prev_price, new_price) in migration_0329.SCROLL_PRICE_UPDATES.items():
        assert new_price < prev_price
        assert items[key]["price"] == new_price

    # 非商铺掉落卷轴回收价保持不变
    assert items["hengjing_guest_scroll"]["price"] == 6_000_000
    assert items["lvbu_guest_scroll"]["price"] == 8_000_000
    assert items["zhaoyun_guest_scroll"]["price"] == 8_000_000
    assert items["diaochan_guest_scroll"]["price"] == 8_000_000

    # 乱武商城爱德华卷轴同步下调，单枚春秋币回收银两不高于旧基准明显套利
    assert luanwu["edward_blue_guest_scroll"]["price"] == 10
    assert luanwu["edward_purple_guest_scroll"]["price"] == 20
    assert items["edward_blue_guest_scroll"]["price"] // 10 == 200_000
    assert items["edward_purple_guest_scroll"]["price"] // 20 == 175_000


def test_storage_building_time_curves_preserve_total_budget_and_speed_up_early_levels():
    buildings = {
        entry["key"]: entry for entry in yaml.safe_load((DATA / "building_templates.yaml").read_text())["buildings"]
    }
    for key, (prev_curve, expected_curve) in migration_0329.BUILDING_TIME_CURVE_UPDATES.items():
        assert expected_curve > prev_curve
        cfg = buildings[key]
        assert cfg["time_curve"] == expected_curve
        bt = BuildingType(
            key=key,
            name=cfg["name"],
            base_upgrade_time=cfg["base_upgrade_time"],
            time_growth=cfg.get("time_growth", 1.25),
            upgrade_time_budget=cfg["upgrade_time_budget"],
            time_curve=cfg["time_curve"],
        )
        max_level = BUILDING_MAX_LEVELS[key]
        steps = [Building(building_type=bt, level=lv).next_level_duration() for lv in range(1, max_level)]
        assert sum(steps) == cfg["upgrade_time_budget"]
        assert all(steps[i] >= steps[i - 1] for i in range(1, len(steps)))
        if key in {"silver_vault", "granary", "tax_office", "bathhouse", "latrine", "jiadingfang"}:
            assert steps[0] < 7200, key

    for key, (prev_curve, expected_curve) in migration_0329.BUILDING_COST_CURVE_UPDATES.items():
        assert expected_curve > prev_curve
        cfg = buildings[key]
        assert cfg["cost_curve"] == expected_curve
        bt = BuildingType(
            key=key,
            name=cfg["name"],
            base_cost=cfg["base_cost"],
            cost_growth=cfg.get("cost_growth", 1.15),
            upgrade_cost_budget=cfg["upgrade_cost_budget"],
            cost_curve=cfg["cost_curve"],
        )
        max_level = BUILDING_MAX_LEVELS[key]
        for resource, budget in cfg["upgrade_cost_budget"].items():
            steps = [Building(building_type=bt, level=lv).next_level_cost()[resource] for lv in range(1, max_level)]
            assert sum(steps) == budget
            assert all(steps[i] >= steps[i - 1] for i in range(1, len(steps)))

    for key, (prev_budget, expected_budget) in migration_0329.BUILDING_COST_BUDGET_UPDATES.items():
        assert expected_budget["silver"] > prev_budget.get("silver", 0)
        cfg = buildings[key]
        assert cfg["upgrade_cost_budget"] == expected_budget
        bt = BuildingType(
            key=key,
            name=cfg["name"],
            base_cost=cfg["base_cost"],
            cost_growth=cfg.get("cost_growth", 1.15),
            upgrade_cost_budget=cfg["upgrade_cost_budget"],
            cost_curve=cfg["cost_curve"],
        )
        max_level = BUILDING_MAX_LEVELS[key]
        for resource, budget in expected_budget.items():
            steps = [Building(building_type=bt, level=lv).next_level_cost()[resource] for lv in range(1, max_level)]
            assert sum(steps) == budget
            assert all(steps[i] >= steps[i - 1] for i in range(1, len(steps)))
            cap_limit = 40_000_000 if resource == "silver" else 10_500_000
            assert steps[-1] <= cap_limit, (key, resource, steps[-1])

    # 铁匠铺粮食预算保持不变；家丁房切换为预算曲线
    assert buildings["forge"]["upgrade_cost_budget"] == {"grain": 1_000_000, "silver": 2_500_000}
    assert buildings["jiadingfang"]["upgrade_cost_budget"] == {"silver": 8_000_000}
    assert buildings["jiadingfang"]["cost_curve"] == 1.40

    # 稳妥档不改动聚贤庄/悠嘻宝塔/5级特殊建筑与农田时长曲线，其余 10 座建筑费用预算保持不变
    assert buildings["farm"]["time_curve"] == 1.10
    assert buildings["farm"]["cost_curve"] == 1.18
    assert buildings["juxianzhuang"]["time_curve"] == 1.10
    assert buildings["youxibaota"]["time_curve"] == 1.10
    assert buildings["granary"]["upgrade_cost_budget"] == {"silver": 5_000_000}
    assert buildings["tavern"]["upgrade_cost_budget"] == {"silver": 5_000_000}
    assert buildings["citang"]["upgrade_cost_budget"] == {"grain": 5_000_000, "silver": 10_000_000}
    assert buildings["jail"]["upgrade_cost_budget"] == {"grain": 6_666_667, "silver": 10_000_000}
    assert buildings["oath_grove"]["upgrade_cost_budget"] == {"grain": 6_666_667, "silver": 10_000_000}
    for exp_key in ("silver_vault", "treasury", "juxianzhuang", "youxibaota", "xiaoyao_shanzhuang"):
        assert "upgrade_cost_budget" not in buildings[exp_key]
    for special_key in ("citang", "jail", "oath_grove"):
        assert buildings[special_key]["time_curve"] == 1.03
        assert buildings[special_key]["cost_curve"] == 1.03


@pytest.mark.parametrize(
    "is_silver,building_key,expected_max,legacy_growth,expected_lv2",
    [
        (True, BuildingKeys.SILVER_VAULT, 40_000_000, 1.299657, 34_000),
        (False, BuildingKeys.GRANARY, 10_500_000, 1.3905, 36_000),
    ],
)
def test_storage_capacity_curve_boosts_early_levels_smoothly_and_preserves_endpoints(
    is_silver, building_key, expected_max, legacy_growth, expected_lv2
):
    max_level = BUILDING_MAX_LEVELS[building_key]
    assert calculate_building_capacity(0, is_silver_vault=is_silver) == 20_000
    assert calculate_building_capacity(1, is_silver_vault=is_silver) == 20_000
    assert calculate_building_capacity(2, is_silver_vault=is_silver) == expected_lv2
    assert calculate_building_capacity(max_level, is_silver_vault=is_silver) == expected_max

    values = [calculate_building_capacity(lv, is_silver_vault=is_silver) for lv in range(1, max_level + 1)]
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]

    # 每级容量与每级绝对增量均严格递增，且 lv2..max_level-1 全部高于旧指数曲线
    assert all(deltas[i] > deltas[i - 1] for i in range(1, len(deltas)))
    for lv in range(2, max_level):
        legacy = int(20_000 * (legacy_growth ** (lv - 1)))
        assert values[lv - 1] > legacy, (building_key, lv, values[lv - 1], legacy)

    # 与迁移内联计算函数严格一致
    for lv in range(1, max_level + 2):
        assert calculate_building_capacity(lv, is_silver_vault=is_silver) == migration_0329._new_capacity(
            lv, is_silver_vault=is_silver
        )

    # 超出满级外推保持严格递增
    assert calculate_building_capacity(max_level + 1, is_silver_vault=is_silver) > expected_max


@pytest.mark.django_db
def test_manor_calculated_capacity_delegates_and_migration_0329_roundtrips(django_user_model):
    schema = SimpleNamespace(connection=connection)

    # 准备卷轴旧价
    for key, (prev_price, _new_price) in migration_0329.SCROLL_PRICE_UPDATES.items():
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={"name": key, "effect_type": "tool", "price": prev_price, "tradeable": True},
        )
    unrelated, _ = ItemTemplate.objects.update_or_create(
        key="mig_0329_unrelated_scroll",
        defaults={"name": "保留卷轴", "effect_type": "tool", "price": 7_777_777},
    )

    all_building_keys = (
        set(migration_0329.BUILDING_TIME_CURVE_UPDATES)
        | set(migration_0329.BUILDING_COST_CURVE_UPDATES)
        | set(migration_0329.BUILDING_COST_BUDGET_UPDATES)
    )
    for bkey in sorted(all_building_keys):
        prev_tc = migration_0329.BUILDING_TIME_CURVE_UPDATES.get(bkey, (1.10, 1.10))[0]
        prev_cc = migration_0329.BUILDING_COST_CURVE_UPDATES.get(bkey, (1.40, 1.40))[0]
        default_budget = {"silver": 5_000_000} if bkey in {"granary", "tavern"} else {}
        prev_budget = deepcopy(
            migration_0329.BUILDING_COST_BUDGET_UPDATES.get(bkey, (default_budget, default_budget))[0]
        )
        BuildingType.objects.update_or_create(
            key=bkey,
            defaults={
                "name": bkey,
                "category": "storage",
                "resource_type": "silver",
                "time_curve": prev_tc,
                "cost_curve": prev_cc,
                "upgrade_cost_budget": prev_budget,
            },
        )
    silver_type = BuildingType.objects.get(key=BuildingKeys.SILVER_VAULT)
    granary_type = BuildingType.objects.get(key=BuildingKeys.GRANARY)

    early_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0329_early"))
    Building.objects.update_or_create(manor=early_manor, building_type=silver_type, defaults={"level": 10})
    Building.objects.update_or_create(manor=early_manor, building_type=granary_type, defaults={"level": 10})
    legacy_silver_10 = migration_0329._legacy_capacity(10, is_silver_vault=True)
    legacy_grain_10 = migration_0329._legacy_capacity(10, is_silver_vault=False)
    early_manor.silver_capacity = legacy_silver_10
    early_manor.grain_capacity = legacy_grain_10
    early_manor.save(update_fields=["silver_capacity", "grain_capacity"])

    # 已满级且带旧浮点零头（40,000,346 / 10,502,165）的庄园不得被扣减
    max_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0329_max"))
    Building.objects.update_or_create(manor=max_manor, building_type=silver_type, defaults={"level": 30})
    Building.objects.update_or_create(manor=max_manor, building_type=granary_type, defaults={"level": 20})
    max_manor.silver_capacity = 40_000_346
    max_manor.grain_capacity = 10_502_165
    max_manor.save(update_fields=["silver_capacity", "grain_capacity"])

    # 正向执行两次验证幂等性
    for _ in range(2):
        migration_0329.apply_scroll_prices_and_storage(apps, schema)

    reload_shop_config()
    assert get_buy_price("mawencai_guest_scroll") == 1_200_000
    assert get_buy_price("liangshanbo_guest_scroll") == 3_000_000
    assert get_buy_price("zhuyingtai_guest_scroll") == 6_000_000
    assert get_buy_price("xiaozhao_recruit_scroll") == 6_000_000
    assert get_buy_price("sengoku_oda_nobunaga_guest_scroll") == 9_000_000

    unrelated.refresh_from_db()
    assert unrelated.price == 7_777_777

    early_manor.refresh_from_db()
    assert early_manor.silver_capacity == early_manor.calculated_silver_capacity == 927_095
    assert early_manor.grain_capacity == early_manor.calculated_grain_capacity == 1_056_187

    for bkey, (_prev_tc, new_tc) in migration_0329.BUILDING_TIME_CURVE_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).time_curve == new_tc
    for bkey, (_prev_cc, new_cc) in migration_0329.BUILDING_COST_CURVE_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).cost_curve == new_cc
    for bkey, (_prev_budget, new_budget) in migration_0329.BUILDING_COST_BUDGET_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).upgrade_cost_budget == new_budget
    assert BuildingType.objects.get(key="granary").upgrade_cost_budget == {"silver": 5_000_000}
    assert BuildingType.objects.get(key="tavern").upgrade_cost_budget == {"silver": 5_000_000}

    max_manor.refresh_from_db()
    assert max_manor.silver_capacity == 40_000_346
    assert max_manor.grain_capacity == 10_502_165

    # 反向回滚恢复旧价与前期庄园旧容量，不动满级零头庄园
    migration_0329.revert_scroll_prices_and_storage(apps, schema)
    for key, (prev_price, _new_price) in migration_0329.SCROLL_PRICE_UPDATES.items():
        assert ItemTemplate.objects.get(key=key).price == prev_price

    early_manor.refresh_from_db()
    assert early_manor.silver_capacity == legacy_silver_10
    assert early_manor.grain_capacity == legacy_grain_10

    max_manor.refresh_from_db()
    assert max_manor.silver_capacity == 40_000_346
    assert max_manor.grain_capacity == 10_502_165

    for bkey, (prev_tc, _new_tc) in migration_0329.BUILDING_TIME_CURVE_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).time_curve == prev_tc
    for bkey, (prev_cc, _new_cc) in migration_0329.BUILDING_COST_CURVE_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).cost_curve == prev_cc
    for bkey, (prev_budget, _new_budget) in migration_0329.BUILDING_COST_BUDGET_UPDATES.items():
        assert BuildingType.objects.get(key=bkey).upgrade_cost_budget == prev_budget
    assert BuildingType.objects.get(key="granary").upgrade_cost_budget == {"silver": 5_000_000}
    assert BuildingType.objects.get(key="tavern").upgrade_cost_budget == {"silver": 5_000_000}
