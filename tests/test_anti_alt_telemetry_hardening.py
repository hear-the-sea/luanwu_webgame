from __future__ import annotations

import json
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.anti_alt import telemetry
from accounts.anti_alt.email_policy import canonicalize_email, is_disposable_email_domain
from accounts.anti_alt.telemetry import (
    _cached_user_fp,
    device_has_reached_registration_limit,
    extract_ip_prefix,
    extract_user_agent_family,
    get_device_cookie_name,
    hash_telemetry_value,
    infer_is_mobile_ua,
    normalize_client_ip,
    parse_client_fp_payload,
    upsert_access_signal,
)
from accounts.models import UserAccessEvent, UserAccessSignal
from core.utils.network import get_asgi_client_ip, get_client_ip
from gameplay.models import BotProfile
from gameplay.services.manor.core import ensure_manor

User = get_user_model()


def _create_user(username: str, email: str, *, exempt: bool = False, verified: bool = True):
    user = User.objects.create_user(
        username=username,
        email=email,
        password="StrongPass123!",
        is_active=True,
        email_verified=verified,
        anti_alt_exempt=exempt,
    )
    ensure_manor(user)
    return user


# ============ 1. Proxy / IPv4-mapped IPv6 / IPv6 /64 ============


@override_settings(TRUSTED_PROXY_IPS=["172.18.0.2/32"])
def test_get_client_ip_unwraps_ipv4_mapped_proxy_and_hop():
    request = RequestFactory().get(
        "/",
        REMOTE_ADDR="::ffff:172.18.0.2",
        HTTP_X_FORWARDED_FOR="::ffff:203.0.113.8",
    )
    assert get_client_ip(request, trust_proxy=True) == "203.0.113.8"

    scope = {
        "client": ("::ffff:172.18.0.2", 50000),
        "headers": [(b"x-forwarded-for", b"::ffff:198.51.100.7")],
    }
    assert get_asgi_client_ip(scope, trust_proxy=True) == "198.51.100.7"


@override_settings(TRUSTED_PROXY_IPS=["172.18.0.5/32", "172.18.0.2/32"])
def test_get_client_ip_stops_at_malformed_xff_entry():
    request = RequestFactory().get(
        "/",
        REMOTE_ADDR="172.18.0.5",
        HTTP_X_FORWARDED_FOR="198.51.100.99, not-an-ip, 172.18.0.2",
    )
    assert get_client_ip(request, trust_proxy=True) == "172.18.0.2"


def test_extract_ip_prefix_uses_ipv6_64_and_unwraps_ipv4_mapped():
    assert extract_ip_prefix("203.0.113.42") == "203.0.113.0/24"
    assert extract_ip_prefix("::ffff:203.0.113.42") == "203.0.113.0/24"
    assert extract_ip_prefix("2001:db8:abcd:0012::99") == "2001:db8:abcd:12::/64"


@override_settings(DEBUG=False, TRUSTED_PROXY_IPS=[])
def test_normalize_client_ip_warns_when_trusted_proxies_empty_in_prod(caplog):
    telemetry._last_empty_trusted_proxy_warn_at = 0.0
    request = RequestFactory().get("/", REMOTE_ADDR="::ffff:203.0.113.15")
    with caplog.at_level(logging.ERROR, logger="accounts.anti_alt.telemetry"):
        ip_value = normalize_client_ip(request)
        normalize_client_ip(request)
    assert ip_value == "203.0.113.15"
    warning_records = [r for r in caplog.records if "DJANGO_TRUSTED_PROXY_IPS is empty" in r.getMessage()]
    assert len(warning_records) == 1


# ============ 2. is_mobile anti-spoofing, OpenHarmony, WeCom ============


def test_parse_client_fp_payload_rejects_mobile_spoof_and_equal_hashes():
    desktop_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"
    spoofed = parse_client_fp_payload(
        {
            "exact_hash": "11112222333344445555666677778888",
            "stable_hash": "aaaabbbbccccddddeeeeffff00001111",
            "ls_did": "local_token_1234567890abcdef",
            "is_mobile": True,
        },
        user_agent=desktop_ua,
    )
    assert spoofed.is_mobile is False
    assert spoofed.exact_fp_hash
    assert spoofed.stable_fp_hash

    equal_hashes = parse_client_fp_payload(
        {
            "exact_hash": "11112222333344445555666677778888",
            "stable_hash": "11112222333344445555666677778888",
            "ls_did": "local_token_1234567890abcdef",
        },
        user_agent=desktop_ua,
    )
    assert equal_hashes.exact_fp_hash == ""
    assert equal_hashes.stable_fp_hash == ""
    assert equal_hashes.local_token_hash


def test_openharmony_and_wecom_ua_classification():
    oh_ua = "Mozilla/5.0 (Phone; OpenHarmony 5.0) AppleWebKit/537.36 ArkWeb/4.1.6.1 Mobile Safari/537.36"
    wecom_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) wxwork/4.1.0 MicroMessenger/6.5.2"
    assert infer_is_mobile_ua(oh_ua) is True
    assert extract_user_agent_family(oh_ua).startswith("HarmonyOS/")
    assert extract_user_agent_family(wecom_ua) == "macOS/WeCom"


@pytest.mark.django_db
def test_upsert_access_signal_is_mobile_not_sticky_and_integrity_error_updates_fields():
    user = _create_user("sig-mobile-u1", "sigmobile1@example.com")
    dev_h = hash_telemetry_value("device_did", "1" * 32)
    sfp_h = hash_telemetry_value("stable_fp", "2" * 32)
    efp_h = hash_telemetry_value("exact_fp", "3" * 32)
    loc_h = hash_telemetry_value("local_did", "local_token_1234567890abcdef")

    upsert_access_signal(
        user_id=user.pk,
        ip_address="203.0.113.50",
        device_token_hash=dev_h,
        stable_fp_hash=sfp_h,
        is_mobile=True,
        event_type="login",
    )
    row = UserAccessSignal.objects.get(user=user)
    assert row.is_mobile is True

    upsert_access_signal(
        user_id=user.pk,
        ip_address="203.0.113.50",
        device_token_hash=dev_h,
        stable_fp_hash=sfp_h,
        exact_fp_hash=efp_h,
        local_token_hash=loc_h,
        is_mobile=False,
        user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0",
        event_type="fp_report",
    )
    row.refresh_from_db()
    assert row.is_mobile is False
    assert row.exact_fp_hash == efp_h
    assert row.local_token_hash == loc_h
    assert row.user_agent_family == "Windows/Chrome"

    # Simulate IntegrityError race on create and verify fallback update still refreshes fields.
    from django.db.models import QuerySet

    original_update = QuerySet.update
    update_calls = 0

    def flaky_update(self, **kwargs):
        nonlocal update_calls
        update_calls += 1
        if update_calls == 1:
            return 0
        return original_update(self, **kwargs)

    efp_h2 = hash_telemetry_value("exact_fp", "4" * 32)
    with (
        patch.object(QuerySet, "update", flaky_update),
        patch.object(UserAccessSignal.objects, "create", side_effect=IntegrityError("dup")) as mock_create,
    ):
        upsert_access_signal(
            user_id=user.pk,
            ip_address="203.0.113.50",
            device_token_hash=dev_h,
            stable_fp_hash=sfp_h,
            exact_fp_hash=efp_h2,
            is_mobile=False,
            user_agent="Mozilla/5.0 (Windows NT 10.0) Edg/131.0.0.0",
            event_type="fp_report",
        )
    assert mock_create.call_count == 1
    assert update_calls == 2
    row.refresh_from_db()
    assert row.exact_fp_hash == efp_h2
    assert row.user_agent_family == "Windows/Edge"


# ============ 3. DB fallback for _cached_user_fp & reg limit exclusions ============


@pytest.mark.django_db
def test_cached_user_fp_falls_back_to_latest_signal_on_cache_miss():
    cache.clear()
    user = _create_user("fp-fallback-u1", "fpfallback1@example.com")
    dev_h = hash_telemetry_value("device_did", "a" * 32)
    sfp_h = hash_telemetry_value("stable_fp", "b" * 32)
    efp_h = hash_telemetry_value("exact_fp", "c" * 32)
    loc_h = hash_telemetry_value("local_did", "local_fallback_1234567890")
    now = timezone.now()

    upsert_access_signal(
        user_id=user.pk,
        ip_address="203.0.113.60",
        device_token_hash=dev_h,
        local_token_hash=loc_h,
        exact_fp_hash=efp_h,
        stable_fp_hash=sfp_h,
        is_mobile=False,
        event_type="fp_report",
        seen_at=now - timedelta(hours=2),
    )

    assert _cached_user_fp(user.pk, dev_h) == (efp_h, sfp_h, loc_h, False)
    # Subsequent read should come from warmed cache.
    cache_key = f"anti_alt:last_fp:{user.pk}:{dev_h[:16]}"
    assert isinstance(cache.get(cache_key), dict)


@pytest.mark.django_db
@override_settings(ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2)
def test_device_registration_limit_excludes_exempt_and_bot_users():
    dev_h = hash_telemetry_value("device_did", "d" * 32)
    normal = _create_user("reg-normal", "regnormal@example.com")
    exempt = _create_user("reg-exempt", "regexempt@example.com", exempt=True)
    bot_user = _create_user("reg-bot", "regbot@example.com")
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_user.manor,
        prestige_band="starter",
        growth_seed=101,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    for u in (normal, exempt, bot_user):
        upsert_access_signal(
            user_id=u.pk,
            ip_address="203.0.113.70",
            device_token_hash=dev_h,
            stable_fp_hash=hash_telemetry_value("stable_fp", f"{u.pk}" * 16),
            event_type="login",
        )

    assert device_has_reached_registration_limit(dev_h) is False


# ============ 4. Middleware exclusions & Telemetry endpoint validation ============


@pytest.mark.django_db
def test_middleware_skips_health_cookie_and_telemetry_active_slice(client):
    cache.clear()
    health_resp = client.get("/health/live")
    assert health_resp.status_code == 200
    assert get_device_cookie_name() not in health_resp.cookies

    user = _create_user("tele-mw-u1", "telemw1@example.com")
    client.force_login(user)
    UserAccessEvent.objects.filter(user=user).delete()
    cache.clear()

    payload = {
        "exact_hash": "11112222333344445555666677778888",
        "stable_hash": "aaaabbbbccccddddeeeeffff00001111",
        "ls_did": "local_mw_1234567890abcdef",
        "is_mobile": False,
    }
    resp = client.post(
        reverse("accounts:client_telemetry_report"),
        data=json.dumps(payload),
        content_type="application/json",
        REMOTE_ADDR="198.51.100.81",
    )
    assert resp.status_code == 200
    event_types = list(UserAccessEvent.objects.filter(user=user).values_list("event_type", flat=True))
    assert event_types == [UserAccessEvent.EventType.FP_REPORT]


@pytest.mark.django_db
def test_telemetry_endpoint_strict_validation_and_throttle_order(client):
    cache.clear()
    user = _create_user("tele-val-u1", "televal1@example.com")
    client.force_login(user)
    url = reverse("accounts:client_telemetry_report")

    wrong_ct = client.post(url, data="{}", content_type="text/plain")
    assert wrong_ct.status_code == 415

    too_big = client.post(url, data='{"x":"' + ("a" * 5000) + '"}', content_type="application/json")
    assert too_big.status_code == 400
    assert too_big.json()["error"] == "payload_too_large"

    bad_json = client.post(url, data="{broken", content_type="application/json")
    assert bad_json.status_code == 400
    assert bad_json.json()["error"] == "invalid_json"

    same_hash = client.post(
        url,
        data=json.dumps(
            {
                "exact_hash": "11112222333344445555666677778888",
                "stable_hash": "11112222333344445555666677778888",
                "ls_did": "local_val_1234567890abcdef",
            }
        ),
        content_type="application/json",
    )
    assert same_hash.status_code == 400
    assert same_hash.json()["error"] == "invalid_fingerprint"

    # Hitting hourly limit must not set throttle_key before returning.
    cache.set(f"anti_alt:client_report_hour:{user.pk}", 30, timeout=3600)
    capped = client.post(
        url,
        data=json.dumps(
            {
                "exact_hash": "11112222333344445555666677778888",
                "stable_hash": "aaaabbbbccccddddeeeeffff00001111",
                "ls_did": "local_val_1234567890abcdef",
            }
        ),
        content_type="application/json",
    )
    assert capped.status_code == 200
    assert cache.get(f"anti_alt:client_report:{user.pk}:{UserAccessEvent.EventType.FP_REPORT}") is None


# ============ 5. Email policy, verification template & canonical lock ============


def test_email_policy_nfkc_idna_and_extra_disposable_domains():
    assert canonicalize_email("  U.S.E.R+x＠GMAIL.COM ") == "user@gmail.com"
    assert canonicalize_email("player@bücher.de") == "player@xn--bcher-kva.de"
    for domain in ("1secmail.com", "mail.tm", "mail.gw", "grr.la", "tempmail.plus", "snapmail.cc"):
        assert is_disposable_email_domain(f"alt@{domain}") is True
    # Preserve existing _PLUS_ALIAS_DOMAINS behavior.
    assert canonicalize_email("hero.name+99@qq.com") == "hero.name@qq.com"
    # Overlong IDNA punycode expansion returns "" instead of truncating or exceeding DB column width.
    overlong = f"{'a' * 10}@" + ".".join(["ü" * 40] * 6) + ".com"
    assert canonicalize_email(overlong) == ""


@pytest.mark.django_db
def test_email_verification_template_has_static_client_fp_input(client):
    from accounts.email_verification import build_email_verification_token

    pending = _create_user("verify-fp-u1", "verifyfp1@example.com", verified=False)
    token = build_email_verification_token(pending)
    resp = client.get(reverse("accounts:verify_email", kwargs={"token": token}))
    assert resp.status_code == 200
    assert 'name="_client_fp"' in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_register_view_blocks_when_canonical_email_lock_held(client):
    import hashlib

    cache.clear()
    canon = canonicalize_email("race.user+1@googlemail.com")
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
    lock_key = f"anti_alt:reg_canon_email:{digest}"
    cache.set(lock_key, "1", timeout=15)
    try:
        with patch("accounts.views._resolve_email_quota_state", return_value=(False, "")):
            resp = client.post(
                reverse("accounts:register"),
                {
                    "username": "race-user-1",
                    "email": "race.user+1@googlemail.com",
                    "manor_name": "并发锁验证庄园",
                    "region": "overseas",
                    "password1": "StrongPass123!",
                    "password2": "StrongPass123!",
                },
                REMOTE_ADDR="198.51.100.92",
            )
    finally:
        cache.delete(lock_key)
    assert resp.status_code == 200
    assert User.objects.filter(username="race-user-1").exists() is False
    assert "正在处理中" in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_register_view_canonical_email_lock_uses_owner_checked_release(client):
    import hashlib

    cache.clear()
    canon = canonicalize_email("owner.lock@gmail.com")
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
    lock_key = f"anti_alt:reg_canon_email:{digest}"

    def overwrite_lock_during_reserve(*args, **kwargs):
        from accounts.email_quota import EmailProviderUnavailable

        # Simulate a slow request whose lock expired and was acquired by another owner.
        cache.set(lock_key, "other-owner-token", timeout=15)
        raise EmailProviderUnavailable("busy")

    with (
        patch("accounts.views._resolve_email_quota_state", return_value=(False, "")),
        patch("accounts.views.reserve_email_send_slot", side_effect=overwrite_lock_during_reserve),
    ):
        resp = client.post(
            reverse("accounts:register"),
            {
                "username": "owner-lock-u1",
                "email": "owner.lock@gmail.com",
                "manor_name": "并发归属验证庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
            },
            REMOTE_ADDR="198.51.100.93",
        )
    assert resp.status_code == 200
    assert cache.get(lock_key) == "other-owner-token"


@pytest.mark.django_db
def test_cached_user_fp_caches_empty_sentinel_to_avoid_repeated_db_queries(django_assert_num_queries):
    cache.clear()
    user = _create_user("fp-empty-u1", "fpempty1@example.com")
    dev_h = hash_telemetry_value("device_did", "f" * 32)
    cache_key = f"anti_alt:last_fp:{user.pk}:{dev_h[:16]}"

    assert _cached_user_fp(user.pk, dev_h) == ("", "", "", False)
    assert cache.get(cache_key) == {"empty": 1}

    with django_assert_num_queries(0):
        assert _cached_user_fp(user.pk, dev_h) == ("", "", "", False)
