from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from accounts.anti_alt.detector import DetectedClusterCandidate, PairEvidence
from accounts.anti_alt.enforcer import (
    TIER_0_WATCH,
    TIER_2_SOFT_ISOLATE,
    TIER_3_TEMP_FREEZE,
    TIER_4_BAN,
    run_anti_alt_monitor_scan,
)
from accounts.anti_alt.restrictions import (
    create_or_renew_soft_restriction,
    expire_due_soft_restrictions,
    has_active_soft_restriction,
    revoke_restrictions_for_users,
)
from accounts.anti_alt.sanctions import (
    expire_all_due_temporary_bans,
    get_active_warning_window_state,
    get_next_main_ban_duration_days,
    restore_user_account,
)
from accounts.models import AccountSanction, AltDetectionCluster, AntiAltSoftRestriction, User
from gameplay.models import Message
from gameplay.services.manor.core import ensure_manor

UserModel = get_user_model()


def _make_player(username: str, *, days_ago: float = 15.0, prestige_spent: int = 0):
    from gameplay.models import Manor

    user = UserModel.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="StrongPassword123!",
        is_active=True,
        email_verified=True,
    )
    UserModel.objects.filter(pk=user.pk).update(date_joined=timezone.now() - timedelta(days=days_ago))
    user.refresh_from_db()
    manor = ensure_manor(user)
    if prestige_spent:
        Manor.objects.filter(pk=manor.pk).update(prestige_silver_spent=prestige_spent)
    return user


def _make_tiered_candidate(
    users,
    *,
    key: str,
    tier: str,
    reasons: tuple[str, ...] = ("S1_DEVICE",),
    score: int = 92,
    behavior_score: int = 0,
    has_unshielded_s0: bool | None = None,
) -> DetectedClusterCandidate:
    member_ids = sorted(int(u.pk) for u in users)
    is_l1 = any("S0" in r or "S1" in r for r in reasons)
    unshielded_s0 = (
        has_unshielded_s0 if has_unshielded_s0 is not None else any(str(r).startswith("S0:") for r in reasons)
    )
    pair_kwargs = {
        "user_a": member_ids[0],
        "user_b": member_ids[1],
        "score": score,
        "is_l1_hard": is_l1,
        "reasons": reasons,
        "metrics": {},
        "behavior_score": behavior_score,
    }
    if "has_unshielded_s0" in PairEvidence.__dataclass_fields__:
        pair_kwargs["has_unshielded_s0"] = unshielded_s0
    pair = PairEvidence(**pair_kwargs)
    cand = DetectedClusterCandidate(
        cluster_key=key,
        member_user_ids=member_ids,
        confidence_score=score,
        evidence_level=AltDetectionCluster.EvidenceLevel.L2_HIGH,
        auto_enforceable=tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN},
        pair_evidences=[pair],
        evidence_summary={"rule_version": "v3.0-dual-axis"},
        behavior_score=behavior_score,
    )
    cand.recommended_tier = tier  # type: ignore[attr-defined]
    return cand


@pytest.mark.django_db
def test_accounts_migration_0012_matches_models():
    call_command("makemigrations", "accounts", "--check", "--dry-run")


@pytest.mark.django_db
def test_soft_restriction_lifecycle_and_pair_normalization():
    now = timezone.now()
    u1 = _make_player("sr_u1")
    u2 = _make_player("sr_u2")
    hi_id, lo_id = max(u1.pk, u2.pk), min(u1.pk, u2.pk)

    with pytest.raises(ValueError):
        create_or_renew_soft_restriction(
            user_id_1=u1.pk,
            user_id_2=u1.pk,
            restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
            now=now,
        )

    r1, created1 = create_or_renew_soft_restriction(
        user_id_1=hi_id,
        user_id_2=lo_id,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=7,
        cluster_key="k1",
        rule_version="v3.0",
        reason="initial",
        now=now,
    )
    assert created1 is True
    assert (r1.user_a_id, r1.user_b_id) == (lo_id, hi_id)
    assert has_active_soft_restriction(hi_id, lo_id, "MARKET_BAND_LOCK", now=now) is True

    # Active unexpired restriction does NOT slide expires_at on repeated scans.
    r2, created2 = create_or_renew_soft_restriction(
        user_id_1=lo_id,
        user_id_2=hi_id,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=10,
        now=now + timedelta(days=2),
    )
    assert created2 is False
    assert r2.pk == r1.pk
    assert AntiAltSoftRestriction.objects.count() == 1
    assert r2.expires_at == r1.expires_at

    # Once expired, calling create_or_renew_soft_restriction re-activates in place.
    r3, created3 = create_or_renew_soft_restriction(
        user_id_1=lo_id,
        user_id_2=hi_id,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=5,
        now=now + timedelta(days=8),
    )
    assert created3 is True
    assert r3.pk == r1.pk
    assert AntiAltSoftRestriction.objects.count() == 1
    assert r3.expires_at == now + timedelta(days=13)

    assert expire_due_soft_restrictions(now=now + timedelta(days=14)) == 1
    assert has_active_soft_restriction(u1.pk, u2.pk, "MARKET_BAND_LOCK", now=now + timedelta(days=14)) is False

    u3 = _make_player("sr_u3")
    _, c_12 = create_or_renew_soft_restriction(
        user_id_1=u1.pk,
        user_id_2=u2.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
        duration_days=7,
        now=now,
    )
    _, c_13 = create_or_renew_soft_restriction(
        user_id_1=u1.pk,
        user_id_2=u3.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
        duration_days=7,
        now=now,
    )
    assert c_12 is True and c_13 is True
    # Default revocation is strictly internal to the passed group.
    assert revoke_restrictions_for_users([u1.pk], now=now) == 0
    assert revoke_restrictions_for_users([u1.pk, u2.pk], now=now) == 1
    assert has_active_soft_restriction(u1.pk, u2.pk, "RAID_LOOT_LOCK", now=now) is False
    assert has_active_soft_restriction(u1.pk, u3.pk, "RAID_LOOT_LOCK", now=now) is True
    # Global exempt opt-in revokes external pairs as well.
    assert revoke_restrictions_for_users([u1.pk], include_external=True, now=now) == 1
    assert has_active_soft_restriction(u1.pk, u3.pk, "RAID_LOOT_LOCK", now=now) is False


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_TIERED_ENFORCEMENT_ENABLED=True,
    ANTI_ALT_SOFT_ISOLATE_DAYS=7,
    ANTI_ALT_MAX_BANS_PER_SCAN=1,
)
def test_tier_2_soft_isolate_creates_restrictions_without_banning_or_tripping_breaker():
    from unittest.mock import patch

    now = timezone.now()
    # Two-account pair is still soft-isolated at Tier 2 without tripping ban circuit breaker.
    pair_users = [_make_player("t2_a", days_ago=20, prestige_spent=5000), _make_player("t2_b", days_ago=10)]
    c1 = _make_tiered_candidate(pair_users, key="tier2-pair", tier=TIER_2_SOFT_ISOLATE, reasons=("S4_IP",), score=78)
    c0 = _make_tiered_candidate(pair_users, key="tier0-pair", tier=TIER_0_WATCH, reasons=("S3",), score=71)

    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c1, c0]):
        summary = run_anti_alt_monitor_scan(now=now)

    assert summary.circuit_breaker_tripped is False
    assert summary.alts_banned == 0
    assert summary.soft_isolated_pairs == 1
    assert has_active_soft_restriction(pair_users[0].pk, pair_users[1].pk, "MARKET_BAND_LOCK", now=now) is True
    assert has_active_soft_restriction(pair_users[0].pk, pair_users[1].pk, "RAID_LOOT_LOCK", now=now) is True
    assert UserModel.objects.filter(pk__in=[u.pk for u in pair_users], ban_status=User.BanStatus.NONE).count() == 2
    assert Message.objects.filter(manor=pair_users[0].manor, title="账号安全与交易隔离提醒").count() == 1

    # Repeated scan while soft restriction is active does not resend notices or extend expires_at.
    r_before = AntiAltSoftRestriction.objects.get(
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK
    )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c1, c0]):
        s_repeat = run_anti_alt_monitor_scan(now=now + timedelta(minutes=30))
    assert s_repeat.soft_isolated_pairs == 1
    assert Message.objects.filter(manor=pair_users[0].manor, title="账号安全与交易隔离提醒").count() == 1
    r_before.refresh_from_db()
    assert r_before.expires_at == now + timedelta(days=7)

    # Restoring one member with global exempt revokes active soft restrictions.
    restore_user_account(pair_users[0], grant_exempt=True, now=now)
    assert has_active_soft_restriction(pair_users[0].pk, pair_users[1].pk, now=now) is False


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_TIERED_ENFORCEMENT_ENABLED=True,
    ANTI_ALT_ALT_FIRST_FREEZE_HOURS=48,
    ANTI_ALT_WARNING_DECAY_DAYS=90,
)
def test_tier_3_first_offense_freezes_48h_then_repeat_escalates_and_expires():
    from unittest.mock import patch

    t0 = timezone.now() - timedelta(days=5)
    u1 = _make_player("t3_main", days_ago=40, prestige_spent=50000)
    u2 = _make_player("t3_kept", days_ago=30, prestige_spent=5000)
    u3 = _make_player("t3_alt1", days_ago=10, prestige_spent=100)
    c_first = _make_tiered_candidate([u1, u2, u3], key="t3-first", tier=TIER_3_TEMP_FREEZE)

    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_first]):
        s1 = run_anti_alt_monitor_scan(now=t0)

    assert s1.alts_banned == 1
    assert s1.alts_temp_frozen == 1
    assert s1.mains_temp_banned == 0
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.TEMPORARY
    assert u3.banned_until == t0 + timedelta(hours=48)

    # After 48h, temporary ALT_BAN freeze expires cleanly.
    expired = expire_all_due_temporary_bans(now=t0 + timedelta(hours=49))
    assert expired == 1
    u3.refresh_from_db()
    assert u3.ban_status == User.BanStatus.NONE
    assert AccountSanction.objects.filter(
        user=u3, action_type=AccountSanction.ActionType.ALT_BAN, status=AccountSanction.Status.EXPIRED
    ).exists()

    # Repeat offense with new alt4 -> escalates to TIER_4_BAN (alt4 permanent, main 3d temp ban).
    t1 = t0 + timedelta(days=2)
    u4 = _make_player("t3_alt2", days_ago=0.5, prestige_spent=50)
    UserModel.objects.filter(pk=u4.pk).update(date_joined=t1 - timedelta(hours=1))
    u4.refresh_from_db()
    c_repeat = _make_tiered_candidate([u1, u2, u4], key="t3-repeat", tier=TIER_3_TEMP_FREEZE)

    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_repeat]):
        s2 = run_anti_alt_monitor_scan(now=t1)

    assert s2.repeat_offenses_enforced == 1
    assert s2.alts_temp_frozen == 0
    assert s2.mains_temp_banned == 1
    u4.refresh_from_db()
    u1.refresh_from_db()
    assert u4.ban_status == User.BanStatus.PERMANENT
    assert u1.ban_status == User.BanStatus.TEMPORARY
    assert u1.banned_until == t1 + timedelta(days=3)

    # Escalation ladder: 1 prior MAIN_TEMP_BAN -> 7d, 2 prior -> 30d.
    assert get_next_main_ban_duration_days(u1, now=t1 + timedelta(days=4)) == 7
    AccountSanction.objects.create(
        user=u1,
        action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
        status=AccountSanction.Status.EXPIRED,
        reason="second main ban",
        starts_at=t1 + timedelta(days=5),
        expires_at=t1 + timedelta(days=12),
        is_auto=True,
    )
    assert get_next_main_ban_duration_days(u1, now=t1 + timedelta(days=13)) == 30


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_TIERED_ENFORCEMENT_ENABLED=True,
    ANTI_ALT_WARNING_DECAY_DAYS=90,
)
def test_warning_decays_after_90_days_and_tier4_s0_bans_immediately():
    from unittest.mock import patch

    now = timezone.now()
    u1 = _make_player("dec_main", days_ago=150, prestige_spent=10000)
    u2 = _make_player("dec_kept", days_ago=120, prestige_spent=1000)
    u3 = _make_player("dec_alt", days_ago=5, prestige_spent=10)
    AccountSanction.objects.create(
        user=u1,
        action_type=AccountSanction.ActionType.WARNING,
        status=AccountSanction.Status.ACTIVE,
        reason="old warning",
        starts_at=now - timedelta(days=95),
        is_auto=True,
    )
    UserModel.objects.filter(pk=u1.pk).update(
        anti_alt_warning_count=1,
        anti_alt_last_warned_at=now - timedelta(days=95),
    )
    u1.refresh_from_db()

    cnt, latest = get_active_warning_window_state([u1], now=now)
    assert cnt == 0
    assert latest is None

    # Old decayed warning does NOT trigger repeat Tier 4 ban; treated as first offense 48h freeze.
    c_freeze = _make_tiered_candidate([u1, u2, u3], key="dec-t3", tier=TIER_3_TEMP_FREEZE)
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_freeze]):
        s_freeze = run_anti_alt_monitor_scan(now=now)
    assert s_freeze.alts_temp_frozen == 1
    assert s_freeze.mains_temp_banned == 0

    # Tier 4 with unshielded S0 + behavior >= 25: permanently bans alt and temp-bans primary immediately (3d).
    s0_users = [
        _make_player("s0_main", days_ago=30, prestige_spent=9000),
        _make_player("s0_kept", days_ago=20),
        _make_player("s0_alt", days_ago=2),
    ]
    c_s0 = _make_tiered_candidate(
        s0_users,
        key="s0-t4",
        tier=TIER_4_BAN,
        reasons=("S0:CANONICAL_EMAIL",),
        score=99,
        behavior_score=30,
        has_unshielded_s0=True,
    )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_s0]):
        s_s0 = run_anti_alt_monitor_scan(now=now)
    assert s_s0.mains_temp_banned == 1
    s0_users[2].refresh_from_db()
    s0_users[0].refresh_from_db()
    assert s0_users[2].ban_status == User.BanStatus.PERMANENT
    assert s0_users[0].ban_status == User.BanStatus.TEMPORARY
    assert s0_users[0].banned_until == now + timedelta(days=3)
    s0_main_sanction = AccountSanction.objects.get(
        user=s0_users[0], action_type=AccountSanction.ActionType.MAIN_TEMP_BAN
    )
    assert "同源邮箱强铁证" in s0_main_sanction.reason
    assert "警告后再次检测到" not in s0_main_sanction.reason
    s0_notice = Message.objects.get(manor=s0_users[0].manor, title="多账号同源邮箱临时封禁通知")
    assert "警告后再次检测到" not in s0_notice.body

    # Shielded S0 or S0 without behavior >= 25 must NOT skip first-offense main warning.
    s0_low_users = [
        _make_player("s0l_main", days_ago=30, prestige_spent=9000),
        _make_player("s0l_kept", days_ago=20),
        _make_player("s0l_alt", days_ago=2),
    ]
    c_s0_low = _make_tiered_candidate(
        s0_low_users,
        key="s0-low-beh",
        tier=TIER_4_BAN,
        reasons=("S0:CANONICAL_EMAIL",),
        score=99,
        behavior_score=0,
        has_unshielded_s0=True,
    )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_s0_low]):
        s_s0_low = run_anti_alt_monitor_scan(now=now)
    assert s_s0_low.mains_temp_banned == 0
    s0_low_users[0].refresh_from_db()
    assert s0_low_users[0].ban_status == User.BanStatus.NONE

    # Timing-inflated behavior_score=35 with non_timing_behavior_score=0 must NOT trigger immediate MAIN_TEMP_BAN.
    s0_timing_users = [
        _make_player("s0t_main", days_ago=30, prestige_spent=9000),
        _make_player("s0t_kept", days_ago=20),
        _make_player("s0t_alt", days_ago=2),
    ]
    c_s0_timing = _make_tiered_candidate(
        s0_timing_users,
        key="s0-timing-only",
        tier=TIER_4_BAN,
        reasons=("S0:CANONICAL_EMAIL", "B_HANDOFF:跨IP接力切号(3次)", "B_SYNC:跨IP同步活跃节律(3个5分钟桶)"),
        score=99,
        behavior_score=35,
        has_unshielded_s0=True,
    )
    c_s0_timing.pair_evidences[0].metrics["non_timing_behavior_score"] = 0
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_s0_timing]):
        s_s0_timing = run_anti_alt_monitor_scan(now=now)
    assert s_s0_timing.mains_temp_banned == 0
    assert s_s0_timing.repeat_offenses_enforced == 0
    s0_timing_users[0].refresh_from_db()
    assert s0_timing_users[0].ban_status == User.BanStatus.NONE


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_MONITORING_ENABLED=True,
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_TIERED_ENFORCEMENT_ENABLED=True,
    ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN=1,
    ANTI_ALT_SOFT_ISOLATE_DAYS=14,
    ANTI_ALT_WARNING_DECAY_DAYS=90,
)
def test_tier2_circuit_breaker_dry_run_previews_and_clear_warnings_pardons_expired_main_ban():
    from unittest.mock import patch

    now = timezone.now()
    # 21 Tier-2 clusters exceed max(1 * 2, 20) == 20 and trip the circuit breaker.
    t2_candidates = []
    for idx in range(21):
        ua = _make_player(f"cb_t2_a_{idx}", days_ago=20)
        ub = _make_player(f"cb_t2_b_{idx}", days_ago=10)
        t2_candidates.append(
            _make_tiered_candidate([ua, ub], key=f"cb-t2-{idx}", tier=TIER_2_SOFT_ISOLATE, reasons=("S4_IP",), score=78)
        )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=t2_candidates):
        s_cb = run_anti_alt_monitor_scan(now=now)
    assert s_cb.circuit_breaker_tripped is True
    assert "planned_soft_isolate_clusters=21 exceeds limit=20" in s_cb.circuit_breaker_reason
    assert s_cb.soft_isolated_pairs == 0

    # Dry-run previews reflect dynamic soft_isolate_days and strict S0: prefix matching.
    s0_pair = [
        _make_player("dry_s0_main", days_ago=30, prestige_spent=5000),
        _make_player("dry_s0_kept", days_ago=20),
        _make_player("dry_s0_alt", days_ago=5),
    ]
    c_t2_dry = _make_tiered_candidate(s0_pair[:2], key="dry-t2", tier=TIER_2_SOFT_ISOLATE, reasons=("S4_IP",), score=78)
    c_s0_dry = _make_tiered_candidate(
        s0_pair,
        key="dry-s0",
        tier=TIER_4_BAN,
        reasons=("S0:CANONICAL_EMAIL",),
        score=99,
        behavior_score=30,
        has_unshielded_s0=True,
    )
    c_non_s0_dry = _make_tiered_candidate(
        s0_pair,
        key="dry-non-s0",
        tier=TIER_4_BAN,
        reasons=("S0_NO_COLON",),
        score=95,
        behavior_score=30,
        has_unshielded_s0=False,
    )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[c_t2_dry, c_s0_dry, c_non_s0_dry]):
        s_dry = run_anti_alt_monitor_scan(dry_run=True, now=now)
    by_key = {p["cluster_key"]: p for p in s_dry.dry_run_previews}
    assert by_key["dry-t2"]["planned_action"] == "soft_isolate_14d"
    assert by_key["dry-s0"]["planned_action"] == "s0_ban_alts_and_temp_ban_main"
    assert by_key["dry-s0"]["planned_main_temp_ban"] is True
    assert by_key["dry-non-s0"]["planned_action"] == "first_ban_alts_and_warn_main"
    assert by_key["dry-non-s0"]["planned_main_temp_ban"] is False

    # clear_warnings=True pardons EXPIRED MAIN_TEMP_BAN rows within the 90-day decay window.
    pardoned_user = _make_player("pardon_main", days_ago=30)
    expired_main = AccountSanction.objects.create(
        user=pardoned_user,
        action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
        status=AccountSanction.Status.EXPIRED,
        reason="old main temp ban",
        starts_at=now - timedelta(days=10),
        expires_at=now - timedelta(days=7),
        is_auto=True,
    )
    assert get_next_main_ban_duration_days(pardoned_user, now=now) == 7
    restore_user_account(pardoned_user, clear_warnings=True, now=now)
    expired_main.refresh_from_db()
    assert expired_main.status == AccountSanction.Status.RESTORED
    assert get_next_main_ban_duration_days(pardoned_user, now=now) == 3

    # Manually pardoned WARNING sanction must not be resurrected via legacy User fields.
    pardoned_warn_user = _make_player("pardon_warn", days_ago=30)
    AccountSanction.objects.create(
        user=pardoned_warn_user,
        action_type=AccountSanction.ActionType.WARNING,
        status=AccountSanction.Status.RESTORED,
        reason="pardoned",
        starts_at=now - timedelta(days=5),
        is_auto=True,
    )
    UserModel.objects.filter(pk=pardoned_warn_user.pk).update(
        anti_alt_warning_count=1,
        anti_alt_last_warned_at=now - timedelta(days=5),
    )
    pardoned_warn_user.refresh_from_db()
    assert get_active_warning_window_state([pardoned_warn_user], now=now) == (0, None)

    # Configured first main-ban duration > ladder[1] stays monotonic.
    with override_settings(ANTI_ALT_MAIN_BAN_DURATION_DAYS=10, ANTI_ALT_MAIN_REPEAT_BAN_LADDER_DAYS=(3, 7, 30)):
        AccountSanction.objects.create(
            user=pardoned_warn_user,
            action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
            status=AccountSanction.Status.EXPIRED,
            reason="first 10d",
            starts_at=now - timedelta(days=12),
            expires_at=now - timedelta(days=2),
            is_auto=True,
        )
        assert get_next_main_ban_duration_days(pardoned_warn_user, now=now) == 10


@pytest.mark.django_db
def test_soft_restriction_admin_changelist_search_and_revoke_action(client):
    from django.contrib.admin.models import LogEntry
    from django.contrib.admin.sites import AdminSite
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.middleware import SessionMiddleware
    from django.core.exceptions import PermissionDenied
    from django.test import RequestFactory
    from django.urls import reverse

    from accounts.admin import AntiAltSoftRestrictionAdmin

    now = timezone.now()
    superuser = UserModel.objects.create_superuser(
        username="sr_adm_super",
        email="sradmsuper@example.com",
        password="StrongPassword123!",
    )
    readonly_staff = UserModel.objects.create_user(
        username="sr_adm_ro",
        email="sradmro@example.com",
        password="StrongPassword123!",
        is_staff=True,
        email_verified=True,
    )
    u1 = _make_player("sr_adm_u1")
    u2 = _make_player("sr_adm_u2")
    active_row, _ = create_or_renew_soft_restriction(
        user_id_1=u1.pk,
        user_id_2=u2.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=7,
        cluster_key="sr-adm-ck-001",
        rule_version="v3.0-dual-axis",
        reason="test admin",
        now=now,
    )
    revoked_row, _ = create_or_renew_soft_restriction(
        user_id_1=u1.pk,
        user_id_2=u2.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
        duration_days=7,
        cluster_key="sr-adm-ck-002",
        now=now,
    )
    AntiAltSoftRestriction.objects.filter(pk=revoked_row.pk).update(status=AntiAltSoftRestriction.Status.REVOKED)

    client.force_login(superuser)
    changelist_url = reverse("admin:accounts_antialtsoftrestriction_changelist")
    assert client.get(changelist_url).status_code == 200
    for term in (u1.username, "sr-adm-ck-001", str(u2.pk), "²", "9" * 50):
        resp = client.get(changelist_url, {"q": term})
        assert resp.status_code == 200

    site = AdminSite()
    model_admin = AntiAltSoftRestrictionAdmin(AntiAltSoftRestriction, site)

    def _make_req(actor):
        req = RequestFactory().post("/")
        SessionMiddleware(lambda r: None).process_request(req)
        req.session.save()
        req.user = actor
        req._messages = FallbackStorage(req)
        return req

    qs = AntiAltSoftRestriction.objects.filter(pk__in=[active_row.pk, revoked_row.pk])
    with pytest.raises(PermissionDenied):
        model_admin.revoke_selected_restrictions(_make_req(readonly_staff), qs)
    assert has_active_soft_restriction(u1.pk, u2.pk, "MARKET_BAND_LOCK", now=now) is True

    ok_req = _make_req(superuser)
    model_admin.revoke_selected_restrictions(ok_req, qs)
    active_row.refresh_from_db()
    assert active_row.status == AntiAltSoftRestriction.Status.REVOKED
    assert has_active_soft_restriction(u1.pk, u2.pk, "MARKET_BAND_LOCK", now=now) is False
    assert LogEntry.objects.filter(object_id=str(active_row.pk)).count() == 1
    assert LogEntry.objects.filter(object_id=str(revoked_row.pk)).count() == 0
    msg_texts = [str(m) for m in ok_req._messages]
    assert any("已撤销 1 条" in m and "跳过 1 条" in m for m in msg_texts)


@pytest.mark.django_db
def test_cluster_and_appeal_evidence_cards_include_masked_member_profiles():
    from django.contrib import admin

    from accounts.admin import AccountBanAppealAdmin, AltDetectionClusterAdmin
    from accounts.models import AccountBanAppeal, AccountSanction

    user = _make_player("card_user")
    user.email = "private_name@corp-domain.cn"
    user.save(update_fields=["email"])
    cluster = AltDetectionCluster.objects.create(
        cluster_key="card-key-001",
        status=AltDetectionCluster.Status.DETECTED,
        evidence_level=AltDetectionCluster.EvidenceLevel.L2_HIGH,
        confidence_score=80,
        primary_user=user,
        member_user_ids=[user.pk],
        evidence_summary={"edges": []},
    )
    sanction = AccountSanction.objects.create(
        user=user,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="test",
    )
    appeal = AccountBanAppeal.objects.create(
        user=user,
        sanction=sanction,
        cluster_key=cluster.cluster_key,
        reason_category=AccountBanAppeal.ReasonCategory.OTHER,
        player_note="help",
    )

    cluster_html = str(AltDetectionClusterAdmin(AltDetectionCluster, admin.site).formatted_evidence(cluster))
    appeal_html = str(AccountBanAppealAdmin(AccountBanAppeal, admin.site).cluster_evidence_card(appeal))
    for html in (cluster_html, appeal_html):
        assert "member_profiles" in html
        assert "***@corp-domain.cn" in html
        assert "private_name@corp-domain.cn" not in html
        assert "date_joined" in html
