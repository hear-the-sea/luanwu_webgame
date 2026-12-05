"""Read-only strength projections shared by virtual-player maintenance paths."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from django.conf import settings

from gameplay.models import Building, Manor
from gameplay.services.virtual_player_core.contracts import ArenaGrowthObjective
from guests.models import Guest, GuestSkill
from guests.rarity import GUEST_RARITY_ORDER

from .projection import StrengthSummary, calculate_guest_arena_power
from .reference_snapshots import CORE_BUILDING_KEYS, build_strength_summary

_RARITY_RANK = {rarity: index for index, rarity in enumerate(GUEST_RARITY_ORDER)}


def guest_skill_keys_by_guest_id(guest_skills: Sequence[GuestSkill]) -> dict[int, tuple[str, ...]]:
    """Group already-loaded GuestSkill rows into deterministic per-guest skill_key tuples."""

    grouped: dict[int, list[str]] = defaultdict(list)
    for guest_skill in guest_skills:
        skill = getattr(guest_skill, "skill", None)
        skill_key = str(getattr(skill, "key", "") or "").strip()
        if skill_key:
            grouped[int(guest_skill.guest_id)].append(skill_key)
    return {guest_id: tuple(dict.fromkeys(keys)) for guest_id, keys in grouped.items()}


def guest_arena_power(
    guest: Guest,
    *,
    force: int,
    intellect: int,
    defense: int,
    agility: int,
    level: int | None = None,
    skill_keys: Sequence[str] | None = None,
) -> int:
    """Calculate arena power from already-loaded guest and template values."""

    return calculate_guest_arena_power(
        force=force,
        intellect=intellect,
        defense=int(defense) + int(getattr(guest, "defense_bonus", 0) or 0),
        defense_stat=int(defense),
        agility=agility,
        hp_bonus=int(guest.hp_bonus),
        archetype=str(guest.template.archetype),
        base_hp=int(guest.template.base_hp),
        level=int(guest.level if level is None else level),
        luck=int(getattr(guest, "luck", 0) or 0),
        troop_capacity=int(getattr(guest, "troop_capacity", 0) or 0),
        attack_bonus=int(getattr(guest, "attack_bonus", 0) or 0),
        skill_keys=skill_keys,
        formula_version=int(getattr(settings, "ARENA_POWER_FORMULA_VERSION", 1)),
    )


def arena_growth_priority_guests(
    guests: tuple[Guest, ...],
    objective: ArenaGrowthObjective | None,
    *,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
) -> tuple[Guest, ...]:
    """Return the strongest guests selected for an arena growth objective."""

    if objective is None or not guests:
        return guests
    below_power_floor = int(objective.selected_power_before) < int(objective.selected_power_lower_bound)
    if below_power_floor and int(objective.critical_guest_count) > 0:
        # 冲刺补位战力下限时，只聚焦真正上阵的核心名额（通常为 5 人），避免把宝贵轮次浪费在替补低稀有度门客上。
        target_count = min(len(guests), int(objective.critical_guest_count))
    else:
        target_count = min(
            len(guests),
            max(objective.critical_guest_count, objective.preferred_guest_count),
        )
    if target_count <= 0:
        return guests
    cap_rarity = str(objective.recruitment_rarity_cap or "").strip().lower()
    prioritize_high_rarity = bool(
        below_power_floor and cap_rarity in _RARITY_RANK and _RARITY_RANK[cap_rarity] > _RARITY_RANK["gray"]
    )
    return tuple(
        sorted(
            guests,
            key=lambda guest: (
                (-_RARITY_RANK.get(str(guest.rarity).strip().lower(), -1) if prioritize_high_rarity else 0),
                -guest_arena_power(
                    guest,
                    force=int(guest.force),
                    intellect=int(guest.intellect),
                    defense=int(guest.defense_stat),
                    agility=int(guest.agility),
                    skill_keys=(
                        None
                        if guest_skill_keys_by_guest is None
                        else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
                    ),
                ),
                int(guest.id),
            ),
        )[:target_count]
    )


def build_locked_snapshot_strength(
    *,
    manor: Manor,
    guests: tuple[Guest, ...],
    buildings: tuple[Building, ...],
    troop_total: int,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
) -> StrengthSummary:
    """Build strength from the locked in-memory rows without issuing queries."""

    return build_strength_summary_from_locked_values(
        manor=manor,
        guests=guests,
        core_building_level=max(
            (
                int(building.level or 0)
                for building in buildings
                if str(building.building_type.key) in CORE_BUILDING_KEYS
            ),
            default=0,
        ),
        troop_total=troop_total,
        guest_skill_keys_by_guest=guest_skill_keys_by_guest,
    )


def build_strength_summary_from_locked_values(
    *,
    manor: Manor,
    guests: tuple[Guest, ...],
    core_building_level: int,
    troop_total: int,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
) -> StrengthSummary:
    """Build the maintenance strength summary from an immutable read set."""

    return build_strength_summary(
        prestige=int(manor.prestige or 0),
        core_building_level=int(core_building_level),
        guest_count=len(guests),
        max_guest_level=max((int(guest.level or 0) for guest in guests), default=0),
        arena_lineup_power=sum(
            guest_arena_power(
                guest,
                force=int(guest.force or 0),
                intellect=int(guest.intellect or 0),
                defense=int(guest.defense_stat or 0),
                agility=int(guest.agility or 0),
                skill_keys=(
                    None
                    if guest_skill_keys_by_guest is None
                    else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
                ),
            )
            for guest in guests
        ),
        troop_total=troop_total,
    )


__all__ = [
    "arena_growth_priority_guests",
    "build_locked_snapshot_strength",
    "build_strength_summary_from_locked_values",
    "guest_arena_power",
    "guest_skill_keys_by_guest_id",
]
