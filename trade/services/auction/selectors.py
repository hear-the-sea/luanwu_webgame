"""Read-only selector helpers for auction service."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from django.db.models import Count, Q, QuerySet, Sum

from core.utils import safe_int
from gameplay.item_categories import build_item_category_q, build_item_rarity_q
from gameplay.models import Manor
from trade.models import AuctionBid, AuctionDelivery, AuctionRound, AuctionSlot
from trade.services.auction.bidding import get_cutoff_price, get_slot_ranking, is_in_winning_range
from trade.services.auction.constants import ALLOWED_AUCTION_ORDER_BY
from trade.services.auction.gold_bars import get_available_gold_bars, get_frozen_gold_bars
from trade.services.auction.rounds import get_current_round
from trade.services.auction_config import get_auction_settings

_HISTORY_TIER_RANK: dict[str, int] = {
    AuctionSlot.Tier.HEADLINE: 0,
    AuctionSlot.Tier.FEATURED: 1,
    AuctionSlot.Tier.STANDARD: 2,
}


def _get_winner_count(slot: AuctionSlot) -> int:
    return max(1, safe_int(getattr(slot, "quantity", 1), 1))


def get_active_slots(
    category: str = None,
    subcategory: str = None,
    rarity: str = None,
    search_query: str = None,
    order_by: str = "-current_price",
    *,
    current_round=None,
) -> QuerySet:
    """获取当前活跃的拍卖位列表。"""
    if current_round is None:
        current_round = get_current_round()
    if not current_round:
        return AuctionSlot.objects.none()

    queryset = AuctionSlot.objects.filter(round=current_round, status=AuctionSlot.Status.ACTIVE).select_related(
        "item_template", "highest_bidder", "round"
    )

    category_q = build_item_category_q(category or "all", subcategory or "all", prefix="item_template__")
    if category_q:
        queryset = queryset.filter(category_q)

    rarity_q = build_item_rarity_q(rarity, prefix="item_template__")
    if rarity_q:
        queryset = queryset.filter(rarity_q)

    normalized_search = str(search_query or "").strip()[:64]
    if normalized_search:
        queryset = queryset.filter(item_template__name__icontains=normalized_search)

    if not order_by or not isinstance(order_by, str):
        order_by = "-current_price"
    else:
        order_by = order_by.strip()
        if order_by.startswith("-"):
            field = order_by[1:]
            if field not in ALLOWED_AUCTION_ORDER_BY:
                order_by = "-current_price"
            else:
                order_by = f"-{field}"
        else:
            if order_by not in ALLOWED_AUCTION_ORDER_BY:
                order_by = "-current_price"

    return queryset.order_by(order_by, "-id")


def get_my_bids(manor: Manor, include_history: bool = False, *, current_round=None) -> QuerySet:
    """获取我的出价记录。"""
    queryset = AuctionBid.objects.filter(manor=manor).select_related(
        "slot__item_template", "slot__round", "slot__highest_bidder"
    )

    if not include_history:
        if current_round is None:
            current_round = get_current_round()
        if current_round:
            queryset = queryset.filter(slot__round=current_round)
        else:
            return AuctionBid.objects.none()

    return queryset.order_by("-created_at", "-id")


def get_my_leading_bids(manor: Manor, *, current_round=None) -> List[AuctionSlot]:
    """获取我当前在中标范围内的拍卖位。"""
    if current_round is None:
        current_round = get_current_round()
    if not current_round:
        return []

    my_active_bids = list(
        AuctionBid.objects.filter(
            manor=manor,
            status=AuctionBid.Status.ACTIVE,
            slot__round=current_round,
            slot__status=AuctionSlot.Status.ACTIVE,
        ).select_related("slot", "slot__item_template")
    )

    if not my_active_bids:
        return []

    # Batch fetch rankings to avoid N+1
    slot_ids = [bid.slot_id for bid in my_active_bids]

    # We need to sort by amount DESC, created_at ASC, id ASC to determine rank.
    # Fetching slot_id and manor_id is enough to determine position
    competitor_bids = (
        AuctionBid.objects.filter(slot_id__in=slot_ids, status=AuctionBid.Status.ACTIVE)
        .values_list("slot_id", "manor_id")
        .order_by("slot_id", "-amount", "created_at", "id")
    )

    # Build first-occurrence rank map in one pass to avoid list.index() scans.
    rank_map: dict[tuple[int, int], int] = {}
    current_slot_id: int | None = None
    current_rank = 0
    for slot_id, bidder_id in competitor_bids:
        if slot_id != current_slot_id:
            current_slot_id = slot_id
            current_rank = 1
        else:
            current_rank += 1
        rank_map.setdefault((slot_id, bidder_id), current_rank)

    result = []
    for bid in my_active_bids:
        slot = bid.slot
        rank = rank_map.get((slot.id, manor.id))
        if rank is not None and rank <= _get_winner_count(slot):
            result.append(slot)

    return result


def get_my_safe_slots_count(manor: Manor, *, current_round=None) -> int:
    """获取我当前在中标范围内的拍卖位数量（维克里拍卖）。"""
    return len(get_my_leading_bids(manor, current_round=current_round))


def get_slot_bid_info(slot: AuctionSlot, manor: Manor = None) -> Dict:
    """获取拍卖位的出价信息（维克里拍卖，不含具体排名）。"""
    ranking = get_slot_ranking(slot)
    winner_count = _get_winner_count(slot)
    bidder_count = len(ranking)
    cutoff_price = get_cutoff_price(slot, ranking=ranking)

    info = {
        "winner_count": winner_count,
        "bidder_count": bidder_count,
        "cutoff_price": cutoff_price,
        "is_full": bidder_count >= winner_count,
        "my_bid_amount": None,
        "is_safe": None,
    }

    if manor:
        my_bid = next((b for b in ranking if b.manor_id == manor.id), None)
        if my_bid:
            info["my_bid_amount"] = my_bid.amount
            info["is_safe"] = is_in_winning_range(slot, manor)

    return info


def get_slots_bid_info_batch(slots: List[AuctionSlot], manor: Manor = None) -> Dict[int, Dict]:
    """批量获取多个拍卖位的出价信息（优化 N+1 查询）。"""
    if not slots:
        return {}

    slot_ids = [slot.id for slot in slots]
    # 仅拉取排名所需的 3 个标量字段，避免批量实例化 AuctionBid ORM 对象。
    all_bids = list(
        AuctionBid.objects.filter(slot_id__in=slot_ids, status=AuctionBid.Status.ACTIVE)
        .order_by("slot_id", "-amount", "created_at", "id")
        .values_list("slot_id", "manor_id", "amount")
    )

    bids_by_slot: Dict[int, List[tuple[int, int]]] = {}
    for slot_id, bidder_id, amount in all_bids:
        bids_by_slot.setdefault(slot_id, []).append((bidder_id, amount))

    result: Dict[int, Dict] = {}
    manor_id = manor.id if manor else None
    for slot in slots:
        ranking = bids_by_slot.get(slot.id, [])
        winner_count = _get_winner_count(slot)
        bidder_count = len(ranking)
        if bidder_count >= winner_count:
            cutoff_price = ranking[winner_count - 1][1]
        elif ranking:
            cutoff_price = ranking[-1][1]
        else:
            cutoff_price = slot.starting_price

        info = {
            "winner_count": winner_count,
            "bidder_count": bidder_count,
            "cutoff_price": cutoff_price,
            "is_full": bidder_count >= winner_count,
            "my_bid_amount": None,
            "is_safe": None,
        }

        if manor_id is not None:
            for index, (bidder_id, amount) in enumerate(ranking, start=1):
                if bidder_id == manor_id:
                    info["my_bid_amount"] = amount
                    info["is_safe"] = index <= winner_count
                    break

        result[slot.id] = info

    return result


def get_auction_stats(manor: Manor = None) -> Dict:
    """获取拍卖行统计信息（维克里拍卖）。"""
    current_round = get_current_round()
    auction_settings = get_auction_settings()
    close_hour = getattr(auction_settings, "close_hour", None)
    close_minute = int(getattr(auction_settings, "close_minute", 0) or 0)
    close_time_label = f"{int(close_hour):02d}:{close_minute:02d}" if close_hour is not None else ""
    stats: Dict[str, Any] = {
        "current_round": None,
        "theme_name": "",
        "theme_subtitle": "",
        "end_at": None,
        "cycle_days": int(getattr(auction_settings, "cycle_days", 2) or 2),
        "close_time_label": close_time_label,
        "time_remaining": 0,
        "total_slots": 0,
        "active_slots": 0,
        "my_leading_count": 0,
        "my_frozen_gold_bars": 0,
        "available_gold_bars": 0,
    }

    if current_round:
        stats["current_round"] = current_round.round_number
        stats["theme_name"] = getattr(current_round, "theme_name", "") or ""
        stats["theme_subtitle"] = getattr(current_round, "theme_subtitle", "") or ""
        stats["end_at"] = current_round.end_at
        stats["time_remaining"] = current_round.time_remaining
        slot_counts = current_round.slots.aggregate(
            total=Count("id"),
            active=Count("id", filter=Q(status=AuctionSlot.Status.ACTIVE)),
        )
        stats["total_slots"] = int(slot_counts["total"] or 0)
        stats["active_slots"] = int(slot_counts["active"] or 0)

    if manor:
        if current_round:
            stats["my_leading_count"] = get_my_safe_slots_count(manor, current_round=current_round)
        frozen_gold_bars = get_frozen_gold_bars(manor)
        stats["my_frozen_gold_bars"] = frozen_gold_bars
        stats["available_gold_bars"] = get_available_gold_bars(manor, frozen_gold_bars=frozen_gold_bars)

    return stats


def get_last_sold_prices_map(
    config_keys: List[str],
    *,
    bundle_quantities: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """批量获取各拍品最近一次成交的统一结算价（金条）；提供 bundle_quantities 时仅匹配同规格整包。"""
    normalized_keys = sorted({str(key or "").strip() for key in config_keys if str(key or "").strip()})
    if not normalized_keys:
        return {}

    expected_bundles = (
        {
            str(key or "").strip(): max(1, safe_int(bundle, 1, min_val=1))
            for key, bundle in bundle_quantities.items()
            if str(key or "").strip()
        }
        if bundle_quantities
        else None
    )

    queryset = AuctionSlot.objects.filter(
        config_key__in=normalized_keys,
        status=AuctionSlot.Status.SOLD,
    )
    if expected_bundles is not None:
        pair_q = Q()
        for key in normalized_keys:
            expected_bundle = expected_bundles.get(key)
            if expected_bundle is not None:
                pair_q |= Q(config_key=key, bundle_quantity=expected_bundle)
            else:
                pair_q |= Q(config_key=key)
        queryset = queryset.filter(pair_q)

    rows = queryset.order_by("config_key", "-round__round_number", "-id").values_list(
        "config_key", "settlement_price", "current_price"
    )
    result: Dict[str, int] = {}
    for config_key, settlement_price, current_price in rows:
        if config_key in result:
            continue
        resolved = settlement_price if settlement_price is not None else current_price
        if resolved is not None and int(resolved) > 0:
            result[config_key] = int(resolved)
    return result


def get_recent_auction_history(limit_rounds: int = 5) -> List[Dict]:
    """获取最近已完成的拍卖轮次及其各拍位成交结果（默认近 5 轮）。"""
    limit = max(1, min(20, safe_int(limit_rounds, 5, min_val=1)))
    rounds = list(
        AuctionRound.objects.filter(status=AuctionRound.Status.COMPLETED)
        .prefetch_related("slots__item_template")
        .order_by("-round_number")[:limit]
    )

    # 兼容 0014 迁移前的历史多中标拍位（winner_count_actual 为 0）：批量反查实际成交单数与金额，避免低估为 1 人。
    legacy_sold_slot_ids = [
        slot.id
        for auction_round in rounds
        for slot in auction_round.slots.all()
        if slot.status == AuctionSlot.Status.SOLD and int(getattr(slot, "winner_count_actual", 0) or 0) <= 0
    ]
    legacy_delivery_stats: Dict[int, tuple[int, int]] = {}
    legacy_won_bid_counts: Dict[int, int] = {}
    if legacy_sold_slot_ids:
        for row in (
            AuctionDelivery.objects.filter(slot_id__in=legacy_sold_slot_ids)
            .values("slot_id")
            .annotate(winner_count=Count("id"), total_gold=Sum("settlement_price"))
        ):
            legacy_delivery_stats[int(row["slot_id"])] = (
                int(row["winner_count"] or 0),
                int(row["total_gold"] or 0),
            )
        missing_delivery_ids = [sid for sid in legacy_sold_slot_ids if sid not in legacy_delivery_stats]
        if missing_delivery_ids:
            for row in (
                AuctionBid.objects.filter(slot_id__in=missing_delivery_ids, status=AuctionBid.Status.WON)
                .values("slot_id")
                .annotate(winner_count=Count("id"))
            ):
                legacy_won_bid_counts[int(row["slot_id"])] = int(row["winner_count"] or 0)

    history: List[Dict] = []
    for auction_round in rounds:
        slots = sorted(
            list(auction_round.slots.all()),
            key=lambda s: (
                _HISTORY_TIER_RANK.get(getattr(s, "tier", AuctionSlot.Tier.STANDARD), 2),
                -int(s.settlement_price if s.settlement_price is not None else s.current_price or 0),
                s.id,
            ),
        )
        slot_rows = []
        sold_count = 0
        total_gold_bars = 0
        for slot in slots:
            is_sold = slot.status == AuctionSlot.Status.SOLD
            price = (
                slot.settlement_price
                if slot.settlement_price is not None
                else (slot.current_price if is_sold else None)
            )
            winners = int(getattr(slot, "winner_count_actual", 0) or 0) if is_sold else 0
            slot_total_gold = int(price or 0) * winners
            if is_sold and winners <= 0:
                delivery_stat = legacy_delivery_stats.get(slot.id)
                if delivery_stat and delivery_stat[0] > 0:
                    winners = delivery_stat[0]
                    slot_total_gold = delivery_stat[1] if delivery_stat[1] > 0 else int(price or 0) * winners
                else:
                    won_bids = legacy_won_bid_counts.get(slot.id, 0)
                    winners = won_bids if won_bids > 0 else 1
                    slot_total_gold = int(price or 0) * winners
            if is_sold:
                sold_count += 1
                total_gold_bars += slot_total_gold
            slot_rows.append(
                {
                    "slot": slot,
                    "item_template": slot.item_template,
                    "display_name": slot.display_item_name,
                    "bundle_quantity": max(1, int(getattr(slot, "bundle_quantity", 1) or 1)),
                    "tier": getattr(slot, "tier", AuctionSlot.Tier.STANDARD),
                    "slot_label": getattr(slot, "slot_label", "") or slot.get_tier_display(),
                    "winner_quota": _get_winner_count(slot),
                    "winner_count_actual": winners,
                    "settlement_price": price,
                    "starting_price": slot.starting_price,
                    "bid_count": slot.bid_count,
                    "is_sold": is_sold,
                    "status_display": slot.get_status_display(),
                }
            )
        history.append(
            {
                "round_number": auction_round.round_number,
                "theme_name": getattr(auction_round, "theme_name", "") or "常规专场",
                "settled_at": auction_round.settled_at or auction_round.end_at,
                "sold_count": sold_count,
                "total_slots": len(slot_rows),
                "total_gold_bars": total_gold_bars,
                "slots": slot_rows,
            }
        )
    return history
