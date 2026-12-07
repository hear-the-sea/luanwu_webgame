"""下调商铺/乱武商城门客召唤卷轴基准价，优化常规建筑升级时长/费用曲线与预算，提升银库/粮仓前期容量并同步现有庄园上限。"""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

SCROLL_PRICE_UPDATES: dict[str, tuple[int, int]] = {
    # item_key: (previous_price, new_price)
    "mawencai_guest_scroll": (1500000, 800000),
    "liangshanbo_guest_scroll": (3000000, 2000000),
    "sengoku_mori_ranmaru_guest_scroll": (3000000, 2000000),
    "edward_blue_guest_scroll": (3000000, 2000000),
    "edward_purple_guest_scroll": (5000000, 3500000),
    "zhuyingtai_guest_scroll": (6000000, 4000000),
    "xiaozhao_recruit_scroll": (6000000, 4000000),
    "sengoku_tokugawa_ieyasu_guest_scroll": (6000000, 4000000),
    "sengoku_uesugi_kenshin_guest_scroll": (6000000, 4000000),
    "sengoku_toyotomi_hideyoshi_guest_scroll": (6000000, 4000000),
    "sengoku_takeda_shingen_guest_scroll": (6000000, 4000000),
    "sengoku_sanada_yukimura_guest_scroll": (6000000, 4000000),
    "sengoku_otani_yoshitsugu_guest_scroll": (6000000, 4000000),
    "sengoku_mori_motonari_guest_scroll": (6000000, 4000000),
    "sengoku_sanada_masayuki_guest_scroll": (6000000, 4000000),
    "sengoku_ishida_mitsunari_guest_scroll": (6000000, 4000000),
    "sengoku_oda_nobunaga_guest_scroll": (8000000, 6000000),
}

BUILDING_TIME_CURVE_UPDATES: dict[str, tuple[float, float]] = {
    # building_key: (previous_time_curve, new_time_curve)
    "silver_vault": (1.08, 1.18),
    "granary": (1.08, 1.25),
    "tax_office": (1.10, 1.16),
    "bathhouse": (1.08, 1.22),
    "latrine": (1.08, 1.22),
    "treasury": (1.08, 1.22),
    "jiadingfang": (1.08, 1.16),
    "ranch": (1.08, 1.35),
    "smithy": (1.08, 1.35),
    "stable": (1.08, 1.35),
    "forge": (1.08, 1.35),
    "lianggongchang": (1.08, 1.35),
    "tavern": (1.08, 1.35),
    "wall": (1.08, 1.35),
    "arrow_tower": (1.08, 1.35),
}

BUILDING_COST_CURVE_UPDATES: dict[str, tuple[float, float]] = {
    # building_key: (previous_cost_curve, new_cost_curve)
    "jiadingfang": (1.0, 1.40),
    "ranch": (1.20, 1.50),
    "smithy": (1.20, 1.50),
    "stable": (1.20, 1.50),
    "forge": (1.20, 1.50),
    "lianggongchang": (1.20, 1.50),
    "tavern": (1.20, 1.50),
    "wall": (1.10, 1.50),
    "arrow_tower": (1.10, 1.50),
}

BUILDING_COST_BUDGET_UPDATES: dict[str, tuple[dict[str, int], dict[str, int]]] = {
    # building_key: (previous_upgrade_cost_budget, new_upgrade_cost_budget)
    "farm": ({"silver": 5000000}, {"silver": 10000000}),
    "tax_office": ({"silver": 5000000}, {"silver": 10000000}),
    "bathhouse": ({"silver": 2000000}, {"silver": 4000000}),
    "latrine": ({"silver": 2000000}, {"silver": 4000000}),
    "ranch": ({"silver": 1000000}, {"silver": 2500000}),
    "smithy": ({"silver": 1000000}, {"silver": 2500000}),
    "stable": ({"silver": 1000000}, {"silver": 2500000}),
    "forge": ({"grain": 1000000, "silver": 1000000}, {"grain": 1000000, "silver": 2500000}),
    "jiadingfang": ({}, {"silver": 8000000}),
    "lianggongchang": ({"silver": 1000000}, {"silver": 2500000}),
    "wall": ({"silver": 1000000}, {"silver": 3000000}),
    "arrow_tower": ({"silver": 1000000}, {"silver": 3000000}),
}

CAPACITY_BASE = 20000
LEGACY_GROWTH_SILVER = 1.299657
LEGACY_GROWTH_GRAIN = 1.3905
MAX_LEVEL_SILVER = 30
MAX_LEVEL_GRAIN = 20
MAX_CAPACITY_SILVER = 40_000_000
MAX_CAPACITY_GRAIN = 10_500_000
EARLY_GROWTH_SILVER = 1.70
EARLY_GROWTH_GRAIN = 1.80
TAPER_POWER = 2.0
BATCH_SIZE = 500


def _legacy_capacity(level: int, *, is_silver_vault: bool) -> int:
    growth = LEGACY_GROWTH_SILVER if is_silver_vault else LEGACY_GROWTH_GRAIN
    return int(CAPACITY_BASE * (growth ** (int(level) - 1)))


def _new_capacity(level: int, *, is_silver_vault: bool) -> int:
    normalized_level = int(level)
    if normalized_level <= 1:
        return CAPACITY_BASE
    max_level = MAX_LEVEL_SILVER if is_silver_vault else MAX_LEVEL_GRAIN
    max_capacity = MAX_CAPACITY_SILVER if is_silver_vault else MAX_CAPACITY_GRAIN
    early_growth = EARLY_GROWTH_SILVER if is_silver_vault else EARLY_GROWTH_GRAIN
    steps = max_level - 1
    log_span = math.log(max_capacity / CAPACITY_BASE)
    log_first = math.log(early_growth)
    weights = [(1.0 - idx / (steps - 1)) ** TAPER_POWER for idx in range(steps)]
    weight_sum = sum(weights)
    min_rate = (log_span - log_first * weight_sum) / (steps - weight_sum)
    if normalized_level == max_level:
        return max_capacity
    if normalized_level < max_level:
        acc = sum(min_rate + (log_first - min_rate) * weights[idx] for idx in range(normalized_level - 1))
        return round(CAPACITY_BASE * math.exp(acc))
    last_ratio = math.exp(min_rate)
    return round(max_capacity * (last_ratio ** (normalized_level - max_level)))


def _sync_scroll_prices_and_storage(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    BuildingType = apps.get_model("gameplay", "BuildingType")
    Building = apps.get_model("gameplay", "Building")
    price_idx = 0 if reverse else 1

    with transaction.atomic(using=database):
        for key, prices in SCROLL_PRICE_UPDATES.items():
            target_price = prices[price_idx]
            ItemTemplate.objects.using(database).filter(key=key).exclude(price=target_price).update(price=target_price)

        for bkey, curves in BUILDING_TIME_CURVE_UPDATES.items():
            target_curve = curves[price_idx]
            BuildingType.objects.using(database).filter(key=bkey).exclude(time_curve=target_curve).update(
                time_curve=target_curve
            )

        for bkey, curves in BUILDING_COST_CURVE_UPDATES.items():
            target_curve = curves[price_idx]
            BuildingType.objects.using(database).filter(key=bkey).exclude(cost_curve=target_curve).update(
                cost_curve=target_curve
            )

        budgets_to_update: list[Any] = []
        for bt in (
            BuildingType.objects.using(database)
            .filter(key__in=BUILDING_COST_BUDGET_UPDATES.keys())
            .only("id", "key", "upgrade_cost_budget")
        ):
            target_budget = BUILDING_COST_BUDGET_UPDATES[str(bt.key)][price_idx]
            if (bt.upgrade_cost_budget or {}) != target_budget:
                bt.upgrade_cost_budget = deepcopy(target_budget)
                budgets_to_update.append(bt)
        if budgets_to_update:
            BuildingType.objects.using(database).bulk_update(budgets_to_update, ["upgrade_cost_budget"])

        levels_by_manor: dict[int, dict[str, int]] = {}
        rows = (
            Building.objects.using(database)
            .filter(building_type__key__in=("silver_vault", "granary"))
            .values_list("manor_id", "building_type__key", "level")
        )
        for manor_id, bkey, level in rows:
            levels_by_manor.setdefault(int(manor_id), {})[str(bkey)] = int(level)

        if not levels_by_manor:
            return

        to_update: list[Any] = []
        for manor in (
            Manor.objects.using(database)
            .filter(pk__in=levels_by_manor.keys())
            .only("id", "silver_capacity", "grain_capacity")
            .iterator(chunk_size=BATCH_SIZE)
        ):
            bmap = levels_by_manor.get(int(manor.id)) or {}
            changed = False
            if "silver_vault" in bmap:
                lv = bmap["silver_vault"]
                new_cap = _new_capacity(lv, is_silver_vault=True)
                if reverse:
                    if int(manor.silver_capacity) == new_cap:
                        old_cap = _legacy_capacity(lv, is_silver_vault=True)
                        if int(manor.silver_capacity) != old_cap:
                            manor.silver_capacity = old_cap
                            changed = True
                elif int(manor.silver_capacity) < new_cap:
                    manor.silver_capacity = new_cap
                    changed = True

            if "granary" in bmap:
                lv = bmap["granary"]
                new_cap = _new_capacity(lv, is_silver_vault=False)
                if reverse:
                    if int(manor.grain_capacity) == new_cap:
                        old_cap = _legacy_capacity(lv, is_silver_vault=False)
                        if int(manor.grain_capacity) != old_cap:
                            manor.grain_capacity = old_cap
                            changed = True
                elif int(manor.grain_capacity) < new_cap:
                    manor.grain_capacity = new_cap
                    changed = True

            if changed:
                to_update.append(manor)
                if len(to_update) >= BATCH_SIZE:
                    Manor.objects.using(database).bulk_update(to_update, ["silver_capacity", "grain_capacity"])
                    to_update.clear()

        if to_update:
            Manor.objects.using(database).bulk_update(to_update, ["silver_capacity", "grain_capacity"])


def apply_scroll_prices_and_storage(apps: Any, schema_editor: Any) -> None:
    _sync_scroll_prices_and_storage(apps, schema_editor, reverse=False)


def revert_scroll_prices_and_storage(apps: Any, schema_editor: Any) -> None:
    _sync_scroll_prices_and_storage(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0328_rebalance_skill_book_distribution"),
    ]

    operations = [
        migrations.RunPython(apply_scroll_prices_and_storage, revert_scroll_prices_and_storage, atomic=True),
    ]
