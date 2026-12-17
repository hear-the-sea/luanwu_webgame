"""拍卖行复合准入规则（消费声望 + 账号注册时长）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.config import TRADE
from core.exceptions import TradeValidationError
from gameplay.models import Manor
from gameplay.services.manor.prestige import get_spending_prestige
from trade.services.access import TradeAccessStatus, evaluate_trade_access, require_trade_access

AUCTION_MIN_PRESTIGE = TRADE.AUCTION_MIN_PRESTIGE
AUCTION_MIN_ACCOUNT_AGE_DAYS = TRADE.TRADE_MIN_ACCOUNT_AGE_DAYS


def get_auction_prestige(manor: Any) -> int:
    return get_spending_prestige(manor)


def get_auction_access_status(manor: Any, *, now: datetime | None = None) -> TradeAccessStatus:
    return evaluate_trade_access(
        manor,
        min_prestige=AUCTION_MIN_PRESTIGE,
        min_account_age_days=AUCTION_MIN_ACCOUNT_AGE_DAYS,
        scene_label="进入拍卖行",
        now=now,
    )


def can_enter_auction(manor: Any, *, now: datetime | None = None) -> bool:
    return get_auction_access_status(manor, now=now).allowed


def require_auction_access(manor: Manor, *, now: datetime | None = None) -> None:
    manor_pk = getattr(manor, "pk", None)
    if isinstance(manor, Manor) and isinstance(manor_pk, int) and not isinstance(manor_pk, bool):
        fresh_manor = (
            Manor.objects.select_related("user")
            .only("id", "prestige", "prestige_silver_spent", "user__id", "user__date_joined")
            .filter(pk=manor_pk)
            .first()
        )
        if fresh_manor is None:
            raise TradeValidationError("庄园不存在")
        target: Any = fresh_manor
    else:
        target = manor
    require_trade_access(
        target,
        min_prestige=AUCTION_MIN_PRESTIGE,
        min_account_age_days=AUCTION_MIN_ACCOUNT_AGE_DAYS,
        scene_label="进入拍卖行",
        now=now,
    )
