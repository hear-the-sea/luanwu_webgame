from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.exceptions import ActionPointsInsufficientError
from gameplay.models import MissionTemplate
from gameplay.services.action_points import (
    ACTION_POINT_EXPEDITION_COST,
    ACTION_POINT_MISSION_COST,
    ACTION_POINTS_MAX,
    consume_action_points_for_expedition,
    consume_action_points_for_mission,
    get_current_action_points,
    restore_action_points,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions import launch_mission
from guests.models import Guest, GuestStatus, GuestTemplate

pytestmark = pytest.mark.django_db


def test_get_current_action_points_caps_recovery_at_max(django_user_model):
    user = django_user_model.objects.create_user(username="ap_recovery_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = ACTION_POINTS_MAX - 3
    manor.action_points_updated_at = now - timedelta(minutes=3)
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    assert get_current_action_points(manor, now=now) == ACTION_POINTS_MAX


def test_consume_action_points_for_expedition_deducts_after_recovery(django_user_model):
    user = django_user_model.objects.create_user(username="ap_consume_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = 8
    manor.action_points_updated_at = now - timedelta(minutes=2)
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    remaining = consume_action_points_for_expedition(manor, now=now)

    assert remaining == 0
    manor.refresh_from_db()
    assert manor.action_points == 0
    assert manor.action_points_updated_at == now


def test_consume_action_points_preserves_partial_recovery_progress(django_user_model):
    user = django_user_model.objects.create_user(username="ap_partial_progress_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    original_updated_at = now - timedelta(seconds=179)
    manor.action_points = 8
    manor.action_points_updated_at = original_updated_at
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    remaining = consume_action_points_for_expedition(manor, now=now)

    assert remaining == 0
    manor.refresh_from_db()
    assert manor.action_points == 0
    assert manor.action_points_updated_at == original_updated_at + timedelta(seconds=120)
    assert get_current_action_points(manor, now=now + timedelta(seconds=1)) == 1


def test_consume_action_points_for_expedition_rejects_when_insufficient(django_user_model):
    user = django_user_model.objects.create_user(username="ap_insufficient_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = ACTION_POINT_EXPEDITION_COST - 1
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    with pytest.raises(ActionPointsInsufficientError, match="行动力不足"):
        consume_action_points_for_expedition(manor, now=now)

    manor.refresh_from_db()
    assert manor.action_points == ACTION_POINT_EXPEDITION_COST - 1


def test_restore_action_points_caps_at_maximum(django_user_model):
    user = django_user_model.objects.create_user(username="ap_restore_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = ACTION_POINTS_MAX - 50
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    restored = restore_action_points(manor, 200, now=now)

    assert restored == ACTION_POINTS_MAX
    manor.refresh_from_db()
    assert manor.action_points == ACTION_POINTS_MAX
    assert manor.action_points_updated_at == now


def test_consume_action_points_for_mission_uses_20_and_rejects_below_20(django_user_model):
    assert ACTION_POINT_MISSION_COST == 20
    user = django_user_model.objects.create_user(username="ap_mission_unit_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = ACTION_POINT_MISSION_COST - 1
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    with pytest.raises(ActionPointsInsufficientError, match="20 点行动力"):
        consume_action_points_for_mission(manor, now=now)

    manor.refresh_from_db()
    assert manor.action_points == ACTION_POINT_MISSION_COST - 1

    manor.action_points = 50
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    remaining = consume_action_points_for_mission(manor, now=now)
    assert remaining == 30
    manor.refresh_from_db()
    assert manor.action_points == 30


def test_launch_mission_consumes_20_action_points_and_guide_documents_rules(client, django_user_model):
    user = django_user_model.objects.create_user(username="ap_mission_launch_user", password="pass12345")
    manor = ensure_manor(user)
    now = timezone.now()

    hero_tpl = GuestTemplate.objects.create(
        key="ap_test_hero",
        name="测试侠客",
        archetype="military",
        rarity="blue",
        base_attack=50,
        base_intellect=30,
        base_defense=30,
        base_agility=30,
        base_luck=20,
        base_hp=500,
    )
    enemy_tpl = GuestTemplate.objects.create(
        key="ap_test_enemy",
        name="山贼甲",
        archetype="military",
        rarity="gray",
        base_attack=10,
        base_intellect=10,
        base_defense=10,
        base_agility=10,
        base_luck=10,
        base_hp=100,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=hero_tpl,
        level=10,
        force=50,
        intellect=30,
        defense_stat=30,
        agility=30,
        luck=20,
        current_hp=500,
        status=GuestStatus.IDLE,
    )
    mission = MissionTemplate.objects.create(
        key="ap_cost_test_mission",
        name="行动力校验任务",
        description="校验单次任务消耗20点行动力",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
        guest_only=True,
        base_travel_time=60,
        daily_limit=5,
        enemy_guests=[enemy_tpl.key],
        enemy_troops={},
    )

    manor.action_points = 19
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])
    with pytest.raises(ActionPointsInsufficientError, match="20 点行动力"):
        launch_mission(manor, mission, [guest.pk], {})

    manor.action_points = 100
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])
    launch_mission(manor, mission, [guest.pk], {})
    manor.refresh_from_db()
    assert manor.action_points == 80

    client.force_login(user)
    task_resp = client.get(reverse("gameplay:tasks"), {"mission": mission.key})
    assert task_resp.status_code == 200
    assert "消耗 20 行动力" in task_resp.content.decode("utf-8")

    guide_resp = client.get(reverse("gameplay:guide"))
    assert guide_resp.status_code == 200
    guide_html = guide_resp.content.decode("utf-8")
    assert "行动力消耗一览与扣费规则" in guide_html
    assert "每次 20 点" in guide_html
    assert "个人任务（含初/中/高/系列/防守及个人帮会任务）" in guide_html
