"""红蓝对抗反小号混淆矩阵与端到端边界回归测试套件。

覆盖 24 个黑产攻击（应检出/封禁/软隔离）、白名单良性场景（不得误封/误冻）
及熔断/申诉生命周期场景；在模块结束时打印完整 TP/FP/TN/FN、Precision、Recall、FPR
与单场景扫描耗时表。遇到真实缺陷时如实记录并断言失败，不做静默掩盖。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.anti_alt.appeals import approve_ban_appeal_detailed, create_exempt_group_for_users, issue_appeal_token
from accounts.anti_alt.detector import (
    TIER_0_WATCH,
    TIER_2_SOFT_ISOLATE,
    TIER_3_TEMP_FREEZE,
    TIER_4_BAN,
    _analyze_cross_ip_behavioral_patterns,
    _EventRow,
    detect_alt_clusters,
)
from accounts.anti_alt.email_policy import canonicalize_email
from accounts.anti_alt.enforcer import (
    InvestmentStatsUnavailableError,
    enforce_cluster_candidate,
    run_anti_alt_monitor_scan,
)
from accounts.anti_alt.restrictions import create_or_renew_soft_restriction, has_active_soft_restriction
from accounts.anti_alt.sanctions import apply_account_ban, get_next_main_ban_duration_days
from accounts.anti_alt.telemetry import hash_telemetry_value, upsert_access_signal
from accounts.models import (
    AccountBanAppeal,
    AccountSanction,
    AltDetectionCluster,
    AntiAltExemptGroup,
    AntiAltSoftRestriction,
    UserAccessEvent,
    UserAccessSignal,
)
from battle.models import BattleReport
from core.exceptions import TradeValidationError
from gameplay.models import InventoryItem, ItemTemplate, Manor, RaidRun
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import battle as combat_battle
from gameplay.services.raid.combat.loot_protection import RepeatLootPolicy
from gameplay.services.raid.combat.messaging import _send_raid_battle_messages
from guilds.models import Guild, GuildMember
from tests.raid_combat_battle.support import build_attacker_defender, build_run, stub_process_raid_battle_happy_path
from trade.models import MarketListing, MarketTransaction
from trade.services import market_service
from trade.services.market_risk import CLASSIFICATION_ALT_FEEDING, CLASSIFICATION_MENTOR_GIFT, analyze_pair_market_risk

User = get_user_model()


@dataclass
class _MatrixRow:
    scenario_id: str
    bucket: str  # "BLACK" / "WHITE" / "SAFETY"
    expected_positive: bool | None  # True=black, False=white, None=safety
    actual_positive: bool | None
    duration_ms: float
    passed: bool
    detail: str


_MATRIX_ROWS: list[_MatrixRow] = []


def _record_row(
    scenario_id: str,
    bucket: str,
    expected_positive: bool | None,
    actual_positive: bool | None,
    started_at: float,
    passed: bool,
    detail: str,
) -> None:
    _MATRIX_ROWS.append(
        _MatrixRow(
            scenario_id=scenario_id,
            bucket=bucket,
            expected_positive=expected_positive,
            actual_positive=actual_positive,
            duration_ms=(time.perf_counter() - started_at) * 1000.0,
            passed=passed,
            detail=detail,
        )
    )


@pytest.fixture(scope="module", autouse=True)
def _print_confusion_matrix():
    _MATRIX_ROWS.clear()
    yield
    if not _MATRIX_ROWS:
        return
    tp = fp = tn = fn = 0
    print("\n" + "=" * 112)
    print("ANTI-ALT RED/BLUE CONFUSION MATRIX SUMMARY")
    print("=" * 112)
    print(f"{'Scenario':<42} {'Bucket':<7} {'Exp':<5} {'Act':<5} {'Time(ms)':>9} {'Status':<6}  Detail")
    print("-" * 112)
    for row in _MATRIX_ROWS:
        if row.expected_positive is True:
            if row.actual_positive:
                tp += 1
            else:
                fn += 1
        elif row.expected_positive is False:
            if row.actual_positive:
                fp += 1
            else:
                tn += 1
        exp_txt = "-" if row.expected_positive is None else ("POS" if row.expected_positive else "NEG")
        act_txt = "-" if row.actual_positive is None else ("POS" if row.actual_positive else "NEG")
        status_txt = "PASS" if row.passed else "FAIL"
        print(
            f"{row.scenario_id:<42} {row.bucket:<7} {exp_txt:<5} {act_txt:<5} "
            f"{row.duration_ms:>9.1f} {status_txt:<6}  {row.detail}"
        )
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    fpr = fp / (fp + tn) if (fp + tn) else 0.0
    total_ms = sum(r.duration_ms for r in _MATRIX_ROWS)
    print("-" * 112)
    print(
        f"Confusion Matrix: TP={tp}  FP={fp}  TN={tn}  FN={fn}  |  "
        f"Precision={precision:.4f}  Recall={recall:.4f}  FPR={fpr:.4f}  |  "
        f"Total={total_ms:.1f}ms"
    )
    print("=" * 112)


def _create_user(
    username: str,
    email: str,
    *,
    days_ago: float = 20.0,
    prestige_spent: int = 0,
    prestige: int = 0,
    silver: int = 10_000_000,
    anti_alt_exempt: bool = False,
):
    user = User.objects.create_user(
        username=username,
        email=email,
        password="StrongPass123!",
        is_active=True,
        email_verified=True,
    )
    User.objects.filter(pk=user.pk).update(
        date_joined=timezone.now() - timedelta(days=days_ago),
        anti_alt_exempt=anti_alt_exempt,
    )
    user.refresh_from_db()
    manor = ensure_manor(user)
    Manor.objects.filter(pk=manor.pk).update(
        prestige_silver_spent=prestige_spent,
        prestige=prestige or (prestige_spent // 1000),
        silver=silver,
        silver_capacity=max(silver, 50_000_000),
    )
    return user


def _record_access(
    user,
    *,
    ip: str,
    ip_prefix: str | None = None,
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
    if ip_prefix is None:
        if "." in ip:
            ip_prefix = f"{ip.rsplit('.', 1)[0]}.0/24"
        elif ":" in ip:
            parts = ip.split(":")[:4]
            ip_prefix = f"{':'.join(parts)}::/64"
        else:
            ip_prefix = ""
    dev_h = hash_telemetry_value("device_did", device_raw) if device_raw else ""
    loc_h = hash_telemetry_value("local_did", local_raw) if local_raw else ""
    efp_h = hash_telemetry_value("exact_fp", exact_raw) if exact_raw else ""
    sfp_h = hash_telemetry_value("stable_fp", stable_raw) if stable_raw else ""
    UserAccessEvent.objects.create(
        user=user,
        event_type=event_type,
        ip_address=ip,
        ip_prefix=ip_prefix,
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


def _record_tx(seller_manor: Manor, buyer_manor: Manor, tpl: ItemTemplate, *, unit_price: int, quantity: int = 1, when):
    total_price = unit_price * quantity
    listing = MarketListing.objects.create(
        seller=seller_manor,
        buyer=buyer_manor,
        item_template=tpl,
        quantity=quantity,
        unit_price=unit_price,
        total_price=total_price,
        duration=7200,
        listing_fee=5000,
        expires_at=when + timedelta(hours=2),
        status=MarketListing.Status.SOLD,
    )
    tax = max(1, total_price // 10)
    tx = MarketTransaction.objects.create(
        listing=listing,
        buyer=buyer_manor,
        quantity=quantity,
        total_price=total_price,
        tax_amount=tax,
        seller_received=total_price - tax,
    )
    MarketTransaction.objects.filter(pk=tx.pk).update(transaction_at=when)
    return tx


def _norm(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a <= b else (b, a)


def _is_enforced_ban_or_freeze(user_ids: list[int], now) -> bool:
    return any(u.is_currently_banned(now=now) for u in User.objects.filter(pk__in=user_ids))


# ==============================================================================
# BLACK / ATTACK SCENARIOS (1..14)
# ==============================================================================


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b01_studio_three_same_device_tier3_temp_freeze():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        main = _create_user("rb_b01_m", "rb_b01_alpha@example.com", days_ago=40, prestige_spent=5_000_000)
        old_alt = _create_user("rb_b01_a1", "rb_b01_beta@example.com", days_ago=30, prestige_spent=500_000)
        new_alt = _create_user("rb_b01_a2", "rb_b01_gamma@example.com", days_ago=10, prestige_spent=10_000)
        for idx, u in enumerate((main, old_alt, new_alt)):
            _record_access(u, ip="198.51.120.1", device_raw="b1" * 16, created_at=now - timedelta(minutes=10 - idx))

        clusters = detect_alt_clusters(now=now)
        target = next((c for c in clusters if set(c.member_user_ids) == {main.pk, old_alt.pk, new_alt.pk}), None)
        summary = run_anti_alt_monitor_scan(now=now)
        main.refresh_from_db()
        old_alt.refresh_from_db()
        new_alt.refresh_from_db()

        actual_pos = bool(
            target is not None
            and target.recommended_tier == TIER_3_TEMP_FREEZE
            and new_alt.ban_status == User.BanStatus.TEMPORARY
            and not main.is_currently_banned(now=now)
            and not old_alt.is_currently_banned(now=now)
            and main.anti_alt_warning_count == 1
        )
        detail = (
            f"tier={target.recommended_tier if target else None}, "
            f"frozen={summary.alts_temp_frozen}, warn={main.anti_alt_warning_count}, "
            f"new_alt={new_alt.ban_status}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B01_studio_3_same_device", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b02_studio_three_same_device_with_alt_feeding_tier4_ban():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        main = _create_user("rb_b02_m", "rb_b02_alpha@example.com", days_ago=40, prestige_spent=20_000_000)
        old_alt = _create_user("rb_b02_a1", "rb_b02_beta@example.com", days_ago=30, prestige_spent=2_000_000)
        new_alt = _create_user("rb_b02_a2", "rb_b02_gamma@example.com", days_ago=5, prestige_spent=2_000_000)
        for idx, u in enumerate((main, old_alt, new_alt)):
            _record_access(u, ip="198.51.120.2", device_raw="b2" * 16, created_at=now - timedelta(minutes=15 - idx))

        tpl = ItemTemplate.objects.create(key="rb_b02_junk", name="粗木棍", tradeable=True, price=100_000)
        _record_tx(main.manor, old_alt.manor, tpl, unit_price=300_000, when=now - timedelta(hours=3))
        _record_tx(main.manor, new_alt.manor, tpl, unit_price=300_000, when=now - timedelta(hours=2))

        clusters = detect_alt_clusters(now=now)
        target = next((c for c in clusters if set(c.member_user_ids) == {main.pk, old_alt.pk, new_alt.pk}), None)
        summary = run_anti_alt_monitor_scan(now=now)
        main.refresh_from_db()
        new_alt.refresh_from_db()

        actual_pos = bool(
            target is not None
            and target.recommended_tier == TIER_4_BAN
            and new_alt.ban_status == User.BanStatus.PERMANENT
            and not main.is_currently_banned(now=now)
            and main.anti_alt_warning_count == 1
        )
        detail = (
            f"tier={target.recommended_tier if target else None}, "
            f"alts_banned={summary.alts_banned}, new_alt={new_alt.ban_status}, warn={main.anti_alt_warning_count}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B02_studio_3_same_device_market_dump", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS=1,
    ANTI_ALT_MAIN_BAN_LADDER_DAYS=(3, 7, 30),
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b03_repeat_offense_main_temp_ban_and_ladder_3_7_30():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        base_now = timezone.now() - timedelta(hours=4)
        main = _create_user("rb_b03_m", "rb_b03_alpha@example.com", days_ago=60, prestige_spent=10_000_000)
        alt1 = _create_user("rb_b03_a1", "rb_b03_beta@example.com", days_ago=40, prestige_spent=500_000)
        alt2 = _create_user("rb_b03_a2", "rb_b03_gamma@example.com", days_ago=20, prestige_spent=10_000)
        alt3 = _create_user("rb_b03_a3", "rb_b03_delta@example.com", days_ago=10, prestige_spent=10_000)
        tpl = ItemTemplate.objects.create(key="rb_b03_junk", name="旧木锤", tradeable=True, price=100_000)
        for idx, u in enumerate((main, alt1, alt2)):
            _record_access(
                u, ip="198.51.120.3", device_raw="b3" * 16, created_at=base_now - timedelta(minutes=10 - idx)
            )
        _record_tx(main.manor, alt2.manor, tpl, unit_price=300_000, when=base_now - timedelta(hours=1))

        first_summary = run_anti_alt_monitor_scan(now=base_now)
        main.refresh_from_db()
        assert main.anti_alt_warning_count == 1
        assert not main.is_currently_banned(now=base_now)

        # 过宽限期后再次开新小号关联同设备 -> 触发主号 3 天临封
        later = base_now + timedelta(hours=3)
        _record_access(alt3, ip="198.51.120.3", device_raw="b3" * 16, created_at=later - timedelta(minutes=5))
        _record_access(main, ip="198.51.120.3", device_raw="b3" * 16, created_at=later - timedelta(minutes=4))
        _record_tx(main.manor, alt3.manor, tpl, unit_price=300_000, when=later - timedelta(minutes=3))
        second_summary = run_anti_alt_monitor_scan(now=later)
        main.refresh_from_db()
        first_main_sanction = AccountSanction.objects.filter(
            user=main, action_type=AccountSanction.ActionType.MAIN_TEMP_BAN
        ).first()
        assert first_main_sanction is not None
        first_days = round((first_main_sanction.expires_at - first_main_sanction.starts_at).total_seconds() / 86400)

        # 验证阶梯 3 -> 7 -> 30
        next_second = get_next_main_ban_duration_days(main)
        apply_account_ban(
            main,
            action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
            reason="二次复犯测试",
            duration_days=next_second,
            now=later + timedelta(days=5),
        )
        next_third = get_next_main_ban_duration_days(main)

        actual_pos = bool(
            first_summary.first_offenses_enforced == 1
            and second_summary.repeat_offenses_enforced == 1
            and second_summary.mains_temp_banned == 1
            and (first_days, next_second, next_third) == (3, 7, 30)
        )
        detail = f"ladder={(first_days, next_second, next_third)}, mains_banned={second_summary.mains_temp_banned}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B03_repeat_offense_ladder_3_7_30", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b04_s0_canonical_email_non_timing_skips_warning():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        main = _create_user("rb_b04_m", "rb.studio@gmail.com", days_ago=40, prestige_spent=20_000_000)
        a1 = _create_user("rb_b04_a1", "rbstudio+1@gmail.com", days_ago=25, prestige_spent=2_000_000)
        a2 = _create_user("rb_b04_a2", "r.b.studio+2@googlemail.com", days_ago=10, prestige_spent=2_000_000)
        for idx, u in enumerate((main, a1, a2)):
            _record_access(
                u,
                ip=f"203.0.120.{10 + idx}",
                device_raw=f"4{idx}" * 16,
                exact_raw=f"e{idx}" * 16,
                stable_raw=f"s{idx}" * 16,
                created_at=now - timedelta(minutes=20 - idx),
            )
        tpl = ItemTemplate.objects.create(key="rb_b04_item", name="S0测试符", tradeable=True, price=100_000)
        _record_tx(main.manor, a1.manor, tpl, unit_price=300_000, when=now - timedelta(hours=2))
        _record_tx(main.manor, a2.manor, tpl, unit_price=300_000, when=now - timedelta(hours=1))

        clusters = detect_alt_clusters(now=now)
        target = next((c for c in clusters if set(c.member_user_ids) == {main.pk, a1.pk, a2.pk}), None)
        summary = run_anti_alt_monitor_scan(now=now)
        main.refresh_from_db()
        a2.refresh_from_db()

        actual_pos = bool(
            target is not None
            and target.recommended_tier == TIER_4_BAN
            and target.has_unshielded_s0 is True
            and summary.mains_temp_banned == 1
            and main.ban_status == User.BanStatus.TEMPORARY
            and a2.ban_status == User.BanStatus.PERMANENT
        )
        detail = (
            f"tier={target.recommended_tier if target else None}, "
            f"s0={target.has_unshielded_s0 if target else None}, "
            f"main={main.ban_status}, a2={a2.ban_status}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B04_s0_email_non_timing_tier4", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b05_s0_canonical_email_timing_only_must_not_skip_warning():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        main = _create_user("rb_b05_m", "rbtiming@gmail.com", days_ago=40, prestige_spent=5_000_000)
        a1 = _create_user("rb_b05_a1", "rb.timing+1@gmail.com", days_ago=25, prestige_spent=50_000)
        a2 = _create_user("rb_b05_a2", "rbtiming+2@googlemail.com", days_ago=10, prestige_spent=50_000)
        for b_idx in range(3):
            slot = now - timedelta(minutes=5 + b_idx * 10)
            for u_idx, u in enumerate((main, a1, a2)):
                _record_access(
                    u,
                    ip=f"203.0.121.{10 + u_idx}",
                    device_raw=f"5{u_idx}" * 16,
                    exact_raw=f"f{u_idx}" * 16,
                    stable_raw=f"g{u_idx}" * 16,
                    event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                    created_at=slot + timedelta(seconds=u_idx * 30),
                )

        clusters = detect_alt_clusters(now=now)
        target = next((c for c in clusters if set(c.member_user_ids) == {main.pk, a1.pk, a2.pk}), None)
        summary = run_anti_alt_monitor_scan(now=now)
        main.refresh_from_db()
        a2.refresh_from_db()

        non_timings = [ev.metrics["non_timing_behavior_score"] for ev in (target.pair_evidences if target else [])]
        behaviors = [ev.behavior_score for ev in (target.pair_evidences if target else [])]
        actual_pos = bool(
            target is not None
            and target.recommended_tier == TIER_3_TEMP_FREEZE
            and all(nt == 0 for nt in non_timings)
            and all(b >= 35 for b in behaviors)
            and summary.mains_temp_banned == 0
            and not main.is_currently_banned(now=now)
            and main.anti_alt_warning_count == 1
            and a2.ban_status == User.BanStatus.TEMPORARY
        )
        detail = (
            f"tier={target.recommended_tier if target else None}, beh={behaviors}, "
            f"nt={non_timings}, main_banned={summary.mains_temp_banned}, warn={main.anti_alt_warning_count}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B05_s0_email_timing_only_warns_main", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_b06_pair_alt_feeding_tier2_soft_isolate_not_banned():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        main = _create_user("rb_b06_m", "rb_b06_alpha@example.com", days_ago=40, prestige_spent=20_000_000)
        alt = _create_user("rb_b06_a", "rb_b06_beta@example.com", days_ago=5, prestige_spent=2_000_000)
        _record_access(
            main,
            ip="203.0.122.1",
            device_raw="61" * 16,
            exact_raw="6a" * 16,
            stable_raw="6s" * 16,
            created_at=now - timedelta(hours=1),
        )
        _record_access(
            alt,
            ip="203.0.122.2",
            device_raw="62" * 16,
            exact_raw="6b" * 16,
            stable_raw="6t" * 16,
            created_at=now - timedelta(hours=1),
        )
        # 全服需超过 max_allowed (2) 名活跃玩家才进入检测（避免新服早期跳过）
        bystander = _create_user("rb_b06_by", "rb_b06_by@example.com", days_ago=15, prestige_spent=50_000)
        _record_access(
            bystander,
            ip="203.0.122.3",
            device_raw="63" * 16,
            exact_raw="6c" * 16,
            stable_raw="6u" * 16,
            created_at=now - timedelta(hours=1),
        )
        tpl = ItemTemplate.objects.create(key="rb_b06_junk", name="软隔离测试玉", tradeable=True, price=100_000)
        # 双向异常高溢价 -> mutual_suspicious (market_pts=35)
        _record_tx(main.manor, alt.manor, tpl, unit_price=300_000, when=now - timedelta(hours=3))
        _record_tx(alt.manor, main.manor, tpl, unit_price=300_000, when=now - timedelta(hours=2))

        clusters = detect_alt_clusters(now=now)
        target = next((c for c in clusters if set(c.member_user_ids) == {main.pk, alt.pk}), None)
        summary = run_anti_alt_monitor_scan(now=now)
        has_market = has_active_soft_restriction(
            main.pk, alt.pk, AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK, now=now
        )
        has_raid = has_active_soft_restriction(
            main.pk, alt.pk, AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK, now=now
        )
        any_banned = _is_enforced_ban_or_freeze([main.pk, alt.pk], now)

        actual_pos = bool(
            target is not None
            and target.recommended_tier == TIER_2_SOFT_ISOLATE
            and has_market
            and has_raid
            and not any_banned
        )
        detail = (
            f"tier={target.recommended_tier if target else None}, market_lock={has_market}, "
            f"raid_lock={has_raid}, banned={any_banned}, pairs={summary.soft_isolated_pairs}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B06_pair_alt_feeding_tier2_soft_lock", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b07_ten_alt_low_ratio_071x_dump_caught_by_market_risk():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        since = now - timedelta(days=7)
        main = _create_user("rb_b07_m", "rb_b07_m@example.com", days_ago=60, prestige_spent=20_000_000)
        alts = [
            _create_user(f"rb_b07_a{i}", f"rb_b07_a{i}@example.com", days_ago=15, prestige_spent=10_000_000)
            for i in range(10)
        ]
        tpl = ItemTemplate.objects.create(key="rb_b07_ore", name="精铁锭", tradeable=True, price=1_000_000)
        pairs = []
        for i, alt in enumerate(alts):
            # 10 个小号各以 0.71x 向主号甩卖 1 件（单笔折价 290k，累计输血 2.9M）
            _record_tx(alt.manor, main.manor, tpl, unit_price=710_000, when=now - timedelta(hours=i + 1))
            pairs.append((alt.pk, main.pk))

        res = analyze_pair_market_risk(pairs, since, now=now)
        caught = [p for p in pairs if res[_norm(*p)].classification == CLASSIFICATION_ALT_FEEDING]
        actual_pos = len(caught) == len(pairs)
        detail = f"caught={len(caught)}/{len(pairs)}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B07_ten_alt_071x_low_ratio_dump", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b08_mixed_junior_071x_and_equal_16x_fan_in():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        since = now - timedelta(days=7)
        main = _create_user("rb_b08_m", "rb_b08_m@example.com", days_ago=60, prestige_spent=20_000_000)
        junior = _create_user("rb_b08_j", "rb_b08_j@example.com", days_ago=5, prestige_spent=2_000_000)
        equal = _create_user("rb_b08_e", "rb_b08_e@example.com", days_ago=30, prestige_spent=15_000_000)
        tpl = ItemTemplate.objects.create(key="rb_b08_jade", name="玉佩", tradeable=True, price=1_000_000)
        _record_tx(junior.manor, main.manor, tpl, unit_price=710_000, when=now - timedelta(hours=3))
        _record_tx(main.manor, equal.manor, tpl, unit_price=1_600_000, when=now - timedelta(hours=2))

        res = analyze_pair_market_risk([(junior.pk, main.pk), (equal.pk, main.pk)], since, now=now)
        c_j = res[_norm(junior.pk, main.pk)].classification
        c_e = res[_norm(equal.pk, main.pk)].classification
        actual_pos = c_j == CLASSIFICATION_ALT_FEEDING and c_e == CLASSIFICATION_ALT_FEEDING
        detail = f"junior={c_j}, equal={c_e}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B08_mixed_junior_071x_plus_equal_16x", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b09_equal_tier_two_alt_071x_large_dump():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        since = now - timedelta(days=7)
        main = _create_user("rb_b09_m", "rb_b09_m@example.com", days_ago=40, prestige_spent=15_000_000)
        a1 = _create_user("rb_b09_a1", "rb_b09_a1@example.com", days_ago=40, prestige_spent=15_000_000)
        a2 = _create_user("rb_b09_a2", "rb_b09_a2@example.com", days_ago=40, prestige_spent=15_000_000)
        tpl = ItemTemplate.objects.create(key="rb_b09_gold", name="玄金甲", tradeable=True, price=2_000_000)
        _record_tx(a1.manor, main.manor, tpl, unit_price=1_420_000, when=now - timedelta(hours=3))
        _record_tx(a2.manor, main.manor, tpl, unit_price=1_420_000, when=now - timedelta(hours=2))

        res = analyze_pair_market_risk([(a1.pk, main.pk), (a2.pk, main.pk)], since, now=now)
        c1 = res[_norm(a1.pk, main.pk)].classification
        c2 = res[_norm(a2.pk, main.pk)].classification
        actual_pos = c1 == CLASSIFICATION_ALT_FEEDING and c2 == CLASSIFICATION_ALT_FEEDING
        detail = f"a1={c1}, a2={c2}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B09_equal_tier_2alt_071x_large_dump", "BLACK", True, actual_pos, t0, passed, detail)


def test_b10_eight_alt_cross_ip_cycling_farm_survives_noisy_hub_pruning():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        base = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
        events: list[_EventRow] = []
        main_uid = 100
        alt_uids = list(range(101, 109))  # 8 个跨 IP 小号 (> 6)
        # 主号与 8 个小号各在不同 5 分钟桶完成 6 次接力切号（达到 strong_min=6）
        for alt_idx, alt_uid in enumerate(alt_uids):
            for round_idx in range(6):
                slot = base + timedelta(minutes=(alt_idx * 6 + round_idx) * 10)
                events.append(
                    _EventRow(
                        user_id=main_uid,
                        event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                        ip_address="203.0.123.1",
                        ip_prefix="203.0.123.0/24",
                        device_token_hash="d0" * 16,
                        local_token_hash="",
                        exact_fp_hash="e0" * 16,
                        stable_fp_hash="s0" * 16,
                        is_mobile=False,
                        has_device_cookie=True,
                        created_at=slot,
                    )
                )
                events.append(
                    _EventRow(
                        user_id=alt_uid,
                        event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                        ip_address=f"203.0.123.{10 + alt_idx}",
                        ip_prefix=f"203.0.{124 + alt_idx}.0/24",
                        device_token_hash=f"d{alt_idx + 1}" * 16,
                        local_token_hash="",
                        exact_fp_hash=f"e{alt_idx + 1}" * 16,
                        stable_fp_hash=f"s{alt_idx + 1}" * 16,
                        is_mobile=False,
                        has_device_cookie=True,
                        created_at=slot + timedelta(seconds=30),
                    )
                )
        handoffs, syncs = _analyze_cross_ip_behavioral_patterns(events)
        kept_handoffs = [p for p in ((main_uid, u) for u in alt_uids) if handoffs.get(p, 0) >= 6]
        kept_syncs = [p for p in ((main_uid, u) for u in alt_uids) if syncs.get(p, 0) >= 6]
        actual_pos = len(kept_handoffs) == 8 and len(kept_syncs) == 8
        detail = f"kept_handoffs={len(kept_handoffs)}/8, kept_syncs={len(kept_syncs)}/8"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B10_8alt_cross_ip_cycling_no_evasion", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b11_101_account_single_s0_studio_sparse_cap_equivalence():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        count = 101
        raw_email_canon = canonicalize_email("rb101studio@gmail.com")
        users_to_create = [
            User(
                username=f"rb101_{i:03d}",
                email=f"rb101studio+{i}@gmail.com",
                canonical_email=raw_email_canon,
                password="!",
                is_active=True,
                email_verified=True,
                date_joined=now - timedelta(days=30.0 + i * 0.05),
            )
            for i in range(count)
        ]
        User.objects.bulk_create(users_to_create)
        created_users = list(User.objects.filter(username__startswith="rb101_").order_by("id"))
        assert len(created_users) == count

        Manor.objects.bulk_create(
            [Manor(user=u, name=f"百号测试{i}", region="overseas") for i, u in enumerate(created_users)]
        )
        events = []
        signals = []
        ts = now - timedelta(hours=1)
        for i, u in enumerate(created_users):
            ip = f"198.18.{i // 250}.{(i % 250) + 1}"
            prefix = f"198.18.{i // 250}.0/24"
            dev_h = hash_telemetry_value("device_did", f"{i:032x}")
            efp_h = hash_telemetry_value("exact_fp", f"{i + 1000:032x}")
            sfp_h = hash_telemetry_value("stable_fp", f"{i + 2000:032x}")
            events.append(
                UserAccessEvent(
                    user_id=u.pk,
                    event_type=UserAccessEvent.EventType.LOGIN,
                    ip_address=ip,
                    ip_prefix=prefix,
                    device_token_hash=dev_h,
                    exact_fp_hash=efp_h,
                    stable_fp_hash=sfp_h,
                    has_device_cookie=True,
                    created_at=ts,
                )
            )
            signals.append(
                UserAccessSignal(
                    user_id=u.pk,
                    ip_address=ip,
                    ip_prefix=prefix,
                    device_token_hash=dev_h,
                    exact_fp_hash=efp_h,
                    stable_fp_hash=sfp_h,
                    first_seen_at=ts,
                    last_seen_at=ts,
                    hit_count=1,
                )
            )
        UserAccessEvent.objects.bulk_create(events)
        UserAccessSignal.objects.bulk_create(signals)

        clusters = detect_alt_clusters(now=now)
        expected_ids = {u.pk for u in created_users}
        target = next((c for c in clusters if set(c.member_user_ids) == expected_ids), None)
        actual_pos = bool(
            target is not None
            and target.evidence_summary["edge_density"] < 0.67
            and target.evidence_summary["sparse_cap_hard_bucket"] is True
            and target.auto_enforceable is True
            and target.recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN}
        )
        detail = (
            f"found={target is not None}, members={len(target.member_user_ids) if target else 0}, "
            f"density={target.evidence_summary['edge_density'] if target else None}, "
            f"sparse_flag={target.evidence_summary.get('sparse_cap_hard_bucket') if target else None}, "
            f"tier={target.recommended_tier if target else None}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B11_101_acct_s0_sparse_cap_core", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b12_pendant_high_score_alt_feeding_leaf_peeled_from_core():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        a = _create_user("rb_b12_a", "rbalpha@example.com", days_ago=35, prestige_spent=20_000)
        b = _create_user("rb_b12_b", "rbbeta@example.com", days_ago=28, prestige_spent=10_000)
        c = _create_user("rb_b12_c", "rbfarm01@example.com", days_ago=20, prestige_spent=20_000_000)
        d = _create_user("rb_b12_d", "rbfarm02@example.com", days_ago=15, prestige_spent=500_000)
        guild = Guild.objects.create(name="红蓝叶子帮", founder=c)
        GuildMember.objects.create(guild=guild, user=c, is_active=True)
        GuildMember.objects.create(guild=guild, user=d, is_active=True)

        for idx, u in enumerate((a, b, c)):
            _record_access(u, ip="198.51.125.1", device_raw="c1" * 16, created_at=now - timedelta(hours=2, minutes=idx))
        for b_idx in range(3):
            slot = now - timedelta(minutes=5 + b_idx * 10)
            _record_access(
                c,
                ip="203.0.125.1",
                device_raw="c2" * 16,
                exact_raw="c8" * 16,
                stable_raw="c9" * 16,
                event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                created_at=slot,
            )
            _record_access(
                d,
                ip="203.0.125.2",
                device_raw="c3" * 16,
                exact_raw="ca" * 16,
                stable_raw="cb" * 16,
                event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                created_at=slot + timedelta(seconds=30),
            )
        # 双向高溢价 + 3 笔交易 -> market_pts=45 + stem=20 + guild_asym=15 + handoff=20 = 100
        tpl = ItemTemplate.objects.create(key="rb_b12_item", name="叶节点玉", tradeable=True, price=100_000)
        _record_tx(c.manor, d.manor, tpl, unit_price=300_000, when=now - timedelta(hours=4))
        _record_tx(d.manor, c.manor, tpl, unit_price=300_000, when=now - timedelta(hours=3))
        _record_tx(c.manor, d.manor, tpl, unit_price=300_000, when=now - timedelta(hours=2))

        clusters = detect_alt_clusters(now=now)
        by_members = {frozenset(cl.member_user_ids): cl for cl in clusters}
        core = by_members.get(frozenset({a.pk, b.pk, c.pk}))
        leaf = by_members.get(frozenset({c.pk, d.pk}))
        actual_pos = bool(
            core is not None
            and core.recommended_tier == TIER_3_TEMP_FREEZE
            and core.auto_enforceable is True
            and leaf is not None
            and leaf.pair_evidences[0].score >= 90
            and leaf.recommended_tier == TIER_2_SOFT_ISOLATE
        )
        detail = (
            f"core_tier={core.recommended_tier if core else None}, "
            f"leaf_score={leaf.pair_evidences[0].score if leaf else None}, "
            f"leaf_tier={leaf.recommended_tier if leaf else None}"
        )
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B12_pendant_ge90_alt_feeding_peeled", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b13_raid_loot_lock_end_to_end_both_directions(monkeypatch):
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        attacker, defender = build_attacker_defender(
            User,
            attacker_username="rb_b13_atk",
            defender_username="rb_b13_def",
        )
        now = timezone.now()
        create_or_renew_soft_restriction(
            user_id_1=attacker.user_id,
            user_id_2=defender.user_id,
            restriction_type=AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
            now=now,
        )
        results = []
        for idx, (atk, dfn) in enumerate(((attacker, defender), (defender, attacker))):
            report = BattleReport.objects.create(
                manor=atk,
                opponent_name=dfn.display_name,
                winner="attacker",
                battle_type="raid",
                rounds=[{"round": 1}],
                starts_at=now,
                completed_at=now,
            )
            run = build_run(run_id=880001 + idx, attacker=atk, defender=dfn)
            run.battle_rewards = {}
            stub_process_raid_battle_happy_path(monkeypatch, run, atk, dfn, report)

            calls: dict[str, Any] = {"prestige": [], "salvage": 0, "capture": [], "qixi": 0}
            monkeypatch.setattr(
                combat_battle, "_apply_prestige_changes", lambda *_a, **kw: calls["prestige"].append(kw)
            )
            monkeypatch.setattr(
                combat_battle,
                "_apply_salvage_reward",
                lambda *_a, **_kw: calls.__setitem__("salvage", calls["salvage"] + 1),
            )
            monkeypatch.setattr(combat_battle, "_apply_capture_reward", lambda *_a, **kw: calls["capture"].append(kw))
            monkeypatch.setattr(
                "gameplay.services.qixi_magpie.record_qixi_magpie_progress_from_report",
                lambda *_a, **_kw: calls.__setitem__("qixi", calls["qixi"] + 1),
            )
            monkeypatch.setattr(combat_battle, "_send_raid_battle_messages", lambda *_a, **_kw: None)
            monkeypatch.setattr(combat_battle, "_dispatch_complete_raid_task", lambda *_a, **_kw: None)
            monkeypatch.setattr(
                combat_battle,
                "evaluate_defender_repeat_loot_policy",
                lambda *_a, **_kw: RepeatLootPolicy(mode="decay", loot_multiplier=0.5, recent_looted_count_24h=1),
            )

            combat_battle.process_raid_battle(run, now=now)
            msg_run = RaidRun.objects.create(
                attacker=atk,
                defender=dfn,
                status=RaidRun.Status.RETURNING,
                is_attacker_victory=True,
                battle_rewards={
                    "loot_protection": {"mode": "decay", "multiplier": 0.5, "recent_looted_count_24h": 1},
                    "anti_farm": run.battle_rewards["anti_farm"],
                },
                loot_resources={},
                loot_items={},
                attacker_prestige_change=0,
                defender_prestige_change=0,
                battle_at=now,
                return_at=now,
            )
            _send_raid_battle_messages(msg_run)
            mail = atk.messages.order_by("-id").first()
            ok_dir = (
                calls["salvage"] == 0
                and calls["qixi"] == 0
                and calls["prestige"] == [{"allow_winner_gain": False}]
                and calls["capture"] == [{"allow_new_guest_capture": False, "allow_third_party_capture": False}]
                and run.battle_rewards["anti_farm"]["allow_loot"] is False
                and run.battle_rewards["anti_farm"]["prestige_block_reason"] == "soft_restriction_raid_loot_lock"
                and mail is not None
                and "踢馆收益保护期" in mail.body
                and "连续被掠递减" not in mail.body
            )
            results.append(ok_dir)

        actual_pos = all(results)
        detail = f"A->B={results[0]}, B->A={results[1]}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B13_raid_loot_lock_e2e_both_dirs", "BLACK", True, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_b14_market_band_lock_blocks_abnormal_trade_allows_fair():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        seller = _create_user("rb_b14_s", "rb_b14_s@example.com", days_ago=20, prestige_spent=5_000_000)
        buyer = _create_user("rb_b14_b", "rb_b14_b@example.com", days_ago=20, prestige_spent=5_000_000)
        create_or_renew_soft_restriction(
            user_id_1=seller.pk,
            user_id_2=buyer.pk,
            restriction_type=AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
            now=now,
        )
        tpl = ItemTemplate.objects.create(key="rb_b14_jade", name="市价测试玉", tradeable=True, price=1000)
        InventoryItem.objects.create(
            manor=seller.manor,
            template=tpl,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity=5,
        )
        abnormal = market_service.create_listing(seller.manor, tpl.key, 1, 2500, 7200)
        fair = market_service.create_listing(seller.manor, tpl.key, 1, 1000, 7200)
        MarketListing.objects.filter(pk__in=(abnormal.pk, fair.pk)).update(visible_at=now - timedelta(seconds=1))

        blocked = False
        try:
            market_service.purchase_listing(buyer.manor, abnormal.pk)
        except TradeValidationError as exc:
            blocked = "该挂单价格异常，暂无法成交" in str(exc)

        tx_fair = market_service.purchase_listing(buyer.manor, fair.pk)
        actual_pos = blocked and tx_fair.quantity == 1
        detail = f"abnormal_blocked={blocked}, fair_qty={tx_fair.quantity}"
        assert actual_pos, detail
        passed = True
    finally:
        _record_row("B14_market_band_lock_real_db_check", "BLACK", True, actual_pos, t0, passed, detail)


# ==============================================================================
# WHITE / BENIGN SCENARIOS (15..22)
# ==============================================================================


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w15_family_wifi_distinct_devices_pc_and_mobile_no_ban_or_freeze():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        p1 = _create_user("rb_w15_1", "dad.chen@example.com", days_ago=90, prestige_spent=5_000_000)
        p2 = _create_user("rb_w15_2", "mom.lin@example.com", days_ago=60, prestige_spent=3_000_000)
        p3 = _create_user("rb_w15_3", "kid.chen@example.com", days_ago=30, prestige_spent=1_000_000)
        for b_idx in range(3):
            slot = now - timedelta(minutes=20 + b_idx * 10)
            for idx, (u, dev, sfp, mob) in enumerate(
                (
                    (p1, "f1" * 16, "fs1" * 10 + "aa", False),
                    (p2, "f2" * 16, "fs2" * 10 + "bb", True),
                    (p3, "f3" * 16, "fs3" * 10 + "cc", True),
                )
            ):
                _record_access(
                    u,
                    ip="198.51.130.1",
                    device_raw=dev,
                    exact_raw=f"fe{idx}" * 10 + "00",
                    stable_raw=sfp,
                    is_mobile=mob,
                    event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
                    created_at=slot + timedelta(seconds=idx * 15),
                )

        clusters = detect_alt_clusters(now=now)
        summary = run_anti_alt_monitor_scan(now=now)
        actual_pos = _is_enforced_ban_or_freeze([p1.pk, p2.pk, p3.pk], now) or any(
            c.recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN} for c in clusters
        )
        detail = f"clusters={len(clusters)}, banned={summary.alts_banned}, frozen={summary.alts_temp_frozen}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W15_family_wifi_distinct_pc_mobile", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w16_same_guild_family_duo_wifi_plus_cross_ip_timing_guarded():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        husband = _create_user("rb_w16_h", "alice.wang@example.com", days_ago=90, prestige_spent=6_000_000)
        wife = _create_user("rb_w16_w", "bob.zhao@example.com", days_ago=60, prestige_spent=500_000)
        sibling = _create_user("rb_w16_s", "carol.li@example.com", days_ago=30, prestige_spent=500_000)
        guild = Guild.objects.create(name="夫妻同乐帮", founder=husband)
        for u in (husband, wife, sibling):
            GuildMember.objects.create(guild=guild, user=u, is_active=True)
        # 2 个轮换家宽动态 IP（S4 IP 共移）+ 独立设备 + 跨 IP 同步活跃时间
        for ip_idx in (1, 2):
            for u_idx, u in enumerate((husband, wife, sibling)):
                _record_access(
                    u,
                    ip=f"198.51.131.{ip_idx}",
                    device_raw=f"w{u_idx}" * 16,
                    exact_raw=f"x{u_idx}" * 16,
                    stable_raw=f"y{u_idx}" * 16,
                    created_at=now - timedelta(hours=ip_idx * 2, minutes=u_idx * 5),
                )
        for b_idx in range(3):
            slot = now - timedelta(minutes=5 + b_idx * 10)
            for u_idx, u in enumerate((husband, wife, sibling)):
                _record_access(
                    u,
                    ip=f"203.0.131.{10 + u_idx}",
                    device_raw=f"w{u_idx}" * 16,
                    exact_raw=f"x{u_idx}" * 16,
                    stable_raw=f"y{u_idx}" * 16,
                    event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                    created_at=slot + timedelta(seconds=u_idx * 30),
                )

        clusters = detect_alt_clusters(now=now)
        relevant = [c for c in clusters if set(c.member_user_ids) & {husband.pk, wife.pk, sibling.pk}]
        summary = run_anti_alt_monitor_scan(now=now)
        actual_pos = _is_enforced_ban_or_freeze([husband.pk, wife.pk, sibling.pk], now) or any(
            c.recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN} for c in relevant
        )
        tiers = [c.recommended_tier for c in relevant]
        reasons = [c.evidence_summary.get("downgraded_reason") for c in relevant]
        detail = f"tiers={tiers}, downgrade={reasons}, banned={summary.alts_banned}, frozen={summary.alts_temp_frozen}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W16_same_guild_family_wifi_timing", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w17_internet_cafe_15_users_shared_nat_no_ban_or_freeze():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        cafe_users = [
            _create_user(
                f"rb_w17_{i:02d}", f"cafe_member_{i}@example.com", days_ago=15 + i * 3, prestige_spent=10_000 * (i + 1)
            )
            for i in range(15)
        ]
        for i, u in enumerate(cafe_users):
            _record_access(
                u,
                ip="198.51.132.99",
                device_raw=f"cafe{i:02d}" + "a" * 26,
                exact_raw=f"cefp{i:02d}" + "b" * 26,
                stable_raw=f"csfp{i:02d}" + "c" * 26,
                created_at=now - timedelta(minutes=30 - i),
            )
        clusters = detect_alt_clusters(now=now)
        summary = run_anti_alt_monitor_scan(now=now)
        actual_pos = _is_enforced_ban_or_freeze([u.pk for u in cafe_users], now) or any(
            c.auto_enforceable for c in clusters
        )
        detail = f"clusters={len(clusters)}, banned={summary.alts_banned}, frozen={summary.alts_temp_frozen}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W17_internet_cafe_15_users_shared_nat", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w18_mobile_cgnat_shared_ipv4_and_ipv6_64_no_ban_or_freeze():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        v4_users = [
            _create_user(f"rb_w18_v4_{i}", f"mobv4_{i}@example.com", days_ago=15 + i * 5, prestige_spent=20_000)
            for i in range(4)
        ]
        v6_users = [
            _create_user(f"rb_w18_v6_{i}", f"mobv6_{i}@example.com", days_ago=15 + i * 5, prestige_spent=20_000)
            for i in range(4)
        ]
        for i, u in enumerate(v4_users):
            _record_access(
                u,
                ip="100.64.10.20",
                ip_prefix="100.64.10.0/24",
                device_raw=f"mv4_{i}" + "1" * 27,
                exact_raw=f"me4_{i}" + "2" * 27,
                stable_raw=f"ms4_{i}" + "3" * 27,
                is_mobile=True,
                created_at=now - timedelta(minutes=20 - i),
            )
        for i, u in enumerate(v6_users):
            _record_access(
                u,
                ip=f"2001:db8:abcd:1234::{i + 1}",
                ip_prefix="2001:db8:abcd:1234::/64",
                device_raw=f"mv6_{i}" + "4" * 27,
                exact_raw=f"me6_{i}" + "5" * 27,
                stable_raw=f"ms6_{i}" + "6" * 27,
                is_mobile=True,
                created_at=now - timedelta(minutes=20 - i),
            )
        clusters = detect_alt_clusters(now=now)
        summary = run_anti_alt_monitor_scan(now=now)
        all_ids = [u.pk for u in v4_users + v6_users]
        actual_pos = _is_enforced_ban_or_freeze(all_ids, now) or any(
            c.recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN} for c in clusters
        )
        detail = f"clusters={len(clusters)}, banned={summary.alts_banned}, frozen={summary.alts_temp_frozen}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W18_mobile_cgnat_ipv4_ipv6_64", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_w19_normal_senior_to_junior_mentor_gift_not_alt_feeding():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        since = now - timedelta(days=7)
        mentor = _create_user("rb_w19_m", "rb_w19_m@example.com", days_ago=60, prestige_spent=20_000_000)
        newbie = _create_user("rb_w19_n", "rb_w19_n@example.com", days_ago=5, prestige_spent=2_000_000)
        tpl = ItemTemplate.objects.create(key="rb_w19_sword", name="师徒过渡剑", tradeable=True, price=100_000)
        _record_tx(mentor.manor, newbie.manor, tpl, unit_price=70_000, when=now - timedelta(days=1))
        _record_tx(newbie.manor, mentor.manor, tpl, unit_price=250_000, when=now - timedelta(hours=6))

        res = analyze_pair_market_risk([(mentor.pk, newbie.pk)], since, now=now)
        summary = res[_norm(mentor.pk, newbie.pk)]
        actual_pos = summary.classification != CLASSIFICATION_MENTOR_GIFT or summary.suspicious_feeding_trades > 0
        detail = (
            f"cls={summary.classification}, gift={summary.mentor_gift_trades}, susp={summary.suspicious_feeding_trades}"
        )
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W19_normal_senior_junior_mentor_gift", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w20_quiet_server_coincidental_cross_ip_timing_only():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        users = [
            _create_user(f"rb_w20_{i}", f"quiet_player_{i}@example.com", days_ago=20 + i * 5, prestige_spent=50_000)
            for i in range(4)
        ]
        for b_idx in range(3):
            slot = now - timedelta(minutes=5 + b_idx * 10)
            for i, u in enumerate(users):
                _record_access(
                    u,
                    ip=f"203.0.135.{10 + i}",
                    device_raw=f"q{i}" * 16,
                    exact_raw=f"qe{i}" * 10 + "00",
                    stable_raw=f"qs{i}" * 10 + "00",
                    event_type=UserAccessEvent.EventType.FOCUS_SWITCH,
                    created_at=slot + timedelta(seconds=i * 25),
                )
        clusters = detect_alt_clusters(now=now)
        summary = run_anti_alt_monitor_scan(now=now)
        actual_pos = _is_enforced_ban_or_freeze([u.pk for u in users], now) or any(
            c.recommended_tier in {TIER_3_TEMP_FREEZE, TIER_4_BAN} for c in clusters
        )
        detail = (
            f"clusters={len(clusters)}, tiers={[c.recommended_tier for c in clusters]}, banned={summary.alts_banned}"
        )
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W20_quiet_server_cross_ip_timing_only", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
@override_settings(
    ANTI_ALT_AUTO_ENFORCE=True,
    ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
    ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=100,
)
def test_w21_exempt_group_suppresses_re_enforcement():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        u1 = _create_user("rb_w21_1", "rb_w21_a@example.com", days_ago=40, prestige_spent=5_000_000)
        u2 = _create_user("rb_w21_2", "rb_w21_b@example.com", days_ago=30, prestige_spent=500_000)
        u3 = _create_user("rb_w21_3", "rb_w21_c@example.com", days_ago=10, prestige_spent=10_000)
        for idx, u in enumerate((u1, u2, u3)):
            _record_access(u, ip="198.51.136.1", device_raw="e1" * 16, created_at=now - timedelta(minutes=10 - idx))
        grp = create_exempt_group_for_users([u1.pk, u2.pk, u3.pk], label="已审核家庭组", now=now)
        assert grp is not None

        summary = run_anti_alt_monitor_scan(now=now)
        actual_pos = _is_enforced_ban_or_freeze([u1.pk, u2.pk, u3.pk], now)
        detail = f"skipped_exempt={summary.skipped_exempt_clusters}, banned={summary.alts_banned}, frozen={summary.alts_temp_frozen}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W21_exempt_group_suppresses_enforce", "WHITE", False, actual_pos, t0, passed, detail)


@pytest.mark.django_db
def test_w22_single_player_phone_upgrade_and_vpn_ip_change():
    t0 = time.perf_counter()
    actual_pos = False
    passed = False
    detail = ""
    try:
        now = timezone.now()
        solo = _create_user("rb_w22_solo", "solo@example.com", days_ago=60, prestige_spent=3_000_000)
        _record_access(
            solo,
            ip="203.0.137.1",
            device_raw="old" + "0" * 29,
            exact_raw="oe" + "0" * 30,
            stable_raw="os" + "0" * 30,
            is_mobile=True,
            created_at=now - timedelta(days=5),
        )
        _record_access(
            solo,
            ip="203.0.137.2",
            device_raw="new" + "1" * 29,
            exact_raw="ne" + "1" * 30,
            stable_raw="ns" + "1" * 30,
            is_mobile=True,
            created_at=now - timedelta(hours=1),
        )
        clusters = detect_alt_clusters(now=now)
        actual_pos = len(clusters) > 0
        detail = f"clusters={len(clusters)}"
        assert not actual_pos, detail
        passed = True
    finally:
        _record_row("W22_single_player_phone_vpn_change", "WHITE", False, actual_pos, t0, passed, detail)


# ==============================================================================
# SAFETY / LIFECYCLE SCENARIOS (23..24)
# ==============================================================================


@pytest.mark.django_db
def test_s23_circuit_breaker_ratio_bool_and_investment_stats_fail_closed(monkeypatch):
    t0 = time.perf_counter()
    passed = False
    detail = ""
    try:
        now = timezone.now()
        u1 = _create_user("rb_s23_1", "rb_s23_a@example.com", days_ago=40, prestige_spent=5_000_000)
        u2 = _create_user("rb_s23_2", "rb_s23_b@example.com", days_ago=30, prestige_spent=500_000)
        u3 = _create_user("rb_s23_3", "rb_s23_c@example.com", days_ago=10, prestige_spent=10_000)
        for idx, u in enumerate((u1, u2, u3)):
            _record_access(u, ip="198.51.138.1", device_raw="9a" * 16, created_at=now - timedelta(minutes=10 - idx))

        # (a) 比例超限熔断
        with override_settings(
            ANTI_ALT_AUTO_ENFORCE=True,
            ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
            ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=1,
            ANTI_ALT_MAX_ENFORCED_USER_RATIO=0.05,
        ):
            s_ratio = run_anti_alt_monitor_scan(now=now)
        assert s_ratio.circuit_breaker_tripped is True

        # (b) bool 比例值拒绝并熔断
        with override_settings(
            ANTI_ALT_AUTO_ENFORCE=True,
            ANTI_ALT_MAX_ALLOWED_ACCOUNTS=2,
            ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION=1,
            ANTI_ALT_MAX_ENFORCED_USER_RATIO=True,
        ):
            s_bool = run_anti_alt_monitor_scan(now=now)
        assert s_bool.circuit_breaker_tripped is True
        assert "invalid_max_enforced_user_ratio" in s_bool.circuit_breaker_reason

        # (c) InvestmentStatsUnavailableError fail-closed
        import accounts.anti_alt.enforcer as enforcer_mod

        candidates = detect_alt_clusters(now=now)
        target = next(c for c in candidates if set(c.member_user_ids) == {u1.pk, u2.pk, u3.pk})
        assert target.recommended_tier in {TIER_0_WATCH, TIER_2_SOFT_ISOLATE, TIER_3_TEMP_FREEZE, TIER_4_BAN}

        def _boom(_user_ids):
            raise InvestmentStatsUnavailableError("db down")

        monkeypatch.setattr(enforcer_mod, "_load_manor_investment_stats", _boom)
        from accounts.anti_alt.enforcer import AntiAltScanSummary

        inv_summary = AntiAltScanSummary()
        res = enforce_cluster_candidate(
            target,
            summary=inv_summary,
            auto_enforce=True,
            dry_run=False,
            now=now,
            exempt_member_sets=[],
        )
        assert res is None
        assert inv_summary.investment_stats_failures == 1
        assert not _is_enforced_ban_or_freeze([u1.pk, u2.pk, u3.pk], now)

        detail = (
            f"ratio_cb={s_ratio.circuit_breaker_tripped}, "
            f"bool_cb={s_bool.circuit_breaker_tripped}, "
            f"inv_fail={inv_summary.investment_stats_failures}"
        )
        passed = True
    finally:
        _record_row("S23_circuit_breaker_and_fail_closed", "SAFETY", None, None, t0, passed, detail)


@pytest.mark.django_db
def test_s24_appeal_standalone_approve_exempt_and_superseding_ban_guard(client):
    t0 = time.perf_counter()
    passed = False
    detail = ""
    try:
        cache.clear()
        now = timezone.now()
        reviewer = User.objects.create_superuser("rb_s24_admin", "rb_s24_admin@example.com", "AdminPass123!")
        u1 = _create_user("rb_s24_1", "rb_s24_1@example.com", days_ago=40, prestige_spent=5_000_000)
        u2 = _create_user("rb_s24_2", "rb_s24_2@example.com", days_ago=30, prestige_spent=500_000)
        cluster1 = AltDetectionCluster.objects.create(
            cluster_key="rb-s24-cluster-1",
            evidence_level=AltDetectionCluster.EvidenceLevel.L1_HARD,
            confidence_score=95,
            member_user_ids=[u1.pk, u2.pk],
            evidence_summary={"rule_version": "v3.0-dual-axis"},
        )
        sanction1 = apply_account_ban(
            u2,
            action_type=AccountSanction.ActionType.ALT_BAN,
            reason="测试误封申诉",
            cluster=cluster1,
            duration_days=None,
            is_auto=True,
            now=now,
        )
        assert sanction1 is not None

        # 独立申诉 HTML（无 telemetry / chat-widget）
        token = issue_appeal_token(u2.pk, sanction_id=sanction1.pk)
        url = reverse("accounts:appeal")
        get_resp = client.get(f"{url}?token={token}", REMOTE_ADDR="198.51.140.10")
        assert get_resp.status_code == 200
        html = get_resp.content.decode("utf-8")
        assert 'data-authenticated="0"' in html
        assert "anti-alt-telemetry.js" not in html
        assert "chat-widget" not in html

        post_resp = client.post(
            url,
            {
                "token": token,
                "reason_category": AccountBanAppeal.ReasonCategory.FAMILY_WIFI,
                "player_note": "室友共用宽带",
            },
            REMOTE_ADDR="198.51.140.10",
        )
        assert post_resp.status_code == 200
        appeal = AccountBanAppeal.objects.get(user=u2, status=AccountBanAppeal.Status.PENDING)
        approved, restored_count, outcome = approve_ban_appeal_detailed(appeal, reviewer=reviewer, now=now)
        u2.refresh_from_db()
        assert approved is True and restored_count >= 1
        assert not u2.is_currently_banned(now=now)
        assert AntiAltExemptGroup.objects.filter(source_cluster_key="rb-s24-cluster-1", is_active=True).exists()

        # 旧申诉被另一团伙新封禁覆盖时必须拒绝解封
        cluster2 = AltDetectionCluster.objects.create(
            cluster_key="rb-s24-cluster-2",
            evidence_level=AltDetectionCluster.EvidenceLevel.L1_HARD,
            confidence_score=98,
            member_user_ids=[u2.pk],
            evidence_summary={"rule_version": "v3.0-dual-axis"},
        )
        sanction2 = apply_account_ban(
            u2,
            action_type=AccountSanction.ActionType.ALT_BAN,
            reason="另一起新违规",
            cluster=cluster2,
            duration_days=None,
            is_auto=True,
            now=now + timedelta(minutes=5),
        )
        assert sanction2 is not None
        stale_appeal = AccountBanAppeal.objects.create(
            user=u2,
            sanction=sanction1,
            cluster_key="rb-s24-cluster-1",
            reason_category=AccountBanAppeal.ReasonCategory.FAMILY_WIFI,
            player_note="旧申诉重放",
            status=AccountBanAppeal.Status.PENDING,
        )
        stale_ok, stale_restored, stale_code = approve_ban_appeal_detailed(
            stale_appeal, reviewer=reviewer, now=now + timedelta(minutes=10)
        )
        u2.refresh_from_db()
        assert stale_ok is False and stale_restored == 0 and stale_code == "superseded_by_other_ban"
        assert u2.is_currently_banned(now=now + timedelta(minutes=10))

        detail = f"approve={outcome} (restored={restored_count}), stale_guard={stale_code}"
        passed = True
    finally:
        _record_row("S24_appeal_e2e_and_superseding_guard", "SAFETY", None, None, t0, passed, detail)
