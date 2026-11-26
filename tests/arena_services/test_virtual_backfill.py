from __future__ import annotations

import logging
from datetime import timedelta
from itertools import count

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from gameplay.models import (
    ArenaCoopEntry,
    ArenaCoopEntryGuest,
    ArenaCoopEvent,
    ArenaEntry,
    ArenaEntryGuest,
    ArenaTournament,
    ArenaVirtualDemand,
    BotProfile,
    BotRuntimeRoutingState,
)
from gameplay.services.arena.virtual_backfill import backfill_coop_event_locked as persist_coop_backfill_locked
from gameplay.services.arena.virtual_backfill import backfill_tournament_locked as persist_tournament_backfill_locked
from gameplay.services.arena.virtual_lineups import InvalidVirtualLineupSnapshot
from gameplay.services.arena.virtual_reserve_fill import prepare_coop_backfill_locked as backfill_coop_event_locked
from gameplay.services.arena.virtual_reserve_fill import (
    prepare_tournament_backfill_locked as backfill_tournament_locked,
)
from gameplay.services.arena.virtual_reserve_fill import (
    start_due_virtual_backfill_coop_events,
    start_due_virtual_backfill_tournaments,
)
from gameplay.services.arena.virtual_reserve_pool import evaluate_bot_lineup
from gameplay.services.manor.core import ensure_manor
from guests.guest_rules import compute_guest_level_hp_bonus
from guests.models import Guest, GuestStatus
from tests.arena_services.support import User, create_guest, create_guest_template

_BOT_GUEST_COUNTER = count(1)


@pytest.fixture(autouse=True)
def _active_policy2_routing():
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={
            "bootstrap_mode": BotRuntimeRoutingState.BootstrapMode.V2_ACTIVE,
            "maintenance_mode": BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE,
            "calibration_routes": [],
            "policy_rollout_target_version": 2,
            "policy_rollout_enabled": False,
            "policy_rollout_percent": 0,
        },
    )


def _create_manor(username: str):
    return ensure_manor(User.objects.create_user(username=username, password="pass123"))


def _create_bot_profile(
    username: str,
    *,
    state: str = BotProfile.State.ACTIVE,
    guest_stats: list[tuple[int, int, int]] | None = None,
    guest_agility: int = 100,
):
    """Create an Arena-eligible policy-2 fixture after the V1 cutover."""
    manor = _create_manor(username)
    now = timezone.now()
    profile = BotProfile.objects.create(
        manor=manor,
        engine_version=2,
        rng_version=1,
        plan_schema_version=1,
        policy_version=2,
        policy_checksum="a" * 64,
        state=state,
        prestige_band="newbie",
        target_prestige_band="newbie",
        current_prestige_band="newbie",
        growth_seed=manor.id,
        next_growth_at=now,
        abandon_at=now,
        retire_at=now,
        last_strength_increase_at=now,
        v2_enrolled_at=now,
    )
    for index, (force, intellect, defense) in enumerate([(100, 100, 70)] if guest_stats is None else guest_stats):
        template = create_guest_template(f"arena_bot_{next(_BOT_GUEST_COUNTER)}")
        Guest.objects.create(
            manor=manor,
            template=template,
            custom_name=f"{username}-门客-{index}",
            level=30,
            # 这组补位用例对照固定战力的历史快照，保持合成阵容原有生命预算。
            hp_bonus=-compute_guest_level_hp_bonus(30, archetype=template.archetype),
            force=force,
            intellect=intellect,
            defense_stat=defense,
            agility=guest_agility,
        )
    return profile


def _snapshot_power(snapshots: list[dict]) -> int:
    return sum(
        int(snapshot.get("attack") or 0)
        + int(snapshot.get("defense") or 0)
        + int(snapshot.get("max_hp") or 0) // 10
        + int(snapshot.get("agility") or 0)
        for snapshot in snapshots
    )


def _add_real_arena_entry(
    tournament: ArenaTournament,
    username: str,
    *,
    attack: int,
    defense: int,
    max_hp: int,
    agility: int = 100,
):
    entry = ArenaEntry.objects.create(tournament=tournament, manor=_create_manor(username))
    ArenaEntryGuest.objects.create(
        entry=entry,
        snapshot={
            "display_name": f"{username}-门客",
            "attack": attack,
            "defense": defense,
            "max_hp": max_hp,
            "agility": agility,
            "current_hp": max_hp,
        },
    )
    return entry


def _add_real_coop_entry(event: ArenaCoopEvent, username: str, *, status: str = ArenaCoopEntry.Status.REGISTERED):
    entry = ArenaCoopEntry.objects.create(event=event, manor=_create_manor(username), status=status)
    ArenaCoopEntryGuest.objects.create(
        entry=entry,
        slot_index=0,
        snapshot={
            "display_name": f"{username}-门客",
            "attack": 200,
            "defense": 200,
            "max_hp": 2000,
            "agility": 100,
        },
    )
    return entry


@pytest.mark.django_db(transaction=True)
def test_migration_0126_backfills_existing_arena_entry_sources_to_player():
    migrate_from = [("gameplay", "0125_worldchatsendattempt_publish_claim")]
    migrate_to = [("gameplay", "0126_virtual_arena_backfill")]
    executor = MigrationExecutor(connection)
    latest_targets = executor.loader.graph.leaf_nodes()

    try:
        executor.migrate(migrate_from)
        old_apps = executor.loader.project_state(migrate_from).apps
        User = old_apps.get_model("accounts", "User")
        Manor = old_apps.get_model("gameplay", "Manor")
        ArenaTournament = old_apps.get_model("gameplay", "ArenaTournament")
        ArenaEntry = old_apps.get_model("gameplay", "ArenaEntry")
        ArenaCoopEvent = old_apps.get_model("gameplay", "ArenaCoopEvent")
        ArenaCoopEntry = old_apps.get_model("gameplay", "ArenaCoopEntry")

        user = User.objects.create(
            username="arena_virtual_backfill",
            email="arena-virtual-backfill@test.local",
            password="unused",
        )
        manor = Manor.objects.create(user_id=user.pk)
        tournament = ArenaTournament.objects.create(status="running")
        arena_entry = ArenaEntry.objects.create(tournament_id=tournament.pk, manor_id=manor.pk)
        event = ArenaCoopEvent.objects.create(status="preparing")
        coop_entry = ArenaCoopEntry.objects.create(event_id=event.pk, manor_id=manor.pk)

        executor = MigrationExecutor(connection)
        executor.migrate(migrate_to)
        new_apps = executor.loader.project_state(migrate_to).apps
        ArenaEntry = new_apps.get_model("gameplay", "ArenaEntry")
        ArenaCoopEntry = new_apps.get_model("gameplay", "ArenaCoopEntry")

        assert ArenaEntry.objects.get(pk=arena_entry.pk).source == "player"
        assert ArenaCoopEntry.objects.get(pk=coop_entry.pk).source == "player"
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(latest_targets)


@pytest.mark.django_db
def test_arena_entry_defaults_to_player_and_persists_snapshot_only_virtual_guest():
    player = User.objects.create_user(username="arena_virtual_player", password="pass123")
    virtual_player = User.objects.create_user(username="arena_virtual_bot", password="pass123")
    virtual_fill_at = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RUNNING,
        virtual_fill_at=virtual_fill_at,
        virtual_fill_completed=True,
    )

    player_entry = ArenaEntry.objects.create(tournament=tournament, manor=ensure_manor(player))
    virtual_entry = ArenaEntry.objects.create(
        tournament=tournament,
        manor=ensure_manor(virtual_player),
        source=ArenaEntry.Source.VIRTUAL,
    )
    virtual_guest = ArenaEntryGuest.objects.create(
        entry=virtual_entry,
        guest=None,
        snapshot={"display_name": "虚拟门客", "force": 120},
    )

    tournament.refresh_from_db()
    assert tournament.virtual_fill_at == virtual_fill_at
    assert tournament.virtual_fill_completed is True
    assert ArenaEntry.objects.get(pk=player_entry.pk).source == ArenaEntry.Source.PLAYER
    assert ArenaEntry.objects.get(pk=virtual_entry.pk).source == ArenaEntry.Source.VIRTUAL
    virtual_guest.refresh_from_db()
    assert virtual_guest.guest_id is None
    assert virtual_guest.snapshot["display_name"] == "虚拟门客"


@pytest.mark.django_db
def test_arena_coop_entry_defaults_to_player_and_persists_snapshot_only_virtual_guest():
    player = User.objects.create_user(username="arena_coop_virtual_player", password="pass123")
    virtual_player = User.objects.create_user(username="arena_coop_virtual_bot", password="pass123")
    virtual_fill_at = timezone.now()
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.PREPARING,
        virtual_fill_at=virtual_fill_at,
        virtual_fill_completed=True,
    )

    player_entry = ArenaCoopEntry.objects.create(event=event, manor=ensure_manor(player))
    virtual_entry = ArenaCoopEntry.objects.create(
        event=event,
        manor=ensure_manor(virtual_player),
        source=ArenaCoopEntry.Source.VIRTUAL,
    )
    virtual_guest = ArenaCoopEntryGuest.objects.create(
        entry=virtual_entry,
        guest=None,
        slot_index=0,
        snapshot={"display_name": "虚拟共斗门客", "force": 120},
    )

    event.refresh_from_db()
    assert event.virtual_fill_at == virtual_fill_at
    assert event.virtual_fill_completed is True
    assert ArenaCoopEntry.objects.get(pk=player_entry.pk).source == ArenaCoopEntry.Source.PLAYER
    assert ArenaCoopEntry.objects.get(pk=virtual_entry.pk).source == ArenaCoopEntry.Source.VIRTUAL
    virtual_guest.refresh_from_db()
    assert virtual_guest.guest_id is None
    assert virtual_guest.snapshot["display_name"] == "虚拟共斗门客"


@pytest.mark.django_db
def test_tournament_backfill_uses_bot_owned_balanced_lineups_and_skips_reserved_bots():
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=5)
    _add_real_arena_entry(tournament, "arena_backfill_low", attack=100, defense=100, max_hp=1000)
    _add_real_arena_entry(tournament, "arena_backfill_median", attack=200, defense=200, max_hp=2000)
    _add_real_arena_entry(tournament, "arena_backfill_high", attack=300, defense=300, max_hp=3000)

    reserved_profile = _create_bot_profile("arena_backfill_reserved")
    live_tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RUNNING, player_limit=2)
    ArenaEntry.objects.create(
        tournament=live_tournament,
        manor=reserved_profile.manor,
        source=ArenaEntry.Source.VIRTUAL,
    )
    stale_profile = _create_bot_profile("arena_backfill_stale", state=BotProfile.State.STALE)
    retired_profile = _create_bot_profile("arena_backfill_retired", state=BotProfile.State.RETIRED)
    abandoned_profile = _create_bot_profile("arena_backfill_abandoned", state=BotProfile.State.ABANDONED)
    first_available = _create_bot_profile("arena_backfill_available_one")
    second_available = _create_bot_profile("arena_backfill_available_two")

    created = backfill_tournament_locked(tournament)

    virtual_entries = list(tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).prefetch_related("entry_guests"))
    assert created == 2
    assert {entry.manor_id for entry in virtual_entries} == {first_available.manor_id, second_available.manor_id}
    assert reserved_profile.manor_id not in {entry.manor_id for entry in virtual_entries}
    assert stale_profile.manor_id not in {entry.manor_id for entry in virtual_entries}
    assert retired_profile.manor_id not in {entry.manor_id for entry in virtual_entries}
    assert abandoned_profile.manor_id not in {entry.manor_id for entry in virtual_entries}
    for entry in virtual_entries:
        links = list(entry.entry_guests.all())
        assert len(links) == 1
        assert links[0].guest_id is None
        assert links[0].snapshot["current_hp"] == links[0].snapshot["max_hp"]
        bot_template_keys = set(entry.manor.guests.values_list("template__key", flat=True))
        assert links[0].snapshot["template_key"] in bot_template_keys
        assert 700 * 80 <= _snapshot_power([links[0].snapshot]) * 100 <= 700 * 120
        assert not entry.manor.guests.exclude(status=GuestStatus.IDLE).exists()


@pytest.mark.django_db
def test_virtual_backfill_full_health_snapshot_does_not_heal_persisted_guest():
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
    )
    _add_real_arena_entry(
        tournament,
        "arena_backfill_injured_reference",
        attack=200,
        defense=200,
        max_hp=2_000,
    )
    profile = _create_bot_profile("arena_backfill_injured_bot")
    guest = profile.manor.guests.get()
    injured_hp = max(1, guest.max_hp // 4)
    Guest.objects.filter(pk=guest.pk).update(current_hp=injured_hp)

    assert backfill_tournament_locked(tournament) == 1

    snapshot = tournament.entries.get(source=ArenaEntry.Source.VIRTUAL).entry_guests.get().snapshot
    guest.refresh_from_db()
    assert snapshot["current_hp"] == snapshot["max_hp"]
    assert guest.current_hp == injured_hp


@pytest.mark.django_db
def test_locked_virtual_backfill_rejects_non_full_health_before_any_write():
    tournament = ArenaTournament.objects.create(player_limit=2)
    _add_real_arena_entry(
        tournament,
        "arena_backfill_invalid_tournament_reference",
        attack=200,
        defense=200,
        max_hp=2_000,
    )
    tournament_profile = _create_bot_profile("arena_backfill_invalid_tournament_bot")
    event = ArenaCoopEvent.objects.create(player_limit=2, guest_limit_per_entry=1)
    _add_real_coop_entry(event, "arena_backfill_invalid_coop_reference")
    coop_profile = _create_bot_profile("arena_backfill_invalid_coop_bot")
    residual_snapshot = {
        "display_name": "residual virtual guest",
        "attack": 200,
        "defense": 200,
        "max_hp": 2_000,
        "agility": 100,
        "current_hp": 1_999,
    }

    with pytest.raises(
        InvalidVirtualLineupSnapshot,
        match="must be normalized to full health",
    ):
        persist_tournament_backfill_locked(
            tournament,
            locked_lineups=[(tournament_profile, [residual_snapshot])],
            target_team_power=600,
        )
    with pytest.raises(
        InvalidVirtualLineupSnapshot,
        match="must be normalized to full health",
    ):
        persist_coop_backfill_locked(
            event,
            locked_lineups=[(coop_profile, [residual_snapshot])],
            target_team_power=600,
        )

    assert not tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).exists()
    assert not event.entries.filter(source=ArenaCoopEntry.Source.VIRTUAL).exists()


@pytest.mark.django_db
def test_tournament_backfill_defers_when_policy2_roster_is_smaller_than_reference():
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=2)
    real_entry = _add_real_arena_entry(
        tournament,
        "arena_backfill_two_guest_reference",
        attack=200,
        defense=200,
        max_hp=2000,
    )
    ArenaEntryGuest.objects.create(
        entry=real_entry,
        snapshot={
            "display_name": "第二名真人门客",
            "attack": 200,
            "defense": 200,
            "max_hp": 2000,
            "agility": 100,
        },
    )
    profile = _create_bot_profile("arena_backfill_short_roster", guest_stats=[(180, 120, 150)])

    assert backfill_tournament_locked(tournament) == 0
    assert not tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).exists()
    assert profile.manor.guests.count() == 1


@pytest.mark.django_db
def test_tournament_backfill_skips_empty_and_out_of_range_bots_before_using_later_candidate():
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=2)
    _add_real_arena_entry(tournament, "arena_backfill_scan_reference", attack=200, defense=200, max_hp=2000)
    empty = _create_bot_profile("arena_backfill_empty", guest_stats=[])
    weak = _create_bot_profile("arena_backfill_weak", guest_stats=[(10, 10, 10)])
    eligible = _create_bot_profile("arena_backfill_eligible")

    assert backfill_tournament_locked(tournament) == 1

    virtual_entry = tournament.entries.get(source=ArenaEntry.Source.VIRTUAL)
    assert virtual_entry.manor_id == eligible.manor_id
    assert virtual_entry.manor_id not in {empty.manor_id, weak.manor_id}


@pytest.mark.django_db
def test_bot_lineup_evaluation_distinguishes_ready_and_closest_below():
    ready = _create_bot_profile("reserve_ready", guest_stats=[(150, 150, 50)], guest_agility=100)
    weak = _create_bot_profile("reserve_weak", guest_stats=[(150, 150, 50)], guest_agility=0)

    ready_result = evaluate_bot_lineup(
        ready,
        mode="tournament",
        event_id=10,
        target_guest_count=1,
        target_team_power=700,
    )
    weak_result = evaluate_bot_lineup(
        weak,
        mode="tournament",
        event_id=10,
        target_guest_count=1,
        target_team_power=700,
    )

    assert ready_result.is_ready is True
    assert ready_result.selected_power == 650
    assert weak_result.is_ready is False
    assert weak_result.selected_power == 550


@pytest.mark.django_db
def test_explicit_profile_ids_limit_atomic_tournament_backfill_candidates():
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
    )
    _add_real_arena_entry(
        tournament,
        "reserve_reference",
        attack=200,
        defense=200,
        max_hp=2000,
    )
    first = _create_bot_profile("reserve_first")
    second = _create_bot_profile("reserve_second")

    assert backfill_tournament_locked(tournament, candidate_profile_ids=[second.id]) == 1

    virtual_entry = tournament.entries.get(source=ArenaEntry.Source.VIRTUAL)
    assert virtual_entry.manor_id == second.manor_id
    assert virtual_entry.manor_id != first.manor_id


@pytest.mark.django_db
def test_explicit_profile_ids_limit_atomic_coop_backfill_candidates():
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=2,
        guest_limit_per_entry=1,
    )
    _add_real_coop_entry(event, "reserve_coop_reference")
    first = _create_bot_profile("reserve_coop_first")
    second = _create_bot_profile("reserve_coop_second")

    assert backfill_coop_event_locked(event, candidate_profile_ids=[first.id]) == 1

    virtual_entry = event.entries.get(source=ArenaCoopEntry.Source.VIRTUAL)
    assert virtual_entry.manor_id == first.manor_id
    assert virtual_entry.manor_id != second.manor_id


@pytest.mark.django_db
def test_arena_candidate_discovery_does_not_lock_the_bot_pool():
    from gameplay.services.arena import virtual_reserve_fill

    first = _create_bot_profile("arena_discovery_unlocked_one")
    second = _create_bot_profile("arena_discovery_unlocked_two")

    candidates = virtual_reserve_fill._candidates(excluded_manor_ids=set())

    assert candidates.query.select_for_update is False
    assert list(candidates.values_list("id", flat=True)) == [first.id, second.id]


@pytest.mark.django_db
def test_arena_candidate_lock_is_limited_to_the_remaining_shortfall():
    from gameplay.services.arena import virtual_reserve_fill

    first = _create_bot_profile("arena_lock_limit_one")
    second = _create_bot_profile("arena_lock_limit_two")

    with transaction.atomic():
        locked = virtual_reserve_fill._lock_candidates(
            profile_ids=[first.id, second.id],
            excluded_manor_ids=set(),
            limit=1,
        )

        assert locked.query.select_for_update is True
        assert locked.query.select_for_update_skip_locked is True
        assert list(locked.values_list("id", flat=True)) == [first.id]


@pytest.mark.django_db
def test_tournament_backfill_locks_only_profiles_with_eligible_lineups(monkeypatch):
    from gameplay.services.arena import virtual_reserve_fill

    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=2)
    _add_real_arena_entry(tournament, "arena_lock_pipeline_reference", attack=200, defense=200, max_hp=2000)
    weak = _create_bot_profile("arena_lock_pipeline_weak", guest_stats=[(10, 10, 10)])
    eligible = _create_bot_profile("arena_lock_pipeline_eligible")
    original_lock_candidates = virtual_reserve_fill._lock_candidates
    lock_calls = []

    def track_lock_candidates(**kwargs):
        lock_calls.append(kwargs)
        return original_lock_candidates(**kwargs)

    monkeypatch.setattr(virtual_reserve_fill, "_lock_candidates", track_lock_candidates)

    assert backfill_tournament_locked(tournament) == 1
    assert len(lock_calls) == 1
    assert lock_calls[0]["profile_ids"] == [eligible.id]
    assert weak.id not in lock_calls[0]["profile_ids"]
    assert lock_calls[0]["limit"] == 1


@pytest.mark.django_db
def test_candidate_lock_tries_the_next_profile_when_locked_lineup_is_stale(monkeypatch):
    from gameplay.services.arena import virtual_reserve_fill

    first = _create_bot_profile("arena_lock_stale_first")
    second = _create_bot_profile("arena_lock_stale_second")

    def select_after_lock(profile, **_kwargs):
        if profile.id == first.id:
            return []
        return [{"attack": 200, "defense": 200, "max_hp": 2000, "agility": 100, "current_hp": 2000}]

    monkeypatch.setattr(virtual_reserve_fill, "_select_bot_lineup", select_after_lock)

    with transaction.atomic():
        selected = virtual_reserve_fill._lock_eligible_bot_lineups(
            profile_ids=[first.id, second.id],
            excluded_manor_ids=set(),
            needed=1,
            mode="tournament",
            event_id=1,
            target_guest_count=1,
            target_team_power=600,
        )

    assert [profile.id for profile, _lineup in selected] == [second.id]


@pytest.mark.django_db
def test_bot_lineup_selection_is_stable_per_event_and_varies_across_events():
    from gameplay.services.arena import virtual_reserve_fill

    profile = _create_bot_profile(
        "arena_backfill_stable_random",
        guest_stats=[(100, 100, 70), (100, 100, 70), (100, 100, 70), (100, 100, 70)],
    )

    first = virtual_reserve_fill._select_bot_lineup(
        profile,
        mode="tournament",
        event_id=101,
        target_guest_count=2,
        target_team_power=1340,
    )
    repeated = virtual_reserve_fill._select_bot_lineup(
        profile,
        mode="tournament",
        event_id=101,
        target_guest_count=2,
        target_team_power=1340,
    )
    event_results = [
        virtual_reserve_fill._select_bot_lineup(
            profile,
            mode="tournament",
            event_id=event_id,
            target_guest_count=2,
            target_team_power=1340,
        )
        for event_id in range(101, 121)
    ]
    event_lineups = {tuple(snapshot["template_key"] for snapshot in lineup) for lineup in event_results}

    assert first == repeated
    assert len(event_lineups) > 1
    assert all(1340 * 80 <= _snapshot_power(lineup) * 100 <= 1340 * 120 for lineup in event_results)


@pytest.mark.django_db
def test_coop_backfill_replaces_only_registered_entry_shortfall():
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=3,
        guest_limit_per_entry=1,
    )
    _add_real_coop_entry(event, "arena_coop_backfill_registered")
    _add_real_coop_entry(
        event,
        "arena_coop_backfill_cancelled",
        status=ArenaCoopEntry.Status.CANCELLED,
    )
    first_available = _create_bot_profile("arena_coop_backfill_available_one")
    second_available = _create_bot_profile("arena_coop_backfill_available_two")

    created = backfill_coop_event_locked(event)

    virtual_entries = list(event.entries.filter(source=ArenaCoopEntry.Source.VIRTUAL).prefetch_related("entry_guests"))
    assert created == 2
    assert {entry.manor_id for entry in virtual_entries} == {first_available.manor_id, second_available.manor_id}
    assert all(entry.entry_guests.get().guest_id is None for entry in virtual_entries)
    assert all(
        entry.entry_guests.get().snapshot["current_hp"] == entry.entry_guests.get().snapshot["max_hp"]
        for entry in virtual_entries
    )


@pytest.mark.django_db
def test_coop_backfill_does_not_reserve_cancelled_entry_from_other_live_event():
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=2,
        guest_limit_per_entry=1,
    )
    _add_real_coop_entry(event, "arena_coop_backfill_current_real")
    cancelled_profile = _create_bot_profile("arena_coop_backfill_other_cancelled")
    other_event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RUNNING,
        player_limit=2,
        guest_limit_per_entry=1,
    )
    ArenaCoopEntry.objects.create(
        event=other_event,
        manor=cancelled_profile.manor,
        status=ArenaCoopEntry.Status.CANCELLED,
    )

    created = backfill_coop_event_locked(event)

    virtual_entry = event.entries.get(source=ArenaCoopEntry.Source.VIRTUAL)
    assert created == 1
    assert virtual_entry.manor_id == cancelled_profile.manor_id


@pytest.mark.django_db
def test_coop_backfill_builds_reference_snapshot_from_live_guest_when_snapshot_is_empty():
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=2,
        guest_limit_per_entry=1,
    )
    real_manor = _create_manor("arena_coop_backfill_live_guest_manor")
    guest = create_guest(real_manor, create_guest_template("arena_coop_backfill_live_guest_tpl"), "A")
    real_entry = ArenaCoopEntry.objects.create(event=event, manor=real_manor)
    ArenaCoopEntryGuest.objects.create(entry=real_entry, guest=guest, slot_index=0, snapshot={})
    profile = _create_bot_profile(
        "arena_coop_backfill_live_guest_bot",
        guest_stats=[(180, 120, 150)],
        guest_agility=130,
    )
    Guest.objects.filter(manor=profile.manor).update(hp_bonus=0)

    created = backfill_coop_event_locked(event)

    virtual_entry = event.entries.get(source=ArenaCoopEntry.Source.VIRTUAL)
    virtual_guest = virtual_entry.entry_guests.get()
    assert created == 1
    assert virtual_guest.guest_id is None
    assert virtual_guest.snapshot["display_name"] != guest.display_name
    assert virtual_guest.snapshot["template_key"] == profile.manor.guests.get().template.key
    assert virtual_guest.snapshot["template_key"] != guest.template.key


@pytest.mark.django_db
def test_due_tournament_backfills_once_then_starts():
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=3,
        virtual_fill_at=now,
    )
    _add_real_arena_entry(tournament, "arena_due_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_due_bot_one")
    _create_bot_profile("arena_due_bot_two")

    assert start_due_virtual_backfill_tournaments(now=now) == 1
    assert start_due_virtual_backfill_tournaments(now=now) == 0

    tournament.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RUNNING
    assert tournament.virtual_fill_completed is True
    assert tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).count() == 2
    demand = ArenaVirtualDemand.objects.get(tournament=tournament)
    assert demand.status == ArenaVirtualDemand.Status.SATISFIED
    assert BotProfile.objects.filter(arena_participation_count=1).count() == 2


@pytest.mark.django_db
def test_due_coop_event_backfills_then_keeps_existing_prepare_period():
    now = timezone.now()
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=3,
        guest_limit_per_entry=1,
        prepare_duration_seconds=120,
        virtual_fill_at=now,
    )
    _add_real_coop_entry(event, "arena_coop_due_real")
    _create_bot_profile("arena_coop_due_bot_one")
    _create_bot_profile("arena_coop_due_bot_two")

    assert start_due_virtual_backfill_coop_events(now=now) == 1
    assert start_due_virtual_backfill_coop_events(now=now) == 0

    event.refresh_from_db()
    assert event.status == ArenaCoopEvent.Status.PREPARING
    assert event.virtual_fill_completed is True
    assert event.prepare_ends_at == now + timedelta(seconds=120)
    assert event.entries.filter(source=ArenaCoopEntry.Source.VIRTUAL).count() == 2
    demand = ArenaVirtualDemand.objects.get(coop_event=event)
    assert demand.status == ArenaVirtualDemand.Status.SATISFIED
    assert BotProfile.objects.filter(arena_participation_count=1).count() == 2


@pytest.mark.django_db
def test_due_empty_tournament_does_not_start_without_a_real_entry():
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
        virtual_fill_at=now,
    )
    _create_bot_profile("arena_due_empty_bot_one")
    _create_bot_profile("arena_due_empty_bot_two")

    assert start_due_virtual_backfill_tournaments(now=now) == 0

    tournament.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RECRUITING
    assert tournament.virtual_fill_completed is False


@pytest.mark.django_db
def test_tournament_backfill_waits_for_deadline():
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=3,
        virtual_fill_at=now + timedelta(hours=5),
    )
    _add_real_arena_entry(tournament, "arena_wait_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_wait_bot_one")
    _create_bot_profile("arena_wait_bot_two")

    assert start_due_virtual_backfill_tournaments(now=now) == 0
    assert start_due_virtual_backfill_tournaments(now=now + timedelta(hours=5)) == 1

    tournament.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RUNNING
    assert tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).count() == 2


@pytest.mark.django_db
def test_tournament_backfill_requires_all_missing_bots():
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=3)
    _add_real_arena_entry(tournament, "arena_shortage_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_shortage_only_bot")

    assert backfill_tournament_locked(tournament) == 0
    assert tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).count() == 0


@pytest.mark.django_db
def test_tournament_backfill_writes_nothing_when_only_one_of_two_bots_has_balanced_lineup():
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=3)
    _add_real_arena_entry(tournament, "arena_partial_reference", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_partial_eligible")
    _create_bot_profile("arena_partial_weak", guest_stats=[(10, 10, 10)])

    assert backfill_tournament_locked(tournament) == 0
    assert tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).count() == 0


@pytest.mark.django_db
def test_tournament_backfill_emits_structured_strength_audit_log(caplog):
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=2)
    _add_real_arena_entry(tournament, "arena_audit_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_audit_bot")
    caplog.set_level(logging.INFO, logger="gameplay.services.arena.virtual_backfill")

    assert backfill_tournament_locked(tournament) == 1

    record = next(
        record for record in caplog.records if getattr(record, "event", None) == "arena_virtual_backfill_completed"
    )
    assert record.mode == "tournament"
    assert record.event_id == tournament.id
    assert record.real_entry_count == 1
    assert record.virtual_entry_count == 1
    assert record.target_team_power == 700


@pytest.mark.django_db
def test_tournament_backfill_logs_when_eligible_bots_are_insufficient(caplog):
    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING, player_limit=3)
    _add_real_arena_entry(tournament, "arena_audit_shortage_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_audit_shortage_bot")
    caplog.set_level(logging.WARNING, logger="gameplay.services.arena.virtual_reserve_fill")

    assert backfill_tournament_locked(tournament) == 0

    record = next(
        record for record in caplog.records if getattr(record, "event", None) == "arena_virtual_backfill_deferred"
    )
    assert record.mode == "tournament"
    assert record.event_id == tournament.id
    assert record.reason == "insufficient_eligible_bots"
    assert record.needed_entry_count == 2
    assert record.available_bot_count == 1


@pytest.mark.django_db
def test_due_tournament_backfill_rolls_back_all_virtual_entries_when_snapshot_write_fails(monkeypatch):
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
        virtual_fill_at=now,
    )
    _add_real_arena_entry(tournament, "arena_rollback_real", attack=200, defense=200, max_hp=2000)
    _create_bot_profile("arena_rollback_bot")
    monkeypatch.setattr(
        "gameplay.services.arena.virtual_backfill.ArenaEntryGuest.objects.bulk_create",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("snapshot write failed")),
    )

    with pytest.raises(RuntimeError, match="snapshot write failed"):
        start_due_virtual_backfill_tournaments(now=now)

    tournament.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RECRUITING
    assert tournament.virtual_fill_completed is False
    assert tournament.entries.filter(source=ArenaEntry.Source.VIRTUAL).count() == 0


@pytest.mark.django_db
def test_lock_eligible_bot_lineups_forwards_power_formula_version(monkeypatch):
    from gameplay.services.arena import virtual_reserve_fill

    bot = _create_bot_profile("arena_lock_formula_forward")
    seen_formula_versions: list[int | None] = []

    def capture_select(profile, **kwargs):
        seen_formula_versions.append(kwargs.get("power_formula_version"))
        return [{"attack": 200, "defense": 200, "max_hp": 2000, "agility": 100, "current_hp": 2000}]

    monkeypatch.setattr(virtual_reserve_fill, "_select_bot_lineup", capture_select)

    with transaction.atomic():
        selected = virtual_reserve_fill._lock_eligible_bot_lineups(
            profile_ids=[bot.id],
            excluded_manor_ids=set(),
            needed=1,
            mode="tournament",
            event_id=7,
            target_guest_count=1,
            target_team_power=600,
            power_formula_version=2,
        )

    assert len(selected) == 1
    assert seen_formula_versions == [2]


@pytest.mark.django_db
def test_lock_candidates_prefetches_skills_and_gear_items_without_extra_snapshot_queries():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from gameplay.services.arena import virtual_reserve_fill
    from gameplay.services.arena.snapshots import build_entry_guest_snapshot

    bot = _create_bot_profile("arena_lock_prefetch_bot")

    with transaction.atomic():
        locked = list(
            virtual_reserve_fill._lock_candidates(
                profile_ids=[bot.id],
                excluded_manor_ids=set(),
                limit=1,
            )
        )
        assert len(locked) == 1
        idle_guests = list(getattr(locked[0].manor, "arena_idle_guests", []))
        assert idle_guests
        with CaptureQueriesContext(connection) as captured:
            snapshots = [build_entry_guest_snapshot(guest) for guest in idle_guests]

    assert len(snapshots) == len(idle_guests)
    assert len(captured) == 0


@pytest.mark.django_db
def test_overtime_relaxed_fill_uses_near_ready_training_member_without_lifting_upper_cap():
    from gameplay.models import ArenaVirtualReserveMember
    from gameplay.services.arena import virtual_reserve_fill
    from gameplay.services.arena.virtual_reserve_reconcile import reconcile_tournament_demand

    fill_at = timezone.now() - timedelta(minutes=10)
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
        virtual_fill_at=fill_at,
    )
    # Real reference power (v1): attack=300 + defense=300 + max_hp/10(300) + agility(100) = 1000.
    _add_real_arena_entry(
        tournament,
        "arena_overtime_real",
        attack=300,
        defense=300,
        max_hp=3_000,
        agility=100,
    )
    demand = reconcile_tournament_demand(tournament.id, now=fill_at)
    assert demand is not None
    assert demand.target_team_power == 1_000

    # 74% near-ready TRAINING bot: attack=140 + defense=100 + max_hp/10(400) + agility(100) = 740.
    near_ready_bot = _create_bot_profile(
        "arena_overtime_near_ready",
        guest_stats=[(150, 117, 100)],
        guest_agility=100,
    )
    # 115% over-cap TRAINING bot: attack=270 + defense=230 + max_hp/10(550) + agility(100) = 1150.
    over_cap_bot = _create_bot_profile(
        "arena_overtime_over_cap",
        guest_stats=[(280, 247, 230)],
        guest_agility=100,
    )
    Guest.objects.filter(manor=near_ready_bot.manor).update(hp_bonus=0)
    near_guest = near_ready_bot.manor.guests.get()
    near_guest.hp_bonus = 4_000 - near_guest.max_hp
    near_guest.save(update_fields=["hp_bonus"])
    Guest.objects.filter(manor=over_cap_bot.manor).update(hp_bonus=0)
    over_guest = over_cap_bot.manor.guests.get()
    over_guest.hp_bonus = 5_500 - over_guest.max_hp
    over_guest.save(update_fields=["hp_bonus"])

    ArenaVirtualReserveMember.objects.create(
        demand=demand,
        profile=over_cap_bot,
        state=ArenaVirtualReserveMember.State.TRAINING,
        evaluated_version=demand.version,
        current_lineup_power=1_150,
    )
    ArenaVirtualReserveMember.objects.create(
        demand=demand,
        profile=near_ready_bot,
        state=ArenaVirtualReserveMember.State.TRAINING,
        evaluated_version=demand.version,
        current_lineup_power=740,
    )

    # Before the 30-minute overtime grace window, strict READY is still enforced.
    assert virtual_reserve_fill.fill_due_tournament_reserve(tournament.id, now=fill_at + timedelta(minutes=10)) == 0
    tournament.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RECRUITING

    # After 30 minutes overtime, the 74% TRAINING member fills while the 115% over-cap bot stays rejected.
    filled = virtual_reserve_fill.fill_due_tournament_reserve(tournament.id, now=fill_at + timedelta(minutes=31))
    assert filled == 1
    tournament.refresh_from_db()
    demand.refresh_from_db()
    assert tournament.status == ArenaTournament.Status.RUNNING
    assert demand.status == ArenaVirtualDemand.Status.SATISFIED
    virtual_entry = tournament.entries.get(source=ArenaEntry.Source.VIRTUAL)
    assert virtual_entry.manor_id == near_ready_bot.manor_id
