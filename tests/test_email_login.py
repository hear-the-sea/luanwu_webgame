from __future__ import annotations

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.urls import reverse

from accounts import login_throttle
from accounts.forms import LoginForm
from accounts.password_reset import build_password_reset_token

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolated_login_throttle_cache():
    cache.clear()
    login_throttle._LOCAL_LOGIN_CACHE.clear()
    yield
    cache.clear()
    login_throttle._LOCAL_LOGIN_CACHE.clear()


def test_authentication_backends_preserve_model_backend_for_existing_sessions():
    assert settings.AUTHENTICATION_BACKENDS[0] == "accounts.backends.EmailOrUsernameModelBackend"
    assert "django.contrib.auth.backends.ModelBackend" in settings.AUTHENTICATION_BACKENDS


def test_login_form_supports_email_label_and_max_length():
    form = LoginForm()
    username_field = form.fields["username"]

    assert username_field.label == "用户名或邮箱"
    assert username_field.max_length == 254
    assert username_field.widget.attrs["maxlength"] == 254
    assert username_field.widget.attrs["autocomplete"] == "username"
    assert username_field.widget.attrs["spellcheck"] == "false"


def test_user_can_login_with_verified_email_case_insensitive_and_trimmed(client, django_user_model):
    user = django_user_model.objects.create_user(
        username="email_login_player",
        email="player-login@example.com",
        password="StrongPass123!",
    )
    user.is_active = True
    user.email_verified = True
    user.save(update_fields=("is_active", "email_verified"))

    response = client.post(
        reverse("accounts:login"),
        {"username": "  PLAYER-LOGIN@EXAMPLE.COM  ", "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.10",
    )

    assert response.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)


def test_user_can_login_with_long_verified_email_over_150_chars(client, django_user_model):
    long_email = f"{'a' * 160}@example.com"
    user = django_user_model.objects.create_user(
        username="long_email_player",
        email=long_email,
        password="StrongPass123!",
    )
    user.is_active = True
    user.email_verified = True
    user.save(update_fields=("is_active", "email_verified"))

    response = client.post(
        reverse("accounts:login"),
        {"username": long_email, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.11",
    )

    assert response.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)


def test_unverified_inactive_and_unusable_password_accounts_cannot_login_by_email(client, django_user_model):
    unverified_active = django_user_model.objects.create_user(
        username="unverified_active_player",
        email="unverified-active@example.com",
        password="StrongPass123!",
    )
    unverified_active.is_active = True
    unverified_active.email_verified = False
    unverified_active.save(update_fields=("is_active", "email_verified"))

    inactive_verified = django_user_model.objects.create_user(
        username="inactive_verified_player",
        email="inactive-verified@example.com",
        password="StrongPass123!",
    )
    inactive_verified.is_active = False
    inactive_verified.email_verified = True
    inactive_verified.save(update_fields=("is_active", "email_verified"))

    virtual_bot = django_user_model.objects.create_user(
        username="bot_email_player",
        email="bot-email@example.com",
        password="StrongPass123!",
    )
    virtual_bot.set_unusable_password()
    virtual_bot.is_active = True
    virtual_bot.email_verified = True
    virtual_bot.save(update_fields=("password", "is_active", "email_verified"))

    login_url = reverse("accounts:login")
    for idx, email in enumerate((unverified_active.email, inactive_verified.email, virtual_bot.email)):
        response = client.post(
            login_url,
            {"username": email, "password": "StrongPass123!"},
            REMOTE_ADDR=f"203.0.113.{20 + idx}",
        )
        assert response.status_code == 200
        assert client.session.get("_auth_user_id") is None


def test_username_matching_another_users_email_authenticates_each_account_independently(client, django_user_model):
    user_with_at_username = django_user_model.objects.create_user(
        username="shared@example.com",
        email="owner-a@example.com",
        password="PasswordForUserA123!",
    )
    user_with_email = django_user_model.objects.create_user(
        username="owner_b",
        email="shared@example.com",
        password="PasswordForUserB456!",
    )
    login_url = reverse("accounts:login")

    resp_a = client.post(
        login_url,
        {"username": "shared@example.com", "password": "PasswordForUserA123!"},
        REMOTE_ADDR="203.0.113.30",
    )
    assert resp_a.status_code == 302
    assert client.session.get("_auth_user_id") == str(user_with_at_username.pk)
    client.logout()

    resp_b = client.post(
        login_url,
        {"username": "shared@example.com", "password": "PasswordForUserB456!"},
        REMOTE_ADDR="203.0.113.31",
    )
    assert resp_b.status_code == 302
    assert client.session.get("_auth_user_id") == str(user_with_email.pk)


def test_username_and_email_share_login_throttle_lock_budget(client, django_user_model, monkeypatch):
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 4)
    user = django_user_model.objects.create_user(
        username="shared_throttle_user",
        email="shared-throttle@example.com",
        password="StrongPass123!",
    )
    login_url = reverse("accounts:login")

    # 2 failures via username + 2 failures via uppercase email = 4 -> locked.
    for _ in range(2):
        resp = client.post(
            login_url,
            {"username": user.username, "password": "WrongPassword!"},
            REMOTE_ADDR="203.0.113.40",
        )
        assert resp.status_code == 200
    for _ in range(2):
        resp = client.post(
            login_url,
            {"username": "SHARED-THROTTLE@EXAMPLE.COM", "password": "WrongPassword!"},
            REMOTE_ADDR="203.0.113.41",
        )
        assert resp.status_code == 200

    # Both username and email login are blocked from a brand-new IP.
    blocked_username = client.post(
        login_url,
        {"username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="198.51.100.1",
    )
    assert blocked_username.status_code == 200
    assert "登录尝试次数过多" in blocked_username.content.decode()
    assert client.session.get("_auth_user_id") is None

    blocked_email = client.post(
        login_url,
        {"username": user.email, "password": "StrongPass123!"},
        REMOTE_ADDR="198.51.100.2",
    )
    assert blocked_email.status_code == 200
    assert "登录尝试次数过多" in blocked_email.content.decode()
    assert client.session.get("_auth_user_id") is None


def test_email_login_success_clears_canonical_account_attempts_and_preserves_ip(client, django_user_model, monkeypatch):
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 4)
    user = django_user_model.objects.create_user(
        username="clear_on_email_login",
        email="clear-on-email@example.com",
        password="StrongPass123!",
    )
    login_url = reverse("accounts:login")

    # Fail once via username on same IP.
    client.post(login_url, {"username": user.username, "password": "wrong"}, REMOTE_ADDR="203.0.113.50")
    ip_key, user_key = login_throttle.login_attempt_keys("203.0.113.50", user.username)
    assert cache.get(ip_key) == 1
    assert cache.get(user_key) == 1

    # Succeed via email -> user bucket cleared, IP bucket retained.
    resp = client.post(
        login_url,
        {"username": user.email, "password": "StrongPass123!"},
        REMOTE_ADDR="203.0.113.50",
    )
    assert resp.status_code == 302
    assert cache.get(user_key) is None
    assert cache.get(ip_key) == 1


def test_password_reset_unlocks_email_login_after_email_failures(client, django_user_model, monkeypatch):
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 3)
    user = django_user_model.objects.create_user(
        username="unlock_email_via_reset",
        email="unlock-email-reset@example.com",
        password="OldStrongPass123!",
    )
    login_url = reverse("accounts:login")
    for _ in range(3):
        client.post(login_url, {"username": user.email, "password": "WrongPassword!"}, REMOTE_ADDR="203.0.113.60")

    token = build_password_reset_token(user)
    reset_resp = client.post(
        reverse("accounts:password_reset_confirm", kwargs={"token": token}),
        {"new_password1": "NewStrongPass456!", "new_password2": "NewStrongPass456!"},
        REMOTE_ADDR="203.0.113.60",
    )
    assert reset_resp.status_code == 302

    login_resp = client.post(
        login_url,
        {"username": user.email, "password": "NewStrongPass456!"},
        REMOTE_ADDR="203.0.113.60",
    )
    assert login_resp.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)


def test_admin_clear_login_restrictions_accepts_email_address(client, django_user_model, monkeypatch):
    monkeypatch.setattr(login_throttle, "LOGIN_ATTEMPT_LIMIT", 2)
    operator = django_user_model.objects.create_user(username="unlock_by_email_op", is_staff=True)
    operator.user_permissions.add(Permission.objects.get(content_type__app_label="accounts", codename="change_user"))
    player = django_user_model.objects.create_user(
        username="locked_by_email_player",
        email="locked-by-email@example.com",
        password="StrongPass123!",
    )
    login_url = reverse("accounts:login")

    for _ in range(2):
        client.post(login_url, {"username": player.email, "password": "wrong"}, REMOTE_ADDR="203.0.113.70")
    assert (
        client.post(
            login_url, {"username": player.email, "password": "StrongPass123!"}, REMOTE_ADDR="198.51.100.70"
        ).status_code
        == 200
    )

    client.force_login(operator)
    clear_resp = client.post(
        reverse("admin:accounts_user_clear_login_restrictions"),
        {"username": player.email},
    )
    assert clear_resp.status_code == 302
    client.logout()

    unlocked = client.post(
        login_url,
        {"username": player.email, "password": "StrongPass123!"},
        REMOTE_ADDR="198.51.100.71",
    )
    assert unlocked.status_code == 302
    assert client.session.get("_auth_user_id") == str(player.pk)
