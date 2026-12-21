from datetime import timedelta

import pytest
from django.utils import timezone

from core.config import GUEST
from core.exceptions import GuestTrainingUnavailableError
from gameplay.services.manor.core import ensure_manor
from guests.growth_rules import RARITY_SKILL_POINT_GAINS
from guests.models import RecruitmentPool
from guests.services.recruitment import recruit_guest
from guests.services.recruitment_guests import finalize_candidate
from guests.services.training import (
    ensure_auto_training,
    finalize_guest_training,
    reduce_training_time,
    reduce_training_time_for_guest,
)
from guests.training_runtime import ensure_training_timer as ensure_training_timer_runtime
from guests.utils.training_calculator import get_training_duration
from guests.utils.training_timer import ensure_training_timer, remaining_training_seconds


def _bootstrap_guest(django_user_model):
    user = django_user_model.objects.create_user(username="player_timer", password="pass123")
    manor = ensure_manor(user)
    manor.grain = manor.silver = 5000
    manor.save()
    pool = RecruitmentPool.objects.get(key="cunmu")
    candidate = recruit_guest(manor, pool, seed=1)[0]
    guest = finalize_candidate(candidate)
    return guest


def test_ensure_training_timer_refreshes_after_finalization():
    class GuestStub:
        level = 1
        training_complete_at = "expired"
        refreshed = False

        def refresh_from_db(self):
            self.refreshed = True
            self.level = 2
            self.training_complete_at = "next"

    guest = GuestStub()
    finalize_calls = []

    def finalize(_guest, *, now):
        finalize_calls.append(now)
        return True

    def unexpected_auto_training(_guest):
        raise AssertionError("the refreshed timer should already be present")

    assert (
        ensure_training_timer_runtime(
            guest,
            now="now",
            finalize_guest_training_func=finalize,
            ensure_auto_training_func=unexpected_auto_training,
        )
        is True
    )
    assert finalize_calls == ["now"]
    assert guest.refreshed is True
    assert guest.training_complete_at == "next"


@pytest.mark.django_db
def test_ensure_training_timer_creates_timer(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    guest.training_complete_at = None
    guest.training_target_level = 0
    guest.save(update_fields=["training_complete_at", "training_target_level"])

    assert ensure_training_timer(guest) is True
    guest.refresh_from_db()
    assert guest.training_complete_at is not None
    assert remaining_training_seconds(guest) > 0


@pytest.mark.django_db
def test_reduce_training_time_for_guest_levels_up(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    ensure_auto_training(guest)
    guest.refresh_from_db()
    guest.training_complete_at = timezone.now() + timezone.timedelta(seconds=5)
    guest.training_target_level = guest.level + 1
    guest.save(update_fields=["training_complete_at", "training_target_level"])

    result = reduce_training_time_for_guest(guest, seconds=10)
    guest.refresh_from_db()

    assert guest.level >= 2
    assert result["applied_levels"] >= 1
    assert result["time_reduced"] > 0


@pytest.mark.django_db
def test_reduce_training_time_rejects_when_no_eligible_guests(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    guest.level = 100
    guest.status = "idle"
    guest.training_complete_at = None
    guest.training_target_level = 0
    guest.save(update_fields=["level", "status", "training_complete_at", "training_target_level"])

    with pytest.raises(GuestTrainingUnavailableError, match="当前没有可缩减训练时间的空闲未满级门客"):
        reduce_training_time(guest.manor, seconds=10)


@pytest.mark.django_db
def test_reduce_training_time_rejects_non_positive_seconds(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)

    with pytest.raises(AssertionError, match="invalid guest training seconds"):
        reduce_training_time(guest.manor, seconds=0)


@pytest.mark.django_db
def test_reduce_training_time_for_guest_rejects_non_positive_seconds(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)

    with pytest.raises(AssertionError, match="invalid guest training seconds"):
        reduce_training_time_for_guest(guest, seconds=0)


@pytest.mark.django_db
def test_reduce_training_time_for_guest_anchors_next_level_at_current_time(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    fixed_now = timezone.now()
    guest.level = 1
    guest.training_target_level = 2
    guest.training_complete_at = fixed_now + timedelta(seconds=100)
    guest.save(update_fields=["level", "training_target_level", "training_complete_at"])

    guest.level = 2
    level_2_duration = get_training_duration(guest, levels=1)
    guest.level = 3
    level_3_duration = get_training_duration(guest, levels=1)
    guest.refresh_from_db()

    speedup_seconds = 100 + level_2_duration + 50
    result = reduce_training_time_for_guest(guest, seconds=speedup_seconds, now=fixed_now)
    guest.refresh_from_db()

    assert guest.level == 3
    assert guest.training_target_level == 4
    assert result["time_reduced"] == speedup_seconds
    assert guest.training_complete_at == fixed_now + timedelta(seconds=level_3_duration - 50)
    assert result["next_eta"] == guest.training_complete_at


@pytest.mark.django_db
def test_reduce_training_time_batch_anchors_next_level_at_current_time(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    fixed_now = timezone.now()
    guest.level = 1
    guest.training_target_level = 2
    guest.training_complete_at = fixed_now + timedelta(seconds=100)
    guest.save(update_fields=["level", "training_target_level", "training_complete_at"])

    guest.level = 2
    level_2_duration = get_training_duration(guest, levels=1)
    guest.refresh_from_db()

    result = reduce_training_time(guest.manor, seconds=150, now=fixed_now)
    guest.refresh_from_db()

    assert guest.level == 2
    assert result["time_reduced"] == 150
    assert guest.training_complete_at == fixed_now + timedelta(seconds=level_2_duration - 50)


@pytest.mark.django_db
def test_finalize_guest_training_respects_next_timer_now(game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    anchor_now = timezone.now()
    future_eta = anchor_now + timedelta(seconds=600)
    guest.level = 1
    guest.training_target_level = 2
    guest.training_complete_at = future_eta
    guest.save(update_fields=["level", "training_target_level", "training_complete_at"])

    guest.level = 2
    level_2_duration = get_training_duration(guest, levels=1)
    guest.refresh_from_db()

    assert finalize_guest_training(guest, now=future_eta, next_timer_now=anchor_now) is True
    guest.refresh_from_db()
    assert guest.level == 2
    assert guest.training_complete_at == anchor_now + timedelta(seconds=level_2_duration)


@pytest.mark.django_db
def test_finalize_guest_training_clamps_target_level_at_max_level(monkeypatch, game_data, django_user_model):
    guest = _bootstrap_guest(django_user_model)
    now = timezone.now()
    max_level = int(GUEST.MAX_LEVEL)
    guest.level = max_level - 1
    guest.attribute_points = 0
    guest.training_target_level = max_level + 5
    guest.training_complete_at = now - timedelta(seconds=1)
    guest.save(update_fields=["level", "attribute_points", "training_target_level", "training_complete_at"])

    from guests.growth_engine import apply_training_completion as real_apply_training_completion

    observed_levels: list[int] = []
    monkeypatch.setattr(
        "guests.services.training.apply_training_completion",
        lambda target_guest, *, levels_gained: real_apply_training_completion(
            target_guest,
            levels_gained=levels_gained,
            allocate_level_up_attributes_func=lambda _guest, levels=1, _rng=None: (
                observed_levels.append(levels) or {"force": levels, "intellect": 0, "defense": 0, "agility": 0}
            ),
        ),
    )

    assert finalize_guest_training(guest, now=now) is True
    guest.refresh_from_db()

    assert guest.level == max_level
    assert guest.training_complete_at is None
    assert guest.training_target_level == 0
    assert observed_levels == [1]
    assert guest.attribute_points == RARITY_SKILL_POINT_GAINS.get(guest.rarity, 1)
