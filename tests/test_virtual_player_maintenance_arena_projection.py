from __future__ import annotations

from gameplay.services.virtual_player_core.contracts import ArenaGrowthObjective
from gameplay.services.virtual_player_core.maintenance_arena_projection import project_arena_candidate_selected_power


def _objective(*, critical_guest_count: int = 2) -> ArenaGrowthObjective:
    return ArenaGrowthObjective(
        critical_guest_count=critical_guest_count,
        preferred_guest_count=critical_guest_count,
        selected_power_lower_bound=80,
        selected_power_upper_bound=120,
        selected_power_before=90,
        target_team_power=100,
        lineup_mode="tournament",
        lineup_event_id=7,
        lineup_max_size=5,
        minimum_guest_level=1,
        recruitment_rarity_cap="gray",
        max_guest_level_step=6,
    )


def test_projection_preserves_the_over_cap_power_when_every_legal_lineup_is_too_strong() -> None:
    projection = project_arena_candidate_selected_power(
        objective=_objective(),
        profile_id=11,
        eligible_guest_powers_before=((1, 40), (2, 50)),
        existing_guest_power_after=(2, 90),
    )

    assert projection.selected_power_before == 90
    assert projection.projected_selected_power == 130
    assert projection.has_legal_lineup_after is True


def test_projection_reselects_the_lineup_after_recruitment() -> None:
    projection = project_arena_candidate_selected_power(
        objective=_objective(),
        profile_id=11,
        eligible_guest_powers_before=((1, 40),),
        added_guest_powers=(90,),
        added_guest_id_start=2,
    )

    assert projection.has_legal_lineup_after is True
    assert projection.projected_selected_power == 130


def test_projection_does_not_apply_the_event_cap_before_a_legal_size_exists() -> None:
    projection = project_arena_candidate_selected_power(
        objective=_objective(critical_guest_count=3),
        profile_id=11,
        eligible_guest_powers_before=((1, 90),),
        added_guest_powers=(90,),
        added_guest_id_start=2,
    )

    assert projection.projected_selected_power == 180
    assert projection.has_legal_lineup_after is False


def test_projection_adds_a_cured_injured_guest_to_eligibility() -> None:
    projection = project_arena_candidate_selected_power(
        objective=_objective(),
        profile_id=11,
        eligible_guest_powers_before=((1, 40),),
        newly_eligible_guest_power=(2, 90),
    )

    assert projection.has_legal_lineup_after is True
    assert projection.projected_selected_power == 130


def test_projection_boundary_fast_paths_match_selector_and_cache_straddling(monkeypatch) -> None:
    import gameplay.services.virtual_player_core.maintenance_arena_projection as proj_mod
    from gameplay.services.arena.virtual_lineups import LineupSelectionContext, evaluate_lineup_snapshots

    objective = ArenaGrowthObjective(
        critical_guest_count=3,
        preferred_guest_count=4,
        selected_power_lower_bound=800,
        selected_power_upper_bound=1100,
        selected_power_before=300,
        target_team_power=1000,
        lineup_mode="tournament",
        lineup_event_id=9,
        lineup_max_size=5,
        minimum_guest_level=1,
        recruitment_rarity_cap="purple",
        max_guest_level_step=10,
    )
    below_rows = ((1, 50), (2, 120), (3, 90), (4, 150), (5, 80), (6, 200), (7, 40))
    above_rows = ((1, 450), (2, 520), (3, 410), (4, 600), (5, 480))
    straddle_rows = ((1, 180), (2, 220), (3, 210), (4, 240), (5, 190), (6, 260))

    def _direct_selected_power(rows: tuple[tuple[int, int], ...]) -> int:
        snapshots = tuple(proj_mod._power_snapshot(guest_id=gid, power=pwr) for gid, pwr in rows)
        ev = evaluate_lineup_snapshots(
            snapshots,
            context=LineupSelectionContext(mode="tournament", event_id=9, profile_id=17, max_lineup_size=5),
            target_guest_count=3,
            target_team_power=1000,
            preferred_guest_count=4,
        )
        if ev.snapshots:
            return int(ev.selected_power)
        return sum(sorted(pwr for _gid, pwr in rows)[:3])

    expected_below = _direct_selected_power(below_rows)
    expected_below_after = _direct_selected_power(((1, 50), (2, 120), (3, 90), (4, 150), (5, 80), (6, 210), (7, 40)))
    expected_above = _direct_selected_power(above_rows)
    expected_straddle = _direct_selected_power(straddle_rows)

    calls = 0

    def _counting_eval(*args, **kwargs):
        nonlocal calls
        calls += 1
        return evaluate_lineup_snapshots(*args, **kwargs)

    monkeypatch.setattr(proj_mod, "evaluate_lineup_snapshots", _counting_eval)

    # 1. Below-window fast-path matches exact selector without invoking random sampling.
    below_proj = project_arena_candidate_selected_power(
        objective=objective,
        profile_id=17,
        eligible_guest_powers_before=below_rows,
        existing_guest_power_after=(6, 210),
    )
    assert below_proj.selected_power_before == expected_below == 640
    assert below_proj.projected_selected_power == expected_below_after == 650
    assert below_proj.has_legal_lineup_after is True
    assert calls == 0

    # 2. Above-window fast-path matches minimum legal fallback without invoking selector.
    above_proj = project_arena_candidate_selected_power(
        objective=objective,
        profile_id=17,
        eligible_guest_powers_before=above_rows,
        existing_guest_power_after=(4, 650),
    )
    assert above_proj.selected_power_before == expected_above == 1340
    assert above_proj.projected_selected_power == 1340
    assert above_proj.has_legal_lineup_after is True
    assert calls == 0

    # 3. Straddling-window delegates to exact selector and reuses per-plan cache.
    cache: dict[tuple[tuple[int, int], ...], tuple[int, bool]] = {}
    first = project_arena_candidate_selected_power(
        objective=objective,
        profile_id=17,
        eligible_guest_powers_before=straddle_rows,
        existing_guest_power_after=(1, 185),
        selected_power_cache=cache,
    )
    second = project_arena_candidate_selected_power(
        objective=objective,
        profile_id=17,
        eligible_guest_powers_before=straddle_rows,
        existing_guest_power_after=(1, 185),
        selected_power_cache=cache,
    )
    assert first.selected_power_before == expected_straddle
    assert second == first
    assert calls == 2
