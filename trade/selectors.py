from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.utils import timezone

import trade.services.market_service as market_service
from gameplay.services.manor.troop_bank import (
    get_troop_bank_capacity,
    get_troop_bank_remaining_space,
    get_troop_bank_rows,
    get_troop_bank_used_space,
)
from gameplay.services.manor.troop_capacity import (
    get_manor_troop_remaining_space,
    get_manor_troop_used_space,
    get_pending_troop_recruitment_space,
)
from trade.bank_context_builder import build_bank_trade_context
from trade.selector_builders import (
    _safe_call,
    build_auction_trade_context,
    build_market_trade_context,
    build_shop_trade_context,
)
from trade.services.auction.access import AUCTION_MIN_ACCOUNT_AGE_DAYS, AUCTION_MIN_PRESTIGE, get_auction_access_status
from trade.services.auction_service import (
    get_active_slots,
    get_auction_stats,
    get_frozen_gold_bars,
    get_last_sold_prices_map,
    get_my_bids,
    get_my_leading_bids,
    get_recent_auction_history,
)
from trade.services.bank_service import get_bank_info
from trade.services.market_service import get_active_listings, get_my_listings, get_tradeable_inventory
from trade.services.shop_service import (
    build_sellable_inventory_display_rows,
    get_sellable_inventory,
    get_sellable_inventory_queryset,
    get_shop_items_for_display,
)


def _format_market_duration_label(duration_seconds: int) -> str:
    days, remainder = divmod(max(0, int(duration_seconds)), 86400)
    hours = remainder // 3600
    if days > 0 and hours == 0:
        return f"{days}天"
    if days > 0:
        return f"{days}天{hours}小时"
    return f"{max(1, duration_seconds // 3600)}小时"


def _build_market_duration_options() -> list[dict[str, int | str]]:
    return [
        {
            "value": duration,
            "label": _format_market_duration_label(duration),
            "fee": fee,
        }
        for duration, fee in sorted(market_service.get_listing_fees().items())
    ]


def _base_trade_context(tab: str, manor: Any) -> dict[str, Any]:
    now = timezone.now()
    auction_access = get_auction_access_status(manor, now=now)
    market_access = market_service.get_market_access_status(manor, now=now)
    delay_rules = market_service.get_visibility_delay_rules()
    return {
        "current_tab": tab,
        "tabs": [
            {"key": "auction", "name": "拍卖行"},
            {"key": "bank", "name": "钱庄"},
            {"key": "shop", "name": "商店"},
            {"key": "market", "name": "集市"},
        ],
        "manor": manor,
        "auction_can_enter": auction_access.allowed,
        "auction_min_prestige": AUCTION_MIN_PRESTIGE,
        "auction_min_account_age_days": AUCTION_MIN_ACCOUNT_AGE_DAYS,
        "auction_access_reason": auction_access.reason,
        "market_can_enter": market_access.allowed,
        "market_can_buy_or_list": market_access.allowed,
        # 旧进程加载新模板时仍显示整单入口，避免部分购买被旧逻辑按整单处理。
        "market_partial_purchase_enabled": True,
        "market_visibility_delay_enabled": bool(delay_rules.get("enabled")),
        "market_min_prestige": market_service.MARKET_MIN_PRESTIGE,
        "market_min_account_age_days": market_service.MARKET_MIN_ACCOUNT_AGE_DAYS,
        "market_access_reason": market_access.reason,
        "market_prestige": market_access.prestige,
        "market_duration_options": _build_market_duration_options(),
    }


_ORIGINAL_GET_SELLABLE_INVENTORY = get_sellable_inventory
_ORIGINAL_GET_SHOP_ITEMS_FOR_DISPLAY = get_shop_items_for_display


def _update_auction_context(params: Mapping[str, str], manor: Any, context: dict[str, Any]) -> None:
    from trade.services.auction_service import get_slots_bid_info_batch

    build_auction_trade_context(
        params,
        manor,
        context,
        get_auction_stats=get_auction_stats,
        get_active_slots=get_active_slots,
        get_my_bids=get_my_bids,
        get_my_leading_bids=get_my_leading_bids,
        get_slots_bid_info_batch=get_slots_bid_info_batch,
        get_last_sold_prices_map=get_last_sold_prices_map,
        get_recent_auction_history=get_recent_auction_history,
    )


def _update_shop_context(params: Mapping[str, str], manor: Any, context: dict[str, Any]) -> None:
    build_shop_trade_context(
        params,
        manor,
        context,
        get_shop_items_for_display=get_shop_items_for_display,
        get_sellable_inventory=get_sellable_inventory,
        get_sellable_inventory_queryset=get_sellable_inventory_queryset,
        build_sellable_inventory_display_rows=build_sellable_inventory_display_rows,
        original_get_sellable_inventory=_ORIGINAL_GET_SELLABLE_INVENTORY,
        original_get_shop_items_for_display=_ORIGINAL_GET_SHOP_ITEMS_FOR_DISPLAY,
    )


def _update_bank_context(params: Mapping[str, str], manor: Any, context: dict[str, Any]) -> None:
    build_bank_trade_context(
        params,
        manor,
        context,
        get_bank_info=get_bank_info,
        get_troop_bank_capacity=get_troop_bank_capacity,
        get_troop_bank_used_space=get_troop_bank_used_space,
        get_troop_bank_remaining_space=get_troop_bank_remaining_space,
        get_troop_bank_rows=get_troop_bank_rows,
        get_manor_troop_used_space=get_manor_troop_used_space,
        get_manor_troop_remaining_space=get_manor_troop_remaining_space,
        get_pending_troop_recruitment_space=get_pending_troop_recruitment_space,
    )


def _update_market_context(params: Mapping[str, str], manor: Any, context: dict[str, Any]) -> None:
    build_market_trade_context(
        params,
        manor,
        context,
        get_active_listings=get_active_listings,
        get_tradeable_inventory=get_tradeable_inventory,
        get_my_listings=get_my_listings,
    )


_TAB_CONTEXT_BUILDERS = {
    "auction": _update_auction_context,
    "bank": _update_bank_context,
    "shop": _update_shop_context,
    "market": _update_market_context,
}


def get_trade_context(*, manor: Any, params: Mapping[str, str]) -> dict[str, Any]:
    tab = params.get("tab", "shop")
    context = _base_trade_context(tab, manor)
    context["trade_alerts"] = []

    builder = _TAB_CONTEXT_BUILDERS.get(tab)
    if (
        builder is not None
        and (tab != "auction" or context["auction_can_enter"])
        and (tab != "market" or context["market_can_enter"])
    ):
        builder(params, manor, context)
    elif tab == "market" and not context["market_can_enter"]:
        context["locked_my_listings"] = _safe_call(
            lambda: list(get_my_listings(manor, status="active")),
            default=[],
            log_message="load locked market listings failed",
        )
    elif tab == "auction" and not context["auction_can_enter"]:
        context["locked_my_bids"] = _safe_call(
            lambda: list(get_my_bids(manor, include_history=False)),
            default=[],
            log_message="load locked auction bids failed",
        )
        context["locked_frozen_gold_bars"] = _safe_call(
            get_frozen_gold_bars,
            manor,
            default=0,
            log_message="load locked auction frozen gold bars failed",
        )

    return context
