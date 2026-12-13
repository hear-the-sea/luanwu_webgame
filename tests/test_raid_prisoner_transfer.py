"""踢馆攻胜优先解救自家门客、独立按概率夺取第三方俘虏（重置状态并隔离日志）。"""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import DatabaseError
from django.utils import timezone

from core.exceptions import GuestAlreadyOwnedError
from gameplay.models import Building, BuildingType, JailInteractionLog, JailPrisoner, RaidRun
from gameplay.selectors.jail import build_prisoner_state
from gameplay.services import jail as jail_service
from gameplay.services.jail_expiration import JAIL_MAX_HOLD_DURATION
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import capture as capture_service
from guests.models import Guest, GuestTemplate, WorldUniqueGuest
from guests.services.world_unique import claim_world_unique_guest_from_scroll, get_world_unique_guest_status
from tests import test_world_unique_capture as unique_capture_tests
from tests.jail_persuasion.test_recruitment_service import FixedRng
from tests.test_world_unique_capture import _capture, _fund_recruitment

pytestmark = pytest.mark.django_db
unique_capture_world = unique_capture_tests.unique_capture_world


def _set_jail_capacity(manor, capacity):
    building_type, _ = BuildingType.objects.get_or_create(key="jail", defaults={"name": "监牢"})
    Building.objects.update_or_create(manor=manor, building_type=building_type, defaults={"level": capacity})
    manor.invalidate_building_cache()
    assert manor.jail_capacity == capacity


@pytest.fixture
def raid_world(django_user_model):
    winner = ensure_manor(django_user_model.objects.create_user(username="prisoner_transfer_attacker"))
    loser = ensure_manor(django_user_model.objects.create_user(username="prisoner_transfer_defender"))
    original = ensure_manor(django_user_model.objects.create_user(username="prisoner_transfer_original"))
    template = GuestTemplate.objects.create(key="prisoner_transfer_ordinary", name="原有囚徒", rarity="purple")
    active_template = GuestTemplate.objects.create(key="prisoner_transfer_active", name="出战门客", rarity="purple")
    active = Guest.objects.create(manor=loser, template=active_template)
    _set_jail_capacity(winner, 3)
    _set_jail_capacity(loser, 3)
    return SimpleNamespace(winner=winner, loser=loser, original=original, template=template, active=active)


def _prisoner(world, *, captor=None, original_manor=None, age_days=1):
    prisoner = JailPrisoner.objects.create(
        captor=captor or world.loser,
        original_manor=original_manor or world.original,
        guest_template=world.template,
        original_guest_name="旧监牢囚徒",
        original_level=21,
        rarity_pill_used=True,
        loyalty=45,
        captured_loyalty=75,
        affinity=51,
        stance_method="bribe",
        taboo_method="might",
        revealed_level=2,
        milestone_stage=1,
        interaction_date=timezone.localdate(),
        interactions_today=2,
        last_method="bribe",
        same_method_streak=2,
        observed_at=timezone.now() - timedelta(hours=3),
    )
    JailPrisoner.objects.filter(pk=prisoner.pk).update(captured_at=timezone.now() - timedelta(days=age_days))
    prisoner.refresh_from_db()
    return prisoner


def _run_outcomes(winner, loser, *, attacker_victory=True, active_guest=None):
    run = RaidRun.objects.create(attacker=winner, defender=loser)
    report = SimpleNamespace(
        winner="attacker" if attacker_victory else "defender",
        attacker_team=[],
        defender_team=[{"guest_id": active_guest.pk}] if active_guest else [],
    )
    return capture_service._resolve_raid_capture_outcomes(run, report, attacker_victory, rng=random.Random(1))


def test_third_party_steal_is_independent_and_resets_persuasion_state(raid_world, settings):
    world = raid_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    first = _prisoner(world, age_days=5)
    second = _prisoner(world, age_days=2)
    JailInteractionLog.objects.create(
        prisoner=first,
        captor=world.loser,
        method="recruitment",
        usage_date=timezone.localdate(),
        attempt_scope="recruitment",
        heart_before=45,
        heart_after=45,
        affinity_before=51,
        affinity_after=51,
        outcome=JailInteractionLog.Outcome.FAILED,
        copy_key="recruit.fail",
    )
    old_captured_at = first.captured_at

    outcomes = _run_outcomes(world.winner, world.loser, active_guest=world.active)

    # 第三方俘虏不再阻断常规俘获（彻底封堵“垫牢盾”）
    assert "capture" in outcomes
    assert outcomes["capture"]["template_key"] == world.active.template.key
    assert not Guest.objects.filter(pk=world.active.pk).exists()

    assert "third_party_capture" in outcomes
    stolen = outcomes["third_party_capture"]
    assert stolen["source"] == "enemy_jail"
    assert stolen["prisoner_id"] == first.pk
    assert stolen["guest_name"] == first.display_name

    first.refresh_from_db()
    assert first.captor_id == world.winner.pk
    assert first.captured_at > old_captured_at
    assert first.loyalty == first.captured_loyalty == 75
    assert first.affinity == 0
    assert first.stance_method == ""
    assert first.taboo_method == ""
    assert first.revealed_level == 0
    assert first.milestone_stage == 0
    assert first.interaction_date is None
    assert first.interactions_today == 0
    assert first.last_method == ""
    assert first.same_method_streak == 0
    assert first.observed_at is None

    # 新关押方看不到前任的招降日志与当日收编锁定状态
    state = build_prisoner_state(world.winner, first)
    assert state["history"] == []
    assert state["recruitment_attempted_today"] is False

    second.refresh_from_db()
    assert second.captor_id == world.loser.pk


def test_own_guest_rescue_takes_priority_without_needing_jail_slot(raid_world, settings):
    world = raid_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 0.0
    _set_jail_capacity(world.winner, 0)
    own_prisoner = _prisoner(world, original_manor=world.winner, age_days=2)

    outcomes = _run_outcomes(world.winner, world.loser, active_guest=world.active)

    assert "rescue" in outcomes
    assert outcomes["rescue"]["source"] == "rescue_own"
    assert outcomes["rescue"]["destination"] == "manor"
    own_prisoner.refresh_from_db()
    assert own_prisoner.status == JailPrisoner.Status.RETURNED
    restored = Guest.objects.get(manor=world.winner, template=world.template)
    assert restored.level == 21


@pytest.mark.parametrize(
    "event,handler",
    [
        ("rescue", "_try_rescue_own_prisoner"),
        ("capture", "_try_capture_losing_guest"),
        ("third_party_capture", "_try_steal_third_party_prisoner"),
    ],
)
def test_capture_connection_failure_rolls_back_only_failed_event(raid_world, settings, monkeypatch, event, handler):
    world = raid_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    own = _prisoner(world, original_manor=world.winner)
    third_party = _prisoner(world)
    resolve = getattr(capture_service, handler)

    def fail_after_write(*args, **kwargs):
        assert resolve(*args, **kwargs)
        raise ConnectionError("simulated connection failure")

    monkeypatch.setattr(capture_service, handler, fail_after_write)
    outcomes = _run_outcomes(world.winner, world.loser, active_guest=world.active)

    assert set(outcomes) == {"rescue", "capture", "third_party_capture"} - {event}
    own.refresh_from_db()
    third_party.refresh_from_db()
    assert own.status == (JailPrisoner.Status.HELD if event == "rescue" else JailPrisoner.Status.RETURNED)
    assert Guest.objects.filter(manor=world.winner, template=world.template).exists() == (event != "rescue")
    assert Guest.objects.filter(pk=world.active.pk).exists() == (event == "capture")
    assert third_party.captor_id == (world.loser.pk if event == "third_party_capture" else world.winner.pk)


@pytest.mark.parametrize("capacity,occupied", [(0, False), (1, True)])
def test_no_third_party_prisoner_is_taken_without_a_free_jail_slot(raid_world, settings, capacity, occupied):
    world = raid_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    _set_jail_capacity(world.winner, capacity)
    target = _prisoner(world)
    if occupied:
        _prisoner(world, captor=world.winner)
    outcomes = _run_outcomes(world.winner, world.loser, active_guest=world.active)
    assert outcomes == {}
    target.refresh_from_db()
    assert target.captor_id == world.loser.pk
    assert Guest.objects.filter(pk=world.active.pk).exists()


def test_empty_enemy_jail_falls_back_to_normal_capture(raid_world, monkeypatch):
    world = raid_world
    calls = []

    def ordinary_gate(winner, *, losing_side, rng):
        calls.append((winner.pk, losing_side))
        return True

    monkeypatch.setattr(capture_service, "_can_attempt_capture", ordinary_gate)
    outcomes = _run_outcomes(world.winner, world.loser, active_guest=world.active)
    assert calls == [(world.winner.pk, "defender")]
    assert outcomes["capture"]["template_key"] == world.active.template.key
    assert "third_party_capture" not in outcomes
    assert not Guest.objects.filter(pk=world.active.pk).exists()
    assert JailPrisoner.objects.get(captor=world.winner).guest_template_id == world.active.template_id


def test_defending_victory_does_not_take_attacking_manors_prisoners(raid_world, monkeypatch, settings):
    world = raid_world
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    target = _prisoner(world, captor=world.winner)
    monkeypatch.setattr(capture_service, "_can_attempt_capture", lambda *_args, **_kwargs: False)
    assert _run_outcomes(world.winner, world.loser, attacker_victory=False) == {}
    target.refresh_from_db()
    assert target.captor_id == world.winner.pk


def test_expired_enemy_prisoners_are_destroyed_instead_of_transferred_or_returned(raid_world, settings):
    world = raid_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    expired = _prisoner(world)
    JailPrisoner.objects.filter(pk=expired.pk).update(captured_at=timezone.now() - JAIL_MAX_HOLD_DURATION)
    fresh = _prisoner(world)

    outcomes = _run_outcomes(world.winner, world.loser)

    assert outcomes["third_party_capture"]["prisoner_id"] == fresh.pk
    expired.refresh_from_db()
    fresh.refresh_from_db()
    assert expired.status == JailPrisoner.Status.RELEASED
    assert not Guest.objects.filter(manor=world.original, template=world.template).exists()
    assert fresh.captor_id == world.winner.pk


@pytest.fixture
def unique_transfer_world(unique_capture_world, django_user_model):
    world = unique_capture_world
    prisoner = _capture(world)
    winner = ensure_manor(django_user_model.objects.create_user(username="unique_prisoner_new_captor"))
    winner.name = "新关押庄园"
    winner.save(update_fields=["name"])
    _set_jail_capacity(winner, 3)
    return SimpleNamespace(
        previous=world, prisoner=prisoner, winner=winner, loser=world.captor, template=world.template
    )


@pytest.mark.parametrize("action", ["recruit", "release", "execute"])
def test_unique_prisoner_transfer_keeps_identity_and_can_be_handled_by_new_captor(
    unique_transfer_world, settings, action
):
    world = unique_transfer_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    prisoner = world.prisoner

    outcomes = _run_outcomes(world.winner, world.loser)

    assert outcomes["third_party_capture"]["prisoner_id"] == prisoner.pk
    prisoner.refresh_from_db()
    assert prisoner.captor_id == world.winner.pk
    state = WorldUniqueGuest.objects.get(template=world.template)
    assert state.status == WorldUniqueGuest.Status.CAPTURED
    assert state.owner_prisoner_id == prisoner.pk
    assert state.owner_guest_id is None
    assert state.owner_manor_id == world.winner.pk
    assert state.version == 3
    status = get_world_unique_guest_status(template_key=world.template.key)
    assert status["is_available"] is False
    assert world.winner.display_name in status["summary"]
    with pytest.raises(GuestAlreadyOwnedError, match="被俘"):
        claim_world_unique_guest_from_scroll(world.previous.owner, "chiyou_card", world.template)

    if action == "recruit":
        _fund_recruitment(SimpleNamespace(captor=world.winner), prisoner)
        recruited = jail_service.recruit_prisoner(world.winner, prisoner.pk, rng=FixedRng(1))
        assert recruited.recruited is True
        state.refresh_from_db()
        assert state.status == WorldUniqueGuest.Status.SERVING
        assert state.owner_guest_id == recruited.guest.pk
        assert state.owner_manor_id == world.winner.pk
        assert Guest.objects.filter(template=world.template).count() == 1
    elif action == "execute":
        jail_service.execute_prisoner(world.winner, prisoner.pk)
        prisoner.refresh_from_db()
        state.refresh_from_db()
        assert prisoner.status == JailPrisoner.Status.EXECUTED
        assert state.status == WorldUniqueGuest.Status.WILD
        assert state.owner_manor_id is None
        assert state.owner_guest_id is None
        assert not Guest.objects.filter(template=world.template).exists()
        assert get_world_unique_guest_status(template_key=world.template.key)["is_available"] is True
    else:
        # 规则 B2：主动释放全服唯一门客仍保留等级技能归还原主
        jail_service.release_prisoner(world.winner, prisoner.pk)
        prisoner.refresh_from_db()
        state.refresh_from_db()
        assert prisoner.status == JailPrisoner.Status.RETURNED
        assert state.status == WorldUniqueGuest.Status.SERVING
        assert state.owner_manor_id == world.previous.owner.pk
        assert state.owner_guest_id is not None
        assert Guest.objects.filter(manor=world.previous.owner, template=world.template).count() == 1
    assert state.owner_prisoner_id is None


def test_unique_prisoner_transfer_failure_rolls_back_captor_and_world_state(
    unique_transfer_world, monkeypatch, settings
):
    world = unique_transfer_world
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 0.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    state = WorldUniqueGuest.objects.get(template=world.template)
    before = JailPrisoner.objects.values().get(pk=world.prisoner.pk)
    state_before = WorldUniqueGuest.objects.values().get(pk=state.pk)
    real_transfer = capture_service.transfer_world_unique_prisoner

    def fail_after_state_write(state, captor):
        real_transfer(state, captor)
        raise DatabaseError("forced prisoner transfer failure")

    monkeypatch.setattr(capture_service, "transfer_world_unique_prisoner", fail_after_state_write)
    with pytest.raises(DatabaseError, match="forced prisoner transfer failure"):
        _run_outcomes(world.winner, world.loser)
    assert JailPrisoner.objects.values().get(pk=world.prisoner.pk) == before
    assert WorldUniqueGuest.objects.values().get(pk=state.pk) == state_before
    assert not JailPrisoner.objects.filter(captor=world.winner).exists()
    assert not Guest.objects.filter(template=world.template).exists()
