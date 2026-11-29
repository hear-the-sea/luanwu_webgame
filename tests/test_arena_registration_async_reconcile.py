"""Regression tests verifying arena registration/cancellation avoid synchronous reserve N+1 reevaluation."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from gameplay.models import ArenaEntry, ArenaTournament, ArenaVirtualDemand, ArenaVirtualReserveMember, BotProfile
from gameplay.services.arena import coop_core as arena_coop_core
from gameplay.services.arena import core as arena_core
from gameplay.services.arena import virtual_reserve_reconcile
from gameplay.services.arena.virtual_fill_service import observe_fill_service_locked
from guests.models import Guest, GuestStatus, GuestTemplate


def _key(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


def _create_ready_player(manor_factory, *, silver: int = 50000, guest_count: int = 3):
    manor, _user = manor_factory(username=_key("arena_async_player"))
    manor.silver = silver
    manor.save(update_fields=["silver"])
    template = GuestTemplate.objects.create(
        key=_key("arena_async_guest_tpl"),
        name="比武门客",
        archetype="military",
        rarity="purple",
        base_attack=140,
        base_intellect=100,
        base_defense=120,
        base_agility=100,
        base_luck=60,
        base_hp=1600,
    )
    guests = [
        Guest.objects.create(
            manor=manor,
            template=template,
            status=GuestStatus.IDLE,
            level=20,
            force=200,
            intellect=120,
            defense_stat=150,
            agility=110,
            current_hp=template.base_hp,
        )
        for _ in range(guest_count)
    ]
    return manor, guests


def _create_bot_member(manor_factory, demand: ArenaVirtualDemand) -> ArenaVirtualReserveMember:
    bot_manor, _user = manor_factory(username=_key("arena_async_bot"))
    now = timezone.now()
    profile = BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="middle",
        archetype=BotProfile.Archetype.BALANCED,
        growth_seed=42,
        next_growth_at=now,
        abandon_at=now,
        retire_at=now,
    )
    return ArenaVirtualReserveMember.objects.create(
        demand=demand,
        profile=profile,
        state=ArenaVirtualReserveMember.State.READY,
        evaluated_version=demand.version,
        current_lineup_power=1000,
    )


@pytest.mark.django_db
def test_tournament_register_and_cancel_defer_reserve_member_reevaluation_to_async_queue(
    manor_factory,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    manor_a, guests_a = _create_ready_player(manor_factory, guest_count=2)
    manor_b, guests_b = _create_ready_player(manor_factory, guest_count=2)

    queued: list[tuple[str, int]] = []
    monkeypatch.setattr(
        arena_core,
        "queue_virtual_reserve_reconcile",
        lambda mode, event_id: queued.append((mode, int(event_id))),
    )

    first = arena_core.register_arena_entry(manor_a, [guests_a[0].id])
    demand = ArenaVirtualDemand.objects.get(tournament=first.tournament)
    member = _create_bot_member(manor_factory, demand)

    reevaluate_calls: list[int] = []
    monkeypatch.setattr(
        virtual_reserve_reconcile,
        "reevaluate_existing_members",
        lambda active_demand, **_kwargs: reevaluate_calls.append(active_demand.pk),
    )

    with django_capture_on_commit_callbacks(execute=True):
        second = arena_core.register_arena_entry(manor_b, [guests_b[0].id, guests_b[1].id])

    assert second.tournament.pk == first.tournament.pk
    assert reevaluate_calls == []
    assert ("tournament", first.tournament.pk) in queued
    demand.refresh_from_db()
    assert demand.status == ArenaVirtualDemand.Status.ACTIVE
    assert ArenaVirtualReserveMember.objects.filter(pk=member.pk).exists()

    # Cancelling one of two human entries updates demand and queues async reconcile without synchronous reevaluation.
    queued.clear()
    with django_capture_on_commit_callbacks(execute=True):
        canceled = arena_core.cancel_arena_entry(manor_b)

    assert canceled == 1
    assert reevaluate_calls == []
    assert ("tournament", first.tournament.pk) in queued

    # Cancelling the last human entry STILL closes the demand and releases reserve members immediately.
    canceled_last = arena_core.cancel_arena_entry(manor_a)
    assert canceled_last == 1
    demand.refresh_from_db()
    assert demand.status == ArenaVirtualDemand.Status.CLOSED
    assert not ArenaVirtualReserveMember.objects.filter(pk=member.pk).exists()


@pytest.mark.django_db
def test_coop_register_and_cancel_defer_reserve_member_reevaluation_to_async_queue(
    manor_factory,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    manor_a, guests_a = _create_ready_player(manor_factory, guest_count=3)
    manor_b, guests_b = _create_ready_player(manor_factory, guest_count=3)

    queued: list[tuple[str, int]] = []
    monkeypatch.setattr(
        arena_coop_core,
        "queue_virtual_reserve_reconcile",
        lambda mode, event_id: queued.append((mode, int(event_id))),
    )

    first = arena_coop_core.register_arena_coop_entry(manor_a, [g.id for g in guests_a])
    demand = ArenaVirtualDemand.objects.get(coop_event=first.event)
    member = _create_bot_member(manor_factory, demand)

    reevaluate_calls: list[int] = []
    monkeypatch.setattr(
        virtual_reserve_reconcile,
        "reevaluate_existing_members",
        lambda active_demand, **_kwargs: reevaluate_calls.append(active_demand.pk),
    )

    with django_capture_on_commit_callbacks(execute=True):
        second = arena_coop_core.register_arena_coop_entry(manor_b, [g.id for g in guests_b])

    assert second.event.pk == first.event.pk
    assert reevaluate_calls == []
    assert ("coop", first.event.pk) in queued
    assert ArenaVirtualReserveMember.objects.filter(pk=member.pk).exists()

    queued.clear()
    with django_capture_on_commit_callbacks(execute=True):
        canceled = arena_coop_core.cancel_arena_coop_entry(manor_b)

    assert canceled == 1
    assert reevaluate_calls == []
    assert ("coop", first.event.pk) in queued


@pytest.mark.django_db
def test_observe_fill_service_locked_prefetches_entry_guests_without_n_plus_one(manor_factory):
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=8,
        virtual_fill_at=now + timedelta(hours=1),
    )
    players = [_create_ready_player(manor_factory, guest_count=1) for _ in range(5)]
    for manor, guests in players[:2]:
        entry = ArenaEntry.objects.create(tournament=tournament, manor=manor, source=ArenaEntry.Source.PLAYER)
        entry.entry_guests.create(
            guest=guests[0],
            snapshot={"attack": 150, "defense": 120, "max_hp": 1500, "agility": 100},
        )

    with transaction.atomic(), CaptureQueriesContext(connection) as two_entries_queries:
        observe_fill_service_locked(event=tournament, mode="tournament", now=now, phase="observation")

    for manor, guests in players[2:]:
        entry = ArenaEntry.objects.create(tournament=tournament, manor=manor, source=ArenaEntry.Source.PLAYER)
        entry.entry_guests.create(
            guest=guests[0],
            snapshot={"attack": 150, "defense": 120, "max_hp": 1500, "agility": 100},
        )

    with transaction.atomic(), CaptureQueriesContext(connection) as five_entries_queries:
        observe_fill_service_locked(
            event=tournament,
            mode="tournament",
            now=now + timedelta(seconds=5),
            phase="observation",
        )

    # Adding 3 more real entries must not introduce per-entry entry_guests queries.
    assert len(five_entries_queries) <= len(two_entries_queries)
