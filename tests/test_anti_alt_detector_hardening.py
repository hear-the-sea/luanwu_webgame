from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from accounts.anti_alt.detector import (
    _analyze_ip_temporal_patterns,
    _EventRow,
    _load_behavioral_signals,
    _UserSnapshot,
    detect_alt_clusters,
)
from accounts.anti_alt.enforcer import run_anti_alt_monitor_scan
from accounts.anti_alt.telemetry import hash_telemetry_value, upsert_access_signal
from accounts.models import AltDetectionCluster, UserAccessEvent
from gameplay.models import BotProfile, Manor
from gameplay.services.manor.core import ensure_manor

User = get_user_model()


def _create_user(
    username: str,
    email: str,
    *,
    days_ago: float = 15.0,
    prestige_spent: int = 0,
    prestige: int = 0,
    is_active: bool = True,
    anti_alt_exempt: bool = False,
    ban_status: str = User.BanStatus.NONE,
):
    user = User.objects.create_user(
        username=username,
        email=email,
        password="StrongPass123!",
        is_active=is_active,
        email_verified=True,
    )
    joined_at = timezone.now() - timedelta(days=days_ago)
    User.objects.filter(pk=user.pk).update(
        date_joined=joined_at,
        anti_alt_exempt=anti_alt_exempt,
        ban_status=ban_status,
        banned_until=(timezone.now() + timedelta(days=3)) if ban_status == User.BanStatus.TEMPORARY else None,
    )
    user.refresh_from_db()
    manor = ensure_manor(user)
    if prestige_spent or prestige:
        Manor.objects.filter(pk=manor.pk).update(
            prestige_silver_spent=prestige_spent,
            prestige=prestige,
        )
    return user


def _record_access(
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


@pytest.mark.django_db
def test_excluded_inactive_exempt_and_temp_banned_users_leave_graph():
    now = timezone.now()

    # Exempt hub B bridges innocent A, C, D who share nothing directly with each other.
    hub = _create_user("hub-exempt", "hub@example.com", anti_alt_exempt=True)
    user_a = _create_user("innocent-a", "ia@example.com", days_ago=20, prestige_spent=10000)
    user_c = _create_user("innocent-c", "ic@example.com", days_ago=15, prestige_spent=5000)
    user_d = _create_user("innocent-d", "id@example.com", days_ago=5, prestige_spent=1000)

    for idx, peer in enumerate((user_a, user_c, user_d)):
        dev = f"d{idx}" * 16
        ip = f"198.51.100.{10 + idx}"
        _record_access(hub, ip=ip, device_raw=dev, created_at=now - timedelta(minutes=30 - idx * 2))
        _record_access(peer, ip=ip, device_raw=dev, created_at=now - timedelta(minutes=29 - idx * 2))

    # Inactive and temporary-banned accounts sharing a device with 2 normal accounts must not push count > 2.
    norm1 = _create_user("norm-1", "n1@example.com", days_ago=25, prestige_spent=8000)
    norm2 = _create_user("norm-2", "n2@example.com", days_ago=20, prestige_spent=6000)
    inactive_u = _create_user("inactive-u", "inact@example.com", is_active=False)
    temp_banned_u = _create_user("temp-ban-u", "tban@example.com", ban_status=User.BanStatus.TEMPORARY)
    for idx, u in enumerate((norm1, norm2, inactive_u, temp_banned_u)):
        _record_access(u, ip="198.51.100.50", device_raw="f1" * 16, created_at=now - timedelta(minutes=10 - idx))

    assert detect_alt_clusters(now=now) == []
    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0


@pytest.mark.django_db
def test_load_bot_user_ids_failure_is_fail_closed(monkeypatch):
    now = timezone.now()
    u1 = _create_user("fc-u1", "fc1@example.com")
    u2 = _create_user("fc-u2", "fc2@example.com")
    u3 = _create_user("fc-u3", "fc3@example.com")
    for idx, u in enumerate((u1, u2, u3)):
        _record_access(u, ip="198.51.100.60", device_raw="a0" * 16, created_at=now - timedelta(minutes=idx + 1))

    def _boom(*args, **kwargs):
        raise RuntimeError("bot table unavailable")

    monkeypatch.setattr(BotProfile.objects, "values_list", _boom)
    with pytest.raises(RuntimeError, match="bot table unavailable"):
        detect_alt_clusters(now=now)


def test_concurrent_pairs_by_ip_does_not_combine_buckets_across_ips():
    base = timezone.now().replace(minute=0, second=0, microsecond=0)
    events_by_ip = {}
    for offset_idx, ip in enumerate(("198.51.100.1", "198.51.100.2", "198.51.100.3")):
        slot = base + timedelta(minutes=offset_idx * 10)
        events_by_ip[ip] = [
            _EventRow(
                1, UserAccessEvent.EventType.ACTIVE_SLICE, ip, "198.51.100.0/24", "", "", "", "s1", False, True, slot
            ),
            _EventRow(
                2,
                UserAccessEvent.EventType.ACTIVE_SLICE,
                ip,
                "198.51.100.0/24",
                "",
                "",
                "",
                "s2",
                False,
                True,
                slot + timedelta(seconds=30),
            ),
        ]

    _serial, pair_counts, ip_pair_counts, ip_users = _analyze_ip_temporal_patterns(events_by_ip)
    assert pair_counts[(1, 2)] == 3
    assert ip_pair_counts == {}
    assert ip_users == {}


@pytest.mark.django_db
def test_three_account_concurrent_heartbeats_cannot_poison_public_ip():
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    ip = "198.51.100.77"
    # 3 colluding accounts with distinct stable_fp interleave heartbeats across 4 distinct 5-minute buckets.
    poisoners = [_create_user(f"poi-{i}", f"poi{i}@example.com", days_ago=20) for i in range(3)]
    for bucket in range(4):
        slot = now - timedelta(minutes=bucket * 5 + 5)
        for idx, u in enumerate(poisoners):
            _record_access(
                u,
                ip=ip,
                device_raw=f"p{idx}" * 16,
                exact_raw=f"pe{idx}" * 10 + "00",
                stable_raw=f"ps{idx}" * 10 + "00",
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot + timedelta(seconds=idx * 20),
            )

    # 3 farm accounts share the same PC exact_fp/stable_fp on the same IP (total distinct stable_fp = 4 < 6).
    farm_main = _create_user("farm-m", "fm@example.com", days_ago=20, prestige_spent=20000)
    farm_a1 = _create_user("farm-1", "f1@example.com", days_ago=15, prestige_spent=2000)
    farm_a2 = _create_user("farm-2", "f2@example.com", days_ago=2, prestige_spent=100)
    _record_access(
        farm_main,
        ip=ip,
        device_raw="aa" * 16,
        exact_raw="ef" * 16,
        stable_raw="sf" * 16,
        has_cookie=True,
        created_at=now - timedelta(hours=4),
    )
    _record_access(
        farm_a1,
        ip=ip,
        device_raw="aa" * 16,
        exact_raw="ef" * 16,
        stable_raw="sf" * 16,
        has_cookie=True,
        created_at=now - timedelta(hours=3),
    )
    _record_access(
        farm_a2,
        ip=ip,
        device_raw="bb" * 16,
        exact_raw="ef" * 16,
        stable_raw="sf" * 16,
        has_cookie=False,
        created_at=now - timedelta(hours=2),
    )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert set(clusters[0].member_user_ids) == {farm_main.pk, farm_a1.pk, farm_a2.pk}
    assert clusters[0].auto_enforceable is True


@pytest.mark.django_db
def test_zero_js_cookieless_bots_cannot_poison_public_ip():
    now = timezone.now()
    ip = "198.51.100.88"
    # 6 zero-JS bots send no stable_fp and fresh random device cookies.
    for i in range(6):
        bot = _create_user(f"zbot-{i}", f"zbot{i}@example.com", days_ago=20)
        _record_access(
            bot,
            ip=ip,
            device_raw=f"b{i:02x}" + "0" * 29,
            has_cookie=False,
            created_at=now - timedelta(hours=5, minutes=i),
        )

    # 3 real farm accounts on the same IP share 1 PC fingerprint (distinct stable_fp = 1 < 6).
    m = _create_user("zf-m", "zfm@example.com", days_ago=20, prestige_spent=20000)
    a1 = _create_user("zf-1", "zf1@example.com", days_ago=15, prestige_spent=3000)
    a2 = _create_user("zf-2", "zf2@example.com", days_ago=2, prestige_spent=100)
    _record_access(
        m, ip=ip, device_raw="11" * 16, exact_raw="ee" * 16, stable_raw="ss" * 16, created_at=now - timedelta(hours=3)
    )
    _record_access(
        a1, ip=ip, device_raw="11" * 16, exact_raw="ee" * 16, stable_raw="ss" * 16, created_at=now - timedelta(hours=2)
    )
    _record_access(
        a2,
        ip=ip,
        device_raw="22" * 16,
        exact_raw="ee" * 16,
        stable_raw="ss" * 16,
        has_cookie=False,
        created_at=now - timedelta(hours=1),
    )

    clusters = detect_alt_clusters(now=now)
    farm_clusters = [c for c in clusters if set(c.member_user_ids) == {m.pk, a1.pk, a2.pk}]
    assert len(farm_clusters) == 1
    assert farm_clusters[0].auto_enforceable is True


@pytest.mark.django_db
def test_transitive_three_node_chain_downgraded_to_watch():
    now = timezone.now()
    user_a = _create_user("ch-a", "cha@example.com", days_ago=20, prestige_spent=15000)
    user_b = _create_user("ch-b", "chb@example.com", days_ago=15, prestige_spent=5000)
    user_c = _create_user("ch-c", "chc@example.com", days_ago=5, prestige_spent=500)

    # A-B share PC1, B-C share PC2, A-C share zero signals.
    _record_access(user_a, ip="198.51.100.11", device_raw="11" * 16, created_at=now - timedelta(minutes=20))
    _record_access(user_b, ip="198.51.100.11", device_raw="11" * 16, created_at=now - timedelta(minutes=18))
    _record_access(user_b, ip="198.51.100.12", device_raw="22" * 16, created_at=now - timedelta(minutes=10))
    _record_access(user_c, ip="198.51.100.12", device_raw="22" * 16, created_at=now - timedelta(minutes=8))

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert cluster.auto_enforceable is False
    assert cluster.evidence_summary["downgraded_reason"] == "low_edge_density_chain"
    assert cluster.evidence_summary["edge_density"] == pytest.approx(2 / 3, abs=1e-4)
    assert cluster.evidence_summary["min_node_degree"] == 1

    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0


@pytest.mark.django_db
def test_four_node_cycle_and_leaf_bridge_downgraded_while_diamond_enforced():
    now = timezone.now()

    # Case A: 4-node cycle (density = 4/6 = 0.6667 < 0.67) -> downgraded to L3_WATCH.
    cyc = [_create_user(f"cyc-{i}", f"cyc{i}@example.com", days_ago=20 - i) for i in range(4)]
    for i in range(4):
        dev = f"c{i}" * 16
        ip = f"198.51.101.{10 + i}"
        _record_access(cyc[i], ip=ip, device_raw=dev, created_at=now - timedelta(minutes=30 - i))
        _record_access(cyc[(i + 1) % 4], ip=ip, device_raw=dev, created_at=now - timedelta(minutes=29 - i))

    # Case B: 4-node diamond (density = 5/6 = 0.8333 >= 0.67, min_degree = 2) -> auto-enforced.
    dia = [_create_user(f"dia-{i}", f"dia{i}@example.com", days_ago=20 - i) for i in range(4)]
    diamond_edges = [(0, 1), (0, 2), (0, 3), (1, 2), (2, 3)]
    for idx, (u_idx, v_idx) in enumerate(diamond_edges):
        dev = f"d{idx}" * 16
        ip = f"198.51.102.{10 + idx}"
        _record_access(dia[u_idx], ip=ip, device_raw=dev, created_at=now - timedelta(minutes=25 - idx))
        _record_access(dia[v_idx], ip=ip, device_raw=dev, created_at=now - timedelta(minutes=24 - idx))

    # Case C: 4-clique + 1 pendant leaf (density = 7/10 = 0.70 >= 0.67, min_degree = 1 < 2) -> downgraded.
    leaf_group = [_create_user(f"lf-{i}", f"lf{i}@example.com", days_ago=20 - i) for i in range(5)]
    for u in leaf_group[:4]:
        _record_access(u, ip="198.51.103.10", device_raw="e0" * 16, created_at=now - timedelta(minutes=15))
    _record_access(leaf_group[3], ip="198.51.103.11", device_raw="e1" * 16, created_at=now - timedelta(minutes=10))
    _record_access(leaf_group[4], ip="198.51.103.11", device_raw="e1" * 16, created_at=now - timedelta(minutes=9))

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}

    cyc_c = by_members[frozenset(u.pk for u in cyc)]
    assert cyc_c.auto_enforceable is False
    assert cyc_c.evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert cyc_c.evidence_summary["downgraded_reason"] == "low_edge_density_chain"

    dia_c = by_members[frozenset(u.pk for u in dia)]
    assert dia_c.auto_enforceable is True
    assert dia_c.evidence_level == AltDetectionCluster.EvidenceLevel.L1_HARD

    lf_c = by_members[frozenset(u.pk for u in leaf_group)]
    assert lf_c.auto_enforceable is False
    assert lf_c.evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert lf_c.evidence_summary["min_node_degree"] == 1
    assert lf_c.evidence_summary["downgraded_reason"] == "low_edge_density_chain"


@pytest.mark.django_db
def test_both_mobile_only_l2_high_downgraded_to_watch_but_s1_still_enforced():
    now = timezone.now()
    # Part 1: 3 mobile-only users on identical phone exact_fp + non-public IP, no S0/S1, triangle >= 90.
    m1 = _create_user("mob-1", "m1@example.com", days_ago=10, prestige_spent=5_000_000)
    m2 = _create_user("mob-2", "m2@example.com", days_ago=10, prestige_spent=100_000)
    m3 = _create_user("mob-3", "m3@example.com", days_ago=10, prestige_spent=100_000)
    # Interleave logins within 15m so every pair gets serial_count >= 1 (m1-m2, m2-m3, m3-m1) + S2c + S5(reg<=24h).
    # Scores: (m1,m2)=45+20+15+20=100, (m2,m3)=100, (m1,m3)=100 -> full triangle L2_HIGH before downgrade!
    seq = [(m1, "a1"), (m2, "a2"), (m3, "a3"), (m1, "a1")]
    for idx, (u, d_prefix) in enumerate(seq):
        _record_access(
            u,
            ip="198.51.104.10",
            device_raw=d_prefix * 16,
            exact_raw="ab" * 16,
            stable_raw="cd" * 16,
            is_mobile=True,
            has_cookie=False,
            created_at=now - timedelta(minutes=30 - idx * 5),
        )

    # Part 2: 3 mobile-only users sharing persistent device cookie (S1 L1_HARD) -> still auto-enforced.
    s1_users = [_create_user(f"ms1-{i}", f"ms1_{i}@example.com", days_ago=15 - i) for i in range(3)]
    for idx, u in enumerate(s1_users):
        _record_access(
            u,
            ip="198.51.104.20",
            device_raw="77" * 16,
            is_mobile=True,
            created_at=now - timedelta(minutes=10 - idx),
        )

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}

    mob_c = by_members[frozenset({m1.pk, m2.pk, m3.pk})]
    assert mob_c.evidence_level == AltDetectionCluster.EvidenceLevel.L3_WATCH
    assert mob_c.auto_enforceable is False
    assert mob_c.evidence_summary["both_mobile_only"] is True
    assert mob_c.evidence_summary["downgraded_reason"] == "both_mobile_only"
    assert mob_c.confidence_score >= 90

    s1_c = by_members[frozenset(u.pk for u in s1_users)]
    assert s1_c.evidence_level == AltDetectionCluster.EvidenceLevel.L1_HARD
    assert s1_c.auto_enforceable is True
    assert s1_c.evidence_summary["both_mobile_only"] is False


@pytest.mark.django_db
def test_cybercafe_shared_local_token_with_ten_users_on_public_ip_is_downgraded():
    now = timezone.now()
    ip = "203.0.113.200"
    cafe_users = [
        _create_user(f"cafe-{i}", f"visitor_{chr(97 + i)}_pc@example.com", days_ago=25 - i) for i in range(10)
    ]
    for idx, u in enumerate(cafe_users):
        _record_access(
            u,
            ip=ip,
            device_raw="cc" * 16,
            local_raw="shared_cafe_local_token_01",
            exact_raw=f"ce{idx:02x}" + "0" * 28,
            stable_raw=f"cs{idx:02x}" + "0" * 28,
            created_at=now - timedelta(hours=idx + 1),
        )

    clusters = detect_alt_clusters(now=now)
    assert clusters == []
    summary = run_anti_alt_monitor_scan(now=now)
    assert summary.alts_banned == 0


@pytest.mark.django_db
def test_audit_metadata_shield_wording_and_warning_logs(caplog, monkeypatch):
    now = timezone.now()
    u1 = _create_user("aud-1", "aud1@example.com", days_ago=20, prestige_spent=20000)
    u2 = _create_user("aud-2", "aud2@example.com", days_ago=15, prestige_spent=5000)
    u3 = _create_user("aud-3", "aud3@example.com", days_ago=5, prestige_spent=100)
    for idx, u in enumerate((u1, u2, u3)):
        _record_access(u, ip="198.51.105.10", device_raw="88" * 16, created_at=now - timedelta(minutes=10 - idx))

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    meta = clusters[0].evidence_summary
    assert meta["rule_version"] == "v3.0-dual-axis"
    assert meta["min_edge_score"] == 95
    assert meta["avg_edge_score"] == 95
    assert clusters[0].confidence_score == meta["avg_edge_score"]
    assert meta["edge_density"] == 1.0
    assert meta["min_node_degree"] == 2
    assert isinstance(meta["thresholds"], dict)
    assert meta["thresholds"]["trio_min_edge_density"] == 1.0

    # Verify S6_SHIELD wording reflects 5-minute buckets instead of minutes.
    # S2(75) + S2c(15) + S5(same_guild+asymmetry 15 + matching_email_stem 20 = 35) - S6_SHIELD(45) = 80 >= 70.
    from guilds.models import Guild, GuildMember

    s_main = _create_user("shw-a", "hero01@qq.com", days_ago=10, prestige_spent=5_000_000)
    s_b = _create_user("shw-b", "hero02@qq.com", days_ago=10, prestige_spent=100_000)
    s_c = _create_user("shw-c", "hero03@qq.com", days_ago=10, prestige_spent=100_000)
    guild = Guild.objects.create(name="防刷测试帮", founder=s_main)
    for member in (s_main, s_b, s_c):
        GuildMember.objects.create(guild=guild, user=member, is_active=True)
    for bucket_offset in (0, 6):
        slot = now - timedelta(minutes=bucket_offset + 5)
        for idx, u in enumerate((s_main, s_b, s_c)):
            _record_access(
                u,
                ip="198.51.105.30",
                device_raw=f"h{idx}" * 16,
                exact_raw="ee" * 16,
                stable_raw=f"hs{idx}" * 10 + "00",
                has_cookie=False,
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot + timedelta(seconds=idx * 2),
            )
    shield_clusters = [c for c in detect_alt_clusters(now=now) if set(c.member_user_ids) == {s_main.pk, s_b.pk, s_c.pk}]
    assert len(shield_clusters) == 1
    all_reasons = [r for ev in shield_clusters[0].pair_evidences for r in ev.reasons]
    assert any("5分钟时间桶" in r for r in all_reasons)

    # Check _load_behavioral_signals emits WARNING with exception type name.
    def _guild_boom(*args, **kwargs):
        raise ValueError("guild schema mismatch")

    monkeypatch.setattr(GuildMember.objects, "filter", _guild_boom)
    snaps = {
        u1.pk: _UserSnapshot(
            u1.pk, u1.username, u1.email or "", "", u1.date_joined, False, 0, None, manor_id=u1.manor.pk
        ),
        u2.pk: _UserSnapshot(
            u2.pk, u2.username, u2.email or "", "", u2.date_joined, False, 0, None, manor_id=u2.manor.pk
        ),
    }
    with caplog.at_level(logging.WARNING, logger="accounts.anti_alt.detector"):
        _load_behavioral_signals({(u1.pk, u2.pk)}, snaps, now - timedelta(days=30))
    assert any(rec.levelno == logging.WARNING and "ValueError" in rec.getMessage() for rec in caplog.records)
