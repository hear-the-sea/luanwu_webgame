"""演武台开放开关：关闭时普通玩家隐藏页签与守擂记录并拦截入口，管理员保留只读查看。"""

from uuid import uuid4

import pytest
from django.test import Client, override_settings
from django.urls import reverse

from gameplay.models import ArenaRing, ArenaRingAction, ArenaRingInspection
from gameplay.services.arena.ring import inspect_ring, occupy_ring
from tests.arena_services.support import create_guest, create_guest_template

pytestmark = pytest.mark.django_db


@pytest.fixture
def ring_world(manor_factory):
    owner, _ = manor_factory(username="ring_avail_owner")
    player, player_user = manor_factory(username="ring_avail_player")
    staff, staff_user = manor_factory(username="ring_avail_staff")
    staff_user.is_staff = True
    staff_user.save(update_fields=["is_staff"])

    guest = create_guest(owner, create_guest_template("ring_avail_guest"), "守擂测试门客")
    for key, name in (("qinglong", "青龙擂"), ("baihu", "白虎擂")):
        ArenaRing.objects.get_or_create(key=key, defaults={"name": name})
    ring = ArenaRing.objects.get(key="qinglong")
    occupy_result = occupy_ring(
        manor=owner,
        ring_key=ring.key,
        guest_ids=[guest.pk],
        troop_loadout={},
        action_token=uuid4(),
        expected_version=ring.version,
    )
    inspect_result = inspect_ring(
        manor=player,
        ring_key=ring.key,
        action_token=uuid4(),
        expected_version=occupy_result["version"],
        expected_tenure_id=occupy_result["tenure_id"],
    )

    player_client, staff_client = Client(), Client()
    player_client.force_login(player_user)
    staff_client.force_login(staff_user)
    return {
        "occupy": occupy_result,
        "inspection_id": inspect_result["inspection_id"],
        "player_client": player_client,
        "staff_client": staff_client,
    }


@override_settings(ARENA_RING_ENABLED=False)
def test_player_arena_pages_hide_ring_tab_and_history(ring_world):
    client = ring_world["player_client"]
    ring_url = reverse("gameplay:arena_rings")
    detail_url = reverse("gameplay:arena_ring_event_detail", args=[ring_world["occupy"]["tenure_id"]])

    for url_name in ("gameplay:arena", "gameplay:arena_trial", "gameplay:arena_events", "gameplay:arena_exchange_page"):
        response = client.get(reverse(url_name))
        assert response.status_code == 200
        body = response.content.decode()
        assert ring_url not in body
        assert "演武台" not in body
        assert detail_url not in body
        if url_name == "gameplay:arena_events":
            assert "arena-rings.css" not in body
            assert "演武台守擂记录" not in body
            assert "当前暂无进行中或最近 24 小时结束的赛事。" in body


@override_settings(ARENA_RING_ENABLED=False)
def test_player_ring_routes_redirect_to_arena_and_block_actions(ring_world):
    client = ring_world["player_client"]
    arena_url = reverse("gameplay:arena")
    tenure_id = ring_world["occupy"]["tenure_id"]
    inspection_id = ring_world["inspection_id"]

    for url in (
        reverse("gameplay:arena_rings"),
        reverse("gameplay:arena_ring_event_detail", args=[tenure_id]),
        reverse("gameplay:arena_ring_inspection", args=[inspection_id]),
    ):
        response = client.get(url)
        assert response.status_code == 302
        assert response["Location"] == arena_url

    action_count_before = ArenaRingAction.objects.count()
    inspection_count_before = ArenaRingInspection.objects.count()
    action = client.post(
        reverse("gameplay:arena_ring_action", args=["qinglong"]),
        {
            "action": "inspect",
            "action_token": str(uuid4()),
            "expected_version": ring_world["occupy"]["version"],
            "expected_tenure_id": tenure_id,
        },
    )
    assert action.status_code == 302
    assert action["Location"] == arena_url
    assert ArenaRingAction.objects.count() == action_count_before
    assert ArenaRingInspection.objects.count() == inspection_count_before


@override_settings(ARENA_RING_ENABLED=False)
def test_staff_keeps_readonly_ring_access_but_cannot_mutate(ring_world):
    client = ring_world["staff_client"]
    tenure_id = ring_world["occupy"]["tenure_id"]
    detail_url = reverse("gameplay:arena_ring_event_detail", args=[tenure_id])

    rings_page = client.get(reverse("gameplay:arena_rings"))
    assert rings_page.status_code == 200
    assert "演武台" in rings_page.content.decode()

    events_page = client.get(reverse("gameplay:arena_events"))
    assert events_page.status_code == 200
    events_body = events_page.content.decode()
    assert "演武台守擂记录" not in events_body
    assert "arena-rings.css" not in events_body
    assert detail_url not in events_body

    assert client.get(detail_url).status_code == 200

    action_count_before = ArenaRingAction.objects.count()
    action = client.post(
        reverse("gameplay:arena_ring_action", args=["qinglong"]),
        {
            "action": "leave",
            "action_token": str(uuid4()),
            "expected_version": ring_world["occupy"]["version"],
            "expected_tenure_id": tenure_id,
        },
    )
    assert action.status_code == 302
    assert action["Location"] == reverse("gameplay:arena")
    assert ArenaRingAction.objects.count() == action_count_before


@override_settings(ARENA_RING_ENABLED=False)
def test_arena_refresh_api_skips_ring_refresh_when_disabled(ring_world, monkeypatch):
    calls = []
    monkeypatch.setattr("gameplay.services.arena.ring.refresh_due_rings", lambda: calls.append(1))
    response = ring_world["player_client"].post(reverse("gameplay:refresh_arena_activity_api"))
    assert response.status_code == 200
    assert calls == []
