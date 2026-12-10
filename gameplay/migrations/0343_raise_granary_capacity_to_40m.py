"""将粮仓满级（20级）容量上限由 1050 万提升至 4000 万（与银库一致），并同步已有庄园的粮仓上限。"""

from __future__ import annotations

import math
from typing import Any

from django.db import migrations, transaction

CAPACITY_BASE = 20000
MAX_LEVEL_GRAIN = 20
PREV_MAX_CAPACITY_GRAIN = 10_500_000
NEW_MAX_CAPACITY_GRAIN = 40_000_000
EARLY_GROWTH_GRAIN = 1.80
TAPER_POWER = 2.0
BATCH_SIZE = 500


def _build_granary_capacity_table(max_capacity: int) -> tuple[tuple[int, ...], float]:
    steps = MAX_LEVEL_GRAIN - 1
    log_span = math.log(max_capacity / CAPACITY_BASE)
    log_first = math.log(EARLY_GROWTH_GRAIN)
    weights = [(1.0 - idx / (steps - 1)) ** TAPER_POWER for idx in range(steps)]
    weight_sum = sum(weights)
    min_rate = (log_span - log_first * weight_sum) / (steps - weight_sum)

    table = [CAPACITY_BASE]
    acc = 0.0
    for idx, weight in enumerate(weights):
        acc += min_rate + (log_first - min_rate) * weight
        table.append(max_capacity if idx == steps - 1 else round(CAPACITY_BASE * math.exp(acc)))
    return tuple(table), math.exp(min_rate)


_PREV_GRAIN_TABLE, _PREV_GRAIN_LAST_RATIO = _build_granary_capacity_table(PREV_MAX_CAPACITY_GRAIN)
_NEW_GRAIN_TABLE, _NEW_GRAIN_LAST_RATIO = _build_granary_capacity_table(NEW_MAX_CAPACITY_GRAIN)


def _lookup_granary_capacity(level: int, table: tuple[int, ...], last_ratio: float) -> int:
    normalized_level = int(level)
    if normalized_level <= 1:
        return CAPACITY_BASE
    if normalized_level <= len(table):
        return table[normalized_level - 1]
    return round(table[-1] * (last_ratio ** (normalized_level - len(table))))


def _prev_granary_capacity(level: int) -> int:
    return _lookup_granary_capacity(level, _PREV_GRAIN_TABLE, _PREV_GRAIN_LAST_RATIO)


def _new_granary_capacity(level: int) -> int:
    return _lookup_granary_capacity(level, _NEW_GRAIN_TABLE, _NEW_GRAIN_LAST_RATIO)


def _sync_granary_capacity(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    Manor = apps.get_model("gameplay", "Manor")
    Building = apps.get_model("gameplay", "Building")

    with transaction.atomic(using=database):
        last_manor_id = 0
        while True:
            batch_rows = list(
                Building.objects.using(database)
                .filter(building_type__key="granary", manor_id__gt=last_manor_id)
                .order_by("manor_id")
                .values_list("manor_id", "level")[:BATCH_SIZE]
            )
            if not batch_rows:
                break
            last_manor_id = int(batch_rows[-1][0])
            level_by_manor = {int(manor_id): int(level) for manor_id, level in batch_rows}

            to_update: list[Any] = []
            for manor in (
                Manor.objects.using(database)
                .select_for_update()
                .filter(pk__in=level_by_manor.keys())
                .order_by("pk")
                .only("id", "grain_capacity")
            ):
                lv = level_by_manor[int(manor.id)]
                new_cap = _new_granary_capacity(lv)
                if reverse:
                    if int(manor.grain_capacity) == new_cap:
                        prev_cap = _prev_granary_capacity(lv)
                        if int(manor.grain_capacity) != prev_cap:
                            manor.grain_capacity = prev_cap
                            to_update.append(manor)
                elif int(manor.grain_capacity) < new_cap:
                    manor.grain_capacity = new_cap
                    to_update.append(manor)

            if to_update:
                Manor.objects.using(database).bulk_update(to_update, ["grain_capacity"])


def apply_granary_capacity_40m(apps: Any, schema_editor: Any) -> None:
    _sync_granary_capacity(apps, schema_editor, reverse=False)


def revert_granary_capacity_40m(apps: Any, schema_editor: Any) -> None:
    _sync_granary_capacity(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0342_sync_device_blueprint_and_taotieding_prices"),
    ]

    operations = [
        migrations.RunPython(apply_granary_capacity_40m, revert_granary_capacity_40m, atomic=True),
    ]
