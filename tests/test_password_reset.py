from __future__ import annotations

import re
from importlib import import_module
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.signing import SignatureExpired
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import RedisError

from accounts import email_delivery, login_throttle
from accounts import password_reset_views as reset_views
from accounts.admin import EmailVerificationDeliveryAdmin
from accounts.email_delivery import create_email_verification_delivery, process_email_verification_delivery
from accounts.email_providers import EMAIL_PROVIDER_BREVO, EMAIL_PROVIDER_RESEND
from accounts.email_quota import quota_month, reserve_email_send_slot
from accounts.email_verification import EmailVerificationDeliveryError, build_email_verification_token
from accounts.forms import PasswordResetConfirmForm, PasswordResetRequestForm
from accounts.models import EmailSendQuota, EmailVerificationDelivery, UserActiveSession
from accounts.password_reset import build_password_reset_token
from gameplay.services.manor.core import ensure_manor

pytestmark = pytest.mark.django_db(transaction=True)


def _create_verified_user(django_user_model, *, username: str, email: str, password: str = "OldStrongPass123!"):
    user = django_user_model.objects.create_user(username=username, email=email, password=password)
    user.is_active = True
    user.email_verified = True
    user.save(update_fields=("is_active", "email_verified"))
    ensure_manor(user)
    return user


def _reset_token_from_email() -> str:
    match = re.search(r"/accounts/password-reset/confirm/([^/\s]+)/", mail.outbox[-1].body)
    assert match is not None
    return match.group(1)


def test_entry_pages_link_to_password_reset(client, django_user_model):
    reset_url = reverse("accounts:password_reset_request")

    login_response = client.get(reverse("accounts:login"))
    assert login_response.status_code == 200
    assert reset_url in login_response.content.decode()

    user = _create_verified_user(
        django_user_model,
        username="entry_link_user",
        email="entry-link@example.com",
    )
    assert client.login(username=user.username, password="OldStrongPass123!") is True

    profile_response = client.get(reverse("accounts:profile"))
    assert profile_response.status_code == 302
    assert profile_response.url == reverse("gameplay:settings")

    settings_response = client.get(reverse("gameplay:settings"))
    assert settings_response.status_code == 200
    assert reset_url in settings_response.content.decode()


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_anonymous_password_reset_full_flow_and_one_time_invalidation(client, django_user_model):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="anon_reset_user",
        email="anon-reset@example.com",
    )
    request_url = reverse("accounts:password_reset_request")

    response = client.post(
        request_url,
        {"email": " ANON-RESET@EXAMPLE.COM "},
        REMOTE_ADDR="203.0.113.10",
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "如果该邮箱对应已验证的活跃账号" in body
    assert user.email not in body
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [user.email]
    assert "密码修改" in mail.outbox[0].subject
    assert EmailSendQuota.objects.get(month=quota_month()).sent_count == 1
    delivery = EmailVerificationDelivery.objects.get(user=user)
    assert delivery.purpose == EmailVerificationDelivery.Purpose.PASSWORD_RESET
    assert delivery.status == EmailVerificationDelivery.Status.SENT

    token = _reset_token_from_email()
    confirm_url = reverse("accounts:password_reset_confirm", kwargs={"token": token})

    # GET renders form without mutating password and sets sensitive response headers.
    confirm_get = client.get(confirm_url)
    assert confirm_get.status_code == 200
    assert confirm_get["Cache-Control"] == "no-store"
    assert confirm_get["Referrer-Policy"] == "same-origin"
    assert user.username in confirm_get.content.decode()
    user.refresh_from_db()
    assert user.check_password("OldStrongPass123!") is True

    # Weak / mismatched passwords stay on form and keep original password.
    mismatch = client.post(
        confirm_url,
        {"new_password1": "NewStrongPass456!", "new_password2": "DifferentPass789!"},
        REMOTE_ADDR="203.0.113.10",
    )
    assert mismatch.status_code == 200
    assert mismatch["Cache-Control"] == "no-store"
    user.refresh_from_db()
    assert user.check_password("OldStrongPass123!") is True

    # Valid new password updates password and redirects to login.
    confirmed = client.post(
        confirm_url,
        {"new_password1": "NewStrongPass456!", "new_password2": "NewStrongPass456!"},
        REMOTE_ADDR="203.0.113.10",
    )
    assert confirmed.status_code == 302
    assert confirmed["Location"] == reverse("accounts:login")
    assert confirmed["Cache-Control"] == "no-store"
    assert confirmed["Referrer-Policy"] == "same-origin"

    user.refresh_from_db()
    assert user.check_password("OldStrongPass123!") is False
    assert user.check_password("NewStrongPass456!") is True

    # Token becomes permanently invalid after password change.
    reused_get = client.get(confirm_url)
    assert reused_get.status_code == 400
    assert "密码修改链接无效" in reused_get.content.decode()
    reused_post = client.post(
        confirm_url,
        {"new_password1": "AnotherPass789!", "new_password2": "AnotherPass789!"},
        REMOTE_ADDR="203.0.113.10",
    )
    assert reused_post.status_code == 400
    user.refresh_from_db()
    assert user.check_password("NewStrongPass456!") is True

    assert client.login(username=user.username, password="OldStrongPass123!") is False
    assert client.login(username=user.username, password="NewStrongPass456!") is True


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_authenticated_password_reset_targets_own_email_and_invalidates_all_sessions(
    client,
    django_user_model,
    settings,
):
    cache.clear()
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"

    user = _create_verified_user(
        django_user_model,
        username="auth_reset_user",
        email="auth-reset@example.com",
    )
    other_user = _create_verified_user(
        django_user_model,
        username="other_target_user",
        email="other-target@example.com",
    )
    assert client.login(username=user.username, password="OldStrongPass123!") is True
    old_session_key = client.session.session_key
    assert old_session_key is not None
    assert UserActiveSession.objects.filter(user=user, session_key=old_session_key).exists()

    request_url = reverse("accounts:password_reset_request")
    page = client.get(request_url)
    assert page.status_code == 200
    assert user.email in page.content.decode()

    # Supplying another email in POST must be ignored for authenticated users.
    submitted = client.post(
        request_url,
        {"email": other_user.email},
        REMOTE_ADDR="203.0.113.20",
    )
    assert submitted.status_code == 200
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [user.email]

    # Immediate repeat shows explicit cooldown message for authenticated user.
    cooled = client.post(request_url, REMOTE_ADDR="203.0.113.21")
    assert cooled.status_code == 200
    assert "刚刚发送过" in cooled.content.decode()
    assert len(mail.outbox) == 1

    token = _reset_token_from_email()
    confirm_url = reverse("accounts:password_reset_confirm", kwargs={"token": token})
    confirmed = client.post(
        confirm_url,
        {"new_password1": "BrandNewPass987!", "new_password2": "BrandNewPass987!"},
        REMOTE_ADDR="203.0.113.20",
    )
    assert confirmed.status_code == 302
    assert confirmed["Location"] == reverse("accounts:login")

    # Current session and authoritative active-session record are revoked.
    assert client.session.get("_auth_user_id") is None
    assert UserActiveSession.objects.filter(user=user).exists() is False
    assert Session.objects.filter(session_key=old_session_key).exists() is False
    engine = import_module(settings.SESSION_ENGINE)
    assert engine.SessionStore(session_key=old_session_key).load() == {}


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_confirming_user_a_reset_while_logged_in_as_user_b_keeps_user_b_session(django_user_model):
    cache.clear()
    user_a = _create_verified_user(django_user_model, username="reset_user_a", email="user-a@example.com")
    user_b = _create_verified_user(django_user_model, username="reset_user_b", email="user-b@example.com")

    client_a = Client()
    assert client_a.login(username=user_a.username, password="OldStrongPass123!") is True
    session_key_a = client_a.session.session_key

    client_b = Client()
    assert client_b.login(username=user_b.username, password="OldStrongPass123!") is True

    token_a = build_password_reset_token(user_a)
    response = client_b.post(
        reverse("accounts:password_reset_confirm", kwargs={"token": token_a}),
        {"new_password1": "UserANewPass456!", "new_password2": "UserANewPass456!"},
        REMOTE_ADDR="203.0.113.25",
    )
    assert response.status_code == 302
    assert response["Location"] == reverse("home")

    user_a.refresh_from_db()
    assert user_a.check_password("UserANewPass456!") is True
    assert UserActiveSession.objects.filter(user=user_a).exists() is False
    assert Session.objects.filter(session_key=session_key_a).exists() is False
    # User B remains logged in.
    assert client_b.session.get("_auth_user_id") == str(user_b.pk)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_authenticated_user_without_verified_email_cannot_request_reset(client, django_user_model):
    cache.clear()
    no_email_user = django_user_model.objects.create_user(
        username="no_email_user",
        email=None,
        password="OldStrongPass123!",
    )
    ensure_manor(no_email_user)
    assert client.login(username=no_email_user.username, password="OldStrongPass123!") is True

    url = reverse("accounts:password_reset_request")
    get_resp = client.get(url)
    assert get_resp.status_code == 200
    assert "尚未绑定已验证邮箱" in get_resp.content.decode()

    post_resp = client.post(url, REMOTE_ADDR="203.0.113.30")
    assert post_resp.status_code == 400
    assert "尚未绑定已验证邮箱" in post_resp.content.decode()
    assert len(mail.outbox) == 0


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_anonymous_request_rejects_ineligible_accounts_without_enumeration(client, django_user_model):
    cache.clear()
    unverified_user = django_user_model.objects.create_user(
        username="unverified_reset_user",
        email="unverified-reset@example.com",
        password="OldStrongPass123!",
    )
    unverified_user.is_active = False
    unverified_user.email_verified = False
    unverified_user.save(update_fields=("is_active", "email_verified"))

    inactive_user = django_user_model.objects.create_user(
        username="inactive_reset_user",
        email="inactive-reset@example.com",
        password="OldStrongPass123!",
    )
    inactive_user.is_active = False
    inactive_user.email_verified = True
    inactive_user.save(update_fields=("is_active", "email_verified"))

    bot_user = django_user_model.objects.create_user(
        username="virtual_bot_reset_user",
        email="bot-reset@example.com",
        password="OldStrongPass123!",
    )
    bot_user.set_unusable_password()
    bot_user.is_active = True
    bot_user.email_verified = True
    bot_user.save(update_fields=("password", "is_active", "email_verified"))

    url = reverse("accounts:password_reset_request")
    for idx, email in enumerate(
        (
            "missing-account@example.com",
            unverified_user.email,
            inactive_user.email,
            bot_user.email,
        )
    ):
        resp = client.post(url, {"email": email}, REMOTE_ADDR=f"203.0.113.{40 + idx}")
        text = resp.content.decode()
        assert resp.status_code == 200
        assert "如果该邮箱对应已验证的活跃账号" in text
        assert email not in text

    assert len(mail.outbox) == 0
    assert EmailSendQuota.objects.count() == 0


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_tokens_are_isolated_between_email_verification_and_password_reset(client, django_user_model):
    user = _create_verified_user(
        django_user_model,
        username="token_iso_user",
        email="token-iso@example.com",
    )
    verify_token = build_email_verification_token(user)
    reset_token = build_password_reset_token(user)

    assert client.get(reverse("accounts:password_reset_confirm", kwargs={"token": verify_token})).status_code == 400
    assert client.post(reverse("accounts:verify_email", kwargs={"token": reset_token})).status_code == 400


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_confirm_rechecks_email_and_password_under_lock(client, django_user_model, monkeypatch):
    user = _create_verified_user(
        django_user_model,
        username="race_email_change_user",
        email="race-before@example.com",
    )
    token = build_password_reset_token(user)
    original_resolve = reset_views.resolve_password_reset_token

    def mutate_email_after_resolve(value: str):
        resolved = original_resolve(value)
        assert resolved is not None
        django_user_model.objects.filter(pk=resolved[0].pk).update(email="race-after@example.com")
        return resolved

    monkeypatch.setattr(reset_views, "resolve_password_reset_token", mutate_email_after_resolve)
    response = client.post(
        reverse("accounts:password_reset_confirm", kwargs={"token": token}),
        {"new_password1": "RaceNewPass123!", "new_password2": "RaceNewPass123!"},
        REMOTE_ADDR="203.0.113.50",
    )
    assert response.status_code == 400
    user.refresh_from_db()
    assert user.check_password("OldStrongPass123!") is True


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_expired_password_reset_token_is_rejected(client, django_user_model, monkeypatch):
    user = _create_verified_user(
        django_user_model,
        username="expired_reset_user",
        email="expired-reset@example.com",
    )
    token = build_password_reset_token(user)

    monkeypatch.setattr(
        "accounts.password_reset.TimestampSigner.unsign_object",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(SignatureExpired("expired")),
    )

    resp = client.get(reverse("accounts:password_reset_confirm", kwargs={"token": token}))
    assert resp.status_code == 400
    assert "密码修改链接无效" in resp.content.decode()


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_clears_username_login_lockout(client, django_user_model):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="locked_reset_user",
        email="locked-reset@example.com",
    )
    login_url = reverse("accounts:login")
    for _ in range(login_throttle.LOGIN_ATTEMPT_LIMIT):
        client.post(
            login_url,
            {"username": user.username, "password": "WrongPassword!"},
            REMOTE_ADDR="203.0.113.60",
        )

    blocked = client.post(
        login_url,
        {"username": user.username, "password": "OldStrongPass123!"},
        REMOTE_ADDR="203.0.113.60",
    )
    assert blocked.status_code == 200
    assert client.session.get("_auth_user_id") is None

    token = build_password_reset_token(user)
    confirmed = client.post(
        reverse("accounts:password_reset_confirm", kwargs={"token": token}),
        {"new_password1": "UnlockedPass789!", "new_password2": "UnlockedPass789!"},
        REMOTE_ADDR="203.0.113.60",
    )
    assert confirmed.status_code == 302

    login_after = client.post(
        login_url,
        {"username": user.username, "password": "UnlockedPass789!"},
        REMOTE_ADDR="203.0.113.60",
    )
    assert login_after.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_RESEND_DAILY_SEND_LIMIT=10,
    EMAIL_BREVO_DAILY_SEND_LIMIT=10,
    EMAIL_MONTHLY_SEND_LIMIT=10,
)
def test_password_reset_alternates_provider_and_shares_cooldown_and_rate_limits(client, django_user_model):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="provider_switch_reset",
        email="provider-switch-reset@example.com",
    )
    url = reverse("accounts:password_reset_request")

    first = client.post(url, {"email": user.email}, REMOTE_ADDR="203.0.113.70")
    assert first.status_code == 200
    assert len(mail.outbox) == 1
    user.refresh_from_db()
    assert user.email_verification_last_provider == EMAIL_PROVIDER_RESEND

    # Anonymous repeat during cooldown silently skips sending.
    second_same_window = client.post(url, {"email": user.email}, REMOTE_ADDR="203.0.113.71")
    assert second_same_window.status_code == 200
    assert len(mail.outbox) == 1

    # Logging in shares the same per-user cooldown key.
    assert client.login(username=user.username, password="OldStrongPass123!") is True
    auth_during_cooldown = client.post(url, REMOTE_ADDR="203.0.113.72")
    assert auth_during_cooldown.status_code == 200
    assert "刚刚发送过" in auth_during_cooldown.content.decode()
    assert len(mail.outbox) == 1

    # Once cooldown expires, resend alternates to Brevo.
    cache.delete(reset_views._password_reset_cache_key(user.pk))
    auth_after_cooldown = client.post(url, REMOTE_ADDR="203.0.113.73")
    assert auth_after_cooldown.status_code == 200
    assert len(mail.outbox) == 2
    user.refresh_from_db()
    assert user.email_verification_last_provider == EMAIL_PROVIDER_BREVO


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_RESEND_DAILY_SEND_LIMIT=100,
    EMAIL_BREVO_DAILY_SEND_LIMIT=100,
    EMAIL_MONTHLY_SEND_LIMIT=100,
)
def test_password_reset_enforces_email_and_ip_rate_limits(client, django_user_model):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="rate_limit_reset_user",
        email="rate-limit-reset@example.com",
    )
    url = reverse("accounts:password_reset_request")

    for index in range(reset_views.PASSWORD_RESET_EMAIL_LIMIT):
        cache.delete(reset_views._password_reset_cache_key(user.pk))
        resp = client.post(
            url,
            {"email": user.email.upper() if index % 2 else user.email},
            REMOTE_ADDR=f"203.0.113.{80 + index}",
        )
        assert resp.status_code == 200

    cache.delete(reset_views._password_reset_cache_key(user.pk))
    limited = client.post(url, {"email": user.email}, REMOTE_ADDR="203.0.113.199")
    assert limited.status_code == 302
    assert limited["Location"] == url
    assert len(mail.outbox) == reset_views.PASSWORD_RESET_EMAIL_LIMIT


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_MONTHLY_SEND_LIMIT=0,
)
def test_password_reset_respects_monthly_quota(client, django_user_model):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="quota_reset_user",
        email="quota-reset@example.com",
    )
    resp = client.post(
        reverse("accounts:password_reset_request"),
        {"email": user.email},
        REMOTE_ADDR="203.0.113.110",
    )
    assert resp.status_code == 200
    assert "本月验证邮件额度已用尽" in resp.content.decode()
    assert len(mail.outbox) == 0


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_cooldown_cache_failure_fails_closed(client, django_user_model, monkeypatch):
    cache.clear()
    user = _create_verified_user(
        django_user_model,
        username="cache_fail_reset_user",
        email="cache-fail-reset@example.com",
    )
    monkeypatch.setattr(
        reset_views,
        "_claim_password_reset_cooldown",
        lambda _user_id: None,
    )
    resp = client.post(
        reverse("accounts:password_reset_request"),
        {"email": user.email},
        REMOTE_ADDR="203.0.113.115",
    )
    assert resp.status_code == 503
    assert len(mail.outbox) == 0


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_rate_limit_cache_failure_fails_closed(client, django_user_model, monkeypatch):
    cache.clear()
    _create_verified_user(
        django_user_model,
        username="rl_fail_reset_user",
        email="rl-fail-reset@example.com",
    )

    def _raise_redis(*_args, **_kwargs):
        raise RedisError("redis unavailable")

    monkeypatch.setattr(cache, "incr", _raise_redis)
    monkeypatch.setattr(cache, "add", _raise_redis)
    resp = client.post(
        reverse("accounts:password_reset_request"),
        {"email": "rl-fail-reset@example.com"},
        REMOTE_ADDR="203.0.113.116",
    )
    assert resp.status_code == 302
    assert len(mail.outbox) == 0


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_RESEND_DAILY_SEND_LIMIT=10,
    EMAIL_BREVO_DAILY_SEND_LIMIT=10,
    EMAIL_MONTHLY_SEND_LIMIT=10,
)
def test_password_reset_outbox_failover_and_stale_cancellation(django_user_model, monkeypatch):
    user = _create_verified_user(
        django_user_model,
        username="outbox_reset_user",
        email="outbox-reset@example.com",
    )
    token = build_password_reset_token(user)
    url = f"https://example.test{reverse('accounts:password_reset_confirm', kwargs={'token': token})}"

    delivery = create_email_verification_delivery(
        user=user,
        reservation=reserve_email_send_slot(preferred_provider=EMAIL_PROVIDER_RESEND),
        verification_url=url,
        purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
    )
    providers: list[str] = []

    def _send_failover(*, provider, **_kwargs):
        providers.append(provider)
        if len(providers) == 1:
            raise EmailVerificationDeliveryError(
                "primary failed",
                code="provider_transport",
                can_failover=True,
                handoff_unknown=False,
                retryable=True,
            )
        return 1

    monkeypatch.setattr(email_delivery, "send_password_reset_message", _send_failover)
    assert process_email_verification_delivery(delivery.id) is True
    delivery.refresh_from_db()
    assert providers == [EMAIL_PROVIDER_RESEND, EMAIL_PROVIDER_BREVO]
    assert delivery.status == EmailVerificationDelivery.Status.SENT
    assert delivery.fallback_used is True

    # If the user already changed their password before worker pickup, delivery is abandoned.
    stale_delivery = create_email_verification_delivery(
        user=user,
        reservation=reserve_email_send_slot(preferred_provider=EMAIL_PROVIDER_RESEND),
        verification_url=url,
        purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
    )
    user.set_password("AlreadyUpdatedPass123!")
    user.save(update_fields=("password",))
    assert process_email_verification_delivery(stale_delivery.id) is False
    stale_delivery.refresh_from_db()
    assert stale_delivery.status == EmailVerificationDelivery.Status.FAILED
    assert stale_delivery.last_error_code == "password_reset_no_longer_valid"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_RESEND_DAILY_SEND_LIMIT=10,
    EMAIL_MONTHLY_SEND_LIMIT=10,
)
def test_confirming_password_reset_cancels_pending_reset_deliveries(client, django_user_model):
    user = _create_verified_user(
        django_user_model,
        username="cancel_pending_reset_user",
        email="cancel-pending-reset@example.com",
    )
    token = build_password_reset_token(user)
    url = f"https://example.test{reverse('accounts:password_reset_confirm', kwargs={'token': token})}"
    pending_delivery = create_email_verification_delivery(
        user=user,
        reservation=reserve_email_send_slot(preferred_provider=EMAIL_PROVIDER_RESEND),
        verification_url=url,
        purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
    )

    resp = client.post(
        reverse("accounts:password_reset_confirm", kwargs={"token": token}),
        {"new_password1": "CanceledPendingPass123!", "new_password2": "CanceledPendingPass123!"},
        REMOTE_ADDR="203.0.113.120",
    )
    assert resp.status_code == 302
    pending_delivery.refresh_from_db()
    assert pending_delivery.status == EmailVerificationDelivery.Status.FAILED
    assert pending_delivery.last_error_code == "password_already_changed"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_RESEND_DAILY_SEND_LIMIT=10,
    EMAIL_MONTHLY_SEND_LIMIT=10,
)
def test_admin_masks_password_reset_delivery_url_and_shows_purpose(django_user_model):
    user = _create_verified_user(
        django_user_model,
        username="admin_mask_reset_user",
        email="admin-mask-reset@example.com",
    )
    delivery = create_email_verification_delivery(
        user=user,
        reservation=reserve_email_send_slot(preferred_provider=EMAIL_PROVIDER_RESEND),
        verification_url="https://luanwu.top/accounts/password-reset/confirm/super-secret-reset-token/",
        purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
    )
    model_admin = EmailVerificationDeliveryAdmin(EmailVerificationDelivery, AdminSite())
    request = RequestFactory().get("/admin/")

    assert "purpose" in model_admin.list_display
    assert "purpose" in model_admin.list_filter
    assert "verification_url" not in model_admin.get_fields(request, delivery)
    masked = model_admin.masked_verification_url(delivery)
    assert masked == "https://luanwu.top/accounts/password-reset/confirm/[REDACTED]/"
    assert "super-secret-reset-token" not in masked


def test_password_reset_forms_have_accessible_attributes(django_user_model):
    request_form = PasswordResetRequestForm()
    assert request_form.fields["email"].widget.attrs["autocomplete"] == "email"
    assert request_form.fields["email"].widget.attrs["inputmode"] == "email"
    assert request_form.fields["email"].widget.attrs["spellcheck"] == "false"

    user = _create_verified_user(
        django_user_model,
        username="form_attr_reset_user",
        email="form-attr-reset@example.com",
    )
    confirm_form = PasswordResetConfirmForm(user)
    assert confirm_form.fields["new_password1"].widget.attrs["autocomplete"] == "new-password"
    assert confirm_form.fields["new_password2"].widget.attrs["autocomplete"] == "new-password"
    assert confirm_form.fields["new_password1"].widget.attrs["aria-describedby"] == "id_new_password1_help"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PASSWORD_RESET_TOKEN_MAX_AGE_SECONDS=1800,
)
def test_password_reset_token_rejects_expired_by_clock(django_user_model):
    user = _create_verified_user(
        django_user_model,
        username="clock_expired_reset_user",
        email="clock-expired-reset@example.com",
    )
    issued_at = timezone.now().timestamp() - 1860
    with patch("django.core.signing.time.time", return_value=issued_at):
        old_token = build_password_reset_token(user)

    from accounts.password_reset import get_user_from_password_reset_token

    assert get_user_from_password_reset_token(old_token) is None


@override_settings(
    ALLOWED_HOSTS=["testserver", "luanwu.raywish.cn"],
    CSRF_TRUSTED_ORIGINS=["https://luanwu.raywish.cn"],
    SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
)
def test_password_reset_confirm_passes_https_csrf_with_same_origin_policy(django_user_model):
    from django.test import Client

    user = _create_verified_user(
        django_user_model,
        username="https_csrf_reset_user",
        email="https-csrf-reset@example.com",
    )
    token = build_password_reset_token(user)
    confirm_url = reverse("accounts:password_reset_confirm", kwargs={"token": token})

    csrf_client = Client(enforce_csrf_checks=True)
    get_resp = csrf_client.get(
        confirm_url,
        HTTP_HOST="luanwu.raywish.cn",
        HTTP_X_FORWARDED_PROTO="https",
    )
    assert get_resp.status_code == 200
    assert get_resp["Referrer-Policy"] == "same-origin"
    csrf_cookie = get_resp.cookies["csrftoken"].value

    post_resp = csrf_client.post(
        confirm_url,
        {
            "csrfmiddlewaretoken": csrf_cookie,
            "new_password1": "NewHttpsCsrfPass456!",
            "new_password2": "NewHttpsCsrfPass456!",
        },
        HTTP_HOST="luanwu.raywish.cn",
        HTTP_X_FORWARDED_PROTO="https",
        HTTP_ORIGIN="https://luanwu.raywish.cn",
        HTTP_REFERER=f"https://luanwu.raywish.cn{confirm_url}",
        REMOTE_ADDR="203.0.113.88",
    )
    assert post_resp.status_code == 302
    assert post_resp["Referrer-Policy"] == "same-origin"
    user.refresh_from_db()
    assert user.check_password("NewHttpsCsrfPass456!") is True
