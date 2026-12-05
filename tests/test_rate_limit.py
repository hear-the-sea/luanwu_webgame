from __future__ import annotations

import json

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from redis.exceptions import RedisError

from core.utils.rate_limit import clear_local_rate_limit_fallback, rate_limit_page_get, rate_limit_redirect

User = get_user_model()


def _attach_session_and_messages(request):
    SessionMiddleware(lambda req: None).process_request(request)
    request.session.save()
    request._messages = FallbackStorage(request)


@rate_limit_redirect("test_rate_limit", limit=1, window_seconds=60, redirect_url="/rate-limit")
def _limited_view(request):
    return HttpResponse("ok")


class RateLimitRedirectTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(username="tester", password="pass")

    def test_rate_limit_redirect_triggers(self):
        request = self.factory.post("/test")
        request.user = self.user
        _attach_session_and_messages(request)

        response = _limited_view(request)
        self.assertEqual(response.status_code, 200)

        response = _limited_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/rate-limit")

    def test_rate_limit_redirect_returns_busy_when_cache_down(self):
        request = self.factory.post("/test")
        request.user = self.user
        _attach_session_and_messages(request)

        original_add = cache.add

        def raise_redis_error(*args, **kwargs):
            raise RedisError("cache unavailable")

        try:
            cache.add = raise_redis_error
            response = _limited_view(request)
        finally:
            cache.add = original_add

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/rate-limit")
        self.assertEqual([str(message) for message in get_messages(request)], ["系统繁忙，请稍后再试"])

    def test_rate_limit_redirect_blank_key_func_falls_back(self):
        @rate_limit_redirect(
            "test_rate_limit_blank_key",
            limit=1,
            window_seconds=60,
            redirect_url="/rate-limit",
            key_func=lambda _req: "   ",
        )
        def limited_view(request):
            return HttpResponse("ok")

        request = self.factory.post("/test")
        request.user = self.user
        _attach_session_and_messages(request)

        first = limited_view(request)
        second = limited_view(request)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(second["Location"], "/rate-limit")

    def test_rate_limit_redirect_key_func_error_bubbles_up(self):
        def bad_key_func(_request):
            raise RuntimeError("boom")

        @rate_limit_redirect(
            "test_rate_limit_bad_key",
            limit=1,
            window_seconds=60,
            redirect_url="/rate-limit",
            key_func=bad_key_func,
        )
        def limited_view(request):
            return HttpResponse("ok")

        request = self.factory.post("/test")
        request.user = self.user
        _attach_session_and_messages(request)

        with self.assertRaisesRegex(RuntimeError, "boom"):
            limited_view(request)

    def test_rate_limit_redirect_ajax_returns_json_when_limited(self):
        request = self.factory.post(
            "/test",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        request.user = self.user
        _attach_session_and_messages(request)

        first = _limited_view(request)
        second = _limited_view(request)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        payload = json.loads(second.content.decode("utf-8"))
        self.assertEqual(payload["success"], False)
        self.assertIn("频繁", payload["error"])

    def test_rate_limit_redirect_ajax_returns_json_when_cache_down(self):
        request = self.factory.post(
            "/test",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        request.user = self.user
        _attach_session_and_messages(request)

        original_add = cache.add

        def raise_redis_error(*args, **kwargs):
            raise RedisError("cache unavailable")

        try:
            cache.add = raise_redis_error
            response = _limited_view(request)
        finally:
            cache.add = original_add

        self.assertEqual(response.status_code, 503)
        payload = json.loads(response.content.decode("utf-8"))
        self.assertEqual(payload["success"], False)
        self.assertIn("繁忙", payload["error"])

    def test_rate_limit_redirect_programming_error_bubbles_up(self):
        request = self.factory.post("/test")
        request.user = self.user
        _attach_session_and_messages(request)

        original_add = cache.add

        def raise_programming_error(*args, **kwargs):
            raise AssertionError("broken cache contract")

        try:
            cache.add = raise_programming_error
            with self.assertRaisesRegex(AssertionError, "broken cache contract"):
                _limited_view(request)
        finally:
            cache.add = original_add


def test_rate_limit_redirect_rejects_non_positive_limit():
    with pytest.raises(AssertionError, match="positive limit"):
        rate_limit_redirect("bad", limit=0, window_seconds=60)


def test_rate_limit_redirect_rejects_non_positive_window():
    with pytest.raises(AssertionError, match="positive window_seconds"):
        rate_limit_redirect("bad", limit=1, window_seconds=0)


@pytest.mark.django_db
@pytest.mark.parametrize("count", [None, 2])
@pytest.mark.parametrize(
    ("next_url", "referer", "expected"),
    [
        ("/manor/?category=military#building-1", "/other", "/manor/?category=military#building-1"),
        ("/guests/?page=2", "", "/guests/?page=2"),
        ("https://external.invalid/", "/origin", "/origin"),
        ("//external.invalid/", "/origin", "/origin"),
        ("", "/origin", "/origin"),
        ("", "https://external.invalid/", "/"),
    ],
)
def test_rate_limit_failure_keeps_safe_return_context(monkeypatch, count, next_url, referer, expected):
    from types import SimpleNamespace

    @rate_limit_redirect("return_context", limit=1, window_seconds=60)
    def limited_view(_request):
        raise AssertionError("limited action must not execute")

    request = RequestFactory().post("/action", {"next": next_url}, HTTP_REFERER=referer)
    request.user = SimpleNamespace(is_authenticated=True, pk=1)
    _attach_session_and_messages(request)
    monkeypatch.setattr("core.utils.rate_limit._get_rate_limit_count", lambda *_args: count)

    response = limited_view(request)

    assert response.status_code == 302
    assert response.url == expected


@pytest.mark.django_db
def test_rate_limit_redirect_fallback_to_local_when_cache_down(monkeypatch):
    from types import SimpleNamespace

    clear_local_rate_limit_fallback()

    @rate_limit_redirect(
        "local_fallback_scope",
        limit=2,
        window_seconds=60,
        redirect_url="/fallback",
        fallback_to_local=True,
    )
    def fallback_view(_request):
        return HttpResponse("ok")

    def raise_redis_error(*_args, **_kwargs):
        raise RedisError("cache unavailable")

    monkeypatch.setattr(cache, "add", raise_redis_error)
    factory = RequestFactory()
    user = SimpleNamespace(is_authenticated=True, pk=99, is_staff=False, is_superuser=False)

    try:
        for _ in range(2):
            request = factory.post("/action")
            request.user = user
            _attach_session_and_messages(request)
            response = fallback_view(request)
            assert response.status_code == 200

        blocked_request = factory.post("/action")
        blocked_request.user = user
        _attach_session_and_messages(blocked_request)
        blocked = fallback_view(blocked_request)
        assert blocked.status_code == 302
        assert blocked.url == "/fallback"
        assert [str(message) for message in get_messages(blocked_request)] == ["操作过于频繁，请稍后再试"]
    finally:
        clear_local_rate_limit_fallback()


@pytest.mark.django_db
def test_rate_limit_page_get_enforces_user_and_ip_dimensions_and_sets_retry_after(settings):
    from types import SimpleNamespace

    cache.clear()
    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    settings.HEAVY_PAGE_GET_USER_LIMIT = 2
    settings.HEAVY_PAGE_GET_IP_LIMIT = 3
    settings.HEAVY_PAGE_GET_WINDOW_SECONDS = 60

    @rate_limit_page_get("test_heavy_page_get", retry_after_seconds=7)
    def heavy_page(_request):
        return HttpResponse("ok")

    factory = RequestFactory()
    user_a = SimpleNamespace(is_authenticated=True, pk=101, is_staff=False, is_superuser=False)
    user_b = SimpleNamespace(is_authenticated=True, pk=102, is_staff=False, is_superuser=False)

    # 同一账号前 2 次放行，第 3 次触发账号维度 429
    for _ in range(2):
        req = factory.get("/manor/warehouse/", REMOTE_ADDR="10.0.0.10")
        req.user = user_a
        assert heavy_page(req).status_code == 200

    req_user_limited = factory.get("/manor/warehouse/", REMOTE_ADDR="10.0.0.10")
    req_user_limited.user = user_a
    resp_user_limited = heavy_page(req_user_limited)
    assert resp_user_limited.status_code == 429
    assert resp_user_limited["Retry-After"] == "7"
    assert "页面访问过于频繁" in resp_user_limited.content.decode("utf-8")

    # 另一账号同 IP：前 1 次仍在 IP 额度内（此前仅 2 次走到 IP 维度），第 2 次触发 IP 维度 429
    req_b1 = factory.get("/manor/warehouse/", REMOTE_ADDR="10.0.0.10")
    req_b1.user = user_b
    assert heavy_page(req_b1).status_code == 200

    req_b2 = factory.get(
        "/manor/warehouse/",
        REMOTE_ADDR="10.0.0.10",
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        HTTP_ACCEPT="application/json",
    )
    req_b2.user = user_b
    resp_ip_limited = heavy_page(req_b2)
    assert resp_ip_limited.status_code == 429
    assert resp_ip_limited["Retry-After"] == "7"
    assert json.loads(resp_ip_limited.content.decode("utf-8"))["success"] is False


@pytest.mark.django_db
def test_rate_limit_page_get_skips_staff_and_disabled_setting_and_falls_back_locally(settings, monkeypatch):
    from types import SimpleNamespace

    cache.clear()
    clear_local_rate_limit_fallback()
    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    settings.HEAVY_PAGE_GET_USER_LIMIT = 1
    settings.HEAVY_PAGE_GET_IP_LIMIT = 1
    settings.HEAVY_PAGE_GET_WINDOW_SECONDS = 60

    @rate_limit_page_get("test_heavy_page_fallback")
    def heavy_page(_request):
        return HttpResponse("ok")

    factory = RequestFactory()
    staff = SimpleNamespace(is_authenticated=True, pk=201, is_staff=True, is_superuser=False)
    for _ in range(3):
        req = factory.get("/trade/", REMOTE_ADDR="10.0.0.20")
        req.user = staff
        assert heavy_page(req).status_code == 200

    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = False
    normal = SimpleNamespace(is_authenticated=True, pk=202, is_staff=False, is_superuser=False)
    for _ in range(3):
        req = factory.get("/trade/", REMOTE_ADDR="10.0.0.21")
        req.user = normal
        assert heavy_page(req).status_code == 200

    # Redis 异常时走本地降级限速（返回 200 -> 429，不返回 503）
    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    monkeypatch.setattr(cache, "add", lambda *_a, **_kw: (_ for _ in ()).throw(RedisError("redis down")))
    try:
        req1 = factory.get("/trade/", REMOTE_ADDR="10.0.0.22")
        req1.user = normal
        assert heavy_page(req1).status_code == 200

        req2 = factory.get("/trade/", REMOTE_ADDR="10.0.0.22")
        req2.user = normal
        resp2 = heavy_page(req2)
        assert resp2.status_code == 429
        assert resp2["Retry-After"] == "5"
    finally:
        clear_local_rate_limit_fallback()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    ["gameplay:warehouse", "trade:trade", "guests:roster", "gameplay:tasks"],
)
def test_heavy_page_views_apply_gentle_page_get_rate_limit(client, django_user_model, settings, url_name):
    from django.urls import reverse

    from gameplay.services.manor.core import ensure_manor

    cache.clear()
    user = django_user_model.objects.create_user(username=f"rl_{url_name.replace(':', '_')}", password="pass123")
    ensure_manor(user)
    client.force_login(user)

    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    settings.HEAVY_PAGE_GET_USER_LIMIT = 2
    settings.WAREHOUSE_PAGE_GET_USER_LIMIT = 2
    settings.HEAVY_PAGE_GET_IP_LIMIT = 10
    settings.HEAVY_PAGE_GET_WINDOW_SECONDS = 60

    url = reverse(url_name)
    assert client.get(url).status_code == 200
    assert client.get(url).status_code == 200
    limited = client.get(url)
    assert limited.status_code == 429
    assert limited["Retry-After"] == "5"


@pytest.mark.django_db
def test_warehouse_page_get_uses_dedicated_relaxed_user_limit(client, django_user_model, settings):
    from django.urls import reverse

    from gameplay.services.manor.core import ensure_manor

    cache.clear()
    assert settings.WAREHOUSE_PAGE_GET_USER_LIMIT == 60
    user = django_user_model.objects.create_user(username="rl_warehouse_dedicated", password="pass123")
    ensure_manor(user)
    client.force_login(user)

    settings.HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = True
    settings.HEAVY_PAGE_GET_USER_LIMIT = 1
    settings.WAREHOUSE_PAGE_GET_USER_LIMIT = 3
    settings.HEAVY_PAGE_GET_IP_LIMIT = 10
    settings.HEAVY_PAGE_GET_WINDOW_SECONDS = 60

    url = reverse("gameplay:warehouse")
    for _ in range(3):
        assert client.get(url).status_code == 200
    limited = client.get(url)
    assert limited.status_code == 429
    assert limited["Retry-After"] == "5"


@pytest.mark.django_db
def test_guest_allocate_points_allows_99_point_burst_and_caps_at_240(client, django_user_model):
    from django.urls import reverse

    from gameplay.services.manor.core import ensure_manor
    from guests.models import Guest, GuestTemplate

    cache.clear()
    user = django_user_model.objects.create_user(username="rl_alloc_99", password="pass123")
    manor = ensure_manor(user)
    template, _ = GuestTemplate.objects.get_or_create(
        key="rl_alloc_test_guest",
        defaults={"name": "加点测试门客", "rarity": "common"},
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        custom_name="加点测试门客",
        level=100,
        attribute_points=105,
        force=10,
        intellect=10,
        defense_stat=10,
        agility=10,
        luck=10,
        current_hp=100,
    )
    client.force_login(user)

    url = reverse("guests:allocate_points", args=[guest.pk])
    payload = {"guest": str(guest.pk), "attribute": "force", "points": "1"}
    headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_ACCEPT": "application/json"}

    for _ in range(99):
        resp = client.post(url, payload, **headers)
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    guest.refresh_from_db()
    assert guest.force == 109
    assert guest.attribute_points == 6

    cache.set(f"rl:guest_allocate_points:user:{user.pk}", 239, timeout=60)
    resp_240 = client.post(url, payload, **headers)
    assert resp_240.status_code == 200
    assert resp_240.json()["success"] is True

    resp_241 = client.post(url, payload, **headers)
    assert resp_241.status_code == 429
    assert resp_241.json()["success"] is False
