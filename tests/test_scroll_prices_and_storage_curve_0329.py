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
migration_0343 = import_module("gameplay.migrations.0343_raise_granary_capacity_to_40m")
migration_0346 = import_module("gameplay.migrations.0346_normalize_legacy_max_silver_capacity_40m")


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
        assert key in buildings

    for key, (prev_curve, expected_curve) in migration_0329.BUILDING_COST_CURVE_UPDATES.items():
        assert expected_curve > prev_curve
        assert key in buildings

    for key, (prev_budget, expected_budget) in migration_0329.BUILDING_COST_BUDGET_UPDATES.items():
        assert expected_budget["silver"] > prev_budget.get("silver", 0)
        assert key in buildings

    # 现行全 22 座建筑均采用预算制，且单级费用不突破 4000 万上限、前中期起手耗时平滑
    for key, cfg in buildings.items():
        max_level = BUILDING_MAX_LEVELS[key]
        bt = BuildingType(
            key=key,
            name=cfg["name"],
            base_upgrade_time=cfg["base_upgrade_time"],
            upgrade_time_budget=cfg["upgrade_time_budget"],
            time_curve=cfg["time_curve"],
            base_cost=cfg["base_cost"],
            upgrade_cost_budget=cfg["upgrade_cost_budget"],
            cost_curve=cfg["cost_curve"],
        )
        time_steps = [Building(building_type=bt, level=lv).next_level_duration() for lv in range(1, max_level)]
        assert sum(time_steps) == cfg["upgrade_time_budget"], key
        assert all(time_steps[i] >= time_steps[i - 1] for i in range(1, len(time_steps))), key
        if key in {"silver_vault", "granary", "tax_office", "bathhouse", "latrine", "jiadingfang"}:
            assert time_steps[0] < 18_000, (key, time_steps[0])

        for resource, budget in cfg["upgrade_cost_budget"].items():
            cost_steps = [
                Building(building_type=bt, level=lv).next_level_cost()[resource] for lv in range(1, max_level)
            ]
            assert sum(cost_steps) == budget, (key, resource)
            assert all(cost_steps[i] >= cost_steps[i - 1] for i in range(1, len(cost_steps))), (key, resource)
            assert cost_steps[-1] <= 40_000_000, (key, resource, cost_steps[-1])


@pytest.mark.parametrize(
    "is_silver,building_key,expected_max,legacy_growth,expected_lv2",
    [
        (True, BuildingKeys.SILVER_VAULT, 40_000_000, 1.299657, 34_000),
        (False, BuildingKeys.GRANARY, 40_000_000, 1.3905, 36_000),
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

    # 与对应迁移内联计算函数严格一致；粮仓 3..20 级全部严格高于 0329 曲线
    for lv in range(1, max_level + 2):
        expected_migrated = (
            migration_0329._new_capacity(lv, is_silver_vault=True)
            if is_silver
            else migration_0343._new_granary_capacity(lv)
        )
        assert calculate_building_capacity(lv, is_silver_vault=is_silver) == expected_migrated
        if not is_silver and lv <= max_level:
            prev_0329 = migration_0329._new_capacity(lv, is_silver_vault=False)
            assert migration_0343._prev_granary_capacity(lv) == prev_0329
            if lv <= 2:
                assert expected_migrated == prev_0329
            else:
                assert expected_migrated > prev_0329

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
    assert early_manor.grain_capacity == 1_056_187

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


@pytest.mark.django_db
def test_manor_calculated_grain_capacity_and_migration_0343_roundtrips(django_user_model):
    schema = SimpleNamespace(connection=connection)
    granary_type, _ = BuildingType.objects.get_or_create(
        key=BuildingKeys.GRANARY,
        defaults={
            "name": "粮仓",
            "category": "storage",
            "resource_type": "grain",
        },
    )

    lv1_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0343_lv1"))
    Building.objects.update_or_create(manor=lv1_manor, building_type=granary_type, defaults={"level": 1})
    lv1_manor.grain_capacity = 20_000
    lv1_manor.save(update_fields=["grain_capacity"])

    lv2_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0343_lv2"))
    Building.objects.update_or_create(manor=lv2_manor, building_type=granary_type, defaults={"level": 2})
    lv2_manor.grain_capacity = 36_000
    lv2_manor.save(update_fields=["grain_capacity"])

    mid_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0343_lv10"))
    Building.objects.update_or_create(manor=mid_manor, building_type=granary_type, defaults={"level": 10})
    mid_manor.grain_capacity = migration_0329._new_capacity(10, is_silver_vault=False)
    mid_manor.save(update_fields=["grain_capacity"])

    # 已满级但保留历史旧零头 10,502,165 的庄园应平滑升到 40,000,000
    max_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0343_lv20"))
    Building.objects.update_or_create(manor=max_manor, building_type=granary_type, defaults={"level": 20})
    max_manor.grain_capacity = 10_502_165
    max_manor.save(update_fields=["grain_capacity"])

    # 已高于新上限的定制/异常高位庄园不得被扣减，也不受回滚影响
    custom_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0343_custom"))
    Building.objects.update_or_create(manor=custom_manor, building_type=granary_type, defaults={"level": 20})
    custom_manor.grain_capacity = 50_000_000
    custom_manor.save(update_fields=["grain_capacity"])

    # 正向执行两次验证幂等性
    for _ in range(2):
        migration_0343.apply_granary_capacity_40m(apps, schema)

    lv1_manor.refresh_from_db()
    lv2_manor.refresh_from_db()
    mid_manor.refresh_from_db()
    max_manor.refresh_from_db()
    custom_manor.refresh_from_db()

    assert lv1_manor.grain_capacity == lv1_manor.calculated_grain_capacity == 20_000
    assert lv2_manor.grain_capacity == lv2_manor.calculated_grain_capacity == 36_000
    assert mid_manor.grain_capacity == mid_manor.calculated_grain_capacity == 1_515_224
    assert max_manor.grain_capacity == max_manor.calculated_grain_capacity == 40_000_000
    assert custom_manor.grain_capacity == 50_000_000

    # 反向回滚恢复 0329 曲线，保留 1/2 级和定制高位庄园
    migration_0343.revert_granary_capacity_40m(apps, schema)
    lv1_manor.refresh_from_db()
    lv2_manor.refresh_from_db()
    mid_manor.refresh_from_db()
    max_manor.refresh_from_db()
    custom_manor.refresh_from_db()

    assert lv1_manor.grain_capacity == 20_000
    assert lv2_manor.grain_capacity == 36_000
    assert mid_manor.grain_capacity == 1_056_187
    assert max_manor.grain_capacity == 10_500_000
    assert custom_manor.grain_capacity == 50_000_000


@pytest.mark.django_db
def test_migration_0346_normalizes_legacy_max_silver_capacity_idempotently(django_user_model):
    schema = SimpleNamespace(connection=connection)
    silver_type, _ = BuildingType.objects.get_or_create(
        key=BuildingKeys.SILVER_VAULT,
        defaults={
            "name": "银库",
            "category": "storage",
            "resource_type": "silver",
        },
    )

    full_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0346_full"))
    Building.objects.update_or_create(manor=full_manor, building_type=silver_type, defaults={"level": 30})
    full_manor.silver = 40_000_346
    full_manor.silver_capacity = 40_000_346
    full_manor.save(update_fields=["silver", "silver_capacity"])

    partial_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0346_partial"))
    Building.objects.update_or_create(manor=partial_manor, building_type=silver_type, defaults={"level": 30})
    partial_manor.silver = 12_345_678
    partial_manor.silver_capacity = 40_000_346
    partial_manor.save(update_fields=["silver", "silver_capacity"])

    # 非历史零头的定制高位容量不受影响
    custom_manor = ensure_manor(django_user_model.objects.create_user(username="mig_0346_custom"))
    Building.objects.update_or_create(manor=custom_manor, building_type=silver_type, defaults={"level": 30})
    custom_manor.silver = 45_000_000
    custom_manor.silver_capacity = 50_000_000
    custom_manor.save(update_fields=["silver", "silver_capacity"])

    for _ in range(2):
        migration_0346.apply_normalize_legacy_max_silver_capacity(apps, schema)

    full_manor.refresh_from_db()
    partial_manor.refresh_from_db()
    custom_manor.refresh_from_db()

    assert full_manor.silver == 40_000_000
    assert full_manor.silver_capacity == full_manor.calculated_silver_capacity == 40_000_000
    assert partial_manor.silver == 12_345_678
    assert partial_manor.silver_capacity == partial_manor.calculated_silver_capacity == 40_000_000
    assert custom_manor.silver == 45_000_000
    assert custom_manor.silver_capacity == 50_000_000
