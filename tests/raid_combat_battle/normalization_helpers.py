from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
from django.db import DatabaseError

from battle.random_context import CURRENT_RNG_VERSION
from core.exceptions import ItemNotFoundError
from core.utils import safe_positive_int
from gameplay.services.raid.combat import battle as combat_battle


def test_normalize_mapping_returns_dict_when_valid():
    result = combat_battle._normalize_mapping({"a": 1, "b": 2})
    assert result == {"a": 1, "b": 2}


def test_normalize_mapping_returns_empty_dict_when_invalid():
    assert combat_battle._normalize_mapping(None) == {}
    assert combat_battle._normalize_mapping("string") == {}
    assert combat_battle._normalize_mapping(123) == {}
    assert combat_battle._normalize_mapping([1, 2, 3]) == {}


def test_coerce_positive_int_returns_int_when_valid():
    assert safe_positive_int(10, default=0) == 10
    assert safe_positive_int("20", default=0) == 20
    assert safe_positive_int(5.7, default=0) == 5


def test_coerce_positive_int_returns_zero_when_negative():
    assert safe_positive_int(-5, default=0) == 0
    assert safe_positive_int(0, default=0) == 0


def test_coerce_positive_int_returns_default_when_invalid():
    assert safe_positive_int(None, default=10) == 10
    assert safe_positive_int("invalid", default=5) == 5
    assert safe_positive_int({}, default=3) == 3


def test_normalize_positive_int_mapping_filters_invalid_keys():
    raw = {"": 10, None: 20, "  ": 30, "valid": 40}
    result = combat_battle._normalize_positive_int_mapping(raw)
    assert result == {"valid": 40}


def test_normalize_positive_int_mapping_filters_non_positive_values():
    raw = {"a": 10, "b": 0, "c": -5, "d": "invalid", "e": 20}
    result = combat_battle._normalize_positive_int_mapping(raw)
    assert result == {"a": 10, "e": 20}


def test_normalize_positive_int_mapping_handles_non_dict():
    assert combat_battle._normalize_positive_int_mapping(None) == {}
    assert combat_battle._normalize_positive_int_mapping("string") == {}
    assert combat_battle._normalize_positive_int_mapping([1, 2, 3]) == {}


def test_resolve_capture_sides_attacker_wins():
    run = SimpleNamespace(attacker=SimpleNamespace(id=1), defender=SimpleNamespace(id=2))
    winner, loser = combat_battle._resolve_capture_sides(run, is_attacker_victory=True)
    assert winner.id == 1
    assert loser.id == 2


def test_resolve_capture_sides_defender_wins():
    run = SimpleNamespace(attacker=SimpleNamespace(id=1), defender=SimpleNamespace(id=2))
    winner, loser = combat_battle._resolve_capture_sides(run, is_attacker_victory=False)
    assert winner.id == 2
    assert loser.id == 1


def test_collect_losing_guest_ids_attacker_victory():
    report = SimpleNamespace(defender_team=[{"guest_id": 123}, {"guest_id": 456}], attacker_team=[])
    result = combat_battle._collect_losing_guest_ids(report, is_attacker_victory=True)
    assert set(result) == {123, 456}


def test_collect_losing_guest_ids_defender_victory():
    report = SimpleNamespace(attacker_team=[{"guest_id": 789}], defender_team=[])
    result = combat_battle._collect_losing_guest_ids(report, is_attacker_victory=False)
    assert result == [789]


def test_collect_losing_guest_ids_handles_invalid_data():
    report = SimpleNamespace(defender_team=[{"guest_id": "invalid"}, {"guest_id": 999}, {}], attacker_team=[])
    result = combat_battle._collect_losing_guest_ids(report, is_attacker_victory=True)
    assert result == [999]


def test_return_captured_guest_gear_infrastructure_error_propagates(monkeypatch):
    class _ManorQuerySet:
        @staticmethod
        def get(**_kwargs):
            return SimpleNamespace(pk=7)

    class _ManorObjects:
        @staticmethod
        def select_for_update():
            return _ManorQuerySet()

    monkeypatch.setattr("gameplay.services.raid.combat.capture.transaction.atomic", contextlib.nullcontext)
    monkeypatch.setattr("gameplay.services.raid.combat.capture.Manor", type("_Manor", (), {"objects": _ManorObjects()}))
    monkeypatch.setattr(
        "guests.services.equipment.return_guest_gear_to_inventory_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("redis backend down")),
    )

    with pytest.raises(ConnectionError, match="redis backend down"):
        combat_battle._return_captured_guest_gear(SimpleNamespace(id=41), SimpleNamespace(pk=7), SimpleNamespace(pk=9))


def test_return_captured_guest_gear_database_error_propagates(monkeypatch):
    class _ManorQuerySet:
        @staticmethod
        def get(**_kwargs):
            return SimpleNamespace(pk=7)

    class _ManorObjects:
        @staticmethod
        def select_for_update():
            return _ManorQuerySet()

    monkeypatch.setattr("gameplay.services.raid.combat.capture.transaction.atomic", contextlib.nullcontext)
    monkeypatch.setattr("gameplay.services.raid.combat.capture.Manor", type("_Manor", (), {"objects": _ManorObjects()}))
    monkeypatch.setattr(
        "guests.services.equipment.return_guest_gear_to_inventory_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("gear table unavailable")),
    )

    with pytest.raises(DatabaseError, match="gear table unavailable"):
        combat_battle._return_captured_guest_gear(SimpleNamespace(id=43), SimpleNamespace(pk=7), SimpleNamespace(pk=11))


def test_return_captured_guest_gear_missing_template_returns_none(monkeypatch):
    class _ManorQuerySet:
        @staticmethod
        def get(**_kwargs):
            return SimpleNamespace(pk=7)

    class _ManorObjects:
        @staticmethod
        def select_for_update():
            return _ManorQuerySet()

    monkeypatch.setattr("gameplay.services.raid.combat.capture.transaction.atomic", contextlib.nullcontext)
    monkeypatch.setattr("gameplay.services.raid.combat.capture.Manor", type("_Manor", (), {"objects": _ManorObjects()}))
    monkeypatch.setattr(
        "guests.services.equipment.return_guest_gear_to_inventory_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ItemNotFoundError("missing", item_key="ghost_gear")),
    )

    assert (
        combat_battle._return_captured_guest_gear(SimpleNamespace(id=44), SimpleNamespace(pk=7), SimpleNamespace(pk=12))
        is None
    )


def test_return_captured_guest_gear_programming_error_bubbles_up(monkeypatch):
    class _ManorQuerySet:
        @staticmethod
        def get(**_kwargs):
            return SimpleNamespace(pk=7)

    class _ManorObjects:
        @staticmethod
        def select_for_update():
            return _ManorQuerySet()

    monkeypatch.setattr("gameplay.services.raid.combat.capture.transaction.atomic", contextlib.nullcontext)
    monkeypatch.setattr("gameplay.services.raid.combat.capture.Manor", type("_Manor", (), {"objects": _ManorObjects()}))
    monkeypatch.setattr(
        "guests.services.equipment.return_guest_gear_to_inventory_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("broken gear return contract")),
    )

    with pytest.raises(AssertionError, match="broken gear return contract"):
        combat_battle._return_captured_guest_gear(SimpleNamespace(id=42), SimpleNamespace(pk=7), SimpleNamespace(pk=10))


def test_apply_capture_reward_runtime_marker_infrastructure_error_degrades(monkeypatch):
    run = SimpleNamespace(
        id=51,
        attacker_id=1,
        defender_id=2,
        battle_rewards={"existing": True},
        base_seed=101,
        rng_version=CURRENT_RNG_VERSION,
    )
    monkeypatch.setattr(
        combat_battle,
        "_resolve_raid_capture_outcomes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("redis timed out")),
    )

    combat_battle._apply_capture_reward(run, SimpleNamespace(), True)

    assert run.battle_rewards == {"existing": True}


def test_apply_capture_reward_runtime_marker_error_bubbles_up(monkeypatch):
    run = SimpleNamespace(
        id=53,
        attacker_id=1,
        defender_id=2,
        battle_rewards={"existing": True},
        base_seed=101,
        rng_version=CURRENT_RNG_VERSION,
    )
    monkeypatch.setattr(
        combat_battle,
        "_resolve_raid_capture_outcomes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("redis timed out")),
    )

    with pytest.raises(RuntimeError, match="redis timed out"):
        combat_battle._apply_capture_reward(run, SimpleNamespace(), True)


def test_apply_capture_reward_programming_error_bubbles_up(monkeypatch):
    run = SimpleNamespace(
        id=52,
        attacker_id=1,
        defender_id=2,
        battle_rewards={"existing": True},
        base_seed=101,
        rng_version=CURRENT_RNG_VERSION,
    )
    monkeypatch.setattr(
        combat_battle,
        "_resolve_raid_capture_outcomes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("broken capture contract")),
    )

    with pytest.raises(AssertionError, match="broken capture contract"):
        combat_battle._apply_capture_reward(run, SimpleNamespace(), True)
