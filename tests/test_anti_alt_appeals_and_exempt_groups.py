from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.utils import timezone

from accounts.admin import AccountBanAppealAdmin, AntiAltExemptGroupAdmin
from accounts.anti_alt.appeals import (
    approve_ban_appeal,
    create_exempt_group_for_users,
    is_users_covered_by_exempt_group,
    issue_appeal_token,
    load_exempt_user_pairs,
    reject_ban_appeal,
    submit_ban_appeal,
    verify_appeal_token,
)
from accounts.anti_alt.enforcer import run_anti_alt_monitor_scan
from accounts.anti_alt.restrictions import create_or_renew_soft_restriction, has_active_soft_restriction
from accounts.anti_alt.sanctions import restore_cluster_accounts
from accounts.models import (
    AccountBanAppeal,
    AccountSanction,
    AltDetectionCluster,
    AntiAltExemptGroup,
    AntiAltExemptGroupMember,
    AntiAltSoftRestriction,
    User,
)
from gameplay.services.manor.core import ensure_manor

UserModel = get_user_model()


def _make_user(
    username: str,
    *,
    days_ago: float = 15.0,
    ban_status: str = "none",
    banned_until=None,
    is_staff: bool = False,
    is_superuser: bool = False,
):
    u = UserModel.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="StrongPassword123!",
        is_active=True,
        email_verified=True,
        ban_status=ban_status,
        banned_until=banned_until,
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserModel.objects.filter(pk=u.pk).update(date_joined=timezone.now() - timedelta(days=days_ago))
    u.refresh_from_db()
    ensure_manor(u)
    return u


def _attach_admin_req(request, user):
    SessionMiddleware(lambda req: None).process_request(request)
    request.session.save()
    request.user = user
    request._messages = FallbackStorage(request)
    return request


@pytest.mark.django_db
def test_accounts_migration_0013_matches_models():
    call_command("makemigrations", "accounts", "--check", "--dry-run")


def test_appeal_token_issue_verify_and_tamper_rejection():
    token = issue_appeal_token(123, sanction_id=456)
    payload = verify_appeal_token(token)
    assert payload == {"user_id": 123, "sanction_id": 456}

    token_no_sanction = issue_appeal_token(789)
    assert verify_appeal_token(token_no_sanction) == {"user_id": 789, "sanction_id": None}

    assert verify_appeal_token(token + "x") is None
    assert verify_appeal_token("") is None
    assert verify_appeal_token("not-a-token") is None


@pytest.mark.django_db
def test_exempt_group_idempotency_pairwise_scope_and_expiry():
    now = timezone.now()
    u1 = _make_user("eg_u1")
    u2 = _make_user("eg_u2")
    u3 = _make_user("eg_u3")
    u4 = _make_user("eg_u4")

    assert create_exempt_group_for_users([u1.pk], now=now) is None

    g1 = create_exempt_group_for_users([u3.pk, u1.pk, u2.pk], source_cluster_key="ck1", label="family", now=now)
    g2 = create_exempt_group_for_users([u2.pk, u3.pk, u1.pk], note="updated", now=now)
    assert g1 is not None and g2 is not None
    assert g1.pk == g2.pk
    assert AntiAltExemptGroup.objects.count() == 1
    assert AntiAltExemptGroupMember.objects.filter(group=g1).count() == 3

    pairs = load_exempt_user_pairs(now=now)
    assert (min(u1.pk, u2.pk), max(u1.pk, u2.pk)) in pairs
    assert (min(u1.pk, u3.pk), max(u1.pk, u3.pk)) in pairs
    assert (min(u2.pk, u3.pk), max(u2.pk, u3.pk)) in pairs
    assert (min(u1.pk, u4.pk), max(u1.pk, u4.pk)) not in pairs

    assert is_users_covered_by_exempt_group([u1.pk, u2.pk, u3.pk], now=now) is True
    # Adding a 4th account is NOT covered by the 3-member relationship exempt group!
    assert is_users_covered_by_exempt_group([u1.pk, u2.pk, u3.pk, u4.pk], now=now) is False

    # Expired group stops exempting.
    AntiAltExemptGroup.objects.filter(pk=g1.pk).update(expires_at=now - timedelta(minutes=1))
    assert load_exempt_user_pairs(now=now) == set()
    assert is_users_covered_by_exempt_group([u1.pk, u2.pk], now=now) is False


@pytest.mark.django_db
def test_submit_approve_reject_appeal_lifecycle_and_no_global_exempt():
    now = timezone.now()
    admin = _make_user("app_admin", is_staff=True, is_superuser=True)
    u1 = _make_user("app_u1")
    u2 = _make_user("app_u2")
    u3 = _make_user("app_u3", ban_status=User.BanStatus.TEMPORARY, banned_until=now + timedelta(hours=48))
    u4 = _make_user("app_u4", ban_status=User.BanStatus.PERMANENT)

    with pytest.raises(ValueError, match="未处于封禁状态"):
        submit_ban_appeal(u1, AccountBanAppeal.ReasonCategory.FAMILY_WIFI, "not banned", now=now)

    cluster = AltDetectionCluster.objects.create(
        cluster_key="app-ck-1",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        evidence_level=AltDetectionCluster.EvidenceLevel.L2_HIGH,
        confidence_score=91,
        primary_user=u1,
        member_user_ids=[u1.pk, u2.pk, u3.pk],
        kept_user_ids=[u1.pk, u2.pk],
        banned_alt_user_ids=[u3.pk],
        evidence_summary={"rule_version": "v3.0-dual-axis", "identity_score": 82, "behavior_score": 30},
    )
    sanction_u3 = AccountSanction.objects.create(
        user=u3,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="48h freeze",
        starts_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=47),
        is_auto=True,
    )
    AccountSanction.objects.create(
        user=u1,
        cluster=cluster,
        action_type=AccountSanction.ActionType.WARNING,
        status=AccountSanction.Status.ACTIVE,
        reason="warning",
        starts_at=now - timedelta(hours=1),
        is_auto=True,
    )
    create_or_renew_soft_restriction(
        user_id_1=u1.pk,
        user_id_2=u3.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=7,
        now=now,
    )

    appeal, created = submit_ban_appeal(
        u3,
        AccountBanAppeal.ReasonCategory.FAMILY_WIFI,
        "我和室友共用宿舍宽带",
        sanction=sanction_u3,
        now=now,
    )
    assert created is True
    assert appeal.cluster_key == "app-ck-1"

    dup, dup_created = submit_ban_appeal(
        u3,
        AccountBanAppeal.ReasonCategory.OTHER,
        "duplicate",
        sanction=sanction_u3,
        now=now,
    )
    assert dup_created is False
    assert dup.pk == appeal.pk

    ok, restored_count = approve_ban_appeal(appeal, reviewer=admin, resolution_note="核实属实", now=now)
    assert ok is True
    assert restored_count >= 1
    assert appeal.status == AccountBanAppeal.Status.APPROVED
    for member in (u1, u2, u3):
        member.refresh_from_db()
        assert member.ban_status == User.BanStatus.NONE
        # Must NOT grant permanent global whitelist exemption!
        assert member.anti_alt_exempt is False
    assert is_users_covered_by_exempt_group([u1.pk, u2.pk, u3.pk], now=now) is True
    assert has_active_soft_restriction(u1.pk, u3.pk, now=now) is False
    assert (
        AccountSanction.objects.filter(
            user=u1, action_type=AccountSanction.ActionType.WARNING, status=AccountSanction.Status.ACTIVE
        ).exists()
        is False
    )
    cluster.refresh_from_db()
    assert cluster.status == AltDetectionCluster.Status.RESTORED_EXEMPT

    # Repeated approval is idempotent no-op.
    assert approve_ban_appeal(appeal, reviewer=admin, now=now) == (False, 0)

    # Rejection flow for u4.
    a4, _ = submit_ban_appeal(u4, AccountBanAppeal.ReasonCategory.OTHER, "please unban", now=now)
    assert reject_ban_appeal(a4, reviewer=admin, resolution_note="证据充分", now=now) is True
    assert a4.status == AccountBanAppeal.Status.REJECTED
    assert reject_ban_appeal(a4, reviewer=admin, now=now) is False
    u4.refresh_from_db()
    assert u4.ban_status == User.BanStatus.PERMANENT


@pytest.mark.django_db
@override_settings(ANTI_ALT_MONITORING_ENABLED=True, ANTI_ALT_AUTO_ENFORCE=True)
def test_restore_cluster_accounts_creates_exempt_group_and_admin_cards_work():
    now = timezone.now()
    admin = _make_user("card_admin", is_staff=True, is_superuser=True)
    u1 = _make_user("cg_u1")
    u2 = _make_user("cg_u2")
    u3 = _make_user("cg_u3", ban_status=User.BanStatus.TEMPORARY, banned_until=now + timedelta(hours=48))
    cluster = AltDetectionCluster.objects.create(
        cluster_key="cg-ck",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        evidence_level=AltDetectionCluster.EvidenceLevel.L2_HIGH,
        confidence_score=90,
        primary_user=u1,
        member_user_ids=[u1.pk, u2.pk, u3.pk],
        banned_alt_user_ids=[u3.pk],
        evidence_summary={"rule_version": "v3.0-dual-axis", "identity_score": 85, "behavior_score": 25},
    )
    sanction = AccountSanction.objects.create(
        user=u3,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="freeze",
        starts_at=now,
        expires_at=now + timedelta(hours=48),
        is_auto=True,
    )
    appeal, _ = submit_ban_appeal(
        u3, AccountBanAppeal.ReasonCategory.SHARED_PC, "school lab", sanction=sanction, now=now
    )

    site = AdminSite()
    appeal_admin = AccountBanAppealAdmin(AccountBanAppeal, site)
    assert "v3.0-dual-axis" in appeal_admin.cluster_evidence_card(appeal)
    assert str(sanction.pk) in appeal_admin.sanction_snapshot_card(appeal)

    req = _attach_admin_req(RequestFactory().post("/"), admin)
    appeal_admin.approve_selected_appeals(req, AccountBanAppeal.objects.filter(pk=appeal.pk))
    appeal.refresh_from_db()
    assert appeal.status == AccountBanAppeal.Status.APPROVED
    assert LogEntry.objects.filter(object_id=str(appeal.pk)).exists()

    # restore_cluster_accounts defaults to pairwise exempt group instead of global anti_alt_exempt.
    u5 = _make_user("rc_u5")
    u6 = _make_user("rc_u6", ban_status=User.BanStatus.PERMANENT)
    c2 = AltDetectionCluster.objects.create(
        cluster_key="rc-ck",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=u5,
        member_user_ids=[u5.pk, u6.pk],
        banned_alt_user_ids=[u6.pk],
    )
    restore_cluster_accounts(c2, admin_user=admin, now=now)
    u5.refresh_from_db()
    u6.refresh_from_db()
    assert u5.anti_alt_exempt is False
    assert u6.anti_alt_exempt is False
    assert is_users_covered_by_exempt_group([u5.pk, u6.pk], now=now) is True

    # Admin registration sanity check for AntiAltExemptGroupAdmin.
    group_admin = AntiAltExemptGroupAdmin(AntiAltExemptGroup, site)
    g = AntiAltExemptGroup.objects.first()
    assert g is not None and group_admin.member_count_display(g) >= 2

    # Ensure enforcer loads active exempt groups cleanly via run_anti_alt_monitor_scan.
    cand = MagicMock(
        member_user_ids=[u5.pk, u6.pk],
        cluster_key="rc-ck",
        auto_enforceable=True,
        recommended_tier="TIER_3_TEMP_FREEZE",
    )
    with patch("accounts.anti_alt.enforcer.detect_alt_clusters", return_value=[cand]):
        summary = run_anti_alt_monitor_scan(now=now)
    assert summary.skipped_exempt_clusters == 1
    assert summary.alts_banned == 0


@pytest.mark.django_db
def test_approve_ban_appeal_skips_active_manual_ban_users():
    now = timezone.now()
    admin = _make_user("mb_admin", is_staff=True, is_superuser=True)
    u_auto = _make_user("mb_auto", ban_status=User.BanStatus.TEMPORARY, banned_until=now + timedelta(hours=48))
    u_manual = _make_user("mb_manual", ban_status=User.BanStatus.PERMANENT)
    u_normal = _make_user("mb_normal")
    cluster = AltDetectionCluster.objects.create(
        cluster_key="mb-ck",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=u_normal,
        member_user_ids=[u_normal.pk, u_auto.pk, u_manual.pk],
        banned_alt_user_ids=[u_auto.pk],
    )
    auto_sanction = AccountSanction.objects.create(
        user=u_auto,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="auto alt freeze",
        starts_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=47),
        is_auto=True,
    )
    manual_sanction = AccountSanction.objects.create(
        user=u_manual,
        action_type=AccountSanction.ActionType.MANUAL_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="manual cheat ban",
        starts_at=now - timedelta(days=2),
        expires_at=None,
        is_auto=False,
        created_by=admin,
    )
    appeal, _ = submit_ban_appeal(
        u_auto, AccountBanAppeal.ReasonCategory.FAMILY_WIFI, "roommates", sanction=auto_sanction, now=now
    )

    ok, restored_count = approve_ban_appeal(appeal, reviewer=admin, resolution_note="误封核实", now=now)
    assert ok is True
    assert restored_count == 1
    assert "跳过活跃手动封禁账号" in appeal.resolution_note
    assert str(u_manual.pk) in appeal.resolution_note

    u_auto.refresh_from_db()
    u_manual.refresh_from_db()
    manual_sanction.refresh_from_db()
    cluster.refresh_from_db()
    assert u_auto.ban_status == User.BanStatus.NONE
    assert u_manual.ban_status == User.BanStatus.PERMANENT
    assert manual_sanction.status == AccountSanction.Status.ACTIVE
    assert cluster.status == AltDetectionCluster.Status.WARNED_FIRST_OFFENSE
    assert is_users_covered_by_exempt_group([u_normal.pk, u_auto.pk], now=now) is True
    assert is_users_covered_by_exempt_group([u_normal.pk, u_manual.pk], now=now) is False

    # Appellant themselves holding active MANUAL_BAN must NOT be unbanned or resolved as approved.
    self_appeal, _ = submit_ban_appeal(
        u_manual, AccountBanAppeal.ReasonCategory.OTHER, "let me out", sanction=manual_sanction, now=now
    )
    ok_self, restored_self = approve_ban_appeal(self_appeal, reviewer=admin, now=now)
    assert ok_self is False
    assert restored_self == 0
    self_appeal.refresh_from_db()
    assert self_appeal.status == AccountBanAppeal.Status.PENDING
    u_manual.refresh_from_db()
    assert u_manual.ban_status == User.BanStatus.PERMANENT


@pytest.mark.django_db
def test_restore_cluster_skips_manual_ban_and_keeps_external_restrictions():
    now = timezone.now()
    admin = _make_user("rcm_admin", is_staff=True, is_superuser=True)
    u_normal = _make_user("rcm_normal")
    u_auto = _make_user("rcm_auto", ban_status=User.BanStatus.TEMPORARY, banned_until=now + timedelta(hours=48))
    u_manual = _make_user("rcm_manual", ban_status=User.BanStatus.PERMANENT)
    u_outsider = _make_user("rcm_outsider")
    cluster = AltDetectionCluster.objects.create(
        cluster_key="rcm-ck",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=u_normal,
        member_user_ids=[u_normal.pk, u_auto.pk, u_manual.pk],
        banned_alt_user_ids=[u_auto.pk],
    )
    AccountSanction.objects.create(
        user=u_auto,
        cluster=cluster,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="auto alt freeze",
        starts_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=47),
        is_auto=True,
    )
    manual_sanction = AccountSanction.objects.create(
        user=u_manual,
        action_type=AccountSanction.ActionType.MANUAL_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="manual ban",
        starts_at=now - timedelta(days=1),
        expires_at=None,
        is_auto=False,
        created_by=admin,
    )
    create_or_renew_soft_restriction(
        user_id_1=u_normal.pk,
        user_id_2=u_auto.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=7,
        now=now,
    )
    create_or_renew_soft_restriction(
        user_id_1=u_auto.pk,
        user_id_2=u_outsider.pk,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        duration_days=7,
        now=now,
    )

    restored_count = restore_cluster_accounts(cluster, admin_user=admin, now=now)
    assert restored_count == 1
    u_auto.refresh_from_db()
    u_manual.refresh_from_db()
    manual_sanction.refresh_from_db()
    cluster.refresh_from_db()
    assert u_auto.ban_status == User.BanStatus.NONE
    assert u_manual.ban_status == User.BanStatus.PERMANENT
    assert manual_sanction.status == AccountSanction.Status.ACTIVE
    assert cluster.status == AltDetectionCluster.Status.WARNED_FIRST_OFFENSE
    assert is_users_covered_by_exempt_group([u_normal.pk, u_auto.pk], now=now) is True
    assert is_users_covered_by_exempt_group([u_normal.pk, u_manual.pk], now=now) is False
    assert has_active_soft_restriction(u_normal.pk, u_auto.pk, "MARKET_BAND_LOCK", now=now) is False
    assert has_active_soft_restriction(u_auto.pk, u_outsider.pk, "MARKET_BAND_LOCK", now=now) is True


@pytest.mark.django_db
def test_stale_appeal_superseded_by_new_cluster_is_refused_and_admin_warns():
    from accounts.admin import AltDetectionClusterAdmin, UserAdmin
    from accounts.anti_alt.appeals import approve_ban_appeal_detailed
    from accounts.anti_alt.sanctions import restore_user_account

    now = timezone.now()
    admin = _make_user("sup_admin", is_staff=True, is_superuser=True)
    u_target = _make_user("sup_target", ban_status=User.BanStatus.TEMPORARY, banned_until=now + timedelta(hours=24))
    u_other = _make_user("sup_other")
    c_old = AltDetectionCluster.objects.create(
        cluster_key="sup-old",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=u_other,
        member_user_ids=[u_other.pk, u_target.pk],
    )
    s_old = AccountSanction.objects.create(
        user=u_target,
        cluster=c_old,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="old freeze",
        starts_at=now - timedelta(hours=2),
        expires_at=now + timedelta(hours=22),
        is_auto=True,
    )
    appeal, _ = submit_ban_appeal(u_target, AccountBanAppeal.ReasonCategory.FAMILY_WIFI, "old", sanction=s_old, now=now)

    # Old sanction expires and a newer cluster C permanently bans u_target.
    AccountSanction.objects.filter(pk=s_old.pk).update(status=AccountSanction.Status.EXPIRED)
    c_new = AltDetectionCluster.objects.create(
        cluster_key="sup-new",
        status=AltDetectionCluster.Status.ENFORCED_REPEAT,
        primary_user=u_other,
        member_user_ids=[u_other.pk, u_target.pk],
    )
    s_new = AccountSanction.objects.create(
        user=u_target,
        cluster=c_new,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="new cluster ban",
        starts_at=now - timedelta(minutes=10),
        is_auto=True,
    )
    ok, count, outcome = approve_ban_appeal_detailed(appeal, reviewer=admin, now=now)
    assert ok is False and count == 0 and outcome == "superseded_by_other_ban"
    s_new.refresh_from_db()
    assert s_new.status == AccountSanction.Status.ACTIVE

    # Admin actions emit accurate WARNING/LogEntry when blocked by MANUAL_BAN.
    u_man = _make_user("sup_man", ban_status=User.BanStatus.PERMANENT)
    s_man = AccountSanction.objects.create(
        user=u_man,
        action_type=AccountSanction.ActionType.MANUAL_BAN,
        status=AccountSanction.Status.ACTIVE,
        reason="manual",
        starts_at=now - timedelta(days=1),
        is_auto=False,
        created_by=admin,
    )
    a_man, _ = submit_ban_appeal(u_man, AccountBanAppeal.ReasonCategory.OTHER, "please", sanction=s_man, now=now)
    site = AdminSite()
    appeal_admin = AccountBanAppealAdmin(AccountBanAppeal, site)
    req_app = _attach_admin_req(RequestFactory().post("/"), admin)
    appeal_admin.approve_selected_appeals(req_app, AccountBanAppeal.objects.filter(pk=a_man.pk))
    msgs = list(req_app._messages)
    assert any("活跃手动封禁" in str(m) for m in msgs)

    c_man = AltDetectionCluster.objects.create(
        cluster_key="sup-cman",
        status=AltDetectionCluster.Status.WARNED_FIRST_OFFENSE,
        primary_user=u_other,
        member_user_ids=[u_other.pk, u_man.pk],
    )
    cluster_admin = AltDetectionClusterAdmin(AltDetectionCluster, site)
    req_cl = _attach_admin_req(RequestFactory().post("/"), admin)
    cluster_admin.restore_selected_clusters(req_cl, AltDetectionCluster.objects.filter(pk=c_man.pk))
    latest_log = LogEntry.objects.filter(object_id=str(c_man.pk)).order_by("-id").first()
    assert latest_log is not None and "未标记团伙豁免" in latest_log.change_message

    # restore_user_account returns True when mutating warnings/exempt on an unbanned account.
    u_unbanned = _make_user("sup_unbanned")
    UserModel.objects.filter(pk=u_unbanned.pk).update(anti_alt_warning_count=1, anti_alt_last_warned_at=now)
    assert restore_user_account(u_unbanned, grant_exempt=False, clear_warnings=False, now=now) is False
    user_admin = UserAdmin(User, site)
    req_u = _attach_admin_req(
        RequestFactory().post("/", {"restore_note": "clear warn", "grant_exempt": "on", "clear_warnings": "on"}),
        admin,
    )
    before_logs = LogEntry.objects.count()
    user_admin.restore_account_view(req_u, user_id=u_unbanned.pk)
    assert LogEntry.objects.count() == before_logs + 1
