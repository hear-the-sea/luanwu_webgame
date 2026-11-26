"""演武台开放开关；关闭时对普通玩家隐藏入口与守擂记录并拦截操作。"""

from __future__ import annotations

from django.conf import settings


def arena_ring_enabled() -> bool:
    return bool(getattr(settings, "ARENA_RING_ENABLED", False))
