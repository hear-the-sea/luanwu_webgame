from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

import guilds.constants as guild_constants
from core.exceptions import GuildMembershipError, GuildValidationError
from guilds.models import Guild, GuildMember, GuildPersonalMissionParticipation, GuildResourceLog
from guilds.services.contribution import grant_member_contribution_locked
from guilds.services.membership_history import ensure_member_tenure_eligible, get_member_tenure_remaining_seconds
from guilds.services.warehouse import add_item_to_warehouse

PERSONAL_GUILD_MISSION_WEEKLY_LIMIT = 10
PERSONAL_GUILD_MISSION_KEYS = frozenset(
    {
        "guild_personal_zhenlong_qipu",
        "guild_personal_shaolin_night_shadow",
        "guild_personal_yanziwu_secret_letter",
    }
)


def is_personal_guild_mission(mission: Any) -> bool:
    return str(getattr(mission, "key", "") or "") in PERSONAL_GUILD_MISSION_KEYS


def _get_week_bounds(now=None):
    from .guild_missions import get_guild_mission_week_bounds

    return get_guild_mission_week_bounds(now=now)


def _get_weekly_usage(user_id: int, *, now=None) -> int:
    week_start, week_end = _get_week_bounds(now=now)
    return GuildPersonalMissionParticipation.objects.filter(
        user_id=user_id,
        started_at__gte=week_start,
        started_at__lt=week_end,
    ).count()


def _get_guild_weekly_usage(guild_id: int, *, now=None) -> int:
    week_start, week_end = _get_week_bounds(now=now)
    return GuildPersonalMissionParticipation.objects.filter(
        guild_id=guild_id,
        started_at__gte=week_start,
        started_at__lt=week_end,
    ).count()


class GuildLockMismatchRetry(Exception):
    """内部控制异常：事务前预取的 guild_id 与加锁后成员当前帮会不一致时触发外层安全重试。"""


def prefetch_personal_guild_mission_guild_id(user_id: int) -> int | None:
    """在进入事务前预取玩家当前活跃帮会 ID，便于事务首段按 Manor -> Guild -> GuildMember 顺序加锁。"""
    return (
        GuildMember.objects.filter(user_id=user_id, is_active=True, guild__is_active=True)
        .values_list("guild_id", flat=True)
        .first()
    )


def lock_personal_guild_mission_context_locked(
    manor,
    *,
    prefetched_guild_id: int | None,
) -> tuple[Guild, GuildMember]:
    """在已锁 Manor 后、执行任何普通 SELECT 或 Guest 锁前，按 Guild -> GuildMember 顺序锁定帮会上下文。"""
    if prefetched_guild_id is None:
        raise GuildMembershipError("加入帮会后才能参加个人帮会任务")

    locked_guild = Guild.objects.select_for_update().filter(pk=prefetched_guild_id, is_active=True).first()
    if locked_guild is None:
        actual_guild_id = prefetch_personal_guild_mission_guild_id(manor.user_id)
        if actual_guild_id is not None and actual_guild_id != prefetched_guild_id:
            raise GuildLockMismatchRetry()
        raise GuildMembershipError("当前帮会不可用，暂时无法参加个人帮会任务")

    member_pk = GuildMember.objects.filter(user_id=manor.user_id, is_active=True).values_list("pk", flat=True).first()
    if member_pk is None:
        raise GuildMembershipError("加入帮会后才能参加个人帮会任务")
    locked_member = GuildMember.objects.select_for_update().filter(pk=member_pk, is_active=True).first()
    if locked_member is None:
        raise GuildMembershipError("加入帮会后才能参加个人帮会任务")
    if locked_member.guild_id != locked_guild.pk:
        raise GuildLockMismatchRetry()
    return locked_guild, locked_member


def get_personal_guild_mission_status(user, *, now=None) -> dict[str, Any]:
    used = _get_weekly_usage(user.pk, now=now) if getattr(user, "is_authenticated", False) else 0
    membership = None
    if getattr(user, "is_authenticated", False):
        membership = (
            GuildMember.objects.select_related("guild").filter(user=user, is_active=True, guild__is_active=True).first()
        )
    guild_limit = max(0, int(guild_constants.GUILD_PERSONAL_MISSION_GUILD_WEEKLY_LIMIT or 0))
    guild_used = _get_guild_weekly_usage(membership.guild_id, now=now) if membership is not None else 0
    membership_wait_seconds = (
        get_member_tenure_remaining_seconds(
            membership,
            min_seconds=guild_constants.GUILD_PERSONAL_MISSION_MIN_MEMBERSHIP_SECONDS,
            now=now,
        )
        if membership is not None
        else 0
    )
    return {
        "has_guild": membership is not None,
        "guild_name": membership.guild.name if membership else "",
        "used": used,
        "remaining": max(0, PERSONAL_GUILD_MISSION_WEEKLY_LIMIT - used),
        "limit": PERSONAL_GUILD_MISSION_WEEKLY_LIMIT,
        "guild_used": guild_used,
        "guild_limit": guild_limit,
        "guild_remaining": max(0, guild_limit - guild_used) if guild_limit > 0 else None,
        "membership_wait_seconds": membership_wait_seconds,
    }


def _get_contribution_reward(mission) -> int:
    drop_table = getattr(mission, "drop_table", None) or {}
    raw_reward = drop_table.get("guild_contribution", 0)
    if isinstance(raw_reward, bool):
        raise GuildValidationError("个人帮会任务贡献度奖励配置无效")
    try:
        reward = int(raw_reward)
    except (TypeError, ValueError) as exc:
        raise GuildValidationError("个人帮会任务贡献度奖励配置无效") from exc
    if reward < 0:
        raise GuildValidationError("个人帮会任务贡献度奖励配置无效")
    return reward


def register_personal_guild_mission_run(
    mission,
    manor,
    run,
    *,
    locked_guild: Guild | None = None,
    locked_member: GuildMember | None = None,
) -> GuildPersonalMissionParticipation | None:
    if not is_personal_guild_mission(mission):
        return None
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("register_personal_guild_mission_run must run inside transaction.atomic()")

    if locked_guild is None or locked_member is None:
        candidate = (
            GuildMember.objects.select_related("guild")
            .filter(user_id=manor.user_id, is_active=True, guild__is_active=True)
            .first()
        )
        if candidate is None:
            raise GuildMembershipError("加入帮会后才能参加个人帮会任务")

        locked_guild = Guild.objects.select_for_update().filter(pk=candidate.guild_id, is_active=True).first()
        if locked_guild is None:
            raise GuildMembershipError("当前帮会不可用，暂时无法参加个人帮会任务")
        locked_member = (
            GuildMember.objects.select_for_update()
            .filter(pk=candidate.pk, guild=locked_guild, user_id=manor.user_id, is_active=True)
            .first()
        )
        if locked_member is None:
            raise GuildMembershipError("加入帮会后才能参加个人帮会任务")

    run_started_at = run.started_at or timezone.now()
    ensure_member_tenure_eligible(
        locked_member,
        min_seconds=guild_constants.GUILD_PERSONAL_MISSION_MIN_MEMBERSHIP_SECONDS,
        action_label="参加个人帮会任务",
        error_cls=GuildValidationError,
        now=run_started_at,
    )

    # Manor 与 Guild 均已在事务首段（首个普通 SELECT 建立 MVCC ReadView 之前）完成排他加锁，
    # 此处直接走普通 COUNT(*) 即可读到最新已提交计数，避免在非唯一二级索引上产生 InnoDB 间隙锁死锁。
    used = _get_weekly_usage(manor.user_id, now=run_started_at)
    if used >= PERSONAL_GUILD_MISSION_WEEKLY_LIMIT:
        raise GuildValidationError("本周个人帮会任务次数已用完（初、中、高级共享 10 次）")

    guild_limit = max(0, int(guild_constants.GUILD_PERSONAL_MISSION_GUILD_WEEKLY_LIMIT or 0))
    if guild_limit > 0 and _get_guild_weekly_usage(locked_guild.pk, now=run_started_at) >= guild_limit:
        raise GuildValidationError(f"本帮本周个人帮会任务总次数已达上限（{guild_limit}次）")

    return GuildPersonalMissionParticipation.objects.create(
        mission_run=run,
        guild=locked_guild,
        member=locked_member,
        user_id=manor.user_id,
        contribution_reward=_get_contribution_reward(mission),
        started_at=run_started_at,
    )


def settle_personal_guild_mission_drops(run, drops: dict[str, int]) -> dict[str, int] | None:
    """把个人帮会任务的资源奖励转入发起时的帮会，并结算玩家贡献。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("settle_personal_guild_mission_drops must run inside transaction.atomic()")

    participation = GuildPersonalMissionParticipation.objects.select_related("guild").filter(mission_run=run).first()
    if participation is None:
        # 兼容没有参与记录的旧任务战报，不能把内部贡献键当作普通物品发给玩家。
        drops.pop("guild_contribution", None)
        return None

    guild_id = participation.guild_id
    if guild_id is None:
        drops.pop("guild_contribution", None)
        return None

    guild = Guild.objects.select_for_update().filter(pk=guild_id).first()
    if guild is None:
        drops.pop("guild_contribution", None)
        return None

    contribution = participation.contribution_reward
    drops.pop("guild_contribution", None)
    guild_drops: dict[str, int] = {}
    silver = int(drops.pop("silver", 0) or 0)
    grain = int(drops.pop("grain", 0) or 0)
    red_ruby = int(drops.pop("red_ruby", 0) or 0)

    if silver > 0:
        Guild.objects.filter(pk=guild.pk).update(silver=F("silver") + silver)
        guild_drops["silver"] = silver
    if grain > 0:
        add_item_to_warehouse(
            guild,
            "grain",
            grain,
            0,
            count_as_production=False,
            preserve_existing_cost=True,
        )
        guild_drops["grain"] = grain
    if red_ruby > 0:
        add_item_to_warehouse(
            guild,
            "red_ruby",
            red_ruby,
            0,
            count_as_production=False,
            preserve_existing_cost=True,
        )
        guild_drops["red_ruby"] = red_ruby

    member_id = participation.member_id
    if contribution > 0 and member_id is not None:
        member = (
            GuildMember.objects.select_for_update()
            .filter(
                pk=member_id,
                user_id=participation.user_id,
                guild_id=guild.pk,
                is_active=True,
            )
            .first()
        )
        if member is not None:
            week_start, _week_end = _get_week_bounds()
            grant_member_contribution_locked(member, contribution, today=week_start.date())
            guild_drops["guild_contribution"] = contribution

    contribution_not_credited = contribution > 0 and "guild_contribution" not in guild_drops
    note = f"完成{run.mission.name}，入库银两{silver}、粮食{grain}、红宝石{red_ruby}"
    if contribution_not_credited:
        note += "；玩家已离开发起帮会，贡献未记入"
    GuildResourceLog.objects.create(
        guild=guild,
        action="mission_reward",
        silver_change=silver,
        grain_change=grain,
        related_user_id=participation.user_id,
        note=note,
    )
    return guild_drops
