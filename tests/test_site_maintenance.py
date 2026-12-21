from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from importlib import import_module
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from accounts.models import UserActiveSession
from core.maintenance import (
    is_maintenance_bypass_user,
    is_site_maintenance_active,
    parse_maintenance_datetime,
    seconds_until_maintenance_start,
)
from websocket.close_codes import INVALID_SESSION_CLOSE_CODE
from websocket.consumers.notifications import NotificationConsumer
from websocket.consumers.session_guard import is_websocket_session_valid


def _build_session_for_user(user):
    session_store = import_module(settings.SESSION_ENGINE).SessionStore()
    session_store["_auth_user_id"] = str(user.id)
    session_store["_auth_user_backend"] = settings.AUTHENTICATION_BACKENDS[0]
    session_store["_auth_user_hash"] = user.get_session_auth_hash()
    session_store.save()
    return session_store


def test_parse_maintenance_datetime_handles_timezone_and_naive():
    parsed_shanghai = parse_maintenance_datetime("2026-12-19T00:00:00+08:00")
    assert parsed_shanghai == datetime(2026, 12, 18, 16, 0, 0, tzinfo=dt_timezone.utc)

    parsed_utc = parse_maintenance_datetime("2026-12-18T16:00:00Z")
    assert parsed_utc == datetime(2026, 12, 18, 16, 0, 0, tzinfo=dt_timezone.utc)

    parsed_naive = parse_maintenance_datetime("2026-12-19T00:00:00")
    assert parsed_naive is not None
    assert parsed_naive.astimezone(dt_timezone.utc) == datetime(2026, 12, 18, 16, 0, 0, tzinfo=dt_timezone.utc)

    assert parse_maintenance_datetime("not-a-timestamp") is None
    assert parse_maintenance_datetime("") is None


@override_settings(
    SITE_MAINTENANCE_ENABLED=False,
    SITE_MAINTENANCE_START_AT="2026-12-19T00:00:00+08:00",
    SITE_MAINTENANCE_END_AT="",
)
def test_scheduled_maintenance_activates_at_exact_midnight_beijing():
    before_cutoff = datetime(2026, 12, 18, 15, 59, 59, tzinfo=dt_timezone.utc)
    exact_cutoff = datetime(2026, 12, 18, 16, 0, 0, tzinfo=dt_timezone.utc)
    after_cutoff = datetime(2026, 12, 18, 16, 0, 1, tzinfo=dt_timezone.utc)

    assert is_site_maintenance_active(now=before_cutoff) is False
    assert seconds_until_maintenance_start(now=before_cutoff) == pytest.approx(1.0)
    assert is_site_maintenance_active(now=exact_cutoff) is True
    assert seconds_until_maintenance_start(now=exact_cutoff) == 0.0
    assert is_site_maintenance_active(now=after_cutoff) is True


@pytest.mark.django_db
def test_middleware_allows_players_before_scheduled_start(client, django_user_model):
    future_start = (timezone.now() + timedelta(hours=2)).isoformat()
    player = django_user_model.objects.create_user(username="player_before_cutoff", password="pass123")
    client.force_login(player)

    with override_settings(
        SITE_MAINTENANCE_ENABLED=False,
        SITE_MAINTENANCE_START_AT=future_start,
    ):
        response = client.get("/")

    assert response.status_code == 200
    assert "停服维护公告" not in response.content.decode("utf-8")


@pytest.mark.django_db
def test_middleware_blocks_guest_and_player_after_scheduled_start(client, django_user_model):
    past_start = (timezone.now() - timedelta(minutes=1)).isoformat()

    with override_settings(
        SITE_MAINTENANCE_ENABLED=False,
        SITE_MAINTENANCE_START_AT=past_start,
        SITE_MAINTENANCE_REOPEN_DISPLAY="12月24日 晚上 9:00",
        SITE_MAINTENANCE_SHOW_DOMAIN_NOTICE=True,
        SITE_MAINTENANCE_NEW_URL="https://luanwu.raywish.cn",
        SITE_MAINTENANCE_NEW_DOMAIN="luanwu.raywish.cn",
        SITE_MAINTENANCE_LEGACY_DOMAIN="luanwu.top",
        ALLOWED_HOSTS=["testserver", "luanwu.raywish.cn", "luanwu.top"],
    ):
        guest_resp = client.get("/", HTTP_HOST="luanwu.raywish.cn")
        assert guest_resp.status_code == 503
        assert guest_resp["Cache-Control"] == "no-store, no-cache, must-revalidate"
        guest_html = guest_resp.content.decode("utf-8")
        assert "12月24日 晚上 9:00" in guest_html
        assert "luanwu.raywish.cn" in guest_html
        assert "旧网址（luanwu.top）即将作废" in guest_html

        legacy_resp = client.get("/accounts/login/", HTTP_HOST="luanwu.top")
        assert legacy_resp.status_code == 503
        legacy_html = legacy_resp.content.decode("utf-8")
        assert "你当前正在访问旧网址（luanwu.top），旧网址即将作废" in legacy_html
        assert 'href="https://luanwu.raywish.cn"' in legacy_html

        player = django_user_model.objects.create_user(username="normal_player", password="pass123")
        client.force_login(player)

        player_page_resp = client.get("/", HTTP_HOST="luanwu.raywish.cn")
        assert player_page_resp.status_code == 503
        assert "停服维护公告" in player_page_resp.content.decode("utf-8")

        # 局部导航请求返回 503 HTML 以便 nav_partial.js 回退整页跳转显示公告。
        partial_nav_resp = client.get(
            "/",
            HTTP_HOST="luanwu.raywish.cn",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_X_PARTIAL_NAVIGATION="1",
        )
        assert partial_nav_resp.status_code == 503
        assert "text/html" in partial_nav_resp["Content-Type"]

        # 普通 API / JSON 请求返回结构化 503 JSON。
        api_resp = client.get(
            "/manor/api/action-points/",
            HTTP_HOST="luanwu.raywish.cn",
            HTTP_ACCEPT="application/json",
        )
        assert api_resp.status_code == 503
        payload = api_resp.json()
        assert payload["success"] is False
        assert payload["maintenance"] is True
        assert payload["new_domain"] == "luanwu.raywish.cn"
        assert "12月24日 晚上 9:00" in payload["error"]

        # 已登录普通玩家访问 /admin/ 也被拦下，但 /admin/login/ 保留供管理员切号登录。
        player_admin_resp = client.get("/admin/", HTTP_HOST="luanwu.raywish.cn")
        assert player_admin_resp.status_code == 503
        admin_login_resp = client.get("/admin/login/", HTTP_HOST="luanwu.raywish.cn")
        assert admin_login_resp.status_code == 200


@pytest.mark.django_db
def test_middleware_allows_admin_health_and_anonymous_admin_login(client, django_user_model):
    past_start = (timezone.now() - timedelta(minutes=1)).isoformat()
    admin_user = django_user_model.objects.create_superuser(
        username="admin",
        email="admin@example.com",
        password="admin-password-123",
    )

    with override_settings(
        SITE_MAINTENANCE_ENABLED=False,
        SITE_MAINTENANCE_START_AT=past_start,
    ):
        # 健康检查必须放行，避免容器健康检查误报。
        health_resp = client.get("/health/live")
        assert health_resp.status_code == 200

        # 未登录访问 /admin/ 会由 Django Admin 重定向到 /admin/login/。
        anon_admin_resp = client.get("/admin/")
        assert anon_admin_resp.status_code == 302
        assert "/admin/login/" in anon_admin_resp["Location"]

        # admin 登录后可正常访问游戏前台与后台。
        client.force_login(admin_user)
        home_resp = client.get("/")
        assert home_resp.status_code == 200
        assert "停服维护公告" not in home_resp.content.decode("utf-8")

        admin_index_resp = client.get("/admin/")
        assert admin_index_resp.status_code == 200


@pytest.mark.django_db
def test_middleware_blocks_other_staff_users_not_in_allowlist(client, django_user_model):
    other_staff = django_user_model.objects.create_user(
        username="ops_helper",
        password="pass123",
        is_staff=True,
    )
    client.force_login(other_staff)

    with override_settings(
        SITE_MAINTENANCE_ENABLED=True,
        SITE_MAINTENANCE_ALLOWED_USERNAMES=("admin",),
    ):
        assert is_maintenance_bypass_user(other_staff) is False
        resp = client.get("/")
        assert resp.status_code == 503


@pytest.mark.django_db
def test_websocket_blocks_non_admin_and_allows_admin_during_maintenance(django_user_model):
    player = django_user_model.objects.create_user(username="ws_player", password="pass123")
    player_session = _build_session_for_user(player)
    UserActiveSession.objects.create(user=player, session_key=player_session.session_key)

    admin_user = django_user_model.objects.create_superuser(
        username="admin",
        email="admin-ws@example.com",
        password="admin-password-123",
    )
    admin_session = _build_session_for_user(admin_user)
    UserActiveSession.objects.create(user=admin_user, session_key=admin_session.session_key)

    with override_settings(SITE_MAINTENANCE_ENABLED=True, SITE_MAINTENANCE_ALLOWED_USERNAMES=("admin",)):
        assert is_websocket_session_valid({"user": player, "session": player_session}) is False
        assert is_websocket_session_valid({"user": admin_user, "session": admin_session}) is True

        # 即使玩家命中了 30 秒会话校验缓存，_guard_single_session 也会立即切断消息。
        consumer = NotificationConsumer()
        consumer.scope = {"user": player, "session": player_session, "path": "/ws/notifications/"}
        consumer._remember_session_validation()
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()

        allowed_connect = async_to_sync(consumer._guard_single_session)({"type": "websocket.connect"})
        assert allowed_connect is False
        consumer.accept.assert_awaited_once()
        consumer.close.assert_awaited_once_with(code=INVALID_SESSION_CLOSE_CODE)

        consumer2 = NotificationConsumer()
        consumer2.scope = {"user": player, "session": player_session, "path": "/ws/notifications/"}
        consumer2._remember_session_validation()
        consumer2.close = AsyncMock()
        allowed_receive = async_to_sync(consumer2._guard_single_session)({"type": "websocket.receive"})
        assert allowed_receive is False
        consumer2.close.assert_awaited_once_with(code=INVALID_SESSION_CLOSE_CODE)


@pytest.mark.django_db
def test_websocket_heartbeat_closes_idle_player_at_maintenance_start(django_user_model, monkeypatch):
    player = django_user_model.objects.create_user(username="ws_idle_player", password="pass123")
    consumer = NotificationConsumer()
    consumer.scope = {"user": player, "path": "/ws/notifications/"}
    consumer.close = AsyncMock()

    slept: list[float] = []
    call_count = 0

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    def fake_active() -> bool:
        nonlocal call_count
        call_count += 1
        # 第一次循环前未到点（还剩 1.5s），sleep 醒来后进入维护窗口。
        return call_count >= 2

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("websocket.consumers.session_guard.is_site_maintenance_active", fake_active)
    monkeypatch.setattr("websocket.consumers.session_guard.seconds_until_maintenance_start", lambda: 1.5)

    async_to_sync(consumer._connection_slot_heartbeat_loop)(player.id, "chan-1", "worker-1")

    assert len(slept) == 1
    assert slept[0] == pytest.approx(1.55)
    consumer.close.assert_awaited_once_with(code=INVALID_SESSION_CLOSE_CODE)
