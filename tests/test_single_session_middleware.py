import pytest
from django.core.cache import cache
from django.db import DatabaseError
from django.test import override_settings
from django_redis.exceptions import ConnectionInterrupted

from accounts.models import UserActiveSession
from accounts.utils import USER_SESSION_CACHE_PREFIX, USER_SESSION_CACHE_TTL


@pytest.mark.django_db
def test_single_session_middleware_logs_out_stale_session(client, django_user_model):
    user = django_user_model.objects.create_user(username="single_session_mw", password="pass123")
    client.force_login(user)

    UserActiveSession.objects.filter(user=user).update(session_key="canonical-session-key")
    cache.set(
        f"{USER_SESSION_CACHE_PREFIX}{user.id}",
        "canonical-session-key",
        timeout=USER_SESSION_CACHE_TTL,
    )

    response = client.get("/health/live")

    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_single_session_middleware_keeps_matching_session(client, django_user_model):
    user = django_user_model.objects.create_user(username="single_session_ok", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    UserActiveSession.objects.filter(user=user).update(session_key=current_session_key)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert client.session.get("_auth_user_id") == str(user.id)


@pytest.mark.django_db
def test_single_session_middleware_backfills_missing_authoritative_record(client, django_user_model):
    user = django_user_model.objects.create_user(username="single_session_backfill", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    response = client.get("/health/live")

    assert response.status_code == 200
    assert UserActiveSession.objects.get(user=user).session_key == current_session_key
    assert client.session.get("_auth_user_id") == str(user.id)


@pytest.mark.django_db
def test_single_session_middleware_backfills_authoritative_record_from_legacy_cache(client, django_user_model):
    user = django_user_model.objects.create_user(username="single_session_legacy_cache", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key
    cache.set(
        f"{USER_SESSION_CACHE_PREFIX}{user.id}",
        current_session_key,
        timeout=USER_SESSION_CACHE_TTL,
    )

    response = client.get("/health/live")

    assert response.status_code == 200
    assert UserActiveSession.objects.get(user=user).session_key == current_session_key
    assert client.session.get("_auth_user_id") == str(user.id)


@pytest.mark.django_db
def test_single_session_middleware_rechecks_db_when_verify_marker_cache_write_fails(
    client, django_user_model, monkeypatch
):
    user = django_user_model.objects.create_user(username="single_session_verify_fallback", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    UserActiveSession.objects.filter(user=user).update(session_key="canonical-session-key")
    cache.set(
        f"{USER_SESSION_CACHE_PREFIX}{user.id}",
        current_session_key,
        timeout=USER_SESSION_CACHE_TTL,
    )

    original_add = cache.add

    def fake_add(key, value, timeout=None):
        if key.endswith(":verified"):
            raise ConnectionInterrupted("cache add down")
        return original_add(key, value, timeout=timeout)

    monkeypatch.setattr("core.middleware.single_session.cache.add", fake_add)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_single_session_middleware_runtime_marker_verify_cache_error_bubbles_up(client, django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="single_session_runtime_marker", password="pass123")
    client.force_login(user)

    original_add = cache.add

    def fake_add(key, value, timeout=None):
        if key.endswith(":verified"):
            raise RuntimeError("cache add down")
        return original_add(key, value, timeout=timeout)

    monkeypatch.setattr("core.middleware.single_session.cache.add", fake_add)

    with pytest.raises(RuntimeError, match="cache add down"):
        client.get("/health/live")


@pytest.mark.django_db
def test_single_session_middleware_cache_get_programming_error_bubbles_up(client, django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="single_session_cache_get_bug", password="pass123")
    client.force_login(user)

    monkeypatch.setattr(
        "core.middleware.single_session.cache.get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("broken single-session cache read contract")),
    )

    with pytest.raises(AssertionError, match="broken single-session cache read contract"):
        client.get("/health/live")


@pytest.mark.django_db
@override_settings(SINGLE_SESSION_FAIL_OPEN=True)
def test_single_session_middleware_keeps_session_when_authoritative_lookup_errors(
    client, django_user_model, monkeypatch
):
    user = django_user_model.objects.create_user(username="single_session_fail_open", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    def fake_load_active_session_key(_user_id):
        raise DatabaseError("db unavailable")

    monkeypatch.setattr("core.middleware.single_session._load_active_session_key", fake_load_active_session_key)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert client.session.get("_auth_user_id") == str(user.id)
    assert client.session.session_key == current_session_key


@pytest.mark.django_db
@override_settings(SINGLE_SESSION_FAIL_OPEN=False)
def test_single_session_middleware_returns_503_without_logout_in_fail_closed_mode(
    client, django_user_model, monkeypatch
):
    user = django_user_model.objects.create_user(username="single_session_fail_closed", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    def fake_load_active_session_key(_user_id):
        raise DatabaseError("db unavailable")

    def forbidden_logout(_request):
        raise AssertionError("logout must not be called when single-session validation is unavailable")

    monkeypatch.setattr("core.middleware.single_session._load_active_session_key", fake_load_active_session_key)
    monkeypatch.setattr("core.middleware.single_session.logout", forbidden_logout)

    response = client.get("/health/live")

    assert response.status_code == 503
    assert response["Retry-After"] == "2"
    assert response["Cache-Control"] == "no-store"
    assert response["Content-Type"].startswith("text/html")
    assert client.session.get("_auth_user_id") == str(user.id)
    assert client.session.session_key == current_session_key


@pytest.mark.django_db
@override_settings(SINGLE_SESSION_FAIL_OPEN=False)
@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/health/live", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}),
        ("/health/live", {"HTTP_ACCEPT": "application/json"}),
        ("/api/map/status/", {}),
        ("/guilds/api/pvp/refresh/", {}),
    ],
)
def test_single_session_middleware_returns_json_503_for_ajax_json_or_api_requests(
    client, django_user_model, monkeypatch, path, headers
):
    user = django_user_model.objects.create_user(username="single_session_fail_closed_json", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    monkeypatch.setattr(
        "core.middleware.single_session._load_active_session_key",
        lambda _user_id: (_ for _ in ()).throw(DatabaseError("db unavailable")),
    )
    monkeypatch.setattr(
        "core.middleware.single_session.logout",
        lambda _request: (_ for _ in ()).throw(AssertionError("logout must not run on 503")),
    )

    response = client.get(path, **headers)

    assert response.status_code == 503
    assert response["Retry-After"] == "2"
    assert response["Cache-Control"] == "no-store"
    assert response.json() == {"success": False, "error": "系统繁忙，请稍后再试"}
    assert client.session.get("_auth_user_id") == str(user.id)
    assert client.session.session_key == current_session_key


@pytest.mark.django_db
def test_single_session_middleware_rejects_cache_mismatch_when_db_record_deleted(client, django_user_model):
    user = django_user_model.objects.create_user(username="single_session_force_logout", password="pass123")
    client.force_login(user)

    # 模拟管理员删除 UserActiveSession 强制登出，而缓存仍残留另一个会话键。
    UserActiveSession.objects.filter(user=user).delete()
    cache.set(
        f"{USER_SESSION_CACHE_PREFIX}{user.id}",
        "other-session-key",
        timeout=USER_SESSION_CACHE_TTL,
    )

    response = client.get("/health/live")

    assert response.status_code == 200
    assert "_auth_user_id" not in client.session
    assert UserActiveSession.objects.filter(user=user).exists() is False


@pytest.mark.django_db
def test_single_session_middleware_allows_current_session_when_db_matches_despite_stale_cache(
    client, django_user_model
):
    user = django_user_model.objects.create_user(username="single_session_stale_cache_ok", password="pass123")
    client.force_login(user)
    current_session_key = client.session.session_key

    UserActiveSession.objects.update_or_create(user=user, defaults={"session_key": current_session_key})
    cache.set(
        f"{USER_SESSION_CACHE_PREFIX}{user.id}",
        "stale-other-session-key",
        timeout=USER_SESSION_CACHE_TTL,
    )

    response = client.get("/health/live")

    assert response.status_code == 200
    assert client.session.get("_auth_user_id") == str(user.id)
    assert cache.get(f"{USER_SESSION_CACHE_PREFIX}{user.id}") == current_session_key
