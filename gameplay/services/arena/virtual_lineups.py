from __future__ import annotations

import random
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from itertools import combinations
from math import comb

from core.config import GUEST
from core.game_data.equipment_value import combat_power_points
from guests.guest_combat_stats import snapshot_effective_combat_stats, snapshot_effective_max_hp

MIN_LINEUP_POWER_PERCENT = 80
MAX_LINEUP_POWER_PERCENT = 120
TOURNAMENT_MIN_LINEUP_POWER_PERCENT = 80
TOURNAMENT_MAX_LINEUP_POWER_PERCENT = 110
TOURNAMENT_PREFERRED_MIN_POWER_PERCENT = 82
TOURNAMENT_PREFERRED_MAX_POWER_PERCENT = 100
COOP_MIN_LINEUP_POWER_PERCENT = 88
COOP_MAX_LINEUP_POWER_PERCENT = 118
COOP_PREFERRED_MIN_POWER_PERCENT = 95
COOP_PREFERRED_MAX_POWER_PERCENT = 115
MAX_RANDOM_LINEUP_COMBINATIONS = 64


def lineup_power_bounds(mode: str | None = None) -> tuple[int, int]:
    """Return the canonical (min%, max%) lineup power band for an arena mode."""

    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode == "tournament":
        return (TOURNAMENT_MIN_LINEUP_POWER_PERCENT, TOURNAMENT_MAX_LINEUP_POWER_PERCENT)
    if normalized_mode == "coop":
        return (COOP_MIN_LINEUP_POWER_PERCENT, COOP_MAX_LINEUP_POWER_PERCENT)
    return (MIN_LINEUP_POWER_PERCENT, MAX_LINEUP_POWER_PERCENT)


def lineup_power_window(
    target_team_power: int,
    *,
    mode: str | None = None,
    min_power_percent: int | None = None,
    max_power_percent: int | None = None,
) -> tuple[int, int]:
    """Return inclusive (lower, upper) power bounds for ``target_team_power``."""

    default_min, default_max = lineup_power_bounds(mode)
    resolved_min = default_min if min_power_percent is None else max(1, int(min_power_percent))
    resolved_max = default_max if max_power_percent is None else max(resolved_min, int(max_power_percent))
    lower = (int(target_team_power) * resolved_min + 99) // 100
    upper = (int(target_team_power) * resolved_max) // 100
    return lower, upper


@dataclass(frozen=True)
class ArenaReferenceTarget:
    guest_count: int
    team_power: int
    prestige_band: str


@dataclass(frozen=True)
class BotLineupEvaluation:
    snapshots: tuple[dict, ...]
    selected_power: int
    is_ready: bool


@dataclass(frozen=True)
class LineupSelectionContext:
    mode: str
    event_id: int
    profile_id: int
    max_lineup_size: int | None = None

    def random(self) -> random.Random:
        return random.Random(f"{self.mode}:{self.event_id}:{self.profile_id}")


class InvalidVirtualLineupSnapshot(ValueError):
    pass


def normalize_virtual_lineup_snapshots(
    snapshots: Sequence[dict],
) -> tuple[dict, ...]:
    """Return full-health virtual Entry snapshots without mutating the inputs."""

    normalized: list[dict] = []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            raise InvalidVirtualLineupSnapshot("virtual lineup snapshots must be dictionaries")
        max_hp = snapshot.get("max_hp")
        if isinstance(max_hp, bool) or not isinstance(max_hp, int) or max_hp < 1:
            raise InvalidVirtualLineupSnapshot("virtual lineup snapshot max_hp must be a positive integer")
        copied = deepcopy(snapshot)
        if "agility" not in copied:
            copied["arena_power_snapshot_semantics"] = "legacy_missing_agility"
        copied["current_hp"] = max_hp
        normalized.append(copied)
    return tuple(normalized)


def validate_full_health_virtual_lineup_snapshots(
    snapshots: Sequence[dict],
) -> None:
    for snapshot in snapshots:
        normalized = normalize_virtual_lineup_snapshots((snapshot,))[0]
        current_hp = snapshot.get("current_hp")
        if isinstance(current_hp, bool) or not isinstance(current_hp, int) or current_hp != normalized["current_hp"]:
            raise InvalidVirtualLineupSnapshot("virtual lineup snapshot must be normalized to full health")


def snapshot_power(snapshot: dict, *, formula_version: int = 1, hp: int | None = None) -> int:
    override = snapshot.get("power_override")
    if isinstance(override, int) and not isinstance(override, bool):
        return max(0, override)
    if int(formula_version) == 2:
        return _snapshot_power_v2(snapshot, hp=hp)
    attack, defense, agility = snapshot_effective_combat_stats(snapshot)
    effective_max_hp = snapshot_effective_max_hp(snapshot)
    normalized_agility = max(0, int(agility))
    agility_power = int(normalized_agility * GUEST.AGILITY_TO_ARENA_POWER_WEIGHT)
    return int(attack) + int(defense) + effective_max_hp // 10 + max(0, agility_power)


def _snapshot_power_v2(snapshot: dict, *, hp: int | None = None) -> int:
    """Canonical power: attribute attack, flat attack, defense, HP, agility, luck.

    ``max_hp`` already contains ``defense_stat * DEFENSE_TO_HP_MULTIPLIER``;
    :func:`combat_power_points` subtracts that component and adds defense
    mitigation through the canonical weight so defense is not counted twice.
    Latent troop_capacity is intentionally excluded; it is represented by
    ``troop_total`` in the composite strength score.  Pass ``hp`` when the
    caller needs current (possibly wounded) strength instead of full health.
    """

    attack, defense, agility = snapshot_effective_combat_stats(snapshot)
    normalized_attack = max(0, int(attack))
    normalized_defense = max(0, int(defense))
    max_hp = snapshot_effective_max_hp(snapshot)
    defense_stat = int(snapshot.get("defense_stat") or normalized_defense)
    archetype = str(snapshot.get("archetype") or "")
    level = int(snapshot.get("level") or 1)
    attribute_attack = snapshot.get("attack_attribute_component")
    if not isinstance(attribute_attack, int) or isinstance(attribute_attack, bool):
        force = max(0, int(snapshot.get("force") or 0))
        intellect = max(0, int(snapshot.get("intellect") or 0))
        attribute_attack = int(
            force * (0.7 if archetype == "military" else 0.5) + intellect * (0.3 if archetype == "military" else 0.5)
        )
    raw_skill_keys = snapshot.get("skill_keys")
    skill_keys = raw_skill_keys if isinstance(raw_skill_keys, (list, tuple)) else None
    return combat_power_points(
        attack=normalized_attack,
        defense=normalized_defense,
        defense_stat=max(0, defense_stat),
        force=max(0, int(snapshot.get("force") or 0)),
        intellect=max(0, int(snapshot.get("intellect") or 0)),
        level=level,
        archetype=archetype,
        max_hp=max_hp,
        hp=hp,
        attack_attribute_component=attribute_attack,
        agility=max(0, int(agility)),
        luck=max(0, int(snapshot.get("luck") or 0)),
        skill_keys=skill_keys,
    )


def lineup_power(snapshots: Sequence[dict], *, formula_version: int = 1) -> int:
    return sum(snapshot_power(snapshot, formula_version=formula_version) for snapshot in snapshots)


def compare_power_formulas(snapshots: Sequence[dict]) -> dict[str, int]:
    """Return both formula versions for shadow/calibration reports."""

    return {
        "v1": lineup_power(snapshots, formula_version=1),
        "v2": lineup_power(snapshots, formula_version=2),
    }


def _deterministic_seed_lineup_indexes(
    *,
    guest_powers: Sequence[int],
    lineup_size: int,
    combination_budget: int,
) -> list[tuple[int, ...]]:
    """Seed power-ordered sliding and balanced windows before random sampling."""

    guest_count = len(guest_powers)
    if guest_count < lineup_size or lineup_size <= 0 or combination_budget <= 0:
        return []
    ordered_by_power = sorted(range(guest_count), key=lambda idx: (-int(guest_powers[idx]), idx))
    seeds: list[tuple[int, ...]] = []
    seen: set[tuple[int, ...]] = set()

    def _add(raw_indexes: Sequence[int]) -> None:
        candidate = tuple(sorted(raw_indexes))
        if candidate not in seen and len(seeds) < combination_budget:
            seen.add(candidate)
            seeds.append(candidate)

    # Sweep contiguous windows across power-sorted guests (strongest -> mid -> weakest).
    window_count = guest_count - lineup_size + 1
    for start in range(window_count):
        _add(ordered_by_power[start : start + lineup_size])

    # Add alternating strong+weak mixes to cover mid-range targets with high dispersion.
    if len(seeds) < combination_budget and guest_count > lineup_size:
        balanced: list[int] = []
        left = 0
        right = guest_count - 1
        take_left = True
        while len(balanced) < lineup_size and left <= right:
            if take_left:
                balanced.append(ordered_by_power[left])
                left += 1
            else:
                balanced.append(ordered_by_power[right])
                right -= 1
            take_left = not take_left
        if len(balanced) == lineup_size:
            _add(balanced)
    return seeds


def _random_lineup_indexes(
    *,
    guest_count: int,
    lineup_size: int,
    rng: random.Random,
    max_combinations: int = MAX_RANDOM_LINEUP_COMBINATIONS,
    guest_powers: Sequence[int] | None = None,
) -> list[tuple[int, ...]]:
    total_combinations = comb(guest_count, lineup_size)
    combination_budget = max(1, int(max_combinations))
    indexes: list[tuple[int, ...]]
    if total_combinations <= combination_budget:
        indexes = list(combinations(range(guest_count), lineup_size))
        rng.shuffle(indexes)
        return indexes

    indexes = []
    seen: set[tuple[int, ...]] = set()
    if guest_powers is not None and len(guest_powers) == guest_count:
        for candidate in _deterministic_seed_lineup_indexes(
            guest_powers=guest_powers,
            lineup_size=lineup_size,
            combination_budget=combination_budget,
        ):
            if candidate not in seen:
                seen.add(candidate)
                indexes.append(candidate)
    max_attempts = combination_budget * 8
    for _attempt in range(max_attempts):
        if len(indexes) >= combination_budget:
            break
        candidate = tuple(sorted(rng.sample(range(guest_count), lineup_size)))
        if candidate in seen:
            continue
        seen.add(candidate)
        indexes.append(candidate)
    return indexes


def evaluate_lineup_snapshots(
    snapshots: Sequence[dict],
    *,
    context: LineupSelectionContext,
    target_guest_count: int,
    target_team_power: int,
    preferred_guest_count: int | None = None,
    power_formula_version: int = 1,
    min_power_percent: int | None = None,
    max_power_percent: int | None = None,
) -> BotLineupEvaluation:
    """Choose a deterministic, legal-size lineup, then normalize health.

    ``target_guest_count`` is the hard minimum inherited from the real-player
    reference. When the arena allows more guests, larger sizes are tried first;
    a smaller partial lineup is returned only as growth evidence and can never
    be ready.
    """
    if target_guest_count <= 0 or target_team_power <= 0 or not snapshots:
        return BotLineupEvaluation((), 0, False)

    default_min_percent, default_max_percent = lineup_power_bounds(context.mode)
    resolved_min_percent = default_min_percent if min_power_percent is None else max(1, int(min_power_percent))
    resolved_max_percent = (
        default_max_percent if max_power_percent is None else max(resolved_min_percent, int(max_power_percent))
    )
    normalized_mode = str(context.mode or "").strip().lower()
    preferred_band: tuple[int, int] | None = None
    if min_power_percent is None and max_power_percent is None:
        if normalized_mode == "tournament":
            preferred_band = (TOURNAMENT_PREFERRED_MIN_POWER_PERCENT, TOURNAMENT_PREFERRED_MAX_POWER_PERCENT)
        elif normalized_mode == "coop":
            preferred_band = (COOP_PREFERRED_MIN_POWER_PERCENT, COOP_PREFERRED_MAX_POWER_PERCENT)

    maximum_lineup_size = len(snapshots)
    if context.max_lineup_size is not None:
        maximum_lineup_size = min(maximum_lineup_size, max(0, int(context.max_lineup_size)))
    if maximum_lineup_size <= 0:
        return BotLineupEvaluation((), 0, False)

    required_size = max(1, int(target_guest_count))
    reference_size = min(required_size, maximum_lineup_size)
    has_required_guest_count = maximum_lineup_size >= required_size
    preferred_size = reference_size
    if preferred_guest_count is not None:
        preferred_size = min(
            maximum_lineup_size,
            max(reference_size, int(preferred_guest_count)),
        )
    lineup_sizes = list(range(reference_size, maximum_lineup_size + 1))
    rng = context.random()
    if len(lineup_sizes) > 1:
        lineup_sizes.remove(reference_size)
        if preferred_size != reference_size:
            lineup_sizes.remove(preferred_size)
        # Prefer roster sizes close to preferred_size instead of arbitrary zerg sizes.
        lineup_sizes.sort(key=lambda size: (abs(size - preferred_size), rng.random()))
        if preferred_size != reference_size:
            lineup_sizes.insert(0, preferred_size)
        lineup_sizes.append(reference_size)

    guest_powers = [snapshot_power(snapshot, formula_version=power_formula_version) for snapshot in snapshots]
    best_below: tuple[tuple[int, ...], int] | None = None
    reference_size_index = len(lineup_sizes) - 1
    remaining_variable_budget = MAX_RANDOM_LINEUP_COMBINATIONS
    for size_index, lineup_size in enumerate(lineup_sizes):
        rows: list[tuple[tuple[int, ...], int]] = []
        if size_index == reference_size_index:
            # Preserve the old fallback coverage for the real-player reference size.
            size_budget = MAX_RANDOM_LINEUP_COMBINATIONS
        else:
            remaining_size_count = reference_size_index - size_index
            size_budget = max(1, remaining_variable_budget // remaining_size_count)
        sampled_indexes = _random_lineup_indexes(
            guest_count=len(snapshots),
            lineup_size=lineup_size,
            rng=rng,
            max_combinations=size_budget,
            guest_powers=guest_powers,
        )
        if size_index != reference_size_index:
            remaining_variable_budget = max(0, remaining_variable_budget - len(sampled_indexes))
        for indexes in sampled_indexes:
            rows.append((indexes, sum(guest_powers[index] for index in indexes)))

        ready = [
            row
            for row in rows
            if target_team_power * resolved_min_percent <= row[1] * 100 <= target_team_power * resolved_max_percent
        ]
        if ready:
            pool = ready
            if preferred_band is not None:
                preferred_min_pct, preferred_max_pct = preferred_band
                preferred_ready = [
                    row
                    for row in ready
                    if target_team_power * preferred_min_pct <= row[1] * 100 <= target_team_power * preferred_max_pct
                ]
                if preferred_ready:
                    pool = preferred_ready
            selected_indexes, power = rng.choice(pool)
            lineup = tuple(deepcopy(snapshots[index]) for index in selected_indexes)
            return BotLineupEvaluation(
                normalize_virtual_lineup_snapshots(lineup),
                power,
                has_required_guest_count,
            )

        below = [row for row in rows if row[1] * 100 < target_team_power * resolved_min_percent]
        if below:
            candidate = max(below, key=lambda row: row[1])
            if best_below is None or candidate[1] > best_below[1]:
                best_below = candidate

    if best_below is None:
        return BotLineupEvaluation((), 0, False)
    selected_indexes, power = best_below
    lineup = tuple(deepcopy(snapshots[index]) for index in selected_indexes)
    return BotLineupEvaluation(
        normalize_virtual_lineup_snapshots(lineup),
        power,
        False,
    )


__all__ = [
    "ArenaReferenceTarget",
    "BotLineupEvaluation",
    "COOP_MAX_LINEUP_POWER_PERCENT",
    "COOP_MIN_LINEUP_POWER_PERCENT",
    "InvalidVirtualLineupSnapshot",
    "LineupSelectionContext",
    "MAX_LINEUP_POWER_PERCENT",
    "MIN_LINEUP_POWER_PERCENT",
    "TOURNAMENT_MAX_LINEUP_POWER_PERCENT",
    "TOURNAMENT_MIN_LINEUP_POWER_PERCENT",
    "compare_power_formulas",
    "evaluate_lineup_snapshots",
    "lineup_power",
    "lineup_power_bounds",
    "lineup_power_window",
    "normalize_virtual_lineup_snapshots",
    "snapshot_power",
    "validate_full_health_virtual_lineup_snapshots",
]
