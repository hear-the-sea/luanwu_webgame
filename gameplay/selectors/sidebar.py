from __future__ import annotations

import logging

from django.core.cache import cache

from core.utils import safe_non_negative_int
from core.utils.cache_resilience import best_effort_cache_get, best_effort_cache_set

logger = logging.getLogger(__name__)

SIDEBAR_RANK_CACHE_TIMEOUT = 30


def _safe_cache_get(key: str, default=None):
    return best_effort_cache_get(cache, key, default, logger=logger, component="sidebar_selector")


def _safe_cache_set(key: str, value, timeout: int) -> None:
    best_effort_cache_set(cache, key, value, timeout, logger=logger, component="sidebar_selector")


def load_sidebar_rank(manor) -> int:
    from gameplay.services.ranking import get_player_rank

    cache_key_rank = f"sidebar:rank:{manor.id}"
    cached_rank = _safe_cache_get(cache_key_rank)
    if cached_rank is not None:
        return safe_non_negative_int(cached_rank)

    rank = safe_non_negative_int(get_player_rank(manor))
    _safe_cache_set(cache_key_rank, rank, timeout=SIDEBAR_RANK_CACHE_TIMEOUT)
    return rank


def load_sidebar_action_points(manor) -> int:
    from gameplay.services.action_points import get_current_action_points

    return get_current_action_points(manor)
