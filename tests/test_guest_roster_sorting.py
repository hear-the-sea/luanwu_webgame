"""门客名册 6 维排序（稀有度/武力/智力/防御/敏捷/获得时间）与视图回归测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate
from guests.query_utils import DEFAULT_GUEST_ROSTER_ORDER, DEFAULT_GUEST_ROSTER_SORT, normalize_guest_roster_sort


def test_normalize_guest_roster_sort_falls_back_for_invalid_inputs() -> None:
    assert normalize_guest_roster_sort(None, None) == (DEFAULT_GUEST_ROSTER_SORT, DEFAULT_GUEST_ROSTER_ORDER)
    assert normalize_guest_roster_sort("unknown_col", "sideways") == ("rarity", "desc")
    assert normalize_guest_roster_sort("INTELLECT", "ASC") == ("intellect", "asc")
    assert normalize_guest_roster_sort("created_at", "desc") == ("created_at", "desc")


@pytest.mark.django_db
def test_guest_roster_supports_all_six_sort_dimensions_and_directions(django_user_model, client) -> None:
    user = django_user_model.objects.create_user(username="roster_sort_tester", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()

    tpl_green, _ = GuestTemplate.objects.update_or_create(
        key="sort_test_green",
        defaults={"name": "绿将甲", "rarity": GuestRarity.GREEN, "archetype": "military"},
    )
    tpl_blue, _ = GuestTemplate.objects.update_or_create(
        key="sort_test_blue",
        defaults={"name": "蓝谋乙", "rarity": GuestRarity.BLUE, "archetype": "civil"},
    )
    tpl_purple, _ = GuestTemplate.objects.update_or_create(
        key="sort_test_purple",
        defaults={"name": "紫盾丙", "rarity": GuestRarity.PURPLE, "archetype": "military"},
    )
    tpl_orange, _ = GuestTemplate.objects.update_or_create(
        key="sort_test_orange",
        defaults={"name": "橙影丁", "rarity": GuestRarity.ORANGE, "archetype": "civil"},
    )

    g_green = Guest.objects.create(
        manor=manor,
        template=tpl_green,
        level=40,
        force=420,
        intellect=90,
        defense_stat=150,
        agility=110,
        status=GuestStatus.IDLE,
    )
    g_blue = Guest.objects.create(
        manor=manor,
        template=tpl_blue,
        level=35,
        force=100,
        intellect=480,
        defense_stat=130,
        agility=140,
        status=GuestStatus.IDLE,
    )
    g_purple = Guest.objects.create(
        manor=manor,
        template=tpl_purple,
        level=50,
        force=260,
        intellect=200,
        defense_stat=460,
        agility=95,
        status=GuestStatus.IDLE,
    )
    g_orange = Guest.objects.create(
        manor=manor,
        template=tpl_orange,
        level=20,
        force=180,
        intellect=310,
        defense_stat=190,
        agility=510,
        status=GuestStatus.IDLE,
    )

    # 设定差异化的获得时间：蓝最早 -> 橙 -> 绿 -> 紫最新
    Guest.objects.filter(pk=g_blue.pk).update(created_at=now - timedelta(days=10))
    Guest.objects.filter(pk=g_orange.pk).update(created_at=now - timedelta(days=5))
    Guest.objects.filter(pk=g_green.pk).update(created_at=now - timedelta(days=2))
    Guest.objects.filter(pk=g_purple.pk).update(created_at=now - timedelta(hours=1))

    client.force_login(user)
    url = reverse("guests:roster")

    expected_cases = [
        ("", "", [g_orange.pk, g_purple.pk, g_blue.pk, g_green.pk], "rarity", "desc", ""),
        ("rarity", "asc", [g_green.pk, g_blue.pk, g_purple.pk, g_orange.pk], "rarity", "asc", ""),
        ("force", "desc", [g_green.pk, g_purple.pk, g_orange.pk, g_blue.pk], "force", "desc", "武力 420"),
        ("force", "asc", [g_blue.pk, g_orange.pk, g_purple.pk, g_green.pk], "force", "asc", "武力 100"),
        ("intellect", "desc", [g_blue.pk, g_orange.pk, g_purple.pk, g_green.pk], "intellect", "desc", "智力 480"),
        ("intellect", "asc", [g_green.pk, g_purple.pk, g_orange.pk, g_blue.pk], "intellect", "asc", "智力 90"),
        ("defense", "desc", [g_purple.pk, g_orange.pk, g_green.pk, g_blue.pk], "defense", "desc", "防御 460"),
        ("defense", "asc", [g_blue.pk, g_green.pk, g_orange.pk, g_purple.pk], "defense", "asc", "防御 130"),
        ("agility", "desc", [g_orange.pk, g_blue.pk, g_green.pk, g_purple.pk], "agility", "desc", "敏捷 510"),
        ("agility", "asc", [g_purple.pk, g_green.pk, g_blue.pk, g_orange.pk], "agility", "asc", "敏捷 95"),
        ("created_at", "desc", [g_purple.pk, g_green.pk, g_orange.pk, g_blue.pk], "created_at", "desc", "获得 "),
        ("created_at", "asc", [g_blue.pk, g_orange.pk, g_green.pk, g_purple.pk], "created_at", "asc", "获得 "),
        ("invalid_key", "bad_dir", [g_orange.pk, g_purple.pk, g_blue.pk, g_green.pk], "rarity", "desc", ""),
    ]

    for sort_param, order_param, expected_ids, resolved_sort, resolved_order, metric_prefix in expected_cases:
        params = {}
        if sort_param:
            params["sort"] = sort_param
        if order_param:
            params["order"] = order_param
        resp = client.get(url, params)
        assert resp.status_code == 200
        actual_ids = [guest.pk for guest in resp.context["guests"]]
        assert actual_ids == expected_ids, (sort_param, order_param)
        assert resp.context["sort_by"] == resolved_sort
        assert resp.context["sort_order"] == resolved_order

        # 验证当前选中排序芯片与下一次点击切换方向链接
        active_opts = [opt for opt in resp.context["sort_options"] if opt["active"]]
        assert len(active_opts) == 1
        assert active_opts[0]["key"] == resolved_sort
        expected_next = "asc" if resolved_order == "desc" else "desc"
        assert active_opts[0]["next_order"] == expected_next
        assert active_opts[0]["url"] == f"?sort={resolved_sort}&order={expected_next}"

        content = resp.content.decode("utf-8")
        assert "当前门客数量：" not in content
        assert "排序（共4名）：" in content
        if metric_prefix:
            assert metric_prefix in content
            assert resp.context["guests_with_salary"][0]["sort_metric"].startswith(metric_prefix)
        else:
            assert resp.context["guests_with_salary"][0]["sort_metric"] == ""
