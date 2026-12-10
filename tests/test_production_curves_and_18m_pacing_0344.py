"""资源产出超线性曲线、全建筑与科技 1.5 年长线节奏及迁移 0344 回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

import gameplay.services.technology as tech_service
from gameplay.constants import BUILDING_INITIAL_LEVELS, BUILDING_MAX_LEVELS
from gameplay.models import Building, BuildingType
from gameplay.services.technology_rules import allocate_upgrade_budget
from gameplay.services.virtual_player_core.maintenance_models import _economic_recovery_score
from gameplay.utils.curves import calculate_building_hourly_rate

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0344 = import_module("gameplay.migrations.0344_building_rate_curve_and_18m_pacing")


def _load_buildings() -> dict[str, dict]:
    payload = yaml.safe_load((DATA / "building_templates.yaml").read_text(encoding="utf-8"))
    return {entry["key"]: entry for entry in payload["buildings"]}


def test_calculate_building_hourly_rate_preserves_linear_and_accelerates_superlinear_without_regression():
    # rate_curve == 1.0 与非法值退化为原线性公式
    for lv in range(1, 21):
        expected_linear = 1200.0 * (1.0 + 0.8 * (lv - 1))
        assert calculate_building_hourly_rate(
            base_rate_per_hour=1200,
            rate_growth=0.8,
            level=lv,
            rate_curve=1.0,
        ) == pytest.approx(expected_linear)
        assert calculate_building_hourly_rate(
            base_rate_per_hour=1200,
            rate_growth=0.8,
            level=lv,
            rate_curve=0.5,
        ) == pytest.approx(expected_linear)

    assert calculate_building_hourly_rate(base_rate_per_hour=0, rate_growth=0.8, level=10, rate_curve=1.05) == 0.0
    assert calculate_building_hourly_rate(base_rate_per_hour=500, rate_growth=0.8, level=0, rate_curve=1.05) == 500.0

    buildings = _load_buildings()
    expected_max_ranges = {
        "farm": (80_900, 80_920),
        "tax_office": (61_020, 61_040),
        "bathhouse": (11_985, 12_000),
        "latrine": (13_380, 13_400),
    }
    for key, (low, high) in expected_max_ranges.items():
        cfg = buildings[key]
        max_level = BUILDING_MAX_LEVELS[key]
        base = cfg["base_rate_per_hour"]
        growth = cfg["rate_growth"]
        curve = cfg["rate_curve"]
        assert curve > 1.0

        bt = BuildingType(
            key=key,
            name=cfg["name"],
            resource_type=cfg["resource_type"],
            base_rate_per_hour=base,
            rate_growth=growth,
            rate_curve=curve,
        )
        rates = [Building(building_type=bt, level=lv).hourly_rate() for lv in range(1, max_level + 1)]
        deltas = [rates[i] - rates[i - 1] for i in range(1, len(rates))]

        # 1 级和 2 级严格对齐旧起点；全等级零退化；单级绝对增量严格递增
        assert rates[0] == pytest.approx(base)
        assert rates[1] == pytest.approx(base * (1.0 + growth))
        assert low <= rates[-1] <= high, (key, rates[-1])
        assert all(deltas[i] > deltas[i - 1] for i in range(1, len(deltas))), key
        for lv in range(1, max_level + 1):
            legacy = base * (1.0 + growth * (lv - 1))
            assert rates[lv - 1] >= legacy - 1e-9, (key, lv, rates[lv - 1], legacy)


def test_virtual_player_roi_scorer_uses_superlinear_rate_curve():
    linear_bt = BuildingType(
        key="tax_office",
        name="税务司",
        resource_type="silver",
        base_rate_per_hour=1200,
        rate_growth=0.8,
        rate_curve=1.0,
    )
    curved_bt = BuildingType(
        key="tax_office",
        name="税务司",
        resource_type="silver",
        base_rate_per_hour=1200,
        rate_growth=0.8,
        rate_curve=1.05,
    )
    linear_score = _economic_recovery_score(
        building=Building(building_type=linear_bt, level=25),
        target_level=26,
        resource_costs=(("silver", 1_000_000),),
        technology_levels={},
        focus_rank=0,
        focus_count=1,
    )
    curved_score = _economic_recovery_score(
        building=Building(building_type=curved_bt, level=25),
        target_level=26,
        resource_costs=(("silver", 1_000_000),),
        technology_levels={},
        focus_rank=0,
        focus_count=1,
    )
    assert curved_score > linear_score * 2.5


def test_all_22_buildings_match_18m_budget_pacing_and_storage_caps():
    buildings = _load_buildings()
    assert set(buildings) == set(BUILDING_MAX_LEVELS)
    assert len(buildings) == 22

    total_time_budget = sum(int(cfg["upgrade_time_budget"]) for cfg in buildings.values())
    assert total_time_budget == 1_425 * 86_400

    for key, cfg in buildings.items():
        max_level = BUILDING_MAX_LEVELS[key]
        bt = BuildingType(
            key=key,
            name=cfg["name"],
            resource_type=cfg["resource_type"],
            base_rate_per_hour=cfg.get("base_rate_per_hour", 0),
            rate_growth=cfg.get("rate_growth", 0.0),
            rate_curve=cfg.get("rate_curve", 1.0),
            base_upgrade_time=cfg["base_upgrade_time"],
            upgrade_time_budget=cfg["upgrade_time_budget"],
            time_curve=cfg["time_curve"],
            base_cost=cfg["base_cost"],
            upgrade_cost_budget=cfg["upgrade_cost_budget"],
            cost_curve=cfg["cost_curve"],
        )

        # 0 级起建建筑的 0->1 级严格使用基础消耗与基础耗时
        if BUILDING_INITIAL_LEVELS.get(key, 1) == 0:
            zero_building = Building(building_type=bt, level=0)
            assert zero_building.next_level_cost() == cfg["base_cost"], key
            assert zero_building.next_level_duration() == cfg["base_upgrade_time"], key

        durations = [Building(building_type=bt, level=lv).next_level_duration() for lv in range(1, max_level)]
        assert sum(durations) == cfg["upgrade_time_budget"], key
        assert all(durations[i] >= durations[i - 1] for i in range(1, len(durations))), key

        for resource, budget in cfg["upgrade_cost_budget"].items():
            costs = [Building(building_type=bt, level=lv).next_level_cost()[resource] for lv in range(1, max_level)]
            assert sum(costs) == budget, (key, resource)
            assert all(costs[i] >= costs[i - 1] for i in range(1, len(costs))), (key, resource)
            assert costs[-1] <= 40_000_000, (key, resource, costs[-1])

    # 祠堂/监牢/结义林 1->2 级告别 7.2 天 + 239 万银起手高墙
    for special_key in ("citang", "jail", "oath_grove"):
        cfg = buildings[special_key]
        bt = BuildingType(
            key=special_key,
            name=cfg["name"],
            resource_type=cfg["resource_type"],
            base_upgrade_time=cfg["base_upgrade_time"],
            upgrade_time_budget=cfg["upgrade_time_budget"],
            time_curve=cfg["time_curve"],
            base_cost=cfg["base_cost"],
            upgrade_cost_budget=cfg["upgrade_cost_budget"],
            cost_curve=cfg["cost_curve"],
        )
        first_step = Building(building_type=bt, level=1)
        assert first_step.next_level_cost()["silver"] < 500_000, special_key
        assert first_step.next_level_duration() < 3 * 86_400, special_key


def test_all_43_technologies_match_18m_pacing_and_friendly_starters():
    tech_service.clear_technology_cache()
    templates = tech_service.load_technology_templates().get("technologies", []) or []
    by_key = {str(t["key"]): t for t in templates}
    assert len(by_key) == 43

    total_time_budget = sum(int(t["upgrade_time_budget"]) for t in by_key.values())
    total_cost_budget = sum(int(t["upgrade_cost_budget"]) for t in by_key.values())
    assert total_time_budget == 1_270 * 86_400
    assert total_cost_budget == 215_000_000

    # 新手高频前置科技的 0->1 级起手耗时全部控制在 8 小时以内
    starter_keys = (
        "horsemanship",
        "animal_husbandry",
        "smelting",
        "forging",
        "farming",
        "architecture",
        "scout_art",
    )
    for starter_key in starter_keys:
        template = by_key[starter_key]
        schedule = allocate_upgrade_budget(
            total_budget=int(template["upgrade_time_budget"]),
            floor_amount=60,
            curve_growth=float(template["time_curve"]),
            step_count=int(template["max_level"]),
        )
        assert schedule[0] <= 8 * 3600, (starter_key, schedule[0])
        assert tech_service.calculate_upgrade_cost(starter_key, 0) <= 100_000, starter_key

    tech_service.clear_technology_cache()


@pytest.mark.django_db
def test_migration_0344_syncs_all_buildings_idempotently_and_reverts():
    schema = SimpleNamespace(connection=connection)
    yaml_buildings = _load_buildings()
    assert set(migration_0344.BUILDING_PACING_UPDATES) == set(yaml_buildings)

    # 先回置到 0344 之前的状态
    for key, spec in migration_0344.BUILDING_PACING_UPDATES.items():
        cfg = yaml_buildings[key]
        prev_defaults = {
            "name": cfg["name"],
            "category": cfg["category"],
            "resource_type": cfg["resource_type"],
            "base_rate_per_hour": cfg.get("base_rate_per_hour", 0),
            "rate_growth": cfg.get("rate_growth", 0.0),
            "base_upgrade_time": cfg["base_upgrade_time"],
            "base_cost": deepcopy(cfg["base_cost"]),
        }
        for field_name, (prev_val, _new_val) in spec.items():
            prev_defaults[field_name] = deepcopy(prev_val)
        BuildingType.objects.update_or_create(key=key, defaults=prev_defaults)

    # 正向执行两次验证幂等性，并与最新 YAML 严格一致
    for _ in range(2):
        migration_0344.apply_building_rate_curve_and_18m_pacing(apps, schema)

    for key, spec in migration_0344.BUILDING_PACING_UPDATES.items():
        bt = BuildingType.objects.get(key=key)
        cfg = yaml_buildings[key]
        for field_name, (_prev_val, new_val) in spec.items():
            assert getattr(bt, field_name) == new_val, (key, field_name)
        assert bt.rate_curve == cfg.get("rate_curve", 1.0), key
        assert bt.upgrade_time_budget == cfg["upgrade_time_budget"], key
        assert bt.time_curve == cfg["time_curve"], key
        assert bt.upgrade_cost_budget == cfg["upgrade_cost_budget"], key
        assert bt.cost_curve == cfg["cost_curve"], key
        assert bt.base_upgrade_time == cfg["base_upgrade_time"], key
        assert bt.base_cost == cfg["base_cost"], key

    # 反向回滚精准恢复至 0344 之前的值
    migration_0344.revert_building_rate_curve_and_18m_pacing(apps, schema)
    for key, spec in migration_0344.BUILDING_PACING_UPDATES.items():
        bt = BuildingType.objects.get(key=key)
        for field_name, (prev_val, _new_val) in spec.items():
            assert getattr(bt, field_name) == prev_val, (key, field_name)
