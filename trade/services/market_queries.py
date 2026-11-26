from __future__ import annotations

from datetime import timedelta
from typing import Any, Collection

from django.utils import timezone

from gameplay.item_categories import build_item_category_q, build_item_rarity_q


def get_active_listings_queryset(
    *,
    market_listing_model: Any,
    now: Any,
    order_by: str,
    allowed_order_by: set[str],
    legacy_tool_effect_types: Collection[str] = (),
    item_template_id: int | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    rarity: str | None = None,
    search_query: str | None = None,
):
    del legacy_tool_effect_types
    queryset = market_listing_model.objects.filter(
        status=market_listing_model.Status.ACTIVE,
        expires_at__gt=now,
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

    safe_order_by = order_by if order_by in allowed_order_by else "-listed_at"
    # Keep pagination deterministic when multiple listings share the same sort timestamp/value.
    return queryset.order_by(safe_order_by, "-id")


def get_user_expired_listings_queryset(*, market_listing_model: Any, manor: Any, now: Any):
    return market_listing_model.objects.filter(
        seller=manor,
        status=market_listing_model.Status.ACTIVE,
        expires_at__lte=now,
    )


def get_expired_listings_queryset(*, market_listing_model: Any, now: Any):
    return market_listing_model.objects.filter(
        status=market_listing_model.Status.ACTIVE,
        expires_at__lte=now,
    )


def get_my_listings_queryset(*, market_listing_model: Any, manor: Any, status: str | None = None):
    queryset = market_listing_model.objects.filter(seller=manor).select_related("item_template", "buyer__user")

    if status and status != "all":
        queryset = queryset.filter(status=status)

    return queryset.order_by("-listed_at", "-id")


def get_market_stats_payload(*, market_listing_model: Any, market_transaction_model: Any, now: Any) -> dict[str, int]:
    active_count = market_listing_model.objects.filter(status=market_listing_model.Status.ACTIVE).count()
    local_now = timezone.localtime(now) if timezone.is_aware(now) else now
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    sold_today = market_transaction_model.objects.filter(
        transaction_at__gte=day_start,
        transaction_at__lt=day_end,
    ).count()
    return {
        "active_count": active_count,
        "sold_today": sold_today,
    }
