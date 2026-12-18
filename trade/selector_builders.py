from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import QuerySet

from core.utils import safe_int, safe_ordering
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.item_categories import (
    ITEM_RARITY_FILTER_OPTIONS,
    build_item_category_q,
    build_item_rarity_q,
    category_rank_case,
    normalize_category_filter,
    normalize_rarity_filter,
    primary_category_options,
    rarity_rank_case,
    resolve_item_taxonomy,
    subcategory_options,
    subcategory_rank_case,
)

logger = logging.getLogger(__name__)

TRADE_ITEM_PAGE_SIZE = 20


@dataclass(frozen=True)
class MarketInventoryDisplayRow:
    inventory_item: Any
    quantity: int
    reference_price: int = 0
    min_unit_price: int = 1
    max_unit_price: int = 10_000_000

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inventory_item, name)


def _safe_call(func: Callable[..., Any], *args: Any, default: Any, log_message: str, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning("%s: %s", log_message, exc, exc_info=True)
        return default


def record_trade_issue(context: dict[str, Any], *, section: str, message: str) -> None:
    context.setdefault("trade_alerts", []).append({"section": section, "message": message})


def effect_type_category_options() -> list[dict[str, str]]:
    """返回规范顺序的一级展示分类选项（供集市与拍卖行共用）。"""
    return primary_category_options(include_all=True)


def normalize_effect_type(effect_type: str | None) -> str:
    """将分类请求参数规范化为一级分类键，兼容旧版 effect_type 别名。"""
    normalized_cat, _normalized_sub = normalize_category_filter(effect_type or "all")
    return normalized_cat


def _normalize_search_query(raw_query: str | None) -> str:
    return str(raw_query or "").strip()[:64]


def _build_query_string(params: Mapping[str, Any]) -> str:
    cleaned = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    return urlencode(cleaned)


def _resolve_display_item_taxonomy(item: Any) -> tuple[str, str]:
    category_key = getattr(item, "category_key", "") or ""
    subcategory_key = getattr(item, "subcategory_key", "") or ""
    if category_key and subcategory_key:
        return resolve_item_taxonomy(category=category_key, subcategory=subcategory_key)
    return resolve_item_taxonomy(
        key=str(getattr(item, "key", "") or ""),
        effect_type=getattr(item, "effect_type", None),
        effect_payload=getattr(item, "effect_payload", None),
    )


def _iter_sellable_taxonomies(sellable_items: Any) -> list[tuple[str, str]]:
    if hasattr(sellable_items, "values_list"):
        pairs = list(sellable_items.order_by().values_list("template__category", "template__subcategory").distinct())
        return [(str(cat or ""), str(sub or "")) for cat, sub in pairs if cat and sub]

    taxonomies: list[tuple[str, str]] = []
    for item in sellable_items:
        template = getattr(getattr(item, "inventory_item", None), "template", None) or getattr(item, "template", None)
        if template is None:
            continue
        taxonomies.append(
            resolve_item_taxonomy(
                category=getattr(template, "category", None),
                subcategory=getattr(template, "subcategory", None),
                key=str(getattr(template, "key", "") or ""),
                effect_type=getattr(template, "effect_type", None),
                effect_payload=getattr(template, "effect_payload", None),
            )
        )
    return taxonomies


def _build_shop_taxonomy_options(
    shop_items: Any,
    sellable_items: Any,
    *,
    selected_category: str,
    selected_subcategory: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    available_categories: set[str] = set()
    available_subcategories: set[str] = set()

    for item in shop_items:
        cat, sub = _resolve_display_item_taxonomy(item)
        available_categories.add(cat)
        available_subcategories.add(sub)
    for cat, sub in _iter_sellable_taxonomies(sellable_items):
        available_categories.add(cat)
        available_subcategories.add(sub)

    categories = primary_category_options(
        include_all=True,
        only_keys=available_categories,
        keep_selected=selected_category if selected_category != "all" else None,
    )
    subcategories = (
        subcategory_options(
            selected_category,
            include_all=True,
            only_keys=available_subcategories,
            keep_selected=selected_subcategory if selected_subcategory != "all" else None,
        )
        if selected_category != "all"
        else []
    )
    return categories, subcategories


def _load_shop_items_for_display(
    manor: Any,
    *,
    get_shop_items_for_display: Callable[..., Any],
    original_get_shop_items_for_display: Callable[..., Any] | None = None,
) -> Any:
    if (
        original_get_shop_items_for_display is not None
        and get_shop_items_for_display is original_get_shop_items_for_display
    ):
        return get_shop_items_for_display(manor=manor)
    try:
        return get_shop_items_for_display(manor=manor)
    except TypeError:
        return get_shop_items_for_display()


def _load_sellable_inventory_source(
    manor: Any,
    *,
    category: str | None = None,
    subcategory: str | None = None,
    search_query: str = "",
    get_sellable_inventory: Callable[..., Any],
    get_sellable_inventory_queryset: Callable[..., Any],
    original_get_sellable_inventory: Callable[..., Any],
) -> Any:
    if get_sellable_inventory is not original_get_sellable_inventory:
        try:
            return get_sellable_inventory(manor, category=category, subcategory=subcategory, search_query=search_query)
        except TypeError:
            return get_sellable_inventory(manor, category=category)
    return get_sellable_inventory_queryset(
        manor,
        category=category,
        subcategory=subcategory,
        search_query=search_query,
    )


def _build_inventory_display_rows(
    items: Any, *, build_sellable_inventory_display_rows: Callable[..., Any]
) -> list[Any]:
    item_list = list(items)
    if not item_list:
        return []

    sample = item_list[0]
    if hasattr(sample, "inventory_item") and hasattr(sample, "sell_price"):
        return item_list

    return build_sellable_inventory_display_rows(item_list)


def _filter_tradeable_inventory(
    manor: Any,
    *,
    category: str,
    subcategory: str,
    rarity: str,
    search_query: str,
    get_tradeable_inventory: Callable[..., QuerySet[Any]],
) -> Any:
    tradeable_qs = get_tradeable_inventory(manor)
    if not hasattr(tradeable_qs, "filter"):
        return tradeable_qs

    category_q = build_item_category_q(category, subcategory, prefix="template__")
    if category_q:
        tradeable_qs = tradeable_qs.filter(category_q)

    rarity_q = build_item_rarity_q(rarity, prefix="template__")
    if rarity_q:
        tradeable_qs = tradeable_qs.filter(rarity_q)

    if search_query:
        tradeable_qs = tradeable_qs.filter(template__name__icontains=search_query)

    if hasattr(tradeable_qs, "annotate"):
        tradeable_qs = tradeable_qs.annotate(
            _cat_rank=category_rank_case("template__category"),
            _sub_rank=subcategory_rank_case("template__subcategory"),
            _rarity_rank=rarity_rank_case("template__rarity"),
        ).order_by("_cat_rank", "_sub_rank", "-_rarity_rank", "template__name", "id")
    return tradeable_qs


def build_auction_trade_context(
    params: Mapping[str, str],
    manor: Any,
    context: dict[str, Any],
    *,
    get_auction_stats: Callable[..., Any],
    get_active_slots: Callable[..., Any],
    get_my_bids: Callable[..., Any],
    get_my_leading_bids: Callable[..., Any],
    get_slots_bid_info_batch: Callable[..., Any],
    get_last_sold_prices_map: Callable[..., Any] | None = None,
    get_recent_auction_history: Callable[..., Any] | None = None,
) -> None:
    auction_stats = _safe_call(get_auction_stats, manor, default={}, log_message="load auction stats failed")
    context["auction_stats"] = auction_stats
    auction_view = params.get("view") or "browse"
    context["auction_view"] = auction_view

    if auction_view == "browse":
        selected_category, selected_subcategory = normalize_category_filter(
            params.get("category", "all"),
            params.get("subcategory", "all"),
        )
        rarity = normalize_rarity_filter(params.get("rarity", "all"))
        search_query = _normalize_search_query(params.get("q", ""))
        order_by = safe_ordering(
            params.get("order_by", "-current_price"),
            "-current_price",
            {"-current_price", "current_price", "-bid_count", "bid_count"},
        )
        has_active_filters = (
            selected_category != "all"
            or selected_subcategory != "all"
            or rarity != "all"
            or bool(search_query)
            or order_by != "-current_price"
        )
        page = safe_int(params.get("page", 1), 1, min_val=1)
        slots = _safe_call(
            get_active_slots,
            category=selected_category,
            subcategory=selected_subcategory,
            rarity=rarity,
            search_query=search_query,
            order_by=order_by,
            default=[],
            log_message="load active auction slots failed",
        )
        page_obj = Paginator(slots, 12).get_page(page)
        slots_list = list(page_obj)
        bid_info_map = _safe_call(
            get_slots_bid_info_batch,
            slots_list,
            manor,
            default={},
            log_message="load auction bid info failed",
        )
        bundle_quantities: dict[str, int] = {}
        config_keys: list[str] = []
        for slot in slots_list:
            cfg_key = str(getattr(slot, "config_key", "") or "").strip()
            if not cfg_key:
                continue
            config_keys.append(cfg_key)
            bundle_quantities.setdefault(cfg_key, max(1, safe_int(getattr(slot, "bundle_quantity", 1), 1)))
        last_sold_map = (
            _safe_call(
                get_last_sold_prices_map,
                config_keys,
                bundle_quantities=bundle_quantities,
                default={},
                log_message="load auction last sold prices failed",
            )
            if get_last_sold_prices_map is not None and config_keys
            else {}
        )
        for slot in slots_list:
            info = bid_info_map.get(slot.id, {})
            slot.bid_info = info
            cfg_key = str(getattr(slot, "config_key", "") or "").strip()
            slot.last_sold_price = last_sold_map.get(cfg_key) if cfg_key else None
            winner_count = max(1, safe_int(info.get("winner_count", 1), 1))
            bid_count = safe_int(getattr(slot, "bid_count", 0), 0)
            slot.is_hot = bid_count >= max(3, winner_count + 2)

        tier_rank = {"headline": 0, "featured": 1}
        headline_slots = sorted(
            [slot for slot in slots_list if getattr(slot, "tier", "standard") in tier_rank],
            key=lambda s: tier_rank.get(getattr(s, "tier", "standard"), 9),
        )
        regular_slots = [slot for slot in slots_list if getattr(slot, "tier", "standard") not in tier_rank]
        total_round_slots = safe_int(auction_stats.get("total_slots", 0), 0) if isinstance(auction_stats, dict) else 0
        show_auction_filters = has_active_filters or max(total_round_slots, len(slots_list)) > 10

        pagination_query = _build_query_string(
            {
                "tab": "auction",
                "view": "browse",
                "category": selected_category,
                "subcategory": selected_subcategory if selected_subcategory != "all" else "",
                "rarity": rarity,
                "q": search_query,
                "order_by": order_by,
            }
        )
        context.update(
            {
                "auction_slots": slots_list,
                "headline_slots": headline_slots,
                "regular_slots": regular_slots,
                "show_auction_filters": show_auction_filters,
                "page_obj": page_obj,
                "selected_category": selected_category,
                "selected_subcategory": selected_subcategory,
                "selected_rarity": rarity,
                "search_query": search_query,
                "selected_order": order_by,
                "categories": effect_type_category_options(),
                "subcategories": (
                    subcategory_options(selected_category, include_all=True) if selected_category != "all" else []
                ),
                "rarity_options": ITEM_RARITY_FILTER_OPTIONS,
                "pagination_query": pagination_query,
            }
        )
        return

    if auction_view == "history":
        history_rounds = (
            _safe_call(
                get_recent_auction_history,
                limit_rounds=5,
                default=[],
                log_message="load auction history failed",
            )
            if get_recent_auction_history is not None
            else []
        )
        context["auction_history_rounds"] = history_rounds
        return

    if auction_view == "my_bids":
        my_bids = _safe_call(
            get_my_bids, manor, include_history=True, default=[], log_message="load my auction bids failed"
        )
        if isinstance(my_bids, QuerySet):
            my_bids = list(my_bids[:200])
        elif isinstance(my_bids, list) and len(my_bids) > 200:
            my_bids = my_bids[:200]
        my_leading = _safe_call(
            get_my_leading_bids, manor, default=[], log_message="load my leading auction bids failed"
        )
        bid_info_map = _safe_call(
            get_slots_bid_info_batch,
            my_leading,
            manor,
            default={},
            log_message="load my leading bid info failed",
        )
        for slot in my_leading:
            slot.bid_info = bid_info_map.get(slot.id, {})

        context.update(
            {
                "my_bids": my_bids,
                "my_leading_slots": my_leading,
            }
        )


def build_shop_trade_context(
    params: Mapping[str, str],
    manor: Any,
    context: dict[str, Any],
    *,
    get_shop_items_for_display: Callable[..., Any],
    get_sellable_inventory: Callable[..., Any],
    get_sellable_inventory_queryset: Callable[..., Any],
    build_sellable_inventory_display_rows: Callable[..., Any],
    original_get_sellable_inventory: Callable[..., Any],
    original_get_shop_items_for_display: Callable[..., Any] | None = None,
) -> None:
    shop_view = params.get("view", "buy")
    if shop_view not in {"buy", "sell"}:
        shop_view = "buy"
    selected_category, selected_subcategory = normalize_category_filter(
        params.get("category", "all"),
        params.get("subcategory", "all"),
    )
    search_query = _normalize_search_query(params.get("q", ""))
    buy_page = safe_int(params.get("buy_page", 1), 1, min_val=1)
    sell_page = safe_int(params.get("sell_page", 1), 1, min_val=1)

    shop_items = _safe_call(
        _load_shop_items_for_display,
        manor,
        get_shop_items_for_display=get_shop_items_for_display,
        original_get_shop_items_for_display=original_get_shop_items_for_display,
        default=[],
        log_message="load shop items failed",
    )
    sellable_inventory_source = _safe_call(
        _load_sellable_inventory_source,
        manor,
        get_sellable_inventory=get_sellable_inventory,
        get_sellable_inventory_queryset=get_sellable_inventory_queryset,
        original_get_sellable_inventory=original_get_sellable_inventory,
        default=[],
        log_message="load sellable inventory failed",
    )
    category_options, subcategory_opts = _build_shop_taxonomy_options(
        shop_items,
        sellable_inventory_source,
        selected_category=selected_category,
        selected_subcategory=selected_subcategory,
    )

    has_filters = selected_category != "all" or selected_subcategory != "all" or bool(search_query)
    if has_filters:
        filtered_shop_items = []
        search_lower = search_query.lower()
        for item in shop_items:
            cat, sub = _resolve_display_item_taxonomy(item)
            if selected_category != "all" and cat != selected_category:
                continue
            if selected_subcategory != "all" and sub != selected_subcategory:
                continue
            if search_lower and search_lower not in (getattr(item, "name", "") or "").lower():
                continue
            filtered_shop_items.append(item)
        shop_items = filtered_shop_items

        sellable_inventory_source = _safe_call(
            _load_sellable_inventory_source,
            manor,
            category=selected_category,
            subcategory=selected_subcategory,
            search_query=search_query,
            get_sellable_inventory=get_sellable_inventory,
            get_sellable_inventory_queryset=get_sellable_inventory_queryset,
            original_get_sellable_inventory=original_get_sellable_inventory,
            default=[],
            log_message="load filtered sellable inventory failed",
        )

    shop_buy_page_obj = Paginator(shop_items, TRADE_ITEM_PAGE_SIZE).get_page(buy_page)
    if isinstance(sellable_inventory_source, QuerySet) and not sellable_inventory_source.ordered:
        sellable_inventory_source = sellable_inventory_source.order_by("pk")
    sellable_display_rows = _safe_call(
        _build_inventory_display_rows,
        sellable_inventory_source,
        build_sellable_inventory_display_rows=build_sellable_inventory_display_rows,
        default=[],
        log_message="build sellable inventory display failed",
    )
    shop_sell_page_obj = Paginator(sellable_display_rows, TRADE_ITEM_PAGE_SIZE).get_page(sell_page)
    inventory_rows = list(shop_sell_page_obj.object_list)

    shop_filter_query = _build_query_string(
        {
            "category": selected_category,
            "subcategory": selected_subcategory if selected_subcategory != "all" else "",
            "q": search_query,
        }
    )

    context.update(
        {
            "shop_view": shop_view,
            "shop_items": list(shop_buy_page_obj.object_list),
            "inventory": inventory_rows,
            "shop_buy_page_obj": shop_buy_page_obj,
            "shop_sell_page_obj": shop_sell_page_obj,
            "categories": category_options,
            "subcategories": subcategory_opts,
            "selected_category": selected_category,
            "selected_subcategory": selected_subcategory,
            "search_query": search_query,
            "shop_filter_query": shop_filter_query,
        }
    )


def build_market_trade_context(
    params: Mapping[str, str],
    manor: Any,
    context: dict[str, Any],
    *,
    get_active_listings: Callable[..., Any],
    get_tradeable_inventory: Callable[..., Any],
    get_my_listings: Callable[..., Any],
) -> None:
    market_view = params.get("view", "buy")
    if market_view not in {"buy", "sell", "my_listings"}:
        market_view = "buy"
    context["market_view"] = market_view

    if market_view == "buy":
        selected_category, selected_subcategory = normalize_category_filter(
            params.get("category", "all"),
            params.get("subcategory", "all"),
        )
        rarity = normalize_rarity_filter(params.get("rarity", "all"))
        search_query = _normalize_search_query(params.get("q", ""))
        order_by = safe_ordering(
            params.get("order_by", "-listed_at"),
            "-listed_at",
            {"-listed_at", "listed_at", "-unit_price", "unit_price", "-expires_at", "expires_at"},
        )
        listings = _safe_call(
            get_active_listings,
            order_by=order_by,
            category=selected_category,
            subcategory=selected_subcategory,
            rarity=rarity,
            search_query=search_query,
            default=[],
            log_message="load market active listings failed",
        )
        page = safe_int(params.get("page", 1), 1, min_val=1)
        page_obj = Paginator(listings, TRADE_ITEM_PAGE_SIZE).get_page(page)
        from trade.services.market_service import get_item_static_market_price_bounds, get_items_market_price_bounds

        buy_templates = [
            getattr(listing, "item_template", None)
            for listing in page_obj.object_list
            if getattr(listing, "item_template", None) is not None
        ]
        buy_bounds_by_template_id = (
            _safe_call(
                get_items_market_price_bounds,
                buy_templates,
                default={},
                log_message="load market buy price bounds failed",
            )
            if buy_templates
            else {}
        )
        for listing in page_obj.object_list:
            template = getattr(listing, "item_template", None)
            if template is None:
                continue
            template_id = getattr(template, "pk", None) or getattr(template, "id", None)
            bounds = buy_bounds_by_template_id.get(int(template_id)) if template_id is not None else None
            if bounds is None:
                bounds = get_item_static_market_price_bounds(template)
            try:
                setattr(listing, "market_reference_price", bounds.reference_price)
            except (AttributeError, TypeError):
                pass
        pagination_query = _build_query_string(
            {
                "tab": "market",
                "view": "buy",
                "category": selected_category,
                "subcategory": selected_subcategory if selected_subcategory != "all" else "",
                "rarity": rarity,
                "q": search_query,
                "order_by": order_by,
            }
        )
        context.update(
            {
                "listings": page_obj,
                "page_obj": page_obj,
                "selected_category": selected_category,
                "selected_subcategory": selected_subcategory,
                "selected_rarity": rarity,
                "search_query": search_query,
                "selected_order": order_by,
                "categories": effect_type_category_options(),
                "subcategories": (
                    subcategory_options(selected_category, include_all=True) if selected_category != "all" else []
                ),
                "rarity_options": ITEM_RARITY_FILTER_OPTIONS,
                "pagination_query": pagination_query,
            }
        )
        return

    if market_view == "sell":
        selected_category, selected_subcategory = normalize_category_filter(
            params.get("category", "all"),
            params.get("subcategory", "all"),
        )
        rarity = normalize_rarity_filter(params.get("rarity", "all"))
        search_query = _normalize_search_query(params.get("q", ""))
        page = safe_int(params.get("page", 1), 1, min_val=1)
        tradeable_qs = _safe_call(
            _filter_tradeable_inventory,
            manor,
            category=selected_category,
            subcategory=selected_subcategory,
            rarity=rarity,
            search_query=search_query,
            get_tradeable_inventory=get_tradeable_inventory,
            default=[],
            log_message="load market sell inventory failed",
        )
        page_obj = Paginator(tradeable_qs, TRADE_ITEM_PAGE_SIZE).get_page(page)
        from trade.services.market_service import get_item_static_market_price_bounds, get_items_market_price_bounds

        page_templates = [item.template for item in page_obj.object_list if getattr(item, "template", None) is not None]
        bounds_by_template_id = (
            _safe_call(
                get_items_market_price_bounds,
                page_templates,
                default={},
                log_message="load market price bounds failed",
            )
            if page_templates
            else {}
        )
        display_rows = []
        for item in page_obj.object_list:
            template = getattr(item, "template", None)
            template_id = (
                (getattr(template, "pk", None) or getattr(template, "id", None)) if template is not None else None
            )
            bounds = bounds_by_template_id.get(int(template_id)) if template_id is not None else None
            if bounds is None and template is not None:
                bounds = get_item_static_market_price_bounds(template)
            ref_price = bounds.reference_price if bounds is not None else 0
            min_price = bounds.min_unit_price if bounds is not None else 1
            max_price = bounds.max_unit_price if bounds is not None else 10_000_000
            if template is None and not hasattr(item, "bound_quantity"):
                display_rows.append(item)
            elif hasattr(item, "bound_quantity"):
                display_rows.append(
                    MarketInventoryDisplayRow(
                        inventory_item=item,
                        quantity=max(0, int(item.quantity) - int(item.bound_quantity)),
                        reference_price=ref_price,
                        min_unit_price=min_price,
                        max_unit_price=max_price,
                    )
                )
            else:
                display_rows.append(
                    MarketInventoryDisplayRow(
                        inventory_item=item,
                        quantity=max(0, safe_int(getattr(item, "quantity", 0), 0)),
                        reference_price=ref_price,
                        min_unit_price=min_price,
                        max_unit_price=max_price,
                    )
                )
        page_obj.object_list = display_rows
        pagination_query = _build_query_string(
            {
                "tab": "market",
                "view": "sell",
                "category": selected_category,
                "subcategory": selected_subcategory if selected_subcategory != "all" else "",
                "rarity": rarity,
                "q": search_query,
            }
        )
        context.update(
            {
                "tradeable_items": page_obj,
                "page_obj": page_obj,
                "selected_category": selected_category,
                "selected_subcategory": selected_subcategory,
                "selected_rarity": rarity,
                "search_query": search_query,
                "categories": effect_type_category_options(),
                "subcategories": (
                    subcategory_options(selected_category, include_all=True) if selected_category != "all" else []
                ),
                "rarity_options": ITEM_RARITY_FILTER_OPTIONS,
                "pagination_query": pagination_query,
            }
        )
        return

    if market_view == "my_listings":
        status = params.get("status", "all")
        my_listings = _safe_call(
            get_my_listings,
            manor,
            status,
            default=[],
            log_message="load my market listings failed",
        )
        page = safe_int(params.get("page", 1), 1, min_val=1)
        page_obj = Paginator(my_listings, TRADE_ITEM_PAGE_SIZE).get_page(page)
        context.update(
            {
                "my_listings": page_obj,
                "page_obj": page_obj,
                "selected_status": status,
            }
        )
