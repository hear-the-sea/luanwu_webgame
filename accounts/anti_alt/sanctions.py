"""Account sanction execution, automatic expiration, warning delivery, and admin restoration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import AccountSanction, AltDetectionCluster, User
from accounts.utils import invalidate_user_sessions
from core.config import ANTI_ALT
from core.utils.infrastructure import DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS

from .restrictions import expire_due_soft_restrictions, revoke_restrictions_for_users

logger = logging.getLogger(__name__)


def _format_local_datetime(dt: datetime) -> str:
    local_dt = timezone.localtime(dt)
    return local_dt.strftime("%Y-%m-%d %H:%M")


def format_ban_message(user: User, *, now: datetime | None = None) -> str:
    """Build a clear player-facing ban message without leaking internal detection signals."""
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    reason = (user.ban_reason or f"违反每人最多 {max_allowed} 个账号的游戏规则").strip()
    if user.ban_status == User.BanStatus.TEMPORARY and user.banned_until is not None:
        return (
            f"该账号已被临时封禁（{reason}），预计解封时间：{_format_local_datetime(user.banned_until)}。"
            "如有异议，请提交申诉复核。"
        )
    return f"该账号已被封禁（{reason}）。如有异议，请提交申诉复核。"


def expire_due_temporary_ban(user: User, *, now: datetime | None = None) -> bool:
    """Clear an expired temporary ban on a single user atomically."""
    current = timezone.now() if now is None else now
    if not user.has_expired_temporary_ban(now=current):
        return False

    with transaction.atomic():
        locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
        if locked_user is None or not locked_user.has_expired_temporary_ban(now=current):
            return False
        locked_user.ban_status = User.BanStatus.NONE
        locked_user.banned_until = None
        locked_user.ban_reason = ""
        locked_user.save(update_fields=("ban_status", "banned_until", "ban_reason"))
        AccountSanction.objects.filter(
            user_id=locked_user.pk,
            status=AccountSanction.Status.ACTIVE,
            action_type__in=(
                AccountSanction.ActionType.ALT_BAN,
                AccountSanction.ActionType.MAIN_TEMP_BAN,
                AccountSanction.ActionType.MANUAL_BAN,
            ),
            expires_at__isnull=False,
            expires_at__lte=current,
        ).update(status=AccountSanction.Status.EXPIRED)

    user.ban_status = User.BanStatus.NONE
    user.banned_until = None
    user.ban_reason = ""
    return True


def expire_all_due_temporary_bans(*, now: datetime | None = None, batch_size: int = 500, max_batches: int = 20) -> int:
    """Batch-expire all temporary bans whose deadline has passed without over-expiring concurrent updates."""
    current = timezone.now() if now is None else now
    normalized_batch_size = max(1, int(batch_size))
    total_expired = 0
    for _ in range(max(1, int(max_batches))):
        due_user_ids = list(
            User.objects.filter(
                ban_status=User.BanStatus.TEMPORARY,
                banned_until__isnull=False,
                banned_until__lte=current,
            )
            .order_by("pk")
            .values_list("pk", flat=True)[:normalized_batch_size]
        )
        if not due_user_ids:
            break

        with transaction.atomic():
            actual_expired_ids = list(
                User.objects.select_for_update()
                .filter(
                    pk__in=sorted(int(uid) for uid in due_user_ids),
                    ban_status=User.BanStatus.TEMPORARY,
                    banned_until__isnull=False,
                    banned_until__lte=current,
                )
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            if actual_expired_ids:
                User.objects.filter(pk__in=actual_expired_ids).update(
                    ban_status=User.BanStatus.NONE,
                    banned_until=None,
                    ban_reason="",
                )
                AccountSanction.objects.filter(
                    user_id__in=actual_expired_ids,
                    status=AccountSanction.Status.ACTIVE,
                    action_type__in=(
                        AccountSanction.ActionType.ALT_BAN,
                        AccountSanction.ActionType.MAIN_TEMP_BAN,
                        AccountSanction.ActionType.MANUAL_BAN,
                    ),
                    expires_at__isnull=False,
                    expires_at__lte=current,
                ).update(status=AccountSanction.Status.EXPIRED)
                total_expired += len(actual_expired_ids)

        if len(due_user_ids) < normalized_batch_size:
            break
    expire_due_soft_restrictions(now=current, batch_size=normalized_batch_size, max_batches=max_batches)
    return total_expired


def get_active_warning_window_state(
    kept_users: list[User],
    *,
    now: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Return (active_warning_count, latest_warned_at) within the rolling warning decay window."""
    if not kept_users:
        return 0, None
    current = timezone.now() if now is None else now
    decay_days = max(1, int(getattr(settings, "ANTI_ALT_WARNING_DECAY_DAYS", ANTI_ALT.WARNING_DECAY_DAYS)))
    cutoff = current - timedelta(days=decay_days)
    kept_ids = [int(u.pk) for u in kept_users if u.pk]

    recent_sanctions = list(
        AccountSanction.objects.filter(
            user_id__in=kept_ids,
            action_type__in=(
                AccountSanction.ActionType.WARNING,
                AccountSanction.ActionType.MAIN_TEMP_BAN,
            ),
            status__in=(
                AccountSanction.Status.ACTIVE,
                AccountSanction.Status.EXPIRED,
            ),
            starts_at__gte=cutoff,
        ).values_list("starts_at", flat=True)
    )
    if recent_sanctions:
        return len(recent_sanctions), max(recent_sanctions)

    # Do not resurrect warnings explicitly pardoned/restored via AccountSanction rows.
    if AccountSanction.objects.filter(
        user_id__in=kept_ids,
        action_type__in=(
            AccountSanction.ActionType.WARNING,
            AccountSanction.ActionType.MAIN_TEMP_BAN,
        ),
    ).exists():
        return 0, None

    # Backwards-compatibility fallback for records/tests setting User fields without AccountSanction rows.
    legacy_warned = [
        u
        for u in kept_users
        if (
            int(u.anti_alt_warning_count or 0) > 0
            and u.anti_alt_last_warned_at is not None
            and u.anti_alt_last_warned_at >= cutoff
        )
    ]
    if not legacy_warned:
        return 0, None
    latest = max(u.anti_alt_last_warned_at for u in legacy_warned if u.anti_alt_last_warned_at is not None)
    total = sum(int(u.anti_alt_warning_count or 0) for u in legacy_warned)
    return total, latest


def get_next_main_ban_duration_days(primary_user: User, *, now: datetime | None = None) -> int:
    """Compute escalating main-account temp ban duration (3d -> 7d -> 30d) within decay window."""
    current = timezone.now() if now is None else now
    decay_days = max(1, int(getattr(settings, "ANTI_ALT_WARNING_DECAY_DAYS", ANTI_ALT.WARNING_DECAY_DAYS)))
    cutoff = current - timedelta(days=decay_days)
    ladder_raw = getattr(settings, "ANTI_ALT_MAIN_REPEAT_BAN_LADDER_DAYS", ANTI_ALT.MAIN_REPEAT_BAN_LADDER_DAYS)
    ladder = tuple(max(1, int(d)) for d in ladder_raw) or (ANTI_ALT.MAIN_BAN_DURATION_DAYS,)
    configured_first = max(
        1, int(getattr(settings, "ANTI_ALT_MAIN_BAN_DURATION_DAYS", ANTI_ALT.MAIN_BAN_DURATION_DAYS))
    )
    if configured_first != ladder[0]:
        ladder = (configured_first, *(max(configured_first, d) for d in ladder[1:]))

    prior_main_bans = AccountSanction.objects.filter(
        user_id=primary_user.pk,
        action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
        status__in=(AccountSanction.Status.ACTIVE, AccountSanction.Status.EXPIRED),
        starts_at__gte=cutoff,
    ).count()
    idx = min(prior_main_bans, len(ladder) - 1)
    return int(ladder[idx])


def send_system_notice_best_effort(user: User, *, title: str, body: str) -> None:
    try:
        from gameplay.models import Manor
        from gameplay.services.utils.messages import create_message

        manor = Manor.objects.filter(user_id=user.pk).first()
        if manor is None:
            return
        create_message(manor=manor, kind="system", title=title, body=body)
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to send anti-alt system message to user %s", user.pk, exc_info=True)


def _send_system_notice_best_effort(user: User, *, title: str, body: str) -> None:
    send_system_notice_best_effort(user, title=title, body=body)


def dispatch_ban_side_effects(
    user: User,
    *,
    action_type: str,
    sanction_id: int | None = None,
    send_manor_notice: bool = False,
    notice_title: str = "",
    notice_body: str = "",
) -> bool:
    """Kick active sessions and deliver optional system notice outside DB locks."""
    kicked = invalidate_user_sessions(int(user.pk))
    if not kicked:
        logger.error(
            "Failed to invalidate active sessions after ban: user_id=%s action_type=%s sanction_id=%s",
            user.pk,
            action_type,
            sanction_id,
            extra={"user_id": int(user.pk), "action_type": action_type, "sanction_id": sanction_id},
        )
    if send_manor_notice and notice_title and notice_body:
        send_system_notice_best_effort(user, title=notice_title, body=notice_body)
    return kicked


def _auto_sanction_guard_reason(
    locked_user: User,
    *,
    current: datetime,
    reject_currently_banned: bool,
) -> str | None:
    if locked_user.is_staff or locked_user.is_superuser:
        return "staff_or_superuser"
    if not locked_user.is_active:
        return "inactive_user"
    if locked_user.anti_alt_exempt:
        return "anti_alt_exempt"
    if locked_user.ban_status == User.BanStatus.PERMANENT:
        return "already_permanent_banned"
    if reject_currently_banned and locked_user.is_currently_banned(now=current):
        return "already_currently_banned"
    from gameplay.models import BotProfile

    # Fail-closed: let DB errors bubble up instead of silently treating bots as humans.
    if BotProfile.objects.filter(manor__user_id=locked_user.pk).exists():
        return "virtual_bot_profile"
    return None


def apply_account_ban(
    user: User,
    *,
    action_type: str,
    reason: str,
    cluster: AltDetectionCluster | None = None,
    evidence_snapshot: dict[str, Any] | None = None,
    duration_days: int | None = None,
    duration_hours: int | None = None,
    is_auto: bool = True,
    created_by: User | None = None,
    send_manor_notice: bool = False,
    notice_title: str = "",
    notice_body: str = "",
    now: datetime | None = None,
    defer_side_effects: bool = False,
) -> AccountSanction | None:
    """Ban a user (temporary or permanent), persist audit log, and revoke active sessions."""
    if duration_days is not None and duration_days <= 0:
        raise ValueError("duration_days must be positive")
    if duration_hours is not None and duration_hours <= 0:
        raise ValueError("duration_hours must be positive")
    current = timezone.now() if now is None else now
    if duration_hours is not None:
        expires_at = current + timedelta(hours=duration_hours)
    elif duration_days is not None:
        expires_at = current + timedelta(days=duration_days)
    else:
        expires_at = None
    new_ban_status = User.BanStatus.TEMPORARY if expires_at is not None else User.BanStatus.PERMANENT

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if is_auto:
            guard_reason = _auto_sanction_guard_reason(
                locked_user,
                current=current,
                reject_currently_banned=True,
            )
            if guard_reason is not None:
                logger.warning(
                    "Skipped auto ban under row lock: user_id=%s action_type=%s guard=%s",
                    locked_user.pk,
                    action_type,
                    guard_reason,
                )
                return None
        elif locked_user.ban_status == User.BanStatus.PERMANENT and new_ban_status == User.BanStatus.TEMPORARY:
            logger.warning(
                "Refused to downgrade permanent ban to temporary ban via apply_account_ban: user_id=%s",
                locked_user.pk,
            )
            return None

        locked_user.ban_status = new_ban_status
        locked_user.banned_until = expires_at
        locked_user.ban_reason = reason[:255]
        update_fields = ["ban_status", "banned_until", "ban_reason"]
        if action_type == AccountSanction.ActionType.MAIN_TEMP_BAN:
            locked_user.anti_alt_warning_count = int(locked_user.anti_alt_warning_count or 0) + 1
            locked_user.anti_alt_last_warned_at = current
            update_fields.extend(["anti_alt_warning_count", "anti_alt_last_warned_at"])
        locked_user.save(update_fields=update_fields)
        user.ban_status = locked_user.ban_status
        user.banned_until = locked_user.banned_until
        user.ban_reason = locked_user.ban_reason
        if action_type == AccountSanction.ActionType.MAIN_TEMP_BAN:
            user.anti_alt_warning_count = locked_user.anti_alt_warning_count
            user.anti_alt_last_warned_at = locked_user.anti_alt_last_warned_at

        sanction = AccountSanction.objects.create(
            user=locked_user,
            cluster=cluster,
            action_type=action_type,
            status=AccountSanction.Status.ACTIVE,
            reason=reason[:255],
            evidence_snapshot=evidence_snapshot or {},
            starts_at=current,
            expires_at=expires_at,
            is_auto=is_auto,
            created_by=created_by,
        )

    if not defer_side_effects:
        dispatch_ban_side_effects(
            user,
            action_type=action_type,
            sanction_id=int(sanction.pk),
            send_manor_notice=send_manor_notice,
            notice_title=notice_title,
            notice_body=notice_body,
        )
    return sanction


def apply_first_offense_warning(
    primary_user: User,
    *,
    banned_alt_usernames: list[str],
    cluster: AltDetectionCluster | None = None,
    evidence_snapshot: dict[str, Any] | None = None,
    alt_freeze_hours: int | None = None,
    now: datetime | None = None,
    defer_side_effects: bool = False,
) -> AccountSanction | None:
    """Warn the primary account on first excess-alt offense without banning it."""
    current = timezone.now() if now is None else now
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    ban_days = max(1, int(getattr(settings, "ANTI_ALT_MAIN_BAN_DURATION_DAYS", ANTI_ALT.MAIN_BAN_DURATION_DAYS)))
    banned_count = len(banned_alt_usernames)
    if alt_freeze_hours is not None:
        action_desc = f"临时冻结 {int(alt_freeze_hours)} 小时"
    else:
        action_desc = "封禁"
    reason = f"首次检测到超额小号（已{action_desc} {banned_count} 个超额小号），主号予以警告"
    notice_body = (
        f"系统检测到你的关联环境下存在超出「每人最多 {max_allowed} 个账号」上限的活跃账号，"
        f"已按规则自动对最晚注册的 {banned_count} 个超额小号执行{action_desc}，本次仅对主号予以警告。"
        f"请勿继续注册或登录第 {max_allowed + 1} 个及以上账号；如后续再次检测到超额小号，"
        f"系统将永久封禁超额小号，并对主号执行 {ban_days} 天起的临时封禁（再次违规时长将逐次递增）。如有异议，请提交申诉复核。"
    )

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=primary_user.pk)
        guard_reason = _auto_sanction_guard_reason(
            locked_user,
            current=current,
            reject_currently_banned=False,
        )
        if guard_reason is not None:
            logger.warning(
                "Skipped auto warning under row lock: user_id=%s guard=%s",
                locked_user.pk,
                guard_reason,
            )
            return None
        locked_user.anti_alt_warning_count = int(locked_user.anti_alt_warning_count or 0) + 1
        locked_user.anti_alt_last_warned_at = current
        locked_user.anti_alt_pending_notice = notice_body[:500]
        locked_user.save(
            update_fields=(
                "anti_alt_warning_count",
                "anti_alt_last_warned_at",
                "anti_alt_pending_notice",
            )
        )
        sanction = AccountSanction.objects.create(
            user=locked_user,
            cluster=cluster,
            action_type=AccountSanction.ActionType.WARNING,
            status=AccountSanction.Status.ACTIVE,
            reason=reason[:255],
            evidence_snapshot=evidence_snapshot or {},
            starts_at=current,
            expires_at=None,
            is_auto=True,
        )

    if not defer_side_effects:
        send_system_notice_best_effort(
            primary_user,
            title="多账号违规警告通知",
            body=notice_body,
        )
    return sanction


def restore_user_account(
    user: User,
    *,
    admin_user: User | None = None,
    restore_note: str = "",
    grant_exempt: bool = True,
    clear_warnings: bool = False,
    now: datetime | None = None,
) -> bool:
    """Restore a banned user account and mark active ban sanctions as restored."""
    current = timezone.now() if now is None else now
    note = (restore_note or "管理员后台手动恢复账号").strip()[:255]

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        was_banned = locked_user.ban_status != User.BanStatus.NONE
        locked_user.ban_status = User.BanStatus.NONE
        locked_user.banned_until = None
        locked_user.ban_reason = ""
        update_fields = ["ban_status", "banned_until", "ban_reason"]
        exempt_granted = False
        if grant_exempt and not locked_user.anti_alt_exempt:
            locked_user.anti_alt_exempt = True
            update_fields.append("anti_alt_exempt")
            exempt_granted = True
        warnings_cleared = False
        if clear_warnings:
            warnings_cleared = bool(
                int(locked_user.anti_alt_warning_count or 0) > 0
                or locked_user.anti_alt_last_warned_at is not None
                or bool(locked_user.anti_alt_pending_notice)
            )
            locked_user.anti_alt_warning_count = 0
            locked_user.anti_alt_last_warned_at = None
            locked_user.anti_alt_pending_notice = ""
            update_fields.extend(
                [
                    "anti_alt_warning_count",
                    "anti_alt_last_warned_at",
                    "anti_alt_pending_notice",
                ]
            )
        locked_user.save(update_fields=update_fields)

        updated_sanctions = AccountSanction.objects.filter(
            user_id=locked_user.pk,
            status=AccountSanction.Status.ACTIVE,
            action_type__in=(
                AccountSanction.ActionType.ALT_BAN,
                AccountSanction.ActionType.MAIN_TEMP_BAN,
                AccountSanction.ActionType.MANUAL_BAN,
            ),
        ).update(
            status=AccountSanction.Status.RESTORED,
            restored_at=current,
            restored_by=admin_user,
            restore_note=note,
        )
        updated_warning_sanctions = 0
        updated_expired_main_bans = 0
        if clear_warnings:
            decay_days = max(1, int(getattr(settings, "ANTI_ALT_WARNING_DECAY_DAYS", ANTI_ALT.WARNING_DECAY_DAYS)))
            decay_cutoff = current - timedelta(days=decay_days)
            updated_warning_sanctions = AccountSanction.objects.filter(
                user_id=locked_user.pk,
                status=AccountSanction.Status.ACTIVE,
                action_type=AccountSanction.ActionType.WARNING,
            ).update(
                status=AccountSanction.Status.RESTORED,
                restored_at=current,
                restored_by=admin_user,
                restore_note=note,
            )
            updated_expired_main_bans = AccountSanction.objects.filter(
                user_id=locked_user.pk,
                status=AccountSanction.Status.EXPIRED,
                action_type=AccountSanction.ActionType.MAIN_TEMP_BAN,
                starts_at__gte=decay_cutoff,
            ).update(
                status=AccountSanction.Status.RESTORED,
                restored_at=current,
                restored_by=admin_user,
                restore_note=note,
            )

        revoked_restrictions = (
            revoke_restrictions_for_users([int(locked_user.pk)], include_external=True, now=current)
            if grant_exempt
            else 0
        )

    return bool(
        was_banned
        or updated_sanctions > 0
        or exempt_granted
        or warnings_cleared
        or updated_warning_sanctions > 0
        or updated_expired_main_bans > 0
        or revoked_restrictions > 0
    )


def restore_cluster_accounts_detailed(
    cluster: AltDetectionCluster,
    *,
    admin_user: User | None = None,
    restore_note: str = "",
    grant_exempt: bool = False,
    clear_warnings: bool = True,
    now: datetime | None = None,
) -> tuple[int, list[int], bool]:
    """Restore auto-banned accounts in a cluster atomically.

    Returns ``(restored_count, skipped_manual_ban_ids, marked_exempt)``.
    """
    from .appeals import create_exempt_group_for_users

    current = timezone.now() if now is None else now
    note = (restore_note or f"管理员恢复团伙 #{cluster.pk} 关联账号").strip()[:255]

    member_ids: set[int] = set()
    for raw_list in (cluster.member_user_ids, cluster.kept_user_ids, cluster.banned_alt_user_ids):
        if isinstance(raw_list, list):
            for item in raw_list:
                try:
                    uid = int(item)
                except (TypeError, ValueError):
                    continue
                if uid > 0:
                    member_ids.add(uid)
    if cluster.primary_user_id:
        member_ids.add(int(cluster.primary_user_id))

    restored_count = 0
    skipped_manual_ban_ids: list[int] = []
    marked_exempt = False
    with transaction.atomic():
        locked_members = list(User.objects.select_for_update().filter(pk__in=sorted(member_ids)).order_by("pk"))
        locked_member_ids = {int(m.pk) for m in locked_members}
        manual_ban_user_ids = set(
            AccountSanction.objects.filter(
                user_id__in=locked_member_ids,
                action_type=AccountSanction.ActionType.MANUAL_BAN,
                status=AccountSanction.Status.ACTIVE,
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=current))
            .values_list("user_id", flat=True)
        )
        skipped_manual_ban_ids = sorted(int(uid) for uid in manual_ban_user_ids)
        eligible_member_ids = locked_member_ids - manual_ban_user_ids

        for member in locked_members:
            if int(member.pk) in manual_ban_user_ids:
                continue
            changed = restore_user_account(
                member,
                admin_user=admin_user,
                restore_note=note,
                grant_exempt=grant_exempt,
                clear_warnings=clear_warnings,
                now=current,
            )
            if changed:
                restored_count += 1

        if skipped_manual_ban_ids:
            logger.warning(
                "Skipped active MANUAL_BAN members while restoring cluster %s: user_ids=%s",
                cluster.pk,
                skipped_manual_ban_ids,
            )

        if len(eligible_member_ids) >= 2:
            create_exempt_group_for_users(
                eligible_member_ids,
                source_cluster_key=cluster.cluster_key,
                label=f"团伙 #{cluster.pk} 关系豁免组",
                note=note,
                created_by=admin_user,
                upgrade_to_permanent=True,
                now=current,
            )
            revoke_restrictions_for_users(eligible_member_ids, now=current)

        if not skipped_manual_ban_ids:
            locked_cluster = AltDetectionCluster.objects.select_for_update().filter(pk=cluster.pk).first()
            if locked_cluster is not None:
                locked_cluster.status = AltDetectionCluster.Status.RESTORED_EXEMPT
                locked_cluster.save(update_fields=("status", "updated_at"))
            cluster.status = AltDetectionCluster.Status.RESTORED_EXEMPT
            marked_exempt = True
    return restored_count, skipped_manual_ban_ids, marked_exempt


def restore_cluster_accounts(
    cluster: AltDetectionCluster,
    *,
    admin_user: User | None = None,
    restore_note: str = "",
    grant_exempt: bool = False,
    clear_warnings: bool = True,
    now: datetime | None = None,
) -> int:
    """Restore auto-banned accounts in a cluster atomically, skipping active MANUAL_BAN users."""
    restored_count, _skipped, _marked = restore_cluster_accounts_detailed(
        cluster,
        admin_user=admin_user,
        restore_note=restore_note,
        grant_exempt=grant_exempt,
        clear_warnings=clear_warnings,
        now=now,
    )
    return restored_count
