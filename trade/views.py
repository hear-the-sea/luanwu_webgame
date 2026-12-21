"""交易视图。"""

from typing import Any

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

import trade.services.market_service as market_service
import trade.view_helpers as trade_view_helpers
from core.utils.rate_limit import rate_limit_page_get, rate_limit_redirect
from gameplay.models import Manor
from gameplay.services.manor import troop_bank as troop_bank_service
from trade.page_context import build_trade_page_context
from trade.services.auction_service import place_bid
from trade.services.bank_service import exchange_gold_bar
from trade.services.market_service import cancel_listing, create_listing, purchase_listing_by_token
from trade.services.shop_service import buy_item, sell_item
from trade.view_helpers import execute_manor_trade_action_and_redirect as _execute_manor_trade_action_and_redirect
from trade.view_helpers import handle_troop_bank_transfer as _handle_troop_bank_transfer
from trade.view_helpers import parse_market_listing_form as _parse_market_listing_form
from trade.view_helpers import parse_positive_post_int_or_redirect as _parse_positive_post_int_or_redirect
from trade.view_helpers import parse_required_post_text as _parse_required_post_text
from trade.view_helpers import parse_trade_item_quantity_form as _parse_trade_item_quantity_form


def _allowed_market_durations() -> frozenset[int]:
    return market_service.get_allowed_listing_durations()


@method_decorator(rate_limit_page_get("page_trade_get"), name="get")
class TradeView(LoginRequiredMixin, TemplateView):
    """交易主页面"""

    template_name = "trade/trade.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context.update(build_trade_page_context(self.request))
        return context


@login_required
@require_POST
@rate_limit_redirect("shop_buy", limit=10, window_seconds=60)
def shop_buy_view(request: HttpRequest) -> HttpResponse:
    """购买商品"""
    parsed = _parse_trade_item_quantity_form(request, tab="shop", view="buy")
    if isinstance(parsed, HttpResponseRedirect):
        return parsed

    return _execute_manor_trade_action_and_redirect(
        request,
        op="shop_buy",
        action_factory=lambda manor: buy_item(manor, parsed.item_key, parsed.quantity),
        success_message=lambda result: f"成功购买 {result['item_name']} ×{result['quantity']}，花费 {result['total_cost']:,} 银两。",
        tab="shop",
        view="buy",
    )


@login_required
@require_POST
@rate_limit_redirect("shop_sell", limit=10, window_seconds=60)
def shop_sell_view(request: HttpRequest) -> HttpResponse:
    """出售物品"""
    parsed = _parse_trade_item_quantity_form(request, tab="shop", view="sell")
    if isinstance(parsed, HttpResponseRedirect):
        return parsed

    raw_binding_mode = (request.POST.get("binding_mode") or "").strip()
    binding_mode = raw_binding_mode or "unbound"
    if binding_mode not in {"unbound", "bound"}:
        return trade_view_helpers.trade_input_error(request, "物品绑定类型无效", tab="shop", view="sell")

    return _execute_manor_trade_action_and_redirect(
        request,
        op="shop_sell",
        action_factory=lambda manor: sell_item(manor, parsed.item_key, parsed.quantity, binding_mode=binding_mode),
        success_message=lambda result: (
            f"成功出售 {result['item_name']} ×{result['quantity']}，获得 {result['total_income']:,} 银两。"
        ),
        tab="shop",
        view="sell",
    )


@login_required
@require_POST
@rate_limit_redirect("bank_exchange", limit=5, window_seconds=60)
def exchange_gold_bar_view(request: HttpRequest) -> HttpResponse:
    """兑换金条"""
    troop_category = _parse_required_post_text(request, "troop_category") or ""
    quantity = _parse_positive_post_int_or_redirect(
        request,
        "quantity",
        "数量参数无效",
        tab="bank",
        troop_category=troop_category,
    )
    if isinstance(quantity, HttpResponseRedirect):
        return quantity

    return _execute_manor_trade_action_and_redirect(
        request,
        op="bank_exchange",
        action_factory=lambda manor: exchange_gold_bar(manor, quantity),
        success_message=lambda result: (
            f"成功兑换 {result['quantity']} 根金条，花费 {result['total_cost']:,} 银两"
            f"（含手续费 {result['fee']:,} 银两）。"
            + (
                f"下一根汇率：{result['next_rate']:,} 银两。"
                if result["next_rate"] is not None
                else "下一根汇率暂时不可用，请稍后刷新。"
            )
        ),
        tab="bank",
        troop_category=troop_category,
    )


@login_required
@require_POST
@rate_limit_redirect("bank_troop_deposit", limit=30, window_seconds=60)
def deposit_troop_to_bank_view(request: HttpRequest) -> HttpResponse:
    """钱庄存入护院"""

    return _handle_troop_bank_transfer(
        request,
        op="bank_troop_deposit",
        transfer_action=troop_bank_service.deposit_troops_to_bank,
        success_message=lambda result: f"已存入 {result['quantity']} 名{result['troop_name']}到钱庄。",
    )


@login_required
@require_POST
@rate_limit_redirect("bank_troop_withdraw", limit=30, window_seconds=60)
def withdraw_troop_from_bank_view(request: HttpRequest) -> HttpResponse:
    """钱庄取出护院"""

    return _handle_troop_bank_transfer(
        request,
        op="bank_troop_withdraw",
        transfer_action=troop_bank_service.withdraw_troops_from_bank,
        success_message=lambda result: f"已从钱庄取出 {result['quantity']} 名{result['troop_name']}到庄园。",
    )


def _bulk_troop_bank_message(result: dict[str, Any], *, deposit: bool) -> str:
    message = (
        f"已一键存入 {result['quantity']} 名护院到钱庄"
        if deposit
        else f"已从钱庄一键取出 {result['quantity']} 名护院到庄园"
    )
    if result["remaining"]:
        target = "钱庄" if deposit else "庄园（含募兵预留）"
        source = "庄园" if deposit else "钱庄"
        message += f"；{target}容量已满，剩余 {result['remaining']} 名护院仍保留在{source}"
    return f"{message}。"


@login_required
@require_POST
@rate_limit_redirect("bank_troop_deposit", limit=30, window_seconds=60)
def deposit_all_troops_to_bank_view(request: HttpRequest) -> HttpResponse:
    """一键存入当前分类的护院。"""
    category = _parse_required_post_text(request, "troop_category") or "all"
    return _execute_manor_trade_action_and_redirect(
        request,
        op="bank_troop_deposit_all",
        action_factory=lambda manor: troop_bank_service.deposit_available_troops_to_bank(manor, category),
        success_message=lambda result: _bulk_troop_bank_message(result, deposit=True),
        tab="bank",
        troop_category=category,
    )


@login_required
@require_POST
@rate_limit_redirect("bank_troop_withdraw", limit=30, window_seconds=60)
def withdraw_all_troops_from_bank_view(request: HttpRequest) -> HttpResponse:
    """一键取出当前分类的护院。"""
    category = _parse_required_post_text(request, "troop_category") or "all"
    return _execute_manor_trade_action_and_redirect(
        request,
        op="bank_troop_withdraw_all",
        action_factory=lambda manor: troop_bank_service.withdraw_available_troops_from_bank(manor, category),
        success_message=lambda result: _bulk_troop_bank_message(result, deposit=False),
        tab="bank",
        troop_category=category,
    )


@login_required
@require_POST
@rate_limit_redirect("market_create", limit=10, window_seconds=60)
def market_create_listing_view(request: HttpRequest) -> HttpResponse:
    """创建交易行挂单"""
    parsed = _parse_market_listing_form(request, allowed_durations=_allowed_market_durations())
    if isinstance(parsed, HttpResponseRedirect):
        return parsed

    return _execute_manor_trade_action_and_redirect(
        request,
        op="market_create_listing",
        action_factory=lambda manor: create_listing(
            manor, parsed.item_key, parsed.quantity, parsed.unit_price, parsed.duration
        ),
        success_message=lambda listing: (
            f"成功上架 {listing.item_template.name} ×{parsed.quantity}，单价 {parsed.unit_price:,} 银两，"
            f"总价 {listing.total_price:,} 银两。上架时长 {listing.get_duration_display()}。"
            + (
                "商品将在数分钟内随机公开展示（上架时长自公开起算）。"
                if getattr(listing, "is_pending_visibility", False)
                else ""
            )
        ),
        tab="market",
        view="sell",
    )


@login_required
@require_POST
@rate_limit_redirect("market_purchase", limit=10, window_seconds=60)
def market_purchase_view(request: HttpRequest, listing_token: str) -> HttpResponse:
    """购买交易行物品"""
    purchase_mode = request.POST.get("purchase_mode", "all")
    if purchase_mode not in {"partial", "all"}:
        return trade_view_helpers.trade_input_error(request, "购买方式无效", tab="market", view="buy")
    quantity: int | None = None
    if purchase_mode == "partial":
        parsed_quantity = _parse_positive_post_int_or_redirect(
            request, "quantity", "购买数量必须是正整数", tab="market", view="buy"
        )
        if isinstance(parsed_quantity, HttpResponseRedirect):
            return parsed_quantity
        quantity = parsed_quantity

    def _purchase(manor: Manor) -> Any:
        transaction = purchase_listing_by_token(manor, listing_token, quantity=quantity)
        resolved_listing_id = getattr(transaction, "listing_id", None) or getattr(
            getattr(transaction, "listing", None), "id", listing_token
        )
        trade_view_helpers.warn_if_threshold_exceeded(
            setting_name="TRADE_HIGH_VALUE_SILVER_THRESHOLD",
            default=1_000_000,
            value=transaction.total_price,
            log_message="High-value market purchase: user_id=%s listing_id=%s total_price=%s",
            log_args=(request.user.id, resolved_listing_id, transaction.total_price),
        )
        return transaction

    return _execute_manor_trade_action_and_redirect(
        request,
        op="market_purchase",
        action_factory=_purchase,
        success_message=lambda transaction: (
            f"成功购买 {transaction.listing.item_template.name} ×{transaction.quantity}，"
            f"花费 {transaction.total_price:,} 银两。物品已直接存入仓库，请查收！"
        ),
        tab="market",
        view="buy",
    )


@login_required
@require_POST
@rate_limit_redirect("market_cancel", limit=20, window_seconds=60)
def market_cancel_view(request: HttpRequest, listing_id: int) -> HttpResponse:
    """取消交易行挂单"""
    return _execute_manor_trade_action_and_redirect(
        request,
        op="market_cancel",
        action_factory=lambda manor: cancel_listing(manor, listing_id),
        success_message=lambda result: f"已取消挂单，{result['item_name']} ×{result['quantity']} 已退回仓库。",
        tab="market",
        view="my_listings",
    )


@login_required
@require_POST
@rate_limit_redirect("auction_bid", limit=15, window_seconds=60)
def auction_bid_view(request: HttpRequest, slot_id: int) -> HttpResponse:
    """拍卖行出价"""
    amount = _parse_positive_post_int_or_redirect(request, "amount", "出价参数无效", tab="auction")
    if isinstance(amount, HttpResponseRedirect):
        return amount

    def _place_bid(manor: Manor) -> bool:
        _bid, is_first_bid = place_bid(manor, slot_id, amount)
        trade_view_helpers.warn_if_threshold_exceeded(
            setting_name="AUCTION_HIGH_BID_THRESHOLD",
            default=200,
            value=amount,
            log_message="High-value auction bid: user_id=%s slot_id=%s amount=%s",
            log_args=(request.user.id, slot_id, amount),
        )
        return is_first_bid

    return _execute_manor_trade_action_and_redirect(
        request,
        op="auction_bid",
        action_factory=_place_bid,
        success_message=lambda is_first_bid: (
            f"成功出价 {amount} 金条！你目前处于中标范围内。"
            if is_first_bid
            else f"成功加价至 {amount} 金条！你目前处于中标范围内。"
        ),
        tab="auction",
    )
