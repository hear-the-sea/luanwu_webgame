from __future__ import annotations

from copy import deepcopy

import pytest

from gameplay.services.arena.virtual_lineups import (
    InvalidVirtualLineupSnapshot,
    LineupSelectionContext,
    evaluate_lineup_snapshots,
    normalize_virtual_lineup_snapshots,
    validate_full_health_virtual_lineup_snapshots,
)


def _snapshot(*, current_hp: int = 250, max_hp: int = 1_000) -> dict:
    return {
        "display_name": "virtual guest",
        "attack": 100,
        "defense": 100,
        "current_hp": current_hp,
        "max_hp": max_hp,
    }


def test_virtual_lineup_normalization_only_changes_output_health() -> None:
    source = [_snapshot()]
    before = deepcopy(source)

    normalized = normalize_virtual_lineup_snapshots(source)

    assert source == before
    assert normalized[0] is not source[0]
    assert normalized[0] | {"current_hp": 250} == {
        **source[0],
        "arena_power_snapshot_semantics": "legacy_missing_agility",
    }
    assert normalized[0]["current_hp"] == normalized[0]["max_hp"] == 1_000


@pytest.mark.parametrize("max_hp", (None, True, 0, -1, 1.5, "100"))
def test_virtual_lineup_normalization_rejects_invalid_max_hp(max_hp) -> None:
    with pytest.raises(
        InvalidVirtualLineupSnapshot,
        match="max_hp must be a positive integer",
    ):
        normalize_virtual_lineup_snapshots([_snapshot(max_hp=max_hp)])


def test_lineup_selection_normalizes_health_without_changing_power_or_input() -> None:
    snapshots = [_snapshot(current_hp=100), _snapshot(current_hp=200)]
    before = deepcopy(snapshots)

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(mode="tournament", event_id=1, profile_id=2),
        target_guest_count=1,
        target_team_power=300,
    )

    assert snapshots == before
    assert result.is_ready is True
    assert result.selected_power == 300
    assert result.snapshots[0]["current_hp"] == result.snapshots[0]["max_hp"]


def test_lineup_selection_can_use_more_guests_when_reference_power_needs_them() -> None:
    snapshots = [_snapshot(), _snapshot(), _snapshot()]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(
            mode="tournament",
            event_id=1,
            profile_id=2,
            max_lineup_size=10,
        ),
        target_guest_count=1,
        target_team_power=600,
    )

    assert result.is_ready is True
    assert len(result.snapshots) == 2
    assert result.selected_power == 600


def test_lineup_selection_varies_above_real_reference_until_arena_cap() -> None:
    snapshots = [_snapshot() for _ in range(10)]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(
            mode="tournament",
            event_id=3,
            profile_id=4,
            max_lineup_size=10,
        ),
        target_guest_count=3,
        target_team_power=1_200,
    )

    assert result.is_ready is True
    assert len(result.snapshots) == 4
    assert len(result.snapshots) <= 10
    assert result.selected_power == 1_200


def test_lineup_selection_prefers_persisted_virtual_roster_target() -> None:
    snapshots = [_snapshot() for _ in range(6)]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(
            mode="tournament",
            event_id=8,
            profile_id=9,
            max_lineup_size=10,
        ),
        target_guest_count=3,
        target_team_power=1_200,
        preferred_guest_count=4,
    )

    assert result.is_ready is True
    assert len(result.snapshots) == 4
    assert result.selected_power == 1_200


def test_lineup_selection_respects_arena_maximum_lineup_size() -> None:
    snapshots = [_snapshot(), _snapshot(), _snapshot()]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(
            mode="tournament",
            event_id=1,
            profile_id=2,
            max_lineup_size=1,
        ),
        target_guest_count=1,
        target_team_power=500,
    )

    assert result.is_ready is False
    assert len(result.snapshots) == 1
    assert result.selected_power == 300


def test_lineup_selection_returns_non_ready_partial_evidence_when_hard_count_is_missing() -> None:
    snapshots = [_snapshot(), _snapshot()]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(
            mode="tournament",
            event_id=11,
            profile_id=12,
            max_lineup_size=10,
        ),
        target_guest_count=3,
        target_team_power=600,
    )

    assert result.is_ready is False
    assert len(result.snapshots) == 2
    assert result.selected_power == 600


@pytest.mark.parametrize("current_hp", (True, 1.0, "1", 0, 2))
def test_locked_write_validation_rejects_noncanonical_health(current_hp) -> None:
    with pytest.raises(
        InvalidVirtualLineupSnapshot,
        match="must be normalized to full health",
    ):
        validate_full_health_virtual_lineup_snapshots([_snapshot(current_hp=current_hp, max_hp=1)])


def test_mode_specific_power_bounds_separate_tournament_and_coop() -> None:
    from gameplay.services.arena.virtual_lineups import lineup_power_bounds

    assert lineup_power_bounds("tournament") == (80, 110)
    assert lineup_power_bounds("coop") == (88, 118)
    assert lineup_power_bounds(None) == (80, 120)

    # 114% of 1000 is too strong for tournament (cap 110%) but ready for coop (cap 118%).
    strong_only = [{**_snapshot(), "power_override": 1_140}]
    tournament_strong = evaluate_lineup_snapshots(
        strong_only,
        context=LineupSelectionContext(mode="tournament", event_id=21, profile_id=5, max_lineup_size=1),
        target_guest_count=1,
        target_team_power=1_000,
    )
    coop_strong = evaluate_lineup_snapshots(
        strong_only,
        context=LineupSelectionContext(mode="coop", event_id=21, profile_id=5, max_lineup_size=1),
        target_guest_count=1,
        target_team_power=1_000,
    )
    assert tournament_strong.is_ready is False
    assert coop_strong.is_ready is True

    # 84% of 1000 is ready for tournament (floor 80%) but too weak for coop (floor 88%).
    weak_only = [{**_snapshot(), "power_override": 840}]
    tournament_weak = evaluate_lineup_snapshots(
        weak_only,
        context=LineupSelectionContext(mode="tournament", event_id=22, profile_id=6, max_lineup_size=1),
        target_guest_count=1,
        target_team_power=1_000,
    )
    coop_weak = evaluate_lineup_snapshots(
        weak_only,
        context=LineupSelectionContext(mode="coop", event_id=22, profile_id=6, max_lineup_size=1),
        target_guest_count=1,
        target_team_power=1_000,
    )
    assert tournament_weak.is_ready is True
    assert coop_weak.is_ready is False


def test_tournament_selection_prefers_fair_sweet_spot_over_upper_edge() -> None:
    snapshots = [
        {**_snapshot(), "display_name": "fair", "power_override": 920},
        {**_snapshot(), "display_name": "edge", "power_override": 1_060},
    ]
    for event_id in range(1, 20):
        result = evaluate_lineup_snapshots(
            snapshots,
            context=LineupSelectionContext(mode="tournament", event_id=event_id, profile_id=7, max_lineup_size=1),
            target_guest_count=1,
            target_team_power=1_000,
        )
        assert result.is_ready is True
        assert result.selected_power == 920


def test_coop_selection_prefers_strong_teammate_sweet_spot_over_floor() -> None:
    snapshots = [
        {**_snapshot(), "display_name": "floor", "power_override": 890},
        {**_snapshot(), "display_name": "reliable", "power_override": 1_050},
    ]
    for event_id in range(1, 20):
        result = evaluate_lineup_snapshots(
            snapshots,
            context=LineupSelectionContext(mode="coop", event_id=event_id, profile_id=8, max_lineup_size=1),
            target_guest_count=1,
            target_team_power=1_000,
        )
        assert result.is_ready is True
        assert result.selected_power == 1_050


def test_hybrid_search_deterministically_finds_valid_lineup_on_large_roster() -> None:
    # C(14, 4) = 1001 >> 64 random budget; only the top-4 strongest guests reach 4000.
    snapshots = [{**_snapshot(), "display_name": f"core-{index}", "power_override": 1_000} for index in range(4)] + [
        {**_snapshot(), "display_name": f"bench-{index}", "power_override": 100} for index in range(10)
    ]

    result = evaluate_lineup_snapshots(
        snapshots,
        context=LineupSelectionContext(mode="tournament", event_id=99, profile_id=42, max_lineup_size=4),
        target_guest_count=4,
        target_team_power=4_000,
    )

    assert result.is_ready is True
    assert len(result.snapshots) == 4
    assert result.selected_power == 4_000


def test_median_entry_uses_lower_median_for_even_player_counts() -> None:
    from types import SimpleNamespace

    from gameplay.services.arena.virtual_reserve_references import median_entry

    def _entry(entry_id: int, power: int):
        return SimpleNamespace(
            id=entry_id,
            entry_guests=SimpleNamespace(all=lambda: [SimpleNamespace(snapshot={"power_override": power}, guest=None)]),
        )

    low_entry = _entry(1, 30_000)
    whale_entry = _entry(2, 220_000)
    mid_entry = _entry(3, 80_000)

    # Even count (2): picks lower-median (30_000) rather than whale outlier (220_000).
    assert median_entry([whale_entry, low_entry]) is low_entry
    # Odd count (3): unchanged true median (80_000).
    assert median_entry([whale_entry, low_entry, mid_entry]) is mid_entry
