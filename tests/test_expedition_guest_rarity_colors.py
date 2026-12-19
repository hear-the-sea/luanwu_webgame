"""验证各出征与报名界面按门客稀有度渲染文字与头像边框颜色。"""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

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
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestTemplate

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
