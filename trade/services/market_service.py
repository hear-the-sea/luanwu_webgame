"""
交易行服务层
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from core.config import TRADE
from core.exceptions import InsufficientResourceError, InsufficientStockError, TradeValidationError
from core.utils import safe_int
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
from trade.services.auction_service import get_frozen_gold_bars_locked
from trade.services.market_expiration import expire_listings_queryset as _expire_listings_queryset_impl

logger = logging.getLogger(__name__)

TRADE_MARKET_RULES_PATH = Path(settings.BASE_DIR) / "data" / "trade_market_rules.yaml"
DEFAULT_TRADE_MARKET_RULES: dict[str, Any] = {"listing_fees": {7200: 5000, 28800: 10000, 86400: 20000}}


def _normalize_trade_market_rules(raw: Any) -> dict[str, dict[int, int]]:
    listing_fees_raw = raw.get("listing_fees") if isinstance(raw, dict) else None
    if not isinstance(listing_fees_raw, dict):
        listing_fees_raw = DEFAULT_TRADE_MARKET_RULES["listing_fees"]

    listing_fees: dict[int, int] = {}
    for raw_duration, raw_fee in listing_fees_raw.items():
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
    return {"listing_fees": listing_fees}


def _schedule_market_stats_cache_invalidation() -> None:
    """Invalidate market stats only after the surrounding write commits."""
    transaction.on_commit(invalidate_market_stats_cache)


@lru_cache(maxsize=1)
def load_trade_market_rules() -> dict[str, dict[int, int]]:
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
    LISTING_FEES = get_listing_fees()


# 手续费配置
def get_listing_fees() -> dict[int, int]:
    """Return the latest normalized listing-fee rules."""
    return dict(load_trade_market_rules()["listing_fees"])


def get_allowed_listing_durations() -> frozenset[int]:
    """Return the current allowed listing durations as a stable runtime view."""
    return frozenset(get_listing_fees())


LISTING_FEES = get_listing_fees()

# 从 core.config 导入配置
MARKET_MIN_PRESTIGE = TRADE.MARKET_MIN_PRESTIGE
TRANSACTION_TAX_RATE = TRADE.TRANSACTION_TAX_RATE
MIN_PRICE_MULTIPLIER = TRADE.MIN_PRICE_MULTIPLIER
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
    return safe_int(getattr(manor, "prestige", 0), 0, min_val=0)


def can_enter_market(manor: Manor) -> bool:
    return get_market_prestige(manor) >= MARKET_MIN_PRESTIGE


def can_buy_or_list_on_market(manor: Manor) -> bool:
    return get_market_prestige(manor) >= MARKET_MIN_PRESTIGE


def validate_market_buy_or_list_access(manor: Manor) -> None:
    current_prestige = get_market_prestige(manor)
    if current_prestige < MARKET_MIN_PRESTIGE:
        raise TradeValidationError(f"集市购买和上架需要声望达到 {MARKET_MIN_PRESTIGE}，当前声望为 {current_prestige}")


def charge_listing_fee(locked_manor: Manor, silver_amount: int) -> None:
    try:
        spend_resources_locked(
            locked_manor,
            {"silver": silver_amount},
            note="交易行挂单手续费",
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
    """按银库容量入账，超出的成交收入直接丢弃，不阻止买家购买。"""
    credited, _overflow = grant_resources_locked(
        locked_manor,
        {"silver": silver_amount},
        note=f"出售{item_name}",
        reason=ResourceEvent.Reason.ITEM_SOLD,
        sync_production=False,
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


def _lock_purchase_parties(buyer_pk: int, seller_pk: int | None) -> tuple[Manor, Manor | None]:
    seller_locked: Manor | None
    if seller_pk and buyer_pk < seller_pk:
        buyer_locked = Manor.objects.select_for_update().get(pk=buyer_pk)
        seller_locked = Manor.objects.select_for_update().get(pk=seller_pk)
    elif seller_pk and buyer_pk > seller_pk:
        seller_locked = Manor.objects.select_for_update().get(pk=seller_pk)
        buyer_locked = Manor.objects.select_for_update().get(pk=buyer_pk)
    else:
        buyer_locked = Manor.objects.select_for_update().get(pk=buyer_pk)
        seller_locked = Manor.objects.select_for_update().get(pk=seller_pk) if seller_pk else None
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


def validate_listing_price(item_template: ItemTemplate, unit_price: int) -> None:
    """验证定价是否合法。"""
    template_price = max(0, safe_int(getattr(item_template, "price", 0), 0))
    normalized_unit_price = safe_int(unit_price, -1)
    min_price = int(template_price * MIN_PRICE_MULTIPLIER)
    if normalized_unit_price < min_price:
        raise TradeValidationError(f"单价不能低于 {min_price} 银两")
    if normalized_unit_price <= 0:
        raise TradeValidationError("单价必须大于 0 银两")

    if normalized_unit_price > MAX_PRICE:
        raise TradeValidationError(f"单价不能超过 {MAX_PRICE:,} 银两")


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
        raise TradeValidationError(f"无效的上架时长，请选择 {list(listing_fees.keys())}")

    item_template = load_market_item_template(item_key)
    validate_listing_price(item_template, unit_price)

    if quantity <= 0:
        raise TradeValidationError("数量必须大于0")

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        validate_market_buy_or_list_access(locked_manor)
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
                raise TradeValidationError(f"可用金条不足（当前可用 {gold_available} 个，{frozen} 个被拍卖冻结）")

        try:
            consume_inventory_item_locked(inventory_item, quantity, allow_bound=False)
        except InsufficientStockError as exc:
            raise TradeValidationError("物品数量不足或已被其他操作占用") from exc

        total_price = unit_price * quantity
        if total_price > MAX_TOTAL_PRICE:
            raise TradeValidationError(f"总价不能超过 {MAX_TOTAL_PRICE:,} 银两")

        expires_at = timezone.now() + timedelta(seconds=duration)
        listing = MarketListing.objects.create(
            seller=locked_manor,
            item_template=item_template,
            quantity=quantity,
            unit_price=unit_price,
            total_price=total_price,
            duration=duration,
            listing_fee=listing_fee,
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
    """获取在售挂单列表。"""
    queryset = MarketListing.objects.filter(
        status=MarketListing.Status.ACTIVE,
        expires_at__gt=timezone.now(),
    ).select_related("seller__user", "item_template")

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


def purchase_listing(buyer: Manor, listing_id: int, *, quantity: int | None = None) -> MarketTransaction:
    """
    购买挂单物品（并发安全版本）

    锁定顺序：MarketListing -> 买家/卖家 Manor（按主键升序防死锁）-> 买家 InventoryItem
    """
    with transaction.atomic():
        listing = MarketListing.objects.select_for_update().filter(id=listing_id).first()
        if not listing:
            raise TradeValidationError("挂单不存在")
        if listing.status != MarketListing.Status.ACTIVE:
            raise TradeValidationError("该挂单已下架")
        if listing.is_expired:
            raise TradeValidationError("该挂单已过期")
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

    buyer_mail_sent, seller_mail_sent = _send_purchase_notifications(
        buyer=buyer,
        listing=listing,
        tax_amount=tax_amount,
        seller_received=seller_received,
        transaction_record=transaction_record,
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
    """处理过期挂单，通过邮件退回物品并清理无成交记录的过期挂单。"""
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
    active_count = MarketListing.objects.filter(status=MarketListing.Status.ACTIVE).count()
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
