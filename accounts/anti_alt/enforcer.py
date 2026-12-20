"""Automated tiered anti-alt enforcement orchestrator (first offense alt-ban + warning, repeat 3-day main ban)."""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models import (
    AccountSanction,
    AltDetectionCluster,
    AntiAltSoftRestriction,
    User,
    UserAccessEvent,
    UserAccessSignal,
)
from core.config import ANTI_ALT
from core.utils.cache_lock import release_cache_key_if_owner
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

from .appeals import is_users_covered_by_exempt_group, load_exempt_group_member_sets
from .detector import DetectedClusterCandidate, detect_alt_clusters
from .restrictions import create_or_renew_soft_restriction
from .sanctions import (
    apply_account_ban,
    apply_first_offense_warning,
    dispatch_ban_side_effects,
    expire_all_due_temporary_bans,
    get_active_warning_window_state,
    get_next_main_ban_duration_days,
    send_system_notice_best_effort,
)
from .telemetry import prune_old_access_events

logger = logging.getLogger(__name__)

ANTI_ALT_SCAN_LOCK_KEY = "anti_alt:scan_lock"
ANTI_ALT_SCAN_LOCK_TIMEOUT_SECONDS = 600

TIER_0_WATCH = "TIER_0_WATCH"
TIER_2_SOFT_ISOLATE = "TIER_2_SOFT_ISOLATE"
TIER_3_TEMP_FREEZE = "TIER_3_TEMP_FREEZE"
TIER_4_BAN = "TIER_4_BAN"


class InvestmentStatsUnavailableError(RuntimeError):
    """Raised when manor investment stats cannot be loaded (fail-closed guard)."""


def acquire_anti_alt_scan_lock(
    *,
    lock_key: str = ANTI_ALT_SCAN_LOCK_KEY,
    timeout: int = ANTI_ALT_SCAN_LOCK_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """Acquire distributed anti-alt scan lock. Returns (token, status)."""
    lock_token = uuid.uuid4().hex
    try:
        acquired = bool(cache.add(lock_key, lock_token, timeout=timeout))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Anti-alt scan lock cache unavailable; skipping overlapping run", exc_info=True)
        return None, "unavailable"
    if not acquired:
        return None, "locked"
    return lock_token, "acquired"


def release_anti_alt_scan_lock(lock_token: str | None, *, lock_key: str = ANTI_ALT_SCAN_LOCK_KEY) -> None:
    if not lock_token:
        return
    release_cache_key_if_owner(
        lock_key,
        lock_token=lock_token,
        logger=logger,
        log_context="anti-alt scan lock release",
    )


@dataclass
class AntiAltScanSummary:
    clusters_detected: int = 0
    watch_clusters: int = 0
    first_offenses_enforced: int = 0
    repeat_offenses_enforced: int = 0
    alts_banned: int = 0
    alts_temp_frozen: int = 0
    soft_isolated_pairs: int = 0
    mains_temp_banned: int = 0
    expired_bans_cleared: int = 0
    pruned_events: int = 0
    skipped_exempt_clusters: int = 0
    enforced_skipped_by_guard: int = 0
    investment_stats_failures: int = 0
    circuit_breaker_tripped: bool = False
    circuit_breaker_reason: str = ""
    dry_run: bool = False
    dry_run_previews: list[dict[str, Any]] = field(default_factory=list)


def _load_manor_investment_stats(user_ids: list[int]) -> dict[int, tuple[int, int, int]]:
    """Return {user_id: (prestige_silver_spent, prestige, silver_plus_grain)} (fail-closed on DB errors)."""
    stats: dict[int, tuple[int, int, int]] = {}
    if not user_ids:
        return stats
    try:
        from gameplay.models import Manor

        for row in Manor.objects.filter(user_id__in=user_ids).values(
            "user_id", "prestige_silver_spent", "prestige", "silver", "grain"
        ):
            stats[int(row["user_id"])] = (
                int(row["prestige_silver_spent"] or 0),
                int(row["prestige"] or 0),
                int(row["silver"] or 0) + int(row["grain"] or 0),
            )
    except Exception as exc:
        logger.error("Failed to load manor investment stats for primary selection; aborting cluster", exc_info=True)
        raise InvestmentStatsUnavailableError("manor investment stats unavailable") from exc
    return stats


def _load_bot_user_ids_for_users(user_ids: list[int]) -> set[int]:
    """Return virtual player user_ids within the given list (fail-closed on DB errors)."""
    if not user_ids:
        return set()
    from gameplay.models import BotProfile

    return {
        int(uid)
        for uid in BotProfile.objects.filter(manor__user_id__in=user_ids).values_list("manor__user_id", flat=True)
    }


def select_primary_and_excess_alts(
    users: list[User],
    *,
    manor_stats: dict[int, tuple[int, int, int]],
    max_allowed: int,
) -> tuple[User, list[User], list[User]]:
    """Select the protected primary account, kept compliant accounts, and newest excess alts.

    - Primary account lock: highest-invested account (prestige_silver_spent -> prestige -> assets ->
      earliest registration) is locked as the main account so a newly mained account is never
      mistakenly banned as an alt.
    - Compliant quota: keeps `primary` + oldest `(max_allowed - 1)` other accounts.
    - Excess alts: all remaining accounts, ordered newest registration first.
    """
    if not users:
        raise ValueError("users must not be empty")

    def _primary_rank_key(user: User) -> tuple[int, int, int, float, int]:
        spent, prestige, assets = manor_stats.get(int(user.pk), (0, 0, 0))
        return (
            spent,
            prestige,
            assets,
            -user.date_joined.timestamp(),
            -int(user.pk),
        )

    primary = max(users, key=_primary_rank_key)
    others = [u for u in users if u.pk != primary.pk]
    # Keep oldest non-primary accounts up to quota; ban the newest registered excess account(s).
    others_by_age = sorted(others, key=lambda u: (u.date_joined, int(u.pk)))
    keep_other_count = max(0, max_allowed - 1)
    kept = [primary, *others_by_age[:keep_other_count]]
    excess_alts = list(reversed(others_by_age[keep_other_count:]))
    return primary, kept, excess_alts


def _load_restored_exempt_member_sets(*, now: datetime | None = None) -> list[set[int]]:
    """Load all RESTORED_EXEMPT cluster and active AntiAltExemptGroup member ID sets once per scan."""
    exempt_sets: list[set[int]] = []
    for cluster in (
        AltDetectionCluster.objects.filter(
            status=AltDetectionCluster.Status.RESTORED_EXEMPT,
        )
        .order_by("-updated_at")
        .only("member_user_ids")
        .iterator(chunk_size=500)
    ):
        exempt_ids = {int(uid) for uid in (cluster.member_user_ids or []) if str(uid).isdigit()}
        if exempt_ids:
            exempt_sets.append(exempt_ids)
    exempt_sets.extend(load_exempt_group_member_sets(now=now))
    return exempt_sets


def _is_covered_by_restored_exempt_cluster(
    member_ids: set[int],
    *,
    exempt_member_sets: list[set[int]] | None = None,
    now: datetime | None = None,
) -> bool:
    if not member_ids:
        return False
    sets_to_check = _load_restored_exempt_member_sets(now=now) if exempt_member_sets is None else exempt_member_sets
    for exempt_ids in sets_to_check:
        if exempt_ids and member_ids.issubset(exempt_ids):
            return True
    return False


def _is_confirmed_repeat_offense(
    excess_alts: list[User],
    *,
    prior_warned_at: datetime,
    grace_hours: int,
) -> bool:
    """Confirm repeat offense only if an excess alt was registered after warning or active after grace window."""
    grace_deadline = prior_warned_at + timedelta(hours=grace_hours)
    if any(alt.date_joined > prior_warned_at for alt in excess_alts):
        return True
    alt_ids = [int(alt.pk) for alt in excess_alts]
    return UserAccessEvent.objects.filter(
        user_id__in=alt_ids,
        created_at__gt=grace_deadline,
    ).exists()


def _upsert_watch_cluster(
    candidate: DetectedClusterCandidate,
    *,
    primary_user: User,
    kept_ids: list[int],
    now: datetime,
) -> AltDetectionCluster:
    existing = AltDetectionCluster.objects.filter(
        cluster_key=candidate.cluster_key,
        status=AltDetectionCluster.Status.DETECTED,
    ).first()
    if existing is not None:
        existing.confidence_score = candidate.confidence_score
        existing.evidence_level = candidate.evidence_level
        existing.primary_user = primary_user
        existing.member_user_ids = candidate.member_user_ids
        existing.kept_user_ids = kept_ids
        existing.evidence_summary = candidate.evidence_summary
        existing.detected_at = now
        existing.save(
            update_fields=(
                "confidence_score",
                "evidence_level",
                "primary_user",
                "member_user_ids",
                "kept_user_ids",
                "evidence_summary",
                "detected_at",
                "updated_at",
            )
        )
        return existing

    return AltDetectionCluster.objects.create(
        cluster_key=candidate.cluster_key,
        status=AltDetectionCluster.Status.DETECTED,
        evidence_level=candidate.evidence_level,
        confidence_score=candidate.confidence_score,
        primary_user=primary_user,
        member_user_ids=candidate.member_user_ids,
        kept_user_ids=kept_ids,
        banned_alt_user_ids=[],
        evidence_summary=candidate.evidence_summary,
        detected_at=now,
    )


def _compute_repeat_state(
    kept_users: list[User],
    excess_alts: list[User],
    *,
    grace_hours: int,
    now: datetime | None = None,
) -> tuple[bool, bool]:
    """Return (has_prior_warning_in_decay_window, is_repeat_offense)."""
    warning_count, prior_warned_at = get_active_warning_window_state(kept_users, now=now)
    has_prior_warning = warning_count > 0 and prior_warned_at is not None
    is_repeat_offense = bool(
        has_prior_warning
        and prior_warned_at is not None
        and _is_confirmed_repeat_offense(
            excess_alts,
            prior_warned_at=prior_warned_at,
            grace_hours=grace_hours,
        )
    )
    return has_prior_warning, is_repeat_offense


def _resolve_effective_tier(candidate: DetectedClusterCandidate, *, auto_enforce: bool) -> str | None:
    """Resolve explicit tiered enforcement action or fall back cleanly for legacy auto_enforceable callers."""
    if not auto_enforce:
        return TIER_0_WATCH
    tiered_enabled = bool(getattr(settings, "ANTI_ALT_TIERED_ENFORCEMENT_ENABLED", ANTI_ALT.TIERED_ENFORCEMENT_ENABLED))
    recommended = getattr(candidate, "recommended_tier", None)
    if tiered_enabled:
        if recommended in {TIER_2_SOFT_ISOLATE, TIER_3_TEMP_FREEZE, TIER_4_BAN}:
            return str(recommended)
        if bool(getattr(candidate, "auto_enforceable", False)):
            return TIER_4_BAN
        if recommended == TIER_0_WATCH:
            return TIER_0_WATCH
    return None


def _qualifying_s0_hard_edges(
    candidate: DetectedClusterCandidate,
    *,
    allowed_user_ids: set[int] | None = None,
) -> list[Any]:
    """Return unshielded, non-family-guarded S0 edges whose non-timing behavior score >= 25."""
    qualifying: list[Any] = []
    for ev in getattr(candidate, "pair_evidences", ()) or ():
        if allowed_user_ids is not None:
            if int(ev.user_a) not in allowed_user_ids or int(ev.user_b) not in allowed_user_ids:
                continue
        if bool(getattr(ev, "family_guarded", False)):
            continue
        metrics = getattr(ev, "metrics", None)
        raw_non_timing = (
            metrics.get("non_timing_behavior_score")
            if isinstance(metrics, dict) and "non_timing_behavior_score" in metrics
            else getattr(ev, "behavior_score", 0)
        )
        non_timing_score = int(raw_non_timing or 0)
        if non_timing_score < 25:
            continue
        if hasattr(ev, "has_unshielded_s0"):
            if bool(getattr(ev, "has_unshielded_s0", False)):
                qualifying.append(ev)
        elif bool(getattr(ev, "is_l1_hard", False)) and any(
            str(reason).startswith("S0:") for reason in (getattr(ev, "reasons", ()) or ())
        ):
            qualifying.append(ev)
    return qualifying


def _candidate_has_s0_hard_evidence(
    candidate: DetectedClusterCandidate,
    *,
    allowed_user_ids: set[int] | None = None,
) -> bool:
    """Return True iff an unshielded, non-family-guarded S0 edge also has non-timing behavior >= 25."""
    return bool(_qualifying_s0_hard_edges(candidate, allowed_user_ids=allowed_user_ids))


def _soft_isolate_candidate_pairs(
    candidate: DetectedClusterCandidate,
    *,
    non_exempt_users: list[User],
    now: datetime,
    exempt_group_sets: list[set[int]] | None = None,
) -> tuple[int, list[tuple[User, str, str]]]:
    """Create pairwise soft restrictions once per window and return deferred notices."""
    soft_days = max(1, int(getattr(settings, "ANTI_ALT_SOFT_ISOLATE_DAYS", ANTI_ALT.SOFT_ISOLATE_DAYS)))
    rule_version = str((candidate.evidence_summary or {}).get("rule_version") or "")
    user_by_id = {int(u.pk): u for u in non_exempt_users}
    allowed_ids = set(user_by_id.keys())
    pairs: set[tuple[int, int]] = set()
    for ev in getattr(candidate, "pair_evidences", ()) or ():
        ua, ub = int(ev.user_a), int(ev.user_b)
        if ua in allowed_ids and ub in allowed_ids and ua != ub:
            pairs.add((min(ua, ub), max(ua, ub)))
    if not pairs:
        sorted_ids = sorted(allowed_ids)
        for i in range(len(sorted_ids)):
            for j in range(i + 1, len(sorted_ids)):
                pairs.add((sorted_ids[i], sorted_ids[j]))

    reason = f"风控自动经济软隔离 {soft_days} 天（限制高偏离交易与战利品转移，不封号）"
    pair_count = 0
    newly_notified_user_ids: set[int] = set()
    active_exempt_groups = load_exempt_group_member_sets(now=now) if exempt_group_sets is None else exempt_group_sets

    for ua, ub in sorted(pairs):
        if is_users_covered_by_exempt_group((ua, ub), exempt_group_sets=active_exempt_groups):
            continue
        pair_newly_activated = False
        for rtype in (
            AntiAltSoftRestriction.RestrictionType.MARKET_BAND_LOCK,
            AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
        ):
            _restriction, newly_activated = create_or_renew_soft_restriction(
                user_id_1=ua,
                user_id_2=ub,
                restriction_type=rtype,
                duration_days=soft_days,
                cluster_key=candidate.cluster_key,
                rule_version=rule_version,
                reason=reason,
                now=now,
            )
            if newly_activated:
                pair_newly_activated = True
        pair_count += 1
        if pair_newly_activated:
            newly_notified_user_ids.add(ua)
            newly_notified_user_ids.add(ub)

    pending_notices: list[tuple[User, str, str]] = []
    if newly_notified_user_ids:
        notice_body = (
            f"系统检测到您的账号与关联账号存在异常高频交互或环境重合，"
            f"已自动启用为期 {soft_days} 天的经济软隔离（限制异常溢价/折价集市交易与踢馆掠夺收益），"
            "不影响正常登录与公平市价游玩。如有异议请联系管理员核实解除。"
        )
        for uid in sorted(newly_notified_user_ids):
            pending_notices.append((user_by_id[uid], "账号安全与交易隔离提醒", notice_body))
    return pair_count, pending_notices


def _count_active_human_population(*, now: datetime) -> int:
    window_days = max(1, int(getattr(settings, "ANTI_ALT_ACTIVE_WINDOW_DAYS", ANTI_ALT.ACTIVE_WINDOW_DAYS)))
    cutoff = now - timedelta(days=window_days)
    return (
        UserAccessSignal.objects.filter(
            last_seen_at__gte=cutoff,
            user__is_active=True,
            user__is_staff=False,
            user__is_superuser=False,
            user__email_verified=True,
        )
        .exclude(user__ban_status=User.BanStatus.PERMANENT)
        .values("user_id")
        .distinct()
        .count()
    )


def _evaluate_circuit_breaker(
    candidates: list[DetectedClusterCandidate],
    *,
    now: datetime,
    exempt_member_sets: list[set[int]] | None = None,
) -> tuple[bool, str]:
    """Preflight planned auto-enforcement volume and trip circuit breaker if anomalous."""
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    grace_hours = max(
        1,
        int(getattr(settings, "ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS", ANTI_ALT.REPEAT_OFFENSE_GRACE_HOURS)),
    )
    max_clusters = max(
        1,
        int(getattr(settings, "ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN", ANTI_ALT.MAX_ENFORCED_CLUSTERS_PER_SCAN)),
    )
    max_soft_isolate_clusters = max(max_clusters * 2, 20)
    max_bans = max(1, int(getattr(settings, "ANTI_ALT_MAX_BANS_PER_SCAN", ANTI_ALT.MAX_BANS_PER_SCAN)))
    raw_max_ratio = getattr(settings, "ANTI_ALT_MAX_ENFORCED_USER_RATIO", ANTI_ALT.MAX_ENFORCED_USER_RATIO)
    if isinstance(raw_max_ratio, bool):
        return True, f"invalid_max_enforced_user_ratio value={raw_max_ratio!r}"
    try:
        parsed_ratio = float(raw_max_ratio)
    except (TypeError, ValueError):
        return True, f"invalid_max_enforced_user_ratio value={raw_max_ratio!r}"
    if not math.isfinite(parsed_ratio) or parsed_ratio < 0.0 or parsed_ratio > 1.0:
        return True, f"invalid_max_enforced_user_ratio value={raw_max_ratio!r}"
    max_ratio = parsed_ratio
    min_population = max(
        1,
        int(getattr(settings, "ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION", ANTI_ALT.CIRCUIT_BREAKER_MIN_POPULATION)),
    )

    planned_clusters = 0
    planned_soft_isolate_clusters = 0
    planned_ban_user_ids: set[int] = set()

    for candidate in candidates:
        effective_tier = _resolve_effective_tier(candidate, auto_enforce=True)
        if effective_tier == TIER_0_WATCH:
            continue
        if effective_tier is None and not candidate.auto_enforceable:
            continue
        member_set = set(candidate.member_user_ids)
        if _is_covered_by_restored_exempt_cluster(member_set, exempt_member_sets=exempt_member_sets, now=now):
            continue
        member_ids = sorted(int(uid) for uid in member_set)
        try:
            bot_ids = _load_bot_user_ids_for_users(member_ids)
        except Exception:
            logger.error(
                "Failed to check BotProfile during circuit breaker preflight; tripping breaker for cluster %s",
                candidate.cluster_key,
                exc_info=True,
            )
            return True, f"bot_profile_lookup_failed cluster={candidate.cluster_key}"
        users = list(
            User.objects.filter(
                pk__in=member_ids,
                is_staff=False,
                is_superuser=False,
                is_active=True,
                email_verified=True,
            )
            .exclude(pk__in=bot_ids)
            .exclude(ban_status=User.BanStatus.PERMANENT)
        )
        non_exempt_users = [u for u in users if not u.anti_alt_exempt]
        if effective_tier == TIER_2_SOFT_ISOLATE:
            if len(non_exempt_users) >= 2:
                planned_soft_isolate_clusters += 1
            continue
        if len(non_exempt_users) <= max_allowed:
            continue
        try:
            manor_stats = _load_manor_investment_stats([int(u.pk) for u in non_exempt_users])
        except InvestmentStatsUnavailableError:
            logger.error(
                "Failed to load manor investment stats during circuit breaker preflight; tripping breaker for cluster %s",
                candidate.cluster_key,
            )
            return True, f"investment_stats_lookup_failed cluster={candidate.cluster_key}"
        primary_user, kept_users, bannable_excess_alts = select_primary_and_excess_alts(
            non_exempt_users,
            manor_stats=manor_stats,
            max_allowed=max_allowed,
        )
        alts_to_ban = [a for a in bannable_excess_alts if not a.is_currently_banned(now=now)]
        if not alts_to_ban:
            continue
        planned_clusters += 1
        planned_ban_user_ids.update(int(a.pk) for a in alts_to_ban)
        _has_prior_warning, is_repeat_offense = _compute_repeat_state(
            kept_users,
            bannable_excess_alts,
            grace_hours=grace_hours,
            now=now,
        )
        non_exempt_ids = {int(u.pk) for u in non_exempt_users}
        if is_repeat_offense and not primary_user.anti_alt_exempt and not primary_user.is_currently_banned(now=now):
            planned_ban_user_ids.add(int(primary_user.pk))
        elif (
            effective_tier == TIER_4_BAN
            and _candidate_has_s0_hard_evidence(candidate, allowed_user_ids=non_exempt_ids)
            and not primary_user.anti_alt_exempt
            and not primary_user.is_currently_banned(now=now)
        ):
            planned_ban_user_ids.add(int(primary_user.pk))

    planned_bans = len(planned_ban_user_ids)
    if planned_soft_isolate_clusters > max_soft_isolate_clusters:
        return (
            True,
            f"planned_soft_isolate_clusters={planned_soft_isolate_clusters} exceeds limit={max_soft_isolate_clusters}",
        )
    if planned_clusters > max_clusters:
        return True, f"planned_clusters={planned_clusters} exceeds limit={max_clusters}"
    if planned_bans > max_bans:
        return True, f"planned_bans={planned_bans} exceeds limit={max_bans}"
    if planned_bans > 0 and max_ratio > 0:
        active_pop = _count_active_human_population(now=now)
        if active_pop >= min_population:
            ratio = planned_bans / active_pop
            if ratio > max_ratio:
                return (
                    True,
                    f"planned_bans={planned_bans}/{active_pop} ({ratio:.2%}) exceeds ratio_limit={max_ratio:.2%}",
                )
    return False, ""


def _build_dry_run_preview(
    candidate: DetectedClusterCandidate,
    *,
    non_exempt_users: list[User],
    primary_user: User,
    kept_ids: list[int],
    alts_to_ban: list[User],
    is_repeat_offense: bool,
    auto_enforce: bool,
    effective_tier: str | None = None,
    has_s0_hard: bool = False,
    soft_isolate_days: int = 7,
    alt_first_freeze_hours: int = 48,
    now: datetime,
) -> dict[str, Any]:
    is_watch_only = effective_tier == TIER_0_WATCH or (effective_tier is None and not candidate.auto_enforceable)
    is_soft_isolate = effective_tier == TIER_2_SOFT_ISOLATE
    will_ban_main = bool(
        auto_enforce
        and not is_watch_only
        and not is_soft_isolate
        and alts_to_ban
        and (is_repeat_offense or (effective_tier == TIER_4_BAN and has_s0_hard))
        and not primary_user.anti_alt_exempt
        and not primary_user.is_currently_banned(now=now)
    )
    if not auto_enforce or is_watch_only:
        planned_action = "watch_only"
    elif is_soft_isolate:
        planned_action = f"soft_isolate_{soft_isolate_days}d"
    elif not alts_to_ban:
        planned_action = "watch_only"
    elif effective_tier == TIER_3_TEMP_FREEZE and not is_repeat_offense:
        planned_action = f"temp_freeze_alts_{alt_first_freeze_hours}h_and_warn_main"
    elif is_repeat_offense:
        planned_action = "repeat_ban_alts_and_temp_ban_main"
    elif effective_tier == TIER_4_BAN and has_s0_hard:
        planned_action = "s0_ban_alts_and_temp_ban_main"
    else:
        planned_action = "first_ban_alts_and_warn_main"
    return {
        "cluster_key": candidate.cluster_key,
        "evidence_level": candidate.evidence_level,
        "confidence_score": candidate.confidence_score,
        "member_user_ids": sorted(int(u.pk) for u in non_exempt_users),
        "primary_user_id": int(primary_user.pk),
        "kept_user_ids": kept_ids,
        "excess_alt_user_ids": [int(a.pk) for a in alts_to_ban],
        "planned_main_temp_ban": will_ban_main,
        "planned_action": planned_action,
        "is_repeat_offense": is_repeat_offense,
    }


def _persist_enforced_cluster(
    candidate: DetectedClusterCandidate,
    *,
    cluster_status: str,
    primary_user: User,
    member_ids: list[int] | None = None,
    kept_ids: list[int],
    banned_alt_ids: list[int],
    evidence_payload: dict[str, Any],
    now: datetime,
) -> AltDetectionCluster:
    """Upgrade an existing DETECTED watch row in place instead of hard-deleting watch history."""
    resolved_member_ids = sorted(member_ids) if member_ids is not None else candidate.member_user_ids
    existing_watch = (
        AltDetectionCluster.objects.select_for_update()
        .filter(
            cluster_key=candidate.cluster_key,
            status=AltDetectionCluster.Status.DETECTED,
        )
        .order_by("-detected_at", "-id")
        .first()
    )
    if existing_watch is not None:
        watch_history = list((existing_watch.evidence_summary or {}).get("watch_history") or [])
        watch_history.append(
            {
                "previous_status": existing_watch.status,
                "previous_evidence_level": existing_watch.evidence_level,
                "previous_confidence_score": existing_watch.confidence_score,
                "previous_detected_at": existing_watch.detected_at.isoformat(),
            }
        )
        merged_payload = {**evidence_payload, "watch_history": watch_history}
        existing_watch.status = cluster_status
        existing_watch.evidence_level = candidate.evidence_level
        existing_watch.confidence_score = candidate.confidence_score
        existing_watch.primary_user = primary_user
        existing_watch.member_user_ids = resolved_member_ids
        existing_watch.kept_user_ids = kept_ids
        existing_watch.banned_alt_user_ids = banned_alt_ids
        existing_watch.evidence_summary = merged_payload
        existing_watch.detected_at = now
        existing_watch.enforced_at = now
        existing_watch.save(
            update_fields=(
                "status",
                "evidence_level",
                "confidence_score",
                "primary_user",
                "member_user_ids",
                "kept_user_ids",
                "banned_alt_user_ids",
                "evidence_summary",
                "detected_at",
                "enforced_at",
                "updated_at",
            )
        )
        return existing_watch

    return AltDetectionCluster.objects.create(
        cluster_key=candidate.cluster_key,
        status=cluster_status,
        evidence_level=candidate.evidence_level,
        confidence_score=candidate.confidence_score,
        primary_user=primary_user,
        member_user_ids=resolved_member_ids,
        kept_user_ids=kept_ids,
        banned_alt_user_ids=banned_alt_ids,
        evidence_summary=evidence_payload,
        detected_at=now,
        enforced_at=now,
    )


def enforce_cluster_candidate(
    candidate: DetectedClusterCandidate,
    *,
    summary: AntiAltScanSummary,
    auto_enforce: bool,
    dry_run: bool,
    now: datetime,
    exempt_member_sets: list[set[int]] | None = None,
) -> AltDetectionCluster | None:
    """Persist detection evidence and execute tiered automated enforcement with atomic row locks."""
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    alt_first_freeze_hours = max(
        1,
        int(getattr(settings, "ANTI_ALT_ALT_FIRST_FREEZE_HOURS", ANTI_ALT.ALT_FIRST_FREEZE_HOURS)),
    )
    soft_isolate_days = max(1, int(getattr(settings, "ANTI_ALT_SOFT_ISOLATE_DAYS", ANTI_ALT.SOFT_ISOLATE_DAYS)))
    grace_hours = max(
        1,
        int(getattr(settings, "ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS", ANTI_ALT.REPEAT_OFFENSE_GRACE_HOURS)),
    )

    effective_tier = _resolve_effective_tier(candidate, auto_enforce=auto_enforce)
    is_watch_only = effective_tier == TIER_0_WATCH or (effective_tier is None and not candidate.auto_enforceable)
    is_soft_isolate = effective_tier == TIER_2_SOFT_ISOLATE

    member_set = set(candidate.member_user_ids)
    resolved_exempt_sets = (
        _load_restored_exempt_member_sets(now=now) if exempt_member_sets is None else exempt_member_sets
    )
    if _is_covered_by_restored_exempt_cluster(member_set, exempt_member_sets=resolved_exempt_sets):
        summary.skipped_exempt_clusters += 1
        return None

    sorted_member_ids = sorted(int(uid) for uid in member_set)
    try:
        bot_ids = _load_bot_user_ids_for_users(sorted_member_ids)
    except Exception:
        logger.error("Failed to check BotProfile exclusions; aborting cluster %s", candidate.cluster_key, exc_info=True)
        summary.enforced_skipped_by_guard += 1
        return None

    if dry_run or is_watch_only or is_soft_isolate:
        users = list(
            User.objects.filter(
                pk__in=sorted_member_ids,
                is_staff=False,
                is_superuser=False,
                is_active=True,
                email_verified=True,
            )
            .exclude(pk__in=bot_ids)
            .exclude(ban_status=User.BanStatus.PERMANENT)
        )
        if len(users) <= max_allowed and not is_soft_isolate:
            return None
        non_exempt_users = [u for u in users if not u.anti_alt_exempt]
        if (len(non_exempt_users) <= max_allowed and not is_soft_isolate) or len(non_exempt_users) < 2:
            if any(u.anti_alt_exempt for u in users):
                summary.skipped_exempt_clusters += 1
            return None
        try:
            manor_stats = _load_manor_investment_stats([int(u.pk) for u in non_exempt_users])
        except InvestmentStatsUnavailableError:
            summary.investment_stats_failures += 1
            return None
        primary_user, kept_users, bannable_excess_alts = select_primary_and_excess_alts(
            non_exempt_users,
            manor_stats=manor_stats,
            max_allowed=max_allowed,
        )
        kept_ids = [int(u.pk) for u in kept_users]
        alts_to_ban = [a for a in bannable_excess_alts if not a.is_currently_banned(now=now)]

        if dry_run:
            has_prior_warning, is_repeat_offense = _compute_repeat_state(
                kept_users,
                bannable_excess_alts,
                grace_hours=grace_hours,
                now=now,
            )
            del has_prior_warning
            has_s0_hard = _candidate_has_s0_hard_evidence(
                candidate,
                allowed_user_ids={int(u.pk) for u in non_exempt_users},
            )
            preview = _build_dry_run_preview(
                candidate,
                non_exempt_users=non_exempt_users,
                primary_user=primary_user,
                kept_ids=kept_ids,
                alts_to_ban=alts_to_ban,
                is_repeat_offense=is_repeat_offense,
                auto_enforce=auto_enforce,
                effective_tier=effective_tier,
                has_s0_hard=has_s0_hard,
                soft_isolate_days=soft_isolate_days,
                alt_first_freeze_hours=alt_first_freeze_hours,
                now=now,
            )
            summary.dry_run_previews.append(preview)
            if is_watch_only or is_soft_isolate or not alts_to_ban:
                summary.watch_clusters += 1
                return None
            summary.alts_banned += len(alts_to_ban)
            if effective_tier == TIER_3_TEMP_FREEZE and not is_repeat_offense:
                summary.alts_temp_frozen += len(alts_to_ban)
            if is_repeat_offense or (effective_tier == TIER_4_BAN and has_s0_hard):
                summary.repeat_offenses_enforced += 1
                if not primary_user.anti_alt_exempt and not primary_user.is_currently_banned(now=now):
                    summary.mains_temp_banned += 1
            else:
                summary.first_offenses_enforced += 1
            return None

        if is_soft_isolate:
            pending_soft_notices: list[tuple[User, str, str]] = []
            pair_count = 0
            with transaction.atomic():
                # Re-query active exempt groups inside transaction to close concurrent approval races.
                fresh_exempt_groups = load_exempt_group_member_sets(now=now)
                if is_users_covered_by_exempt_group(member_set, exempt_group_sets=fresh_exempt_groups):
                    summary.skipped_exempt_clusters += 1
                    return None
                cluster = _upsert_watch_cluster(
                    candidate,
                    primary_user=primary_user,
                    kept_ids=kept_ids,
                    now=now,
                )
                pair_count, pending_soft_notices = _soft_isolate_candidate_pairs(
                    candidate,
                    non_exempt_users=non_exempt_users,
                    now=now,
                    exempt_group_sets=fresh_exempt_groups,
                )
            summary.watch_clusters += 1
            summary.soft_isolated_pairs += pair_count
            for target_user, title, body in pending_soft_notices:
                send_system_notice_best_effort(target_user, title=title, body=body)
            return cluster

        summary.watch_clusters += 1
        return _upsert_watch_cluster(
            candidate,
            primary_user=primary_user,
            kept_ids=kept_ids,
            now=now,
        )

    pending_side_effects: list[dict[str, Any]] = []
    pending_warnings: list[tuple[User, str, str]] = []
    enforced_cluster: AltDetectionCluster | None = None
    alts_banned_count = 0
    main_temp_banned = False
    is_repeat_offense = False

    with transaction.atomic():
        if _is_covered_by_restored_exempt_cluster(member_set, exempt_member_sets=resolved_exempt_sets, now=now):
            summary.skipped_exempt_clusters += 1
            return None
        # Re-query live exempt groups inside transaction to prevent racing concurrent appeal approval.
        if is_users_covered_by_exempt_group(member_set, now=now):
            summary.skipped_exempt_clusters += 1
            return None

        # Lock candidate users in ascending PK order to avoid deadlocks and re-validate every safety guard.
        locked_all = list(User.objects.select_for_update().filter(pk__in=sorted_member_ids).order_by("pk"))
        try:
            locked_bot_ids = _load_bot_user_ids_for_users([int(u.pk) for u in locked_all])
        except Exception:
            logger.error(
                "Failed to re-check BotProfile under lock; aborting cluster %s", candidate.cluster_key, exc_info=True
            )
            summary.enforced_skipped_by_guard += 1
            return None

        users = [
            u
            for u in locked_all
            if (
                not u.is_staff
                and not u.is_superuser
                and u.is_active
                and u.email_verified
                and u.ban_status != User.BanStatus.PERMANENT
                and int(u.pk) not in locked_bot_ids
            )
        ]
        if len(users) <= max_allowed:
            return None

        non_exempt_users = [u for u in users if not u.anti_alt_exempt]
        if len(non_exempt_users) <= max_allowed:
            if any(u.anti_alt_exempt for u in users):
                summary.skipped_exempt_clusters += 1
            return None

        try:
            manor_stats = _load_manor_investment_stats([int(u.pk) for u in non_exempt_users])
        except InvestmentStatsUnavailableError:
            summary.investment_stats_failures += 1
            return None

        primary_user, kept_users, bannable_excess_alts = select_primary_and_excess_alts(
            non_exempt_users,
            manor_stats=manor_stats,
            max_allowed=max_allowed,
        )
        kept_ids = [int(u.pk) for u in kept_users]
        alts_to_ban = [a for a in bannable_excess_alts if not a.is_currently_banned(now=now)]
        if not alts_to_ban:
            summary.enforced_skipped_by_guard += 1
            return None

        has_prior_warning, is_repeat_offense = _compute_repeat_state(
            kept_users,
            bannable_excess_alts,
            grace_hours=grace_hours,
            now=now,
        )
        qualifying_s0_edges = _qualifying_s0_hard_edges(
            candidate,
            allowed_user_ids={int(u.pk) for u in non_exempt_users},
        )
        has_s0_hard = bool(qualifying_s0_edges)
        escalate_to_tier4 = bool(
            effective_tier == TIER_4_BAN
            or (effective_tier == TIER_3_TEMP_FREEZE and is_repeat_offense)
            or (effective_tier is None and is_repeat_offense)
        )
        freeze_alts_only = bool(effective_tier == TIER_3_TEMP_FREEZE and not is_repeat_offense)
        ban_main_now = bool(is_repeat_offense or (effective_tier == TIER_4_BAN and has_s0_hard))
        enforced_tier_label = (
            TIER_3_TEMP_FREEZE if freeze_alts_only else (TIER_4_BAN if escalate_to_tier4 else "LEGACY_FIRST_OFFENSE")
        )
        evidence_payload: dict[str, Any] = {
            **candidate.evidence_summary,
            "primary_user_id": int(primary_user.pk),
            "primary_username": primary_user.username,
            "kept_user_ids": kept_ids,
            "banned_alt_user_ids": [int(a.pk) for a in alts_to_ban],
            "banned_alt_usernames": [a.username for a in alts_to_ban],
            "offense_stage": "repeat" if is_repeat_offense else "first",
            "enforced_tier": enforced_tier_label,
        }
        cluster_status = (
            AltDetectionCluster.Status.ENFORCED_REPEAT
            if ban_main_now
            else AltDetectionCluster.Status.WARNED_FIRST_OFFENSE
        )
        enforced_cluster = _persist_enforced_cluster(
            candidate,
            cluster_status=cluster_status,
            primary_user=primary_user,
            member_ids=[int(u.pk) for u in non_exempt_users],
            kept_ids=kept_ids,
            banned_alt_ids=[int(a.pk) for a in alts_to_ban],
            evidence_payload=evidence_payload,
            now=now,
        )

        if freeze_alts_only:
            alt_reason = f"违反每人最多 {max_allowed} 个账号规则（超额小号冷静冻结 {alt_first_freeze_hours} 小时）"
            alt_duration_hours: int | None = alt_first_freeze_hours
        else:
            alt_reason = f"违反每人最多 {max_allowed} 个账号规则（超额小号自动封禁）"
            alt_duration_hours = None

        actually_banned_alts: list[User] = []
        for alt in alts_to_ban:
            sanction = apply_account_ban(
                alt,
                action_type=AccountSanction.ActionType.ALT_BAN,
                reason=alt_reason,
                cluster=enforced_cluster,
                evidence_snapshot=evidence_payload,
                duration_days=None,
                duration_hours=alt_duration_hours,
                is_auto=True,
                now=now,
                defer_side_effects=True,
            )
            if sanction is None:
                summary.enforced_skipped_by_guard += 1
                continue
            actually_banned_alts.append(alt)
            pending_side_effects.append(
                {
                    "user": alt,
                    "action_type": AccountSanction.ActionType.ALT_BAN,
                    "sanction_id": int(sanction.pk),
                }
            )
        alts_banned_count = len(actually_banned_alts)
        if not actually_banned_alts:
            # Roll back cluster creation/upgrade if every alt was skipped under lock.
            transaction.set_rollback(True)
            return None

        if alts_banned_count != len(alts_to_ban):
            evidence_payload["banned_alt_user_ids"] = [int(a.pk) for a in actually_banned_alts]
            evidence_payload["banned_alt_usernames"] = [a.username for a in actually_banned_alts]
            enforced_cluster.banned_alt_user_ids = [int(a.pk) for a in actually_banned_alts]
            enforced_cluster.evidence_summary = evidence_payload
            enforced_cluster.save(update_fields=("banned_alt_user_ids", "evidence_summary", "updated_at"))

        if ban_main_now:
            if not primary_user.anti_alt_exempt and not primary_user.is_currently_banned(now=now):
                main_ban_days = get_next_main_ban_duration_days(primary_user, now=now)
                unlock_at_str = timezone.localtime(now + timedelta(days=main_ban_days)).strftime("%Y-%m-%d %H:%M")
                if is_repeat_offense:
                    main_reason = f"警告后再次检测到超额小号（主号临时封禁 {main_ban_days} 天）"
                    notice_title = "多账号再犯临时封禁通知"
                    notice_body = (
                        f"系统在发出多账号警告后再次检测到超额活跃小号，"
                        f"已自动永久封禁新增超额小号，并对主号执行 {main_ban_days} 天临时封禁（预计解封时间：{unlock_at_str}）。"
                        "如有异议请联系管理员申诉恢复。"
                    )
                else:
                    s0_is_email = any(
                        "邮箱" in str(reason) or "EMAIL" in str(reason).upper()
                        for ev in qualifying_s0_edges
                        for reason in (getattr(ev, "reasons", ()) or ())
                        if str(reason).startswith("S0:")
                    )
                    s0_label = "同源邮箱强铁证" if s0_is_email else "高危强铁证"
                    s0_title_label = "同源邮箱" if s0_is_email else "高危"
                    main_reason = f"检测到{s0_label}超额小号（主号临时封禁 {main_ban_days} 天）"
                    notice_title = f"多账号{s0_title_label}临时封禁通知"
                    notice_body = (
                        f"系统检测到{s0_label}超额活跃小号，"
                        f"已自动永久封禁超额小号，并对主号执行 {main_ban_days} 天临时封禁（预计解封时间：{unlock_at_str}）。"
                        "如有异议请联系管理员申诉恢复。"
                    )
                main_sanction = apply_account_ban(
                    primary_user,
                    action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
                    reason=main_reason,
                    cluster=enforced_cluster,
                    evidence_snapshot=evidence_payload,
                    duration_days=main_ban_days,
                    is_auto=True,
                    now=now,
                    defer_side_effects=True,
                )
                if main_sanction is not None:
                    main_temp_banned = True
                    pending_side_effects.append(
                        {
                            "user": primary_user,
                            "action_type": AccountSanction.ActionType.MAIN_TEMP_BAN,
                            "sanction_id": int(main_sanction.pk),
                            "send_manor_notice": True,
                            "notice_title": notice_title,
                            "notice_body": notice_body,
                        }
                    )
        elif not has_prior_warning:
            warning_sanction = apply_first_offense_warning(
                primary_user,
                banned_alt_usernames=[a.username for a in actually_banned_alts],
                cluster=enforced_cluster,
                evidence_snapshot=evidence_payload,
                alt_freeze_hours=alt_first_freeze_hours if freeze_alts_only else None,
                now=now,
                defer_side_effects=True,
            )
            if warning_sanction is not None:
                fresh_notice = (
                    User.objects.filter(pk=primary_user.pk).values_list("anti_alt_pending_notice", flat=True).first()
                )
                warning_body = str(fresh_notice or warning_sanction.reason)
                pending_warnings.append((primary_user, "多账号违规警告通知", warning_body))

    summary.alts_banned += alts_banned_count
    if freeze_alts_only:
        summary.alts_temp_frozen += alts_banned_count
    if is_repeat_offense:
        summary.repeat_offenses_enforced += 1
    else:
        summary.first_offenses_enforced += 1
    if ban_main_now and main_temp_banned:
        summary.mains_temp_banned += 1

    # Run session kicks and notices only after the entire cluster transaction commits.
    for effect in pending_side_effects:
        dispatch_ban_side_effects(**effect)
    for target_user, title, body in pending_warnings:
        send_system_notice_best_effort(target_user, title=title, body=body)

    return enforced_cluster


def run_anti_alt_monitor_scan(*, dry_run: bool = False, now: datetime | None = None) -> AntiAltScanSummary:
    """Execute one full anti-alt monitoring, expiration, enforcement, and retention cycle."""
    current = timezone.now() if now is None else now
    summary = AntiAltScanSummary(dry_run=dry_run)

    if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True):
        return summary

    if not dry_run:
        summary.expired_bans_cleared = expire_all_due_temporary_bans(now=current)

    auto_enforce = bool(getattr(settings, "ANTI_ALT_AUTO_ENFORCE", False))
    candidates = detect_alt_clusters(now=current)
    summary.clusters_detected = len(candidates)

    exempt_member_sets = _load_restored_exempt_member_sets(now=current) if candidates else []

    if auto_enforce and not dry_run and candidates:
        tripped, reason = _evaluate_circuit_breaker(
            candidates,
            now=current,
            exempt_member_sets=exempt_member_sets,
        )
        if tripped:
            summary.circuit_breaker_tripped = True
            summary.circuit_breaker_reason = reason
            logger.error("Anti-alt circuit breaker TRIPPED; falling back to watch-only: %s", reason)
            auto_enforce = False

    for candidate in candidates:
        enforce_cluster_candidate(
            candidate,
            summary=summary,
            auto_enforce=auto_enforce,
            dry_run=dry_run,
            now=current,
            exempt_member_sets=exempt_member_sets,
        )

    if not dry_run:
        summary.pruned_events = prune_old_access_events(now=current)

    return summary
