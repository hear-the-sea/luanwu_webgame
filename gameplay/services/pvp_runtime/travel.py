"""Shared travel-time rules for personal and guild PVP marches."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from core.utils.time_scale import scale_duration
from gameplay.utils.travel import AGILITY_TRAVEL_BASELINE as AGILITY_BASELINE
from gameplay.utils.travel import AGILITY_TRAVEL_DIVISOR as AGILITY_FACTOR_DIVISOR
from gameplay.utils.travel import AGILITY_TRAVEL_FACTOR_MAX as AGILITY_FACTOR_MAX
from gameplay.utils.travel import AGILITY_TRAVEL_FACTOR_MIN as AGILITY_FACTOR_MIN
from gameplay.utils.travel import calculate_agility_travel_factor as calculate_agility_factor
from gameplay.utils.travel import calculate_average_agility

TROOPS_PER_SIZE_POINT = 200.0
SIZE_FACTOR_BONUS = 0.50
SIZE_FACTOR_SATURATION = 20.0
_MINUTE_ROUNDING_EPSILON = 1e-9

__all__ = [
    "AGILITY_BASELINE",
    "AGILITY_FACTOR_DIVISOR",
    "AGILITY_FACTOR_MAX",
    "AGILITY_FACTOR_MIN",
    "PvpTravelEstimate",
    "SIZE_FACTOR_BONUS",
    "SIZE_FACTOR_SATURATION",
    "TROOPS_PER_SIZE_POINT",
    "calculate_agility_factor",
    "calculate_pvp_travel_time",
    "calculate_size_factor",
    "round_game_seconds_up_to_minute",
]


@dataclass(frozen=True)
class PvpTravelEstimate:
    """Calculated PVP travel time and the factors used to produce it."""

    average_agility: float
    agility_factor: float
    guest_count: int
    troop_count: int
    size_score: float
    size_factor: float
    route_seconds: float
    external_factor: float
    game_seconds: int
    scaled_seconds: int


def calculate_size_factor(*, guest_count: int, troop_count: int) -> tuple[float, float]:
    """Return the continuous force-size score and its travel-time modifier."""
    size_score = max(0, int(guest_count) - 1) + max(0, int(troop_count)) / TROOPS_PER_SIZE_POINT
    size_factor = 1.0 + SIZE_FACTOR_BONUS * size_score / (size_score + SIZE_FACTOR_SATURATION)
    return size_score, size_factor


def round_game_seconds_up_to_minute(seconds: float) -> int:
    """Round positive game time upward to a complete game minute."""
    resolved = float(seconds)
    if not math.isfinite(resolved) or resolved <= 0:
        return 0
    return max(1, int(math.ceil((resolved - _MINUTE_ROUNDING_EPSILON) / 60.0))) * 60


def _average_agility(guests: list[Any]) -> float:
    return calculate_average_agility(guests)


def _troop_total(troop_loadout: Mapping[str, Any] | None) -> int:
    total = 0
    for raw_count in (troop_loadout or {}).values():
        if raw_count is None or isinstance(raw_count, bool):
            continue
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            continue
        total += max(0, count)
    return total


def calculate_pvp_travel_time(
    *,
    route_seconds: float,
    guests: Iterable[Any] | None,
    troop_loadout: Mapping[str, Any] | None,
    external_factor: float = 1.0,
) -> PvpTravelEstimate:
    """Calculate a one-way PVP march, rounding game time before time scaling."""
    guest_list = list(guests or ())
    guest_count = len(guest_list)
    troop_count = _troop_total(troop_loadout)
    average_agility = _average_agility(guest_list)
    agility_factor = calculate_agility_factor(average_agility)
    size_score, size_factor = calculate_size_factor(guest_count=guest_count, troop_count=troop_count)
    resolved_route_seconds = max(0.0, float(route_seconds))
    resolved_external_factor = max(0.0, float(external_factor))
    raw_game_seconds = resolved_route_seconds * agility_factor * size_factor * resolved_external_factor
    game_seconds = round_game_seconds_up_to_minute(raw_game_seconds)

    return PvpTravelEstimate(
        average_agility=average_agility,
        agility_factor=agility_factor,
        guest_count=guest_count,
        troop_count=troop_count,
        size_score=size_score,
        size_factor=size_factor,
        route_seconds=resolved_route_seconds,
        external_factor=resolved_external_factor,
        game_seconds=game_seconds,
        scaled_seconds=scale_duration(game_seconds, minimum=1),
    )
