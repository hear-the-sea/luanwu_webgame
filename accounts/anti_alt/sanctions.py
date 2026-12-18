"""Account sanction execution, automatic expiration, warning delivery, and admin restoration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import AccountSanction, AltDetectionCluster, User
from accounts.utils import invalidate_user_sessions
from core.config import ANTI_ALT
from core.utils.infrastructure import DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS

logger = logging.getLogger(__name__)


def _format_local_datetime(dt: datetime) -> str:
    local_dt = timezone.localtime(dt)
    return local_dt.strftime("%Y-%m-%d %H:%M")


def format_ban_message(user: User, *, now: datetime | None = None) -> str:
    """Build a clear player-facing ban message without leaking internal detection signals."""
    reason = (user.ban_reason or "违反每人最多 2 个账号的游戏规则").strip()
    if user.ban_status == User.BanStatus.TEMPORARY and user.banned_until is not None:
        return (
            f"该账号已被临时封禁（{reason}），预计解封时间：{_format_local_datetime(user.banned_until)}。"
            "如有异议请联系管理员申诉恢复。"
        )
    return f"该账号已被封禁（{reason}）。如有异议请联系管理员申诉恢复。"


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


def expire_all_due_temporary_bans(*, now: datetime | None = None) -> int:
    """Batch-expire all temporary bans whose deadline has passed."""
    current = timezone.now() if now is None else now
    due_user_ids = list(
        User.objects.filter(
            ban_status=User.BanStatus.TEMPORARY,
            banned_until__isnull=False,
            banned_until__lte=current,
        ).values_list("pk", flat=True)[:500]
    )
    if not due_user_ids:
        return 0

    with transaction.atomic():
        expired_count = User.objects.filter(
            pk__in=due_user_ids,
            ban_status=User.BanStatus.TEMPORARY,
            banned_until__isnull=False,
            banned_until__lte=current,
        ).update(
            ban_status=User.BanStatus.NONE,
            banned_until=None,
            ban_reason="",
        )
        AccountSanction.objects.filter(
            user_id__in=due_user_ids,
            status=AccountSanction.Status.ACTIVE,
            action_type__in=(
                AccountSanction.ActionType.MAIN_TEMP_BAN,
                AccountSanction.ActionType.MANUAL_BAN,
            ),
            expires_at__isnull=False,
            expires_at__lte=current,
        ).update(status=AccountSanction.Status.EXPIRED)
    return int(expired_count)


def _send_system_notice_best_effort(user: User, *, title: str, body: str) -> None:
    try:
        from gameplay.models import Manor
        from gameplay.services.utils.messages import create_message

        manor = Manor.objects.filter(user_id=user.pk).first()
        if manor is None:
            return
        create_message(manor=manor, kind="system", title=title, body=body)
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to send anti-alt system message to user %s", user.pk, exc_info=True)


def apply_account_ban(
    user: User,
    *,
    action_type: str,
    reason: str,
    cluster: AltDetectionCluster | None = None,
    evidence_snapshot: dict[str, Any] | None = None,
    duration_days: int | None = None,
    is_auto: bool = True,
    created_by: User | None = None,
    send_manor_notice: bool = False,
    notice_title: str = "",
    notice_body: str = "",
    now: datetime | None = None,
) -> AccountSanction:
    """Ban a user (temporary or permanent), persist audit log, and revoke active sessions."""
    current = timezone.now() if now is None else now
    expires_at = current + timedelta(days=duration_days) if duration_days is not None else None
    new_ban_status = User.BanStatus.TEMPORARY if expires_at is not None else User.BanStatus.PERMANENT

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        locked_user.ban_status = new_ban_status
        locked_user.banned_until = expires_at
        locked_user.ban_reason = reason[:255]
        update_fields = ["ban_status", "banned_until", "ban_reason"]
        if action_type == AccountSanction.ActionType.MAIN_TEMP_BAN:
            locked_user.anti_alt_warning_count = int(locked_user.anti_alt_warning_count or 0) + 1
            locked_user.anti_alt_last_warned_at = current
            update_fields.extend(["anti_alt_warning_count", "anti_alt_last_warned_at"])
        locked_user.save(update_fields=update_fields)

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

    # Immediately kick HTTP sessions and WebSockets outside the DB lock.
    invalidate_user_sessions(int(user.pk))
    if send_manor_notice and notice_title and notice_body:
        _send_system_notice_best_effort(user, title=notice_title, body=notice_body)
    return sanction


def apply_first_offense_warning(
    primary_user: User,
    *,
    banned_alt_usernames: list[str],
    cluster: AltDetectionCluster | None = None,
    evidence_snapshot: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> AccountSanction:
    """Warn the primary account on first excess-alt offense without banning it."""
    current = timezone.now() if now is None else now
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    ban_days = max(1, int(getattr(settings, "ANTI_ALT_MAIN_BAN_DURATION_DAYS", ANTI_ALT.MAIN_BAN_DURATION_DAYS)))
    banned_count = len(banned_alt_usernames)
    reason = f"首次检测到超额小号（已封禁 {banned_count} 个超额小号），主号予以警告"
    notice_body = (
        f"系统检测到您的关联环境下存在超过每人最多 {max_allowed} 个账号规则的活跃账号，"
        f"已按规则自动封禁最晚注册的 {banned_count} 个超额小号，本次仅对主号予以警告。"
        f"请勿继续注册或登录第 {max_allowed + 1} 个及以上账号；如后续再次检测到超额小号，"
        f"系统将封禁超额小号并对主号执行 {ban_days} 天临时封禁。如有异议请联系管理员申诉恢复。"
    )

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=primary_user.pk)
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

    _send_system_notice_best_effort(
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
        if grant_exempt and not locked_user.anti_alt_exempt:
            locked_user.anti_alt_exempt = True
            update_fields.append("anti_alt_exempt")
        if clear_warnings:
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
        if clear_warnings:
            AccountSanction.objects.filter(
                user_id=locked_user.pk,
                status=AccountSanction.Status.ACTIVE,
                action_type=AccountSanction.ActionType.WARNING,
            ).update(
                status=AccountSanction.Status.RESTORED,
                restored_at=current,
                restored_by=admin_user,
                restore_note=note,
            )

    return bool(was_banned or updated_sanctions > 0)


def restore_cluster_accounts(
    cluster: AltDetectionCluster,
    *,
    admin_user: User | None = None,
    restore_note: str = "",
    grant_exempt: bool = True,
    clear_warnings: bool = True,
    now: datetime | None = None,
) -> int:
    """Restore every account linked to a detected cluster and mark the cluster exempt."""
    current = timezone.now() if now is None else now
    note = (restore_note or f"管理员恢复团伙 #{cluster.pk} 关联账号").strip()[:255]

    member_ids: set[int] = set()
    for raw_list in (cluster.member_user_ids, cluster.kept_user_ids, cluster.banned_alt_user_ids):
        if isinstance(raw_list, list):
            for item in raw_list:
                try:
                    member_ids.add(int(item))
                except (TypeError, ValueError):
                    continue
    if cluster.primary_user_id:
        member_ids.add(int(cluster.primary_user_id))

    restored_count = 0
    for member in User.objects.filter(pk__in=member_ids):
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

    cluster.status = AltDetectionCluster.Status.RESTORED_EXEMPT
    cluster.save(update_fields=("status", "updated_at"))
    return restored_count
