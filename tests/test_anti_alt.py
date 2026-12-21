from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

import pytest
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.anti_alt.detector import detect_alt_clusters
from accounts.anti_alt.email_policy import canonicalize_email, extract_email_prefix_stem, is_disposable_email_domain
from accounts.anti_alt.enforcer import run_anti_alt_monitor_scan
from accounts.anti_alt.sanctions import expire_all_due_temporary_bans, restore_user_account
from accounts.anti_alt.telemetry import (
    get_device_cookie_name,
    hash_telemetry_value,
    sign_device_token,
    upsert_access_signal,
)
from accounts.models import AccountSanction, AltDetectionCluster, UserAccessEvent, UserAccessSignal
from accounts.tasks import scan_anti_alt_clusters_task
from gameplay.models import BotProfile, Manor, Message
from gameplay.services.manor.core import ensure_manor
from websocket.consumers.session_guard import is_websocket_session_valid

User = get_user_model()


def _create_human_user(
    username: str,
    email: str,
    *,
    days_ago: float = 10.0,
    prestige_spent: int = 0,
    prestige: int = 0,
    password: str = "StrongPass123!",
):
    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        is_active=True,
        email_verified=True,
    )
    joined_at = timezone.now() - timedelta(days=days_ago)
    User.objects.filter(pk=user.pk).update(date_joined=joined_at)
    user.refresh_from_db()
    manor = ensure_manor(user)
    if prestige_spent or prestige:
        Manor.objects.filter(pk=manor.pk).update(
            prestige_silver_spent=prestige_spent,
            prestige=prestige,
        )
    return user


def _record_synthetic_access(
    user,
    *,
    ip: str,
    device_raw: str = "",
    local_raw: str = "",
    exact_raw: str = "",
    stable_raw: str = "",
    is_mobile: bool = False,
    has_cookie: bool = True,
    event_type: str = UserAccessEvent.EventType.LOGIN,
    created_at=None,
):
    ts = created_at or timezone.now()
    dev_h = hash_telemetry_value("device_did", device_raw) if device_raw else ""
    loc_h = hash_telemetry_value("local_did", local_raw) if local_raw else ""
    efp_h = hash_telemetry_value("exact_fp", exact_raw) if exact_raw else ""
    sfp_h = hash_telemetry_value("stable_fp", stable_raw) if stable_raw else ""
    UserAccessEvent.objects.create(
        user=user,
        event_type=event_type,
        ip_address=ip,
        ip_prefix=f"{ip.rsplit('.', 1)[0]}.0/24" if "." in ip else "",
        device_token_hash=dev_h,
        local_token_hash=loc_h,
        exact_fp_hash=efp_h,
        stable_fp_hash=sfp_h,
        is_mobile=is_mobile,
        has_device_cookie=has_cookie,
        created_at=ts,
    )
    upsert_access_signal(
        user_id=int(user.pk),
        ip_address=ip,
        device_token_hash=dev_h,
        local_token_hash=loc_h,
        exact_fp_hash=efp_h,
        stable_fp_hash=sfp_h,
        is_mobile=is_mobile,
        event_type=event_type,
        seen_at=ts,
    )


# ============ 1. 邮箱防绕过与注册护栏 ============


def test_email_canonicalization_and_disposable_filtering():
    assert canonicalize_email("  U.S.E.R+alt1@GoogleMail.com ") == "user@gmail.com"
    assert canonicalize_email("player+tag@outlook.com") == "player@outlook.com"
    assert canonicalize_email("hero.name+99@qq.com") == "hero.name@qq.com"

    assert is_disposable_email_domain("bot@mailinator.com") is True
    assert is_disposable_email_domain("alt@sub.10minutemail.com") is True
    assert is_disposable_email_domain("real@qq.com") is False
    assert is_disposable_email_domain("real@gmail.com") is False

    assert extract_email_prefix_stem("warrior01@qq.com") == ("warrior", "qq.com")
    assert extract_email_prefix_stem("warrior02@qq.com") == ("warrior", "qq.com")
    assert extract_email_prefix_stem("a1@qq.com") == ("", "")


@pytest.mark.django_db
def test_signup_rejects_gmail_alias_duplicate_and_disposable_email(client):
    cache.clear()
    _create_human_user("gmail-owner", "lord.alpha@gmail.com")

    alias_resp = client.post(
        reverse("accounts:register"),
        {
            "username": "gmail-alias-alt",
            "email": "lordalpha+alt2@googlemail.com",
            "manor_name": "别名庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
        REMOTE_ADDR="198.51.100.11",
    )
    assert alias_resp.status_code == 200
    assert User.objects.filter(username="gmail-alias-alt").exists() is False
    assert "该邮箱已注册" in alias_resp.content.decode("utf-8")

    disposable_resp = client.post(
        reverse("accounts:register"),
        {
            "username": "temp-mail-alt",
            "email": "throwaway@mailinator.com",
            "manor_name": "临时邮箱庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
        REMOTE_ADDR="198.51.100.12",
    )
    assert disposable_resp.status_code == 200
    assert User.objects.filter(username="temp-mail-alt").exists() is False
    assert "一次性临时邮箱" in disposable_resp.content.decode("utf-8")


@pytest.mark.django_db
@override_settings(ANTI_ALT_DEVICE_REG_LIMIT_ENABLED=True, ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2)
def test_signup_blocks_third_account_on_same_signed_device_cookie(client):
    cache.clear()
    raw_dev = "a" * 32
    u1 = _create_human_user("dev-u1", "dev1@example.com")
    u2 = _create_human_user("dev-u2", "dev2@example.com")
    _record_synthetic_access(u1, ip="198.51.100.20", device_raw=raw_dev)
    _record_synthetic_access(u2, ip="198.51.100.20", device_raw=raw_dev)

    client.cookies[get_device_cookie_name()] = sign_device_token(raw_dev)
    resp = client.post(
        reverse("accounts:register"),
        {
            "username": "dev-u3",
            "email": "dev3@example.com",
            "manor_name": "超额第三庄园",
            "region": "overseas",
            "password1": "StrongPass123!",
            "password2": "StrongPass123!",
        },
        REMOTE_ADDR="198.51.100.20",
    )
    assert resp.status_code == 200
    assert User.objects.filter(username="dev-u3").exists() is False
    assert "最多 2 个" in resp.content.decode("utf-8")
    assert "已达上限" in resp.content.decode("utf-8")


# ============ 2. 遥测采集与前端上报接口 ============


@pytest.mark.django_db
def test_login_issues_device_cookie_and_client_telemetry_endpoint_stores_hashed_fp(client):
    cache.clear()
    user = _create_human_user("telemetry-u1", "tele1@example.com")
    fp_payload = {
        "exact_hash": "11112222333344445555666677778888",
        "stable_hash": "aaaabbbbccccddddeeeeffff00001111",
        "ls_did": "local_token_1234567890abcdef",
        "is_mobile": False,
    }

    login_resp = client.post(
        reverse("accounts:login"),
        {
            "username": "telemetry-u1",
            "password": "StrongPass123!",
            "_client_fp": json.dumps(fp_payload),
        },
        REMOTE_ADDR="198.51.100.31",
    )
    assert login_resp.status_code == 302
    assert get_device_cookie_name() in login_resp.cookies

    report_resp = client.post(
        reverse("accounts:client_telemetry_report"),
        data=json.dumps({**fp_payload, "focus_event": True}),
        content_type="application/json",
        REMOTE_ADDR="198.51.100.31",
    )
    assert report_resp.status_code == 200
    assert report_resp.json() == {"ok": True}

    events = list(UserAccessEvent.objects.filter(user=user).order_by("created_at"))
    assert any(e.event_type == UserAccessEvent.EventType.LOGIN for e in events)
    assert any(e.event_type == UserAccessEvent.EventType.FOCUS_SWITCH for e in events)
    # Raw client hashes/tokens are server-salted before persisting.
    for evt in events:
        assert evt.exact_fp_hash != fp_payload["exact_hash"]
        assert evt.stable_fp_hash != fp_payload["stable_hash"]
        assert evt.local_token_hash != fp_payload["ls_did"]
    assert UserAccessSignal.objects.filter(user=user, ip_address="198.51.100.31").exists()


# ============ 3. 多维检测准确率测试（真阳性 + 反误封保护） ============


@pytest.mark.django_db
def test_two_accounts_on_same_device_are_compliant_and_not_flagged():
    now = timezone.now()
    u1 = _create_human_user("ok-main", "ok1@example.com", days_ago=15, prestige_spent=10000)
    u2 = _create_human_user("ok-alt", "ok2@example.com", days_ago=10, prestige_spent=2000)
    _record_synthetic_access(
        u1,
        ip="203.0.113.5",
        device_raw="b" * 32,
        exact_raw="1" * 32,
        stable_raw="2" * 32,
        created_at=now - timedelta(minutes=10),
    )
    _record_synthetic_access(
        u2,
        ip="203.0.113.5",
        device_raw="b" * 32,
        exact_raw="1" * 32,
        stable_raw="2" * 32,
        created_at=now - timedelta(minutes=5),
    )

    clusters = detect_alt_clusters(now=now)
    assert clusters == []


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_incognito_third_account_detected_with_high_confidence_and_auto_banned():
    now = timezone.now()
    main = _create_human_user("incog-main", "imain@example.com", days_ago=20, prestige_spent=20000)
    alt1 = _create_human_user("incog-alt1", "ialt1@example.com", days_ago=10, prestige_spent=3000)
    alt2_incog = _create_human_user("incog-alt2", "ialt2@example.com", days_ago=1, prestige_spent=200)

    # Normal browser shares persistent cookie between main & alt1.
    _record_synthetic_access(
        main,
        ip="198.51.100.50",
        device_raw="c" * 32,
        exact_raw="e" * 32,
        stable_raw="f" * 32,
        has_cookie=True,
        created_at=now - timedelta(minutes=20),
    )
    _record_synthetic_access(
        alt1,
        ip="198.51.100.50",
        device_raw="c" * 32,
        exact_raw="e" * 32,
        stable_raw="f" * 32,
        has_cookie=True,
        created_at=now - timedelta(minutes=12),
    )
    # Third account uses Chrome Incognito: NO prior device cookie, brand new cookie token,
    # but exact same PC exact_fp + same IP + serial switch 4 minutes after alt1!
    _record_synthetic_access(
        alt2_incog,
        ip="198.51.100.50",
        device_raw="d" * 32,
        exact_raw="e" * 32,
        stable_raw="f" * 32,
        has_cookie=False,
        created_at=now - timedelta(minutes=8),
    )

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.clusters_detected == 1
    assert summary.first_offenses_enforced == 1
    assert summary.alts_banned == 1
    assert summary.mains_temp_banned == 0

    main.refresh_from_db()
    alt1.refresh_from_db()
    alt2_incog.refresh_from_db()

    assert alt2_incog.ban_status == User.BanStatus.TEMPORARY
    assert alt2_incog.banned_until == now + timedelta(hours=48)
    assert main.ban_status == User.BanStatus.NONE
    assert alt1.ban_status == User.BanStatus.NONE
    assert main.anti_alt_warning_count == 1
    assert main.anti_alt_last_warned_at is not None
    assert "最多 2 个账号" in main.anti_alt_pending_notice
    assert Message.objects.filter(manor=main.manor, title="多账号违规警告通知").exists()


@pytest.mark.django_db
def test_cross_browser_pc_alts_detected_via_stable_fp_and_serial_switching():
    now = timezone.now()
    u1 = _create_human_user("xb-main", "xb1@example.com", days_ago=15, prestige_spent=15_000_000)
    u2 = _create_human_user("xb-edge", "xb2@example.com", days_ago=14, prestige_spent=1_000_000)
    u3 = _create_human_user("xb-ff", "xb3@example.com", days_ago=14, prestige_spent=500_000)

    # Different browsers -> different device cookies & different exact_fp,
    # same PC hardware -> identical stable_fp + same non-public IP + serial switches + reg burst!
    for step, (user, dev, exact) in enumerate(
        [
            (u1, "1" * 32, "a1" * 16),
            (u2, "2" * 32, "b2" * 16),
            (u1, "1" * 32, "a1" * 16),
            (u3, "3" * 32, "c3" * 16),
            (u2, "2" * 32, "b2" * 16),
            (u3, "3" * 32, "c3" * 16),
        ]
    ):
        _record_synthetic_access(
            user,
            ip="198.51.100.60",
            device_raw=dev,
            exact_raw=exact,
            stable_raw="9" * 32,
            created_at=now - timedelta(minutes=60 - step * 5),
        )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert clusters[0].evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert clusters[0].auto_enforceable is False
    assert clusters[0].confidence_score >= 85
    assert clusters[0].evidence_summary["downgraded_reason"] == "low_edge_density_chain"
    assert set(clusters[0].member_user_ids) == {u1.pk, u2.pk, u3.pk}


@pytest.mark.django_db
def test_home_wifi_multi_device_ip_comovement_with_serial_and_asymmetry_detected():
    now = timezone.now()
    pc_main = _create_human_user("wifi-main", "wifi01@qq.com", days_ago=20, prestige_spent=30000)
    phone1 = _create_human_user("wifi-p1", "wifi02@qq.com", days_ago=10, prestige_spent=500)
    phone2 = _create_human_user("wifi-p2", "wifi03@qq.com", days_ago=5, prestige_spent=200)

    # Dynamic residential IP rotates 3 times over 10 days; all 3 devices move together and switch serially.
    rotating_ips = [
        ("198.51.100.71", 9),
        ("198.51.100.72", 5),
        ("198.51.100.73", 1),
    ]
    for ip, days_before in rotating_ips:
        base_ts = now - timedelta(days=days_before)
        _record_synthetic_access(
            pc_main, ip=ip, device_raw="a1" * 16, exact_raw="11" * 16, stable_raw="s1" * 16, created_at=base_ts
        )
        _record_synthetic_access(
            phone1,
            ip=ip,
            device_raw="a2" * 16,
            exact_raw="22" * 16,
            stable_raw="s2" * 16,
            is_mobile=True,
            created_at=base_ts + timedelta(minutes=3),
        )
        _record_synthetic_access(
            phone2,
            ip=ip,
            device_raw="a3" * 16,
            exact_raw="33" * 16,
            stable_raw="s3" * 16,
            is_mobile=True,
            created_at=base_ts + timedelta(minutes=6),
        )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert clusters[0].evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert clusters[0].auto_enforceable is False
    assert clusters[0].confidence_score >= 85
    assert clusters[0].evidence_summary["downgraded_reason"] in {"low_edge_density_chain", "both_mobile_only"}
    assert set(clusters[0].member_user_ids) == {pc_main.pk, phone1.pk, phone2.pk}


@pytest.mark.django_db
def test_dorm_roommates_on_shared_ip_playing_concurrently_are_never_false_banned():
    now = timezone.now()
    roommates = [
        _create_human_user(f"dorm-{i}", f"dorm_real_{i}@example.com", days_ago=20 - i, prestige_spent=8000 + i * 200)
        for i in range(4)
    ]

    # All 4 roommates share dorm IP on separate laptops and actively click within 2 seconds of each other.
    for minute_offset in (10, 8, 6, 4):
        base_ts = now - timedelta(minutes=minute_offset)
        for idx, user in enumerate(roommates):
            _record_synthetic_access(
                user,
                ip="203.0.113.88",
                device_raw=f"{idx:02x}" * 16,
                exact_raw=f"e{idx}" * 16,
                stable_raw=f"f{idx}" * 16,
                created_at=base_ts + timedelta(seconds=idx * 2),
            )

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0
    assert summary.mains_temp_banned == 0
    assert User.objects.filter(pk__in=[u.pk for u in roommates], ban_status=User.BanStatus.NONE).count() == 4


@pytest.mark.django_db
def test_mobile_iphone_same_fingerprint_on_4g_cgnat_is_never_false_banned():
    now = timezone.now()
    strangers = [
        _create_human_user(f"ios-{i}", f"ios_stranger_{i}@qq.com", days_ago=25 - i * 3, prestige_spent=5000)
        for i in range(4)
    ]

    # Same homogeneous iPhone Safari fingerprint + same 4G CGNAT IP, separated by hours, no feeding.
    for idx, user in enumerate(strangers):
        _record_synthetic_access(
            user,
            ip="203.0.113.99",
            device_raw=f"d{idx}" * 16,
            exact_raw="aa" * 16,
            stable_raw="bb" * 16,
            is_mobile=True,
            created_at=now - timedelta(hours=idx * 4 + 1),
        )

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0
    assert summary.mains_temp_banned == 0


@pytest.mark.django_db
def test_virtual_player_bots_are_strictly_excluded_from_anti_alt_detection():
    now = timezone.now()
    bots = []
    for i in range(4):
        u = _create_human_user(f"bot-u-{i}", f"bot{i}@example.com")
        BotProfile.objects.create(
            manor=u.manor,
            prestige_band="starter",
            growth_seed=100 + i,
            next_growth_at=now + timedelta(hours=1),
            abandon_at=now + timedelta(days=30),
            retire_at=now + timedelta(days=60),
        )
        _record_synthetic_access(u, ip="198.51.100.91", device_raw="9" * 32, created_at=now - timedelta(minutes=i + 1))
        bots.append(u)

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.clusters_detected == 0
    assert summary.alts_banned == 0


# ============ 4. 主号保护锁、再犯大号封3天、拦截与到期自动解封 ============


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_primary_protection_lock_protects_newly_registered_high_prestige_main():
    now = timezone.now()
    old_abandoned = _create_human_user("old-low", "oldlow@example.com", days_ago=60, prestige_spent=100)
    mid_alt = _create_human_user("mid-alt", "midalt@example.com", days_ago=30, prestige_spent=200)
    newest_true_main = _create_human_user("new-true-main", "truemain@example.com", days_ago=5, prestige_spent=50000)

    for u in (old_abandoned, mid_alt, newest_true_main):
        _record_synthetic_access(u, ip="198.51.100.101", device_raw="7" * 32, created_at=now - timedelta(minutes=5))

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 1
    assert summary.first_offenses_enforced == 1

    old_abandoned.refresh_from_db()
    mid_alt.refresh_from_db()
    newest_true_main.refresh_from_db()

    # True main is protected; oldest other (old_abandoned) kept; mid_alt (newest non-main) frozen 48h on first offense!
    assert newest_true_main.ban_status == User.BanStatus.NONE
    assert old_abandoned.ban_status == User.BanStatus.NONE
    assert mid_alt.ban_status == User.BanStatus.TEMPORARY


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_repeat_offense_bans_new_alt_and_temp_bans_main_for_3_days_then_auto_expires(client):
    cache.clear()
    now = timezone.now()
    t0 = now - timedelta(days=3)
    main = _create_human_user("rep-main", "repmain@example.com", days_ago=30, prestige_spent=25000)
    alt1 = _create_human_user("rep-alt1", "repalt1@example.com", days_ago=20, prestige_spent=2000)
    alt2 = _create_human_user("rep-alt2", "repalt2@example.com", days_ago=10, prestige_spent=500)

    for u in (main, alt1, alt2):
        _record_synthetic_access(u, ip="198.51.100.111", device_raw="8" * 32, created_at=t0)

    # First offense: alt2 permanently banned, main warned (NOT banned).
    first_summary = run_anti_alt_monitor_scan(now=t0 + timedelta(minutes=5))
    assert first_summary.first_offenses_enforced == 1
    assert first_summary.alts_banned == 1
    assert first_summary.mains_temp_banned == 0

    main.refresh_from_db()
    alt2.refresh_from_db()
    assert alt2.ban_status == User.BanStatus.TEMPORARY
    assert alt2.banned_until == t0 + timedelta(minutes=5) + timedelta(hours=48)
    assert main.ban_status == User.BanStatus.NONE
    assert main.anti_alt_warning_count == 1

    # Player logs into main, sees one-time pending warning flash, then ignores warning and registers alt3!
    assert client.login(username="rep-main", password="StrongPass123!") is True
    home_resp = client.get(reverse("home"), REMOTE_ADDR="198.51.100.111")
    assert home_resp.status_code == 200
    assert any("最多 2 个账号" in str(m) for m in get_messages(home_resp.wsgi_request))

    t1 = now - timedelta(hours=12)
    alt3 = _create_human_user("rep-alt3", "repalt3@example.com", days_ago=1, prestige_spent=100)
    User.objects.filter(pk=alt3.pk).update(date_joined=t1 - timedelta(hours=1))
    alt3.refresh_from_db()
    _record_synthetic_access(main, ip="198.51.100.111", device_raw="8" * 32, created_at=t1 - timedelta(minutes=10))
    _record_synthetic_access(alt1, ip="198.51.100.111", device_raw="8" * 32, created_at=t1 - timedelta(minutes=8))
    _record_synthetic_access(alt3, ip="198.51.100.111", device_raw="8" * 32, created_at=t1 - timedelta(minutes=5))

    # Repeat offense: alt3 permanently banned AND main temporarily banned for 3 days (still active at `now`)!
    repeat_summary = run_anti_alt_monitor_scan(now=t1)
    assert repeat_summary.repeat_offenses_enforced == 1
    assert repeat_summary.alts_banned == 1
    assert repeat_summary.mains_temp_banned == 1

    main.refresh_from_db()
    alt3.refresh_from_db()
    assert alt3.ban_status == User.BanStatus.PERMANENT
    assert main.ban_status == User.BanStatus.TEMPORARY
    assert main.banned_until == t1 + timedelta(days=3)
    assert main.is_currently_banned(now=now) is True

    # While banned: old session was invalidated and fresh login is rejected with clear temporary ban notice.
    blocked_login = client.post(
        reverse("accounts:login"),
        {"username": "rep-main", "password": "StrongPass123!"},
        REMOTE_ADDR="198.51.100.111",
    )
    assert blocked_login.status_code == 200
    assert any("临时封禁" in str(m) for m in get_messages(blocked_login.wsgi_request))

    # After 3 days expire: periodic task clears temporary ban and user can log in again.
    expired_count = expire_all_due_temporary_bans(now=t1 + timedelta(days=3, minutes=1))
    assert expired_count == 1
    main.refresh_from_db()
    assert main.ban_status == User.BanStatus.NONE
    assert main.banned_until is None
    assert AccountSanction.objects.filter(
        user=main,
        action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
        status=AccountSanction.Status.EXPIRED,
    ).exists()


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_first_offense_with_five_accounts_bans_all_three_excess_and_respects_24h_grace():
    now = timezone.now()
    t0 = now - timedelta(hours=10)
    main = _create_human_user("five-main", "fmain@example.com", days_ago=30, prestige_spent=20000)
    alt1 = _create_human_user("five-alt1", "falt1@example.com", days_ago=25, prestige_spent=3000)
    alt2 = _create_human_user("five-alt2", "falt2@example.com", days_ago=15, prestige_spent=200)
    alt3 = _create_human_user("five-alt3", "falt3@example.com", days_ago=10, prestige_spent=100)
    alt4 = _create_human_user("five-alt4", "falt4@example.com", days_ago=5, prestige_spent=50)

    for u in (main, alt1, alt2, alt3, alt4):
        _record_synthetic_access(u, ip="198.51.100.115", device_raw="5" * 32, created_at=t0)

    summary = run_anti_alt_monitor_scan(now=t0 + timedelta(minutes=5))
    assert summary.first_offenses_enforced == 1
    assert summary.alts_banned == 3
    assert summary.mains_temp_banned == 0

    for u in (main, alt1, alt2, alt3, alt4):
        u.refresh_from_db()
    assert main.ban_status == User.BanStatus.NONE
    assert alt1.ban_status == User.BanStatus.NONE
    assert alt2.ban_status == User.BanStatus.TEMPORARY
    assert alt3.ban_status == User.BanStatus.TEMPORARY
    assert alt4.ban_status == User.BanStatus.TEMPORARY

    # A pre-warning lagging alt active within the 24h grace window gets cleaned up WITHOUT banning main.
    lag_alt = _create_human_user("five-lag", "flag@example.com", days_ago=8, prestige_spent=50)
    _record_synthetic_access(lag_alt, ip="198.51.100.115", device_raw="5" * 32, created_at=t0 + timedelta(hours=2))
    grace_summary = run_anti_alt_monitor_scan(now=t0 + timedelta(hours=3))
    assert grace_summary.alts_banned == 1
    assert grace_summary.mains_temp_banned == 0
    main.refresh_from_db()
    lag_alt.refresh_from_db()
    assert lag_alt.ban_status == User.BanStatus.TEMPORARY
    assert main.ban_status == User.BanStatus.NONE


@pytest.mark.django_db
def test_banned_user_kicked_by_middleware_and_websocket_session_guard(client):
    cache.clear()
    user = _create_human_user("ws-ban-u", "wsban@example.com")
    assert client.login(username="ws-ban-u", password="StrongPass123!") is True
    session_key = client.session.session_key
    assert session_key

    # Ban user while already logged in.
    user.ban_status = User.BanStatus.PERMANENT
    user.ban_reason = "测试封禁"
    user.save(update_fields=("ban_status", "ban_reason"))

    # WebSocket session guard rejects banned user immediately.
    scope = {
        "user": user,
        "session": type("S", (), {"session_key": session_key})(),
    }
    assert is_websocket_session_valid(scope) is False

    # HTTP middleware logs out banned user and returns 403 for JSON / redirect for HTML.
    api_resp = client.get(reverse("home"), HTTP_ACCEPT="application/json")
    assert api_resp.status_code == 403


# ============ 5. 后台恢复账号功能、豁免防复封与任务路由 ============


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_admin_restore_account_view_and_cluster_restore_prevent_reban(client):
    now = timezone.now()
    admin_user = User.objects.create_superuser("superadmin", "admin@example.com", "AdminPass123!")
    u1 = _create_human_user("res-u1", "res1@example.com", days_ago=15, prestige_spent=10000)
    u2 = _create_human_user("res-u2", "res2@example.com", days_ago=10, prestige_spent=5000)
    u3 = _create_human_user("res-u3", "res3@example.com", days_ago=5, prestige_spent=1000)

    for u in (u1, u2, u3):
        _record_synthetic_access(u, ip="198.51.100.121", device_raw="f" * 32, created_at=now - timedelta(minutes=2))

    run_anti_alt_monitor_scan(now=now)
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.TEMPORARY

    # Admin restores u3 via dedicated restore view.
    client.force_login(admin_user)
    restore_url = reverse("admin:accounts_user_restore_account", args=[u3.pk])
    get_resp = client.get(restore_url)
    assert get_resp.status_code == 200
    post_resp = client.post(
        restore_url,
        {
            "restore_note": "核实为家人共用设备，予以恢复",
            "grant_exempt": "on",
            "clear_warnings": "",
        },
    )
    assert post_resp.status_code == 302

    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE
    assert u3.anti_alt_exempt is True
    assert AccountSanction.objects.filter(
        user=u3,
        status=AccountSanction.Status.RESTORED,
        restored_by=admin_user,
    ).exists()
    assert LogEntry.objects.filter(user=admin_user, object_id=str(u3.pk)).exists()

    # Immediate rescan ignores pardoned pre-restore evidence (0 detected, 0 banned).
    rescan_before_login = run_anti_alt_monitor_scan(now=now + timedelta(minutes=10))
    assert rescan_before_login.alts_banned == 0
    assert rescan_before_login.clusters_detected == 0

    # Even after u3 logs back in on the same device, anti_alt_exempt=True excludes u3 from detection
    # so no new active cluster or sanction is created for u3.
    _record_synthetic_access(u3, ip="198.51.100.121", device_raw="f" * 32, created_at=now + timedelta(minutes=30))
    rescan = run_anti_alt_monitor_scan(now=now + timedelta(hours=1))
    assert rescan.alts_banned == 0
    assert rescan.clusters_detected == 0
    assert AccountSanction.objects.filter(user=u3, status=AccountSanction.Status.ACTIVE).count() == 0
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE

    # Cluster-level restore helper also marks cluster RESTORED_EXEMPT cleanly.
    cluster = AltDetectionCluster.objects.latest("id")
    restore_user_account(u1, admin_user=admin_user, grant_exempt=True, clear_warnings=True)
    u1.refresh_from_db()
    assert u1.anti_alt_warning_count == 0
    assert cluster.primary_user_id == u1.pk


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_management_command_dry_run_and_celery_task_routing():
    now = timezone.now()
    u1 = _create_human_user("cli-u1", "cli1@example.com", days_ago=10, prestige_spent=5000)
    u2 = _create_human_user("cli-u2", "cli2@example.com", days_ago=8, prestige_spent=1000)
    u3 = _create_human_user("cli-u3", "cli3@example.com", days_ago=2, prestige_spent=100)
    for u in (u1, u2, u3):
        _record_synthetic_access(u, ip="198.51.100.131", device_raw="e" * 32, created_at=now - timedelta(minutes=2))

    out = StringIO()
    call_command("run_anti_alt_scan", "--dry-run", stdout=out)
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert payload["alts_banned"] == 1
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE

    # Verify Celery queue routing and scheduled execution.
    assert settings.CELERY_TASK_ROUTES["accounts.scan_anti_alt_clusters"] == {
        "queue": settings.CELERY_TIMER_MAINTENANCE_QUEUE
    }
    assert "scan-anti-alt-clusters" in settings.CELERY_BEAT_SCHEDULE
    cache.clear()
    task_result = scan_anti_alt_clusters_task(dry_run=True)
    assert task_result["alts_banned"] == 1


# ============ 6. 复查补强用例（真无痕多会话、家庭家宽防误杀、防洪、豁免不占额度） ============


@pytest.mark.django_db
def test_real_world_incognito_reopened_hours_apart_still_caught_via_ephemeral_cookies():
    """Real Chrome Incognito gets a fresh wg_did on GET /login/ so POST has has_device_cookie=True;
    reopening incognito across 2 sessions produces >= 2 ephemeral cookies on the exact same PC exact_fp."""
    now = timezone.now()
    main = _create_human_user("ri-main", "rimain@example.com", days_ago=20, prestige_spent=20000)
    alt1 = _create_human_user("ri-alt1", "rialt1@example.com", days_ago=15, prestige_spent=5000)
    incog_alt = _create_human_user("ri-incog", "riincog@example.com", days_ago=3, prestige_spent=200)

    # Normal Chrome for main & alt1 (persistent cookie "aa"*16)
    _record_synthetic_access(
        main,
        ip="198.51.100.141",
        device_raw="aa" * 16,
        exact_raw="ee" * 16,
        stable_raw="ff" * 16,
        has_cookie=True,
        created_at=now - timedelta(days=2, hours=10),
    )
    _record_synthetic_access(
        alt1,
        ip="198.51.100.141",
        device_raw="aa" * 16,
        exact_raw="ee" * 16,
        stable_raw="ff" * 16,
        has_cookie=True,
        created_at=now - timedelta(days=2, hours=5),
    )
    # Incognito alt opened on two separate days (> 8h apart from main/alt1, no serial switch!),
    # each time receiving a brand-new ephemeral cookie (has_cookie=True on POST) on exact same PC exact_fp!
    _record_synthetic_access(
        incog_alt,
        ip="198.51.100.141",
        device_raw="bb" * 16,
        exact_raw="ee" * 16,
        stable_raw="ff" * 16,
        has_cookie=True,
        created_at=now - timedelta(days=2, hours=1),
    )
    _record_synthetic_access(
        incog_alt,
        ip="198.51.100.141",
        device_raw="cc" * 16,
        exact_raw="ee" * 16,
        stable_raw="ff" * 16,
        has_cookie=True,
        created_at=now - timedelta(hours=3),
    )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert clusters[0].auto_enforceable is True
    assert clusters[0].confidence_score >= 90
    assert set(clusters[0].member_user_ids) == {main.pk, alt1.pk, incog_alt.pk}


@pytest.mark.django_db
def test_family_of_three_on_rotating_home_wifi_without_feeding_is_never_auto_banned():
    now = timezone.now()
    mom = _create_human_user("fam-mom", "alice_family@qq.com", days_ago=40, prestige_spent=15000)
    dad = _create_human_user("fam-dad", "bob_home@163.com", days_ago=35, prestige_spent=12000)
    kid = _create_human_user("fam-kid", "charlie_play@gmail.com", days_ago=25, prestige_spent=1000)

    # All 3 play simultaneously in the evening on 3 distinct devices; their 5-min active slices interleave
    # across 3 rotating home ISP IPs, with NO feeding or sequential emails.
    for ip, day_offset in [("198.51.100.151", 10), ("198.51.100.152", 5), ("198.51.100.153", 1)]:
        base = now - timedelta(days=day_offset)
        for window in range(3):
            slot = base + timedelta(minutes=window * 5)
            _record_synthetic_access(
                mom,
                ip=ip,
                device_raw="11" * 16,
                exact_raw="a1" * 16,
                stable_raw="s1" * 16,
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot,
            )
            _record_synthetic_access(
                dad,
                ip=ip,
                device_raw="22" * 16,
                exact_raw="a2" * 16,
                stable_raw="s2" * 16,
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot + timedelta(seconds=60),
            )
            _record_synthetic_access(
                kid,
                ip=ip,
                device_raw="33" * 16,
                exact_raw="a3" * 16,
                stable_raw="s3" * 16,
                is_mobile=True,
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot + timedelta(seconds=110),
            )

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0
    assert summary.mains_temp_banned == 0
    assert User.objects.filter(pk__in=[mom.pk, dad.pk, kid.pk], ban_status=User.BanStatus.NONE).count() == 3


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_exempt_user_does_not_consume_quota_slot_and_alt_overtaking_main_preserves_repeat_warning():
    now = timezone.now()
    t0 = now - timedelta(days=3)
    # Part 1: Exempt member registered older than normal alt does not steal a quota slot.
    exempt_u = _create_human_user("ex-exempt", "ex0@example.com", days_ago=40, prestige_spent=5000)
    User.objects.filter(pk=exempt_u.pk).update(anti_alt_exempt=True)
    u1 = _create_human_user("ex-u1", "ex1@example.com", days_ago=30, prestige_spent=20000)
    u2 = _create_human_user("ex-u2", "ex2@example.com", days_ago=20, prestige_spent=10000)
    u3 = _create_human_user("ex-u3", "ex3@example.com", days_ago=5, prestige_spent=500)

    for u in (exempt_u, u1, u2, u3):
        _record_synthetic_access(u, ip="198.51.100.161", device_raw="4" * 32, created_at=t0)

    first = run_anti_alt_monitor_scan(now=t0 + timedelta(minutes=5))
    assert first.alts_banned == 1
    assert first.first_offenses_enforced == 1
    exempt_u.refresh_from_db()
    u1.refresh_from_db()
    u2.refresh_from_db()
    u3.refresh_from_db()
    assert exempt_u.ban_status == User.BanStatus.NONE
    assert u1.ban_status == User.BanStatus.NONE
    assert u2.ban_status == User.BanStatus.NONE
    assert u3.ban_status == User.BanStatus.TEMPORARY

    # Part 2: u2 overtakes u1 in prestige, then player registers u4 -> repeat offense STILL triggers!
    Manor.objects.filter(user=u2).update(prestige_silver_spent=50000)
    t1 = now - timedelta(hours=6)
    u4 = _create_human_user("ex-u4", "ex4@example.com", days_ago=1, prestige_spent=100)
    User.objects.filter(pk=u4.pk).update(date_joined=t1 - timedelta(minutes=30))
    u4.refresh_from_db()
    for u in (exempt_u, u1, u2, u4):
        _record_synthetic_access(u, ip="198.51.100.161", device_raw="4" * 32, created_at=t1 - timedelta(minutes=5))

    repeat = run_anti_alt_monitor_scan(now=t1)
    assert repeat.repeat_offenses_enforced == 1
    assert repeat.alts_banned == 1
    assert repeat.mains_temp_banned == 1
    u2.refresh_from_db()
    u4.refresh_from_db()
    assert u4.ban_status == User.BanStatus.PERMANENT
    assert u2.ban_status == User.BanStatus.TEMPORARY


@pytest.mark.django_db
def test_client_telemetry_flood_with_random_hashes_is_throttled_and_fp_cache_is_device_isolated(client):
    cache.clear()
    user = _create_human_user("flood-u", "flood@example.com")
    assert client.login(username="flood-u", password="StrongPass123!") is True

    # Spamming randomized exact_hash values cannot bypass per-user FP_REPORT throttle.
    for idx in range(5):
        resp = client.post(
            reverse("accounts:client_telemetry_report"),
            data=json.dumps(
                {
                    "exact_hash": f"{idx:032x}",
                    "stable_hash": f"{idx + 100:032x}",
                    "is_mobile": False,
                }
            ),
            content_type="application/json",
            REMOTE_ADDR="198.51.100.171",
        )
        assert resp.status_code == 200
    assert UserAccessEvent.objects.filter(user=user, event_type=UserAccessEvent.EventType.FP_REPORT).count() == 1

    # Switching to a second device (different signed cookie, no JS FP) must NOT inherit the PC's cached stable_fp.
    client.cookies[get_device_cookie_name()] = sign_device_token("d" * 32)
    client.get(
        reverse("home"), REMOTE_ADDR="198.51.100.172", HTTP_USER_AGENT="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"
    )
    phone_signal = UserAccessSignal.objects.filter(user=user, ip_address="198.51.100.172").first()
    assert phone_signal is not None
    assert phone_signal.stable_fp_hash == ""
    assert phone_signal.exact_fp_hash == ""


@pytest.mark.django_db
def test_admin_direct_user_edit_ban_and_unban_syncs_sanctions(client):
    admin_user = User.objects.create_superuser("ban-editor", "baneditor@example.com", "AdminPass123!")
    target = _create_human_user("manual-ban-u", "mban@example.com")
    client.force_login(admin_user)

    from django.contrib import admin as django_admin
    from django.test import RequestFactory

    user_admin = django_admin.site._registry[User]
    rf = RequestFactory()
    req = rf.post("/")
    req.user = admin_user

    target.ban_status = User.BanStatus.PERMANENT
    target.ban_reason = "人工查实外挂"
    user_admin.save_model(req, target, form=None, change=True)
    assert AccountSanction.objects.filter(
        user=target,
        action_type=AccountSanction.ActionType.MANUAL_BAN,
        status=AccountSanction.Status.ACTIVE,
    ).exists()

    target.ban_status = User.BanStatus.NONE
    user_admin.save_model(req, target, form=None, change=True)
    assert AccountSanction.objects.filter(
        user=target,
        action_type=AccountSanction.ActionType.MANUAL_BAN,
        status=AccountSanction.Status.RESTORED,
        restored_by=admin_user,
    ).exists()


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_studio_farm_with_ten_incognito_accounts_on_one_pc_cannot_evade_shared_ip_or_common_fp_shields():
    """Opening >= 8 incognito accounts on ONE PC at ONE home IP must NOT poison its IP/FP as 'shared/common'."""
    now = timezone.now()
    studio_users = [
        _create_human_user(
            f"studio-{i}",
            f"studio_user_{i}@example.com",
            days_ago=15 - i * 0.5,
            prestige_spent=5_000_000 if i == 0 else 10_000,
        )
        for i in range(10)
    ]

    # All 10 studio accounts run on the exact same PC (exact_fp + stable_fp) at one home IP,
    # each opening fresh Chrome Incognito cookies sequentially.
    for idx, user in enumerate(studio_users):
        _record_synthetic_access(
            user,
            ip="198.51.100.181",
            device_raw=f"{idx:02x}" * 16,
            exact_raw="ab" * 16,
            stable_raw="cd" * 16,
            has_cookie=False,
            created_at=now - timedelta(minutes=60 - idx * 3),
        )

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.clusters_detected == 1
    assert summary.first_offenses_enforced == 1
    assert summary.alts_banned == 8
    assert summary.mains_temp_banned == 0

    for u in studio_users:
        u.refresh_from_db()
    # Keep primary (#0) and oldest compliant alt (#1); 48h temp-freeze #2..#9 on first offense!
    assert studio_users[0].ban_status == User.BanStatus.NONE
    assert studio_users[1].ban_status == User.BanStatus.NONE
    assert all(u.ban_status == User.BanStatus.TEMPORARY for u in studio_users[2:])


@pytest.mark.django_db
@override_settings(ANTI_ALT_AUTO_ENFORCE=True)
def test_restore_without_exempt_pardons_stale_evidence_until_new_post_restore_violation():
    """Restoring an alt with grant_exempt=False must NOT immediately re-ban it on pre-restore stale signals,
    but WILL catch it again if the player logs it back in on the same device after restoration."""
    now = timezone.now()
    t0 = now - timedelta(days=3)
    admin_user = User.objects.create_superuser("pardon-admin", "padmin@example.com", "AdminPass123!")
    u1 = _create_human_user("par-u1", "par1@example.com", days_ago=20, prestige_spent=5_000_000)
    u2 = _create_human_user("par-u2", "par2@example.com", days_ago=15, prestige_spent=1_000_000)
    u3 = _create_human_user("par-u3", "par3@example.com", days_ago=5, prestige_spent=50_000)

    for u in (u1, u2, u3):
        _record_synthetic_access(u, ip="198.51.100.191", device_raw="6" * 32, created_at=t0)

    first = run_anti_alt_monitor_scan(now=t0 + timedelta(minutes=5))
    assert first.alts_banned == 1
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.TEMPORARY

    # Admin restores u3 WITHOUT permanent whitelist exemption ("second chance").
    t_restore = t0 + timedelta(days=1)
    restore_user_account(u3, admin_user=admin_user, grant_exempt=False, now=t_restore)
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE
    assert u3.anti_alt_exempt is False

    # Immediate next scan MUST NOT re-ban u3 using stale pre-restore signals!
    rescan_clean = run_anti_alt_monitor_scan(now=t_restore + timedelta(minutes=30))
    assert rescan_clean.alts_banned == 0
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE

    # If the player abuses the second chance and logs u3 back in AFTER restore + grace window -> caught!
    t_reoffend = t_restore + timedelta(days=1, hours=2)
    for u in (u1, u2, u3):
        _record_synthetic_access(
            u, ip="198.51.100.191", device_raw="6" * 32, created_at=t_reoffend - timedelta(minutes=5)
        )
    rescan_caught = run_anti_alt_monitor_scan(now=t_reoffend)
    assert rescan_caught.repeat_offenses_enforced == 1
    assert rescan_caught.alts_banned == 1
    assert rescan_caught.mains_temp_banned == 1
    u1.refresh_from_db()
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.PERMANENT
    assert u1.ban_status == User.BanStatus.TEMPORARY


@pytest.mark.django_db
def test_prestige_asymmetry_converts_silver_spent_to_prestige_points_accurately():
    """prestige_silver_spent is measured in silver (1000 silver = 1 prestige point),
    so spending 5000 silver (= 5 prestige) must not trigger 'strong asymmetry'."""
    now = timezone.now()
    # 5000 silver = 5 prestige (tiny newbie, NOT 5000 prestige!)
    a = _create_human_user("pre-a", "prea@example.com", days_ago=20, prestige_spent=5000)
    b = _create_human_user("pre-b", "preb@example.com", days_ago=15, prestige_spent=0)
    c = _create_human_user("pre-c", "prec@example.com", days_ago=10, prestige_spent=0)

    # Share 2 rotating IPs on distinct devices without feeding/sequential emails -> must stay well below auto-ban.
    for ip, d in [("198.51.100.201", 6), ("198.51.100.202", 2)]:
        ts = now - timedelta(days=d)
        _record_synthetic_access(
            a, ip=ip, device_raw="a1" * 16, exact_raw="1a" * 16, stable_raw="s1" * 16, created_at=ts
        )
        _record_synthetic_access(
            b,
            ip=ip,
            device_raw="b2" * 16,
            exact_raw="2b" * 16,
            stable_raw="s2" * 16,
            created_at=ts + timedelta(hours=3),
        )
        _record_synthetic_access(
            c,
            ip=ip,
            device_raw="c3" * 16,
            exact_raw="3c" * 16,
            stable_raw="s3" * 16,
            created_at=ts + timedelta(hours=6),
        )

    clusters = detect_alt_clusters(now=now)
    assert all(not cl.auto_enforceable for cl in clusters)
