from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import DatabaseError
from django.utils import timezone

from accounts.models import UserActiveSession
from websocket.consumers.notifications import NotificationConsumer
from websocket.consumers.session_guard import WebSocketSessionValidationUnavailable, is_websocket_session_valid


def _build_session_for_user(user):
    session_store = import_module(settings.SESSION_ENGINE).SessionStore()
    session_store["_auth_user_id"] = str(user.id)
    session_store["_auth_user_backend"] = settings.AUTHENTICATION_BACKENDS[0]
    session_store["_auth_user_hash"] = user.get_session_auth_hash()
    session_store.save()
    return session_store


@pytest.mark.django_db
def test_is_websocket_session_valid_accepts_matching_active_session(django_user_model):
    user = django_user_model.objects.create_user(username="ws_guard_ok", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)

    assert is_websocket_session_valid({"user": user, "session": session}) is True


@pytest.mark.django_db
def test_is_websocket_session_valid_rejects_stale_session_after_relogin(django_user_model):
    user = django_user_model.objects.create_user(username="ws_guard_stale", password="pass123")
    stale_session = _build_session_for_user(user)
    fresh_session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=fresh_session.session_key)

    assert is_websocket_session_valid({"user": user, "session": stale_session}) is False


@pytest.mark.django_db
def test_is_websocket_session_valid_rejects_deleted_session(django_user_model):
    user = django_user_model.objects.create_user(username="ws_guard_deleted", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)
    Session.objects.filter(session_key=session.session_key).delete()

    assert is_websocket_session_valid({"user": user, "session": session}) is False


@pytest.mark.django_db
def test_is_websocket_session_valid_raises_when_session_store_unavailable(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="ws_guard_unavailable", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)

    def _boom(_session_store):
        raise DatabaseError("session backend down")

    monkeypatch.setattr(type(session), "load", _boom)

    with pytest.raises(WebSocketSessionValidationUnavailable, match="unavailable"):
        is_websocket_session_valid({"user": user, "session": session})


@pytest.mark.django_db
def test_is_websocket_session_valid_programming_error_from_load_bubbles_up(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="ws_guard_exists_bug", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)

    monkeypatch.setattr(
        type(session),
        "load",
        lambda _session_store: (_ for _ in ()).throw(AssertionError("broken session load contract")),
    )

    with pytest.raises(AssertionError, match="broken session load contract"):
        is_websocket_session_valid({"user": user, "session": session})


@pytest.mark.django_db
def test_is_websocket_session_valid_programming_error_from_user_reload_bubbles_up(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="ws_guard_payload_bug", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)

    monkeypatch.setattr(
        django_user_model.objects,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("broken user reload contract")),
    )

    with pytest.raises(AssertionError, match="broken user reload contract"):
        is_websocket_session_valid({"user": user, "session": session})


@pytest.mark.django_db
@pytest.mark.parametrize("revocation", ["password", "inactive", "expired", "session_hash", "session_user"])
def test_existing_websocket_scope_rejects_revoked_authentication(django_user_model, revocation):
    user = django_user_model.objects.create_user(username="ws_guard_revoke", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)
    scope = {"user": user, "session": session}
    assert is_websocket_session_valid(scope)

    if revocation == "password":
        current_user = django_user_model.objects.get(pk=user.pk)
        current_user.set_password("ChangedPass456!")
        current_user.save(update_fields=["password"])
    elif revocation == "inactive":
        django_user_model.objects.filter(pk=user.pk).update(is_active=False)
    elif revocation == "expired":
        Session.objects.filter(session_key=session.session_key).update(
            expire_date=timezone.now() - timedelta(seconds=1)
        )
    else:
        fresh_session = type(session)(session_key=session.session_key)
        fresh_session["_auth_user_hash" if revocation == "session_hash" else "_auth_user_id"] = "invalid"
        fresh_session.save()

    # Reuse the original cached scope to model an already-connected client.
    assert is_websocket_session_valid(scope) is False


@pytest.mark.django_db
def test_websocket_authentication_fails_closed_when_user_reload_unavailable(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="ws_guard_backend_down", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)

    def unavailable(*_args, **_kwargs):
        raise DatabaseError("user backend unavailable")

    monkeypatch.setattr(django_user_model.objects, "get", unavailable)
    with pytest.raises(WebSocketSessionValidationUnavailable, match="unavailable"):
        is_websocket_session_valid({"user": user, "session": session})


@pytest.mark.django_db(transaction=True)
def test_existing_notification_connection_closes_after_account_deactivation(django_user_model):
    user = django_user_model.objects.create_user(username="ws_guard_notification", password="pass123")
    session = _build_session_for_user(user)
    UserActiveSession.objects.create(user=user, session_key=session.session_key)
    consumer = NotificationConsumer()
    consumer.scope = {"user": user, "session": session}
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    assert async_to_sync(consumer._ensure_valid_session)(force=True)

    django_user_model.objects.filter(pk=user.pk).update(is_active=False)
    consumer._single_session_valid_until = 0
    async_to_sync(consumer.dispatch)({"type": "notify.message", "payload": {"message": "private"}})

    consumer.close.assert_awaited_once_with(code=consumer.INVALID_SESSION_CLOSE_CODE)
    consumer.send_json.assert_not_awaited()


def test_receive_rejects_oversized_text_and_multibyte_payloads_before_decode():
    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 9})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self.decode_json = AsyncMock(side_effect=AssertionError("decode_json must not run"))
            self.receive_json = AsyncMock(side_effect=AssertionError("receive_json must not run"))
            self._websocket_closing = False

    # ASCII frame exceeding MAX_MESSAGE_BYTES
    ascii_consumer = _DummyConsumer()
    async_to_sync(ascii_consumer.receive)(text_data="a" * (ascii_consumer.MAX_MESSAGE_BYTES + 1))
    ascii_consumer.send_json.assert_awaited_once_with(
        {"type": "error", "code": "payload_too_large", "message": "消息过长"}
    )
    ascii_consumer.close.assert_awaited_once_with(code=ascii_consumer.PAYLOAD_TOO_LARGE_CLOSE_CODE)
    ascii_consumer.decode_json.assert_not_awaited()

    # Multi-byte UTF-8 frame under char limit but over byte limit
    cjk_consumer = _DummyConsumer()
    cjk_text = "汉" * (cjk_consumer.MAX_MESSAGE_BYTES // 3 + 1)
    assert len(cjk_text) < cjk_consumer.MAX_MESSAGE_BYTES
    assert len(cjk_text.encode("utf-8")) > cjk_consumer.MAX_MESSAGE_BYTES
    async_to_sync(cjk_consumer.receive)(text_data=cjk_text)
    cjk_consumer.send_json.assert_awaited_once_with(
        {"type": "error", "code": "payload_too_large", "message": "消息过长"}
    )
    cjk_consumer.close.assert_awaited_once_with(code=cjk_consumer.PAYLOAD_TOO_LARGE_CLOSE_CODE)
    cjk_consumer.decode_json.assert_not_awaited()

    # Oversized binary frame
    bin_consumer = _DummyConsumer()
    async_to_sync(bin_consumer.receive)(bytes_data=b"x" * (bin_consumer.MAX_MESSAGE_BYTES + 1))
    bin_consumer.send_json.assert_awaited_once_with(
        {"type": "error", "code": "payload_too_large", "message": "消息过长"}
    )
    bin_consumer.close.assert_awaited_once_with(code=bin_consumer.PAYLOAD_TOO_LARGE_CLOSE_CODE)


def test_receive_rate_limits_invalid_payload_responses_and_warnings(caplog):
    import logging

    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    now = [100.0]

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 11})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self._websocket_closing = False

        def _session_validation_now(self) -> float:
            return now[0]

    consumer = _DummyConsumer()
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        for _ in range(consumer.INVALID_PAYLOAD_MAX_PER_WINDOW + 5):
            async_to_sync(consumer.receive)(text_data="{bad")

    assert consumer.send_json.await_count == consumer.INVALID_PAYLOAD_MAX_PER_WINDOW
    malformed_logs = [rec for rec in caplog.records if "Malformed WebSocket payload ignored" in rec.getMessage()]
    assert len(malformed_logs) == 1

    # After response window elapses (but before log window elapses), error response resumes while log stays throttled.
    now[0] += consumer.INVALID_PAYLOAD_WINDOW_SECONDS
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(consumer.receive)(text_data="{bad")
    assert consumer.send_json.await_count == consumer.INVALID_PAYLOAD_MAX_PER_WINDOW + 1
    malformed_logs = [rec for rec in caplog.records if "Malformed WebSocket payload ignored" in rec.getMessage()]
    assert len(malformed_logs) == 1

    # After log window elapses, warning log resumes.
    now[0] += consumer.INVALID_PAYLOAD_LOG_INTERVAL_SECONDS
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(consumer.receive)(text_data="{bad")
    malformed_logs = [rec for rec in caplog.records if "Malformed WebSocket payload ignored" in rec.getMessage()]
    assert len(malformed_logs) == 2


def test_receive_allows_exact_max_message_bytes_and_handles_empty_frames():
    import json

    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 12})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self.receive_json = AsyncMock()
            self._websocket_closing = False

    # Exactly MAX_MESSAGE_BYTES UTF-8 JSON frame must pass through to receive_json.
    exact_consumer = _DummyConsumer()
    prefix = '{"v":"'
    suffix = '"}'
    payload = prefix + ("a" * (exact_consumer.MAX_MESSAGE_BYTES - len(prefix) - len(suffix))) + suffix
    assert len(payload.encode("utf-8")) == exact_consumer.MAX_MESSAGE_BYTES
    async_to_sync(exact_consumer.receive)(text_data=payload)
    exact_consumer.receive_json.assert_awaited_once_with(json.loads(payload))
    exact_consumer.close.assert_not_awaited()

    # Empty / None frames return invalid_payload without closing.
    for text_data, bytes_data in ((None, None), ("", None), (None, b"")):
        empty_consumer = _DummyConsumer()
        async_to_sync(empty_consumer.receive)(text_data=text_data, bytes_data=bytes_data)
        empty_consumer.send_json.assert_awaited_once_with(
            {"type": "error", "code": "invalid_payload", "message": "消息格式错误"}
        )
        empty_consumer.close.assert_not_awaited()
        empty_consumer.receive_json.assert_not_awaited()


def test_receive_handles_lone_surrogate_and_short_circuits_when_closing(caplog):
    import logging

    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 13})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self.receive_json = AsyncMock()
            self._websocket_closing = False

    # Lone surrogate triggers UnicodeEncodeError path instead of crashing.
    surrogate_consumer = _DummyConsumer()
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(surrogate_consumer.receive)(text_data="\ud800")
    surrogate_consumer.send_json.assert_awaited_once_with(
        {"type": "error", "code": "invalid_payload", "message": "消息格式错误"}
    )
    surrogate_consumer.close.assert_not_awaited()
    surrogate_consumer.receive_json.assert_not_awaited()
    assert any("Malformed WebSocket payload ignored" in rec.getMessage() for rec in caplog.records)

    # Closing consumer ignores residual oversized frames without logging or sending.
    caplog.clear()
    closing_consumer = _DummyConsumer()
    closing_consumer._websocket_closing = True
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(closing_consumer.receive)(text_data="a" * (closing_consumer.MAX_MESSAGE_BYTES + 1))
    closing_consumer.send_json.assert_not_awaited()
    closing_consumer.close.assert_not_awaited()
    closing_consumer.receive_json.assert_not_awaited()
    assert caplog.records == []


def test_receive_warning_log_buckets_are_isolated(caplog):
    import logging

    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 14})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self.receive_json = AsyncMock()
            self._websocket_closing = False

    consumer = _DummyConsumer()
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(consumer.receive)(text_data="{bad")
        async_to_sync(consumer.receive)(text_data="null")
        async_to_sync(consumer.receive)(text_data="a" * (consumer.MAX_MESSAGE_BYTES + 1))

    messages = [rec.getMessage() for rec in caplog.records]
    assert sum("Malformed WebSocket payload ignored" in msg for msg in messages) == 1
    assert sum("Non-object WebSocket payload ignored" in msg for msg in messages) == 1
    assert sum("Oversized WebSocket payload rejected" in msg for msg in messages) == 1


def test_receive_handles_deeply_nested_json_without_recursion_error(caplog):
    import logging

    from channels.generic.websocket import AsyncJsonWebsocketConsumer

    from websocket.close_codes import APPLICATION_CLOSE_CODES, PAYLOAD_TOO_LARGE_CLOSE_CODE
    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    assert PAYLOAD_TOO_LARGE_CLOSE_CODE == 4413
    assert PAYLOAD_TOO_LARGE_CLOSE_CODE in APPLICATION_CLOSE_CODES

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": type("U", (), {"id": 15})(), "path": "/ws/test/"}
            self.send_json = AsyncMock()
            self.close = AsyncMock()
            self.receive_json = AsyncMock()
            self._websocket_closing = False

    nested = "[" * 32000 + "]" * 32000
    assert len(nested.encode("utf-8")) < SingleSessionWebSocketMixin.MAX_MESSAGE_BYTES
    consumer = _DummyConsumer()
    with caplog.at_level(logging.WARNING, logger="websocket.consumers.session_guard"):
        async_to_sync(consumer.receive)(text_data=nested)

    consumer.send_json.assert_awaited_once_with({"type": "error", "code": "invalid_payload", "message": "消息格式错误"})
    consumer.close.assert_not_awaited()
    consumer.receive_json.assert_not_awaited()
    assert any("Malformed WebSocket payload ignored" in rec.getMessage() for rec in caplog.records)


def test_online_stats_heartbeat_revalidates_staff_without_touching_online_presence(monkeypatch):
    import asyncio

    from websocket.consumers.online_stats import OnlineStatsConsumer
    from websocket.consumers.session_guard import WebSocketSessionValidationResult

    consumer = OnlineStatsConsumer()
    consumer.user_id = 99
    consumer.is_real_user = False
    consumer._ensure_valid_session = AsyncMock(return_value=WebSocketSessionValidationResult.INVALID)
    consumer.touch_online_user = AsyncMock()
    consumer._refresh_and_broadcast_stats_best_effort = AsyncMock()
    consumer.close = AsyncMock()

    sleep_calls = 0

    async def _fast_sleep(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    async_to_sync(consumer._heartbeat_loop)()

    assert sleep_calls == 1
    consumer._ensure_valid_session.assert_awaited_once_with(force=True)
    consumer.touch_online_user.assert_not_awaited()
    consumer._refresh_and_broadcast_stats_best_effort.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=consumer.INVALID_SESSION_CLOSE_CODE)
