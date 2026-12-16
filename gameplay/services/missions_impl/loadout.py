from __future__ import annotations

from typing import Dict


def normalize_mission_loadout(raw: Dict[str, int] | None) -> Dict[str, int]:
    from battle.troops import load_troop_templates

    from ...utils.resource_calculator import normalize_mission_loadout as normalize_loadout_util

    templates = load_troop_templates()
    if not templates:
        raise AssertionError("mission troop templates must not be empty")

    return normalize_loadout_util(raw, templates)


def travel_time_seconds(
    base_time: int,
    guests,
    troop_loadout: Dict[str, int],
    *,
    march_speed_bonus: float = 0.0,
    march_time_multiplier: float = 1.0,
) -> int:
    from battle.troops import load_troop_templates

    from ...utils.resource_calculator import calculate_travel_time

    templates = load_troop_templates()
    if not templates and troop_loadout:
        raise AssertionError("mission troop templates must not be empty")
    # calculate_travel_time 内部已完成全局倍速换算，直接返回避免重复缩减。
    return calculate_travel_time(
        base_time,
        guests,
        troop_loadout,
        templates,
        march_speed_bonus=march_speed_bonus,
        march_time_multiplier=march_time_multiplier,
    )
