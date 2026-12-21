from __future__ import annotations

from datetime import timedelta
from urllib.parse import quote

import pytest
from django.urls import reverse
from django.utils import timezone

from gameplay.models import (
    ArenaCoopEntry,
    ArenaCoopEntryGuest,
    ArenaCoopEvent,
    ArenaEntry,
    ArenaEntryGuest,
    ArenaTournament,
    ItemTemplate,
)
from gameplay.services.buildings.blueprint_catalog import BlueprintCatalogEntry
from gameplay.services.manor.core import ensure_manor
from guests.models import GuestStatus
from tests.arena_views.helpers import _build_guest, _build_guest_template, _ensure_gladiator_item_templates

pytest_plugins = ("tests.arena_views.support",)


@pytest.mark.django_db
def test_arena_view_renders(arena_client):
    client, _manor = arena_client
    response = client.get(reverse("gameplay:arena"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "天下布武" in body
    assert "10 人满员开赛" in body
    assert "10 人门客淘汰赛" not in body
    assert response.context["daily_limit"] == 5
    assert "竞技场" in body
    assert "参与 <strong>天下布武</strong>，赢取角斗币并兑换奖励。" not in body
    assert "js/arena-registration.js" in body
    assert 'document.addEventListener("DOMContentLoaded"' not in body


@pytest.mark.django_db
def test_arena_registration_page_lists_guangming_top_card(arena_client):
    client, _manor = arena_client

    response = client.get(reverse("gameplay:arena"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "围攻光明顶" in body
    assert "5 人共斗" not in body
    assert response.context["arena_coop_daily_limit"] == 3
    assert "携带多目标招式可更快破阵" in body
    assert 'id="arena-coop-registration-panel" data-max-selected="3"' in body
    assert "查看共斗详情" not in body
    assert body.count("tw-building-card tw-building-card--manor tw-arena-hero-card") >= 2
    assert body.count('class="tw-arena-signup-panel"') >= 2
    assert body.count(">提交报名<") >= 2
    assert quote("images/buildings/竞技场.webp") in body
    assert quote("images/buildings/围攻光明顶.webp") in body
    assert "报名围攻光明顶" not in body


@pytest.mark.django_db
def test_arena_registration_page_hides_future_tournament_fill_estimate(arena_client):
    client, _manor = arena_client
    ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        virtual_fill_at=timezone.now() + timedelta(hours=1),
    )

    response = client.get(reverse("gameplay:arena"))

    body = response.content.decode("utf-8")
    assert "当前报名池：赛事" in body
    assert "预计系统补位" not in body
    assert "系统正在补位" not in body


@pytest.mark.django_db
def test_arena_registration_page_hides_future_coop_fill_estimate(arena_client):
    client, _manor = arena_client
    ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        virtual_fill_at=timezone.now() + timedelta(hours=1),
    )

    response = client.get(reverse("gameplay:arena"))

    body = response.content.decode("utf-8")
    assert "当前共斗池：场次" in body
    assert "预计系统补位" not in body
    assert "系统正在补位" not in body


@pytest.mark.django_db
def test_arena_registration_page_hides_due_coop_fill_prompt(arena_client):
    client, _manor = arena_client
    ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        virtual_fill_at=timezone.now() - timedelta(minutes=1),
    )

    response = client.get(reverse("gameplay:arena"))

    body = response.content.decode("utf-8")
    assert "系统正在补位" not in body
    assert "系统补位截止" not in body
    assert "data-countdown" not in body


@pytest.mark.django_db
def test_arena_registration_page_hides_due_tournament_fill_prompt(arena_client):
    client, _manor = arena_client
    ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        virtual_fill_at=timezone.now() - timedelta(minutes=1),
    )

    response = client.get(reverse("gameplay:arena"))

    body = response.content.decode("utf-8")
    assert "当前报名池：赛事" in body
    assert "系统正在补位" not in body


@pytest.mark.django_db
def test_arena_registration_page_lists_all_idle_guests_for_coop_signup(arena_client):
    client, manor = arena_client
    template = _build_guest_template("arena_coop_all_idle_tpl")
    guests = [_build_guest(manor, template, f"空闲门客{idx}") for idx in range(13)]

    response = client.get(reverse("gameplay:arena"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    coop_form_marker = f'<form method="post" action="{reverse("gameplay:arena_coop_register")}">'
    coop_form = body.split(coop_form_marker, 1)[1].split("</form>", 1)[0]
    for guest in guests:
        assert f'value="{guest.id}"' in coop_form


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view_name", "selector_attr"),
    [
        ("gameplay:arena", "get_arena_registration_context"),
        ("gameplay:arena_events", "get_arena_events_context"),
        ("gameplay:arena_exchange_page", "get_arena_exchange_context"),
    ],
)
def test_arena_pages_sync_resources_before_loading_context(arena_client, monkeypatch, view_name, selector_attr):
    client, manor = arena_client
    calls: list[str] = []

    monkeypatch.setattr(
        "gameplay.views.arena.project_manor_activity_for_read",
        lambda *_args, **_kwargs: calls.append("sync"),
    )
    monkeypatch.setattr(
        f"gameplay.views.arena.{selector_attr}",
        lambda current_manor: calls.append("context")
        or {
            "manor": current_manor,
            "completed_event_card_rows": [],
            "reward_rows": [],
        },
    )

    response = client.get(reverse(view_name))

    assert response.status_code == 200
    assert response.context["manor"] == manor
    assert calls == ["sync", "context"]


@pytest.mark.django_db
def test_arena_events_view_renders(arena_client):
    client, _manor = arena_client
    response = client.get(reverse("gameplay:arena_events"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "演武台守擂记录" in body
    assert len(response.context["ring_history_groups"]) == 2


@pytest.mark.django_db
def test_arena_pages_running_tournament_countdown_uses_refresh_endpoint(arena_client):
    client, manor = arena_client
    now = timezone.now()
    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RUNNING,
        player_limit=10,
        round_interval_seconds=600,
        current_round=1,
        started_at=now - timedelta(minutes=5),
        next_round_at=now + timedelta(minutes=1),
    )
    ArenaEntry.objects.create(tournament=tournament, manor=manor, status=ArenaEntry.Status.REGISTERED)

    registration_response = client.get(reverse("gameplay:arena"))
    events_response = client.get(reverse("gameplay:arena_events"))

    assert registration_response.status_code == 200
    assert events_response.status_code == 200
    registration_body = registration_response.content.decode("utf-8")
    events_body = events_response.content.decode("utf-8")
    refresh_url = reverse("gameplay:refresh_arena_activity_api")
    assert refresh_url in registration_body
    assert refresh_url in events_body
    assert 'data-refresh-method="post"' in registration_body
    assert 'data-refresh-method="post"' in events_body


@pytest.mark.django_db
def test_arena_events_view_lists_recent_completed_coop_event(arena_client):
    client, manor = arena_client
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.COMPLETED,
        player_limit=5,
        guest_limit_per_entry=3,
        boss_name="张无忌",
        ended_at=timezone.now() - timedelta(hours=1),
    )
    ArenaCoopEntry.objects.create(event=event, manor=manor, status=ArenaCoopEntry.Status.COMPLETED)

    response = client.get(reverse("gameplay:arena_events"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "查看围攻光明顶详情" in body
    assert f"围攻光明顶 #{event.id}" in body
    assert "最近结束的赛事" in body
    assert "首领：张无忌" in body


@pytest.mark.django_db
def test_arena_exchange_page_view_renders(arena_client):
    client, _manor = arena_client
    first_page = client.get(reverse("gameplay:arena_exchange_page"))
    second_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 2})
    third_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 3})

    assert first_page.status_code == second_page.status_code == third_page.status_code == 200
    first_body = first_page.content.decode("utf-8")
    second_body = second_page.content.decode("utf-8")
    third_body = third_page.content.decode("utf-8")
    assert "奖励兑换" in first_body
    assert "随机蓝色装备图纸" in first_body
    assert "随机紫色装备图纸" not in first_body
    assert "随机紫色装备图纸" in second_body
    assert "武林宝箱" not in first_body
    assert "武林宝箱" in second_body
    assert "周限 2" in second_body
    assert "绿转蓝丸子" in second_body
    assert "6000 枚角斗币" in second_body
    assert "每 30 天限 1" in second_body
    assert "蓝转紫丸子" in third_body
    assert "20000 枚角斗币" in third_body
    assert "每 60 天限 1" in third_body
    assert "查看随机奖励概率" not in first_body + second_body + third_body
    assert "48%" not in first_body + second_body + third_body
    assert "30%" not in first_body + second_body + third_body

    # 兑换 1 次后应展示 60 天冷却状态并禁用兑换按钮
    from gameplay.models import ArenaExchangeRecord

    ArenaExchangeRecord.objects.create(
        manor=_manor,
        reward_key="blue_to_purple_pill_exchange",
        reward_name="蓝转紫丸子",
        cost_coins=20000,
        quantity=1,
        payload={},
    )
    _manor.arena_coins = 30000
    _manor.save(update_fields=["arena_coins"])
    cooldown_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 3})
    assert cooldown_page.status_code == 200
    cooldown_body = cooldown_page.content.decode("utf-8")
    assert "后可再兑" in cooldown_body
    assert "冷却中" in cooldown_body


@pytest.mark.django_db
def test_arena_exchange_page_shows_header_icons_without_reward_details(arena_client):
    client, _manor = arena_client
    for key, name, image in (
        ("grain", "粮食", "items/grain-preview.webp"),
        ("resource_pack_silver", "银两补给包", "items/silver-preview.webp"),
        ("equip_jiaodoushitoukui", "角斗士头盔", "items/gladiator-preview.webp"),
        ("blueprint_qinglongkui", "青龙盔图纸", "items/blueprint-preview.webp"),
        ("blueprint_qilinkui", "麒麟盔图纸", "items/purple-blueprint-preview.webp"),
        ("huashan_wulin_chest", "武林宝箱", "items/chest-preview.webp"),
    ):
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={"name": name, "image": image},
        )
    ItemTemplate.objects.filter(key="blueprint_qinglongkui").update(rarity="blue")
    ItemTemplate.objects.filter(key="blueprint_qilinkui").update(rarity="purple")

    response = client.get(reverse("gameplay:arena_exchange_page"))
    second_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 2})

    assert response.status_code == second_page.status_code == 200
    body = response.content.decode("utf-8")
    second_body = second_page.content.decode("utf-8")
    assert "粮食" in body
    assert "银两" in body
    wulin_name_index = second_body.index('<p class="tw-arena-reward-name">武林宝箱</p>')
    wulin_card_start = second_body.rfind("<article", 0, wulin_name_index)
    wulin_card_end = second_body.index("</article>", wulin_name_index)
    wulin_card = second_body[wulin_card_start:wulin_card_end]
    assert wulin_card.index('src="/media/items/chest-preview.webp"') < wulin_card.index(
        '<p class="tw-arena-reward-name">武林宝箱</p>'
    )
    assert 'src="/media/items/chest-preview.webp"' in second_body
    gladiator_name_index = body.index('<p class="tw-arena-reward-name">角斗士宝箱</p>')
    gladiator_card_start = body.rfind("<article", 0, gladiator_name_index)
    gladiator_card = body[gladiator_card_start : body.index("</article>", gladiator_name_index)]
    assert 'src="/media/items/chest-preview.webp"' in gladiator_card
    assert 'class="tw-arena-reward-icon tw-arena-reward-icon--fallback"' not in gladiator_card

    blueprint_name_index = body.index('<p class="tw-arena-reward-name">随机蓝色装备图纸</p>')
    blueprint_card_start = body.rfind("<article", 0, blueprint_name_index)
    blueprint_card = body[blueprint_card_start : body.index("</article>", blueprint_name_index)]
    assert 'src="/media/items/chest-preview.webp"' in blueprint_card
    assert 'src="/media/items/gladiator-preview.webp"' not in body
    assert 'src="/media/items/blueprint-preview.webp"' not in body
    assert 'src="/media/items/purple-blueprint-preview.webp"' not in second_body
    assert 'class="tw-arena-random-preview"' not in body
    assert "可获得的物品" not in body
    assert "<details" not in body
    assert "随机蓝色装备图纸" in body
    assert 'class="tw-arena-random-item-grid"' not in body
    assert 'class="tw-arena-reward-subtitle"' not in body


@pytest.mark.django_db
def test_arena_exchange_page_paginates_at_eleven_reward_types(arena_client, monkeypatch):
    client, _manor = arena_client
    reward_rows = [
        {
            "key": f"reward_{index}",
            "name": f"测试奖励{index}",
            "description": "",
            "cost_coins": 10,
            "daily_limit": 0,
            "weekly_limit": 0,
            "resource_rows": [],
            "can_afford": True,
        }
        for index in range(17)
    ]
    monkeypatch.setattr(
        "gameplay.views.arena.get_arena_exchange_context",
        lambda manor: {"manor": manor, "reward_rows": reward_rows},
    )

    first_page = client.get(reverse("gameplay:arena_exchange_page"))
    second_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 2})
    third_page = client.get(reverse("gameplay:arena_exchange_page"), {"page": 3})

    assert first_page.status_code == second_page.status_code == third_page.status_code == 200
    assert len(first_page.context["reward_rows"]) == 11
    assert len(second_page.context["reward_rows"]) == 6
    assert len(third_page.context["reward_rows"]) == 6
    assert "测试奖励0" in first_page.content.decode("utf-8")
    assert "测试奖励11" not in first_page.content.decode("utf-8")
    assert "测试奖励11" in second_page.content.decode("utf-8")
    assert "测试奖励16" in second_page.content.decode("utf-8")
    assert "2 / 2" in third_page.content.decode("utf-8")


@pytest.mark.django_db
def test_arena_register_view_creates_entry(arena_client):
    client, manor = arena_client
    template = _build_guest_template("arena_view_register_tpl")
    guest1 = _build_guest(manor, template, "A")
    guest2 = _build_guest(manor, template, "B")

    response = client.post(
        reverse("gameplay:arena_register"),
        {"guest_ids": [str(guest1.id), str(guest2.id)]},
    )

    assert response.status_code == 302
    assert response.url == reverse("gameplay:arena")

    entry = ArenaEntry.objects.filter(manor=manor).first()
    assert entry is not None
    assert ArenaEntryGuest.objects.filter(entry=entry).count() == 2


@pytest.mark.django_db
def test_arena_coop_register_view_creates_entry(arena_client):
    client, manor = arena_client
    template = _build_guest_template("arena_coop_view_tpl")
    guest1 = _build_guest(manor, template, "A")
    guest2 = _build_guest(manor, template, "B")
    guest3 = _build_guest(manor, template, "C")

    response = client.post(
        reverse("gameplay:arena_coop_register"),
        {"guest_ids": [str(guest1.id), str(guest2.id), str(guest3.id)]},
    )

    assert response.status_code == 302
    assert ArenaCoopEntry.objects.filter(manor=manor).exists()


@pytest.mark.django_db
def test_arena_registration_page_shows_preparing_coop_without_cancel_action(
    arena_client,
):
    client, manor = arena_client
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.PREPARING,
        player_limit=5,
        guest_limit_per_entry=3,
        boss_name="张无忌",
        prepare_ends_at=timezone.now() + timedelta(minutes=2),
    )
    entry = ArenaCoopEntry.objects.create(event=event, manor=manor, status=ArenaCoopEntry.Status.REGISTERED)
    template = _build_guest_template("arena_coop_preparing_tpl")
    guest = _build_guest(manor, template, "P")
    ArenaCoopEntryGuest.objects.create(entry=entry, guest=guest, slot_index=0, snapshot={})

    response = client.get(reverse("gameplay:arena"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "准备中" in body
    assert "撤销共斗报名" not in body


@pytest.mark.django_db
def test_arena_registration_page_counts_only_registered_coop_entries_in_recruiting_pool(
    arena_client, django_user_model
):
    client, manor = arena_client
    event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.RECRUITING,
        player_limit=5,
        guest_limit_per_entry=3,
        boss_name="张无忌",
    )
    ArenaCoopEntry.objects.create(event=event, manor=manor, status=ArenaCoopEntry.Status.REGISTERED)

    other_user = django_user_model.objects.create_user(
        username="arena_coop_cancelled_view_user",
        password="pass123",
        email="arena_coop_cancelled_view_user@test.local",
    )
    other_manor = ensure_manor(other_user)
    ArenaCoopEntry.objects.create(event=event, manor=other_manor, status=ArenaCoopEntry.Status.CANCELLED)

    response = client.get(reverse("gameplay:arena"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert f"当前共斗池：场次 #{event.id}" in body
    assert "（1/5）" in body
    assert "（2/5）" not in body


@pytest.mark.django_db
def test_arena_cancel_view_removes_recruiting_entry(arena_client):
    client, manor = arena_client
    template = _build_guest_template("arena_view_cancel_tpl")
    guest1 = _build_guest(manor, template, "A")
    guest2 = _build_guest(manor, template, "B")

    register_response = client.post(
        reverse("gameplay:arena_register"),
        {"guest_ids": [str(guest1.id), str(guest2.id)]},
    )
    assert register_response.status_code == 302

    response = client.post(
        reverse("gameplay:arena_cancel"),
        {"next": reverse("gameplay:arena")},
    )

    assert response.status_code == 302
    assert response.url == reverse("gameplay:arena")
    assert not ArenaEntry.objects.filter(manor=manor, tournament__status=ArenaTournament.Status.RECRUITING).exists()
    guest1.refresh_from_db(fields=["status"])
    guest2.refresh_from_db(fields=["status"])
    assert guest1.status == GuestStatus.IDLE
    assert guest2.status == GuestStatus.IDLE


@pytest.mark.django_db
def test_arena_exchange_view_deducts_coins(arena_client):
    client, manor = arena_client
    manor.arena_coins = 300
    manor.save(update_fields=["arena_coins"])

    response = client.post(
        reverse("gameplay:arena_exchange"),
        {"reward_key": "grain_pack_small", "quantity": "1"},
    )

    assert response.status_code == 302
    assert response.url == reverse("gameplay:arena")
    manor.refresh_from_db(fields=["arena_coins"])
    assert manor.arena_coins == 220


@pytest.mark.django_db
def test_arena_exchange_view_redirects_to_safe_next(arena_client):
    client, manor = arena_client
    manor.arena_coins = 300
    manor.save(update_fields=["arena_coins"])

    response = client.post(
        reverse("gameplay:arena_exchange"),
        {
            "reward_key": "grain_pack_small",
            "quantity": "1",
            "next": reverse("gameplay:arena_exchange_page"),
        },
    )

    assert response.status_code == 302
    assert response.url == reverse("gameplay:arena_exchange_page")


@pytest.mark.django_db
def test_arena_exchange_view_shows_drawn_gladiator_item(arena_client, monkeypatch):
    client, manor = arena_client
    _ensure_gladiator_item_templates()
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])
    monkeypatch.setattr("battle.random_context.generate_base_seed", lambda: 9)

    response = client.post(
        reverse("gameplay:arena_exchange"),
        {"reward_key": "gladiator_chest", "quantity": "1"},
        follow=True,
    )

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "本次抽到：角斗士头盔×1" in body


@pytest.mark.django_db
def test_arena_exchange_view_shows_drawn_random_blueprint(arena_client, monkeypatch):
    client, manor = arena_client
    blueprint_key = "blueprint_arena_view_random_blue"
    ItemTemplate.objects.create(
        key=blueprint_key,
        name="随机青锋剑图纸",
        effect_type=ItemTemplate.EffectType.TOOL,
        rarity="blue",
        tradeable=True,
        is_usable=False,
    )
    monkeypatch.setattr(
        "gameplay.services.arena.exchange_helpers.load_blueprint_catalog",
        lambda: {
            blueprint_key: BlueprintCatalogEntry(
                key=blueprint_key,
                rarity="blue",
                result_key="equip_arena_view_random_blue",
                result_rarity="blue",
            )
        },
    )
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])

    response = client.post(
        reverse("gameplay:arena_exchange"),
        {"reward_key": "blueprint_blue_exchange", "quantity": "1"},
        follow=True,
    )

    assert response.status_code == 200
    assert "本次抽到：随机青锋剑图纸×1" in response.content.decode("utf-8")


@pytest.mark.django_db
def test_arena_exchange_view_hides_unknown_reward_item_key(arena_client, monkeypatch):
    client, manor = arena_client
    _ensure_gladiator_item_templates()
    manor.arena_coins = 600
    manor.save(update_fields=["arena_coins"])
    monkeypatch.setattr("battle.random_context.generate_base_seed", lambda: 9)
    monkeypatch.setattr("gameplay.views.arena.get_item_template_names_by_keys", lambda _keys: {})

    response = client.post(
        reverse("gameplay:arena_exchange"),
        {"reward_key": "gladiator_chest", "quantity": "1"},
        follow=True,
    )

    assert response.status_code == 200
    assert "本次抽到：未知物品×1" in response.content.decode("utf-8")


@pytest.mark.django_db
def test_arena_registration_queries_idle_guests_once_across_all_modes(arena_client):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from gameplay.selectors.arena.registration import get_arena_registration_context

    _client, manor = arena_client
    tpl = _build_guest_template("arena_reg_single_idle_query")
    _build_guest(manor, tpl, "1")

    with CaptureQueriesContext(connection) as captured:
        ctx = get_arena_registration_context(manor)

    guest_queries = [q["sql"] for q in captured.captured_queries if 'from "guests_guest"' in q["sql"].lower()]
    assert len(guest_queries) == 1
    assert len(ctx["available_guests"]) == 1
    assert len(ctx["arena_coop_available_guests"]) == 1
    assert len(ctx["arena_wheel_available_guests"]) == 1
