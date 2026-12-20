from __future__ import annotations

from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from gameplay.models import (
    Building,
    BuildingType,
    EquipmentProduction,
    HorseProduction,
    ItemTemplate,
    LivestockProduction,
    Message,
    PlayerTechnology,
    SmeltingProduction,
    TroopRecruitment,
    WorkAssignment,
    WorkTemplate,
)
from gameplay.selectors.home import get_home_context
from gameplay.services.chat import normalize_world_chat_text, unescape_legacy_world_chat_text
from gameplay.services.inventory.core import add_item_to_inventory
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestStatus, GuestTemplate

pytestmark = pytest.mark.django_db


def test_world_chat_plain_text_normalization_and_legacy_unescape():
    raw = "  <script>alert('x')</script> & \"quote\"\x01\r\n\r\n\r\n\r\nend  "
    normalized = normalize_world_chat_text(raw)
    assert normalized == "<script>alert('x')</script> & \"quote\"\n\n\nend"
    assert unescape_legacy_world_chat_text("&lt;b&gt;hi&lt;/b&gt; &amp; &#x27;ok&#x27;") == "<b>hi</b> & 'ok'"
    assert unescape_legacy_world_chat_text("纯文本无实体") == "纯文本无实体"


def test_chat_trumpet_count_pin_and_unified_title_without_core_resource_bar(django_user_model, client):
    user = django_user_model.objects.create_user(username="ux_topbar_user", password="pass12345")
    manor = ensure_manor(user)
    trumpet_tpl, _ = ItemTemplate.objects.get_or_create(key="small_trumpet", defaults={"name": "小喇叭"})
    add_item_to_inventory(manor, trumpet_tpl.key, 7)
    client.force_login(user)

    req = RequestFactory().get(reverse("gameplay:messages"))
    req.user = user
    from gameplay.context_processors import notifications

    ctx = notifications(req)
    assert ctx["chat_trumpet_count"] == 7
    assert "show_core_resource_bar" not in ctx

    resp = client.get(reverse("gameplay:messages"))
    html = resp.content.decode("utf-8")
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find(id="core-resource-bar") is None
    assert soup.select_one("#chat-widget")["data-trumpet-count"] == "7"
    assert soup.select_one("#chat-trumpet-count").get_text(strip=True) == "7"
    assert soup.find(id="chat-pin") is not None
    assert soup.find("title").get_text(strip=True) == "春秋乱世庄园主"

    home_resp = client.get(reverse("home"))
    home_soup = BeautifulSoup(home_resp.content.decode("utf-8"), "html.parser")
    assert home_soup.find(id="core-resource-bar") is None
    assert home_soup.find("title").get_text(strip=True) == "春秋乱世庄园主"


def test_home_alerts_queues_and_upgrade_speedup_triggers(django_user_model, client):
    user = django_user_model.objects.create_user(username="ux_home_user", password="pass12345")
    manor = ensure_manor(user)
    manor.silver = 0
    manor.grain = 0
    manor.grain_deficit_seconds = 600
    manor.silver_deficit_seconds = 600
    manor.save(update_fields=["silver", "grain", "grain_deficit_seconds", "silver_deficit_seconds"])

    guest_tpl = GuestTemplate.objects.create(key="ux_guest_tpl", name="张仲", rarity="green")
    guest = Guest.objects.create(
        manor=manor,
        template=guest_tpl,
        level=1,
        status=GuestStatus.INJURED,
        current_hp=10,
    )
    work_tpl = WorkTemplate.objects.create(
        key="ux_work_tpl",
        name="账房抄书",
        tier="junior",
        work_duration=3600,
        reward_silver=100,
    )
    now = timezone.now()
    WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.WORKING,
        complete_at=now + timedelta(hours=1),
    )
    WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=WorkTemplate.objects.create(
            key="ux_work_done",
            name="城门守夜",
            tier="junior",
            work_duration=3600,
            reward_silver=120,
        ),
        status=WorkAssignment.Status.COMPLETED,
        complete_at=now - timedelta(minutes=10),
        reward_claimed=False,
    )
    TroopRecruitment.objects.create(
        manor=manor,
        troop_key="ux_recruit_key",
        troop_name="长枪手",
        quantity=10,
        equipment_costs={},
        retainer_cost=10,
        base_duration=3600,
        actual_duration=3600,
        status=TroopRecruitment.Status.RECRUITING,
        complete_at=now + timedelta(minutes=30),
    )
    HorseProduction.objects.create(
        manor=manor,
        horse_key="ux_horse",
        horse_name="良驹",
        quantity=2,
        grain_cost=100,
        base_duration=3600,
        actual_duration=3600,
        status=HorseProduction.Status.PRODUCING,
        complete_at=now + timedelta(minutes=20),
    )
    LivestockProduction.objects.create(
        manor=manor,
        livestock_key="ux_cow",
        livestock_name="耕牛",
        quantity=3,
        grain_cost=100,
        base_duration=3600,
        actual_duration=3600,
        status=LivestockProduction.Status.PRODUCING,
        complete_at=now + timedelta(minutes=25),
    )
    SmeltingProduction.objects.create(
        manor=manor,
        metal_key="ux_iron",
        metal_name="精铁",
        quantity=4,
        base_duration=3600,
        actual_duration=3600,
        status=SmeltingProduction.Status.PRODUCING,
        complete_at=now + timedelta(minutes=35),
    )
    EquipmentProduction.objects.create(
        manor=manor,
        equipment_key="ux_sword",
        equipment_name="铁剑",
        quantity=1,
        base_duration=3600,
        actual_duration=3600,
        status=EquipmentProduction.Status.FORGING,
        complete_at=now + timedelta(minutes=40),
    )
    Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="门客归还通知",
        attachments={
            "guest_return": {
                "prisoner_id": 123,
                "guest_name": "归还门客",
                "level": 3,
                "expires_at": (now + timedelta(hours=10)).isoformat(),
                "expired": False,
            }
        },
        is_claimed=False,
    )
    btype = BuildingType.objects.create(key="ux_farm", name="试验农田", category="resource", resource_type="grain")
    building = Building.objects.create(
        manor=manor,
        building_type=btype,
        level=2,
        is_upgrading=True,
        upgrade_complete_at=now + timedelta(hours=2),
    )
    tech, _ = PlayerTechnology.objects.update_or_create(
        manor=manor,
        tech_key="architecture",
        defaults={
            "level": 1,
            "is_upgrading": True,
            "upgrade_complete_at": now + timedelta(hours=3),
        },
    )
    speedup_tpl, _ = ItemTemplate.objects.get_or_create(
        key="upgrade_speedup_card",
        defaults={"name": "建筑科技加速卡"},
    )
    add_item_to_inventory(manor, speedup_tpl.key, 5)

    ctx = get_home_context(manor)
    assert "landing_alerts" not in ctx
    assert "upgrade_speedup" not in ctx
    assert len(ctx["active_work_assignments"]) == 1
    assert len(ctx["active_troop_recruitments"]) == 1
    assert len(ctx["active_productions"]) == 4

    client.force_login(user)
    resp = client.get(reverse("home"))
    html = resp.content.decode("utf-8")
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one(".landing-alerts-bar") is None
    assert "打工：账房抄书" in html
    assert "募兵：长枪手" in html
    assert "装备锻造：铁剑" in html
    assert soup.select("[data-upgrade-speedup-trigger='1']") == []
    assert soup.find("form", action=reverse("gameplay:cancel_building_upgrade", kwargs={"pk": building.pk})) is not None
    assert (
        soup.find("form", action=reverse("gameplay:cancel_technology_upgrade", kwargs={"tech_key": tech.tech_key}))
        is not None
    )


def test_messages_filters_select_all_delete_read_and_detail_back_link(manor_with_user):
    manor, client = manor_with_user
    battle_msg = Message.objects.create(manor=manor, kind=Message.Kind.BATTLE, title="野怪战报", is_read=False)
    trade_msg = Message.objects.create(
        manor=manor, kind=Message.Kind.SYSTEM, title="【交易成功】购得木材", is_read=True
    )
    guild_msg = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="帮会贡献发放", is_read=True)
    protected_read = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="系统奖励附件",
        attachments={"resources": {"silver": 50}},
        is_read=True,
        is_claimed=False,
    )

    list_url = reverse("gameplay:messages")
    resp_trade = client.get(f"{list_url}?category=trade")
    assert trade_msg.title in resp_trade.content.decode("utf-8")
    assert battle_msg.title not in resp_trade.content.decode("utf-8")

    resp_guild = client.get(f"{list_url}?category=guild")
    assert guild_msg.title in resp_guild.content.decode("utf-8")
    assert trade_msg.title not in resp_guild.content.decode("utf-8")

    resp_unclaimed = client.get(f"{list_url}?unclaimed=1")
    unclaimed_html = resp_unclaimed.content.decode("utf-8")
    assert protected_read.title in unclaimed_html
    assert guild_msg.title not in unclaimed_html

    soup = BeautifulSoup(client.get(f"{list_url}?category=system&unread=1").content.decode("utf-8"), "html.parser")
    assert soup.find(id="msg-select-all") is None  # no rows in empty filtered list

    full_soup = BeautifulSoup(client.get(list_url).content.decode("utf-8"), "html.parser")
    assert full_soup.find(id="msg-select-all") is not None
    assert full_soup.find(id="delete-read-form") is not None

    detail_resp = client.get(
        f"{reverse('gameplay:view_message', kwargs={'pk': guild_msg.pk})}?category=guild&unread=0&page=2"
    )
    detail_soup = BeautifulSoup(detail_resp.content.decode("utf-8"), "html.parser")
    back_link = detail_soup.find("a", class_="msg-btn-primary")
    assert back_link["href"] == f"{list_url}?category=guild&page=2"

    del_resp = client.post(reverse("gameplay:delete_read_messages"))
    assert del_resp.status_code == 302
    assert Message.objects.filter(pk=battle_msg.pk).exists()
    assert Message.objects.filter(pk=protected_read.pk).exists()
    assert not Message.objects.filter(pk=trade_msg.pk).exists()
    assert not Message.objects.filter(pk=guild_msg.pk).exists()
