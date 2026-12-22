"""野外资源点纯数学计算：固定总储量矿池生成、守恒扣减计产、采集倍率、采空预估与收益分割。"""

from __future__ import annotations

import math
import random
from typing import Any, Iterable, Mapping

from core.utils.time_scale import scale_duration
from gameplay.models.resource_nodes import POOL_PROGRESS_SCALE
from gameplay.utils.travel import (
    apply_rudolph_travel_time_discount,
    calculate_agility_travel_factor,
    calculate_average_agility,
)

from .config import GatheringMultiplierConfig, ResourceNodeRules

MULTIPLIER_BP_SCALE = 10_000
MARCH_ORDER_SPEED_FACTOR = 0.80


def calculate_gathering_multiplier_bp(
    *,
    guest_count: int,
    troop_count: int,
    config: GatheringMultiplierConfig,
) -> int:
    """按门客数量与护院总数计算采集倍率万分比（10000 = 1.00x）。"""
    safe_guests = max(0, int(guest_count))
    safe_troops = max(0, int(troop_count))
    guest_bonus = min(safe_guests * config.per_guest, config.max_guest_bonus)
    troop_bonus = min((safe_troops / 100.0) * config.per_100_troops, config.max_troop_bonus)
    multiplier = min(config.max_multiplier, config.base + guest_bonus + troop_bonus)
    return max(1000, int(round(multiplier * MULTIPLIER_BP_SCALE)))


def compute_resource_node_travel_seconds(
    manor: Any,
    rules: ResourceNodeRules,
    *,
    guests: Iterable[Any] | None = None,
) -> int:
    """标准单程30分钟行军时间，吃平均敏捷减免（每12点-1%，720封顶-60%）、行军令(-20%)、鲁道夫「雪夜特急」(-15%)与全局 time_scale。"""
    base_seconds = int(rules.base_travel_time_seconds)
    guest_list = list(guests or ())
    if guest_list:
        avg_agility = calculate_average_agility(guest_list)
        agility_factor = calculate_agility_travel_factor(avg_agility)
        base_seconds = int(base_seconds * agility_factor + 1e-9)
    if getattr(manor, "is_under_march_order", False):
        base_seconds = int(math.ceil(base_seconds * MARCH_ORDER_SPEED_FACTOR))
    base_seconds = apply_rudolph_travel_time_discount(base_seconds, guest_list, minimum=1)
    return scale_duration(base_seconds, minimum=1)


def compute_resource_node_hold_seconds(rules: ResourceNodeRules) -> int:
    """单次最长驻守兜底时长（12小时，受全局 time_scale 缩放）。"""
    return scale_duration(int(rules.max_hold_seconds), minimum=1)


def empty_yield_dict() -> dict[str, dict[str, int]]:
    return {"resources": {}, "items": {}}


def normalize_yield_dict(raw: Mapping[str, Any] | None) -> dict[str, dict[str, int]]:
    if not isinstance(raw, Mapping):
        return empty_yield_dict()
    resources: dict[str, int] = {}
    for key, val in (raw.get("resources") or {}).items():
        amount = int(val or 0)
        if amount > 0:
            resources[str(key)] = amount
    items: dict[str, int] = {}
    for key, val in (raw.get("items") or {}).items():
        amount = int(val or 0)
        if amount > 0:
            items[str(key)] = amount
    return {"resources": resources, "items": items}


def yield_has_assets(raw: Mapping[str, Any] | None) -> bool:
    normalized = normalize_yield_dict(raw)
    return bool(normalized["resources"] or normalized["items"])


def merge_yield_dicts(*yields: Mapping[str, Any] | None) -> dict[str, dict[str, int]]:
    merged_res: dict[str, int] = {}
    merged_items: dict[str, int] = {}
    for entry in yields:
        norm = normalize_yield_dict(entry)
        for key, val in norm["resources"].items():
            merged_res[key] = merged_res.get(key, 0) + val
        for key, val in norm["items"].items():
            merged_items[key] = merged_items.get(key, 0) + val
    return {"resources": merged_res, "items": merged_items}


def split_robbery_yield(
    combined_yield: Mapping[str, Any] | None,
    *,
    robbery_ratio: float = 0.70,
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """按比例整数守恒分割收益：first = floor(total * ratio)，second = total - first。"""
    norm = normalize_yield_dict(combined_yield)
    ratio = max(0.0, min(1.0, float(robbery_ratio)))
    loot_res: dict[str, int] = {}
    kept_res: dict[str, int] = {}
    for key, total in norm["resources"].items():
        loot_amt = int(math.floor(total * ratio + 1e-9))
        kept_amt = total - loot_amt
        if loot_amt > 0:
            loot_res[key] = loot_amt
        if kept_amt > 0:
            kept_res[key] = kept_amt

    loot_items: dict[str, int] = {}
    kept_items: dict[str, int] = {}
    for key, total in norm["items"].items():
        loot_amt = int(math.floor(total * ratio + 1e-9))
        kept_amt = total - loot_amt
        if loot_amt > 0:
            loot_items[key] = loot_amt
        if kept_amt > 0:
            kept_items[key] = kept_amt

    return {"resources": loot_res, "items": loot_items}, {"resources": kept_res, "items": kept_items}


def build_initial_pool_from_hourly_yield(
    base_hourly_yield: Mapping[str, Any] | None,
    *,
    pool_base_hours: float = 9.0,
    rng: random.Random | None = None,
) -> dict[str, dict[str, int]]:
    """刷点时按 1.0x 基础时产 × 基准小时数固化单点固定总储量（资源与具体道具整数）。"""
    spec = base_hourly_yield or {}
    hours = max(0.5, float(pool_base_hours))
    random_gen = rng or random.Random()

    resources: dict[str, int] = {}
    for res_key, rate in (spec.get("resources") or {}).items():
        qty = int(round(float(rate or 0) * hours))
        if qty > 0:
            resources[str(res_key)] = qty

    items: dict[str, int] = {}
    for item_key, rate in (spec.get("items") or {}).items():
        qty = int(round(float(rate or 0) * hours))
        if qty > 0:
            items[str(item_key)] = items.get(str(item_key), 0) + qty

    for pool_entry in spec.get("item_pools") or []:
        pool_items = [str(k) for k in (pool_entry.get("items") or []) if str(k).strip()]
        rate = float(pool_entry.get("rate_per_hour") or 0)
        total_qty = int(round(rate * hours))
        if not pool_items or total_qty <= 0:
            continue
        # 均摊 + 洗牌分配余数，确保多元素/紫材池分布均衡而非全部偏科到同一种材料。
        shuffled = list(pool_items)
        random_gen.shuffle(shuffled)
        base_each, rem = divmod(total_qty, len(shuffled))
        for idx, item_key in enumerate(shuffled):
            qty = base_each + (1 if idx < rem else 0)
            if qty > 0:
                items[item_key] = items.get(item_key, 0) + qty

    return {"resources": resources, "items": items}


def _compute_effective_seconds(
    *,
    elapsed_game_seconds: float,
    daily_occupied_seconds_before: int,
    daily_full_rate_seconds: int,
    daily_overflow_efficiency: float,
) -> float:
    """考虑当日 12 小时全额上限的分段有效采集秒数。"""
    if elapsed_game_seconds <= 0:
        return 0.0
    full_remaining = max(0.0, float(daily_full_rate_seconds) - float(max(0, daily_occupied_seconds_before)))
    full_part = min(elapsed_game_seconds, full_remaining)
    overflow_part = max(0.0, elapsed_game_seconds - full_part)
    return full_part + overflow_part * daily_overflow_efficiency


def compute_estimated_deplete_seconds(
    *,
    pool_units_remaining: int,
    pool_units_total: int,
    effective_multiplier_bp: int,
    daily_occupied_seconds_before: int,
    time_scale_multiplier: float,
    rules: ResourceNodeRules,
) -> int:
    """估算按当前采集倍率与日上限采空剩余矿池所需的真实秒数（受单次最长驻守上限兜底）。"""
    safe_total = max(1, int(pool_units_total or POOL_PROGRESS_SCALE))
    safe_remaining = max(0, min(safe_total, int(pool_units_remaining)))
    if safe_remaining <= 0:
        return 1

    pool_base_seconds = max(60, int(round(float(rules.pool_base_hours) * 3600.0)))
    safe_mult_bp = max(1000, int(effective_multiplier_bp))
    effective_game_needed = math.ceil(
        (safe_remaining * pool_base_seconds * MULTIPLIER_BP_SCALE) / float(safe_total * safe_mult_bp)
    )

    full_remaining = max(0, int(rules.daily_full_rate_seconds) - max(0, int(daily_occupied_seconds_before)))
    if effective_game_needed <= full_remaining:
        raw_game_seconds = effective_game_needed
    elif rules.daily_overflow_efficiency <= 0:
        raw_game_seconds = int(rules.max_hold_seconds)
    else:
        overflow_effective = effective_game_needed - full_remaining
        raw_game_seconds = full_remaining + math.ceil(overflow_effective / float(rules.daily_overflow_efficiency))

    capped_game_seconds = min(int(rules.max_hold_seconds), max(1, int(raw_game_seconds)))
    safe_scale = max(1.0, float(time_scale_multiplier or 1.0))
    return max(1, int(math.ceil(capped_game_seconds / safe_scale)))


def settle_pool_extraction(
    *,
    initial_pool: Mapping[str, Any],
    remaining_pool: Mapping[str, Any],
    pool_units_total: int,
    pool_units_remaining: int,
    effective_multiplier_bp: int,
    elapsed_real_seconds: float,
    time_scale_multiplier: float,
    daily_occupied_seconds_before: int,
    rules: ResourceNodeRules,
    remainder_state: Mapping[str, Any] | None,
    accrued_yield: Mapping[str, Any] | None,
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], int, dict[str, Any], int, bool]:
    """从固定总储量矿池中按高精度刻度守恒扣减一段时间的产出。

    严格不变量：
    - 每次提取量均同时从 remaining_pool 扣除并加入 accrued_yield；
    - target_rem = ceil(initial_total * new_units_remaining / pool_units_total)，
      等价于累计已采量向下取整，既杜绝 1 秒前置掏空稀缺单件道具，
      又保证无论分几段结算、换手多少人，总产出与 initial_pool 逐项严格相等、归零即全额取净。

    Returns:
        (new_accrued, new_remaining_pool, new_units_remaining, new_remainder_state, elapsed_game_seconds, is_depleted)
    """
    init_norm = normalize_yield_dict(initial_pool)
    rem_pool = normalize_yield_dict(remaining_pool)
    accrued = normalize_yield_dict(accrued_yield)
    safe_total = max(1, int(pool_units_total or POOL_PROGRESS_SCALE))
    safe_units_rem = max(0, min(safe_total, int(pool_units_remaining)))
    prev_unit_rem = int((remainder_state or {}).get("pool_unit_rem", 0) or 0)

    if safe_units_rem <= 0 or elapsed_real_seconds <= 0:
        return (
            accrued,
            rem_pool,
            safe_units_rem,
            {"pool_unit_rem": 0 if safe_units_rem <= 0 else prev_unit_rem},
            0,
            safe_units_rem <= 0,
        )

    safe_scale = max(1.0, float(time_scale_multiplier or 1.0))
    elapsed_game_seconds = float(elapsed_real_seconds) * safe_scale
    effective_seconds = _compute_effective_seconds(
        elapsed_game_seconds=elapsed_game_seconds,
        daily_occupied_seconds_before=daily_occupied_seconds_before,
        daily_full_rate_seconds=rules.daily_full_rate_seconds,
        daily_overflow_efficiency=rules.daily_overflow_efficiency,
    )
    pool_base_seconds = max(60, int(round(float(rules.pool_base_hours) * 3600.0)))
    denom = pool_base_seconds * MULTIPLIER_BP_SCALE
    numerator = int(round(effective_seconds * safe_total * max(1000, int(effective_multiplier_bp)))) + prev_unit_rem
    units_delta = min(safe_units_rem, numerator // denom)
    new_units_rem = safe_units_rem - units_delta
    new_unit_rem = 0 if new_units_rem <= 0 else (numerator % denom)

    if units_delta > 0:
        for bucket in ("resources", "items"):
            for key, initial_total in init_norm[bucket].items():
                current_left = rem_pool[bucket].get(key, 0)
                if current_left <= 0:
                    continue
                target_left = (initial_total * new_units_rem + safe_total - 1) // safe_total
                extracted = max(0, current_left - target_left)
                if extracted <= 0:
                    continue
                new_left = current_left - extracted
                if new_left > 0:
                    rem_pool[bucket][key] = new_left
                else:
                    rem_pool[bucket].pop(key, None)
                accrued[bucket][key] = accrued[bucket].get(key, 0) + extracted

    elapsed_game_int = max(0, int(round(elapsed_game_seconds)))
    is_depleted = new_units_rem <= 0 or not yield_has_assets(rem_pool)
    if is_depleted:
        # 若所有可见资源与道具均已扣光，同步刻度清零确保终态一致。
        new_units_rem = 0
        new_unit_rem = 0
    return (
        accrued,
        rem_pool,
        new_units_rem,
        {"pool_unit_rem": new_unit_rem},
        elapsed_game_int,
        is_depleted,
    )


def estimate_deplete_hours(
    *,
    pool_units_remaining: int,
    pool_units_total: int,
    multiplier_bp: int,
    pool_base_hours: float = 9.0,
) -> float:
    """为前端提供当前剩余矿池在指定倍率下的预计采空小时数（纯只读）。"""
    safe_total = max(1, int(pool_units_total or POOL_PROGRESS_SCALE))
    ratio = max(0.0, min(1.0, float(pool_units_remaining) / float(safe_total)))
    mult = max(0.1, float(multiplier_bp) / float(MULTIPLIER_BP_SCALE))
    return round((float(pool_base_hours) * ratio) / mult, 2)
