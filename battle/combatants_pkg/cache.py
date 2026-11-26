"""
Guest template cache management.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Dict

from django.core.cache import cache

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from guests.models import GuestTemplate

# Cache configuration (retained for backwards-compatible cache clearing callers)
GUEST_TEMPLATE_CACHE_KEY = "battle:guest_templates"


def get_guest_templates_by_keys(keys: Iterable[str]) -> Dict[str, GuestTemplate]:
    """按需加载指定 key 的门客模板（含 initial_skills），避免全表拉取数千条模板。"""
    unique_keys = list(dict.fromkeys(str(key) for key in keys if key))
    if not unique_keys:
        return {}
    return {
        template.key: template
        for template in GuestTemplate.objects.filter(key__in=unique_keys).prefetch_related("initial_skills")
    }


def get_all_guest_templates() -> Dict[str, GuestTemplate]:
    """加载全部门客模板（仅用于确实需要全量随机抽样的场景，日常战斗请使用 get_guest_templates_by_keys）。"""
    from core.utils.template_loader import load_templates_by_key

    return load_templates_by_key(GuestTemplate, keys=None, prefetch=["initial_skills"])


def clear_guest_template_cache() -> None:
    """Clear guest template cache (call when templates change)."""
    try:
        cache.delete(GUEST_TEMPLATE_CACHE_KEY)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        pass
