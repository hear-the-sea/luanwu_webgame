"""
Guest combatant builder.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from guests.guest_combat_stats import apply_custom_guest_low_loyalty_penalty, resolve_guest_combat_stats
from guests.models import Guest, Skill, SkillKind
from guests.utils.equipment_utils import compute_set_combat_effects

from ..active_config import ACTIVE_OPTION_KEYS
from ..random_context import CURRENT_BATTLE_ENGINE_VERSION, VANGUARD_20_PERCENT_ENGINE_VERSIONS
from .core import Combatant

logger = logging.getLogger(__name__)

# Guest combat constants
DEFAULT_GUEST_AGILITY = 80
DEFAULT_LUCK = 50
LEGACY_VANGUARD_RATIO = 0.25
VANGUARD_RATIO = 0.20


def _resolve_battle_avatar_url(guest: Guest) -> str:
    from guests.avatar import has_guest_avatar_override, resolve_guest_avatar_url

    if isinstance(guest, Guest):
        return resolve_guest_avatar_url(guest) if has_guest_avatar_override(guest) else ""

    raw_avatar_url = getattr(guest, "avatar_url", "")
    return raw_avatar_url.strip() if isinstance(raw_avatar_url, str) else ""


def _get_max_squad() -> int:
    """Get MAX_SQUAD from constants, with fallback."""
    try:
        from battle.constants import MAX_SQUAD as SQUAD

        return SQUAD
    except ImportError:
        return 5


def _serialize_skill(skill: Skill) -> dict:
    payload: dict[str, Any] = {
        "key": skill.key,
        "name": skill.name,
        "power": skill.base_power,
        "kind": getattr(skill, "kind", SkillKind.ACTIVE),
        "status_effect": getattr(skill, "status_effect", ""),
        "status_probability": getattr(skill, "status_probability", 0.0),
        "status_duration": getattr(skill, "status_duration", 1),
        "damage_formula": getattr(skill, "damage_formula", {}),
        "targets": getattr(skill, "targets", 1),
        "passive_config": getattr(skill, "passive_config", {}) or {},
    }
    # 主动扩展参数借助现有 JSON 字段持久化，保持既有技能序列化行为。
    if payload["kind"] == SkillKind.ACTIVE:
        options = payload["passive_config"].get("active") or {}
        payload.update(
            {
                key: (dict(value) if isinstance(value, dict) else value)
                for key, value in options.items()
                if key in ACTIVE_OPTION_KEYS
            }
        )
    return payload


def _normalize_override_keys(guest: Guest, override_keys: Any) -> list[str]:
    if not override_keys:
        return []

    try:
        raw_keys = [override_keys] if isinstance(override_keys, str) else list(override_keys)
    except TypeError:
        logger.warning(
            "Invalid override skills type; falling back to default skills",
            extra={
                "guest_id": getattr(guest, "pk", None),
                "override_skills_type": type(override_keys).__name__,
            },
        )
        return []

    return list(dict.fromkeys(str(key) for key in raw_keys if key))


def _serialize_override_skills(
    guest: Guest,
    override_keys: list[str],
    *,
    preloaded_override_skills: list[tuple[str, dict]] | None = None,
) -> list[dict] | None:
    if not override_keys:
        return None

    if preloaded_override_skills is not None:
        preloaded_map = dict(preloaded_override_skills)
        return [dict(preloaded_map[key]) for key in override_keys if key in preloaded_map]

    skills_by_key = {
        skill.key: _serialize_skill(skill) for skill in Skill.objects.filter(key__in=override_keys).order_by("key")
    }
    return [dict(skills_by_key[key]) for key in override_keys if key in skills_by_key]


def _preload_override_skills(
    guests: list[Guest],
    override_skill_keys: Optional[List[str]],
) -> list[tuple[str, dict]] | None:
    all_keys: list[str] = []
    seen: set[str] = set()
    for guest in guests:
        guest_override = getattr(guest, "_override_skills", None)
        effective = guest_override if guest_override is not None else override_skill_keys
        for key in _normalize_override_keys(guest, effective):
            if key not in seen:
                seen.add(key)
                all_keys.append(key)
    if not all_keys:
        return None
    skills_by_key = {
        skill.key: _serialize_skill(skill) for skill in Skill.objects.filter(key__in=all_keys).order_by("key")
    }
    return [(key, skills_by_key[key]) for key in all_keys if key in skills_by_key]


def _preload_legacy_snapshot_gear_items(guests: list[Guest]) -> dict[int, list[Any]] | None:
    legacy_guest_ids: list[int] = []
    seen: set[int] = set()
    for guest in guests:
        if isinstance(getattr(guest, "_set_combat_effects", None), list):
            continue
        if isinstance(getattr(guest, "_override_gear_items", None), (list, tuple)):
            continue
        guest_pk = getattr(guest, "pk", None)
        if not (isinstance(guest_pk, int) and not isinstance(guest_pk, bool) and guest_pk > 0):
            continue
        is_legacy_proxy = getattr(guest, "is_battle_snapshot_proxy", False) is True
        is_unprefetched_live_guest = isinstance(guest, Guest) and "gear_items" not in (
            getattr(guest, "_prefetched_objects_cache", None) or {}
        )
        if (is_legacy_proxy or is_unprefetched_live_guest) and guest_pk not in seen:
            seen.add(guest_pk)
            legacy_guest_ids.append(guest_pk)
    if not legacy_guest_ids:
        return None
    from guests.models import GearItem

    grouped: dict[int, list[Any]] = {gid: [] for gid in legacy_guest_ids}
    for item in GearItem.objects.filter(guest_id__in=legacy_guest_ids).select_related("template"):
        if item.guest_id is not None:
            grouped.setdefault(int(item.guest_id), []).append(item)
    return grouped


def _preload_unprefetched_guest_skills(
    guests: list[Guest],
    override_skill_keys: Optional[List[str]],
) -> dict[int, list[Any]] | None:
    """对未 prefetch ``skills`` 的实门客做单次批量查询，消除逐门客 N+1 查询技能表。"""
    unprefetched_ids: list[int] = []
    seen: set[int] = set()
    for guest in guests:
        if not isinstance(guest, Guest) or getattr(guest, "pk", None) is None:
            continue
        guest_override_skills = getattr(guest, "_override_skills", None)
        if guest_override_skills is not None or override_skill_keys is not None:
            continue
        prefetched = getattr(guest, "_prefetched_objects_cache", None) or {}
        if "skills" in prefetched:
            continue
        guest_pk = int(guest.pk)
        if guest_pk not in seen:
            seen.add(guest_pk)
            unprefetched_ids.append(guest_pk)
    if not unprefetched_ids:
        return None
    from guests.models import GuestSkill

    grouped: dict[int, list[Any]] = {gid: [] for gid in unprefetched_ids}
    for gs in GuestSkill.objects.filter(guest_id__in=unprefetched_ids).select_related("skill").order_by("id"):
        if gs.guest_id is not None and gs.skill is not None:
            grouped.setdefault(int(gs.guest_id), []).append(gs.skill)
    return grouped


def _serialize_guest_model_skills(
    guest: Guest,
    preloaded_skills_by_guest: dict[int, list[Any]] | None = None,
) -> list[dict]:
    guest_pk = getattr(guest, "pk", None)
    if guest_pk is None or not hasattr(guest, "skills"):
        return []
    if preloaded_skills_by_guest is not None and int(guest_pk) in preloaded_skills_by_guest:
        return [_serialize_skill(skill) for skill in preloaded_skills_by_guest[int(guest_pk)]]
    return [_serialize_skill(skill) for skill in guest.skills.all()]


def _serialize_guest_template_skills(guest: Guest) -> list[dict]:
    template = getattr(guest, "template", None)
    if not template or not hasattr(template, "initial_skills"):
        return []

    return [_serialize_skill(skill) for skill in template.initial_skills.all()]


def _resolve_guest_gear_items(guest: Guest) -> list[Any]:
    override_gear_items = getattr(guest, "_override_gear_items", None)
    if isinstance(override_gear_items, (list, tuple)):
        return list(override_gear_items)
    if isinstance(guest, Guest) and getattr(guest, "pk", None) is not None:
        prefetched = getattr(guest, "_prefetched_objects_cache", None) or {}
        if "gear_items" in prefetched:
            return list(guest.gear_items.all())
        return list(guest.gear_items.select_related("template"))
    guest_pk = getattr(guest, "pk", None)
    if (
        getattr(guest, "is_battle_snapshot_proxy", False) is True
        and isinstance(guest_pk, int)
        and not isinstance(guest_pk, bool)
        and guest_pk > 0
    ):
        from guests.models import GearItem

        return list(GearItem.objects.filter(guest_id=guest.pk).select_related("template"))
    return []


def resolve_guest_set_combat_effects(
    guest: Any,
    *,
    preloaded_gear_items_by_guest: dict[int, list[Any]] | None = None,
) -> list[dict[str, Any]]:
    import copy

    precomputed = getattr(guest, "_set_combat_effects", None)
    if isinstance(precomputed, list):
        return copy.deepcopy(precomputed)
    guest_pk = getattr(guest, "pk", None)
    if (
        preloaded_gear_items_by_guest is not None
        and isinstance(guest_pk, int)
        and guest_pk in preloaded_gear_items_by_guest
        and (getattr(guest, "is_battle_snapshot_proxy", False) is True or isinstance(guest, Guest))
    ):
        gear_items = preloaded_gear_items_by_guest[guest_pk]
    else:
        gear_items = _resolve_guest_gear_items(guest)
    if not gear_items:
        return []
    return compute_set_combat_effects(gear_items)


def serialize_skills(
    guest: Guest,
    override_skill_keys: Optional[List[str]] = None,
    *,
    preloaded_override_skills: list[tuple[str, dict]] | None = None,
    preloaded_gear_items_by_guest: dict[int, list[Any]] | None = None,
    preloaded_skills_by_guest: dict[int, list[Any]] | None = None,
) -> List[dict]:
    """
    Serialize guest skills to battle system format.

    Args:
        guest: Guest instance
        override_skill_keys: Optional skill key list to override guest's skills

    Returns:
        List of skill dicts
    """
    guest_override_skills = getattr(guest, "_override_skills", None)
    effective_override = guest_override_skills if guest_override_skills is not None else override_skill_keys
    normalized_override_keys = _normalize_override_keys(guest, effective_override)
    override_data = _serialize_override_skills(
        guest,
        normalized_override_keys,
        preloaded_override_skills=preloaded_override_skills,
    )
    if override_data is not None:
        base_skills = override_data
    elif getattr(guest, "pk", None) is not None and isinstance(guest, Guest):
        base_skills = _serialize_guest_model_skills(guest, preloaded_skills_by_guest=preloaded_skills_by_guest)
    else:
        base_skills = _serialize_guest_template_skills(guest)

    set_passives = resolve_guest_set_combat_effects(
        guest,
        preloaded_gear_items_by_guest=preloaded_gear_items_by_guest,
    )
    if set_passives:
        return [*base_skills, *set_passives]
    return base_skills


def serialize_guest_for_report(combatant: Combatant) -> Dict[str, Any]:
    payload = {
        "name": combatant.name,
        "attack": combatant.attack,
        "defense": combatant.defense,
        "hp": combatant.max_hp,
        "max_hp": combatant.max_hp,
        "initial_hp": combatant.initial_hp or combatant.max_hp,
        "remaining_hp": max(0, combatant.hp),
        "rarity": combatant.rarity,
        "priority": combatant.priority,
        "template_key": combatant.template_key,
        "guest_id": combatant.guest_id,
        "owner_entry_id": combatant.owner_entry_id,
        "combatant_slot": combatant.combatant_slot,
        "is_boss": combatant.is_boss,
        "level": combatant.level,
    }
    if isinstance(combatant.avatar_url, str) and combatant.avatar_url.strip():
        payload["avatar_url"] = combatant.avatar_url.strip()
    return payload


def resolve_guest_display_name(guest: Guest) -> str:
    override = getattr(guest, "_display_name_override", None)
    if isinstance(override, str) and override.strip():
        return override.strip()
    return guest.display_name


def build_guest_combatants(
    guests: List[Guest],
    side: str,
    limit: int | None = None,
    stat_bonuses: Optional[Dict[str, float]] = None,
    override_skill_keys: Optional[List[str]] = None,
) -> List[Combatant]:
    """
    Build guest combatant list.

    Args:
        guests: Guest list
        side: Side ("attacker" or "defender")
        limit: Max guest count
        stat_bonuses: Stat bonus dict {"attack": 0.3, ...}
        override_skill_keys: Temp skill list (overrides guest's skills)

    Returns:
        Combatant list
    """
    team: List[Combatant] = []
    use_limit = limit if limit is not None else _get_max_squad()

    MAX_STAT_VALUE = 999999

    selected_guests = guests[:use_limit]
    preloaded_override_skills = _preload_override_skills(selected_guests, override_skill_keys)
    preloaded_gear_items = _preload_legacy_snapshot_gear_items(selected_guests)
    preloaded_guest_skills = _preload_unprefetched_guest_skills(selected_guests, override_skill_keys)

    for guest in selected_guests:
        stats = resolve_guest_combat_stats(guest)
        attributes, battle_attack, battle_defense, battle_max_hp = apply_custom_guest_low_loyalty_penalty(guest, stats)

        bonuses = stat_bonuses or {}
        attack_mult = 1.0 + bonuses.get("attack", 0)
        defense_mult = 1.0 + bonuses.get("defense", 0)
        hp_mult = 1.0 + bonuses.get("hp", 0)

        # Keep combat attributes fractional until the damage formula consumes them.
        attack = min(MAX_STAT_VALUE, battle_attack * attack_mult)
        defense = min(MAX_STAT_VALUE, battle_defense * defense_mult)
        max_hp = min(MAX_STAT_VALUE, int(battle_max_hp * hp_mult))

        if stats.current_hp is not None:
            hp = min(max_hp, int(stats.current_hp * hp_mult))
            hp = max(1, hp)
        else:
            hp = max_hp

        agility = attributes["agility"]

        priority = 0
        team.append(
            Combatant(
                name=resolve_guest_display_name(guest),
                guest_id=getattr(guest, "id", None),
                attack=attack,
                defense=defense,
                hp=hp,
                max_hp=max_hp,
                side=side,
                rarity=guest.rarity,
                luck=getattr(guest, "luck", DEFAULT_LUCK),
                agility=agility,
                priority=priority,
                kind="guest",
                troop_strength=0,
                initial_hp=hp,
                template_key=guest.template.key,
                owner_entry_id=getattr(guest, "_owner_entry_id", None),
                combatant_slot=getattr(guest, "_combatant_slot", None),
                is_boss=bool(getattr(guest, "_is_boss", False)),
                skills=serialize_skills(
                    guest,
                    override_skill_keys=override_skill_keys,
                    preloaded_override_skills=preloaded_override_skills,
                    preloaded_gear_items_by_guest=preloaded_gear_items,
                    preloaded_skills_by_guest=preloaded_guest_skills,
                ),
                force_attr=attributes["force"],
                intellect_attr=attributes["intellect"],
                defense_attr=attributes["defense_stat"],
                level=getattr(guest, "level", 1),
                avatar_url=_resolve_battle_avatar_url(guest),
            )
        )
    return team


def assign_agility_based_priorities(
    attacker_units: List[Combatant],
    defender_units: List[Combatant],
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> None:
    """
    Dynamically assign priorities based on agility distribution.

    Rules:
    - Battle engine version 9 assigns the fastest 20% as vanguard.
    - Older versions keep the historical 25% vanguard ratio.
    - Remaining guests receive priority 0 (main force, round 2).
    """
    all_units = attacker_units + defender_units
    guests = [u for u in all_units if u.kind == "guest"]

    if not guests:
        return

    sorted_guests = sorted(
        guests,
        key=lambda guest: (
            guest.agility,
            1 if guest.side == "defender" else 0,
        ),
        reverse=True,
    )
    total = len(sorted_guests)

    ratio = VANGUARD_RATIO if battle_engine_version in VANGUARD_20_PERCENT_ENGINE_VERSIONS else LEGACY_VANGUARD_RATIO
    cutoff = max(1, int(total * ratio))

    for idx, guest in enumerate(sorted_guests):
        if idx < cutoff:
            guest.priority = -1
        else:
            guest.priority = 0
