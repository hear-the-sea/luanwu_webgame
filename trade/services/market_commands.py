from __future__ import annotations

import logging
from decimal import ROUND_CEILING, Decimal

from django.db import DatabaseError, transaction
from django.utils import timezone

from core.exceptions import TradeValidationError

logger = logging.getLogger(__name__)


def create_market_listing(
    manor,
    item_key: str,
    quantity: int,
    unit_price: int,
    duration: int,
    *,
    normalize_listing_inputs,
    listing_fees,
    load_market_item_template,
    validate_listing_price,
    validate_market_buy_or_list_access,
    manor_model,
    get_listing_fee,
    charge_listing_fee,
    lock_market_listing_inventory_item,
    get_frozen_gold_bars,
    validate_gold_bar_availability,
    validate_listing_inventory,
    decrement_market_listing_inventory,
    validate_listing_total_price,
    create_listing_record,
    market_listing_model,
    max_total_price: int,
    safe_int,
    schedule_market_stats_cache_invalidation,
):
    quantity, unit_price, duration = normalize_listing_inputs(quantity, unit_price, duration, safe_int=safe_int)

    if duration not in listing_fees:
        raise TradeValidationError(f"无效的上架时长，请选择 {list(listing_fees.keys())}")

    item_template = load_market_item_template(item_key)
    validate_listing_price(item_template, unit_price)

    if quantity <= 0:
        raise TradeValidationError("数量必须大于0")

    with transaction.atomic():
        locked_manor = manor_model.objects.select_for_update().get(pk=manor.pk)
        validate_market_buy_or_list_access(locked_manor)
        listing_fee = get_listing_fee(duration)
        charge_listing_fee(locked_manor, listing_fee)

        inventory_item = lock_market_listing_inventory_item(
            locked_manor=locked_manor,
            item_template=item_template,
        )
        validate_listing_inventory(inventory_item=inventory_item, quantity=quantity)

        if item_template.key == "gold_bar":
            frozen = get_frozen_gold_bars(manor)
            validate_gold_bar_availability(inventory_item=inventory_item, quantity=quantity, frozen=frozen)

        decrement_market_listing_inventory(inventory_item=inventory_item, quantity=quantity)

        total_price = validate_listing_total_price(
            unit_price=unit_price,
            quantity=quantity,
            max_total_price=max_total_price,
        )
        listing = create_listing_record(
            market_listing_model=market_listing_model,
            locked_manor=locked_manor,
            item_template=item_template,
            quantity=quantity,
            unit_price=unit_price,
            total_price=total_price,
            duration=duration,
            listing_fee=listing_fee,
        )
        schedule_market_stats_cache_invalidation()
        return listing


def purchase_market_listing(
    buyer,
    listing_id: int,
    *,
    quantity: int | None = None,
    market_listing_model,
    market_transaction_model,
    manor_model,
    get_locked_listing_for_purchase,
    validate_listing_for_purchase,
    lock_purchase_parties,
    validate_market_buy_or_list_access,
    pay_market_purchase,
    settle_market_sale_proceeds,
    grant_listing_item_to_buyer_locked,
    grant_market_item_locked,
    transaction_tax_rate: float,
    send_purchase_notifications,
    schedule_market_stats_cache_invalidation,
):
    with transaction.atomic():
        listing = get_locked_listing_for_purchase(
            market_listing_model=market_listing_model,
            listing_id=listing_id,
        )
        validate_listing_for_purchase(
            listing,
            buyer,
            active_status=market_listing_model.Status.ACTIVE,
        )
        purchase_quantity = listing.quantity if quantity is None else quantity
        if type(purchase_quantity) is not int or purchase_quantity <= 0:
            raise TradeValidationError("购买数量必须是正整数")
        if purchase_quantity > listing.quantity:
            raise TradeValidationError(f"剩余数量不足，当前仅剩 {listing.quantity} 件，请刷新后重试")
        purchase_total = listing.unit_price * purchase_quantity
        buyer_locked, seller_locked = lock_purchase_parties(
            manor_model=manor_model,
            buyer_pk=buyer.pk,
            seller_pk=listing.seller_id,
        )
        validate_market_buy_or_list_access(buyer_locked)

        pay_market_purchase(
            buyer_locked,
            item_name=listing.item_template.name,
            total_price=purchase_total,
        )

        # 使用 Decimal 向上取整计税，防止拆单小额购买（如 purchase_total <= 9）零税逃税及浮点精度误差。
        tax_amount = int(
            (Decimal(purchase_total) * Decimal(str(transaction_tax_rate))).to_integral_value(rounding=ROUND_CEILING)
        )
        seller_received = purchase_total - tax_amount

        if seller_locked is not None:
            seller_received = settle_market_sale_proceeds(
                seller_locked,
                item_name=listing.item_template.name,
                silver_amount=seller_received,
            )

        now = timezone.now()
        if purchase_quantity == listing.quantity:
            listing.status = market_listing_model.Status.SOLD
            listing.buyer = buyer_locked
            listing.sold_at = now
            listing.save(update_fields=["status", "buyer", "sold_at"])
        else:
            listing.quantity -= purchase_quantity
            listing.total_price = listing.unit_price * listing.quantity
            listing.save(update_fields=["quantity", "total_price"])

        transaction_record = market_transaction_model.objects.create(
            listing=listing,
            buyer=buyer_locked,
            quantity=purchase_quantity,
            total_price=purchase_total,
            tax_amount=tax_amount,
            seller_received=seller_received,
        )

        grant_listing_item_to_buyer_locked(
            buyer_locked=buyer_locked,
            item_template=listing.item_template,
            quantity=purchase_quantity,
            grant_item_locked=grant_market_item_locked,
        )
        schedule_market_stats_cache_invalidation()

    buyer_mail_sent, seller_mail_sent = send_purchase_notifications(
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


def cancel_market_listing(
    manor,
    listing_id: int,
    *,
    manor_model,
    market_listing_model,
    restore_cancelled_listing_inventory,
    build_cancel_listing_result,
    grant_market_item_locked,
    schedule_market_stats_cache_invalidation,
):
    with transaction.atomic():
        listing = market_listing_model.objects.select_for_update().filter(id=listing_id, seller=manor).first()

        if not listing:
            raise TradeValidationError("挂单不存在或无权取消")

        if listing.status != market_listing_model.Status.ACTIVE:
            raise TradeValidationError("该挂单已经不在售状态，无法取消")

        locked_manor = manor_model.objects.select_for_update().get(pk=listing.seller_id)

        listing.status = market_listing_model.Status.CANCELLED
        listing.save(update_fields=["status"])

        restore_cancelled_listing_inventory(
            manor=locked_manor,
            listing=listing,
            grant_item_locked=grant_market_item_locked,
        )
        schedule_market_stats_cache_invalidation()
        return build_cancel_listing_result(listing=listing)
