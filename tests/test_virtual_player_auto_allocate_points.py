from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from gameplay.models import BotProfile
from gameplay.services.manor.core import get_manor
from guests.models import Guest, GuestArchetype, GuestRarity, GuestTemplate
from guests.services.training import auto_allocate_bot_manor_guest_points_locked, finalize_guest_training


def _create_template(key: str, archetype: str) -> GuestTemplate:
    template, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": key,
            "archetype": archetype,
            "rarity": GuestRarity.BLUE,
            "base_attack": 20,
            "base_intellect": 20,
            "base_defense": 15,
            "base_agility": 15,
            "base_luck": 10,
            "base_hp": 1500,
        },
    )
    return template


@pytest.mark.django_db
def test_finalize_guest_training_auto_allocates_for_virtual_player_only(django_user_model):
    now = timezone.now()
    bot_user = django_user_model.objects.create_user(username="vp_alloc_bot", password="password123")
    bot_manor = get_manor(bot_user)
    BotProfile.objects.create(
        manor=bot_manor,
        archetype=BotProfile.Archetype.DOJO,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        growth_seed=101,
        growth_stage=5,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    human_user = django_user_model.objects.create_user(username="vp_alloc_human", password="password123")
    human_manor = get_manor(human_user)

    tpl = _create_template("vp_alloc_mil", GuestArchetype.MILITARY)
    bot_guest = Guest.objects.create(
        manor=bot_manor,
        template=tpl,
        level=10,
        force=40,
        intellect=20,
        defense_stat=20,
        agility=20,
        attribute_points=5,
        training_target_level=11,
        training_complete_at=now - timedelta(seconds=5),
    )
    human_guest = Guest.objects.create(
        manor=human_manor,
        template=tpl,
        level=10,
        force=40,
        intellect=20,
        defense_stat=20,
        agility=20,
        attribute_points=5,
        training_target_level=11,
        training_complete_at=now - timedelta(seconds=5),
    )

    assert finalize_guest_training(bot_guest, now=now) is True
    assert finalize_guest_training(human_guest, now=now) is True

    bot_guest.refresh_from_db()
    human_guest.refresh_from_db()

    assert bot_guest.level == 11
    assert bot_guest.attribute_points == 0
    assert bot_guest.allocated_force > 0

    assert human_guest.level == 11
    assert human_guest.attribute_points >= 6
    assert human_guest.allocated_force == 0


@pytest.mark.django_db
def test_auto_allocate_bot_manor_guest_points_clears_backlog(django_user_model):
    user = django_user_model.objects.create_user(username="vp_backlog_bot", password="password123")
    manor = get_manor(user)
    tpl = _create_template("vp_alloc_civ", GuestArchetype.CIVIL)
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=55,
        force=20,
        intellect=80,
        defense_stat=40,
        agility=40,
        attribute_points=30,
    )

    from django.db import transaction

    with transaction.atomic():
        updated = auto_allocate_bot_manor_guest_points_locked(manor)

    guest.refresh_from_db()
    assert updated == 1
    assert guest.attribute_points == 0
    assert guest.allocated_agility > 0 or guest.allocated_intellect > 0
    assert guest.allocated_agility + guest.allocated_intellect == 30
