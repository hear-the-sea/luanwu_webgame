"""
门客装备属性与套装结算。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ..models import GearItem, GearSlot, GearTemplate, Guest
from ..utils.equipment_utils import SET_STAT_FIELD_MAP, GearSetInfoEntry, compute_set_bonus
from .equipment_payloads import GEAR_EXTRA_STAT_FIELDS, normalize_active_set_bonus, normalize_extra_stats, require_int

UNSIGNED_GUEST_STAT_FIELDS = frozenset({"force", "intellect", "defense_stat", "agility", "luck"})


def slot_capacity(slot: str) -> int:
    return {
        GearSlot.DEVICE: 3,
        GearSlot.ORNAMENT: 3,
    }.get(
        slot, 1
    )  # type: ignore[call-overload]


def apply_template_stats_to_guest(guest: Guest, template: GearTemplate, sign: int, updates: set[str]) -> None:
    guest.attack_bonus += sign * template.attack_bonus
    guest.defense_bonus += sign * template.defense_bonus
    extra_stats = normalize_extra_stats(template.extra_stats)
    for key, field in GEAR_EXTRA_STAT_FIELDS.items():
        value = extra_stats.get(key)
        if value:
            new_value = int(getattr(guest, field, 0) or 0) + sign * value
            if sign < 0 and field in UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)


def remove_extra_stats_from_guest(guest: Guest, template: GearTemplate, updates: set[str]) -> None:
    extra_stats = normalize_extra_stats(template.extra_stats)
    for key, field in GEAR_EXTRA_STAT_FIELDS.items():
        value = extra_stats.get(key)
        if not value:
            continue
        new_value = int(getattr(guest, field, 0) or 0) - value
        if field in UNSIGNED_GUEST_STAT_FIELDS:
            new_value = max(0, new_value)
        setattr(guest, field, new_value)
        updates.add(field)


def apply_set_bonuses(
    guest: Guest,
    *,
    gear_items: Iterable[GearItem] | None = None,
    persist: bool = True,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
    updates_out: set[str] | None = None,
) -> dict[str, int]:
    """
    重新计算套装效果，并将其数值写回门客属性。上一轮套装效果会被先撤销。
    """
    previous = normalize_active_set_bonus(guest.gear_set_bonus)
    current = compute_set_bonus(
        gear_items if gear_items is not None else guest.gear_items.select_related("template"),
        base_set_info=base_set_info,
    )
    if previous == current:
        return current

    updates = set()
    for stat, field in SET_STAT_FIELD_MAP.items():
        prev_value = previous.get(stat, 0)
        if prev_value:
            new_value = int(getattr(guest, field, 0) or 0) - prev_value
            if field in UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, field, new_value)
            updates.add(field)

    for stat, value in current.items():
        set_bonus_field = SET_STAT_FIELD_MAP.get(stat)
        if not set_bonus_field:
            continue
        normalized_value = require_int(value, field_name=f"computed set_bonus[{stat}]")
        if normalized_value:
            new_value = int(getattr(guest, set_bonus_field, 0) or 0) + normalized_value
            if set_bonus_field in UNSIGNED_GUEST_STAT_FIELDS:
                new_value = max(0, new_value)
            setattr(guest, set_bonus_field, new_value)
            updates.add(set_bonus_field)

    guest.gear_set_bonus = current
    updates.add("gear_set_bonus")
    if updates_out is not None:
        updates_out.update(updates)
    if updates and persist:
        guest.save(update_fields=list(updates))
    return current
