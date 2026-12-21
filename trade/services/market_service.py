"""
交易行服务层
"""

from __future__ import annotations

import logging
import math
import random
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import F, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from core.config import TRADE
from core.exceptions import InsufficientResourceError, InsufficientStockError, TradeValidationError
from core.utils import safe_int
from core.utils.db_locks import self_lock_targets
from core.utils.yaml_loader import load_yaml_data
from gameplay.item_categories import build_item_category_q, build_item_rarity_q
from gameplay.models import InventoryItem, ItemTemplate, Manor, ResourceEvent
from gameplay.services.inventory.core import add_item_to_inventory_locked, consume_inventory_item_locked
from gameplay.services.resources import grant_resources_locked, spend_resources_locked
from gameplay.services.utils.cache import CACHE_TIMEOUT_SHORT, CacheKeys, get_or_set, invalidate_market_stats_cache
from gameplay.services.utils.messages import create_message
from gameplay.services.utils.notifications import notify_user
from trade.models import MarketListing, MarketTransaction
from trade.services import market_notification_helpers as _market_notification_helpers
from trade.services.access import TradeAccessStatus, evaluate_trade_access, get_trade_prestige, require_trade_access
from trade.services.auction_service import get_frozen_gold_bars_locked
from trade.services.market_expiration import expire_listings_queryset as _expire_listings_queryset_impl
from trade.services.market_pricing import (
    VALID_MARKET_PRICING_CATEGORIES,
    VALID_MARKET_PRICING_RARITIES,
    MarketPriceBounds,
    clear_market_price_bounds_cache,
    compute_market_price_bounds_batch,
)
from trade.services.market_pricing import get_item_static_market_price_bounds as _get_item_static_market_price_bounds
from trade.services.market_pricing import get_market_price_bounds, invalidate_market_price_bounds_cache

logger = logging.getLogger(__name__)
_visibility_rng = random.SystemRandom()

TRADE_MARKET_RULES_PATH = Path(settings.BASE_DIR) / "data" / "trade_market_rules.yaml"
DEFAULT_REFERENCE_PRICE_OVERRIDES: dict[str, int] = {
    "yijinjing": 500_000,
    "millennium_zhuguo": 1_000_000,
    "dark_sword_force": 1_500_000,
    "dark_sword_intellect": 1_500_000,
    "dark_sword_defense": 1_500_000,
    "dark_sword_agility": 1_500_000,
    "guild_slave_card": 100_000,
    "guild_theft_card": 150_000,
    "guild_injury_card": 100_000,
    "guild_grain_boost_card": 150_000,
    "guild_silver_boost_card": 150_000,
    "guild_sheep_wrath": 400_000,
}
DEFAULT_AFFIX_EQUIPMENT_MULTIPLIER: float = 1.5
DEFAULT_CATEGORY_REFERENCE_RULES: dict[str, dict[str, dict[str, Any]]] = {
    "equip_device": {
        "green": {"fixed": 120_000},
        "blue": {"fixed": 400_000},
        "purple": {"fixed": 1_500_000},
        "orange": {"fixed": 3_000_000},
    },
    "equipment": {
        "blue": {"multiplier": 8.0},
        "purple": {"multiplier": 25.0},
        "orange": {"multiplier": 40.0},
    },
    "forge_blueprint": {
        "green": {"fixed": 20_000},
        "blue": {"fixed": 30_000},
        "purple": {"fixed": 300_000},
        "orange": {"fixed": 2_000_000},
    },
}
DEFAULT_TRADE_MARKET_RULES: dict[str, Any] = {
    "listing_fees": {7200: 5000, 28800: 10000, 86400: 20000},
    "pricing": {
        "min_multiplier": TRADE.MIN_PRICE_MULTIPLIER,
        "max_multiplier": TRADE.MAX_PRICE_MULTIPLIER,
        "median_window_days": 7,
        "min_median_samples": 5,
        "median_min_account_age_days": 7,
        "median_floor_ratio": 0.5,
        "median_ceiling_ratio": 3.0,
        "affix_equipment_multiplier": DEFAULT_AFFIX_EQUIPMENT_MULTIPLIER,
        "category_reference_rules": DEFAULT_CATEGORY_REFERENCE_RULES,
        "reference_price_overrides": dict(DEFAULT_REFERENCE_PRICE_OVERRIDES),
    },
    "visibility_delay": {
        "enabled": True,
        "min_seconds": 180,
        "max_seconds": 900,
    },
    "anti_directed_trade": {
        "high_deviation_ratio": 1.5,
        "low_deviation_ratio": 0.85,
        "extreme_low_ratio": 0.7,
        "max_active_listings_per_seller": 20,
        "mentor_min_account_age_days": 14,
        "mentor_min_prestige": 5000,
        "mentee_max_account_age_days": 14,
        "mentee_max_prestige_ratio": 0.5,
        "mentor_max_trades_window": 5,
        "mentor_max_net_surplus_silver": 5_000_000,
        "mentor_max_distinct_senders": 2,
        "alt_feeding_min_trades": 2,
        "alt_feeding_fan_in_senders": 2,
        "soft_lock_high_ratio": 1.5,
        "soft_lock_low_ratio": 0.85,
        "bank_low_tier_min_prestige": 2000,
        "bank_low_tier_min_account_age_days": 3,
        "bank_low_tier_daily_limit": 2,
    },
}


def _to_positive_float(raw: Any, default: float) -> float:
    if isinstance(raw, bool):
        return default
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) and parsed > 0 else default


def _to_non_negative_int(raw: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _copy_category_reference_rules(raw: Any) -> dict[str, dict[str, dict[str, Any]]]:
    source = raw if isinstance(raw, dict) else DEFAULT_CATEGORY_REFERENCE_RULES
    return {
        str(cat): {str(rar): dict(spec) for rar, spec in rar_map.items() if isinstance(spec, dict)}
        for cat, rar_map in source.items()
        if isinstance(rar_map, dict)
    }


def _normalize_category_reference_rules(raw: Any) -> dict[str, dict[str, dict[str, Any]]]:
    if not isinstance(raw, dict):
        return _copy_category_reference_rules(DEFAULT_CATEGORY_REFERENCE_RULES)
    normalized: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_cat, raw_rarities in raw.items():
        cat = str(raw_cat or "").strip().lower()
        if cat not in VALID_MARKET_PRICING_CATEGORIES or not isinstance(raw_rarities, dict):
            continue
        rarity_map: dict[str, dict[str, Any]] = {}
        for raw_rarity, raw_spec in raw_rarities.items():
            rarity = str(raw_rarity or "").strip().lower()
            if rarity not in VALID_MARKET_PRICING_RARITIES or not isinstance(raw_spec, dict):
                continue
            fixed_val = _to_non_negative_int(raw_spec.get("fixed"), 0, minimum=1)
            mult_val = _to_positive_float(raw_spec.get("multiplier"), 0.0)
            min_price_val = _to_non_negative_int(raw_spec.get("min_price"), 0, minimum=1)
            if fixed_val > 0:
                rarity_map[rarity] = {"fixed": fixed_val}
            elif mult_val > 0:
                entry: dict[str, Any] = {"multiplier": mult_val}
                if min_price_val > 0:
                    entry["min_price"] = min_price_val
                rarity_map[rarity] = entry
        if rarity_map:
            normalized[cat] = rarity_map
    return normalized


def _normalize_trade_market_rules(raw: Any) -> dict[str, Any]:
    raw_dict = raw if isinstance(raw, dict) else {}
    listing_fees_raw = raw_dict.get("listing_fees")
    if not isinstance(listing_fees_raw, dict):
        listing_fees_raw = DEFAULT_TRADE_MARKET_RULES["listing_fees"]

    listing_fees: dict[int, int] = {}
    for raw_duration, raw_fee in listing_fees_raw.items():
        if isinstance(raw_duration, bool) or isinstance(raw_fee, bool):
            continue
        try:
            duration = int(raw_duration)
            fee = int(raw_fee)
        except (TypeError, ValueError):
            continue
        if duration <= 0 or fee < 0:
            continue
        listing_fees[duration] = fee

    if not listing_fees:
        listing_fees = dict(DEFAULT_TRADE_MARKET_RULES["listing_fees"])

    default_pricing = DEFAULT_TRADE_MARKET_RULES["pricing"]
    pricing_raw_candidate = raw_dict.get("pricing")
    pricing_raw: dict[str, Any] = pricing_raw_candidate if isinstance(pricing_raw_candidate, dict) else {}
    min_mult = _to_positive_float(pricing_raw.get("min_multiplier"), float(default_pricing["min_multiplier"]))
    max_mult = _to_positive_float(pricing_raw.get("max_multiplier"), float(default_pricing["max_multiplier"]))
    if max_mult < min_mult:
        max_mult = min_mult
    median_floor = _to_positive_float(
        pricing_raw.get("median_floor_ratio"), float(default_pricing["median_floor_ratio"])
    )
    median_ceiling = _to_positive_float(
        pricing_raw.get("median_ceiling_ratio"), float(default_pricing["median_ceiling_ratio"])
    )
    if median_ceiling < median_floor:
        median_ceiling = median_floor
    overrides = dict(DEFAULT_REFERENCE_PRICE_OVERRIDES)
    overrides_raw = pricing_raw.get("reference_price_overrides")
    if isinstance(overrides_raw, dict):
        for raw_key, raw_price in overrides_raw.items():
            key = str(raw_key or "").strip()
            price_val = _to_non_negative_int(raw_price, 0, minimum=1)
            if key and price_val > 0:
                overrides[key] = price_val

    affix_mult = _to_positive_float(
        pricing_raw.get("affix_equipment_multiplier"),
        float(default_pricing["affix_equipment_multiplier"]),
    )
    if affix_mult < 1.0:
        affix_mult = float(default_pricing["affix_equipment_multiplier"])
    category_rules = _normalize_category_reference_rules(pricing_raw.get("category_reference_rules"))

    pricing = {
        "min_multiplier": min_mult,
        "max_multiplier": max_mult,
        "median_window_days": _to_non_negative_int(
            pricing_raw.get("median_window_days"), int(default_pricing["median_window_days"]), minimum=1
        ),
        "min_median_samples": _to_non_negative_int(
            pricing_raw.get("min_median_samples"), int(default_pricing["min_median_samples"]), minimum=1
        ),
        "median_min_account_age_days": _to_non_negative_int(
            pricing_raw.get("median_min_account_age_days"),
            int(default_pricing["median_min_account_age_days"]),
            minimum=0,
        ),
        "median_floor_ratio": median_floor,
        "median_ceiling_ratio": median_ceiling,
        "affix_equipment_multiplier": affix_mult,
        "category_reference_rules": category_rules,
        "reference_price_overrides": overrides,
    }

    default_delay = DEFAULT_TRADE_MARKET_RULES["visibility_delay"]
    delay_raw_candidate = raw_dict.get("visibility_delay")
    delay_raw: dict[str, Any] = delay_raw_candidate if isinstance(delay_raw_candidate, dict) else {}
    delay_enabled = (
        delay_raw.get("enabled") if isinstance(delay_raw.get("enabled"), bool) else bool(default_delay["enabled"])
    )
    delay_min = _to_non_negative_int(delay_raw.get("min_seconds"), int(default_delay["min_seconds"]), minimum=0)
    delay_max = _to_non_negative_int(delay_raw.get("max_seconds"), int(default_delay["max_seconds"]), minimum=0)
    if delay_max < delay_min:
        delay_max = delay_min
    visibility_delay = {
        "enabled": delay_enabled,
        "min_seconds": delay_min,
        "max_seconds": delay_max,
    }

    default_anti = DEFAULT_TRADE_MARKET_RULES["anti_directed_trade"]
    anti_raw_candidate = raw_dict.get("anti_directed_trade")
    anti_raw: dict[str, Any] = anti_raw_candidate if isinstance(anti_raw_candidate, dict) else {}
    low_dev_ratio = min(
        1.0,
        _to_positive_float(anti_raw.get("low_deviation_ratio"), float(default_anti["low_deviation_ratio"])),
    )
    anti_directed_trade = {
        "high_deviation_ratio": max(
            1.0,
            _to_positive_float(anti_raw.get("high_deviation_ratio"), float(default_anti["high_deviation_ratio"])),
        ),
        "low_deviation_ratio": low_dev_ratio,
        "extreme_low_ratio": min(
            low_dev_ratio,
            _to_positive_float(anti_raw.get("extreme_low_ratio"), float(default_anti["extreme_low_ratio"])),
        ),
        "max_active_listings_per_seller": _to_non_negative_int(
            anti_raw.get("max_active_listings_per_seller"),
            int(default_anti["max_active_listings_per_seller"]),
            minimum=0,
        ),
        "mentor_min_account_age_days": _to_non_negative_int(
            anti_raw.get("mentor_min_account_age_days"),
            int(default_anti["mentor_min_account_age_days"]),
            minimum=0,
        ),
        "mentor_min_prestige": _to_non_negative_int(
            anti_raw.get("mentor_min_prestige"),
            int(default_anti["mentor_min_prestige"]),
            minimum=0,
        ),
        "mentee_max_account_age_days": _to_non_negative_int(
            anti_raw.get("mentee_max_account_age_days"),
            int(default_anti["mentee_max_account_age_days"]),
            minimum=0,
        ),
        "mentee_max_prestige_ratio": min(
            1.0,
            _to_positive_float(
                anti_raw.get("mentee_max_prestige_ratio"),
                float(default_anti["mentee_max_prestige_ratio"]),
            ),
        ),
        "mentor_max_trades_window": _to_non_negative_int(
            anti_raw.get("mentor_max_trades_window"),
            int(default_anti["mentor_max_trades_window"]),
            minimum=0,
        ),
        "mentor_max_net_surplus_silver": _to_non_negative_int(
            anti_raw.get("mentor_max_net_surplus_silver"),
            int(default_anti["mentor_max_net_surplus_silver"]),
            minimum=0,
        ),
        "mentor_max_distinct_senders": _to_non_negative_int(
            anti_raw.get("mentor_max_distinct_senders"),
            int(default_anti["mentor_max_distinct_senders"]),
            minimum=0,
        ),
        "alt_feeding_min_trades": _to_non_negative_int(
            anti_raw.get("alt_feeding_min_trades"),
            int(default_anti["alt_feeding_min_trades"]),
            minimum=1,
        ),
        "alt_feeding_fan_in_senders": _to_non_negative_int(
            anti_raw.get("alt_feeding_fan_in_senders"),
            int(default_anti["alt_feeding_fan_in_senders"]),
            minimum=2,
        ),
        "soft_lock_high_ratio": max(
            1.0,
            _to_positive_float(anti_raw.get("soft_lock_high_ratio"), float(default_anti["soft_lock_high_ratio"])),
        ),
        "soft_lock_low_ratio": min(
            1.0,
            _to_positive_float(anti_raw.get("soft_lock_low_ratio"), float(default_anti["soft_lock_low_ratio"])),
        ),
        "bank_low_tier_min_prestige": _to_non_negative_int(
            anti_raw.get("bank_low_tier_min_prestige"),
            int(default_anti["bank_low_tier_min_prestige"]),
            minimum=0,
        ),
        "bank_low_tier_min_account_age_days": _to_non_negative_int(
            anti_raw.get("bank_low_tier_min_account_age_days"),
            int(default_anti["bank_low_tier_min_account_age_days"]),
            minimum=0,
        ),
        "bank_low_tier_daily_limit": _to_non_negative_int(
            anti_raw.get("bank_low_tier_daily_limit"),
            int(default_anti["bank_low_tier_daily_limit"]),
            minimum=0,
        ),
    }

    return {
        "listing_fees": listing_fees,
        "pricing": pricing,
        "visibility_delay": visibility_delay,
        "anti_directed_trade": anti_directed_trade,
    }


def _schedule_market_stats_cache_invalidation() -> None:
    """Invalidate market stats only after the surrounding write commits."""
    transaction.on_commit(invalidate_market_stats_cache)


def _schedule_market_price_bounds_cache_invalidation(item_template_id: int | None) -> None:
    """Invalidate per-template dynamic price bounds only after the surrounding purchase commits."""
    if item_template_id is None:
        return
    template_id = int(item_template_id)
    transaction.on_commit(lambda: invalidate_market_price_bounds_cache(template_id))


@lru_cache(maxsize=1)
def load_trade_market_rules() -> dict[str, Any]:
    raw = load_yaml_data(
        TRADE_MARKET_RULES_PATH,
        logger=logger,
        context="trade market rules",
        default=DEFAULT_TRADE_MARKET_RULES,
    )
    return _normalize_trade_market_rules(raw)


def clear_trade_market_rules_cache() -> None:
    global LISTING_FEES
    load_trade_market_rules.cache_clear()
    clear_market_price_bounds_cache()
    LISTING_FEES = get_listing_fees()


# 手续费配置
def get_anti_directed_trade_rules() -> dict[str, Any]:
    """Return normalized anti-directed-trade and mentor-vs-alt thresholds."""
    raw_rules = load_trade_market_rules()
    rules = raw_rules.get("anti_directed_trade") if isinstance(raw_rules, dict) else None
    if not isinstance(rules, dict):
        rules = DEFAULT_TRADE_MARKET_RULES["anti_directed_trade"]
    return {
        **DEFAULT_TRADE_MARKET_RULES["anti_directed_trade"],
        **rules,
    }


def get_bank_low_tier_rules() -> dict[str, int]:
    """Return bank low-tier gold-bar exchange guard thresholds."""
    rules = get_anti_directed_trade_rules()
    return {
        "min_prestige": int(rules["bank_low_tier_min_prestige"]),
        "min_account_age_days": int(rules["bank_low_tier_min_account_age_days"]),
        "daily_limit": int(rules["bank_low_tier_daily_limit"]),
    }


def get_listing_fees() -> dict[int, int]:
    """Return the latest normalized listing-fee rules."""
    return dict(load_trade_market_rules()["listing_fees"])


def get_allowed_listing_durations() -> frozenset[int]:
    """Return the current allowed listing durations as a stable runtime view."""
    return frozenset(get_listing_fees())


def get_pricing_rules() -> dict[str, Any]:
    """Return the latest normalized market pricing rules."""
    raw_rules = load_trade_market_rules()
    rules = raw_rules.get("pricing") if isinstance(raw_rules, dict) else None
    if not isinstance(rules, dict):
        rules = DEFAULT_TRADE_MARKET_RULES["pricing"]
    overrides = rules.get("reference_price_overrides")
    category_rules = rules.get("category_reference_rules")
    return {
        **DEFAULT_TRADE_MARKET_RULES["pricing"],
        **rules,
        "category_reference_rules": _copy_category_reference_rules(category_rules),
        "reference_price_overrides": dict(
            overrides if isinstance(overrides, dict) else DEFAULT_REFERENCE_PRICE_OVERRIDES
        ),
    }


def get_visibility_delay_rules() -> dict[str, Any]:
    """Return the latest normalized listing visibility-delay rules."""
    raw_rules = load_trade_market_rules()
    rules = raw_rules.get("visibility_delay") if isinstance(raw_rules, dict) else None
    if not isinstance(rules, dict):
        rules = DEFAULT_TRADE_MARKET_RULES["visibility_delay"]
    return {**DEFAULT_TRADE_MARKET_RULES["visibility_delay"], **rules}


def roll_listing_visibility_delay_seconds() -> int:
    """掷骰本次挂单的随机延迟公开秒数。"""
    delay_rules = get_visibility_delay_rules()
    if not delay_rules.get("enabled"):
        return 0
    min_seconds = max(0, int(delay_rules.get("min_seconds", 0)))
    max_seconds = max(min_seconds, int(delay_rules.get("max_seconds", min_seconds)))
    if max_seconds <= 0:
        return 0
    return _visibility_rng.randint(min_seconds, max_seconds)


def get_item_static_market_price_bounds(item_template: Any) -> MarketPriceBounds:
    """获取单件商品的静态定价参考与允许区间（不查成交表，供降级回退使用）。"""
    return _get_item_static_market_price_bounds(
        item_template,
        pricing_rules=get_pricing_rules(),
        max_price_cap=MAX_PRICE,
    )


def get_item_market_price_bounds(item_template: ItemTemplate) -> MarketPriceBounds:
    """获取单件商品当前的动态定价参考与允许区间。"""
    return get_market_price_bounds(
        item_template,
        pricing_rules=get_pricing_rules(),
        max_price_cap=MAX_PRICE,
    )


def get_items_market_price_bounds(item_templates: Any) -> dict[int, MarketPriceBounds]:
    """批量获取多个商品的动态定价参考与允许区间。"""
    return compute_market_price_bounds_batch(
        item_templates,
        pricing_rules=get_pricing_rules(),
        max_price_cap=MAX_PRICE,
    )


LISTING_FEES = get_listing_fees()

# 从 core.config 导入配置
MARKET_MIN_PRESTIGE = TRADE.MARKET_MIN_PRESTIGE
MARKET_MIN_ACCOUNT_AGE_DAYS = TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS
TRANSACTION_TAX_RATE = TRADE.TRANSACTION_TAX_RATE
MIN_PRICE_MULTIPLIER = TRADE.MIN_PRICE_MULTIPLIER
MAX_PRICE_MULTIPLIER = TRADE.MAX_PRICE_MULTIPLIER
MAX_PRICE = TRADE.MAX_PRICE
MAX_TOTAL_PRICE = TRADE.MAX_TOTAL_PRICE

ALLOWED_LISTING_ORDER_BY = {
    "listed_at",
    "-listed_at",
    "unit_price",
    "-unit_price",
    "total_price",
    "-total_price",
    "quantity",
    "-quantity",
    "expires_at",
    "-expires_at",
}


def get_market_prestige(manor: Manor) -> int:
    return get_trade_prestige(manor)


def get_market_access_status(manor: Any, *, now: datetime | None = None) -> TradeAccessStatus:
    return evaluate_trade_access(
        manor,
        min_prestige=MARKET_MIN_PRESTIGE,
        min_account_age_days=MARKET_MIN_ACCOUNT_AGE_DAYS,
        scene_label="集市购买和上架",
        now=now,
    )


def can_enter_market(manor: Manor) -> bool:
    return get_market_access_status(manor).allowed


def can_buy_or_list_on_market(manor: Manor) -> bool:
    return get_market_access_status(manor).allowed


def validate_market_buy_or_list_access(manor: Manor) -> None:
    require_trade_access(
        manor,
        min_prestige=MARKET_MIN_PRESTIGE,
        min_account_age_days=MARKET_MIN_ACCOUNT_AGE_DAYS,
        scene_label="集市购买和上架",
    )


def charge_listing_fee(locked_manor: Manor, silver_amount: int) -> None:
    try:
        spend_resources_locked(
            locked_manor,
            {"silver": silver_amount},
            note="集市挂单手续费",
            reason=ResourceEvent.Reason.MARKET_LISTING_FEE,
        )
    except InsufficientResourceError as exc:
        raise TradeValidationError(str(exc)) from exc


def pay_market_purchase(locked_manor: Manor, *, item_name: str, total_price: int) -> None:
    try:
        spend_resources_locked(
            locked_manor,
            {"silver": total_price},
            note=f"购买{item_name}",
            reason=ResourceEvent.Reason.MARKET_PURCHASE,
        )
    except InsufficientResourceError as exc:
        raise TradeValidationError(str(exc)) from exc


def settle_market_sale_proceeds(locked_manor: Manor, *, item_name: str, silver_amount: int) -> int:
    """按银库容量入账，超出的成交收入维持丢弃，不阻止买家购买。"""
    credited, overflow = grant_resources_locked(
        locked_manor,
        {"silver": silver_amount},
        note=f"出售{item_name}",
        reason=ResourceEvent.Reason.ITEM_SOLD,
        sync_production=False,
    )
    overflow_silver = max(0, int(overflow.get("silver", 0) or 0))
    if overflow_silver > 0:
        logger.warning(
            "market_sale_silver_overflow_discarded: seller_manor_id=%s item_name=%s discarded_silver=%s silver_capacity=%s",
            locked_manor.pk,
            item_name,
            overflow_silver,
            getattr(locked_manor, "silver_capacity", None),
        )
    return credited.get("silver", 0)


def send_market_message(**kwargs: Any):
    return create_message(**kwargs)


def send_market_notification(user_id: int, payload: dict, *, log_context: str) -> None:
    notify_user(user_id, payload, log_context=log_context)


def grant_market_item_locked(locked_manor: Manor, *, item_key: str, quantity: int) -> None:
    add_item_to_inventory_locked(locked_manor, item_key, quantity, is_bound=False)


def load_market_item_template(item_key: str) -> ItemTemplate:
    item_template = ItemTemplate.objects.filter(key=item_key).first()
    if not item_template:
        raise TradeValidationError("物品不存在")
    if item_template.key == "custom_guest_card" or not item_template.tradeable:
        raise TradeValidationError("该物品不可交易")
    return item_template


def _lock_listing_inventory_item(*, locked_manor: Manor, item_template: ItemTemplate) -> InventoryItem | None:
    return (
        InventoryItem.objects.select_for_update()
        .filter(
            manor=locked_manor,
            template=item_template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )


def _precheck_market_access_from_db(manor: Any) -> None:
    """在执行锁行或动态定价查询前按数据库最新状态预检集市准入资格。"""
    manor_pk = getattr(manor, "pk", None)
    if isinstance(manor, Manor) and isinstance(manor_pk, int) and not isinstance(manor_pk, bool):
        fresh_manor = (
            Manor.objects.select_related("user")
            .only("id", "prestige", "user__id", "user__date_joined")
            .filter(pk=manor_pk)
            .first()
        )
        if fresh_manor is None:
            raise TradeValidationError("庄园不存在")
        validate_market_buy_or_list_access(fresh_manor)


def _lock_purchase_parties(buyer_pk: int, seller_pk: int | None) -> tuple[Manor, Manor | None]:
    lock_targets = self_lock_targets()
    manor_qs = Manor.objects.select_for_update(of=lock_targets).select_related("user")
    seller_locked: Manor | None
    if seller_pk and buyer_pk < seller_pk:
        buyer_locked = manor_qs.get(pk=buyer_pk)
        seller_locked = manor_qs.get(pk=seller_pk)
    elif seller_pk and buyer_pk > seller_pk:
        seller_locked = manor_qs.get(pk=seller_pk)
        buyer_locked = manor_qs.get(pk=buyer_pk)
    else:
        buyer_locked = manor_qs.get(pk=buyer_pk)
        seller_locked = manor_qs.get(pk=seller_pk) if seller_pk else None
    return buyer_locked, seller_locked


def get_tradeable_inventory_queryset(manor: Manor):
    return (
        InventoryItem.objects.filter(
            manor=manor,
            template__tradeable=True,
            quantity__gt=F("bound_quantity"),
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .exclude(template__key="custom_guest_card")
        .select_related("template")
        .order_by("id")
    )


def get_listing_fee(duration: int) -> int:
    """获取上架手续费。"""
    return get_listing_fees().get(duration, 5000)


def validate_listing_price(item_template: ItemTemplate, unit_price: int) -> MarketPriceBounds:
    """验证单价是否落在动态定价区间内（默认有效参考价的 0.7x ~ 3.0x，且不超过全局上限）。"""
    normalized_unit_price = safe_int(unit_price, -1)
    if normalized_unit_price <= 0:
        raise TradeValidationError("单价必须大于 0 银两")

    bounds = get_item_market_price_bounds(item_template)
    if normalized_unit_price < bounds.min_unit_price:
        raise TradeValidationError(
            f"单价不能低于 {bounds.min_unit_price:,} 银两"
            f"（当前允许区间：{bounds.min_unit_price:,} ~ {bounds.max_unit_price:,} 银两）"
        )
    if normalized_unit_price > bounds.max_unit_price:
        raise TradeValidationError(
            f"单价不能超过 {bounds.max_unit_price:,} 银两"
            f"（当前允许区间：{bounds.min_unit_price:,} ~ {bounds.max_unit_price:,} 银两）"
        )
    return bounds


def create_listing(
    manor: Manor,
    item_key: str,
    quantity: int,
    unit_price: int,
    duration: int,
) -> MarketListing:
    """
    创建交易行挂单（并发安全版本）

    使用数据库行锁和 F() 表达式确保并发安全：
    - 锁定 Manor 行防止银两透支
    - 锁定 InventoryItem 行防止物品超卖
    """
    quantity = safe_int(quantity, 0)
    unit_price = safe_int(unit_price, -1)
    duration = safe_int(duration, -1)
    listing_fees = get_listing_fees()

    if duration not in listing_fees:
        duration_labels = "、".join(
            f"{seconds // 3600}小时" if seconds % 3600 == 0 else f"{max(1, seconds // 60)}分钟"
            for seconds in sorted(listing_fees.keys())
        )
        raise TradeValidationError(f"无效的上架时长，请选择 {duration_labels}")

    _precheck_market_access_from_db(manor)

    item_template = load_market_item_template(item_key)
    validate_listing_price(item_template, unit_price)

    if quantity <= 0:
        raise TradeValidationError("数量必须大于0")

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update(of=self_lock_targets()).select_related("user").get(pk=manor.pk)
        validate_market_buy_or_list_access(locked_manor)
        now = timezone.now()
        max_active = int(get_anti_directed_trade_rules()["max_active_listings_per_seller"])
        if max_active > 0:
            active_count = MarketListing.objects.filter(
                seller=locked_manor,
                status=MarketListing.Status.ACTIVE,
                expires_at__gt=now,
            ).count()
            if active_count >= max_active:
                raise TradeValidationError(f"同时在售挂单数量已达上限（最多 {max_active} 笔），请先等待成交或撤回")
        listing_fee = get_listing_fee(duration)
        charge_listing_fee(locked_manor, listing_fee)

        inventory_item = _lock_listing_inventory_item(
            locked_manor=locked_manor,
            item_template=item_template,
        )
        available = max(0, inventory_item.quantity - inventory_item.bound_quantity) if inventory_item else 0
        if available < quantity:
            raise TradeValidationError("非绑定物品数量不足，绑定物品不可交易")

        assert inventory_item is not None
        if item_template.key == "gold_bar":
            frozen = get_frozen_gold_bars_locked(manor)
            gold_available = max(0, inventory_item.quantity - inventory_item.bound_quantity - frozen)
            if gold_available < quantity:
                raise TradeValidationError(f"可用金条不足（当前可用 {gold_available} 根，{frozen} 根被拍卖冻结）")

        try:
            consume_inventory_item_locked(inventory_item, quantity, allow_bound=False)
        except InsufficientStockError as exc:
            raise TradeValidationError("物品数量不足或已被其他操作占用") from exc

        total_price = unit_price * quantity
        if total_price > MAX_TOTAL_PRICE:
            raise TradeValidationError(f"总价不能超过 {MAX_TOTAL_PRICE:,} 银两")

        now = timezone.now()
        delay_seconds = roll_listing_visibility_delay_seconds()
        visible_at = now + timedelta(seconds=delay_seconds)
        expires_at = visible_at + timedelta(seconds=duration)
        listing = MarketListing.objects.create(
            seller=locked_manor,
            item_template=item_template,
            quantity=quantity,
            unit_price=unit_price,
            total_price=total_price,
            duration=duration,
            listing_fee=listing_fee,
            visible_at=visible_at,
            expires_at=expires_at,
            status=MarketListing.Status.ACTIVE,
        )
        _schedule_market_stats_cache_invalidation()
        return listing


def get_active_listings(
    item_template_id: int | None = None,
    order_by: str = "-listed_at",
    category: str | None = None,
    subcategory: str | None = None,
    rarity: str | None = None,
    search_query: str | None = None,
) -> QuerySet:
    """获取当前对买家可见的在售挂单列表（过滤仍在随机公示延迟期内的挂单）。"""
    now = timezone.now()
    queryset = (
        MarketListing.objects.filter(
            status=MarketListing.Status.ACTIVE,
            expires_at__gt=now,
        )
        .filter(Q(visible_at__isnull=True) | Q(visible_at__lte=now))
        .select_related("seller__user", "item_template")
    )

    if item_template_id:
        queryset = queryset.filter(item_template_id=item_template_id)

    category_q = build_item_category_q(category or "all", subcategory or "all", prefix="item_template__")
    if category_q:
        queryset = queryset.filter(category_q)

    rarity_q = build_item_rarity_q(rarity, prefix="item_template__")
    if rarity_q:
        queryset = queryset.filter(rarity_q)

    normalized_search = str(search_query or "").strip()[:64]
    if normalized_search:
        queryset = queryset.filter(item_template__name__icontains=normalized_search)

    safe_order_by = order_by if order_by in ALLOWED_LISTING_ORDER_BY else "-listed_at"
    if safe_order_by in {"-listed_at", "listed_at"}:
        queryset = queryset.annotate(_public_at=Coalesce("visible_at", "listed_at"))
        public_order = "-_public_at" if safe_order_by.startswith("-") else "_public_at"
        return queryset.order_by(public_order, "-id")
    # Keep pagination deterministic when multiple listings share the same sort timestamp/value.
    return queryset.order_by(safe_order_by, "-id")


def _send_purchase_notifications(
    *,
    buyer: Manor,
    listing: MarketListing,
    tax_amount: int,
    seller_received: int,
    transaction_record: MarketTransaction | None = None,
) -> tuple[bool, bool]:
    return _market_notification_helpers.send_purchase_notifications(
        buyer=buyer,
        listing=listing,
        tax_amount=tax_amount,
        seller_received=seller_received,
        transaction_record=transaction_record,
        safe_create_message=lambda **kwargs: _market_notification_helpers.safe_send_market_message(
            create_message_func=send_market_message,
            logger=logger,
            log_message="market create_message failed",
            **kwargs,
        ),
        safe_notify_user=lambda user_id, payload, *, log_context: _market_notification_helpers.safe_send_market_notification(
            notify_user_func=send_market_notification,
            logger=logger,
            user_id=user_id,
            payload=payload,
            log_context=log_context,
            log_message="market notify_user failed",
        ),
    )


def _calculate_purchase_tax(purchase_total: int, tax_rate: float = TRANSACTION_TAX_RATE) -> int:
    # 使用 Decimal 向上取整计税，防止拆单小额购买（如 purchase_total <= 9）零税逃税及浮点精度误差。
    return int((Decimal(purchase_total) * Decimal(str(tax_rate))).to_integral_value(rounding=ROUND_CEILING))


_HEX_CHARS = frozenset("0123456789abcdef")


def _normalize_public_purchase_token(raw_token: str) -> str:
    token = str(raw_token or "").strip().lower()
    if len(token) != 32 or any(ch not in _HEX_CHARS for ch in token):
        raise TradeValidationError("挂单不存在或暂不可购买")
    return token


def _validate_seller_not_banned(seller: Manor | None, *, now=None) -> None:
    """成交前复检卖家是否处于封禁态，防止被封账号在途挂单继续结算变现。"""
    seller_user = getattr(seller, "user", None)
    is_banned_fn = getattr(seller_user, "is_currently_banned", None)
    if callable(is_banned_fn) and is_banned_fn(now=now):
        raise TradeValidationError("该挂单已失效，暂无法购买")


def _validate_market_band_soft_lock(
    buyer: Manor,
    seller: Manor | None,
    listing: MarketListing,
    *,
    now: datetime | None = None,
) -> None:
    """若双方存在有效 MARKET_BAND_LOCK 软隔离限制，则拦截高偏离价格挂单（不影响公平市价成交）。"""
    buyer_uid = getattr(buyer, "user_id", None)
    seller_uid = getattr(seller, "user_id", None) if seller is not None else None
    if not buyer_uid or not seller_uid:
        return
    from accounts.anti_alt.restrictions import has_active_soft_restriction

    if not has_active_soft_restriction(int(buyer_uid), int(seller_uid), restriction_type="MARKET_BAND_LOCK", now=now):
        return

    pricing_rules = get_pricing_rules()
    static_bounds = _get_item_static_market_price_bounds(listing.item_template, pricing_rules=pricing_rules)
    base_ref = max(1, int(static_bounds.base_reference_price))
    unit_price = Decimal(int(listing.unit_price))
    base_ref_dec = Decimal(base_ref)
    anti_rules = get_anti_directed_trade_rules()
    high_limit = base_ref_dec * Decimal(str(anti_rules["soft_lock_high_ratio"]))
    low_limit = base_ref_dec * Decimal(str(anti_rules["soft_lock_low_ratio"]))
    if unit_price >= high_limit or unit_price <= low_limit:
        raise TradeValidationError("该挂单价格异常，暂无法成交，请选择其他挂单或稍后再试")


def _purchase_listing_impl(
    buyer: Manor,
    *,
    listing_id: int | None = None,
    listing_token: str | None = None,
    quantity: int | None = None,
) -> MarketTransaction:
    """
    购买挂单物品（并发安全版本）

    锁定顺序：MarketListing -> 买家/卖家 Manor（按主键升序防死锁）-> 买家 InventoryItem
    """
    # 在锁定 MarketListing 前先按数据库最新状态预检买家集市准入资格，
    # 防止无资格小号轮询挂单令牌/ID 探测 visible_at 到点时刻、枚举剩余库存或争抢行锁（锁内仍复检）。
    _precheck_market_access_from_db(buyer)

    normalized_token = _normalize_public_purchase_token(listing_token) if listing_token is not None else None

    with transaction.atomic():
        if normalized_token is not None:
            listing = MarketListing.objects.select_for_update().filter(public_token=normalized_token).first()
        elif listing_id is not None:
            listing = MarketListing.objects.select_for_update().filter(id=listing_id).first()
        else:
            listing = None
        if not listing:
            raise TradeValidationError("挂单不存在或暂不可购买")
        now = timezone.now()
        if listing.status != MarketListing.Status.ACTIVE:
            raise TradeValidationError("该挂单已下架")
        if listing.expires_at <= now:
            raise TradeValidationError("该挂单已过期")
        visible_at = getattr(listing, "visible_at", None)
        if visible_at is not None and visible_at > now:
            raise TradeValidationError("挂单不存在或暂不可购买")
        if listing.seller_id == buyer.pk:
            raise TradeValidationError("不能购买自己的物品")

        purchase_quantity = listing.quantity if quantity is None else quantity
        if type(purchase_quantity) is not int or purchase_quantity <= 0:
            raise TradeValidationError("购买数量必须是正整数")
        if purchase_quantity > listing.quantity:
            raise TradeValidationError(f"剩余数量不足，当前仅剩 {listing.quantity} 件，请刷新后重试")

        purchase_total = listing.unit_price * purchase_quantity
        buyer_locked, seller_locked = _lock_purchase_parties(buyer.pk, listing.seller_id)
        validate_market_buy_or_list_access(buyer_locked)
        _validate_seller_not_banned(seller_locked, now=now)
        _validate_market_band_soft_lock(buyer_locked, seller_locked, listing, now=now)

        pay_market_purchase(
            buyer_locked,
            item_name=listing.item_template.name,
            total_price=purchase_total,
        )

        tax_amount = _calculate_purchase_tax(purchase_total, TRANSACTION_TAX_RATE)
        seller_received = purchase_total - tax_amount

        if seller_locked is not None:
            seller_received = settle_market_sale_proceeds(
                seller_locked,
                item_name=listing.item_template.name,
                silver_amount=seller_received,
            )

        now = timezone.now()
        if purchase_quantity == listing.quantity:
            listing.status = MarketListing.Status.SOLD
            listing.buyer = buyer_locked
            listing.sold_at = now
            listing.save(update_fields=["status", "buyer", "sold_at"])
        else:
            listing.quantity -= purchase_quantity
            listing.total_price = listing.unit_price * listing.quantity
            listing.save(update_fields=["quantity", "total_price"])

        transaction_record = MarketTransaction.objects.create(
            listing=listing,
            buyer=buyer_locked,
            quantity=purchase_quantity,
            total_price=purchase_total,
            tax_amount=tax_amount,
            seller_received=seller_received,
        )

        grant_market_item_locked(
            buyer_locked,
            item_key=listing.item_template.key,
            quantity=purchase_quantity,
        )
        _schedule_market_stats_cache_invalidation()
        _schedule_market_price_bounds_cache_invalidation(listing.item_template_id)

    buyer_mail_sent, seller_mail_sent = _send_purchase_notifications(
        buyer=buyer,
        listing=listing,
        tax_amount=tax_amount,
        seller_received=seller_received,
        transaction_record=transaction_record,
    )
    discarded_silver = max(0, (purchase_total - tax_amount) - seller_received)
    if discarded_silver > 0 and listing.seller_id:
        _market_notification_helpers.safe_send_market_message(
            create_message_func=send_market_message,
            logger=logger,
            log_message="market overflow alert message failed",
            manor=listing.seller,
            kind="system",
            title="【银库已满】交易收入溢出提示",
            body=(
                f"你上架的 {listing.item_template.name} ×{purchase_quantity} 已成交，"
                f"税后应收 {purchase_total - tax_amount:,} 银两。\n"
                f"因银库已达容量上限，实际入账 {seller_received:,} 银两，"
                f"超出容量的 {discarded_silver:,} 银两已按规则丢弃。\n"
                f"提示：建议及时升级银库或预留空间后再上架高价物品。"
            ),
        )
    transaction_record.buyer_mail_sent = buyer_mail_sent
    transaction_record.seller_mail_sent = seller_mail_sent
    try:
        transaction_record.save(update_fields=["buyer_mail_sent", "seller_mail_sent"])
    except DatabaseError:
        logger.warning(
            "Market purchase committed but failed to update mail_sent flags: transaction_id=%s listing_id=%s",
            getattr(transaction_record, "pk", None),
            getattr(listing, "pk", None),
            exc_info=True,
        )
    return transaction_record


def purchase_listing(buyer: Manor, listing_id: int, *, quantity: int | None = None) -> MarketTransaction:
    """按内部挂单 ID 购买挂单物品（仅供服务端内部调用与既有单元测试兼容）。"""
    return _purchase_listing_impl(buyer, listing_id=listing_id, quantity=quantity)


def purchase_listing_by_token(buyer: Manor, listing_token: str, *, quantity: int | None = None) -> MarketTransaction:
    """按公开不可预测令牌购买挂单物品（HTTP 购买接口专用，杜绝按自增 ID 盲扫探测延迟上架）。"""
    return _purchase_listing_impl(buyer, listing_token=listing_token, quantity=quantity)


def cancel_listing(manor: Manor, listing_id: int) -> Dict:
    """取消挂单（仅限卖家本人）。"""
    with transaction.atomic():
        listing = MarketListing.objects.select_for_update().filter(id=listing_id, seller=manor).first()

        if not listing:
            raise TradeValidationError("挂单不存在或无权取消")

        if listing.status != MarketListing.Status.ACTIVE:
            raise TradeValidationError("该挂单已经不在售状态，无法取消")

        locked_manor = Manor.objects.select_for_update().get(pk=listing.seller_id)

        listing.status = MarketListing.Status.CANCELLED
        listing.save(update_fields=["status"])

        _market_notification_helpers.restore_cancelled_listing_inventory(
            manor=locked_manor,
            listing=listing,
            grant_item_locked=grant_market_item_locked,
        )
        _schedule_market_stats_cache_invalidation()
        return _market_notification_helpers.build_cancel_listing_result(listing=listing)


def _expire_listings_queryset(expired_listings: QuerySet, log_label: str, limit: int | None = None) -> int:
    return _expire_listings_queryset_impl(
        expired_listings,
        log_label,
        manor_model=Manor,
        market_listing_model=MarketListing,
        return_inventory_func=lambda *, manor, listing: _market_notification_helpers.restore_cancelled_listing_inventory(
            manor=manor,
            listing=listing,
            grant_item_locked=grant_market_item_locked,
        ),
        create_message_func=send_market_message,
        notify_user_func=send_market_notification,
        logger=logger,
        limit=limit,
        schedule_market_stats_cache_invalidation=_schedule_market_stats_cache_invalidation,
    )


def expire_listings(limit: int = 1000) -> int:
    """处理过期挂单，将物品直接退回仓库并发送消息，同时清理无成交记录的过期挂单。"""
    expired_listings = MarketListing.objects.filter(
        status=MarketListing.Status.ACTIVE,
        expires_at__lte=timezone.now(),
    )
    return _expire_listings_queryset(expired_listings, "处理过期挂单", limit=limit)


def get_my_listings(manor: Manor, status: str | None = None) -> QuerySet:
    """获取我的挂单。"""
    queryset = MarketListing.objects.filter(seller=manor).select_related("item_template", "buyer__user")
    if status and status != "all":
        queryset = queryset.filter(status=status)
    return queryset.order_by("-listed_at", "-id")


def _build_market_stats_payload() -> dict[str, int]:
    now = timezone.now()
    active_count = (
        MarketListing.objects.filter(
            status=MarketListing.Status.ACTIVE,
            expires_at__gt=now,
        )
        .filter(Q(visible_at__isnull=True) | Q(visible_at__lte=now))
        .count()
    )
    local_now = timezone.localtime(now) if timezone.is_aware(now) else now
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    sold_today = MarketTransaction.objects.filter(
        transaction_at__gte=day_start,
        transaction_at__lt=day_end,
    ).count()
    return {
        "active_count": active_count,
        "sold_today": sold_today,
    }


def get_market_stats() -> Dict:
    """获取交易行统计信息。"""
    return get_or_set(
        CacheKeys.market_stats(),
        _build_market_stats_payload,
        timeout=CACHE_TIMEOUT_SHORT,
        lock_wait_timeout=settings.MARKET_STATS_CACHE_LOCK_WAIT_SECONDS,
    )


def get_tradeable_inventory(manor: Manor) -> QuerySet:
    """获取可上架的物品列表（仅限仓库中的可交易非绑定物品）。"""
    return get_tradeable_inventory_queryset(manor)
