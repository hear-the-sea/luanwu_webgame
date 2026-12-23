from __future__ import annotations

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.management import call_command

from gameplay.admin.buildings import WorkTemplateAdmin
from gameplay.models import WorkTemplate

EXPECTED_WORK_REQUIREMENTS = {
    "jiulou": (3, 0, 0, 0, 30),
    "yiguan": (5, 0, 45, 0, 0),
    "yizhan": (7, 0, 0, 0, 42),
    "shuyuan": (9, 0, 60, 0, 0),
    "chaguan": (11, 0, 70, 0, 0),
    "matou": (13, 80, 0, 0, 0),
    "wuguan": (20, 120, 0, 0, 0),
    "shanghang": (25, 0, 125, 0, 0),
    "guanfu": (20, 0, 110, 0, 70),
    "qianzhuang": (25, 0, 130, 100, 0),
    "biaoju": (45, 210, 0, 120, 0),
    "jingwumeng": (50, 230, 0, 0, 120),
    "shenfengyi": (45, 0, 0, 130, 180),
    "guozijian": (50, 0, 220, 0, 100),
}


@pytest.mark.django_db
def test_seed_work_templates_uses_official_attribute_requirements():
    WorkTemplate.objects.all().delete()

    call_command("seed_work_templates", verbosity=0)

    actual = {
        work.key: (
            work.required_level,
            work.required_force,
            work.required_intellect,
            work.required_defense,
            work.required_agility,
        )
        for work in WorkTemplate.objects.all()
    }
    assert actual == EXPECTED_WORK_REQUIREMENTS


@pytest.mark.django_db
def test_seed_work_template_descriptions_explain_relevant_duties():
    WorkTemplate.objects.all().delete()
    call_command("seed_work_templates", verbosity=0)

    descriptions = dict(WorkTemplate.objects.values_list("key", "description"))
    assert "跑堂" in descriptions["jiulou"]
    assert "辨药" in descriptions["yiguan"]
    assert "押库" in descriptions["qianzhuang"]
    assert "急递" in descriptions["shenfengyi"]
    assert "校勘" in descriptions["guozijian"]


@pytest.mark.django_db
def test_reload_work_templates_preserves_existing_assignment_and_custom_templates(manor_with_user):
    from django.utils import timezone

    from gameplay.models import WorkAssignment
    from guests.models import Guest, GuestTemplate

    manor, _ = manor_with_user
    work, _ = WorkTemplate.objects.update_or_create(key="jiulou", defaults={"name": "旧酒楼", "required_level": 99})
    custom = WorkTemplate.objects.create(key="custom_release_work", name="自定义工作", required_level=88)
    guest = Guest.objects.create(
        manor=manor, template=GuestTemplate.objects.create(key="work_reload_guest", name="测试门客")
    )
    assignment = WorkAssignment.objects.create(
        manor=manor, guest=guest, work_template=work, complete_at=timezone.now() + timezone.timedelta(hours=1)
    )

    call_command("seed_work_templates", update_existing=True, verbosity=0)
    call_command("seed_work_templates", update_existing=True, verbosity=0)

    work.refresh_from_db()
    assignment.refresh_from_db()
    custom.refresh_from_db()
    assert work.name == "酒楼" and work.required_level == 3
    assert assignment.work_template_id == work.pk
    assert assignment.status == WorkAssignment.Status.WORKING
    assert custom.name == "自定义工作" and custom.required_level == 88
    assert WorkTemplate.objects.filter(key__in=EXPECTED_WORK_REQUIREMENTS).count() == 14


def test_work_template_admin_lists_all_attribute_requirements():
    work_admin = WorkTemplateAdmin(WorkTemplate, AdminSite())

    assert work_admin.list_display == (
        "name",
        "tier",
        "required_level",
        "required_force",
        "required_intellect",
        "required_defense",
        "required_agility",
        "reward_silver",
        "work_duration",
        "display_order",
    )


@pytest.mark.django_db
def test_seed_work_templates_rebalanced_rewards_and_monotonic_efficiency():
    from gameplay.services.work import WORK_TIER_ACTION_POINT_COSTS

    assert WORK_TIER_ACTION_POINT_COSTS == {
        "junior": 10,
        "intermediate": 15,
        "senior": 20,
    }

    expected_rewards = {
        "jiulou": 1500,
        "yiguan": 2100,
        "yizhan": 2700,
        "shuyuan": 3300,
        "chaguan": 3900,
        "matou": 4500,
        "wuguan": 7500,
        "shanghang": 9000,
        "guanfu": 10500,
        "qianzhuang": 12000,
        "biaoju": 16000,
        "jingwumeng": 19000,
        "shenfengyi": 22000,
        "guozijian": 25000,
    }

    WorkTemplate.objects.all().delete()
    call_command("seed_work_templates", verbosity=0)

    tier_order = {"junior": 0, "intermediate": 1, "senior": 2}
    works = sorted(
        WorkTemplate.objects.all(),
        key=lambda work: (tier_order[work.tier], work.display_order),
    )
    assert {work.key: work.reward_silver for work in works} == expected_rewards

    prev_hourly = 0.0
    prev_per_ap = 0.0
    for work in works:
        hours = work.work_duration / 3600
        ap_cost = WORK_TIER_ACTION_POINT_COSTS[work.tier]
        hourly = work.reward_silver / hours
        per_ap = work.reward_silver / ap_cost
        assert hourly >= prev_hourly, work.key
        assert per_ap >= prev_per_ap, work.key
        prev_hourly = hourly
        prev_per_ap = per_ap


@pytest.mark.django_db
def test_work_reward_rebalance_migration_updates_and_reverts():
    from importlib import import_module

    from django.apps import apps

    from gameplay.models import ItemTemplate

    migration = import_module("gameplay.migrations.0402_rebalance_work_rewards_and_chest_prices")
    work, _ = WorkTemplate.objects.update_or_create(key="matou", defaults={"name": "码头", "reward_silver": 3500})
    small_chest, _ = ItemTemplate.objects.update_or_create(
        key="work_chest_small", defaults={"name": "打工宝箱（小）", "price": 5000}
    )
    medium_chest, _ = ItemTemplate.objects.update_or_create(
        key="work_chest_medium", defaults={"name": "打工宝箱（中）", "price": 15000}
    )

    migration.apply_rebalance(apps, None)
    work.refresh_from_db()
    small_chest.refresh_from_db()
    medium_chest.refresh_from_db()
    assert work.reward_silver == 4500
    assert small_chest.price == 8000
    assert medium_chest.price == 18000

    migration.revert_rebalance(apps, None)
    work.refresh_from_db()
    small_chest.refresh_from_db()
    medium_chest.refresh_from_db()
    assert work.reward_silver == 3500
    assert small_chest.price == 5000
    assert medium_chest.price == 15000
