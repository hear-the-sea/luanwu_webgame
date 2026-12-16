"""拍卖行全服广播（复用世界聊天频道，幂等且降级安全）。"""

from __future__ import annotations

import logging
from uuid import NAMESPACE_URL, uuid5

from django.core.exceptions import ImproperlyConfigured
from django.db import InterfaceError, OperationalError
from django.utils import timezone

from core.utils.infrastructure import (
    INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from core.utils.task_monitoring import increment_degraded_counter
from gameplay.services.world_chat_delivery import (
    WORLD_CHAT_DELIVERY_MARKER_PREFIX,
    _broadcast_world_chat_payload,
    append_history_sync,
    mark_delivery_broadcasted_sync,
)
from trade.models import AuctionRound, AuctionSlot
from websocket.backends.chat_history import WorldChatDeliveryStage
from websocket.exceptions import WorldChatInfrastructureError

logger = logging.getLogger(__name__)

AUCTION_BROADCAST_SENDER = {"id": 0, "name": "【拍卖行】"}
AUCTION_BROADCAST_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    WorldChatInfrastructureError,
    OperationalError,
    InterfaceError,
    ImproperlyConfigured,
    NotImplementedError,
    infrastructure_exceptions=INFRASTRUCTURE_EXCEPTIONS,
)
_TIER_SORT_RANK: dict[str, int] = {
    AuctionSlot.Tier.HEADLINE: 0,
    AuctionSlot.Tier.FEATURED: 1,
    AuctionSlot.Tier.STANDARD: 2,
}


def _publish_world_chat_system_message(*, event_key: str, text: str) -> bool:
    """向世界聊天频道幂等发布一条拍卖行系统播报，异常时仅记录告警。"""
    normalized_text = str(text or "").strip()
    if not normalized_text:
        return False

    now = timezone.now()
    message_id = str(uuid5(NAMESPACE_URL, f"auction-broadcast:{event_key}"))
    payload = {
        "type": "message",
        "channel": "world",
        "id": message_id,
        "operation_id": f"auction:{event_key}",
        "ts": int(now.timestamp() * 1000),
        "sender": dict(AUCTION_BROADCAST_SENDER),
        "text": normalized_text,
    }
    marker_key = f"{WORLD_CHAT_DELIVERY_MARKER_PREFIX}auction:{event_key}"

    try:
        stage = append_history_sync(payload, delivery_marker_key=marker_key)
        if stage is not WorldChatDeliveryStage.BROADCASTED:
            _broadcast_world_chat_payload(payload)
            mark_delivery_broadcasted_sync(marker_key)
        return True
    except AUCTION_BROADCAST_EXCEPTIONS as exc:
        logger.warning("拍卖行世界播报失败（已降级忽略）: event=%s error=%s", event_key, exc)
        increment_degraded_counter("auction_broadcast", cache_unavailable=True)
        return False


def broadcast_auction_round_started(round_id: int) -> bool:
    """播报新一轮拍卖开启信息与重点拍品。"""
    try:
        auction_round = AuctionRound.objects.prefetch_related("slots__item_template").filter(pk=round_id).first()
        if not auction_round:
            return False

        slots = sorted(
            list(auction_round.slots.all()),
            key=lambda s: (_TIER_SORT_RANK.get(s.tier, 2), -int(s.starting_price or 0), s.id),
        )
    except AUCTION_BROADCAST_EXCEPTIONS as exc:
        logger.warning("拍卖行开拍播报查询失败（已降级忽略）: round_id=%s error=%s", round_id, exc)
        increment_degraded_counter("auction_broadcast", cache_unavailable=True)
        return False

    if not slots:
        return False

    highlights = [slot.display_item_name for slot in slots[:3]]
    theme_part = f"「{auction_round.theme_name}」" if auction_round.theme_name else ""
    close_text = timezone.localtime(auction_round.end_at).strftime("%m-%d %H:%M")
    text = (
        f"第{auction_round.round_number}轮拍卖{theme_part}现已开拍！"
        f"本轮精选：{'、'.join(highlights)}（共 {len(slots)} 项拍品），"
        f"将于 {close_text} 落槌，前往【交易 → 拍卖行】即可暗拍捡漏！"
    )
    return _publish_world_chat_system_message(event_key=f"start:{auction_round.pk}", text=text)


def broadcast_auction_round_settled(round_id: int, sold_count: int, total_gold_bars: int) -> bool:
    """播报已结算轮次的成交捷报（仅在存在成交时触发）。"""
    if int(sold_count or 0) <= 0:
        return False

    try:
        auction_round = AuctionRound.objects.prefetch_related("slots__item_template").filter(pk=round_id).first()
        if not auction_round:
            return False

        sold_slots = sorted(
            [slot for slot in auction_round.slots.all() if slot.status == AuctionSlot.Status.SOLD],
            key=lambda s: (
                _TIER_SORT_RANK.get(s.tier, 2),
                -int(s.settlement_price if s.settlement_price is not None else s.current_price or 0),
                s.id,
            ),
        )
    except AUCTION_BROADCAST_EXCEPTIONS as exc:
        logger.warning("拍卖行落槌播报查询失败（已降级忽略）: round_id=%s error=%s", round_id, exc)
        increment_degraded_counter("auction_broadcast", cache_unavailable=True)
        return False
    if not sold_slots:
        return False

    summaries = []
    for slot in sold_slots[:2]:
        price = slot.settlement_price if slot.settlement_price is not None else slot.current_price
        winners = max(1, int(slot.winner_count_actual or 1))
        summaries.append(f"{slot.display_item_name}（{price}金条×{winners}人）")

    theme_part = f"「{auction_round.theme_name}」" if auction_round.theme_name else ""
    text = (
        f"第{auction_round.round_number}轮拍卖{theme_part}已落槌！"
        f"共成交 {sold_count} 项（合计 {total_gold_bars} 金条），"
        f"焦点成交：{'、'.join(summaries)}。"
    )
    return _publish_world_chat_system_message(event_key=f"settle:{auction_round.pk}", text=text)
