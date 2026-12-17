"""帮会成员进出历史、退帮冷却、新入帮观察期与近期同帮关系服务。"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

import guilds.constants as guild_constants
from core.exceptions import GameError, GuildMembershipError, GuildWarehouseError
from guilds.models import Guild, GuildMember, GuildMembershipHistory

COOLDOWN_LEAVE_REASONS = ("left", "kicked")


def format_wait_duration(seconds: int) -> str:
    """将秒数格式化为玩家友好的中文时长文案。"""
    normalized = max(0, int(seconds))
    if normalized <= 0:
        return "0分钟"
    total_minutes = math.ceil(normalized / 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0 and minutes > 0:
        return f"{hours}小时{minutes}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{minutes}分钟"


def archive_legacy_member_row_before_overwrite_locked(member_record: GuildMember | None) -> None:
    """在覆写 OneToOne 复用的非活跃 GuildMember 行前，兜底归档尚未落入历史表的旧帮会记录。"""
    if member_record is None or getattr(member_record, "is_active", True):
        return
    old_guild_id = getattr(member_record, "guild_id", None)
    old_user_id = getattr(member_record, "user_id", None)
    old_joined_at = getattr(member_record, "joined_at", None)
    old_left_at = getattr(member_record, "left_at", None)
    if not old_guild_id or not old_user_id or old_left_at is None:
        return
    existing_filter = Q(left_at=old_left_at)
    if old_joined_at is not None:
        existing_filter |= Q(joined_at=old_joined_at)
    if (
        GuildMembershipHistory.objects.filter(
            user_id=old_user_id,
            guild_id=old_guild_id,
        )
        .filter(existing_filter)
        .exists()
    ):
        return
    guild_is_active = Guild.objects.filter(pk=old_guild_id, is_active=True).exists()
    GuildMembershipHistory.objects.create(
        user_id=old_user_id,
        guild_id=old_guild_id,
        joined_at=old_joined_at or old_left_at,
        left_at=old_left_at,
        leave_reason="left" if guild_is_active else "disbanded",
    )


def record_guild_join_history_locked(user_id: int, guild_id: int, *, joined_at: datetime) -> GuildMembershipHistory:
    """记录成员加入帮会的开始时间，先闭合异常残留的未结束历史（不凭空制造退帮冷却锚点）。"""
    GuildMembershipHistory.objects.filter(user_id=user_id, left_at__isnull=True).update(
        left_at=joined_at,
        leave_reason="",
    )
    return GuildMembershipHistory.objects.create(
        user_id=user_id,
        guild_id=guild_id,
        joined_at=joined_at,
        left_at=None,
        leave_reason="",
    )


def record_guild_leave_history_locked(
    user_id: int,
    guild_id: int,
    *,
    joined_at: datetime | None,
    left_at: datetime,
    reason: str,
) -> None:
    """闭合成员离帮历史；迁移前存量成员缺少开档记录时自动补写。"""
    updated = GuildMembershipHistory.objects.filter(
        user_id=user_id,
        guild_id=guild_id,
        left_at__isnull=True,
    ).update(
        left_at=left_at,
        leave_reason=reason,
    )
    if updated == 0:
        GuildMembershipHistory.objects.create(
            user_id=user_id,
            guild_id=guild_id,
            joined_at=joined_at or left_at,
            left_at=left_at,
            leave_reason=reason,
        )


def record_guild_disband_history_locked(
    guild: Guild,
    *,
    active_members_snapshot: Iterable[tuple[int, datetime | None]],
    disbanded_at: datetime,
    operator_user_id: int | None,
) -> None:
    """批量闭合帮会解散时所有活跃成员的进出历史。

    普通成员因帮会解散离帮豁免重新入帮冷却（leave_reason='disbanded'）；
    主动解散帮会的帮主以及帮会创始人均视同主动退帮（leave_reason='left'），
    防止帮主通过转让帮主给小号秒解散来绕过 24 小时冷却。
    """
    snapshot = list(active_members_snapshot)
    if not snapshot:
        return

    open_user_ids = set(
        GuildMembershipHistory.objects.select_for_update()
        .filter(
            guild_id=guild.pk,
            left_at__isnull=True,
        )
        .values_list("user_id", flat=True)
    )

    founder_user_id = getattr(guild, "founder_id", None)
    cooldown_user_ids = {int(uid) for uid in (operator_user_id, founder_user_id) if uid is not None}
    non_cooldown_ids = [uid for uid, _joined in snapshot if int(uid) not in cooldown_user_ids]
    cooldown_snapshot_ids = [uid for uid, _joined in snapshot if int(uid) in cooldown_user_ids]
    if non_cooldown_ids:
        GuildMembershipHistory.objects.filter(
            guild_id=guild.pk,
            user_id__in=non_cooldown_ids,
            left_at__isnull=True,
        ).update(left_at=disbanded_at, leave_reason="disbanded")
    if cooldown_snapshot_ids:
        GuildMembershipHistory.objects.filter(
            guild_id=guild.pk,
            user_id__in=cooldown_snapshot_ids,
            left_at__isnull=True,
        ).update(left_at=disbanded_at, leave_reason="left")

    missing_rows = [
        GuildMembershipHistory(
            user_id=uid,
            guild_id=guild.pk,
            joined_at=joined_at or disbanded_at,
            left_at=disbanded_at,
            leave_reason="left" if int(uid) in cooldown_user_ids else "disbanded",
        )
        for uid, joined_at in snapshot
        if uid not in open_user_ids
    ]
    if missing_rows:
        GuildMembershipHistory.objects.bulk_create(missing_rows)


def get_rejoin_cooldown_remaining_seconds(user_id: int, *, now: datetime | None = None) -> int:
    """计算玩家当前剩余的重新入帮/建帮冷却秒数。"""
    cooldown_seconds = max(0, int(guild_constants.GUILD_REJOIN_COOLDOWN_SECONDS or 0))
    if cooldown_seconds <= 0 or not user_id:
        return 0

    current_time = now or timezone.now()
    last_left_at = (
        GuildMembershipHistory.objects.filter(
            user_id=user_id,
            leave_reason__in=COOLDOWN_LEAVE_REASONS,
            left_at__isnull=False,
        )
        .order_by("-left_at", "-id")
        .values_list("left_at", flat=True)
        .first()
    )
    if last_left_at is None and not GuildMembershipHistory.objects.filter(user_id=user_id).exists():
        # 兼容迁移前已离帮且所属帮会未解散的存量成员记录。
        last_left_at = (
            GuildMember.objects.filter(
                user_id=user_id,
                is_active=False,
                left_at__isnull=False,
                guild__is_active=True,
            )
            .values_list("left_at", flat=True)
            .first()
        )
    if last_left_at is None:
        return 0

    elapsed = (current_time - last_left_at).total_seconds()
    if elapsed >= cooldown_seconds:
        return 0
    return max(1, math.ceil(cooldown_seconds - elapsed))


def ensure_guild_rejoin_cooldown_elapsed(
    user_id: int,
    *,
    action_label: str = "加入或创建帮会",
    now: datetime | None = None,
) -> None:
    """校验退帮/被踢冷却是否已结束。"""
    remaining = get_rejoin_cooldown_remaining_seconds(user_id, now=now)
    if remaining > 0:
        raise GuildMembershipError(f"离开帮会冷却期内暂无法{action_label}，请于{format_wait_duration(remaining)}后再试")


def get_member_tenure_remaining_seconds(
    member: Any,
    *,
    min_seconds: int,
    now: datetime | None = None,
) -> int:
    """计算成员距离满足最短在帮时长还需等待的秒数。"""
    required = max(0, int(min_seconds or 0))
    if required <= 0:
        return 0
    joined_at = getattr(member, "joined_at", None)
    if joined_at is None:
        return 0
    current_time = now or timezone.now()
    elapsed = (current_time - joined_at).total_seconds()
    if elapsed >= required:
        return 0
    return max(1, math.ceil(required - elapsed))


def ensure_member_tenure_eligible(
    member: Any,
    *,
    min_seconds: int,
    action_label: str,
    error_cls: type[GameError] = GuildWarehouseError,
    now: datetime | None = None,
) -> None:
    """校验成员在帮时长是否达到业务门槛。"""
    remaining = get_member_tenure_remaining_seconds(member, min_seconds=min_seconds, now=now)
    if remaining > 0:
        required_text = format_wait_duration(min_seconds)
        remaining_text = format_wait_duration(remaining)
        raise error_cls(f"加入帮会满{required_text}后才可{action_label}（还需等待{remaining_text}）")


def _get_recent_guild_intervals_for_user(
    user_id: int,
    *,
    cutoff: datetime,
    current_time: datetime,
    guild_ids_filter: set[int] | None = None,
) -> dict[int, list[tuple[datetime, datetime]]]:
    """收集玩家在 [cutoff, current_time] 内有效的各帮会在帮时间段（含存量 GuildMember 兜底）。"""
    intervals: dict[int, list[tuple[datetime, datetime]]] = {}

    hist_qs = GuildMembershipHistory.objects.filter(user_id=user_id).filter(
        Q(left_at__isnull=True) | Q(left_at__gte=cutoff)
    )
    if guild_ids_filter is not None:
        hist_qs = hist_qs.filter(guild_id__in=guild_ids_filter)
    for guild_id, joined_at, left_at in hist_qs.values_list("guild_id", "joined_at", "left_at"):
        if joined_at is None or joined_at > current_time:
            continue
        effective_end = min(left_at, current_time) if left_at is not None else current_time
        if effective_end < cutoff or effective_end < joined_at:
            continue
        intervals.setdefault(int(guild_id), []).append((joined_at, effective_end))

    member_qs = GuildMember.objects.filter(user_id=user_id).filter(Q(is_active=True) | Q(left_at__gte=cutoff))
    if guild_ids_filter is not None:
        member_qs = member_qs.filter(guild_id__in=guild_ids_filter)
    for guild_id, is_active, joined_at, left_at in member_qs.values_list(
        "guild_id", "is_active", "joined_at", "left_at"
    ):
        if joined_at is None or joined_at > current_time:
            continue
        raw_end = None if is_active else left_at
        effective_end = min(raw_end, current_time) if raw_end is not None else current_time
        if effective_end < cutoff or effective_end < joined_at:
            continue
        intervals.setdefault(int(guild_id), []).append((joined_at, effective_end))

    return intervals


def have_recent_shared_guild(
    user_a_id: int | None,
    user_b_id: int | None,
    *,
    within_days: int = 7,
    now: datetime | None = None,
) -> bool:
    """判断两名玩家当前是否同帮，或近 within_days 天内是否曾在同一帮会存在交叠共事时间段。"""
    if not user_a_id or not user_b_id or int(user_a_id) == int(user_b_id):
        return False

    current_time = now or timezone.now()
    cutoff = current_time - timedelta(days=max(1, int(within_days)))
    intervals_a = _get_recent_guild_intervals_for_user(
        int(user_a_id),
        cutoff=cutoff,
        current_time=current_time,
    )
    if not intervals_a:
        return False

    intervals_b = _get_recent_guild_intervals_for_user(
        int(user_b_id),
        cutoff=cutoff,
        current_time=current_time,
        guild_ids_filter=set(intervals_a.keys()),
    )
    for guild_id, spans_b in intervals_b.items():
        spans_a = intervals_a.get(guild_id) or []
        for a_start, a_end in spans_a:
            for b_start, b_end in spans_b:
                overlap_start = max(a_start, b_start)
                overlap_end = min(a_end, b_end)
                if overlap_start <= overlap_end and overlap_end >= cutoff:
                    return True
    return False
