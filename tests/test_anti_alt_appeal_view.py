from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from accounts.anti_alt.appeals import issue_appeal_token
from accounts.anti_alt.sanctions import apply_account_ban
from accounts.models import AccountBanAppeal, AccountSanction, AltDetectionCluster

User = get_user_model()


def _create_banned_user(username: str, email: str, *, duration_days: int | None = 3):
    user = User.objects.create_user(
        username=username,
        email=email,
        password="StrongPass123!",
        is_active=True,
        email_verified=True,
    )
    cluster = AltDetectionCluster.objects.create(
        cluster_key=f"cluster-{username}",
        evidence_level=AltDetectionCluster.EvidenceLevel.L1_HARD,
        confidence_score=95,
        member_user_ids=[user.pk],
        evidence_summary={"rule_version": "v2.0-phase2"},
    )
    sanction = apply_account_ban(
        user,
        action_type=(AccountSanction.ActionType.MAIN_TEMP_BAN if duration_days else AccountSanction.ActionType.ALT_BAN),
        reason="测试关联小号违规",
        cluster=cluster,
        evidence_snapshot={"rule_version": "v2.0-phase2"},
        duration_days=duration_days,
        is_auto=True,
    )
    user.refresh_from_db()
    assert sanction is not None
    return user, sanction


def _solve_prompt(html: str) -> int:
    match = re.search(r"请计算\s*(\d+)\s*([+\-])\s*(\d+)\s*=\s*[?？]", html)
    assert match is not None
    left, op, right = int(match.group(1)), match.group(2), int(match.group(3))
    return left + right if op == "+" else left - right


@pytest.mark.django_db
def test_login_and_middleware_expose_sanction_id_and_appeal_link(client):
    cache.clear()
    user, sanction = _create_banned_user("appeal-login-u1", "appeallogin1@example.com", duration_days=3)

    login_resp = client.post(
        reverse("accounts:login"),
        {"username": user.username, "password": "StrongPass123!"},
        REMOTE_ADDR="198.51.100.10",
    )
    assert login_resp.status_code == 200
    body = login_resp.content.decode("utf-8")
    assert f"处罚单号 #{sanction.pk}" in body
    assert "/accounts/appeal/?token=" in body

    # Simulate an already logged-in session hitting a JSON API endpoint while banned.
    client.force_login(user)
    api_resp = client.get(
        reverse("home"),
        HTTP_ACCEPT="application/json",
        REMOTE_ADDR="198.51.100.10",
    )
    assert api_resp.status_code == 403
    payload = api_resp.json()
    assert payload["sanction_id"] == sanction.pk
    assert payload["appeal_url"].startswith("/accounts/appeal/?token=")


@pytest.mark.django_db
def test_appeal_view_anonymous_get_post_idempotency_and_invalid_token(client):
    cache.clear()
    user, sanction = _create_banned_user("appeal-flow-u1", "appealflow1@example.com", duration_days=None)
    token = issue_appeal_token(user.pk, sanction_id=sanction.pk)
    appeal_url = reverse("accounts:appeal")

    invalid_resp = client.get(f"{appeal_url}?token=bad-token")
    assert invalid_resp.status_code == 400
    assert "无效或已过期" in invalid_resp.content.decode("utf-8")

    get_resp = client.get(f"{appeal_url}?token={token}")
    assert get_resp.status_code == 200
    get_html = get_resp.content.decode("utf-8")
    assert f"#{sanction.pk}" in get_html
    assert "v2.0-phase2" not in get_html
    assert "永久（申诉通过可解除）" in get_html
    assert "家人/室友共享 Wi-Fi" in get_html

    post_resp = client.post(
        appeal_url,
        {
            "token": token,
            "reason_category": AccountBanAppeal.ReasonCategory.FAMILY_WIFI,
            "player_note": "和家人共用客厅 WiFi",
        },
        REMOTE_ADDR="198.51.100.20",
    )
    assert post_resp.status_code == 200
    assert AccountBanAppeal.objects.filter(user=user, status=AccountBanAppeal.Status.PENDING).count() == 1
    assert "申诉已提交" in post_resp.content.decode("utf-8")

    dup_resp = client.post(
        appeal_url,
        {
            "token": token,
            "reason_category": AccountBanAppeal.ReasonCategory.OTHER,
            "player_note": "重复提交",
        },
        REMOTE_ADDR="198.51.100.20",
    )
    assert dup_resp.status_code == 200
    assert AccountBanAppeal.objects.filter(user=user, status=AccountBanAppeal.Status.PENDING).count() == 1
    assert "已有待处理的申诉" in dup_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_appeal_view_rate_limits_post_by_ip(client):
    cache.clear()
    user, sanction = _create_banned_user("appeal-rl-u1", "appealrl1@example.com", duration_days=3)
    token = issue_appeal_token(user.pk, sanction_id=sanction.pk)
    cache.set("anti_alt:appeal_ip:198.51.100.55", 10, timeout=3600)

    resp = client.post(
        reverse("accounts:appeal"),
        {
            "token": token,
            "reason_category": AccountBanAppeal.ReasonCategory.OTHER,
            "player_note": "触发限流",
        },
        REMOTE_ADDR="198.51.100.55",
    )
    assert resp.status_code == 429
    assert "过于频繁" in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_middleware_allows_appeal_path_for_banned_authenticated_session(client):
    cache.clear()
    user, sanction = _create_banned_user("appeal-mw-u1", "appealmw1@example.com", duration_days=3)
    token = issue_appeal_token(user.pk, sanction_id=sanction.pk)
    client.force_login(user)

    resp = client.get(f"{reverse('accounts:appeal')}?token={token}", REMOTE_ADDR="198.51.100.66")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert f"#{sanction.pk}" in body
    assert 'data-authenticated="0"' in body
    assert "anti-alt-telemetry.js" not in body
    assert "chat-widget" not in body

    # Non-JSON HTML request to a regular page logs out and redirects with clickable appeal link.
    redirect_resp = client.get(reverse("home"), REMOTE_ADDR="198.51.100.66", follow=True)
    assert redirect_resp.status_code == 200
    redirect_body = redirect_resp.content.decode("utf-8")
    assert f"处罚单号 #{sanction.pk}" in redirect_body
    assert "/accounts/appeal/?token=" in redirect_body


@pytest.mark.django_db
@override_settings(ANTI_ALT_RISK_CHALLENGE_ENABLED=False)
def test_register_view_omits_risk_challenge_when_flag_disabled(client):
    cache.clear()
    resp = client.get(reverse("accounts:register"), REMOTE_ADDR="198.51.100.77")
    assert resp.status_code == 200
    assert "_risk_challenge_id" not in resp.content.decode("utf-8")


@pytest.mark.django_db
@override_settings(ANTI_ALT_RISK_CHALLENGE_ENABLED=True, REGISTRATION_RATE_LIMIT_ENABLED=False)
def test_register_view_enforces_risk_challenge_when_enabled_and_cookieless(client):
    cache.clear()
    get_resp = client.get(reverse("accounts:register"), REMOTE_ADDR="198.51.100.88")
    assert get_resp.status_code == 200
    html = get_resp.content.decode("utf-8")
    assert "_risk_challenge_id" in html

    id_match = re.search(r'name="_risk_challenge_id"\s+value="([^"]+)"', html)
    assert id_match is not None
    challenge_id = id_match.group(1)
    answer = _solve_prompt(html)

    with patch("accounts.views._resolve_email_quota_state", return_value=(False, "")):
        bad_resp = client.post(
            reverse("accounts:register"),
            {
                "username": "chal-u1",
                "email": "chal1@example.com",
                "manor_name": "挑战校验庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
                "_risk_challenge_id": challenge_id,
                "_risk_challenge_answer": str(answer + 1),
            },
            REMOTE_ADDR="198.51.100.88",
        )
    assert bad_resp.status_code == 200
    assert User.objects.filter(username="chal-u1").exists() is False
    assert "安全验证" in bad_resp.content.decode("utf-8")

    # Fetch fresh challenge from bad_resp (keeping wg_did cookie + session) and verify dropping sessionid cannot bypass.
    bad_html = bad_resp.content.decode("utf-8")
    fresh_id = re.search(r'name="_risk_challenge_id"\s+value="([^"]+)"', bad_html).group(1)
    fresh_answer = _solve_prompt(bad_html)
    session_cookie_name = "sessionid"
    client.cookies.pop(session_cookie_name, None)
    with patch("accounts.views._resolve_email_quota_state", return_value=(False, "")):
        omitted_resp = client.post(
            reverse("accounts:register"),
            {
                "username": "chal-u-bypass",
                "email": "chalbypass@example.com",
                "manor_name": "绕过尝试庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
            },
            REMOTE_ADDR="198.51.100.88",
        )
    assert omitted_resp.status_code == 200
    assert User.objects.filter(username="chal-u-bypass").exists() is False
    assert "安全验证" in omitted_resp.content.decode("utf-8")

    with (
        patch("accounts.views._resolve_email_quota_state", return_value=(False, "")),
        patch("accounts.views.reserve_email_send_slot") as mock_reserve,
        patch("accounts.views.create_email_verification_delivery") as mock_delivery,
        patch("accounts.views.schedule_email_verification_delivery_after_commit"),
    ):
        mock_reserve.return_value.provider = "resend"
        mock_delivery.return_value.id = 1
        ok_resp = client.post(
            reverse("accounts:register"),
            {
                "username": "chal-u2",
                "email": "chal2@example.com",
                "manor_name": "挑战通过庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
                "_risk_challenge_id": fresh_id,
                "_risk_challenge_answer": str(fresh_answer),
            },
            REMOTE_ADDR="198.51.100.88",
        )
    assert ok_resp.status_code == 200
    assert User.objects.filter(username="chal-u2").exists() is True


@pytest.mark.django_db
def test_appeal_view_stale_sanction_token_falls_back_to_active_ban_and_sets_referrer_policy(client):
    from accounts.anti_alt.sanctions import restore_user_account

    cache.clear()
    user, old_sanction = _create_banned_user("appeal-stale-u1", "appealstale1@example.com", duration_days=None)
    old_token = issue_appeal_token(user.pk, sanction_id=old_sanction.pk)
    # Properly restore old ban without global exempt, then apply a new ban under cluster B.
    restore_user_account(user, grant_exempt=False, clear_warnings=True)
    user.refresh_from_db()
    new_cluster = AltDetectionCluster.objects.create(
        cluster_key="cluster-b-stale",
        evidence_level=AltDetectionCluster.EvidenceLevel.L1_HARD,
        confidence_score=95,
        member_user_ids=[user.pk],
        evidence_summary={"rule_version": "v3.0-dual-axis"},
    )
    new_sanction = apply_account_ban(
        user,
        action_type=AccountSanction.ActionType.ALT_BAN,
        reason="新团伙 B 违规",
        cluster=new_cluster,
        evidence_snapshot={"rule_version": "v3.0-dual-axis"},
        duration_days=None,
        is_auto=True,
    )
    assert new_sanction is not None

    get_resp = client.get(f"{reverse('accounts:appeal')}?token={old_token}", REMOTE_ADDR="198.51.100.90")
    assert get_resp.status_code == 200
    assert get_resp["Referrer-Policy"] == "same-origin"
    html = get_resp.content.decode("utf-8")
    assert f"#{new_sanction.pk}" in html
    assert f"#{old_sanction.pk}" not in html
    assert "v3.0-dual-axis" not in html

    post_resp = client.post(
        reverse("accounts:appeal"),
        {
            "token": old_token,
            "reason_category": AccountBanAppeal.ReasonCategory.OTHER,
            "player_note": "使用旧链接申诉新封禁",
        },
        REMOTE_ADDR="198.51.100.90",
    )
    assert post_resp.status_code == 200
    assert post_resp["Referrer-Policy"] == "same-origin"
    appeal = AccountBanAppeal.objects.get(user=user)
    assert appeal.sanction_id == new_sanction.pk
    assert appeal.cluster_key == "cluster-b-stale"


@pytest.mark.django_db
def test_appeal_view_forged_token_does_not_burn_ip_rate_limit(client):
    cache.clear()
    ip = "198.51.100.91"
    user, sanction = _create_banned_user("appeal-nat-u1", "appealnat1@example.com", duration_days=3)
    valid_token = issue_appeal_token(user.pk, sanction_id=sanction.pk)
    appeal_url = reverse("accounts:appeal")

    for _ in range(12):
        forged_resp = client.post(
            appeal_url,
            {"token": "forged-bad-token", "reason_category": AccountBanAppeal.ReasonCategory.OTHER},
            REMOTE_ADDR=ip,
        )
        assert forged_resp.status_code == 400
        assert forged_resp["Referrer-Policy"] == "same-origin"

    real_resp = client.post(
        appeal_url,
        {
            "token": valid_token,
            "reason_category": AccountBanAppeal.ReasonCategory.FAMILY_WIFI,
            "player_note": "同 NAT 正常申诉",
        },
        REMOTE_ADDR=ip,
    )
    assert real_resp.status_code == 200
    assert AccountBanAppeal.objects.filter(user=user, status=AccountBanAppeal.Status.PENDING).count() == 1


@pytest.mark.django_db
@override_settings(ANTI_ALT_RISK_CHALLENGE_ENABLED=True, REGISTRATION_RATE_LIMIT_ENABLED=False)
def test_register_view_challenge_unavailable_and_fresh_home_cookie_cannot_bypass(client):
    from accounts.anti_alt.challenge import ChallengeUnavailableError

    cache.clear()
    # 1. Pre-acquire a valid wg_did from "/" (no UserAccessSignal row), then POST register without challenge.
    home_resp = client.get(reverse("home"), REMOTE_ADDR="198.51.100.95")
    assert home_resp.status_code in {200, 302}
    with patch("accounts.views._resolve_email_quota_state", return_value=(False, "")):
        bypass_resp = client.post(
            reverse("accounts:register"),
            {
                "username": "home-cookie-bypass",
                "email": "homebypass@example.com",
                "manor_name": "预领绕过庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
            },
            REMOTE_ADDR="198.51.100.95",
        )
    assert bypass_resp.status_code == 200
    assert User.objects.filter(username="home-cookie-bypass").exists() is False
    assert "_risk_challenge_id" in bypass_resp.content.decode("utf-8")

    # 2. When challenge backend is unavailable, GET & POST return 503 with clear unavailable notice.
    with (
        patch("accounts.views._resolve_email_quota_state", return_value=(False, "")),
        patch("accounts.views.issue_risk_challenge", side_effect=ChallengeUnavailableError("redis down")),
    ):
        get_down = client.get(reverse("accounts:register"), REMOTE_ADDR="198.51.100.96")
        assert get_down.status_code == 503
        assert "安全验证服务暂时不可用" in get_down.content.decode("utf-8")
        assert "_risk_challenge_id" not in get_down.content.decode("utf-8")
        assert "disabled" in get_down.content.decode("utf-8")

        post_down = client.post(
            reverse("accounts:register"),
            {
                "username": "chal-down-u1",
                "email": "chaldown@example.com",
                "manor_name": "故障提示庄园",
                "region": "overseas",
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
            },
            REMOTE_ADDR="198.51.100.96",
        )
        assert post_down.status_code == 503
        post_html = post_down.content.decode("utf-8")
        assert post_html.count("安全验证服务暂时不可用，请稍后再试。") == 1
        assert "disabled" in post_html
        assert User.objects.filter(username="chal-down-u1").exists() is False


@pytest.mark.django_db
@override_settings(ANTI_ALT_APPEAL_IP_LIMIT=1)
def test_appeal_view_unbanned_copy_dynamic_limit_and_cache_fail_closed(client):
    from accounts.anti_alt.sanctions import restore_user_account

    cache.clear()
    user, sanction = _create_banned_user("appeal-edge-u1", "appealedge1@example.com", duration_days=3)
    token = issue_appeal_token(user.pk, sanction_id=sanction.pk)
    appeal_url = reverse("accounts:appeal")

    # Rate limit reads ANTI_ALT_APPEAL_IP_LIMIT dynamically; 2nd POST returns 429.
    first_post = client.post(
        appeal_url,
        {"token": token, "reason_category": AccountBanAppeal.ReasonCategory.OTHER, "player_note": "第一次"},
        REMOTE_ADDR="198.51.100.97",
    )
    assert first_post.status_code == 200
    second_post = client.post(
        appeal_url,
        {"token": token, "reason_category": AccountBanAppeal.ReasonCategory.OTHER, "player_note": "第二次"},
        REMOTE_ADDR="198.51.100.97",
    )
    assert second_post.status_code == 429

    # Cache outage on POST fails closed with 503.
    with patch("accounts.views.cache.add", side_effect=OSError("redis down")):
        down_post = client.post(
            appeal_url,
            {"token": token, "reason_category": AccountBanAppeal.ReasonCategory.OTHER},
            REMOTE_ADDR="198.51.100.98",
        )
    assert down_post.status_code == 503
    assert "暂时不可用" in down_post.content.decode("utf-8")

    # Unbanned token does not show stale permanent-ban copy.
    restore_user_account(user, grant_exempt=False, clear_warnings=True)
    unbanned_get = client.get(f"{appeal_url}?token={token}")
    assert unbanned_get.status_code == 200
    unbanned_html = unbanned_get.content.decode("utf-8")
    assert "当前未处于封禁状态" in unbanned_html
    assert "永久（申诉通过可解除）" not in unbanned_html
    assert "违反游戏多账号管理规则" not in unbanned_html


@pytest.mark.django_db
def test_client_telemetry_rejects_deeply_nested_json_with_400(client):
    cache.clear()
    user = User.objects.create_user(
        username="tele-nest-u1",
        email="telenest1@example.com",
        password="StrongPass123!",
        is_active=True,
        email_verified=True,
    )
    client.force_login(user)
    nested_payload = "[" * 2000 + "]" * 2000  # 4000 bytes <= MAX_BODY_BYTES (4096)
    resp = client.post(
        reverse("accounts:client_telemetry_report"),
        data=nested_payload,
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_json"
