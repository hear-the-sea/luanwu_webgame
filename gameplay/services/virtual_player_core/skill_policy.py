from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

# These catalogs describe event/quest/NPC-only abilities, not skills available to a
# virtual player's normal roster.  Keep the boundary centralized so bootstrap,
# maintenance, and arena ladder virtual rivals cannot disagree about the virtual skill surface.
VIRTUAL_PLAYER_EXCLUDED_SKILL_PREFIXES = (
    "chongyang_",
    "gl_top_",
    "guild_",
    "kunlun_",
    "surname_",
    "wanxian_",
    "zhanlong_",
)


def extract_skill_book_skill_key(effect_payload: Mapping[str, Any] | None) -> str:
    if not isinstance(effect_payload, Mapping):
        return ""
    for field in ("skill_key", "skill"):
        raw = effect_payload.get(field)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def is_virtual_player_skill_allowed(
    skill_key: str,
    *,
    book_skill_keys: Collection[str] | None = None,
) -> bool:
    normalized = str(skill_key).strip()
    if not normalized:
        return False
    if any(normalized.startswith(prefix) for prefix in VIRTUAL_PLAYER_EXCLUDED_SKILL_PREFIXES):
        return False
    if book_skill_keys:
        return normalized in book_skill_keys
    return True


__all__ = [
    "VIRTUAL_PLAYER_EXCLUDED_SKILL_PREFIXES",
    "extract_skill_book_skill_key",
    "is_virtual_player_skill_allowed",
]
