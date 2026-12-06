from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

import guests.services.recruitment_finalize_helpers as recruitment_finalize_helpers
from core.exceptions import GuestCapacityFullError, RecruitmentCandidateStateError, RetainerCapacityFullError


def test_split_candidates_by_capacity_splits_success_and_failed_lists():
    candidates = [1, 2, 3]

    success, failed = recruitment_finalize_helpers.split_candidates_by_capacity(candidates, available_slots=2)

    assert success == [1, 2]
    assert failed == [3]


def test_split_candidates_by_capacity_rejects_negative_slots():
    with pytest.raises(AssertionError, match="invalid recruitment available slots"):
        recruitment_finalize_helpers.split_candidates_by_capacity([1, 2, 3], available_slots=-1)


def test_build_guest_from_candidate_uses_custom_name_for_common_non_hermit():
    captured = {}
    candidate = SimpleNamespace(
        template=SimpleNamespace(is_hermit=False),
        rarity="gray",
        archetype="civil",
        display_name="候选甲",
    )

    result = recruitment_finalize_helpers.build_guest_from_candidate(
        candidate=candidate,
        manor="manor",
        rng=random.Random(1),
        create_guest_func=lambda **kwargs: captured.update(kwargs) or "guest",
        should_use_candidate_custom_name=lambda _candidate, _template: True,
    )

    assert result == "guest"
    assert captured["custom_name"] == "候选甲"


def test_ensure_guest_capacity_available_raises_when_full():
    manor = SimpleNamespace(guest_capacity=3, active_guest_count=3)

    with pytest.raises(GuestCapacityFullError):
        recruitment_finalize_helpers.ensure_guest_capacity_available(manor)


def test_remaining_guest_capacity_rejects_invalid_capacity():
    manor = SimpleNamespace(guest_capacity=-1, active_guest_count=0)

    with pytest.raises(AssertionError, match="invalid recruitment guest capacity"):
        recruitment_finalize_helpers.remaining_guest_capacity(manor)


def test_remaining_guest_capacity_clamps_over_capacity_and_rejects_negative_count():
    over_capacity_manor = SimpleNamespace(guest_capacity=2, active_guest_count=3)
    assert recruitment_finalize_helpers.remaining_guest_capacity(over_capacity_manor) == 0

    negative_count_manor = SimpleNamespace(guest_capacity=2, active_guest_count=-1)
    with pytest.raises(AssertionError, match="invalid recruitment guest occupancy"):
        recruitment_finalize_helpers.remaining_guest_capacity(negative_count_manor)


def test_validate_retainer_candidate_identity_rejects_missing_ids():
    with pytest.raises(RecruitmentCandidateStateError, match="候选门客不存在或已处理"):
        recruitment_finalize_helpers.validate_retainer_candidate_identity(SimpleNamespace(pk=None, manor_id=None))


def test_ensure_retainer_capacity_available_rejects_invalid_capacity_state():
    manor = SimpleNamespace(retainer_count=0, retainer_capacity=-1)

    with pytest.raises(AssertionError, match="invalid retainer capacity state"):
        recruitment_finalize_helpers.ensure_retainer_capacity_available(manor)


def test_increment_retainer_count_locked_adds_five_and_clamps_overflow():
    saved_fields: list[list[str]] = []

    class _DummyManor:
        def __init__(self, retainer_count: int, retainer_capacity: int) -> None:
            self.retainer_count = retainer_count
            self.retainer_capacity = retainer_capacity

        def save(self, *, update_fields: list[str]) -> None:
            saved_fields.append(list(update_fields))

    normal = _DummyManor(retainer_count=40, retainer_capacity=50)
    assert recruitment_finalize_helpers.increment_retainer_count_locked(normal) == 5
    assert normal.retainer_count == 45

    near_full = _DummyManor(retainer_count=47, retainer_capacity=50)
    assert recruitment_finalize_helpers.increment_retainer_count_locked(near_full) == 3
    assert near_full.retainer_count == 50
    assert saved_fields == [["retainer_count"], ["retainer_count"]]

    with pytest.raises(RetainerCapacityFullError, match="家丁房容量已满"):
        recruitment_finalize_helpers.ensure_retainer_capacity_available(
            SimpleNamespace(retainer_count=50, retainer_capacity=50)
        )
