"""集市动态参考价与单价上下限区间计算（含近 7 日成交中位数校准与零价道具参考估值）。"""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from core.config import TRADE
from core.utils import safe_int
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from trade.models import MarketTransaction

logger = logging.getLogger(__name__)
MARKET_PRICE_BOUNDS_CACHE_TIMEOUT_SECONDS = 30
MARKET_PRICE_BOUNDS_VERSION_CACHE_TIMEOUT_SECONDS = 3600
MARKET_PRICE_BOUNDS_GLOBAL_VERSION_KEY = "trade:market_price_bounds:v2:epoch"
MARKET_PRICE_BOUNDS_TEMPLATE_VERSION_PREFIX = "trade:market_price_bounds:v2:tpl_ver"
_local_global_cache_epoch = 0

DEFAULT_RARITY_FALLBACK_REFERENCE_PRICES: dict[str, int] = {
    "black": 5_000,
    "gray": 5_000,
    "green": 20_000,
    "red": 50_000,
    "blue": 100_000,
    "purple": 300_000,
    "orange": 1_000_000,
}

EQUIPMENT_EFFECT_TYPES: frozenset[str] = frozenset(
    {
        "equip_helmet",
        "equip_armor",
        "equip_shoes",
        "equip_weapon",
        "equip_mount",
        "equip_ornament",
    }
)
VALID_MARKET_PRICING_CATEGORIES: frozenset[str] = frozenset({"equip_device", "equipment", "forge_blueprint"})
VALID_MARKET_PRICING_RARITIES: frozenset[str] = frozenset({"black", "gray", "green", "blue", "purple", "orange", "red"})


def _resolve_market_pricing_category(item_template: Any) -> str:
    """识别参与集市品类参考价规则的物品归属（仅用于集市参考价，不影响商铺回收价）。"""
    effect_type = str(getattr(item_template, "effect_type", "") or "").strip().lower()
    if effect_type == "equip_device":
        return "equip_device"
    if effect_type in EQUIPMENT_EFFECT_TYPES:
        return "equipment"
    subcat = (
        str(getattr(item_template, "resolved_subcategory", None) or getattr(item_template, "subcategory", None) or "")
        .strip()
        .lower()
    )
    if subcat == "forge_blueprint":
        return "forge_blueprint"
    item_key = str(getattr(item_template, "key", "") or "").strip().lower()
    if item_key.startswith("blueprint_"):
        return "forge_blueprint"
    return ""


def _resolve_affix_multiplier(pricing_rules: dict[str, Any]) -> float:
    raw = pricing_rules.get("affix_equipment_multiplier", 1.0)
    if isinstance(raw, bool):
        return 1.0
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return parsed if parsed >= 1.0 else 1.0


@dataclass(frozen=True)
class MarketPriceBounds:
    """单件商品在集市的参考价及允许定价上下限。"""

    base_reference_price: int
    reference_price: int
    min_unit_price: int
    max_unit_price: int
    used_market_median: bool = False
    sample_count: int = 0


def get_item_base_reference_price(item_template: Any, *, pricing_rules: dict[str, Any]) -> int:
    """获取物品静态基础集市参考估值（与 NPC 商铺回收价 ItemTemplate.price 解耦）：

    优先级：
    1. reference_price_overrides 单品精确覆盖（词条装自动继承基础装备覆盖价并叠加词条倍率）；
    2. category_reference_rules 品类 + 稀有度规则（机关 / 装备 / 锻造图纸）；
    3. ItemTemplate.price（若带随机词条则叠加词条倍率）；
    4. 稀有度兜底估值（仅模板价为 0 且未命中上述规则时使用）。
    """
    item_key = str(getattr(item_template, "key", "") or "").strip()
    payload = getattr(item_template, "effect_payload", None)
    base_key = str(payload.get("equipment_base_key") or "").strip() if isinstance(payload, dict) else ""
    has_affix = bool(isinstance(payload, dict) and str(payload.get("equipment_affix") or "").strip())
    affix_mult = _resolve_affix_multiplier(pricing_rules) if has_affix else 1.0

    overrides = pricing_rules.get("reference_price_overrides") or {}
    if item_key:
        direct_override = max(0, safe_int(overrides.get(item_key, 0), 0))
        if direct_override > 0:
            return direct_override
    if base_key:
        base_override = max(0, safe_int(overrides.get(base_key, 0), 0))
        if base_override > 0:
            return max(1, int(round(base_override * affix_mult)))

    template_price = max(0, safe_int(getattr(item_template, "price", 0), 0))
    rarity = str(getattr(item_template, "rarity", "") or "").strip().lower()

    category = _resolve_market_pricing_category(item_template)
    category_rules = pricing_rules.get("category_reference_rules") or {}
    tier_rule = (category_rules.get(category) or {}).get(rarity) if category else None
    if isinstance(tier_rule, dict):
        fixed_price = max(0, safe_int(tier_rule.get("fixed", 0), 0))
        if fixed_price > 0:
            return max(1, int(round(fixed_price * affix_mult)))
        raw_mult = tier_rule.get("multiplier")
        if not isinstance(raw_mult, bool) and raw_mult is not None:
            try:
                mult = float(raw_mult)
            except (TypeError, ValueError):
                mult = 0.0
            if mult > 0 and template_price > 0:
                min_price = max(0, safe_int(tier_rule.get("min_price", 0), 0))
                base_computed = max(1, min_price, int(round(template_price * mult)))
                return max(1, int(round(base_computed * affix_mult)))

    if template_price > 0:
        return max(1, int(round(template_price * affix_mult)))

    return DEFAULT_RARITY_FALLBACK_REFERENCE_PRICES.get(rarity, 10_000)


def _compute_bounds_from_samples(
    base_reference_price: int,
    unit_price_samples: list[int],
    *,
    pricing_rules: dict[str, Any],
    max_price_cap: int,
) -> MarketPriceBounds:
    min_multiplier = float(pricing_rules["min_multiplier"])
    max_multiplier = float(pricing_rules["max_multiplier"])
    min_median_samples = int(pricing_rules["min_median_samples"])
    median_floor_ratio = float(pricing_rules["median_floor_ratio"])
    median_ceiling_ratio = float(pricing_rules["median_ceiling_ratio"])

    base_ref = max(1, int(base_reference_price))
    hard_floor = max(1, min(max_price_cap, int(round(base_ref * median_floor_ratio))))
    hard_ceiling = min(max_price_cap, max(hard_floor, int(round(base_ref * median_ceiling_ratio))))

    effective_reference = base_ref
    used_market_median = False
    sample_count = len(unit_price_samples)

    if sample_count >= min_median_samples:
        raw_median = int(round(float(median(unit_price_samples))))
        effective_reference = max(hard_floor, min(hard_ceiling, raw_median))
        used_market_median = True

    raw_min = int(round(effective_reference * min_multiplier))
    raw_max = int(round(effective_reference * max_multiplier))
    min_unit_price = max(hard_floor, min(hard_ceiling, raw_min))
    max_unit_price = min(hard_ceiling, max(min_unit_price, raw_max))
    reference_price = max(min_unit_price, min(max_unit_price, effective_reference))

    return MarketPriceBounds(
        base_reference_price=base_reference_price,
        reference_price=reference_price,
        min_unit_price=min_unit_price,
        max_unit_price=max_unit_price,
        used_market_median=used_market_median,
        sample_count=sample_count,
    )


def get_item_static_market_price_bounds(
    item_template: Any,
    *,
    pricing_rules: dict[str, Any],
    max_price_cap: int = TRADE.MAX_PRICE,
) -> MarketPriceBounds:
    """无数据库依赖的静态定价区间计算（保留估值覆盖、稀有度兜底与倍率限制）。"""
    base_ref = get_item_base_reference_price(item_template, pricing_rules=pricing_rules)
    return _compute_bounds_from_samples(
        base_ref,
        [],
        pricing_rules=pricing_rules,
        max_price_cap=max_price_cap,
    )


def _template_version_cache_key(template_id: int) -> str:
    return f"{MARKET_PRICE_BOUNDS_TEMPLATE_VERSION_PREFIX}:{int(template_id)}"


def _bump_cache_version(key: str, *, fallback_token: int = 1) -> None:
    """递增共享缓存中的版本号；缓存不可用时静默降级。"""
    try:
        try:
            cache.incr(key)
            return
        except (ValueError, TypeError):
            pass
        if not cache.add(key, fallback_token, timeout=MARKET_PRICE_BOUNDS_VERSION_CACHE_TIMEOUT_SECONDS):
            try:
                cache.incr(key)
            except (ValueError, TypeError):
                cache.set(key, fallback_token, timeout=MARKET_PRICE_BOUNDS_VERSION_CACHE_TIMEOUT_SECONDS)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.debug("market price bounds version bump skipped: key=%s", key, exc_info=True)


def clear_market_price_bounds_cache() -> None:
    """提升全局定价缓存纪元，使所有物品模板的动态定价缓存立即失效。"""
    global _local_global_cache_epoch
    _local_global_cache_epoch += 1
    _bump_cache_version(
        MARKET_PRICE_BOUNDS_GLOBAL_VERSION_KEY,
        fallback_token=max(1, _local_global_cache_epoch),
    )


def invalidate_market_price_bounds_cache(template_id: int) -> None:
    """仅使单个物品模板的动态定价缓存失效（成交提交后由 on_commit 触发）。"""
    _bump_cache_version(_template_version_cache_key(int(template_id)), fallback_token=1)


def _build_rules_hash(*, pricing_rules: dict[str, Any], max_price_cap: int) -> str:
    rules_sig = (
        f"{pricing_rules['min_multiplier']}:{pricing_rules['max_multiplier']}:"
        f"{pricing_rules['median_window_days']}:{pricing_rules['min_median_samples']}:"
        f"{pricing_rules.get('median_min_account_age_days', 0)}:"
        f"{pricing_rules['median_floor_ratio']}:{pricing_rules['median_ceiling_ratio']}:{max_price_cap}"
    )
    return hashlib.sha256(rules_sig.encode("utf-8")).hexdigest()[:16]


def _build_template_price_bounds_cache_key(
    template_id: int,
    *,
    base_ref: int,
    version: str,
    rules_hash: str,
) -> str:
    return f"trade:market_price_bounds:v2:{version}:{template_id}:{base_ref}:{rules_hash}"


def compute_market_price_bounds_batch(
    item_templates: Iterable[Any],
    *,
    pricing_rules: dict[str, Any],
    max_price_cap: int = TRADE.MAX_PRICE,
    now: datetime | None = None,
) -> dict[int, MarketPriceBounds]:
    """批量计算多个物品模板的集市动态定价区间（按物品模板粒度缓存，仅对缓存未命中模板查库）。"""
    templates_by_id: dict[int, Any] = {}
    for template in item_templates:
        template_id = getattr(template, "pk", None) or getattr(template, "id", None)
        if template_id is not None:
            templates_by_id[int(template_id)] = template
    if not templates_by_id:
        return {}

    base_refs_by_id = {
        template_id: get_item_base_reference_price(template, pricing_rules=pricing_rules)
        for template_id, template in templates_by_id.items()
    }

    use_cache = now is None and not transaction.get_connection().in_atomic_block
    results: dict[int, MarketPriceBounds] = {}
    cache_keys_by_template_id: dict[int, str] = {}
    missing_template_ids: list[int] = list(templates_by_id.keys())

    if use_cache:
        rules_hash = _build_rules_hash(pricing_rules=pricing_rules, max_price_cap=max_price_cap)
        version_keys = [
            MARKET_PRICE_BOUNDS_GLOBAL_VERSION_KEY,
            *(_template_version_cache_key(tid) for tid in templates_by_id),
        ]
        try:
            version_map = cache.get_many(version_keys)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            version_map = {}
            use_cache = False

        if use_cache:
            cached_global_ver = safe_int(version_map.get(MARKET_PRICE_BOUNDS_GLOBAL_VERSION_KEY), 0)
            for template_id, base_ref in base_refs_by_id.items():
                tpl_ver = safe_int(version_map.get(_template_version_cache_key(template_id)), 0)
                version = f"{cached_global_ver}.{_local_global_cache_epoch}.{tpl_ver}"
                cache_keys_by_template_id[template_id] = _build_template_price_bounds_cache_key(
                    template_id,
                    base_ref=base_ref,
                    version=version,
                    rules_hash=rules_hash,
                )
            try:
                cached_map = cache.get_many(list(cache_keys_by_template_id.values()))
            except CACHE_INFRASTRUCTURE_EXCEPTIONS:
                cached_map = {}
                use_cache = False

            if use_cache:
                missing_template_ids = []
                for template_id, cache_key in cache_keys_by_template_id.items():
                    cached_bounds = cached_map.get(cache_key)
                    if isinstance(cached_bounds, MarketPriceBounds):
                        results[template_id] = cached_bounds
                    else:
                        missing_template_ids.append(template_id)
                if not missing_template_ids:
                    return results

    current_time = now or timezone.now()
    window_days = max(1, int(pricing_rules["median_window_days"]))
    window_start = current_time - timedelta(days=window_days)

    samples_by_template_id: dict[int, list[int]] = defaultdict(list)
    seen_listings_by_template: dict[int, set[int]] = defaultdict(set)
    seen_pairs_by_template: dict[int, set[tuple[int, int]]] = defaultdict(set)
    distinct_buyers_by_template: dict[int, set[int]] = defaultdict(set)
    distinct_sellers_by_template: dict[int, set[int]] = defaultdict(set)

    min_account_age_days = max(0, safe_int(pricing_rules.get("median_min_account_age_days", 0), 0))
    age_cutoff = current_time - timedelta(days=min_account_age_days) if min_account_age_days > 0 else None

    rows = (
        MarketTransaction.objects.filter(
            listing__item_template_id__in=missing_template_ids,
            transaction_at__gte=window_start,
            transaction_at__lte=current_time,
            quantity__gt=0,
        )
        .order_by("-transaction_at", "-id")
        .values_list(
            "listing_id",
            "listing__item_template_id",
            "listing__seller_id",
            "buyer_id",
            "total_price",
            "quantity",
            "listing__seller__user__date_joined",
            "buyer__user__date_joined",
        )
    )
    for listing_id, template_id, seller_id, buyer_id, total_price, quantity, seller_joined, buyer_joined in rows:
        if not quantity or total_price <= 0:
            continue
        # 仅允许达到最低账龄的非新号样本参与 7 日中位数校准，防止批量新号联合控价；缺失注册时间按 fail-closed 排除。
        if age_cutoff is not None:
            if seller_joined is None or buyer_joined is None:
                continue
            s_joined = (
                timezone.make_aware(seller_joined, timezone.get_current_timezone())
                if timezone.is_naive(seller_joined)
                else seller_joined
            )
            if s_joined > age_cutoff:
                continue
            b_joined = (
                timezone.make_aware(buyer_joined, timezone.get_current_timezone())
                if timezone.is_naive(buyer_joined)
                else buyer_joined
            )
            if b_joined > age_cutoff:
                continue
        tpl_id = int(template_id)
        lid = int(listing_id)
        # 同一挂单分批拆买只计 1 个样本，防止单笔挂单拆买 N 次淹没全服中位数。
        if lid in seen_listings_by_template[tpl_id]:
            continue
        # 同一买卖对手方（不区分买卖方向）在统计窗口内每类物品最多计 1 个样本，防双号对倒刷中位数。
        pair_key: tuple[int, int] | None = None
        if seller_id is not None and buyer_id is not None:
            s_id = int(seller_id)
            b_id = int(buyer_id)
            pair_key = (s_id, b_id) if s_id <= b_id else (b_id, s_id)
            if pair_key in seen_pairs_by_template[tpl_id]:
                continue
        seen_listings_by_template[tpl_id].add(lid)
        if pair_key is not None:
            seen_pairs_by_template[tpl_id].add(pair_key)
        if buyer_id is not None:
            distinct_buyers_by_template[tpl_id].add(int(buyer_id))
        if seller_id is not None:
            distinct_sellers_by_template[tpl_id].add(int(seller_id))
        unit_price = max(1, int(total_price) // int(quantity))
        samples_by_template_id[tpl_id].append(unit_price)

    min_median_samples = max(1, int(pricing_rules["min_median_samples"]))
    newly_computed_cache_entries: dict[str, MarketPriceBounds] = {}
    for template_id in missing_template_ids:
        base_ref = base_refs_by_id[template_id]
        raw_samples = samples_by_template_id.get(template_id, [])
        # 独立买家数与独立卖家数须对称达到最小样本门槛，同时防范「单买家多小号卖家」与「单卖家多小号买家」操纵 7 日中位数。
        has_enough_market_depth = (
            len(distinct_buyers_by_template.get(template_id, ())) >= min_median_samples
            and len(distinct_sellers_by_template.get(template_id, ())) >= min_median_samples
        )
        effective_samples = raw_samples if has_enough_market_depth else []
        computed_bounds = _compute_bounds_from_samples(
            base_ref,
            effective_samples,
            pricing_rules=pricing_rules,
            max_price_cap=max_price_cap,
        )
        results[template_id] = computed_bounds
        if use_cache and template_id in cache_keys_by_template_id:
            newly_computed_cache_entries[cache_keys_by_template_id[template_id]] = computed_bounds

    if newly_computed_cache_entries:
        try:
            cache.set_many(newly_computed_cache_entries, timeout=MARKET_PRICE_BOUNDS_CACHE_TIMEOUT_SECONDS)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.debug("market price bounds cache.set_many skipped", exc_info=True)
    return results


def get_market_price_bounds(
    item_template: Any,
    *,
    pricing_rules: dict[str, Any],
    max_price_cap: int = TRADE.MAX_PRICE,
    now: datetime | None = None,
) -> MarketPriceBounds:
    """计算单个物品模板的集市动态定价区间。"""
    template_id = getattr(item_template, "pk", None) or getattr(item_template, "id", None)
    if template_id is not None:
        batch = compute_market_price_bounds_batch(
            [item_template],
            pricing_rules=pricing_rules,
            max_price_cap=max_price_cap,
            now=now,
        )
        if int(template_id) in batch:
            return batch[int(template_id)]

    return get_item_static_market_price_bounds(
        item_template,
        pricing_rules=pricing_rules,
        max_price_cap=max_price_cap,
    )
