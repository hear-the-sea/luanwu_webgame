from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from accounts.anti_alt.detector import (
    TIER_0_WATCH,
    TIER_2_SOFT_ISOLATE,
    TIER_3_TEMP_FREEZE,
    TIER_4_BAN,
    _analyze_cross_ip_behavioral_patterns,
    _EventRow,
    _time_decay_weight,
    detect_alt_clusters,
)
from accounts.anti_alt.telemetry import hash_telemetry_value, upsert_access_signal
from accounts.models import UserAccessEvent
from gameplay.models import Manor
from gameplay.services.manor.core import ensure_manor
from trade.services.market_risk import (
    CLASSIFICATION_ALT_FEEDING,
    CLASSIFICATION_MENTOR_GIFT,
    CLASSIFICATION_NEUTRAL,
    PairMarketRiskSummary,
)

User = get_user_model()


def _create_user(username: str, email: str, *, days_ago: float = 20.0, prestige_spent: int = 0):
    user = User.objects.create_user(
        username=username,
        email=email,
        password="StrongPass123!",
        is_active=True,
        email_verified=True,
    )
    User.objects.filter(pk=user.pk).update(date_joined=timezone.now() - timedelta(days=days_ago))
    user.refresh_from_db()
    manor = ensure_manor(user)
    if prestige_spent:
        Manor.objects.filter(pk=manor.pk).update(prestige_silver_spent=prestige_spent)
    return user


def _record_access(
    user,
    *,
    ip: str,
    device_raw: str = "",
    exact_raw: str = "",
    stable_raw: str = "",
    is_mobile: bool = False,
    event_type: str = UserAccessEvent.EventType.LOGIN,
    created_at=None,
):
    ts = created_at or timezone.now()
    dev_h = hash_telemetry_value("device_did", device_raw) if device_raw else ""
    efp_h = hash_telemetry_value("exact_fp", exact_raw) if exact_raw else ""
    sfp_h = hash_telemetry_value("stable_fp", stable_raw) if stable_raw else ""
    UserAccessEvent.objects.create(
        user=user,
        event_type=event_type,
        ip_address=ip,
        ip_prefix=f"{ip.rsplit('.', 1)[0]}.0/24" if "." in ip else "",
        device_token_hash=dev_h,
        exact_fp_hash=efp_h,
        stable_fp_hash=sfp_h,
        is_mobile=is_mobile,
        has_device_cookie=bool(device_raw),
        created_at=ts,
    )
    upsert_access_signal(
        user_id=int(user.pk),
        ip_address=ip,
        device_token_hash=dev_h,
        exact_fp_hash=efp_h,
        stable_fp_hash=sfp_h,
        is_mobile=is_mobile,
        event_type=event_type,
        seen_at=ts,
    )


def test_time_decay_weight_half_life_and_floor():
    now = timezone.now()
    assert _time_decay_weight(now, current=now) == pytest.approx(1.0, abs=1e-4)
    assert _time_decay_weight(now - timedelta(days=2, hours=5), current=now) == pytest.approx(1.0, abs=1e-4)
    assert _time_decay_weight(now - timedelta(days=7), current=now) == pytest.approx(1.0, abs=1e-4)
    assert _time_decay_weight(now - timedelta(days=21), current=now) == pytest.approx(0.5, abs=1e-4)
    assert _time_decay_weight(now - timedelta(days=30), current=now) == pytest.approx(0.35, abs=1e-4)


def test_cross_ip_focus_handoff_and_sync_rhythm_detection():
    base = timezone.now().replace(minute=0, second=0, microsecond=0)
    all_events: list[_EventRow] = []
    for idx in range(3):
        slot = base + timedelta(minutes=idx * 10)
        all_events.append(
            _EventRow(
                1,
                UserAccessEvent.EventType.FOCUS_SWITCH,
                "198.51.100.1",
                "198.51.100.0/24",
                "",
                "",
                "",
                "s1",
                False,
                True,
                slot,
            )
        )
        all_events.append(
            _EventRow(
                2,
                UserAccessEvent.EventType.LOGIN,
                "203.0.113.2",
                "203.0.113.0/24",
                "",
                "",
                "",
                "s2",
                True,
                True,
                slot + timedelta(seconds=60),
            )
        )
        # Empty IP rows must never be counted as cross-IP handoffs or sync rhythm.
        all_events.append(
            _EventRow(
                3, UserAccessEvent.EventType.LOGIN, "", "", "", "", "", "s3", False, True, slot + timedelta(seconds=90)
            )
        )

    handoffs, sync_buckets = _analyze_cross_ip_behavioral_patterns(all_events)
    assert handoffs[(1, 2)] == 3
    assert sync_buckets[(1, 2)] == 3
    assert (1, 3) not in handoffs and (2, 3) not in handoffs
    assert (1, 3) not in sync_buckets and (2, 3) not in sync_buckets


@pytest.mark.django_db
def test_dual_axis_tier3_vs_tier4_and_decay_behavior():
    now = timezone.now()
    # Pure recent S1 triangle without behavior -> TIER_3_TEMP_FREEZE
    u1 = _create_user("t3-a", "t3a@example.com", days_ago=20, prestige_spent=5000)
    u2 = _create_user("t3-b", "t3b@example.com", days_ago=15, prestige_spent=4000)
    u3 = _create_user("t3-c", "t3c@example.com", days_ago=10, prestige_spent=3000)
    for idx, u in enumerate((u1, u2, u3)):
        _record_access(u, ip="198.51.100.10", device_raw="11" * 16, created_at=now - timedelta(minutes=10 - idx))

    # Recent S1 triangle with sequential email stem (+20) and same-guild asymmetry (+15) -> B=35>=25 -> TIER_4_BAN
    from guilds.models import Guild, GuildMember

    b1 = _create_user("t4-a", "farmalpha01@qq.com", days_ago=10, prestige_spent=5_000_000)
    b2 = _create_user("t4-b", "farmalpha02@qq.com", days_ago=10, prestige_spent=100_000)
    b3 = _create_user("t4-c", "farmalpha03@qq.com", days_ago=10, prestige_spent=100_000)
    guild = Guild.objects.create(name="双轴测试帮", founder=b1)
    for member in (b1, b2, b3):
        GuildMember.objects.create(guild=guild, user=member, is_active=True)
    for idx, u in enumerate((b1, b2, b3)):
        _record_access(u, ip="198.51.100.20", device_raw="22" * 16, created_at=now - timedelta(minutes=10 - idx))

    # Stale S1 shared device 25 days ago decays (95 * 0.35 = 33 < 70) -> NOT flagged
    s1 = _create_user("dec-a", "deca@example.com", days_ago=40)
    s2 = _create_user("dec-b", "decb@example.com", days_ago=35)
    s3 = _create_user("dec-c", "decc@example.com", days_ago=30)
    for idx, u in enumerate((s1, s2, s3)):
        _record_access(u, ip="198.51.100.30", device_raw="33" * 16, created_at=now - timedelta(days=25, minutes=idx))

    # S0 canonical email match 25 days ago is NEVER decayed -> TIER_3_TEMP_FREEZE
    e1 = _create_user("s0-a", "player.one@gmail.com", days_ago=40)
    e2 = _create_user("s0-b", "playerone+alt1@gmail.com", days_ago=35)
    e3 = _create_user("s0-c", "p.layer.one+alt2@googlemail.com", days_ago=30)
    for idx, u in enumerate((e1, e2, e3)):
        _record_access(u, ip=f"198.51.100.{40 + idx}", device_raw=f"e{idx}" * 16, created_at=now - timedelta(days=25))

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}

    c_t3 = by_members[frozenset({u1.pk, u2.pk, u3.pk})]
    assert c_t3.recommended_tier == TIER_3_TEMP_FREEZE
    assert c_t3.tier == TIER_3_TEMP_FREEZE
    assert c_t3.evidence_summary["rule_version"] == "v3.0-dual-axis"

    c_t4 = by_members[frozenset({b1.pk, b2.pk, b3.pk})]
    assert c_t4.recommended_tier == TIER_4_BAN
    assert c_t4.behavior_score >= 25

    assert frozenset({s1.pk, s2.pk, s3.pk}) not in by_members

    c_s0 = by_members[frozenset({e1.pk, e2.pk, e3.pk})]
    assert c_s0.identity_score == 100
    assert c_s0.recommended_tier == TIER_3_TEMP_FREEZE


@pytest.mark.django_db
def test_mentor_gift_filtered_and_cross_ip_alt_feeding_triggers_tier2_soft_isolate(monkeypatch):
    now = timezone.now()

    # Family/mentor group on rotating home IPs with concurrent active slices + mentor_gift -> NOT penalized!
    mentor = _create_user("mg-m", "mg_mentor@example.com", days_ago=40, prestige_spent=20_000_000)
    mentee1 = _create_user("mg-1", "mg_one@example.com", days_ago=5, prestige_spent=500)
    mentee2 = _create_user("mg-2", "mg_two@example.com", days_ago=4, prestige_spent=500)
    for ip, day_offset in (("198.51.101.1", 10), ("198.51.101.2", 5), ("198.51.101.3", 1)):
        base = now - timedelta(days=day_offset)
        for slot_m in (0, 5):
            slot = base + timedelta(minutes=slot_m)
            for idx, (u, dev, sfp) in enumerate(
                (
                    (mentor, "m1" * 16, "ms1" * 10 + "00"),
                    (mentee1, "m2" * 16, "ms2" * 10 + "00"),
                    (mentee2, "m3" * 16, "ms3" * 10 + "00"),
                )
            ):
                _record_access(
                    u,
                    ip=ip,
                    device_raw=dev,
                    stable_raw=sfp,
                    event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                    created_at=slot + timedelta(seconds=idx * 20),
                )

    # Pure cross-IP alt_feeding ring (zero shared IP/device/FP)
    af1 = _create_user("af-1", "af_one@example.com", days_ago=30, prestige_spent=50_000_000)
    af2 = _create_user("af-2", "af_two@example.com", days_ago=25, prestige_spent=1_000)
    af3 = _create_user("af-3", "af_three@example.com", days_ago=20, prestige_spent=1_000)
    for idx, u in enumerate((af1, af2, af3)):
        _record_access(
            u,
            ip=f"203.0.113.{50 + idx}",
            device_raw=f"a{idx}" * 16,
            exact_raw=f"ae{idx}" * 10 + "00",
            stable_raw=f"as{idx}" * 10 + "00",
            created_at=now - timedelta(hours=idx + 1),
        )

    af_pairs = {
        tuple(sorted((af1.pk, af2.pk))),
        tuple(sorted((af1.pk, af3.pk))),
        tuple(sorted((af2.pk, af3.pk))),
    }
    mg_pairs = {
        tuple(sorted((mentor.pk, mentee1.pk))),
        tuple(sorted((mentor.pk, mentee2.pk))),
    }

    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod

    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: set(af_pairs))

    def _fake_analyze(candidate_pairs, since, user_profiles=None, *, now=None):
        out = {}
        for pair in candidate_pairs:
            if pair in mg_pairs:
                out[pair] = PairMarketRiskSummary(
                    total_trades=2,
                    high_deviation_trades=2,
                    mentor_gift_trades=2,
                    classification=CLASSIFICATION_MENTOR_GIFT,
                )
            elif pair in af_pairs:
                out[pair] = PairMarketRiskSummary(
                    total_trades=3,
                    high_deviation_trades=3,
                    suspicious_feeding_trades=3,
                    has_round_trip_or_cycle=True,
                    fan_in_sender_count=2,
                    classification=CLASSIFICATION_ALT_FEEDING,
                )
            else:
                out[pair] = PairMarketRiskSummary(total_trades=2, classification=CLASSIFICATION_NEUTRAL)
        return out

    monkeypatch.setattr(market_risk_mod, "analyze_pair_market_risk", _fake_analyze)

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}

    # Mentor gift + concurrent family group stays completely shielded (not promoted to auto ban).
    mg_key = frozenset({mentor.pk, mentee1.pk, mentee2.pk})
    if mg_key in by_members:
        assert by_members[mg_key].recommended_tier == TIER_0_WATCH
        assert by_members[mg_key].mentor_gift_filtered is True
        assert by_members[mg_key].auto_enforceable is False

    # Cross-IP alt_feeding ring enters TIER_2_SOFT_ISOLATE without any identity overlap.
    af_c = by_members[frozenset({af1.pk, af2.pk, af3.pk})]
    assert af_c.identity_score == 0
    assert af_c.behavior_score >= 35
    assert af_c.recommended_tier == TIER_2_SOFT_ISOLATE
    assert af_c.auto_enforceable is False


@pytest.mark.django_db
def test_two_person_cross_ip_alt_feeding_soft_isolates_while_normal_pair_stays_clear(monkeypatch):
    now = timezone.now()
    # Compliant 2-account pair sharing device + same guild asymmetry + reg within 24h (NO alt_feeding).
    c1 = _create_user("ok2-a", "ok2a@example.com", days_ago=10, prestige_spent=5_000_000)
    c2 = _create_user("ok2-b", "ok2b@example.com", days_ago=10, prestige_spent=100_000)
    from guilds.models import Guild, GuildMember

    g = Guild.objects.create(name="双号正常帮", founder=c1)
    GuildMember.objects.create(guild=g, user=c1, is_active=True)
    GuildMember.objects.create(guild=g, user=c2, is_active=True)
    _record_access(c1, ip="198.51.102.1", device_raw="12" * 16, created_at=now - timedelta(minutes=10))
    _record_access(c2, ip="198.51.102.1", device_raw="12" * 16, created_at=now - timedelta(minutes=8))

    # 2-account pure cross-IP alt_feeding pair (behavior_score >= 35, zero shared IP/device/FP).
    f1 = _create_user("af2-a", "af2a@example.com", days_ago=30, prestige_spent=20_000_000)
    f2 = _create_user("af2-b", "af2b@example.com", days_ago=2, prestige_spent=500)
    _record_access(
        f1,
        ip="203.0.113.71",
        device_raw="a1" * 16,
        exact_raw="11" * 16,
        stable_raw="s1" * 16,
        created_at=now - timedelta(hours=2),
    )
    _record_access(
        f2,
        ip="203.0.113.72",
        device_raw="a2" * 16,
        exact_raw="22" * 16,
        stable_raw="s2" * 16,
        created_at=now - timedelta(hours=1),
    )

    feed_pair = tuple(sorted((f1.pk, f2.pk)))
    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod

    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: {feed_pair})

    def _fake_analyze(candidate_pairs, since, user_profiles=None, *, now=None):
        return {
            pair: (
                PairMarketRiskSummary(
                    total_trades=3,
                    high_deviation_trades=3,
                    suspicious_feeding_trades=3,
                    has_round_trip_or_cycle=True,
                    classification=CLASSIFICATION_ALT_FEEDING,
                )
                if pair == feed_pair
                else PairMarketRiskSummary(total_trades=0, classification=CLASSIFICATION_NEUTRAL)
            )
            for pair in candidate_pairs
        }

    monkeypatch.setattr(market_risk_mod, "analyze_pair_market_risk", _fake_analyze)

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}
    assert frozenset({c1.pk, c2.pk}) not in by_members
    assert frozenset({f1.pk, f2.pk}) in by_members
    fc = by_members[frozenset({f1.pk, f2.pk})]
    assert fc.recommended_tier == TIER_2_SOFT_ISOLATE
    assert fc.auto_enforceable is False
    assert fc.evidence_summary["downgraded_reason"] == "pair_alt_feeding_soft_isolate"


@pytest.mark.django_db
def test_exempt_group_suppresses_only_intra_group_edges_not_new_fourth_account(monkeypatch):
    now = timezone.now()
    u1 = _create_user("eg-1", "eg1@example.com", days_ago=30, prestige_spent=20_000)
    u2 = _create_user("eg-2", "eg2@example.com", days_ago=25, prestige_spent=10_000)
    u3 = _create_user("eg-3", "eg3@example.com", days_ago=20, prestige_spent=5_000)
    for idx, u in enumerate((u1, u2, u3)):
        _record_access(u, ip="198.51.103.1", device_raw="99" * 16, created_at=now - timedelta(minutes=15 - idx))

    exempt_pairs = {
        tuple(sorted((u1.pk, u2.pk))),
        tuple(sorted((u1.pk, u3.pk))),
        tuple(sorted((u2.pk, u3.pk))),
    }
    import accounts.anti_alt.detector as detector_mod

    monkeypatch.setattr(detector_mod, "_load_exempt_user_pairs", lambda _now: exempt_pairs)

    # Known household {u1, u2, u3} is completely suppressed.
    assert detect_alt_clusters(now=now) == []

    # When a brand-new 4th account u4 logs in on the same device, edges to u4 are STILL detected,
    # and excluding exempt intra-group edges from the density denominator keeps density at 1.0 -> TIER_3_TEMP_FREEZE.
    u4 = _create_user("eg-4", "eg4@example.com", days_ago=1, prestige_spent=100)
    _record_access(u4, ip="198.51.103.1", device_raw="99" * 16, created_at=now - timedelta(minutes=2))
    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert set(clusters[0].member_user_ids) == {u1.pk, u2.pk, u3.pk, u4.pk}
    assert all(u4.pk in (ev.user_a, ev.user_b) for ev in clusters[0].pair_evidences)
    assert clusters[0].evidence_summary["edge_density"] == pytest.approx(1.0, abs=1e-4)
    assert clusters[0].recommended_tier == TIER_3_TEMP_FREEZE
    assert clusters[0].auto_enforceable is True


@pytest.mark.django_db
def test_handoff_plus_sync_alone_never_triggers_soft_isolate():
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    strangers = [_create_user(f"hs-{i}", f"hs_{i}@example.com", days_ago=20 - i, prestige_spent=5000) for i in range(3)]
    for bucket in range(4):
        slot = now - timedelta(minutes=bucket * 10 + 10)
        for idx, u in enumerate(strangers):
            _record_access(
                u,
                ip=f"203.0.113.{10 + idx}",
                device_raw=f"h{idx}" * 16,
                exact_raw=f"he{idx}" * 10 + "00",
                stable_raw=f"hs{idx}" * 10 + "00",
                event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                created_at=slot + timedelta(seconds=idx * 30),
            )
    assert detect_alt_clusters(now=now) == []


@pytest.mark.django_db
def test_per_signal_decay_prevents_fresh_weak_ip_from_masking_stale_s1():
    now = timezone.now()
    users = [_create_user(f"fm-{i}", f"fm_{i}@example.com", days_ago=40 - i, prestige_spent=5000) for i in range(3)]
    # 29-day-old shared cookie (decays to 95 * 0.35 = 33), plus today's weak shared IP only (no cookie, S4_WEAK=20).
    for idx, u in enumerate(users):
        _record_access(
            u,
            ip="198.51.104.1",
            device_raw="aa" * 16,
            exact_raw=f"fe{idx}" * 10 + "00",
            stable_raw=f"fs{idx}" * 10 + "00",
            created_at=now - timedelta(days=29, minutes=idx),
        )
        _record_access(
            u,
            ip="198.51.104.2",
            device_raw=f"n{idx}" * 16,
            exact_raw=f"ne{idx}" * 10 + "00",
            stable_raw=f"ns{idx}" * 10 + "00",
            created_at=now - timedelta(minutes=10 - idx),
        )
    assert detect_alt_clusters(now=now) == []


@pytest.mark.django_db
def test_two_person_one_way_cross_ip_alt_feeding_three_plus_trades_soft_isolates(monkeypatch):
    now = timezone.now()
    u1 = _create_user("ow-1", "ow1@example.com", days_ago=30, prestige_spent=10_000_000)
    u2 = _create_user("ow-2", "ow2@example.com", days_ago=5, prestige_spent=100)
    bystander = _create_user("ow-b", "owb@example.com", days_ago=15, prestige_spent=2_000)
    _record_access(
        u1,
        ip="203.0.113.81",
        device_raw="1a" * 16,
        exact_raw="1b" * 16,
        stable_raw="1c" * 16,
        created_at=now - timedelta(hours=2),
    )
    _record_access(
        u2,
        ip="203.0.113.82",
        device_raw="2a" * 16,
        exact_raw="2b" * 16,
        stable_raw="2c" * 16,
        created_at=now - timedelta(hours=1),
    )
    _record_access(
        bystander,
        ip="203.0.113.83",
        device_raw="3a" * 16,
        exact_raw="3b" * 16,
        stable_raw="3c" * 16,
        created_at=now - timedelta(hours=1),
    )

    feed_pair = tuple(sorted((u1.pk, u2.pk)))
    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod

    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: {feed_pair})
    monkeypatch.setattr(
        market_risk_mod,
        "analyze_pair_market_risk",
        lambda candidate_pairs, since, user_profiles=None, *, now=None: {
            feed_pair: PairMarketRiskSummary(
                total_trades=5,
                high_deviation_trades=5,
                suspicious_feeding_trades=5,
                has_round_trip_or_cycle=False,
                fan_in_sender_count=1,
                classification=CLASSIFICATION_ALT_FEEDING,
            )
        },
    )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert set(clusters[0].member_user_ids) == {u1.pk, u2.pk}
    assert clusters[0].behavior_score == 35
    assert clusters[0].recommended_tier == TIER_2_SOFT_ISOLATE
    assert clusters[0].auto_enforceable is False


@pytest.mark.django_db
def test_exempt_couple_plus_new_third_alt_keeps_full_density(monkeypatch):
    now = timezone.now()
    spouse_a = _create_user("cp-a", "cpa@example.com", days_ago=30, prestige_spent=20_000)
    spouse_b = _create_user("cp-b", "cpb@example.com", days_ago=25, prestige_spent=15_000)
    new_alt = _create_user("cp-c", "cpc@example.com", days_ago=1, prestige_spent=100)
    for idx, u in enumerate((spouse_a, spouse_b, new_alt)):
        _record_access(u, ip="198.51.104.99", device_raw="cc" * 16, created_at=now - timedelta(minutes=10 - idx))

    import accounts.anti_alt.detector as detector_mod

    exempt_pair = tuple(sorted((spouse_a.pk, spouse_b.pk)))
    monkeypatch.setattr(detector_mod, "_load_exempt_user_pairs", lambda _now: {exempt_pair})

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert set(clusters[0].member_user_ids) == {spouse_a.pk, spouse_b.pk, new_alt.pk}
    assert clusters[0].evidence_summary["edge_density"] == pytest.approx(1.0, abs=1e-4)
    assert clusters[0].recommended_tier == TIER_3_TEMP_FREEZE
    assert clusters[0].auto_enforceable is True


@pytest.mark.django_db
def test_recent_two_day_ephemeral_cookie_incognito_stays_l1_hard():
    now = timezone.now()
    main = _create_user("inc2-m", "inc2m@example.com", days_ago=20, prestige_spent=20000)
    alt1 = _create_user("inc2-1", "inc2a1@example.com", days_ago=15, prestige_spent=5000)
    incog = _create_user("inc2-2", "inc2a2@example.com", days_ago=3, prestige_spent=200)
    _record_access(
        main,
        ip="198.51.103.50",
        device_raw="aa" * 16,
        exact_raw="ee" * 16,
        created_at=now - timedelta(days=2, hours=10),
    )
    _record_access(
        alt1, ip="198.51.103.50", device_raw="aa" * 16, exact_raw="ee" * 16, created_at=now - timedelta(days=2, hours=5)
    )
    _record_access(
        incog,
        ip="198.51.103.50",
        device_raw="bb" * 16,
        exact_raw="ee" * 16,
        created_at=now - timedelta(days=2, hours=1),
    )
    _record_access(
        incog, ip="198.51.103.50", device_raw="cc" * 16, exact_raw="ee" * 16, created_at=now - timedelta(hours=3)
    )

    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert clusters[0].auto_enforceable is True
    assert clusters[0].recommended_tier == TIER_3_TEMP_FREEZE
    assert clusters[0].confidence_score >= 90


@pytest.mark.django_db
def test_expired_alt_freeze_ignores_stale_signals_without_wiping_main_history():
    from accounts.anti_alt.detector import _load_latest_restored_at
    from accounts.models import AccountSanction

    now = timezone.now()
    t0 = now - timedelta(days=3)
    expired_at = t0 + timedelta(hours=48)
    main = _create_user("exp-main", "expm@example.com", days_ago=30, prestige_spent=20000)
    alt1 = _create_user("exp-a1", "expa1@example.com", days_ago=20, prestige_spent=5000)
    alt2 = _create_user("exp-a2", "expa2@example.com", days_ago=10, prestige_spent=500)
    for u in (main, alt1, alt2):
        _record_access(u, ip="198.51.103.90", device_raw="ab" * 16, created_at=t0)

    AccountSanction.objects.create(
        user=alt2,
        action_type=AccountSanction.ActionType.ALT_BAN,
        status=AccountSanction.Status.EXPIRED,
        reason="48h freeze expired",
        starts_at=t0 + timedelta(minutes=5),
        expires_at=expired_at,
    )
    AccountSanction.objects.create(
        user=main,
        action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
        status=AccountSanction.Status.EXPIRED,
        reason="3d main temp ban expired",
        starts_at=t0 + timedelta(minutes=5),
        expires_at=expired_at,
    )

    cutoffs = _load_latest_restored_at({main.pk, alt1.pk, alt2.pk}, now=now)
    assert cutoffs[alt2.pk] == expired_at
    assert main.pk not in cutoffs

    # Inactive expired alt2 does NOT form a 3-account cluster with main & alt1.
    assert detect_alt_clusters(now=now) == []

    # Re-logging in with alt2 after expiry immediately re-triggers detection.
    _record_access(alt2, ip="198.51.103.90", device_raw="ab" * 16, created_at=expired_at + timedelta(minutes=10))
    clusters = detect_alt_clusters(now=now)
    assert len(clusters) == 1
    assert set(clusters[0].member_user_ids) == {main.pk, alt1.pk, alt2.pk}


@pytest.mark.django_db
def test_family_guard_blocks_tier3_promotion_even_with_high_behavior_score():
    """S6_FAMILY_GUARD must stay TIER_0_WATCH even when same-guild asymmetry + handoff/sync hit B >= 25."""
    from guilds.models import Guild, GuildMember

    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    dad = _create_user("fg-d", "fgd@example.com", days_ago=60, prestige_spent=5_000_000)
    mom = _create_user("fg-m", "fgm@example.com", days_ago=40, prestige_spent=100_000)
    kid = _create_user("fg-k", "fgk@example.com", days_ago=20, prestige_spent=50_000)
    guild = Guild.objects.create(name="家庭保护帮", founder=dad)
    for member in (dad, mom, kid):
        GuildMember.objects.create(guild=guild, user=member, is_active=True)

    # 3 rotating dynamic home IPs with strictly serial (non-concurrent) logins on distinct hardware -> S4=65 + S4b=15 = 80.
    for ip_idx, ip in enumerate(("198.51.106.1", "198.51.106.2", "198.51.106.3")):
        base = now - timedelta(hours=(ip_idx + 1) * 6)
        for round_idx in range(2):
            for u_idx, (u, dev, sfp) in enumerate(
                ((dad, "fd" * 16, "s1" * 16), (mom, "fe" * 16, "s2" * 16), (kid, "ff" * 16, "s3" * 16))
            ):
                _record_access(
                    u,
                    ip=ip,
                    device_raw=dev,
                    stable_raw=sfp,
                    event_type=UserAccessEvent.EventType.LOGIN,
                    created_at=base + timedelta(minutes=round_idx * 10 + u_idx * 2),
                )

    # Cross-IP handoffs + sync rhythm across 3 buckets -> B = 15 (guild) + 15 (asym) or 15 + 20 + 15 = 50 >= 25.
    for b_idx in range(3):
        slot = now - timedelta(minutes=30 + b_idx * 10)
        for u_idx, (u, dev, sfp) in enumerate(
            ((dad, "fd" * 16, "s1" * 16), (mom, "fe" * 16, "s2" * 16), (kid, "ff" * 16, "s3" * 16))
        ):
            _record_access(
                u,
                ip=f"203.0.113.{100 + u_idx}",
                device_raw=dev,
                stable_raw=sfp,
                event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                created_at=slot + timedelta(seconds=u_idx * 30),
            )

    clusters = detect_alt_clusters(now=now)
    fg = [c for c in clusters if set(c.member_user_ids) == {dad.pk, mom.pk, kid.pk}]
    assert len(fg) == 1
    assert fg[0].recommended_tier == TIER_0_WATCH
    assert fg[0].auto_enforceable is False
    assert fg[0].evidence_summary["downgraded_reason"] == "family_guard_watch_only"


@pytest.mark.django_db
def test_s6_shield_clears_has_unshielded_s0_and_quiet_server_timing_never_escalates_tier4():
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    # Part 1: S0 canonical email + concurrent distinct devices (S6_SHIELD) -> has_unshielded_s0=False, not L1/auto.
    # Register within 24h on shared IP so S5 (+20) keeps total score at 75 >= 70 after S6_SHIELD (-45),
    # verifying the shielded cluster is actually emitted with has_unshielded_s0=False.
    u1 = _create_user("s0sh-1", "shared.alias@gmail.com", days_ago=25.0, prestige_spent=5_000_000)
    u2 = _create_user("s0sh-2", "sharedalias+1@gmail.com", days_ago=24.8, prestige_spent=50_000)
    u3 = _create_user("s0sh-3", "s.haredalias+2@googlemail.com", days_ago=24.6, prestige_spent=50_000)
    for b_idx in range(3):
        slot = now - timedelta(minutes=20 + b_idx * 10)
        for u_idx, (u, dev, sfp) in enumerate(
            ((u1, "a1" * 16, "sa" * 16), (u2, "a2" * 16, "sb" * 16), (u3, "a3" * 16, "sc" * 16))
        ):
            _record_access(
                u,
                ip="198.51.107.1",
                device_raw=dev,
                stable_raw=sfp,
                event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                created_at=slot + timedelta(seconds=u_idx * 20),
            )

    # Part 2: Recent S1 cookie triangle + cross-IP B_HANDOFF/B_SYNC ONLY (zero feeding/guild/email/reg) -> TIER_3, NOT TIER_4!
    t1 = _create_user("nt-1", "nt_alpha@example.com", days_ago=30, prestige_spent=5_000_000)
    t2 = _create_user("nt-2", "nt_beta@example.com", days_ago=20, prestige_spent=4_000_000)
    t3 = _create_user("nt-3", "nt_gamma@example.com", days_ago=10, prestige_spent=3_000_000)
    for idx, u in enumerate((t1, t2, t3)):
        _record_access(u, ip="198.51.107.50", device_raw="91" * 16, created_at=now - timedelta(hours=2, minutes=idx))
    for b_idx in range(3):
        slot = now - timedelta(minutes=5 + b_idx * 10)
        for u_idx, u in enumerate((t1, t2, t3)):
            _record_access(
                u,
                ip=f"203.0.113.{20 + u_idx}",
                device_raw=f"b{u_idx}" * 16,
                event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                created_at=slot + timedelta(seconds=u_idx * 30),
            )

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(c.member_user_ids): c for c in clusters}
    s0_key = frozenset({u1.pk, u2.pk, u3.pk})
    assert s0_key in by_members
    assert by_members[s0_key].has_unshielded_s0 is False
    assert by_members[s0_key].auto_enforceable is False
    assert by_members[s0_key].recommended_tier not in {TIER_3_TEMP_FREEZE, TIER_4_BAN}

    nt_c = by_members[frozenset({t1.pk, t2.pk, t3.pk})]
    assert nt_c.recommended_tier == TIER_3_TEMP_FREEZE
    assert all(ev.metrics["non_timing_behavior_score"] == 0 and ev.behavior_score >= 35 for ev in nt_c.pair_evidences)


@pytest.mark.django_db
def test_non_core_alt_feeding_edge_attached_to_strong_core_is_retained(monkeypatch):
    now = timezone.now()
    # Core triangle {a, b, c} shares persistent cookie (S1=95), plus cross-IP alt_feeding edge (c, d) (score < 90).
    a = _create_user("nc-a", "nca@example.com", days_ago=30, prestige_spent=20_000)
    b = _create_user("nc-b", "ncb@example.com", days_ago=25, prestige_spent=10_000)
    c = _create_user("nc-c", "ncc@example.com", days_ago=20, prestige_spent=5_000)
    d = _create_user("nc-d", "ncd@example.com", days_ago=15, prestige_spent=1_000)
    for idx, u in enumerate((a, b, c)):
        _record_access(u, ip="198.51.108.1", device_raw="71" * 16, created_at=now - timedelta(minutes=10 - idx))
    _record_access(
        d,
        ip="203.0.113.199",
        device_raw="72" * 16,
        exact_raw="e9" * 16,
        stable_raw="s9" * 16,
        created_at=now - timedelta(minutes=5),
    )

    feed_pair = tuple(sorted((c.pk, d.pk)))
    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod

    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: {feed_pair})
    monkeypatch.setattr(
        market_risk_mod,
        "analyze_pair_market_risk",
        lambda candidate_pairs, since, user_profiles=None, *, now=None: {
            feed_pair: PairMarketRiskSummary(
                total_trades=4,
                high_deviation_trades=4,
                suspicious_feeding_trades=4,
                has_round_trip_or_cycle=False,
                fan_in_sender_count=1,
                classification=CLASSIFICATION_ALT_FEEDING,
            )
        },
    )

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(cl.member_user_ids): cl for cl in clusters}
    assert frozenset({a.pk, b.pk, c.pk}) in by_members
    assert by_members[frozenset({a.pk, b.pk, c.pk})].recommended_tier == TIER_3_TEMP_FREEZE
    assert frozenset({c.pk, d.pk}) in by_members
    assert by_members[frozenset({c.pk, d.pk})].recommended_tier == TIER_2_SOFT_ISOLATE


@pytest.mark.django_db
def test_soft_restriction_save_preserves_order_with_update_fields():
    from accounts.models import AntiAltSoftRestriction

    u1 = _create_user("sr-1", "sr1@example.com")
    u2 = _create_user("sr-2", "sr2@example.com")
    u3 = _create_user("sr-3", "sr3@example.com")
    lo, mid, hi = sorted((u1.pk, u2.pk, u3.pk))
    row = AntiAltSoftRestriction.objects.create(
        user_a_id=lo,
        user_b_id=mid,
        restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
        expires_at=timezone.now() + timedelta(days=7),
    )
    row.user_a_id = hi
    row.save(update_fields=["user_a_id"])
    row.refresh_from_db()
    assert (row.user_a_id, row.user_b_id) == (mid, hi)


@pytest.mark.django_db
def test_auto_enforce_min_confidence_cannot_be_bypassed_in_fallback_classify(monkeypatch):
    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod

    now = timezone.now()
    # Decayed S1 (9 days old -> 86, is_l1_hard=False) on (u0,u1) and (u0,u2),
    # plus S2 on shared /24 prefix (60) + market alt_feeding (25 -> score=85) on (u1,u2).
    # All edges < 90, avg_identity = 77 >= 75, max_behavior = 25 >= 25, avg_edge_score = 86 < 90.
    u0 = _create_user("mc-0", "mc_0@example.com", days_ago=30, prestige_spent=5_000)
    u1 = _create_user("mc-1", "mc_1@example.com", days_ago=25, prestige_spent=5_000)
    u2 = _create_user("mc-2", "mc_2@example.com", days_ago=20, prestige_spent=5_000)
    _record_access(u0, ip="198.51.109.10", device_raw="d1" * 16, created_at=now - timedelta(days=9))
    _record_access(
        u1, ip="198.51.109.11", device_raw="d1" * 16, exact_raw="ef" * 16, created_at=now - timedelta(days=9)
    )
    _record_access(u0, ip="198.51.109.12", device_raw="d2" * 16, created_at=now - timedelta(days=9))
    _record_access(
        u2, ip="198.51.109.13", device_raw="d2" * 16, exact_raw="ef" * 16, created_at=now - timedelta(days=9)
    )

    feed_pair = tuple(sorted((u1.pk, u2.pk)))
    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: {feed_pair})
    monkeypatch.setattr(
        market_risk_mod,
        "analyze_pair_market_risk",
        lambda candidate_pairs, since, user_profiles=None, *, now=None: {
            feed_pair: PairMarketRiskSummary(
                total_trades=2,
                high_deviation_trades=2,
                suspicious_feeding_trades=2,
                has_round_trip_or_cycle=False,
                fan_in_sender_count=1,
                classification=CLASSIFICATION_ALT_FEEDING,
            )
        },
    )

    clusters = detect_alt_clusters(now=now)
    matches = [cl for cl in clusters if set(cl.member_user_ids) == {u0.pk, u1.pk, u2.pk}]
    assert len(matches) == 1
    assert matches[0].identity_score >= 75
    assert matches[0].behavior_score >= 25
    assert matches[0].evidence_summary["avg_edge_score"] < 90
    assert matches[0].auto_enforceable is False
    assert matches[0].recommended_tier == TIER_2_SOFT_ISOLATE


def test_cross_ip_noisy_hub_pairs_are_pruned():
    from accounts.anti_alt.detector import _prune_noisy_cross_ip_pairs

    counts = {(1, peer): 3 for peer in range(2, 10)}  # user 1 overlaps with 8 peers (> 6)
    counts[(20, 21)] = 3
    pruned = _prune_noisy_cross_ip_pairs(counts, min_count=3)
    assert pruned == {(20, 21): 3}


@pytest.mark.django_db
def test_dry_run_command_does_not_collide_with_scan_lock():
    import json
    from io import StringIO

    from django.core.cache import cache
    from django.core.management import call_command

    from accounts.anti_alt.enforcer import ANTI_ALT_SCAN_LOCK_KEY

    cache.set(ANTI_ALT_SCAN_LOCK_KEY, "prod-worker-token", timeout=60)
    try:
        out = StringIO()
        call_command("run_anti_alt_scan", "--dry-run", stdout=out)
        payload = json.loads(out.getvalue())
        assert payload["dry_run"] is True
        assert cache.get(ANTI_ALT_SCAN_LOCK_KEY) == "prod-worker-token"
    finally:
        cache.delete(ANTI_ALT_SCAN_LOCK_KEY)


def test_cross_ip_noisy_hub_keeps_strong_repeated_edges():
    from accounts.anti_alt.detector import _prune_noisy_cross_ip_pairs

    counts = {(1, peer): 3 for peer in range(2, 10)}  # user 1 overlaps with 8 peers (> 6)
    counts[(1, 2)] = 6  # strong repeated edge survives noisy-hub pruning
    counts[(20, 21)] = 3
    pruned = _prune_noisy_cross_ip_pairs(counts, min_count=3)
    assert pruned == {(1, 2): 6, (20, 21): 3}


@pytest.mark.django_db
def test_sparse_cap_hard_identity_bucket_preserves_dense_core_equivalence(monkeypatch):
    import accounts.anti_alt.detector as detector_mod

    monkeypatch.setattr(detector_mod, "_MAX_BUCKET_PAIR_USERS", 4)
    now = timezone.now()
    users = [
        _create_user(f"cap-{idx}", f"capstudio+{idx}@gmail.com", days_ago=15.0 + idx * 2.0, prestige_spent=5_000)
        for idx in range(10)
    ]
    for idx, u in enumerate(users):
        _record_access(
            u,
            ip=f"203.0.114.{10 + idx}",
            device_raw=f"c{idx}" * 16,
            exact_raw=f"e{idx}" * 16,
            stable_raw=f"s{idx}" * 16,
            created_at=now - timedelta(hours=1, minutes=idx),
        )

    clusters = detect_alt_clusters(now=now)
    matches = [cl for cl in clusters if set(cl.member_user_ids) == {u.pk for u in users}]
    assert len(matches) == 1
    assert matches[0].evidence_summary["edge_density"] < 0.67
    assert matches[0].evidence_summary["sparse_cap_hard_bucket"] is True
    assert matches[0].auto_enforceable is True
    assert matches[0].recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN}


def test_load_market_candidate_pairs_filters_future_transactions(monkeypatch):
    import accounts.anti_alt.detector as detector_mod
    from trade.models import MarketTransaction

    captured: list[dict] = []

    class _FakeQS:
        def values_list(self, *args):
            return self

        def distinct(self):
            return []

    def _fake_filter(**kwargs):
        captured.append(kwargs)
        return _FakeQS()

    monkeypatch.setattr(MarketTransaction.objects, "filter", _fake_filter)
    now = timezone.now()
    cutoff = now - timedelta(days=30)
    detector_mod._load_market_candidate_pairs({1, 2}, cutoff, now=now)
    detector_mod._load_market_candidate_pairs({1, 2}, cutoff)

    assert captured[0]["transaction_at__lte"] == now
    assert "transaction_at__lte" not in captured[1]


@pytest.mark.django_db
def test_pendant_high_score_alt_feeding_leaf_is_peeled_from_dense_core(monkeypatch):
    import accounts.anti_alt.detector as detector_mod
    import trade.services.market_risk as market_risk_mod
    from guilds.models import Guild, GuildMember

    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    # Dense S1 core {a, b, c}; pendant (c, d) cross-IP alt_feeding scores 100 >= 90
    # (45 market + 20 email stem + 15 same_guild/asymmetry + 20 handoff).
    a = _create_user("pl-a", "alpha@example.com", days_ago=30, prestige_spent=20_000)
    b = _create_user("pl-b", "beta@example.com", days_ago=25, prestige_spent=10_000)
    c = _create_user("pl-c", "feed01@example.com", days_ago=20, prestige_spent=5_000_000)
    d = _create_user("pl-d", "feed02@example.com", days_ago=15, prestige_spent=0)
    guild = Guild.objects.create(name="叶子剥离帮", founder=c)
    GuildMember.objects.create(guild=guild, user=c, is_active=True)
    GuildMember.objects.create(guild=guild, user=d, is_active=True)

    for idx, u in enumerate((a, b, c)):
        _record_access(u, ip="198.51.110.1", device_raw="81" * 16, created_at=now - timedelta(hours=2, minutes=idx))
    for b_idx in range(3):
        slot = now - timedelta(minutes=5 + b_idx * 10)
        _record_access(
            c,
            ip="203.0.115.1",
            device_raw="82" * 16,
            exact_raw="f1" * 16,
            stable_raw="g1" * 16,
            event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
            created_at=slot,
        )
        _record_access(
            d,
            ip="203.0.115.2",
            device_raw="83" * 16,
            exact_raw="f2" * 16,
            stable_raw="g2" * 16,
            event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
            created_at=slot + timedelta(seconds=30),
        )

    feed_pair = tuple(sorted((c.pk, d.pk)))
    monkeypatch.setattr(detector_mod, "_load_market_candidate_pairs", lambda ids, cutoff, *, now=None: {feed_pair})
    monkeypatch.setattr(
        market_risk_mod,
        "analyze_pair_market_risk",
        lambda candidate_pairs, since, user_profiles=None, *, now=None: {
            feed_pair: PairMarketRiskSummary(
                total_trades=4,
                high_deviation_trades=4,
                suspicious_feeding_trades=4,
                has_round_trip_or_cycle=True,
                fan_in_sender_count=2,
                classification=CLASSIFICATION_ALT_FEEDING,
            )
        },
    )

    clusters = detect_alt_clusters(now=now)
    by_members = {frozenset(cl.member_user_ids): cl for cl in clusters}
    core_key = frozenset({a.pk, b.pk, c.pk})
    leaf_key = frozenset({c.pk, d.pk})
    assert core_key in by_members
    assert by_members[core_key].recommended_tier == TIER_3_TEMP_FREEZE
    assert by_members[core_key].auto_enforceable is True
    assert leaf_key in by_members
    assert by_members[leaf_key].pair_evidences[0].score >= 90
    assert by_members[leaf_key].recommended_tier == TIER_2_SOFT_ISOLATE


def test_canonicalize_email_rejects_overlong_malformed_inputs():
    from accounts.anti_alt.email_policy import canonicalize_email

    assert canonicalize_email("a" * 300) == ""
    assert canonicalize_email("a" * 300 + "@") == ""
    assert canonicalize_email("@" + "a" * 300) == ""


@pytest.mark.django_db
def test_scan_anti_alt_clusters_task_dry_run_skips_lock():
    from django.core.cache import cache

    from accounts.anti_alt.enforcer import ANTI_ALT_SCAN_LOCK_KEY
    from accounts.tasks import scan_anti_alt_clusters_task

    cache.set(ANTI_ALT_SCAN_LOCK_KEY, "prod-worker-token", timeout=60)
    try:
        payload = scan_anti_alt_clusters_task(dry_run=True)
        assert payload["dry_run"] is True
        assert cache.get(ANTI_ALT_SCAN_LOCK_KEY) == "prod-worker-token"
    finally:
        cache.delete(ANTI_ALT_SCAN_LOCK_KEY)


def test_parse_bounded_density_rejects_invalid_and_non_finite_values():
    from accounts.anti_alt.detector import _parse_bounded_density

    for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -0.5, 1.5, True, "bad"):
        assert _parse_bounded_density(bad, default=0.67, setting_name="TEST_DENSITY") == 0.67
    assert _parse_bounded_density(0.75, default=0.67, setting_name="TEST_DENSITY") == 0.75


@pytest.mark.django_db
def test_custom_domain_advisory_and_oneway_vs_mutual_raid_scoring(monkeypatch):
    from accounts.anti_alt import detector
    from accounts.anti_alt.email_policy import extract_custom_email_domain, mask_email_domain

    assert extract_custom_email_domain("a@qq.com") == ""
    assert extract_custom_email_domain("a@corp-example.cn") == "corp-example.cn"
    assert mask_email_domain("secret@corp-example.cn") == "***@corp-example.cn"
    assert mask_email_domain("") == "-"

    now = timezone.now()
    local_names = ("alice", "bob", "carol", "dave")
    users = [_create_user(f"cd_{i}", email=f"{local_names[i]}@corp-example.cn", days_ago=20 + i * 3) for i in range(4)]
    # Shared home Wi-Fi across 3 dynamic IPs with serial switches (distinct hardware -> S4+S4b=80, family-guarded).
    for idx, user in enumerate(users):
        for ip_idx, ip in enumerate(("198.51.100.71", "198.51.100.72", "198.51.100.73")):
            _record_access(
                user,
                ip=ip,
                device_raw=f"cd-dev-{idx}",
                exact_raw=f"cd-efp-{idx}",
                stable_raw=f"cd-sfp-{idx}",
                created_at=now - timedelta(minutes=180 - ip_idx * 40 - idx * 3),
            )

    # 1) Unidirectional raid (no market feeding) -> advisory only, no +20 behavior points.
    monkeypatch.setattr(
        detector,
        "_load_behavioral_signals",
        lambda pairs, *args, **kwargs: {
            p: {
                "market_trades": 0,
                "market_classification": "neutral",
                "high_deviation_trades": 0,
                "suspicious_feeding_trades": 0,
                "mentor_gift_trades": 0,
                "has_round_trip_or_cycle": False,
                "fan_in_sender_count": 0,
                "net_surplus_to_first": 0,
                "raid_battles": 5,
                "raid_battles_mutual": False,
                "same_guild": 0,
            }
            for p in pairs
        },
    )
    oneway_candidates = detect_alt_clusters(now=now)
    assert oneway_candidates
    oneway_ev = oneway_candidates[0].pair_evidences[0]
    assert any("S_CUSTOM_DOMAIN:" in r for r in oneway_ev.reasons)
    assert any("S5_RAID_ONEWAY:" in r for r in oneway_ev.reasons)
    assert oneway_ev.behavior_score == 0
    assert oneway_ev.metrics["custom_domain"] == "corp-example.cn"
    assert oneway_ev.metrics["custom_domain_cluster_size"] == 4
    assert oneway_ev.family_guarded is True
    assert oneway_candidates[0].auto_enforceable is False

    # 2) Mutual raid -> grants +20 behavior points.
    monkeypatch.setattr(
        detector,
        "_load_behavioral_signals",
        lambda pairs, *args, **kwargs: {
            p: {
                "market_trades": 0,
                "market_classification": "neutral",
                "high_deviation_trades": 0,
                "suspicious_feeding_trades": 0,
                "mentor_gift_trades": 0,
                "has_round_trip_or_cycle": False,
                "fan_in_sender_count": 0,
                "net_surplus_to_first": 0,
                "raid_battles": 5,
                "raid_battles_mutual": True,
                "same_guild": 0,
            }
            for p in pairs
        },
    )
    mutual_candidates = detect_alt_clusters(now=now)
    assert mutual_candidates
    mutual_ev = mutual_candidates[0].pair_evidences[0]
    assert any("双向互刷" in r for r in mutual_ev.reasons)
    assert mutual_ev.behavior_score == 20
