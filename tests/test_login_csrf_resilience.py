from __future__ import annotations

import re

import pytest
from django.core.cache import cache
from django.http import UnreadablePostError
from django.test import Client
from django.urls import reverse

from accounts import login_throttle
from accounts.email_verification import build_email_verification_token
from core.views.csrf import csrf_failure

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolated_login_cache():
    cache.clear()
    login_throttle._LOCAL_LOGIN_CACHE.clear()
    yield
    cache.clear()
    login_throttle._LOCAL_LOGIN_CACHE.clear()


def _extract_csrf_token(html: str) -> str:
    match = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', html)
    assert match is not None, "Expected hidden csrfmiddlewaretoken input in HTML"
    return match.group(1)


def test_login_page_renders_double_submit_guard_and_script(client):
    response = client.get(reverse("accounts:login"))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "data-login-form" in body
    assert "data-login-submit" in body
    assert "js/login-page.js" in body
    assert "no-store" in response.headers.get("Cache-Control", "")


def test_authenticated_user_visiting_login_page_redirects_to_safe_target(client, django_user_model):
    user = django_user_model.objects.create_user(username="already_logged_in", password="StrongPass123!")
    client.force_login(user)

    login_url = reverse("accounts:login")
    home_redirect = client.get(login_url)
    assert home_redirect.status_code == 302
    assert home_redirect["Location"] == reverse("home")
    assert "no-store" in home_redirect.headers.get("Cache-Control", "")

    next_redirect = client.get(f"{login_url}?next=/manor/map/")
    assert next_redirect.status_code == 302
    assert next_redirect["Location"] == "/manor/map/"

    unsafe_redirect = client.get(f"{login_url}?next=https://evil.example/phish")
    assert unsafe_redirect.status_code == 302
    assert unsafe_redirect["Location"] == reverse("home")

    # 自引用 next=/accounts/login/ 不得触发 Django LoginView 的重定向循环 ValueError (500)。
    self_redirect = client.get(f"{login_url}?next={login_url}")
    assert self_redirect.status_code == 302
    assert self_redirect["Location"] == reverse("home")

    self_redirect_with_query = client.get(f"{login_url}?next={login_url}%3Ffoo%3D1")
    assert self_redirect_with_query.status_code == 302
    assert self_redirect_with_query["Location"] == reverse("home")


def test_locked_login_response_sets_never_cache_headers(client, django_user_model, monkeypatch):
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 1)
    user = django_user_model.objects.create_user(username="locked_cache_user", password="StrongPass123!")
    login_url = reverse("accounts:login")

    first = client.post(login_url, {"username": user.username, "password": "wrong"}, REMOTE_ADDR="203.0.113.80")
    assert first.status_code == 200

    locked = client.post(
        login_url,
        {"username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.80",
    )
    assert locked.status_code == 200
    assert "登录尝试次数过多" in locked.content.decode("utf-8")
    cache_control = locked.headers.get("Cache-Control", "")
    assert "no-store" in cache_control
    assert "no-cache" in cache_control


def test_duplicate_login_post_with_stale_csrf_token_after_success_redirects_safely(django_user_model):
    """复现生产 22:38 场景：首次登录成功轮换 csrftoken 后，紧随其后的旧表单重复提交应安全跳转而非 403。"""
    user = django_user_model.objects.create_user(username="double_tap_player", password="StrongPass123!")
    csrf_client = Client(enforce_csrf_checks=True)
    login_url = reverse("accounts:login")

    page = csrf_client.get(f"{login_url}?next=/manor/technology/")
    assert page.status_code == 200
    old_token = _extract_csrf_token(page.content.decode("utf-8"))
    old_cookie = csrf_client.cookies["csrftoken"].value

    # 第一次登录成功，Django 调用 rotate_token() 刷新浏览器 csrftoken Cookie。
    first_post = csrf_client.post(
        f"{login_url}?next=/manor/technology/",
        {
            "csrfmiddlewaretoken": old_token,
            "username": user.username,
            "password": "StrongPass123!",
        },
        REMOTE_ADDR="203.0.113.81",
    )
    assert first_post.status_code == 302
    assert first_post["Location"] == "/manor/technology/"
    assert csrf_client.cookies["csrftoken"].value != old_cookie

    # 第二次提交携带着已轮换的新 Cookie + 旧表单 Token，应安全回到目标页而非弹 403。
    duplicate_post = csrf_client.post(
        f"{login_url}?next=/manor/technology/",
        {
            "csrfmiddlewaretoken": old_token,
            "username": user.username,
            "password": "StrongPass123!",
        },
        REMOTE_ADDR="203.0.113.81",
    )
    assert duplicate_post.status_code == 302
    assert duplicate_post["Location"] == "/manor/technology/"
    assert "no-store" in duplicate_post.headers.get("Cache-Control", "")

    # 恶意外部 next 及剥离域名后变为协议相对地址的同域双斜杠/反斜杠路径均不得形成开放重定向。
    for malicious_next in (
        "https://evil.example/steal",
        "http://testserver//evil.example/steal",
        "http://testserver/\\evil.example/steal",
    ):
        unsafe_duplicate_post = csrf_client.post(
            f"{login_url}?next={malicious_next}",
            {
                "csrfmiddlewaretoken": old_token,
                "username": user.username,
                "password": "StrongPass123!",
            },
            REMOTE_ADDR="203.0.113.81",
        )
        assert unsafe_duplicate_post.status_code == 302
        assert unsafe_duplicate_post["Location"] == reverse("home")


def test_synced_rotated_csrf_cookie_in_hidden_field_passes_django_csrf_check(django_user_model):
    """前端在 Cookie 轮换后将最新 csrftoken 同步到隐藏表单字段时，应能顺利通过 Django CSRF 校验。"""
    user = django_user_model.objects.create_user(username="synced_cookie_player", password="StrongPass123!")
    csrf_client = Client(enforce_csrf_checks=True)
    login_url = reverse("accounts:login")

    page = csrf_client.get(login_url)
    assert page.status_code == 200

    # 模拟其他标签页登录再退出后，浏览器持有新的 csrftoken Cookie。
    csrf_client.cookies["csrftoken"] = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
    fresh_cookie_secret = csrf_client.cookies["csrftoken"].value

    response = csrf_client.post(
        login_url,
        {
            "csrfmiddlewaretoken": fresh_cookie_secret,
            "username": user.username,
            "password": "StrongPass123!",
        },
        REMOTE_ADDR="203.0.113.82",
    )
    assert response.status_code == 302
    assert csrf_client.session.get("_auth_user_id") == str(user.pk)


def test_cross_origin_and_missing_cookie_login_posts_still_return_403_even_when_authenticated(django_user_model):
    user = django_user_model.objects.create_user(username="strict_origin_player", password="StrongPass123!")
    csrf_client = Client(enforce_csrf_checks=True)
    login_url = reverse("accounts:login")

    page = csrf_client.get(login_url)
    old_token = _extract_csrf_token(page.content.decode("utf-8"))
    first_post = csrf_client.post(
        login_url,
        {"csrfmiddlewaretoken": old_token, "username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.83",
    )
    assert first_post.status_code == 302

    # 跨站 Origin 仍必须严格 403，不得因为已登录被重定向放过。
    cross_origin = csrf_client.post(
        login_url,
        {"csrfmiddlewaretoken": old_token, "username": user.username, "password": "StrongPass123!"},
        HTTP_ORIGIN="https://evil.example",
        REMOTE_ADDR="203.0.113.83",
    )
    assert cross_origin.status_code == 403

    # 缺少表单 Token 仍必须严格 403。
    missing_token = csrf_client.post(
        login_url,
        {"username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.83",
    )
    assert missing_token.status_code == 403

    # 缺少 CSRF Cookie 仍必须严格 403 并给出安全会话凭证提示。
    del csrf_client.cookies["csrftoken"]
    missing_cookie = csrf_client.post(
        login_url,
        {"csrfmiddlewaretoken": old_token, "username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.83",
    )
    assert missing_cookie.status_code == 403
    assert "未携带安全会话凭证" in missing_cookie.content.decode("utf-8")


def test_anonymous_stale_login_csrf_returns_friendly_403_with_safe_retry_link():
    csrf_client = Client(enforce_csrf_checks=True)
    login_url = reverse("accounts:login")

    page = csrf_client.get(f"{login_url}?next=/manor/arena/")
    old_token = _extract_csrf_token(page.content.decode("utf-8"))
    csrf_client.cookies["csrftoken"] = "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4"

    failed = csrf_client.post(
        f"{login_url}?next=/manor/arena/",
        {"csrfmiddlewaretoken": old_token, "username": "nobody", "password": "wrong"},
        REMOTE_ADDR="203.0.113.84",
    )
    assert failed.status_code == 403
    assert "no-store" in failed.headers.get("Cache-Control", "")
    body = failed.content.decode("utf-8")
    assert "登录页面已过期" in body
    assert "重新打开登录页" in body
    assert f'href="{login_url}?next=%2Fmanor%2Farena%2F"' in body

    unsafe_next = csrf_client.post(
        f"{login_url}?next=https://evil.example/login",
        {"csrfmiddlewaretoken": old_token, "username": "nobody", "password": "wrong"},
        REMOTE_ADDR="203.0.113.84",
    )
    assert unsafe_next.status_code == 403
    unsafe_body = unsafe_next.content.decode("utf-8")
    assert "evil.example" not in unsafe_body
    assert f'href="{login_url}"' in unsafe_body


def test_admin_login_and_non_login_actions_keep_strict_403_on_csrf_failure(django_user_model):
    staff = django_user_model.objects.create_user(
        username="strict_csrf_staff",
        password="StrongPass123!",
        is_staff=True,
    )
    csrf_client = Client(enforce_csrf_checks=True)
    admin_login_url = reverse("admin:login")

    admin_page = csrf_client.get(admin_login_url)
    old_admin_token = _extract_csrf_token(admin_page.content.decode("utf-8"))
    csrf_client.force_login(staff)
    csrf_client.cookies["csrftoken"] = "b1b2b3b4b5b6b7b8b9b0c1c2c3c4c5c6"

    # 后台登录页即使已登录也不得跳过严格 403。
    admin_resp = csrf_client.post(
        admin_login_url,
        {"csrfmiddlewaretoken": old_admin_token, "username": staff.username, "password": "StrongPass123!"},
    )
    assert admin_resp.status_code == 403
    assert "登录页面已过期" in admin_resp.content.decode("utf-8")

    # 普通业务 POST 必须保持严格 403。
    logout_resp = csrf_client.post(
        reverse("accounts:logout"),
        {"csrfmiddlewaretoken": old_admin_token},
    )
    assert logout_resp.status_code == 403
    assert "页面状态已过期" in logout_resp.content.decode("utf-8")


def test_json_csrf_failure_returns_403_json_payload(django_user_model):
    user = django_user_model.objects.create_user(username="json_csrf_player", password="StrongPass123!")
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(user)
    csrf_client.cookies["csrftoken"] = "q1w2e3r4t5y6u7i8o9p0a1s2d3f4g5h6"

    response = csrf_client.post(
        reverse("accounts:logout"),
        HTTP_ACCEPT="application/json",
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert response.status_code == 403
    assert "no-store" in response.headers.get("Cache-Control", "")
    payload = response.json()
    assert payload["success"] is False
    assert "已过期" in payload["error"]


def test_csrf_failure_handles_unreadable_post_body_without_500():
    class _BrokenPostRequest:
        method = "POST"
        path = reverse("accounts:login")
        headers: dict[str, str] = {}
        META: dict[str, str] = {}
        GET = {"next": "/manor/arena/"}
        content_type = "application/x-www-form-urlencoded"
        user = None

        @property
        def POST(self):
            raise UnreadablePostError("client disconnected mid-body")

        def get_host(self):
            return "testserver"

        def is_secure(self):
            return False

    response = csrf_failure(_BrokenPostRequest(), reason="CSRF token missing.")  # type: ignore[arg-type]
    assert response.status_code == 403
    assert "no-store" in response.headers.get("Cache-Control", "")
    body = response.content.decode("utf-8")
    assert "重新打开登录页" in body
    assert f'href="{reverse("accounts:login")}?next=%2Fmanor%2Farena%2F"' in body


def test_verify_email_confirmation_page_sets_never_cache_and_double_submit_guard(client, django_user_model):
    user = django_user_model.objects.create_user(
        username="verify_guard_user",
        email="verify-guard@example.com",
        password="StrongPass123!",
    )
    user.is_active = False
    user.email_verified = False
    user.save(update_fields=("is_active", "email_verified"))

    token = build_email_verification_token(user)
    response = client.get(reverse("accounts:verify_email", kwargs={"token": token}))
    assert response.status_code == 200
    assert "no-store" in response.headers.get("Cache-Control", "")
    body = response.content.decode("utf-8")
    assert "data-login-form" in body
    assert "data-login-submit" in body
    assert "js/login-page.js" in body


def test_resolve_safe_return_url_blocks_protocol_relative_paths(rf):
    from core.utils.http import resolve_safe_return_url

    for malicious in (
        "https://testserver//evil.example/phish",
        "https://testserver/\\evil.example/phish",
        "http://testserver//evil.example/phish",
        "//evil.example/phish",
        "relative/no-leading-slash",
    ):
        req = rf.get(
            "/gameplay/buildings/",
            {"next": malicious},
            secure=malicious.startswith("https://"),
            HTTP_HOST="testserver",
        )
        assert resolve_safe_return_url(req, fallback_url="/") == "/"

    safe_req = rf.get(
        "/gameplay/buildings/",
        {"next": "https://testserver/manor/map/?region=east#top"},
        secure=True,
        HTTP_HOST="testserver",
    )
    assert resolve_safe_return_url(safe_req, fallback_url="/") == "/manor/map/?region=east#top"


def test_csrf_failure_does_not_parse_untrusted_post_and_handles_malformed_multipart():
    from django.core.exceptions import TooManyFieldsSent
    from django.http.multipartparser import MultiPartParserError

    post_accessed = {"count": 0}

    class _StrictRejectedPostRequest:
        method = "POST"
        path = reverse("accounts:login")
        headers: dict[str, str] = {}
        META: dict[str, str] = {"CONTENT_LENGTH": "128"}
        GET = {"next": "/manor/arena/"}
        content_type = "application/x-www-form-urlencoded"
        user = None

        @property
        def POST(self):
            post_accessed["count"] += 1
            raise AssertionError("untrusted cross-origin POST body must not be parsed")

        def get_host(self):
            return "testserver"

        def is_secure(self):
            return False

    resp_cross = csrf_failure(
        _StrictRejectedPostRequest(),  # type: ignore[arg-type]
        reason="Origin checking failed - https://evil.example does not match any trusted origins.",
    )
    assert resp_cross.status_code == 403
    assert post_accessed["count"] == 0

    class _MalformedStaleRequest(_StrictRejectedPostRequest):
        @property
        def POST(self):
            raise MultiPartParserError("broken boundary")

    resp_multipart = csrf_failure(
        _MalformedStaleRequest(),  # type: ignore[arg-type]
        reason="CSRF token from POST incorrect.",
    )
    assert resp_multipart.status_code == 403

    class _TooManyFieldsGetRequest(_StrictRejectedPostRequest):
        @property
        def GET(self):
            raise TooManyFieldsSent("too many GET fields")

    resp_too_many = csrf_failure(
        _TooManyFieldsGetRequest(),  # type: ignore[arg-type]
        reason="CSRF token missing.",
    )
    assert resp_too_many.status_code == 403


def test_duplicate_login_post_reads_next_from_multipart_post_body(django_user_model):
    """确认过期 Token 重复登录在 next 仅放于 POST 隐藏字段（含 multipart/form-data）时仍正确跳转。"""
    user = django_user_model.objects.create_user(username="double_tap_post_next", password="StrongPass123!")
    csrf_client = Client(enforce_csrf_checks=True)
    login_url = reverse("accounts:login")

    page = csrf_client.get(login_url)
    old_token = _extract_csrf_token(page.content.decode("utf-8"))
    first_post = csrf_client.post(
        login_url,
        {
            "csrfmiddlewaretoken": old_token,
            "username": user.username,
            "password": "StrongPass123!",
            "next": "/manor/arena/",
        },
        REMOTE_ADDR="203.0.113.85",
    )
    assert first_post.status_code == 302
    assert first_post["Location"] == "/manor/arena/"

    duplicate_post = csrf_client.post(
        login_url,
        {
            "csrfmiddlewaretoken": old_token,
            "username": user.username,
            "password": "StrongPass123!",
            "next": "/manor/arena/",
        },
        REMOTE_ADDR="203.0.113.85",
    )
    assert duplicate_post.status_code == 302
    assert duplicate_post["Location"] == "/manor/arena/"
