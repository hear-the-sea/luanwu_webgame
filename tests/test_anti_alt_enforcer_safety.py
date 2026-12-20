from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from importlib import import_module
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.utils import timezone

from accounts import utils as account_utils
from accounts.admin import AltDetectionClusterAdmin, UserAdmin, UserAdminChangeForm
from accounts.anti_alt.detector import DetectedClusterCandidate, PairEvidence
from accounts.anti_alt.enforcer import (
    ANTI_ALT_SCAN_LOCK_KEY,
    TIER_2_SOFT_ISOLATE,
    AntiAltScanSummary,
    _evaluate_circuit_breaker,
    _is_covered_by_restored_exempt_cluster,
    enforce_cluster_candidate,
    run_anti_alt_monitor_scan,
)
from accounts.anti_alt.restrictions import has_active_soft_restriction
from accounts.anti_alt.sanctions import apply_account_ban, expire_all_due_temporary_bans, format_ban_message
from accounts.models import (
    AccountSanction,
    AltDetectionCluster,
    AntiAltExemptGroup,
    AntiAltExemptGroupMember,
    UserActiveSession,
)
from accounts.password_reset import is_user_eligible_for_password_reset
from gameplay.models import BotProfile, JailPrisoner, Manor, Message
from gameplay.services.jail_return import cleanup_expired_pending_return_prisoners
from gameplay.services.manor.core import ensure_manor
from guests.models import GuestTemplate
from websocket.consumers.online_stats import OnlineStatsConsumer
from websocket.consumers.session_guard import WebSocketSessionValidationResult

User = get_user_model()


def _make_user(
    username: str,
    *,
    days_ago: float = 10.0,
    prestige_spent: int = 0,
    prestige: int = 0,
    silver: int = 0,
    grain: int = 0,
    is_staff: bool = False,
    is_superuser: bool = False,
    is_active: bool = True,
    anti_alt_exempt: bool = False,
    ban_status: str = "none",
    banned_until=None,
):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="StrongPassword123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
        email_verified=True,
        anti_alt_exempt=anti_alt_exempt,
        ban_status=ban_status,
        banned_until=banned_until,
    )
    User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - timedelta(days=days_ago))
    user.refresh_from_db()
    manor = ensure_manor(user)
    if any((prestige_spent, prestige, silver, grain)):
        Manor.objects.filter(pk=manor.pk).update(
            prestige_silver_spent=prestige_spent,
            prestige=prestige,
            silver=silver,
            grain=grain,
        )
    return user


def _make_candidate(
    users,
    *,
    key: str = "cluster-test",
    score: int = 95,
    auto: bool = True,
    recommended_tier: str | None = None,
) -> DetectedClusterCandidate:
    member_ids = sorted(int(u.pk) for u in users)
    pair = PairEvidence(
        user_a=member_ids[0],
        user_b=member_ids[1],
        score=score,
        is_l1_hard=True,
        reasons=("S1_DEVICE",),
        metrics={},
    )
    resolved_tier = recommended_tier if recommended_tier is not None else ("TIER_4_BAN" if auto else "TIER_0_WATCH")
    return DetectedClusterCandidate(
        cluster_key=key,
        member_user_ids=member_ids,
        confidence_score=score,
        evidence_level=AltDetectionCluster.EvidenceLevel.L1_HARD,
        auto_enforceable=auto,
        pair_evidences=[pair],
        evidence_summary={"members": [{"user_id": u.pk, "username": u.username} for u in users]},
        recommended_tier=resolved_tier,
    )


def _attach_request_middleware(request, user):
    SessionMiddleware(lambda req: None).process_request(request)
    request.session.save()
    request.user = user
    request._messages = FallbackStorage(request)
    return request


# ============ 1. 默认配置安全 ============


def test_default_anti_alt_settings_are_safe():
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env.pop("DJANGO_ANTI_ALT_AUTO_ENFORCE", None)
    env["DJANGO_ANTI_ALT_ACTIVE_WINDOW_DAYS"] = "45"
    env["DJANGO_ANTI_ALT_EVENT_RETENTION_DAYS"] = "10"
    code = (
        "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.testing'); "
        "import django; django.setup(); from django.conf import settings; import json; "
        "print(json.dumps({"
        "'auto_enforce': settings.ANTI_ALT_AUTO_ENFORCE, "
        "'retention': settings.ANTI_ALT_EVENT_RETENTION_DAYS, "
        "'active_window': settings.ANTI_ALT_ACTIVE_WINDOW_DAYS, "
        "'max_clusters': settings.ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN, "
        "'max_bans': settings.ANTI_ALT_MAX_BANS_PER_SCAN, "
        "'max_ratio': settings.ANTI_ALT_MAX_ENFORCED_USER_RATIO, "
        "'edge_min': settings.ANTI_ALT_CLUSTER_EDGE_MIN_SCORE, "
        "'shared_dev': settings.ANTI_ALT_SHARED_IP_MAX_DISTINCT_DEVICES, "
        "'shared_usr': settings.ANTI_ALT_SHARED_IP_MAX_DISTINCT_USERS, "
        "'common_fp': settings.ANTI_ALT_COMMON_FINGERPRINT_MAX_USERS"
        "}))"
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["auto_enforce"] is False
    assert data["retention"] >= data["active_window"] == 45
    assert data["max_clusters"] >= 1
    assert data["max_bans"] >= 1
    assert 0.0 < data["max_ratio"] <= 1.0
    assert data["edge_min"] == 70
    assert data["shared_dev"] == 6
    assert data["shared_usr"] == 8
    assert data["common_fp"] == 8


# ============ 2. 熔断器与 dry_run 明细 ============


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_MAX_BANS_PER_SCAN=1,
    ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN=10,
)
def test_circuit_breaker_trips_on_max_bans_and_falls_back_to_watch(caplog):
    c1 = [_make_user(f"cb_a_{i}", days_ago=20 - i) for i in range(3)]
    c2 = [_make_user(f"cb_b_{i}", days_ago=20 - i) for i in range(3)]
    candidates = [_make_candidate(c1, key="cb-1"), _make_candidate(c2, key="cb-2")]

    with (
        patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=candidates),
        caplog.at_level(logging.ERROR),
    ):
        summary = run_anti_alt_monitor_scan(now=timezone.now())

    assert summary.circuit_breaker_tripped is True
    assert "planned_bans=2" in summary.circuit_breaker_reason
    assert summary.alts_banned == 0
    assert summary.watch_clusters == 2
    assert User.objects.filter(ban_status=User.BanStatus.PERMANENT).count() == 0
    assert AltDetectionCluster.objects.filter(status=AltDetectionCluster.Status.DETECTED).count() == 2


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_MAX_ENFORCED_USER_RATIO=0.05,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=10,
    ANTI_ALT_MAX_BANS_PER_SCAN=100,
    ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN=100,
)
def test_circuit_breaker_trips_on_ratio_threshold():
    users = [_make_user(f"ratio_{i}", days_ago=20 - i) for i in range(3)]
    candidate = _make_candidate(users, key="ratio-1")

    with (
        patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[candidate]),
        patch("accounts.anti_alt.enforcer._count_active_human_population", return_value=10),
    ):
        summary = run_anti_alt_monitor_scan(now=timezone.now())

    assert summary.circuit_breaker_tripped is True
    assert "ratio_limit=5.00%" in summary.circuit_breaker_reason
    assert summary.alts_banned == 0


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
)
def test_dry_run_outputs_detailed_previews_without_writing():
    users = [_make_user(f"dry_{i}", days_ago=30 - i * 5, prestige_spent=100 if i == 2 else 0) for i in range(3)]
    candidate = _make_candidate(users, key="dry-1")

    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[candidate]):
        summary = run_anti_alt_monitor_scan(dry_run=True, now=timezone.now())

    assert summary.dry_run is True
    assert summary.alts_banned == 1
    assert len(summary.dry_run_previews) == 1
    preview = summary.dry_run_previews[0]
    assert preview["cluster_key"] == "dry-1"
    assert preview["primary_user_id"] == users[2].pk
    assert preview["excess_alt_user_ids"] == [users[1].pk]
    assert preview["planned_action"] == "first_ban_alts_and_warn_main"
    assert AltDetectionCluster.objects.count() == 0
    assert AccountSanction.objects.count() == 0


# ============ 3. Fail-closed / 锁内复检 / 保留历史 ============


@pytest.mark.django_db
@override_settings(ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2)
def test_investment_stats_failure_is_fail_closed():
    u_old = _make_user("inv_old", days_ago=100, prestige_spent=0)
    u_mid = _make_user("inv_mid", days_ago=50, prestige_spent=0)
    u_main = _make_user("inv_main", days_ago=5, prestige_spent=999999)
    candidate = _make_candidate([u_old, u_mid, u_main], key="inv-fail")
    summary = AntiAltScanSummary()

    with patch("gameplay.models.Manor.objects.filter", side_effect=RuntimeError("db down")):
        result = enforce_cluster_candidate(
            candidate,
            summary=summary,
            auto_enforce=True,
            dry_run=False,
            now=timezone.now(),
        )

    assert result is None
    assert summary.investment_stats_failures == 1
    assert summary.alts_banned == 0
    u_main.refresh_from_db()
    assert u_main.ban_status == User.BanStatus.NONE


@pytest.mark.django_db
def test_apply_account_ban_guards_and_no_downgrade():
    now = timezone.now()
    staff = _make_user("guard_staff", is_staff=True)
    exempt = _make_user("guard_exempt", anti_alt_exempt=True)
    inactive = _make_user("guard_inactive", is_active=False)
    temp_banned = _make_user(
        "guard_temp",
        ban_status=User.BanStatus.TEMPORARY,
        banned_until=now + timedelta(days=7),
    )
    perm_banned = _make_user("guard_perm", ban_status=User.BanStatus.PERMANENT)
    bot_user = _make_user("guard_bot")
    BotProfile.objects.create(
        manor=bot_user.manor,
        prestige_band="starter",
        growth_seed=100,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    for target in (staff, exempt, inactive, temp_banned, perm_banned, bot_user):
        assert (
            apply_account_ban(
                target,
                action_type=AccountSanction.ActionType.ALT_BAN,
                reason="auto test",
                duration_days=None,
                is_auto=True,
                now=now,
            )
            is None
        )

    # Even manual apply_account_ban refuses to downgrade PERMANENT to TEMPORARY.
    assert (
        apply_account_ban(
            perm_banned,
            action_type=AccountSanction.ActionType.MANUAL_BAN,
            reason="downgrade attempt",
            duration_days=3,
            is_auto=False,
            now=now,
        )
        is None
    )
    perm_banned.refresh_from_db()
    assert perm_banned.ban_status == User.BanStatus.PERMANENT


@pytest.mark.django_db
@override_settings(ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2)
def test_restored_exempt_cluster_no_200_limit_and_watch_upgrade_preserves_row():
    old_members = [_make_user(f"ex_old_{i}") for i in range(3)]
    oldest = AltDetectionCluster.objects.create(
        cluster_key="exempt-oldest",
        status=AltDetectionCluster.Status.RESTORED_EXEMPT,
        member_user_ids=[u.pk for u in old_members],
    )
    AltDetectionCluster.objects.bulk_create(
        [
            AltDetectionCluster(
                cluster_key=f"exempt-pad-{i}",
                status=AltDetectionCluster.Status.RESTORED_EXEMPT,
                member_user_ids=[900000 + i, 910000 + i],
            )
            for i in range(205)
        ]
    )
    assert oldest.pk is not None
    assert _is_covered_by_restored_exempt_cluster({u.pk for u in old_members}) is True

    # Upgrading an existing DETECTED watch cluster preserves PK and stores watch_history.
    users = [_make_user(f"upg_{i}", days_ago=20 - i) for i in range(3)]
    candidate = _make_candidate(users, key="upgrade-keep-pk")
    watch = AltDetectionCluster.objects.create(
        cluster_key="upgrade-keep-pk",
        status=AltDetectionCluster.Status.DETECTED,
        evidence_level=AltDetectionCluster.EvidenceLevel.L3_WATCH,
        confidence_score=75,
        member_user_ids=[u.pk for u in users],
        evidence_summary={"initial": True},
    )
    summary = AntiAltScanSummary()
    enforced = enforce_cluster_candidate(
        candidate,
        summary=summary,
        auto_enforce=True,
        dry_run=False,
        now=timezone.now(),
    )
    assert enforced is not None
    assert enforced.pk == watch.pk
    assert enforced.status == AltDetectionCluster.Status.WARNED_FIRST_OFFENSE
    assert len(enforced.evidence_summary["watch_history"]) == 1


# ============ 4. CLI 锁 / 动态文案 / 过期批量一致性 ============


@pytest.mark.django_db
def test_run_anti_alt_scan_cli_respects_redis_lock():
    cache.set(ANTI_ALT_SCAN_LOCK_KEY, "other-worker", timeout=60)
    try:
        out = StringIO()
        call_command("run_anti_alt_scan", stdout=out)
        payload = json.loads(out.getvalue())
        assert payload == {"skipped_locked": True}
    finally:
        cache.delete(ANTI_ALT_SCAN_LOCK_KEY)


@override_settings(ANTI_ALT_MAX_ALLOWED_ACCOUNTS=5)
def test_format_ban_message_uses_dynamic_max_allowed():
    user = User(username="dyn_msg", ban_status=User.BanStatus.PERMANENT, ban_reason="")
    assert "5 个账号" in format_ban_message(user)


@pytest.mark.django_db
def test_expire_all_due_temporary_bans_handles_multiple_batches_and_exact_ids():
    now = timezone.now()
    users = [
        _make_user(
            f"exp_{i}",
            ban_status=User.BanStatus.TEMPORARY,
            banned_until=now - timedelta(minutes=5),
        )
        for i in range(5)
    ]
    for u in users:
        AccountSanction.objects.create(
            user=u,
            action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
            status=AccountSanction.Status.ACTIVE,
            reason="temp",
            starts_at=now - timedelta(days=3),
            expires_at=now - timedelta(minutes=5),
            is_auto=True,
        )

    cleared = expire_all_due_temporary_bans(now=now, batch_size=2, max_batches=10)
    assert cleared == 5
    assert AccountSanction.objects.filter(status=AccountSanction.Status.EXPIRED).count() == 5


# ============ 5. 密码重置 / 监牢归还邮件 / WS 心跳 / 会话清理 ============


@pytest.mark.django_db
def test_password_reset_blocks_active_ban_and_allows_expired_temp_ban():
    now = timezone.now()
    perm = _make_user("pr_perm", ban_status=User.BanStatus.PERMANENT)
    active_temp = _make_user(
        "pr_temp_active",
        ban_status=User.BanStatus.TEMPORARY,
        banned_until=now + timedelta(days=1),
    )
    expired_temp = _make_user(
        "pr_temp_expired",
        ban_status=User.BanStatus.TEMPORARY,
        banned_until=now - timedelta(minutes=1),
    )
    assert is_user_eligible_for_password_reset(perm) is False
    assert is_user_eligible_for_password_reset(active_temp) is False
    assert is_user_eligible_for_password_reset(expired_temp) is True


@pytest.mark.django_db
def test_cleanup_expired_pending_return_prisoners_skips_banned_owner():
    now = timezone.now()
    tpl = GuestTemplate.objects.create(
        key="tpl_ban_guard_test",
        name="守卫门客",
        rarity="common",
        archetype="warrior",
        base_hp=100,
        base_attack=10,
        base_intellect=10,
        base_defense=10,
        base_agility=10,
        base_luck=10,
    )
    banned_owner = _make_user(
        "jail_banned_owner",
        ban_status=User.BanStatus.TEMPORARY,
        banned_until=now + timedelta(days=3),
    )
    normal_owner = _make_user("jail_normal_owner")

    msg_banned = Message.objects.create(manor=banned_owner.manor, kind=Message.Kind.SYSTEM, title="t1", body="b1")
    msg_normal = Message.objects.create(manor=normal_owner.manor, kind=Message.Kind.SYSTEM, title="t2", body="b2")

    p_banned = JailPrisoner.objects.create(
        captor=banned_owner.manor,
        original_manor=banned_owner.manor,
        guest_template=tpl,
        original_guest_name="门客甲",
        original_level=1,
        loyalty=60,
        captured_loyalty=60,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=now - timedelta(hours=1),
        return_message=msg_banned,
    )
    p_normal = JailPrisoner.objects.create(
        captor=normal_owner.manor,
        original_manor=normal_owner.manor,
        guest_template=tpl,
        original_guest_name="门客乙",
        original_level=1,
        loyalty=60,
        captured_loyalty=60,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=now - timedelta(hours=1),
        return_message=msg_normal,
    )

    released = cleanup_expired_pending_return_prisoners(as_of=now, batch_size=1)
    assert released == 1
    p_banned.refresh_from_db()
    p_normal.refresh_from_db()
    assert p_banned.status == JailPrisoner.Status.PENDING_RETURN
    assert p_normal.status == JailPrisoner.Status.RELEASED


@pytest.mark.django_db
def test_invalidate_user_sessions_sweeps_residual_sessions(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.db"
    user = _make_user("sweep_sess")
    engine = import_module(settings.SESSION_ENGINE)

    # Case 1: Active session known -> skip full-table scan by default.
    s1 = engine.SessionStore()
    s1["_auth_user_id"] = str(user.pk)
    s1.save()
    s2 = engine.SessionStore()
    s2["_auth_user_id"] = str(user.pk)
    s2.save()
    UserActiveSession.objects.create(user=user, session_key=s1.session_key)

    with patch("accounts.utils._collect_user_session_keys", wraps=account_utils._collect_user_session_keys) as spy:
        assert account_utils.invalidate_user_sessions(user.pk) is True
        assert spy.call_count == 0
    assert Session.objects.filter(session_key=s1.session_key).exists() is False
    assert Session.objects.filter(session_key=s2.session_key).exists() is True

    # Case 2: Both cache and UserActiveSession missing -> fallback scan runs outside atomic lock and removes s2.
    assert account_utils.invalidate_user_sessions(user.pk) is True
    assert Session.objects.filter(session_key=s2.session_key).exists() is False

    # Case 3: Explicit deep_scan=True sweeps orphan even when UserActiveSession hits.
    s3 = engine.SessionStore()
    s3["_auth_user_id"] = str(user.pk)
    s3.save()
    s4 = engine.SessionStore()
    s4["_auth_user_id"] = str(user.pk)
    s4.save()
    UserActiveSession.objects.create(user=user, session_key=s3.session_key)
    assert account_utils.invalidate_user_sessions(user.pk, deep_scan=True) is True
    assert Session.objects.filter(session_key__in=[s3.session_key, s4.session_key]).exists() is False


@pytest.mark.django_db
def test_cleanup_expired_pending_return_prisoners_releases_permanent_ban_after_appeal_window():
    now = timezone.now()
    tpl = GuestTemplate.objects.create(
        key="tpl_perm_ban_appeal_test",
        name="申诉门客",
        rarity="common",
        archetype="warrior",
        base_hp=100,
        base_attack=10,
        base_intellect=10,
        base_defense=10,
        base_agility=10,
        base_luck=10,
    )
    recent_perm = _make_user("jail_perm_recent", ban_status=User.BanStatus.PERMANENT)
    old_perm = _make_user("jail_perm_old", ban_status=User.BanStatus.PERMANENT)
    AccountSanction.objects.create(
        user=recent_perm,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="recent perm",
        starts_at=now - timedelta(days=3),
        expires_at=None,
        is_auto=True,
    )
    AccountSanction.objects.create(
        user=old_perm,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="old perm",
        starts_at=now - timedelta(days=15),
        expires_at=None,
        is_auto=True,
    )
    m_recent = Message.objects.create(manor=recent_perm.manor, kind=Message.Kind.SYSTEM, title="r", body="b")
    m_old = Message.objects.create(manor=old_perm.manor, kind=Message.Kind.SYSTEM, title="o", body="b")
    p_recent = JailPrisoner.objects.create(
        captor=recent_perm.manor,
        original_manor=recent_perm.manor,
        guest_template=tpl,
        original_guest_name="近期永封门客",
        original_level=1,
        loyalty=60,
        captured_loyalty=60,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=now - timedelta(hours=1),
        return_message=m_recent,
    )
    p_old = JailPrisoner.objects.create(
        captor=old_perm.manor,
        original_manor=old_perm.manor,
        guest_template=tpl,
        original_guest_name="超期永封门客",
        original_level=1,
        loyalty=60,
        captured_loyalty=60,
        status=JailPrisoner.Status.PENDING_RETURN,
        return_expires_at=now - timedelta(hours=1),
        return_message=m_old,
    )

    released = cleanup_expired_pending_return_prisoners(as_of=now)
    assert released == 1
    p_recent.refresh_from_db()
    p_old.refresh_from_db()
    assert p_recent.status == JailPrisoner.Status.PENDING_RETURN
    assert p_old.status == JailPrisoner.Status.RELEASED


@pytest.mark.django_db
@override_settings(ANTI_ALT_MONITORING_ENABLED=True, ANTI_ALT_AUTO_ENFORCE=True, ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2)
def test_run_anti_alt_monitor_scan_preloads_restored_exempt_once():
    c1 = [_make_user(f"ex_once_a_{i}", days_ago=20 - i) for i in range(3)]
    c2 = [_make_user(f"ex_once_b_{i}", days_ago=20 - i) for i in range(3)]
    candidates = [_make_candidate(c1, key="ex-once-1"), _make_candidate(c2, key="ex-once-2")]

    with (
        patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=candidates),
        patch(
            "accounts.anti_alt.enforcer._load_restored_exempt_member_sets",
            return_value=[],
        ) as mock_load,
    ):
        run_anti_alt_monitor_scan(now=timezone.now())

    assert mock_load.call_count == 1


def test_online_stats_heartbeat_closes_on_invalid_session():
    async def _run():
        consumer = OnlineStatsConsumer()
        consumer.is_real_user = True
        consumer.user_id = 42
        consumer.ONLINE_USERS_HEARTBEAT_INTERVAL = 30
        consumer.ONLINE_USERS_TTL = 60
        consumer._ensure_valid_session = AsyncMock(return_value=WebSocketSessionValidationResult.INVALID)
        consumer.touch_online_user = AsyncMock()
        consumer._refresh_and_broadcast_stats_best_effort = AsyncMock()
        consumer.close = AsyncMock()

        with patch("websocket.consumers.online_stats.asyncio.sleep", new=AsyncMock()):
            await consumer._heartbeat_loop()

        consumer._ensure_valid_session.assert_awaited_once_with(force=True)
        consumer.close.assert_awaited_once_with(code=consumer.INVALID_SESSION_CLOSE_CODE)
        consumer.touch_online_user.assert_not_awaited()

    asyncio.run(_run())


# ============ 6. Admin 校验与搜索修复 ============


@pytest.mark.django_db
def test_user_admin_form_and_save_model_transitions():
    admin_user = _make_user("adm_actor", is_staff=True, is_superuser=True)
    target = _make_user("adm_target")
    site = AdminSite()
    model_admin = UserAdmin(User, site)
    rf = RequestFactory()

    # Temporary without banned_until rejected.
    get_req = _attach_request_middleware(rf.get("/"), admin_user)
    form_cls = model_admin.get_form(get_req, obj=target, change=True)
    form = form_cls(
        data={
            "username": target.username,
            "email": target.email,
            "ban_status": User.BanStatus.TEMPORARY,
            "banned_until": "",
            "date_joined_0": target.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": target.date_joined.strftime("%H:%M:%S"),
        },
        instance=target,
    )
    assert form.is_valid() is False
    assert "banned_until" in form.errors

    # Staff / self ban rejected.
    assert issubclass(form_cls, UserAdminChangeForm)
    self_form = form_cls(
        data={
            "username": admin_user.username,
            "email": admin_user.email,
            "ban_status": User.BanStatus.PERMANENT,
            "is_staff": "on",
            "date_joined_0": admin_user.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": admin_user.date_joined.strftime("%H:%M:%S"),
        },
        instance=admin_user,
    )
    assert self_form.is_valid() is False
    assert "ban_status" in self_form.errors

    # TEMP -> TEMP update & TEMP -> PERM close old active sanctions and kick sessions.
    req = _attach_request_middleware(rf.post("/"), admin_user)
    t1 = timezone.now() + timedelta(days=2)
    t2 = timezone.now() + timedelta(days=10)
    target.ban_status = User.BanStatus.TEMPORARY
    target.banned_until = t1
    target.ban_reason = "first temp"
    with patch("accounts.admin.invalidate_user_sessions", return_value=True) as mock_kick:
        model_admin.save_model(req, target, MagicMock(), change=True)
        assert mock_kick.call_count == 1
        target.banned_until = t2
        target.ban_reason = "extended temp"
        model_admin.save_model(req, target, MagicMock(), change=True)
        assert mock_kick.call_count == 2
        target.ban_status = User.BanStatus.PERMANENT
        target.ban_reason = "escalated perm"
        model_admin.save_model(req, target, MagicMock(), change=True)
        assert mock_kick.call_count == 3

    assert AccountSanction.objects.filter(user=target, status=AccountSanction.Status.ACTIVE).count() == 1
    assert AccountSanction.objects.filter(user=target, status=AccountSanction.Status.RESTORED).count() == 2


@pytest.mark.django_db
def test_restore_account_view_ignores_unbanned_and_cluster_admin_searches_alt():
    admin_user = _make_user("adm_search", is_staff=True, is_superuser=True)
    primary = _make_user("cl_primary")
    alt = _make_user("unique_alt_search_name")
    cluster = AltDetectionCluster.objects.create(
        cluster_key="search-key",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=primary,
        member_user_ids=[primary.pk, alt.pk],
        banned_alt_user_ids=[alt.pk],
        evidence_summary={"banned_alt_usernames": [alt.username]},
    )
    AccountSanction.objects.create(
        user=alt,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="alt",
    )

    site = AdminSite()
    cluster_admin = AltDetectionClusterAdmin(AltDetectionCluster, site)
    req = RequestFactory().get("/")
    qs_by_name, _ = cluster_admin.get_search_results(req, AltDetectionCluster.objects.all(), alt.username)
    qs_by_id, _ = cluster_admin.get_search_results(req, AltDetectionCluster.objects.all(), str(alt.pk))
    assert list(qs_by_name) == [cluster]
    assert list(qs_by_id) == [cluster]

    # restore_account_view on unbanned account writes no LogEntry.
    user_admin = UserAdmin(User, site)
    post_req = _attach_request_middleware(
        RequestFactory().post(
            "/",
            {"restore_note": "check", "grant_exempt": "", "clear_warnings": ""},
        ),
        admin_user,
    )
    before_logs = LogEntry.objects.count()
    user_admin.restore_account_view(post_req, user_id=primary.pk)
    assert LogEntry.objects.count() == before_logs


@pytest.mark.django_db
@override_settings(ANTI_ALT_MONITORING_ENABLED=True, ANTI_ALT_AUTO_ENFORCE=True)
def test_circuit_breaker_trips_fail_closed_on_bot_profile_lookup_failure():
    now = timezone.now()
    users = [_make_user(f"cb_bot_fail_{i}", days_ago=20 - i) for i in range(3)]
    cand = _make_candidate(users, key="cb-bot-fail")
    with patch(
        "accounts.anti_alt.enforcer._load_bot_user_ids_for_users",
        side_effect=RuntimeError("db error"),
    ):
        tripped, reason = _evaluate_circuit_breaker([cand], now=now, exempt_member_sets=[])
    assert tripped is True
    assert "bot_profile_lookup_failed" in reason
    assert "cb-bot-fail" in reason


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_TIERED_ENFORCEMENT_ENABLED=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
)
def test_soft_isolate_and_enforce_recheck_live_exempt_groups():
    now = timezone.now()
    u1 = _make_user("live_ex_1", days_ago=30)
    u2 = _make_user("live_ex_2", days_ago=20)
    u3 = _make_user("live_ex_3", days_ago=10)
    group = AntiAltExemptGroup.objects.create(
        label="live-ex-12",
        note="roommates",
        is_active=True,
        expires_at=now + timedelta(days=30),
    )
    AntiAltExemptGroupMember.objects.bulk_create(
        [
            AntiAltExemptGroupMember(group=group, user=u1),
            AntiAltExemptGroupMember(group=group, user=u2),
        ]
    )

    # Tier 2 skips exempt pair (u1, u2) while isolating (u1, u3) and (u2, u3).
    c_t2 = _make_candidate([u1, u2, u3], key="live-ex-t2", auto=False, recommended_tier=TIER_2_SOFT_ISOLATE)
    c_t2.pair_evidences = [
        PairEvidence(user_a=a.pk, user_b=b.pk, score=78, is_l1_hard=False, reasons=("S4_IP",), metrics={})
        for a, b in ((u1, u2), (u1, u3), (u2, u3))
    ]
    s_t2 = AntiAltScanSummary()
    enforce_cluster_candidate(c_t2, summary=s_t2, auto_enforce=True, dry_run=False, now=now, exempt_member_sets=[])
    assert has_active_soft_restriction(u1.pk, u2.pk, now=now) is False
    assert has_active_soft_restriction(u1.pk, u3.pk, "MARKET_BAND_LOCK", now=now) is True
    assert has_active_soft_restriction(u2.pk, u3.pk, "MARKET_BAND_LOCK", now=now) is True

    # Tier 4 re-queries live DB exempt groups inside transaction even when preloaded set is stale/empty.
    AntiAltExemptGroupMember.objects.create(group=group, user=u3)
    c_t4 = _make_candidate([u1, u2, u3], key="live-ex-t4")
    s_t4 = AntiAltScanSummary()
    res = enforce_cluster_candidate(
        c_t4, summary=s_t4, auto_enforce=True, dry_run=False, now=now, exempt_member_sets=[]
    )
    assert res is None
    assert s_t4.skipped_exempt_clusters == 1
    assert s_t4.alts_banned == 0
    for u in (u1, u2, u3):
        u.refresh_from_db()
        assert u.ban_status == User.BanStatus.NONE


@pytest.mark.django_db
def test_circuit_breaker_guards_nan_ratio_investment_error_and_user_admin_reason_edit():
    now = timezone.now()
    users = [_make_user(f"cb_guard_{i}", days_ago=20 - i) for i in range(3)]
    cand = _make_candidate(users, key="cb-guard-1")

    with override_settings(ANTI_ALT_MAX_ENFORCED_USER_RATIO=float("nan")):
        tripped, reason = _evaluate_circuit_breaker([cand], now=now, exempt_member_sets=[])
    assert tripped is True
    assert "invalid_max_enforced_user_ratio" in reason

    for bad_bool in (True, False):
        with override_settings(ANTI_ALT_MAX_ENFORCED_USER_RATIO=bad_bool):
            tripped_bool, reason_bool = _evaluate_circuit_breaker([cand], now=now, exempt_member_sets=[])
        assert tripped_bool is True
        assert "invalid_max_enforced_user_ratio" in reason_bool

    # AltDetectionClusterAdmin search safely ignores superscript digits and int64-overflowing numbers.
    cluster_admin = AltDetectionClusterAdmin(AltDetectionCluster, AdminSite())
    admin_rf = RequestFactory().get("/")
    for weird_term in ("²", "9" * 50):
        qs_weird, _ = cluster_admin.get_search_results(admin_rf, AltDetectionCluster.objects.all(), weird_term)
        assert list(qs_weird) == []

    with patch("gameplay.models.Manor.objects.filter", side_effect=RuntimeError("db down")):
        tripped2, reason2 = _evaluate_circuit_breaker([cand], now=now, exempt_member_sets=[])
    assert tripped2 is True
    assert "investment_stats_lookup_failed" in reason2

    # UserAdmin metadata-only ban_reason edit preserves ALT_BAN and cluster link.
    admin_user = _make_user("adm_reason_actor", is_staff=True, is_superuser=True)
    target = _make_user("adm_reason_target")
    t1 = now + timedelta(days=5)
    cluster = AltDetectionCluster.objects.create(
        cluster_key="adm-reason-ck",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        member_user_ids=[target.pk],
    )
    sanction = apply_account_ban(
        target,
        action_type=AccountSanction.ActionType.ALT_BAN,
        reason="initial reason",
        cluster=cluster,
        duration_days=5,
        is_auto=True,
        now=now,
    )
    assert sanction is not None
    User.objects.filter(pk=target.pk).update(banned_until=t1)
    target.refresh_from_db()
    target.ban_reason = "corrected typo reason"

    site = AdminSite()
    model_admin = UserAdmin(User, site)
    req = _attach_request_middleware(RequestFactory().post("/"), admin_user)
    with patch("accounts.admin.invalidate_user_sessions", return_value=True) as mock_kick:
        model_admin.save_model(req, target, MagicMock(), change=True)
        assert mock_kick.call_count == 0
    sanction.refresh_from_db()
    assert sanction.status == AccountSanction.Status.ACTIVE
    assert sanction.action_type == AccountSanction.ActionType.ALT_BAN
    assert sanction.cluster_id == cluster.pk
    assert sanction.reason == "corrected typo reason"

    # UserAdminChangeForm rejects past banned_until when modifying TEMPORARY ban.
    get_req = _attach_request_middleware(RequestFactory().get("/"), admin_user)
    form_cls = model_admin.get_form(get_req, obj=target, change=True)
    past = now - timedelta(hours=1)
    past_form = form_cls(
        data={
            "username": target.username,
            "email": target.email,
            "ban_status": User.BanStatus.TEMPORARY,
            "banned_until_0": past.strftime("%Y-%m-%d"),
            "banned_until_1": past.strftime("%H:%M:%S"),
            "date_joined_0": target.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": target.date_joined.strftime("%H:%M:%S"),
        },
        instance=target,
    )
    assert past_form.is_valid() is False
    assert "banned_until" in past_form.errors
