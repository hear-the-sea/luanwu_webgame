from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from core.config import RECRUITMENT
from gameplay.services.utils.cache import invalidate_recruitment_hall_cache as _invalidate_recruitment_hall_cache

from ..models import GuestRarity, RecruitmentPool

NON_REPEATABLE_RARITIES = frozenset(
    {
        GuestRarity.GREEN,
        GuestRarity.BLUE,
        GuestRarity.RED,
        GuestRarity.PURPLE,
        GuestRarity.ORANGE,
    }
)

CORE_POOL_TIERS = (
    RecruitmentPool.Tier.CUNMU,
    RecruitmentPool.Tier.XIANGSHI,
    RecruitmentPool.Tier.HUISHI,
    RecruitmentPool.Tier.DIANSHI,
)

# 聚贤庄每名候选人物收为家丁时对应的家丁数量
RETAINERS_PER_CANDIDATE = 5


def get_candidate_expiration_cutoff(now: datetime | None = None) -> datetime:
    """返回候选门客 24 小时有效期的截止时间戳（created_at <= cutoff 视为已过期）。"""
    current_time = now or timezone.now()
    expire_hours = max(1, int(RECRUITMENT.CANDIDATE_EXPIRE_HOURS))
    return current_time - timedelta(hours=expire_hours)


def invalidate_recruitment_hall_cache(manor_id: int | None) -> None:
    if not manor_id:
        return
    from django.db import transaction

    resolved_id = int(manor_id)
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(lambda: _invalidate_recruitment_hall_cache(resolved_id), robust=True)
        return
    _invalidate_recruitment_hall_cache(resolved_id)


__all__ = [
    "CORE_POOL_TIERS",
    "NON_REPEATABLE_RARITIES",
    "RETAINERS_PER_CANDIDATE",
    "get_candidate_expiration_cutoff",
    "invalidate_recruitment_hall_cache",
]
