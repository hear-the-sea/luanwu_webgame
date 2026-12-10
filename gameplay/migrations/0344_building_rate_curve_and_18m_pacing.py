"""新增建筑产量曲线字段 rate_curve，并将全 22 座建筑的产出、升级预算与周期曲线同步至 1.5 年长线节奏。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, models, transaction

# building_key: {field_name: (previous_value, new_value)}
BUILDING_PACING_UPDATES: dict[str, dict[str, tuple[Any, Any]]] = {
    "farm": {
        "rate_curve": (1.0, 1.012),
        "upgrade_time_budget": (1_728_000, 5_184_000),
        "time_curve": (1.10, 1.12),
        "upgrade_cost_budget": ({"silver": 10_000_000}, {"silver": 10_000_000}),
        "cost_curve": (1.18, 1.18),
    },
    "tax_office": {
        "rate_curve": (1.0, 1.05),
        "upgrade_time_budget": (1_728_000, 5_184_000),
        "time_curve": (1.16, 1.18),
        "upgrade_cost_budget": ({"silver": 10_000_000}, {"silver": 10_000_000}),
        "cost_curve": (1.45, 1.32),
    },
    "bathhouse": {
        "rate_curve": (1.0, 1.06),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.22, 1.24),
        "upgrade_cost_budget": ({"silver": 4_000_000}, {"silver": 4_000_000}),
        "cost_curve": (1.40, 1.32),
    },
    "latrine": {
        "rate_curve": (1.0, 1.03),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.22, 1.24),
        "upgrade_cost_budget": ({"silver": 4_000_000}, {"silver": 4_000_000}),
        "cost_curve": (1.40, 1.32),
    },
    "granary": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (1_728_000, 3_888_000),
        "time_curve": (1.25, 1.24),
        "upgrade_cost_budget": ({"silver": 5_000_000}, {"silver": 8_000_000}),
        "cost_curve": (1.50, 1.38),
    },
    "silver_vault": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_592_000, 5_184_000),
        "time_curve": (1.18, 1.18),
        "upgrade_cost_budget": ({}, {"silver": 20_000_000}),
        "cost_curve": (1.0, 1.32),
    },
    "treasury": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_592_000, 3_888_000),
        "time_curve": (1.22, 1.24),
        "upgrade_cost_budget": ({}, {"silver": 12_000_000}),
        "cost_curve": (1.0, 1.35),
    },
    "ranch": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 2_500_000}, {"silver": 5_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "smithy": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 2_500_000}, {"silver": 5_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "stable": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 2_500_000}, {"silver": 5_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "forge": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": (
            {"grain": 1_000_000, "silver": 2_500_000},
            {"grain": 2_000_000, "silver": 5_000_000},
        ),
        "cost_curve": (1.50, 1.50),
    },
    "juxianzhuang": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (15_552_000, 20_736_000),
        "time_curve": (1.10, 1.15),
        "upgrade_cost_budget": ({}, {"grain": 15_000_000, "silver": 75_000_000}),
        "cost_curve": (1.0, 1.60),
    },
    "jiadingfang": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_160_000, 5_184_000),
        "time_curve": (1.16, 1.18),
        "upgrade_cost_budget": ({"silver": 8_000_000}, {"silver": 10_000_000}),
        "cost_curve": (1.40, 1.28),
    },
    "lianggongchang": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 2_500_000}, {"silver": 5_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "tavern": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 5_000_000}, {"silver": 5_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "citang": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_592_000, 3_024_000),
        "time_curve": (1.03, 2.40),
        "upgrade_cost_budget": (
            {"grain": 5_000_000, "silver": 10_000_000},
            {"grain": 5_000_000, "silver": 10_000_000},
        ),
        "cost_curve": (1.03, 2.50),
    },
    "youxibaota": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (15_552_000, 20_736_000),
        "time_curve": (1.10, 1.15),
        "upgrade_cost_budget": ({}, {"grain": 18_000_000, "silver": 90_000_000}),
        "cost_curve": (1.0, 1.60),
    },
    "jail": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_592_000, 4_752_000),
        "time_curve": (1.03, 2.40),
        "upgrade_cost_budget": (
            {"grain": 6_666_667, "silver": 10_000_000},
            {"grain": 6_666_667, "silver": 10_000_000},
        ),
        "cost_curve": (1.03, 2.50),
    },
    "oath_grove": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (2_592_000, 4_752_000),
        "time_curve": (1.03, 2.40),
        "upgrade_cost_budget": (
            {"grain": 6_666_667, "silver": 10_000_000},
            {"grain": 6_666_667, "silver": 10_000_000},
        ),
        "cost_curve": (1.03, 2.50),
    },
    "xiaoyao_shanzhuang": {
        "rate_curve": (1.0, 1.0),
        "base_upgrade_time": (3107, 3600),
        "upgrade_time_budget": (15_552_000, 10_368_000),
        "time_curve": (1.10, 1.24),
        "base_cost": ({"grain": 3432, "silver": 17164}, {"grain": 10_000, "silver": 50_000}),
        "upgrade_cost_budget": ({}, {"grain": 6_000_000, "silver": 30_000_000}),
        "cost_curve": (1.0, 1.45),
    },
    "wall": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 3_000_000}, {"silver": 6_000_000}),
        "cost_curve": (1.50, 1.50),
    },
    "arrow_tower": {
        "rate_curve": (1.0, 1.0),
        "upgrade_time_budget": (864_000, 3_024_000),
        "time_curve": (1.35, 1.52),
        "upgrade_cost_budget": ({"silver": 3_000_000}, {"silver": 6_000_000}),
        "cost_curve": (1.50, 1.50),
    },
}

SYNC_FIELDS = (
    "rate_curve",
    "base_upgrade_time",
    "upgrade_time_budget",
    "time_curve",
    "base_cost",
    "upgrade_cost_budget",
    "cost_curve",
)


def _sync_building_pacing(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    BuildingType = apps.get_model("gameplay", "BuildingType")
    value_idx = 0 if reverse else 1

    with transaction.atomic(using=database):
        rows = list(
            BuildingType.objects.using(database)
            .filter(key__in=BUILDING_PACING_UPDATES.keys())
            .only("id", "key", *SYNC_FIELDS)
        )
        to_update: list[Any] = []
        for bt in rows:
            spec = BUILDING_PACING_UPDATES[str(bt.key)]
            changed = False
            for field_name, pair in spec.items():
                target = deepcopy(pair[value_idx])
                current = getattr(bt, field_name)
                if isinstance(target, dict):
                    if (current or {}) != target:
                        setattr(bt, field_name, target)
                        changed = True
                elif current != target:
                    setattr(bt, field_name, target)
                    changed = True
            if changed:
                to_update.append(bt)

        if to_update:
            BuildingType.objects.using(database).bulk_update(to_update, list(SYNC_FIELDS))


def apply_building_rate_curve_and_18m_pacing(apps: Any, schema_editor: Any) -> None:
    _sync_building_pacing(apps, schema_editor, reverse=False)


def revert_building_rate_curve_and_18m_pacing(apps: Any, schema_editor: Any) -> None:
    _sync_building_pacing(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0343_raise_granary_capacity_to_40m"),
    ]

    operations = [
        migrations.AddField(
            model_name="buildingtype",
            name="rate_curve",
            field=models.FloatField(default=1.0, verbose_name="产量逐级增长系数"),
        ),
        migrations.RunPython(
            apply_building_rate_curve_and_18m_pacing,
            revert_building_rate_curve_and_18m_pacing,
            atomic=True,
        ),
    ]
