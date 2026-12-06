from __future__ import annotations

import random
from typing import Any, Mapping, TypedDict

from core.utils import safe_positive_int


class WeightedLootCandidate(TypedDict):
    item_key: str
    remaining_quantity: int
    storage_space: int


class TieredLootCandidate(TypedDict):
    item_key: str
    remaining_quantity: int
    storage_space: int
    rarity: str
    effect_type: str
    category: str
    subcategory: str


class _NormalizedWeightedLootCandidate(TypedDict):
    item_key: str
    remaining_quantity: int
    capacity_cost: int


# PvP 运力以千分之一点为最小单位，粮食每份占 1 个内部单位。
_ITEM_LOOT_CAPACITY_SCALE = 1000
_GRAIN_ITEM_KEY = "grain"
_GRAIN_CAPACITY_COST = 1
_DOMINANT_BATCH_MIN_EXPECTED_RUN = 64


def _calculate_item_capacity_cost(item_key: str, storage_space: Any) -> int:
    if item_key == _GRAIN_ITEM_KEY:
        return _GRAIN_CAPACITY_COST
    return safe_positive_int(storage_space, 1) * _ITEM_LOOT_CAPACITY_SCALE


def _select_weighted_candidate(
    candidates: list[_NormalizedWeightedLootCandidate],
    total_weight: int,
    *,
    rng: random.Random,
) -> _NormalizedWeightedLootCandidate | None:
    selected_position = rng.randrange(total_weight)
    for candidate in candidates:
        if selected_position < candidate["remaining_quantity"]:
            return candidate
        selected_position -= candidate["remaining_quantity"]
    return None


def _sample_dominant_run_length(
    dominant_quantity: int,
    other_quantity: int,
    *,
    rng: random.Random,
) -> int:
    """抽取下一件其他物品前连续命中主导物品的数量。"""
    if other_quantity == 1:
        return rng.randrange(dominant_quantity + 1)

    # 该等待次数服从 beta-binomial(D, 1, O)，等价于随机排列中的首张其他物品位置。
    dominant_probability = rng.betavariate(1.0, float(other_quantity))
    return rng.binomialvariate(dominant_quantity, dominant_probability)


def normalize_positive_int_mapping(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}

    normalized: dict[str, int] = {}
    for key, value in raw.items():
        normalized_key = str(key or "").strip()
        if not normalized_key:
            continue
        try:
            normalized_value = int(value)
        except (TypeError, ValueError):
            continue
        if normalized_value > 0:
            normalized[normalized_key] = normalized_value
    return normalized


def calculate_loot_capacity_multiplier(
    *,
    guest_count: int,
    troop_loadout: Any,
    surviving_troop_count: int | None,
    full_guest_count: int,
    full_troop_count: int,
    min_cap_ratio: float,
    survival_base_ratio: float,
    survival_scaling_ratio: float,
    guest_weight: float = 0.40,
    troop_weight: float = 0.60,
) -> float:
    """计算基于出征规模（加权平滑）与护院存活率的综合搬运倍率（0.0 ~ 1.0）。"""
    resolved_full_guest_count = safe_positive_int(full_guest_count, 0)
    resolved_full_troop_count = safe_positive_int(full_troop_count, 0)
    if resolved_full_guest_count <= 0 or resolved_full_troop_count <= 0:
        return 1.0

    normalized_loadout = normalize_positive_int_mapping(troop_loadout)
    deployed_troops = sum(normalized_loadout.values())
    resolved_min_cap_ratio = min(1.0, max(0.0, float(min_cap_ratio)))
    if max(0, int(guest_count or 0)) <= 0 or deployed_troops <= 0:
        return resolved_min_cap_ratio

    guest_factor = min(max(0, int(guest_count)) / resolved_full_guest_count, 1.0)
    troop_factor = min(deployed_troops / resolved_full_troop_count, 1.0)
    w_guest = max(0.0, float(guest_weight))
    w_troop = max(0.0, float(troop_weight))
    weight_sum = w_guest + w_troop
    if weight_sum <= 0:
        weighted_scale = guest_factor * troop_factor
    else:
        weighted_scale = (w_guest * guest_factor + w_troop * troop_factor) / weight_sum
    departure_ratio = max(resolved_min_cap_ratio, weighted_scale)

    resolved_surviving_troops = deployed_troops
    if surviving_troop_count is not None:
        resolved_surviving_troops = min(deployed_troops, max(0, int(surviving_troop_count or 0)))
    survival_ratio = resolved_surviving_troops / deployed_troops
    survival_multiplier = (
        max(0.0, float(survival_base_ratio)) + max(0.0, float(survival_scaling_ratio)) * survival_ratio
    )
    return min(1.0, departure_ratio * survival_multiplier)


def calculate_item_loot_capacity(
    *,
    max_capacity: int,
    guest_count: int,
    troop_loadout: Any,
    surviving_troop_count: int | None,
    full_guest_count: int,
    full_troop_count: int,
    min_cap_ratio: float,
    survival_base_ratio: float,
    survival_scaling_ratio: float,
    guest_weight: float = 0.40,
    troop_weight: float = 0.60,
) -> int:
    resolved_max_capacity = safe_positive_int(max_capacity, 0)
    if resolved_max_capacity <= 0:
        return 0
    multiplier = calculate_loot_capacity_multiplier(
        guest_count=guest_count,
        troop_loadout=troop_loadout,
        surviving_troop_count=surviving_troop_count,
        full_guest_count=full_guest_count,
        full_troop_count=full_troop_count,
        min_cap_ratio=min_cap_ratio,
        survival_base_ratio=survival_base_ratio,
        survival_scaling_ratio=survival_scaling_ratio,
        guest_weight=guest_weight,
        troop_weight=troop_weight,
    )
    return min(resolved_max_capacity, int(resolved_max_capacity * multiplier))


def calculate_item_loot_draw_count(total_quantity: int, max_ratio: float) -> int:
    resolved_total_quantity = safe_positive_int(total_quantity, 0)
    resolved_max_ratio = min(1.0, max(0.0, float(max_ratio)))
    return int(resolved_total_quantity * resolved_max_ratio)


def draw_weighted_item_loot(
    candidates: list[WeightedLootCandidate],
    *,
    draw_count: int,
    capacity: int,
    rng: random.Random,
) -> dict[str, int]:
    pool: list[_NormalizedWeightedLootCandidate] = []
    for raw_candidate in candidates:
        item_key = str(raw_candidate.get("item_key") or "").strip()
        quantity = safe_positive_int(raw_candidate.get("remaining_quantity"), 0)
        if not item_key or quantity <= 0:
            continue
        pool.append(
            {
                "item_key": item_key,
                "remaining_quantity": quantity,
                "capacity_cost": _calculate_item_capacity_cost(item_key, raw_candidate.get("storage_space")),
            }
        )

    loot_items: dict[str, int] = {}
    remaining_draws = max(0, int(draw_count or 0))
    remaining_capacity = max(0, int(capacity or 0)) * _ITEM_LOOT_CAPACITY_SCALE

    # 每件库存对应一张抽取票；抽中后移除一张，实现按库存数量加权的无放回抽取。
    while remaining_draws > 0 and remaining_capacity > 0:
        eligible_candidates = [
            candidate
            for candidate in pool
            if candidate["remaining_quantity"] > 0 and candidate["capacity_cost"] <= remaining_capacity
        ]
        if not eligible_candidates:
            break

        # 只剩一种可装物品时结果已确定，批量结算可避免大量粮食逐件循环。
        if len(eligible_candidates) == 1:
            batch_candidate = eligible_candidates[0]
            selected_quantity = min(
                remaining_draws,
                batch_candidate["remaining_quantity"],
                remaining_capacity // batch_candidate["capacity_cost"],
            )
            if selected_quantity <= 0:
                break
            item_key = batch_candidate["item_key"]
            batch_candidate["remaining_quantity"] -= selected_quantity
            loot_items[item_key] = loot_items.get(item_key, 0) + selected_quantity
            remaining_draws -= selected_quantity
            remaining_capacity -= batch_candidate["capacity_cost"] * selected_quantity
            break

        total_weight = sum(candidate["remaining_quantity"] for candidate in eligible_candidates)
        if total_weight <= 0:
            break

        dominant_candidate = max(eligible_candidates, key=lambda candidate: candidate["remaining_quantity"])
        dominant_quantity = dominant_candidate["remaining_quantity"]
        other_quantity = total_weight - dominant_quantity
        if dominant_quantity >= _DOMINANT_BATCH_MIN_EXPECTED_RUN * (other_quantity + 1):
            dominant_cost = dominant_candidate["capacity_cost"]
            batch_limit = min(
                remaining_draws,
                dominant_quantity,
                remaining_capacity // dominant_cost,
            )
            for candidate in eligible_candidates:
                if candidate is dominant_candidate:
                    continue
                draws_until_ineligible = ((remaining_capacity - candidate["capacity_cost"]) // dominant_cost) + 1
                batch_limit = min(batch_limit, draws_until_ineligible)

            dominant_run_length = _sample_dominant_run_length(
                dominant_quantity,
                other_quantity,
                rng=rng,
            )
            selected_quantity = min(dominant_run_length, batch_limit)
            if selected_quantity > 0:
                item_key = dominant_candidate["item_key"]
                dominant_candidate["remaining_quantity"] -= selected_quantity
                loot_items[item_key] = loot_items.get(item_key, 0) + selected_quantity
                remaining_draws -= selected_quantity
                remaining_capacity -= dominant_cost * selected_quantity

            if dominant_run_length >= batch_limit:
                continue

            other_candidates = [candidate for candidate in eligible_candidates if candidate is not dominant_candidate]
            selected_candidate = _select_weighted_candidate(
                other_candidates,
                other_quantity,
                rng=rng,
            )
        else:
            selected_candidate = _select_weighted_candidate(
                eligible_candidates,
                total_weight,
                rng=rng,
            )

        if selected_candidate is None:
            break

        item_key = selected_candidate["item_key"]
        selected_candidate["remaining_quantity"] -= 1
        loot_items[item_key] = loot_items.get(item_key, 0) + 1
        remaining_draws -= 1
        remaining_capacity -= selected_candidate["capacity_cost"]

    return loot_items


def draw_weighted_item_loot_with_grain_fill(
    candidates: list[WeightedLootCandidate],
    *,
    non_grain_ratio: float,
    grain_ratio: float,
    capacity: int,
    rng: random.Random,
) -> dict[str, int]:
    """抽取非粮食物品，并用受比例保护的粮食填充剩余运力。

    粮食不参与非粮食物品的数量加权抽样，避免大库存粮食放大抽样次数或
    压制其他物品的命中概率。粮食仍受独立比例上限和剩余运力约束。
    """

    non_grain_candidates: list[WeightedLootCandidate] = []
    grain_quantity = 0
    capacity_costs: dict[str, int] = {}

    for raw_candidate in candidates:
        item_key = str(raw_candidate.get("item_key") or "").strip()
        quantity = safe_positive_int(raw_candidate.get("remaining_quantity"), 0)
        if not item_key or quantity <= 0:
            continue
        if item_key == _GRAIN_ITEM_KEY:
            grain_quantity += quantity
            continue
        non_grain_candidates.append(raw_candidate)
        capacity_costs[item_key] = _calculate_item_capacity_cost(item_key, raw_candidate.get("storage_space"))

    non_grain_total = sum(
        safe_positive_int(candidate.get("remaining_quantity"), 0) for candidate in non_grain_candidates
    )
    non_grain_draw_count = calculate_item_loot_draw_count(non_grain_total, non_grain_ratio)
    loot_items = draw_weighted_item_loot(
        non_grain_candidates,
        draw_count=non_grain_draw_count,
        capacity=capacity,
        rng=rng,
    )

    capacity_limit = max(0, int(capacity or 0)) * _ITEM_LOOT_CAPACITY_SCALE
    used_capacity = sum(
        safe_positive_int(quantity, 0) * capacity_costs.get(item_key, _ITEM_LOOT_CAPACITY_SCALE)
        for item_key, quantity in loot_items.items()
    )
    remaining_capacity = max(0, capacity_limit - used_capacity)
    grain_limit = calculate_item_loot_draw_count(grain_quantity, grain_ratio)
    grain_quantity_to_add = min(grain_limit, remaining_capacity // _GRAIN_CAPACITY_COST)
    if grain_quantity_to_add > 0:
        loot_items[_GRAIN_ITEM_KEY] = grain_quantity_to_add

    return loot_items


_PREMIUM_SPECIAL_ITEM_KEYS = frozenset({"gold_bar", "chunqiu_coin", "yijinjing"})
_BASIC_SUBCATEGORIES = frozenset({"crafting_material", "ranch_produce"})
_CHEST_OR_BOOK_SUBCATEGORIES = frozenset({"mission_chest", "guild_work_chest", "skill_book"})
_NON_BASIC_SUBCATEGORIES = frozenset({"guest_summon", "currency_supply", "manor_utility", "pvp_strategy"})


def classify_tiered_loot_candidate(
    candidate: Mapping[str, Any],
    *,
    medium_stack_max_qty: int = 5,
    premium_default_stack_max_qty: int = 3,
    premium_item_max_qty: Mapping[str, int] | None = None,
) -> tuple[str, bool, int | None]:
    """将可掠夺物品归入 (tier, is_unique_gear_like, single_item_max_qty)。

    tier 取值：
    - ``"premium"``: 高价值核心珍品（橙色全品类、紫招募/人物卡、易筋经、金条、春秋币）
    - ``"basic"``: 基础大宗物资（锻造材料、牧场产出、普通黑/绿药及经验果、常规杂物）
    - ``"medium"``: 其余中阶养成与常备物品
    """
    item_key = str(candidate.get("item_key") or "").strip()
    rarity = str(candidate.get("rarity") or "").strip().lower()
    effect_type = str(candidate.get("effect_type") or "").strip().lower()
    subcategory = str(candidate.get("subcategory") or "").strip().lower()

    is_unique_gear_like = (
        effect_type.startswith("equip_") or subcategory == "forge_blueprint" or item_key.endswith("_scroll")
    )
    is_chest_or_book = subcategory in _CHEST_OR_BOOK_SUBCATEGORIES

    if (
        rarity == "orange"
        or item_key in _PREMIUM_SPECIAL_ITEM_KEYS
        or (subcategory == "guest_summon" and rarity == "purple")
    ):
        cap_overrides = premium_item_max_qty or {}
        if item_key in cap_overrides:
            max_qty = max(1, safe_positive_int(cap_overrides[item_key], 1))
        elif is_unique_gear_like or is_chest_or_book:
            max_qty = 1
        else:
            max_qty = max(1, safe_positive_int(premium_default_stack_max_qty, 3))
        return "premium", is_unique_gear_like, max_qty

    if (
        subcategory in _BASIC_SUBCATEGORIES
        or (subcategory == "medicine_exp" and rarity in {"black", "gray", "green"})
        or (
            rarity in {"black", "gray"}
            and not is_unique_gear_like
            and not is_chest_or_book
            and subcategory not in _NON_BASIC_SUBCATEGORIES
        )
    ):
        return "basic", False, None

    max_qty = 1 if (is_unique_gear_like or is_chest_or_book) else max(1, safe_positive_int(medium_stack_max_qty, 5))
    return "medium", is_unique_gear_like, max_qty


def _roll_tiered_candidate_quantity(
    *,
    tier: str,
    is_single_unit_item: bool,
    quantity: int,
    max_qty: int | None,
    loot_multiplier: float,
    rng: random.Random,
    basic_min_percent: float,
    basic_max_percent: float,
    basic_small_stock_unit_chance: float,
    medium_min_percent: float,
    medium_max_percent: float,
    medium_small_stock_threshold: int,
    medium_single_drop_chance: float,
    premium_min_percent: float,
    premium_max_percent: float,
    premium_small_stock_threshold: int,
    premium_single_unit_chance: float,
    premium_small_stock_max_chance: float,
    premium_unique_drop_chance: float,
) -> int:
    if quantity <= 0 or loot_multiplier <= 0:
        return 0

    if tier == "premium":
        if is_single_unit_item:
            unit_prob = min(1.0, max(0.0, premium_unique_drop_chance * loot_multiplier))
            hit_prob = 1.0 - (1.0 - unit_prob) ** quantity
            return 1 if rng.random() < hit_prob else 0

        resolved_max = max(1, int(max_qty or 1))
        if quantity < premium_small_stock_threshold:
            hit_prob = min(quantity * premium_single_unit_chance, premium_small_stock_max_chance) * loot_multiplier
            return 1 if rng.random() < min(1.0, max(0.0, hit_prob)) else 0

        if resolved_max == 1 and loot_multiplier < 1.0:
            return 1 if rng.random() < loot_multiplier else 0

        effective_cap = max(1, int(resolved_max * loot_multiplier))
        ratio = rng.uniform(premium_min_percent, premium_max_percent)
        expected = quantity * ratio * loot_multiplier
        raw = int(expected)
        if raw > 0:
            return min(quantity, effective_cap, raw)
        if loot_multiplier >= 1.0:
            return min(quantity, effective_cap, 1)
        return 1 if rng.random() < min(1.0, max(0.0, expected)) else 0

    if tier == "medium":
        resolved_max = max(1, int(max_qty or 1))
        if is_single_unit_item or resolved_max == 1:
            unit_prob = min(1.0, max(0.0, medium_single_drop_chance * loot_multiplier))
            hit_prob = 1.0 - (1.0 - unit_prob) ** quantity
            return 1 if rng.random() < hit_prob else 0

        effective_cap = max(1, int(resolved_max * loot_multiplier))
        if quantity < medium_small_stock_threshold:
            unit_prob = min(1.0, max(0.0, medium_single_drop_chance * loot_multiplier))
            hits = sum(1 for _ in range(quantity) if rng.random() < unit_prob)
            return min(quantity, effective_cap, hits)

        ratio = rng.uniform(medium_min_percent, medium_max_percent)
        expected = quantity * ratio * loot_multiplier
        raw = int(expected)
        if raw > 0:
            return min(quantity, effective_cap, raw)
        if loot_multiplier >= 1.0:
            return min(quantity, effective_cap, 1)
        return 1 if rng.random() < min(1.0, max(0.0, expected)) else 0

    # tier == "basic"：按 10%~20% 比例 + 小数部分随机舍入，避免 1~9 件小库存出现归零断层。
    ratio = rng.uniform(basic_min_percent, basic_max_percent)
    expected = quantity * ratio * loot_multiplier
    base_qty = int(expected)
    extra = 1 if rng.random() < (expected - base_qty) else 0
    return min(quantity, base_qty + extra)


def draw_tiered_item_loot_with_grain_fill(
    candidates: list[TieredLootCandidate],
    *,
    capacity: int,
    rng: random.Random,
    loot_multiplier: float = 1.0,
    grain_ratio: float = 0.20,
    basic_min_percent: float = 0.10,
    basic_max_percent: float = 0.20,
    basic_small_stock_unit_chance: float = 0.15,
    basic_single_item_capacity_ratio: float = 0.25,
    medium_min_percent: float = 0.08,
    medium_max_percent: float = 0.12,
    medium_small_stock_threshold: int = 5,
    medium_single_drop_chance: float = 0.10,
    medium_stack_max_qty: int = 5,
    premium_min_percent: float = 0.03,
    premium_max_percent: float = 0.05,
    premium_small_stock_threshold: int = 10,
    premium_single_unit_chance: float = 0.05,
    premium_small_stock_max_chance: float = 0.20,
    premium_unique_drop_chance: float = 0.06,
    single_raid_unique_item_max_total: int = 2,
    premium_default_stack_max_qty: int = 3,
    premium_item_max_qty: Mapping[str, int] | None = None,
) -> dict[str, int]:
    """按物品种类独立判定并分层封顶掠夺，优先装入珍品/中阶物品，再用基础物资与粮食填充剩余运力。

    - 所有仓库未绑定可交易物品均可参与，不因囤积大宗低价物资而稀释高价值物品概率；
    - 单种基础大宗物资最多占用总物品运力的指定比例，堵死垃圾垫仓；
    - 高价值核心珍品按单种上限与单场孤品总上限控制，防止一次战败被抄底。
    """
    resolved_multiplier = min(1.0, max(0.0, float(loot_multiplier)))
    capacity_limit = max(0, int(capacity or 0)) * _ITEM_LOOT_CAPACITY_SCALE
    if resolved_multiplier <= 0 or capacity_limit <= 0:
        return {}

    grain_quantity = 0
    non_grain: list[TieredLootCandidate] = []
    for raw in candidates:
        item_key = str(raw.get("item_key") or "").strip()
        quantity = safe_positive_int(raw.get("remaining_quantity"), 0)
        if not item_key or quantity <= 0:
            continue
        if item_key == _GRAIN_ITEM_KEY:
            grain_quantity += quantity
            continue
        non_grain.append(
            {
                "item_key": item_key,
                "remaining_quantity": quantity,
                "storage_space": safe_positive_int(raw.get("storage_space"), 1),
                "rarity": str(raw.get("rarity") or ""),
                "effect_type": str(raw.get("effect_type") or ""),
                "category": str(raw.get("category") or ""),
                "subcategory": str(raw.get("subcategory") or ""),
            }
        )

    non_grain.sort(key=lambda row: row["item_key"])

    priority_picks: list[tuple[str, int, int, bool]] = []
    basic_picks: list[tuple[str, int, int]] = []

    for candidate in non_grain:
        tier, is_unique_gear_like, max_qty = classify_tiered_loot_candidate(
            candidate,
            medium_stack_max_qty=medium_stack_max_qty,
            premium_default_stack_max_qty=premium_default_stack_max_qty,
            premium_item_max_qty=premium_item_max_qty,
        )
        is_single_unit_item = is_unique_gear_like or (
            str(candidate.get("subcategory") or "").strip().lower() in _CHEST_OR_BOOK_SUBCATEGORIES
        )
        drawn = _roll_tiered_candidate_quantity(
            tier=tier,
            is_single_unit_item=is_single_unit_item,
            quantity=candidate["remaining_quantity"],
            max_qty=max_qty,
            loot_multiplier=resolved_multiplier,
            rng=rng,
            basic_min_percent=basic_min_percent,
            basic_max_percent=basic_max_percent,
            basic_small_stock_unit_chance=basic_small_stock_unit_chance,
            medium_min_percent=medium_min_percent,
            medium_max_percent=medium_max_percent,
            medium_small_stock_threshold=medium_small_stock_threshold,
            medium_single_drop_chance=medium_single_drop_chance,
            premium_min_percent=premium_min_percent,
            premium_max_percent=premium_max_percent,
            premium_small_stock_threshold=premium_small_stock_threshold,
            premium_single_unit_chance=premium_single_unit_chance,
            premium_small_stock_max_chance=premium_small_stock_max_chance,
            premium_unique_drop_chance=premium_unique_drop_chance,
        )
        if drawn <= 0:
            continue
        cost = _calculate_item_capacity_cost(candidate["item_key"], candidate["storage_space"])
        if tier == "basic":
            basic_picks.append((candidate["item_key"], drawn, cost))
        else:
            priority_picks.append((candidate["item_key"], drawn, cost, is_unique_gear_like))

    rng.shuffle(priority_picks)
    rng.shuffle(basic_picks)

    loot_items: dict[str, int] = {}
    remaining_capacity = capacity_limit
    unique_total_cap = max(1, int(safe_positive_int(single_raid_unique_item_max_total, 2) * resolved_multiplier))
    unique_taken = 0

    for item_key, drawn, cost, is_unique_gear_like in priority_picks:
        if remaining_capacity < cost:
            continue
        if is_unique_gear_like:
            remaining_unique = unique_total_cap - unique_taken
            if remaining_unique <= 0:
                continue
            take = min(drawn, remaining_unique, remaining_capacity // cost)
        else:
            take = min(drawn, remaining_capacity // cost)
        if take <= 0:
            continue
        loot_items[item_key] = loot_items.get(item_key, 0) + take
        remaining_capacity -= take * cost
        if is_unique_gear_like:
            unique_taken += take

    per_basic_cap = int(capacity_limit * min(1.0, max(0.0, float(basic_single_item_capacity_ratio))))
    for item_key, drawn, cost in basic_picks:
        if remaining_capacity < cost:
            continue
        effective_budget = min(remaining_capacity, max(cost, per_basic_cap))
        take = min(drawn, effective_budget // cost)
        if take <= 0:
            continue
        loot_items[item_key] = loot_items.get(item_key, 0) + take
        remaining_capacity -= take * cost

    grain_limit = calculate_item_loot_draw_count(grain_quantity, grain_ratio * resolved_multiplier)
    grain_to_add = min(grain_limit, remaining_capacity // _GRAIN_CAPACITY_COST)
    if grain_to_add > 0:
        loot_items[_GRAIN_ITEM_KEY] = grain_to_add

    return loot_items
