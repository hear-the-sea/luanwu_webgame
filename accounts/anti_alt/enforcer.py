"""Automated tiered anti-alt enforcement orchestrator (first offense alt-ban + warning, repeat 3-day main ban)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone

from accounts.models import AccountSanction, AltDetectionCluster, User, UserAccessEvent
from core.config import ANTI_ALT

from .detector import DetectedClusterCandidate, detect_alt_clusters
from .sanctions import apply_account_ban, apply_first_offense_warning, expire_all_due_temporary_bans
from .telemetry import prune_old_access_events

logger = logging.getLogger(__name__)


@dataclass
class AntiAltScanSummary:
    clusters_detected: int = 0
    watch_clusters: int = 0
    first_offenses_enforced: int = 0
    repeat_offenses_enforced: int = 0
    alts_banned: int = 0
    mains_temp_banned: int = 0
    expired_bans_cleared: int = 0
    pruned_events: int = 0
    skipped_exempt_clusters: int = 0
    dry_run: bool = False


def _load_manor_investment_stats(user_ids: list[int]) -> dict[int, tuple[int, int, int]]:
    """Return {user_id: (prestige_silver_spent, prestige, silver_plus_grain)}."""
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
    except Exception:
        logger.warning("Failed to load manor investment stats for primary selection", exc_info=True)
    return stats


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


def _is_covered_by_restored_exempt_cluster(member_ids: set[int]) -> bool:
    recent_exempt = (
        AltDetectionCluster.objects.filter(
            status=AltDetectionCluster.Status.RESTORED_EXEMPT,
        )
        .order_by("-updated_at")
        .only("member_user_ids")[:200]
    )
    for cluster in recent_exempt:
        exempt_ids = {int(uid) for uid in (cluster.member_user_ids or []) if str(uid).isdigit()}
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


def enforce_cluster_candidate(
    candidate: DetectedClusterCandidate,
    *,
    summary: AntiAltScanSummary,
    auto_enforce: bool,
    dry_run: bool,
    now: datetime,
) -> AltDetectionCluster | None:
    """Persist detection evidence and execute tiered automated enforcement when evidence is sufficient."""
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    main_ban_days = max(1, int(getattr(settings, "ANTI_ALT_MAIN_BAN_DURATION_DAYS", ANTI_ALT.MAIN_BAN_DURATION_DAYS)))
    grace_hours = max(
        1,
        int(getattr(settings, "ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS", ANTI_ALT.REPEAT_OFFENSE_GRACE_HOURS)),
    )

    member_set = set(candidate.member_user_ids)
    if _is_covered_by_restored_exempt_cluster(member_set):
        summary.skipped_exempt_clusters += 1
        return None

    users = list(
        User.objects.filter(
            pk__in=candidate.member_user_ids,
            is_staff=False,
            is_superuser=False,
            email_verified=True,
        ).exclude(ban_status=User.BanStatus.PERMANENT)
    )
    if len(users) <= max_allowed:
        return None

    # Respect admin-restored whitelisted users: exempt accounts never consume quota or get auto-banned.
    non_exempt_users = [u for u in users if not u.anti_alt_exempt]
    if len(non_exempt_users) <= max_allowed:
        if any(u.anti_alt_exempt for u in users):
            summary.skipped_exempt_clusters += 1
        return None

    manor_stats = _load_manor_investment_stats([int(u.pk) for u in non_exempt_users])
    primary_user, kept_users, bannable_excess_alts = select_primary_and_excess_alts(
        non_exempt_users,
        manor_stats=manor_stats,
        max_allowed=max_allowed,
    )
    kept_ids = [int(u.pk) for u in kept_users]

    if not candidate.auto_enforceable or not auto_enforce or not bannable_excess_alts:
        summary.watch_clusters += 1
        if dry_run:
            return None
        return _upsert_watch_cluster(
            candidate,
            primary_user=primary_user,
            kept_ids=kept_ids,
            now=now,
        )

    warned_kept = [
        u for u in kept_users if int(u.anti_alt_warning_count or 0) > 0 and u.anti_alt_last_warned_at is not None
    ]
    prior_warned_at = (
        max(u.anti_alt_last_warned_at for u in warned_kept if u.anti_alt_last_warned_at is not None)
        if warned_kept
        else None
    )
    has_prior_warning = prior_warned_at is not None
    is_repeat_offense = bool(
        has_prior_warning
        and prior_warned_at is not None
        and _is_confirmed_repeat_offense(
            bannable_excess_alts,
            prior_warned_at=prior_warned_at,
            grace_hours=grace_hours,
        )
    )

    evidence_payload: dict[str, Any] = {
        **candidate.evidence_summary,
        "primary_user_id": int(primary_user.pk),
        "primary_username": primary_user.username,
        "kept_user_ids": kept_ids,
        "banned_alt_user_ids": [int(a.pk) for a in bannable_excess_alts],
        "banned_alt_usernames": [a.username for a in bannable_excess_alts],
        "offense_stage": "repeat" if is_repeat_offense else "first",
    }

    if dry_run:
        summary.alts_banned += len(bannable_excess_alts)
        if is_repeat_offense:
            summary.repeat_offenses_enforced += 1
            if not primary_user.anti_alt_exempt and not primary_user.is_currently_banned(now=now):
                summary.mains_temp_banned += 1
        else:
            summary.first_offenses_enforced += 1
        return None

    cluster_status = (
        AltDetectionCluster.Status.ENFORCED_REPEAT
        if is_repeat_offense
        else AltDetectionCluster.Status.WARNED_FIRST_OFFENSE
    )
    # Remove any superseded L3 watch record for the exact same cluster key so Admin stays clean.
    AltDetectionCluster.objects.filter(
        cluster_key=candidate.cluster_key,
        status=AltDetectionCluster.Status.DETECTED,
    ).delete()
    cluster = AltDetectionCluster.objects.create(
        cluster_key=candidate.cluster_key,
        status=cluster_status,
        evidence_level=candidate.evidence_level,
        confidence_score=candidate.confidence_score,
        primary_user=primary_user,
        member_user_ids=candidate.member_user_ids,
        kept_user_ids=kept_ids,
        banned_alt_user_ids=[int(a.pk) for a in bannable_excess_alts],
        evidence_summary=evidence_payload,
        detected_at=now,
        enforced_at=now,
    )

    alt_reason = f"违反每人最多 {max_allowed} 个账号规则（超额小号自动封禁）"
    for alt in bannable_excess_alts:
        apply_account_ban(
            alt,
            action_type=AccountSanction.ActionType.ALT_BAN,
            reason=alt_reason,
            cluster=cluster,
            evidence_snapshot=evidence_payload,
            duration_days=None,
            is_auto=True,
            now=now,
        )
        summary.alts_banned += 1

    if is_repeat_offense:
        summary.repeat_offenses_enforced += 1
        if not primary_user.anti_alt_exempt and not primary_user.is_currently_banned(now=now):
            main_reason = f"警告后再次检测到超额小号（主号临时封禁 {main_ban_days} 天）"
            unlock_at_str = timezone.localtime(now + timedelta(days=main_ban_days)).strftime("%Y-%m-%d %H:%M")
            notice_body = (
                f"系统在发出多账号警告后再次检测到超额活跃小号，"
                f"已自动封禁新增超额小号，并对主号执行 {main_ban_days} 天临时封禁（预计解封时间：{unlock_at_str}）。"
                "如有异议请联系管理员申诉恢复。"
            )
            apply_account_ban(
                primary_user,
                action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
                reason=main_reason,
                cluster=cluster,
                evidence_snapshot=evidence_payload,
                duration_days=main_ban_days,
                is_auto=True,
                send_manor_notice=True,
                notice_title="多账号再犯临时封禁通知",
                notice_body=notice_body,
                now=now,
            )
            summary.mains_temp_banned += 1
    else:
        summary.first_offenses_enforced += 1
        # Only issue first-offense warning if primary hasn't already been warned (e.g., within 24h lag cleanup).
        if not has_prior_warning:
            apply_first_offense_warning(
                primary_user,
                banned_alt_usernames=[a.username for a in bannable_excess_alts],
                cluster=cluster,
                evidence_snapshot=evidence_payload,
                now=now,
            )

    return cluster


def run_anti_alt_monitor_scan(*, dry_run: bool = False, now: datetime | None = None) -> AntiAltScanSummary:
    """Execute one full anti-alt monitoring, expiration, enforcement, and retention cycle."""
    current = timezone.now() if now is None else now
    summary = AntiAltScanSummary(dry_run=dry_run)

    if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True):
        return summary

    if not dry_run:
        summary.expired_bans_cleared = expire_all_due_temporary_bans(now=current)

    auto_enforce = bool(getattr(settings, "ANTI_ALT_AUTO_ENFORCE", True))
    candidates = detect_alt_clusters(now=current)
    summary.clusters_detected = len(candidates)

    for candidate in candidates:
        enforce_cluster_candidate(
            candidate,
            summary=summary,
            auto_enforce=auto_enforce,
            dry_run=dry_run,
            now=current,
        )

    if not dry_run:
        summary.pruned_events = prune_old_access_events(now=current)

    return summary
