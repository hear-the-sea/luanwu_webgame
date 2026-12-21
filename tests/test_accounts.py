from unittest.mock import Mock

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db import IntegrityError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from redis.exceptions import RedisError

from accounts import login_throttle
from accounts import views as account_views
from accounts.forms import SignUpForm
from gameplay.services.manor.core import ensure_manor

User = get_user_model()


@pytest.mark.django_db
def test_user_can_register(client):
    response = client.post(
        reverse("accounts:register"),
        {
            "username": "test-user",
            "email": "test@example.com",
            "manor_name": "先锋庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
    )
    assert response.status_code == 200
    user = User.objects.get(username="test-user")
    assert user.manor.name == "先锋庄园"
    assert user.is_active is False
    assert user.email_verified is False


@pytest.mark.django_db
def test_register_view_rate_limits_repeated_requests_from_same_ip(client):
    cache.clear()
    url = reverse("accounts:register")

    for index in range(account_views.REGISTRATION_IP_LIMIT):
        response = client.post(url, {"username": f"invalid-{index}"}, REMOTE_ADDR="203.0.113.10")
        assert response.status_code == 200

    limited = client.post(url, {"username": "still-invalid"}, REMOTE_ADDR="203.0.113.10")

    assert limited.status_code == 302
    assert limited["Location"] == url
    assert User.objects.filter(username="still-invalid").exists() is False
    assert any("当前网络" in str(message) for message in get_messages(limited.wsgi_request))


@pytest.mark.django_db
def test_register_view_rate_limits_normalized_email_across_ips(client):
    cache.clear()
    url = reverse("accounts:register")

    for index in range(account_views.REGISTRATION_EMAIL_LIMIT):
        response = client.post(
            url,
            {"username": f"invalid-email-{index}", "email": " Target@Example.com "},
            REMOTE_ADDR=f"203.0.113.{20 + index}",
        )
        assert response.status_code == 200

    limited = client.post(
        url,
        {"username": "email-limited", "email": "target@example.com"},
        REMOTE_ADDR="203.0.113.99",
    )

    assert limited.status_code == 302
    assert limited["Location"] == url
    assert any("该邮箱" in str(message) for message in get_messages(limited.wsgi_request))


@pytest.mark.django_db
def test_register_view_fails_closed_when_rate_limit_cache_is_unavailable(client, monkeypatch):
    cache.clear()
    url = reverse("accounts:register")

    def _raise_cache_error(*_args, **_kwargs):
        raise RedisError("cache unavailable")

    monkeypatch.setattr(cache, "add", _raise_cache_error)
    response = client.post(
        url,
        {
            "username": "cache-failure-user",
            "email": "cache-failure@example.com",
            "manor_name": "缓存故障庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
        REMOTE_ADDR="203.0.113.120",
    )

    assert response.status_code == 302
    assert response["Location"] == url
    assert User.objects.filter(username="cache-failure-user").exists() is False
    assert [str(message) for message in get_messages(response.wsgi_request)] == ["系统繁忙，请稍后再试"]


@pytest.mark.django_db
@override_settings(TRUSTED_PROXY_IPS=["172.18.0.4"])
def test_registration_separates_players_behind_trusted_proxy(client):
    cache.clear()
    url = reverse("accounts:register")
    for index in range(account_views.REGISTRATION_IP_LIMIT + 2):
        response = client.post(
            url,
            {"email": f"separate-{index}@example.com"},
            REMOTE_ADDR="172.18.0.4",
            HTTP_X_FORWARDED_FOR=f"203.0.113.{index + 1}",
        )
        assert response.status_code == 200


@pytest.mark.django_db
@override_settings(TRUSTED_PROXY_IPS=[])
def test_registration_does_not_trust_unconfigured_forwarded_addresses(client):
    cache.clear()
    url = reverse("accounts:register")
    for index in range(account_views.REGISTRATION_IP_LIMIT):
        response = client.post(
            url,
            {"email": f"untrusted-{index}@example.com"},
            REMOTE_ADDR="172.18.0.4",
            HTTP_X_FORWARDED_FOR=f"203.0.113.{index + 1}",
        )
        assert response.status_code == 200
    limited = client.post(
        url,
        {"email": "new-player@example.com"},
        REMOTE_ADDR="172.18.0.4",
        HTTP_X_FORWARDED_FOR="203.0.113.99",
    )
    assert limited.status_code == 302
    assert any("当前网络" in str(message) for message in get_messages(limited.wsgi_request))


@pytest.mark.django_db
def test_user_email_blank_is_normalized_to_null():
    user = User.objects.create_user(username="email_null_user", password="pass123")
    user.refresh_from_db()
    assert user.email is None


@pytest.mark.django_db
def test_registration_throttle_can_be_disabled_and_restored(client, settings):
    cache.clear()
    url = reverse("accounts:register")
    ip = "172.18.0.2"
    email = "temporary-registration@example.com"
    ip_key = f"rl:registration_ip:ip:{ip}"
    email_key = f"rl:registration_email:email:{email}"
    cache.set(ip_key, 100, timeout=3600)
    cache.set(email_key, 100, timeout=3600)
    settings.REGISTRATION_RATE_LIMIT_ENABLED = False

    response = client.post(
        url,
        {
            "username": "temporary-registration",
            "email": email,
            "manor_name": "临时开放注册庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
        REMOTE_ADDR=ip,
    )
    assert response.status_code == 200
    user = User.objects.get(username="temporary-registration")
    assert user.is_active is False
    assert user.email_verified is False
    assert cache.get(ip_key) == 100
    assert cache.get(email_key) == 100

    settings.REGISTRATION_RATE_LIMIT_ENABLED = True
    limited = client.post(url, {"email": "another@example.com"}, REMOTE_ADDR=ip)
    assert limited.status_code == 302
    assert any("当前网络" in str(message) for message in get_messages(limited.wsgi_request))


@pytest.mark.django_db
@override_settings(REGISTRATION_RATE_LIMIT_ENABLED=False)
def test_disabled_registration_throttle_still_validates_form(client):
    cache.clear()
    response = client.post(reverse("accounts:register"), {"username": "invalid-open-registration"})
    assert response.status_code == 200
    assert response.context["form"].errors
    assert not User.objects.filter(username="invalid-open-registration").exists()


@pytest.mark.django_db
@override_settings(REGISTRATION_RATE_LIMIT_ENABLED=False)
def test_disabled_registration_throttle_preserves_email_quota(client, monkeypatch):
    monkeypatch.setattr(account_views, "is_email_send_quota_exhausted", lambda: True)
    response = client.post(
        reverse("accounts:register"),
        {
            "username": "quota-open-registration",
            "email": "quota-open@example.com",
            "manor_name": "注册额度庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
    )
    assert response.status_code == 200
    assert account_views.EMAIL_QUOTA_EXHAUSTED_MESSAGE in response.context["form"].non_field_errors()
    assert not User.objects.filter(username="quota-open-registration").exists()


@pytest.mark.django_db
def test_user_email_unique_constraint_is_enforced():
    User.objects.create_user(username="email_unique_1", email="Dup@Example.com", password="pass123")
    with pytest.raises(IntegrityError):
        User.objects.create_user(username="email_unique_2", email="dup@example.com", password="pass123")


@pytest.mark.django_db
def test_signup_form_rejects_duplicate_email_case_insensitive():
    User.objects.create_user(username="email_form_exists", email="used@example.com", password="pass123")
    form = SignUpForm(
        data={
            "username": "email_form_new",
            "email": " USED@EXAMPLE.COM ",
            "manor_name": "测试庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        }
    )
    assert form.is_valid() is False
    assert "email" in form.errors


@pytest.mark.django_db
def test_signup_form_requires_manor_name():
    form = SignUpForm(
        data={
            "username": "no_manor_name_user",
            "email": "no_manor_name@example.com",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        }
    )
    assert form.is_valid() is False
    assert "manor_name" in form.errors


@pytest.mark.django_db
def test_register_view_handles_integrity_error_duplicate_email_race(client, monkeypatch):
    User.objects.create_user(username="race_existing", email="race@example.com", password="pass123")

    monkeypatch.setattr("accounts.forms.SignUpForm.clean_email", lambda self: self.cleaned_data["email"])
    monkeypatch.setattr("accounts.forms.SignUpForm.validate_unique", lambda self: None)

    response = client.post(
        reverse("accounts:register"),
        {
            "username": "race_new_user",
            "email": "race@example.com",
            "manor_name": "竞速庄园A",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
    )
    assert response.status_code == 200
    assert User.objects.filter(username="race_new_user").exists() is False
    form = response.context["form"]
    assert "email" in form.errors
    assert any("该邮箱已注册" in msg for msg in form.errors["email"])


@pytest.mark.django_db
def test_register_view_handles_integrity_error_duplicate_username_race(client, monkeypatch):
    User.objects.create_user(username="race_same_name", email="race_name_old@example.com", password="pass123")

    monkeypatch.setattr("accounts.forms.SignUpForm.clean_email", lambda self: self.cleaned_data["email"])
    monkeypatch.setattr("accounts.forms.SignUpForm.clean_username", lambda self: self.cleaned_data["username"])
    monkeypatch.setattr("accounts.forms.SignUpForm.validate_unique", lambda self: None)

    response = client.post(
        reverse("accounts:register"),
        {
            "username": "race_same_name",
            "email": "race_name_new@example.com",
            "manor_name": "竞速庄园B",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
    )
    assert response.status_code == 200
    assert User.objects.filter(email="race_name_new@example.com").exists() is False
    form = response.context["form"]
    assert "username" in form.errors
    assert any("该用户名已存在" in msg for msg in form.errors["username"])


@pytest.mark.django_db
def test_register_view_handles_integrity_error_duplicate_manor_name_race(client, monkeypatch):
    owner = User(username="race_manor_owner")
    owner.set_password("pass123")
    User.objects.bulk_create([owner])
    owner = User.objects.get(username="race_manor_owner")
    ensure_manor(owner, initial_name="竞速庄园C")

    monkeypatch.setattr("accounts.forms.SignUpForm.clean_manor_name", lambda self: self.cleaned_data["manor_name"])

    response = client.post(
        reverse("accounts:register"),
        {
            "username": "race_new_manor_user",
            "email": "race_new_manor_user@example.com",
            "manor_name": "竞速庄园C",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
    )
    assert response.status_code == 200
    assert User.objects.filter(username="race_new_manor_user").exists() is False
    form = response.context["form"]
    assert "manor_name" in form.errors
    assert any("该庄园名称已被使用" in msg for msg in form.errors["manor_name"])


@pytest.mark.django_db
def test_register_page_uses_concise_hero_copy(client):
    response = client.get(reverse("accounts:register"))

    assert response.status_code == 200
    content = response.content.decode()
    assert "建立你的庄园势力" in content
    assert "完成注册并验证邮箱后，开启你的春秋霸业。" in content
    assert "新玩家招募" not in content
    assert "初始赠送基础资源" not in content
    assert "地区将影响地图首页默认显示范围" not in content
    assert "后续可通过成长与策略拓展势力" not in content


@pytest.mark.django_db
def test_register_page_shows_multi_account_ban_warning(client, settings):
    response = client.get(reverse("accounts:register"))

    assert response.status_code == 200
    content = response.content.decode()
    assert 'class="tw-alert-warning mt-4 text-sm" role="note"' in content
    assert "多账号封禁警告：" in content
    assert "每人最多允许拥有 <strong>2</strong> 个账号" in content
    assert "第 <strong>3</strong> 个及以上" in content
    assert "冻结或封禁" in content

    settings.ANTI_ALT_MAX_ALLOWED_ACCOUNTS = 3
    updated_response = client.get(reverse("accounts:register"))
    updated_content = updated_response.content.decode()
    assert updated_response.status_code == 200
    assert "每人最多允许拥有 <strong>3</strong> 个账号" in updated_content
    assert "第 <strong>4</strong> 个及以上" in updated_content


def _build_login_request(remote_addr: str = "127.0.0.1"):
    request = RequestFactory().post("/accounts/login/", data={"username": "u", "password": "x"})
    request.META["REMOTE_ADDR"] = remote_addr
    return request


@pytest.mark.django_db
def test_login_attempts_lock_after_limit(monkeypatch):
    cache.clear()
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 3)
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_WINDOW", 60)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 120)

    request = _build_login_request()

    assert login_throttle.record_failed_attempt(request, "tester") == 1
    assert login_throttle.check_login_attempts(request, "tester")[0] is False
    assert login_throttle.record_failed_attempt(request, "tester") == 2
    assert login_throttle.check_login_attempts(request, "tester")[0] is False

    assert login_throttle.record_failed_attempt(request, "tester") == 3
    is_locked, _remaining = login_throttle.check_login_attempts(request, "tester")
    assert is_locked is True


@pytest.mark.django_db
def test_clear_login_attempts_removes_lock(monkeypatch):
    cache.clear()
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 2)
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_WINDOW", 60)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 120)

    request = _build_login_request(remote_addr="10.0.0.2")
    login_throttle.record_failed_attempt(request, "tester2")
    login_throttle.record_failed_attempt(request, "tester2")
    assert login_throttle.check_login_attempts(request, "tester2")[0] is True

    login_throttle.clear_login_attempts(request, "tester2")
    assert login_throttle.check_login_attempts(request, "tester2")[0] is False


@pytest.mark.django_db
def test_clear_login_attempts_can_preserve_ip_bucket(monkeypatch):
    cache.clear()
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 2)
    monkeypatch.setattr(login_throttle, "LOGIN_IP_ATTEMPT_LIMIT", 2)
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_WINDOW", 60)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 120)

    request = _build_login_request(remote_addr="10.0.0.22")
    login_throttle.record_failed_attempt(request, "tester_ip_preserved")
    login_throttle.record_failed_attempt(request, "tester_ip_preserved")

    ip_key, username_key = login_throttle.get_login_attempt_key(request, "tester_ip_preserved")
    ip_lock_key, username_lock_key = login_throttle.get_login_lock_key(request, "tester_ip_preserved")

    login_throttle.clear_login_attempts(request, "tester_ip_preserved", clear_ip=False)

    assert cache.get(username_key) is None
    assert cache.get(username_lock_key) is None
    assert cache.get(ip_key) is not None
    assert cache.get(ip_lock_key) is not None
    assert login_throttle.check_login_attempts(request, "another_user")[0] is True


@pytest.mark.django_db
def test_login_view_preserves_ip_bucket_after_success(client, monkeypatch):
    cache.clear()
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 3)
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_WINDOW", 60)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 120)

    user = User.objects.create_user(username="login_success_user", password="StrongPass123!")
    request = _build_login_request(remote_addr="10.0.0.30")
    ip_key, username_key = login_throttle.get_login_attempt_key(request, user.username)
    ip_lock_key, username_lock_key = login_throttle.get_login_lock_key(request, user.username)

    assert login_throttle.record_failed_attempt(request, user.username) == 1
    assert cache.get(ip_key) == 1

    response = client.post(
        reverse("accounts:login"),
        {"username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="10.0.0.30",
    )

    assert response.status_code == 302
    assert cache.get(username_key) is None
    assert cache.get(username_lock_key) is None
    assert cache.get(ip_key) == 1
    assert cache.get(ip_lock_key) is None
    assert login_throttle.check_login_attempts(request, "another_user")[0] is False


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Victim", "victim"),
        ("Ｖｉｃｔｉｍ", "victim"),
        (" victim ", "victim"),
    ],
)
def test_login_throttle_keys_normalize_equivalent_usernames(left, right):
    request = _build_login_request(remote_addr="10.0.0.31")

    assert login_throttle.get_login_attempt_key(request, left) == login_throttle.get_login_attempt_key(request, right)
    assert login_throttle.get_login_lock_key(request, left) == login_throttle.get_login_lock_key(request, right)


@pytest.mark.django_db
def test_check_login_attempts_respects_username_lock(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.8")
    _ip_lock_key, username_lock_key = login_throttle.get_login_lock_key(request, "locked_user")

    def fake_cache_get(key, default=None):
        if key == username_lock_key:
            return 1
        return default

    monkeypatch.setattr(login_throttle.cache, "get", fake_cache_get)
    monkeypatch.setattr(login_throttle.cache, "ttl", lambda _key: 60, raising=False)

    assert login_throttle.check_login_attempts(request, "locked_user")[0] is True


@pytest.mark.django_db
def test_check_login_attempts_fallback_ttl_when_cache_ttl_invalid(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.9")
    ip_lock_key, _username_lock_key = login_throttle.get_login_lock_key(request, "locked_user_2")

    def fake_cache_get(key, default=None):
        if key == ip_lock_key:
            return 1
        return default

    monkeypatch.setattr(login_throttle.cache, "get", fake_cache_get)
    monkeypatch.setattr(login_throttle.cache, "ttl", lambda _key: -1, raising=False)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 123)

    is_locked, ttl = login_throttle.check_login_attempts(request, "locked_user_2")
    assert is_locked is True
    assert ttl == 123


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_increment_attempt_counter_fail_closed_on_incr_error_in_production(monkeypatch):
    """生产环境下 cache.incr 失败时 fail-closed，返回 LOGIN_ATTEMPT_LIMIT 触发锁定。"""
    key = "login_attempts:test-corrupt"

    monkeypatch.setattr(login_throttle.cache, "add", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        login_throttle.cache, "incr", lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("no incr"))
    )

    attempts = login_throttle.increment_attempt_counter(key)
    assert attempts == login_throttle.LOGIN_ATTEMPT_LIMIT


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_increment_attempt_counter_debug_fallback_resets_on_non_numeric_cache_value(monkeypatch):
    """DEBUG 模式下 cache.incr 失败 + 非数字缓存值时，本地 fallback 重置为 1。"""
    key = "login_attempts:test-corrupt-debug"
    set_mock = Mock()

    monkeypatch.setattr(login_throttle.cache, "add", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        login_throttle.cache, "incr", lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("no incr"))
    )
    monkeypatch.setattr(login_throttle.cache, "get", lambda *_args, **_kwargs: "not-a-number")
    monkeypatch.setattr(login_throttle.cache, "set", set_mock)

    attempts = login_throttle.increment_attempt_counter(key)
    assert attempts == 1
    set_mock.assert_called_once()
    assert set_mock.call_args[0][1] == 1


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_increment_attempt_counter_fail_closed_when_cache_add_raises_in_production(monkeypatch):
    """生产环境下 cache.add 抛异常（added=None）时 fail-closed，返回 LOGIN_ATTEMPT_LIMIT。"""
    key = "login_attempts:test-cache-error"

    monkeypatch.setattr(
        login_throttle.cache, "add", lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("add fail"))
    )

    attempts = login_throttle.increment_attempt_counter(key)
    assert attempts == login_throttle.LOGIN_ATTEMPT_LIMIT


@pytest.mark.django_db
def test_check_login_attempts_uses_local_lock_when_cache_get_errors(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.10")
    ip_lock_key, _username_lock_key = login_throttle.get_login_lock_key(request, "tester")
    login_throttle._LOCAL_LOGIN_CACHE.clear()
    login_throttle.local_login_cache_set(ip_lock_key, 1, timeout=login_throttle.LOGIN_LOCKOUT_DURATION)

    monkeypatch.setattr(
        login_throttle.cache,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("cache down")),
    )

    is_locked, ttl = login_throttle.check_login_attempts(request, "tester")
    assert is_locked is True
    assert ttl == login_throttle.LOGIN_LOCKOUT_DURATION


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_record_failed_attempt_fail_closed_when_cache_ops_fail_in_production(monkeypatch):
    """生产环境下 cache.add 抛异常时 fail-closed：首次尝试即返回 LOGIN_ATTEMPT_LIMIT 并触发锁定。"""
    request = _build_login_request(remote_addr="10.0.0.13")
    login_throttle._LOCAL_LOGIN_CACHE.clear()
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 2)
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_WINDOW", 60)
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 120)
    monkeypatch.setattr(
        login_throttle.cache,
        "add",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("cache add down")),
    )

    # 首次 cache.add 失败 → fail-closed → 返回 LOGIN_ATTEMPT_LIMIT(2) → 触发锁定
    result = login_throttle.record_failed_attempt(request, "tester_fail_closed")
    assert result == login_throttle.LOGIN_ATTEMPT_LIMIT
    assert login_throttle.check_login_attempts(request, "tester_fail_closed")[0] is True


@pytest.mark.django_db
def test_check_login_attempts_fallback_ttl_when_cache_ttl_errors(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.11")
    ip_lock_key, _username_lock_key = login_throttle.get_login_lock_key(request, "locked_user_3")

    def fake_cache_get(key, default=None):
        if key == ip_lock_key:
            return 1
        return default

    monkeypatch.setattr(login_throttle.cache, "get", fake_cache_get)
    monkeypatch.setattr(
        login_throttle.cache,
        "ttl",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionError("ttl fail")),
        raising=False,
    )
    monkeypatch.setattr(login_throttle, "LOGIN_LOCKOUT_DURATION", 321)

    is_locked, ttl = login_throttle.check_login_attempts(request, "locked_user_3")
    assert is_locked is True
    assert ttl == 321


@pytest.mark.django_db
def test_clear_login_attempts_tolerates_cache_delete_errors(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.12")
    delete_mock = Mock(side_effect=ConnectionError("delete fail"))
    monkeypatch.setattr(login_throttle.cache, "delete", delete_mock)
    login_throttle._LOCAL_LOGIN_CACHE.clear()
    login_throttle.local_login_cache_set("login_attempts:ip:10.0.0.12", 2, timeout=60)

    login_throttle.clear_login_attempts(request, "tester")
    assert delete_mock.call_count >= 2
    assert not login_throttle._LOCAL_LOGIN_CACHE


@pytest.mark.django_db
def test_check_login_attempts_runtime_marker_cache_get_bubbles_up(monkeypatch):
    request = _build_login_request(remote_addr="10.0.0.14")

    monkeypatch.setattr(
        login_throttle.cache,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("cache down")),
    )

    with pytest.raises(RuntimeError, match="cache down"):
        login_throttle.check_login_attempts(request, "tester_runtime_marker")


@pytest.mark.django_db
def test_increment_attempt_counter_runtime_marker_cache_add_bubbles_up(monkeypatch):
    key = "login_attempts:test-runtime-marker"

    monkeypatch.setattr(
        login_throttle.cache, "add", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("cache add down"))
    )

    with pytest.raises(RuntimeError, match="cache add down"):
        login_throttle.increment_attempt_counter(key)
