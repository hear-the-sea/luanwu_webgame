"""验证各出征与报名界面按门客稀有度渲染文字与头像边框颜色。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from gameplay.models import (
    ArenaCoopEntry,
    ArenaCoopEntryGuest,
    ArenaCoopEvent,
    ArenaEntry,
    ArenaEntryGuest,
    ArenaTournament,
    ArenaWheelEntry,
    ArenaWheelEntryGuest,
    ArenaWheelEvent,
)
from gameplay.selectors.arena.registration import get_arena_registration_context
from gameplay.selectors.season_visuals import expedition_portraits
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestTemplate
from tests.test_season_rallies import army_payload, command
from tests.test_season_rallies import rally_world as _rally_world  # noqa: F401

pytestmark = pytest.mark.django_db


def _create_guest(manor, *, key: str, name: str, rarity: str, level: int = 30) -> Guest:
    template, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": name,
            "archetype": "military",
            "rarity": rarity,
        },
    )
    return Guest.objects.create(
        manor=manor,
        template=template,
        custom_name=name,
        level=level,
        force=180,
        intellect=140,
        defense_stat=150,
        agility=130,
    )


def test_raid_config_renders_guest_names_with_rarity_classes(manor_with_user, django_user_model):
    manor, client = manor_with_user
    target_user = django_user_model.objects.create_user(username="raid_rarity_target", password="pass123")
    target_manor = ensure_manor(target_user)
    manor.newbie_protection_until = None
    manor.save(update_fields=["newbie_protection_until"])
    target_manor.newbie_protection_until = None
    target_manor.save(update_fields=["newbie_protection_until"])

    _create_guest(manor, key="raid_rarity_orange", name="赤霄橙将", rarity=GuestRarity.ORANGE, level=60)
    _create_guest(manor, key="raid_rarity_purple", name="紫电谋士", rarity=GuestRarity.PURPLE, level=50)
    _create_guest(manor, key="raid_rarity_green", name="青衫侠客", rarity=GuestRarity.GREEN, level=40)

    response = client.get(reverse("gameplay:raid_config", kwargs={"target_id": target_manor.id}))
    assert response.status_code == 200
    body = response.content.decode("utf-8")

    assert '<span class="tw-guest-name-sm rarity-text-orange">赤霄橙将</span>' in body
    assert '<span class="tw-guest-name-sm rarity-text-purple">紫电谋士</span>' in body
    assert '<span class="tw-guest-name-sm rarity-text-green">青衫侠客</span>' in body


def test_arena_registration_selection_renders_rarity_classes_for_all_three_modes(manor_with_user):
    manor, client = manor_with_user
    manor.silver = 500000
    manor.save(update_fields=["silver"])

    _create_guest(manor, key="arena_sel_orange", name="演武橙侠", rarity=GuestRarity.ORANGE, level=55)
    _create_guest(manor, key="arena_sel_blue", name="演武蓝侠", rarity=GuestRarity.BLUE, level=45)

    response = client.get(reverse("gameplay:arena"))
    assert response.status_code == 200
    body = response.content.decode("utf-8")

    # 演武大会、围攻光明顶共斗、3v3 车轮战三处选人区均应渲染稀有度类名
    assert body.count('<span class="font-semibold rarity-text-orange">演武橙侠</span> 等级 55') == 3
    assert body.count('<span class="font-semibold rarity-text-blue">演武蓝侠</span> 等级 45') == 3


def test_arena_registration_active_entries_render_rarity_classes_without_template_n_plus_1(manor_with_user):
    manor, client = manor_with_user
    manor.silver = 500000
    manor.save(update_fields=["silver"])

    g_orange = _create_guest(manor, key="arena_act_orange", name="已报橙将", rarity=GuestRarity.ORANGE, level=70)
    g_purple = _create_guest(manor, key="arena_act_purple", name="已报紫将", rarity=GuestRarity.PURPLE, level=65)
    g_green = _create_guest(manor, key="arena_act_green", name="已报绿将", rarity=GuestRarity.GREEN, level=35)
    g_legacy = _create_guest(manor, key="arena_act_red", name="旧快照红将", rarity=GuestRarity.RED, level=42)

    tournament = ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING)
    tour_entry = ArenaEntry.objects.create(tournament=tournament, manor=manor)
    ArenaEntryGuest.objects.create(entry=tour_entry, guest=g_orange)

    coop_event = ArenaCoopEvent.objects.create(status=ArenaCoopEvent.Status.RECRUITING)
    coop_entry = ArenaCoopEntry.objects.create(event=coop_event, manor=manor, status=ArenaCoopEntry.Status.REGISTERED)
    ArenaCoopEntryGuest.objects.create(entry=coop_entry, guest=g_purple)

    wheel_event = ArenaWheelEvent.objects.create(status=ArenaWheelEvent.Status.RECRUITING)
    wheel_entry = ArenaWheelEntry.objects.create(
        event=wheel_event,
        manor=manor,
        status=ArenaWheelEntry.Status.REGISTERED,
    )
    ArenaWheelEntryGuest.objects.create(
        entry=wheel_entry,
        guest=g_green,
        slot_index=0,
        snapshot=build_entry_guest_snapshot(g_green),
    )
    legacy_snapshot = build_entry_guest_snapshot(g_legacy)
    legacy_snapshot.pop("rarity", None)
    ArenaWheelEntryGuest.objects.create(
        entry=wheel_entry,
        guest=g_legacy,
        slot_index=1,
        snapshot=legacy_snapshot,
    )

    # 验证 selector 已预加载 guest__template，读取 rarity 不再额外查表
    ctx = get_arena_registration_context(manor)
    with CaptureQueriesContext(connection) as captured:
        _ = [link.guest.template.rarity for link in ctx["active_entry"].entry_guests.all()]
        _ = [link.guest.template.rarity for link in ctx["arena_coop_active_entry"].entry_guests.all()]
        _ = [link.guest.template.rarity for link in ctx["arena_wheel_active_entry"].entry_guests.all()]
    assert len(captured.captured_queries) == 0

    response = client.get(reverse("gameplay:arena"))
    assert response.status_code == 200
    body = response.content.decode("utf-8")

    assert '<span class="font-semibold rarity-text-orange">已报橙将</span> 等级 70' in body
    assert '<span class="font-semibold rarity-text-purple">已报紫将</span> 等级 65' in body
    assert '<span class="font-semibold rarity-text-green">已报绿将</span> 等级 35' in body
    assert '<span class="font-semibold rarity-text-red">旧快照红将</span> 等级 42' in body


def test_season_dispatch_reservation_and_team_details_render_guest_rarity_colors(
    _rally_world, client, monkeypatch  # noqa: F811
):
    season, player, _clock = _rally_world
    monkeypatch.setattr("gameplay.views.season.season_gameplay_enabled", lambda: True)
    season.rules["campaign"]["playability"] = {
        "enabled": True,
        "reservation": {"maximum_hours": 24, "guest_limit": 3},
    }
    season.save(update_fields=["rules"])

    member, _initial_guests = player(count=1)
    # 准备不同稀有度的空闲门客（用于出征表单、预约参战、以及派出一支队伍验证我的队伍卡片）
    _create_guest(member.manor, key="season_rarity_orange", name="赛季橙侠", rarity=GuestRarity.ORANGE)
    _create_guest(member.manor, key="season_rarity_green", name="赛季绿侠", rarity=GuestRarity.GREEN)
    g_march_purple = _create_guest(member.manor, key="season_rarity_purple", name="远征紫将", rarity=GuestRarity.PURPLE)
    g_march_green = _create_guest(member.manor, key="season_rarity_green2", name="远征绿将", rarity=GuestRarity.GREEN)

    client.force_login(member.manor.user)

    # 1) 出征前页面：验证赛季出征表单（dispatch_form.html）与预约参战表单（reservation.html）
    before_resp = client.get(reverse("gameplay:season"), {"season_id": season.id})
    assert before_resp.status_code == 200
    before_body = before_resp.content.decode("utf-8")

    assert '<span class="season-guest-title"><strong class="rarity-text-orange">赛季橙侠</strong>' in before_body
    assert '<span class="season-guest-title"><strong class="rarity-text-green">赛季绿侠</strong>' in before_body
    assert '<span><strong class="rarity-text-orange">赛季橙侠</strong><small>血量' in before_body
    assert '<span><strong class="rarity-text-green">赛季绿侠</strong><small>血量' in before_body

    # 2) 派出一支队伍后页面：验证赛季“我的队伍”卡片（team_details.html）头像边框 + 门客名双着色
    command(member, "dispatch", army_payload([g_march_purple, g_march_green]))
    after_resp = client.get(reverse("gameplay:season"), {"season_id": season.id})
    assert after_resp.status_code == 200
    after_body = after_resp.content.decode("utf-8")

    assert "season-portrait--purple" in after_body
    assert "season-portrait--green" in after_body
    assert (
        '<span class="rarity-text-purple">远征紫将</span>、<span class="rarity-text-green">远征绿将</span>'
        in after_body
    )

    # 3) season-visual.css 包含绿色头像边框样式
    css_text = (Path(__file__).resolve().parents[1] / "static" / "css" / "season-visual.css").read_text(
        encoding="utf-8"
    )
    assert ".season-portrait--green" in css_text


def test_expedition_portraits_falls_back_to_snapshot_rarity():
    class DummyRun:
        lineup = {
            "guests": [
                {"guest_id": 999999, "display_name": "已离队紫将", "rarity": "purple", "avatar_url": ""},
                {"guest_id": 999998, "display_name": "无稀有度门客", "avatar_url": ""},
            ]
        }
        due_at = timezone.now() + timedelta(minutes=5)

    portraits = expedition_portraits(DummyRun(), {})
    assert portraits[0]["rarity_key"] == "purple"
    assert portraits[1]["rarity_key"] == "black"
