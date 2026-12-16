from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from core.config import WAREHOUSE
from guests.models import Guest, GuestStatus
from guests.services.template_identity import recruitable_source_template_ids

from ...models import InventoryItem, ItemTemplate
from .guest_items import guest_is_eligible_for_soul_fusion
from .guest_reset_helpers import get_rarity_conversion_block_reason
from .soul_fusion_helpers import (
    SOUL_FUSION_DEFAULT_ALLOWED_RARITIES,
    SOUL_FUSION_DEFAULT_MIN_LEVEL,
    get_soul_fusion_requirements,
)

GUEST_MODAL_TOOL_ACTIONS: frozenset[str] = frozenset(
    {
        "rebirth_guest",
        "disguise_guest",
        "disguise_guest_avatar",
        "soul_fusion",
        "reroll_growth",
        "reset_allocation",
        "upgrade_guest_rarity",
    }
)


@dataclass(frozen=True)
class GuestItemSelectionContext:
    guests_for_rebirth: list[Guest]
    guests_for_xisuidan: list[Guest]
    guests_for_xidianka: list[Guest]
    guests_for_soul_fusion: list[Guest]
    guests_for_rarity_upgrade: list[Guest]
    guests_for_disguise: list[Guest] = field(default_factory=list)
    guests_for_avatar_disguise: list[Guest] = field(default_factory=list)
    has_guest_avatar_disguise_card: bool = False


def _load_guest_tool_payloads(manor) -> list[object]:
    return list(
        manor.inventory_items.filter(
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity__gt=0,
            template__effect_type=ItemTemplate.EffectType.TOOL,
            template__is_usable=True,
        )
        .values_list("template__effect_payload", flat=True)
        .distinct()
    )


def _extract_rarity_upgrade_payload_source_keys(payload: object) -> list[str]:
    if not isinstance(payload, dict) or payload.get("action") != "upgrade_guest_rarity":
        return []

    keys: list[str] = []
    raw_source_keys = payload.get("source_template_keys")
    if isinstance(raw_source_keys, list):
        for key in raw_source_keys:
            normalized = str(key).strip()
            if normalized and normalized not in keys:
                keys.append(normalized)

    target_template_map = payload.get("target_template_map")
    if isinstance(target_template_map, dict):
        for key in target_template_map.keys():
            normalized = str(key).strip()
            if normalized and normalized not in keys:
                keys.append(normalized)

    source_rarity = payload.get("source_rarity")
    has_source_rarity = isinstance(source_rarity, str) and bool(source_rarity.strip())
    if not keys and not has_source_rarity:
        for key in WAREHOUSE.RARITY_UPGRADE_SOURCE_TEMPLATE_KEYS:
            if key not in keys:
                keys.append(key)
    return keys


def _collect_rarity_upgrade_source_keys(payloads: Iterable[object]) -> set[str]:
    source_keys: set[str] = set()
    for payload in payloads:
        source_keys.update(_extract_rarity_upgrade_payload_source_keys(payload))
    return source_keys


def _collect_rarity_upgrade_source_rarities(payloads: Iterable[object]) -> set[str]:
    source_rarities: set[str] = set()
    for payload in payloads:
        if not isinstance(payload, dict) or payload.get("action") != "upgrade_guest_rarity":
            continue

        source_rarity = payload.get("source_rarity")
        if isinstance(source_rarity, str) and source_rarity.strip():
            source_rarities.add(source_rarity.strip())
    return source_rarities


def _collect_soul_fusion_requirements(payloads: Iterable[object]) -> tuple[int, set[str]]:
    min_level: int | None = None
    allowed_rarities: set[str] = set()
    for payload in payloads:
        if not isinstance(payload, dict) or payload.get("action") != "soul_fusion":
            continue

        normalized_min_level, normalized_rarities = get_soul_fusion_requirements(payload)
        min_level = normalized_min_level if min_level is None else min(min_level, normalized_min_level)
        allowed_rarities.update(normalized_rarities)

    return (
        min_level or SOUL_FUSION_DEFAULT_MIN_LEVEL,
        allowed_rarities or set(SOUL_FUSION_DEFAULT_ALLOWED_RARITIES),
    )


def build_guest_item_selection_context(
    manor,
    *,
    eligible_guests: list[Guest],
    disguise_guests: list[Guest] | None = None,
    soul_fusion_guests: list[Guest] | None = None,
    tool_payloads: Iterable[object] | None = None,
    required_actions: Iterable[str] | None = None,
) -> GuestItemSelectionContext:
    active_actions = (
        GUEST_MODAL_TOOL_ACTIONS
        if required_actions is None
        else frozenset(str(action) for action in required_actions) & GUEST_MODAL_TOOL_ACTIONS
    )
    if not active_actions:
        return GuestItemSelectionContext(
            guests_for_rebirth=[],
            guests_for_xisuidan=[],
            guests_for_xidianka=[],
            guests_for_soul_fusion=[],
            guests_for_rarity_upgrade=[],
            guests_for_disguise=[],
            guests_for_avatar_disguise=[],
            has_guest_avatar_disguise_card=False,
        )

    payloads = list(tool_payloads) if tool_payloads is not None else _load_guest_tool_payloads(manor)
    has_guest_avatar_disguise_card = "disguise_guest_avatar" in active_actions and any(
        isinstance(payload, dict) and payload.get("action") == "disguise_guest_avatar" for payload in payloads
    )

    from guests.services.custom_guest import is_custom_guest

    idle_eligible_guests = [guest for guest in eligible_guests if guest.status == GuestStatus.IDLE]
    guests_for_rebirth = idle_eligible_guests if "rebirth_guest" in active_actions else []

    guests_for_xisuidan: list[Guest] = []
    if "reroll_growth" in active_actions:
        from guests.growth_engine import annotate_xisuidan_growth_summaries

        guests_for_xisuidan = [
            guest
            for guest in idle_eligible_guests
            if guest.level == 100 and (guest.xisuidan_used < 10 or is_custom_guest(guest))
        ]
        guests_for_xisuidan.sort(key=lambda guest: (guest.xisuidan_used, guest.template.name, guest.id))
        annotate_xisuidan_growth_summaries(guests_for_xisuidan)

    guests_for_xidianka: list[Guest] = []
    if "reset_allocation" in active_actions:
        guests_for_xidianka = [
            guest
            for guest in idle_eligible_guests
            if (
                guest.allocated_force != 0
                or guest.allocated_intellect != 0
                or guest.allocated_defense != 0
                or guest.allocated_agility != 0
            )
        ]

    guests_for_soul_fusion: list[Guest] = []
    if "soul_fusion" in active_actions:
        soul_fusion_min_level, soul_fusion_allowed_rarities = _collect_soul_fusion_requirements(payloads)
        soul_fusion_candidates = soul_fusion_guests if soul_fusion_guests is not None else eligible_guests
        recruitable_ids = recruitable_source_template_ids(guest.template for guest in soul_fusion_candidates)
        guests_for_soul_fusion = [
            guest
            for guest in soul_fusion_candidates
            if guest.template_id in recruitable_ids
            and not is_custom_guest(guest)
            and guest_is_eligible_for_soul_fusion(
                guest,
                min_level=soul_fusion_min_level,
                allowed_rarities=soul_fusion_allowed_rarities,
            )
        ]

    guests_for_rarity_upgrade: list[Guest] = []
    if "upgrade_guest_rarity" in active_actions:
        rarity_upgrade_source_keys = _collect_rarity_upgrade_source_keys(payloads)
        rarity_upgrade_source_rarities = _collect_rarity_upgrade_source_rarities(payloads)
        guests_for_rarity_upgrade = [
            guest
            for guest in eligible_guests
            if not is_custom_guest(guest)
            and guest.status == GuestStatus.IDLE
            and (
                guest.template.key in rarity_upgrade_source_keys
                or guest.template.rarity in rarity_upgrade_source_rarities
            )
        ]
        for guest in guests_for_rarity_upgrade:
            setattr(guest, "rarity_upgrade_block_reason", get_rarity_conversion_block_reason(guest))

    need_super_disguise = "disguise_guest" in active_actions
    need_avatar_disguise = "disguise_guest_avatar" in active_actions
    if need_super_disguise or need_avatar_disguise:
        disguise_candidates = disguise_guests if disguise_guests is not None else eligible_guests
        eligible_disguise_guests = [
            guest for guest in disguise_candidates if not guest.super_disguise_applied and not guest.avatar_override_key
        ]
    else:
        eligible_disguise_guests = []

    guests_for_disguise = eligible_disguise_guests if need_super_disguise else []
    guests_for_avatar_disguise = eligible_disguise_guests if need_avatar_disguise else []

    return GuestItemSelectionContext(
        guests_for_rebirth=guests_for_rebirth,
        guests_for_xisuidan=guests_for_xisuidan,
        guests_for_xidianka=guests_for_xidianka,
        guests_for_soul_fusion=guests_for_soul_fusion,
        guests_for_rarity_upgrade=guests_for_rarity_upgrade,
        guests_for_disguise=guests_for_disguise,
        guests_for_avatar_disguise=guests_for_avatar_disguise,
        has_guest_avatar_disguise_card=has_guest_avatar_disguise_card,
    )
