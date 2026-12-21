# guilds/services/member.py

import logging
from collections.abc import Callable

from django.db import transaction
from django.db.utils import IntegrityError
from django.utils import timezone

from core.exceptions import GuildMembershipError, GuildPermissionError, GuildValidationError
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.models import Manor

from ..models import Guild, GuildApplication, GuildMember
from .guild import create_announcement
from .hero_pool import invalidate_member_hero_pool
from .member_notifications import resolve_display_name, send_system_message_to_user
from .utils import get_active_membership, lock_active_member_for_guild

logger = logging.getLogger(__name__)
GUILD_APPLICATION_TEXT_MAX_LENGTH = 200


def _log_followup_failure(action, **context):
    context_str = " ".join(f"{key}={value}" for key, value in context.items())
    if context_str:
        logger.warning("Guild %s follow-up failed: %s", action, context_str, exc_info=True)
    else:
        logger.warning("Guild %s follow-up failed", action, exc_info=True)


def _run_followup(action, callback, **context):
    try:
        callback()
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        _log_followup_failure(action, **context)


def _run_message_followup(
    action: str,
    *,
    user_id: int,
    title: str,
    body: str,
    guild_name: str,
    **context,
):
    _run_followup(
        action,
        lambda: send_system_message_to_user(
            user_id,
            title=title,
            body=body,
            action=action,
            guild_name=guild_name,
            logger=logger,
        ),
        guild_name=guild_name,
        **context,
    )


def _run_announcement_followup(action: str, *, guild, content: str, **context):
    _run_followup(
        action,
        lambda: create_announcement(guild, "system", content),
        **context,
    )


def _schedule_followup_after_commit(callback: Callable[[], None]) -> None:
    transaction.on_commit(callback)


def build_member_exit_reset_updates(today=None) -> dict:
    """退帮/被踢/解散/重入时统一清零帮会贡献，保留今日捐献与今日兑换次数防跨帮刷限额。"""
    reset_date = today if today is not None else timezone.localdate()
    return {
        "current_contribution": 0,
        "total_contribution": 0,
        "weekly_contribution": 0,
        "weekly_reset_at": reset_date,
    }


def apply_member_exit_reset(member_record: GuildMember, *, today=None) -> list[str]:
    """清零成员帮会贡献字段（保留今日捐献与今日兑换次数），返回变更字段名列表。"""
    updates = build_member_exit_reset_updates(today=today)
    for field_name, value in updates.items():
        setattr(member_record, field_name, value)
    return list(updates.keys())


def retain_passive_exit_contribution(member_record: GuildMember) -> int:
    """被踢或解散时按剩余 current_contribution 的 50%（向下取整）写入待继承池，取较大值防叠加刷贡献。"""
    retained = max(0, int(member_record.current_contribution or 0)) // 2
    member_record.pending_inherited_contribution = max(
        int(member_record.pending_inherited_contribution or 0),
        retained,
    )
    return retained


def consume_pending_inherited_contribution(member_record: GuildMember) -> tuple[int, list[str]]:
    """入新帮/建新帮时将待继承贡献并入 current/total_contribution（不计入本周贡献）并清零待继承池。"""
    inherited = max(0, int(member_record.pending_inherited_contribution or 0))
    if inherited <= 0:
        return 0, []
    member_record.current_contribution = int(member_record.current_contribution or 0) + inherited
    member_record.total_contribution = int(member_record.total_contribution or 0) + inherited
    member_record.pending_inherited_contribution = 0
    return inherited, ["current_contribution", "total_contribution", "pending_inherited_contribution"]


def lock_existing_guild_member_by_user(user_id: int) -> GuildMember | None:
    """在已持有 Manor 排他锁的事务内，仅当成员行已存在时按主键加记录锁。

    避免新玩家无历史 GuildMember 记录时在唯一索引 user_id 上触发 InnoDB 间隙锁（LOCK_GAP）导致跨玩家并发死锁。
    """
    member_pk = GuildMember.objects.filter(user_id=user_id).values_list("pk", flat=True).first()
    if member_pk is None:
        return None
    return GuildMember.objects.select_for_update().filter(pk=member_pk).first()


def _approve_application_state(application, reviewer, auto=False):
    # 在开启事务前预取 applicant_id 与 guild_id，确保事务首句直接对 Manor/Guild 加排他锁，
    # 避免 MySQL InnoDB REPEATABLE READ 因前置普通 SELECT 冻结旧 MVCC ReadView 而绕过 24h 重入冷却或满员上限。
    applicant_id, guild_id = GuildApplication.objects.values_list("applicant_id", "guild_id").get(pk=application.pk)
    with transaction.atomic():
        list(Manor.objects.select_for_update().filter(user_id=applicant_id).order_by("pk"))
        guild_locked = Guild.objects.select_for_update().get(pk=guild_id)
        if not guild_locked.is_active:
            raise GuildMembershipError("帮会已解散")
        # 锁定申请行，避免并发重复处理
        application_locked = GuildApplication.objects.select_for_update().get(pk=application.pk)
        if (application_locked.applicant_id, application_locked.guild_id) != (applicant_id, guild_id):
            raise GuildMembershipError("申请已变化，请刷新后重试")
        if application_locked.status != "pending":
            raise GuildMembershipError("申请已被处理")
        application_locked.guild = guild_locked

        # 验证权限（非自动审批时）
        if not auto:
            membership = get_active_membership(guild_locked, reviewer, "你没有审批权限")
            membership = lock_active_member_for_guild(membership, error_msg="你没有审批权限")
            if not membership.can_manage:
                raise GuildPermissionError("你没有审批权限")

        # 在锁内检查是否满员
        current_count = GuildMember.objects.filter(guild=guild_locked, is_active=True).count()
        if current_count >= guild_locked.member_capacity:
            raise GuildMembershipError("帮会已满员")

        # 验证申请人是否已加入其他帮会（仅对已有成员行按主键加记录锁，避免新玩家间隙锁死锁）
        member_record = lock_existing_guild_member_by_user(application_locked.applicant_id)
        if member_record is not None and member_record.is_active:
            raise GuildMembershipError("申请人已加入其他帮会")

        joined_at = timezone.now()
        from guilds.services.membership_history import (
            ensure_guild_rejoin_cooldown_elapsed,
            record_guild_join_history_locked,
        )

        ensure_guild_rejoin_cooldown_elapsed(
            application_locked.applicant_id,
            action_label="加入帮会",
            now=joined_at,
        )
        from gameplay.services.resources import settle_resource_production_for_users_locked

        settle_resource_production_for_users_locked((application_locked.applicant_id,), now=joined_at)

        # 更新申请状态
        application_locked.status = "approved"
        application_locked.reviewed_by = reviewer
        application_locked.reviewed_at = joined_at
        application_locked.save(update_fields=["status", "reviewed_by", "reviewed_at"])

        # 创建或更新成员记录（复用上方已锁定的 member_record，避免重复查锁）
        inherited_contribution = 0
        if member_record:
            from guilds.services.membership_history import archive_legacy_member_row_before_overwrite_locked

            archive_legacy_member_row_before_overwrite_locked(member_record)
            member_record.guild = guild_locked
            member_record.position = "member"
            member_record.is_active = True
            member_record.joined_at = joined_at
            member_record.left_at = None
            update_fields = ["guild", "position", "is_active", "joined_at", "left_at"]
            # 退帮/换帮重入统一清零旧贡献（保留今日捐献与今日兑换次数防跨帮刷限额），
            # 再自动继承被动离帮时保留的 50% 待继承贡献并清零待继承池。
            update_fields.extend(apply_member_exit_reset(member_record, today=timezone.localdate(joined_at)))
            inherited_contribution, inherited_fields = consume_pending_inherited_contribution(member_record)
            update_fields.extend(inherited_fields)
            member_record.save(update_fields=list(dict.fromkeys(update_fields)))
        else:
            try:
                member_record = GuildMember.objects.create(
                    guild=guild_locked,
                    user=application_locked.applicant,
                    position="member",
                )
            except IntegrityError:
                raise GuildMembershipError("申请人已加入其他帮会")
        record_guild_join_history_locked(
            application_locked.applicant_id,
            guild_locked.pk,
            joined_at=member_record.joined_at or joined_at,
        )

        return guild_locked, application_locked.applicant_id, guild_locked.name, inherited_contribution


def _send_approve_application_followups(
    guild,
    applicant_user_id: int,
    guild_name: str,
    inherited_contribution: int = 0,
):
    display_name = resolve_display_name(applicant_user_id)
    inherit_note = f"\n已自动继承此前保留的帮会贡献 {inherited_contribution} 点。" if inherited_contribution > 0 else ""
    _run_message_followup(
        "approve",
        user_id=applicant_user_id,
        title="入帮申请通过",
        body=f"你的入帮申请已通过，欢迎加入【{guild_name}】！{inherit_note}",
        guild_name=guild_name,
        applicant_user_id=applicant_user_id,
    )
    _run_announcement_followup(
        "approve announcement",
        guild=guild,
        content=f"欢迎新成员{display_name}加入帮会！",
        applicant_user_id=applicant_user_id,
        guild_name=guild_name,
    )


def _reject_application_state(application, reviewer, note=""):
    clean_note = (note or "").strip()
    if len(clean_note) > GUILD_APPLICATION_TEXT_MAX_LENGTH:
        raise GuildValidationError(f"审批备注最多{GUILD_APPLICATION_TEXT_MAX_LENGTH}个字符")

    guild_id = GuildApplication.objects.values_list("guild_id", flat=True).get(pk=application.pk)
    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().filter(pk=guild_id, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        application_locked = GuildApplication.objects.select_for_update().get(pk=application.pk)
        if application_locked.guild_id != guild_id:
            raise GuildMembershipError("申请已变化，请刷新后重试")
        application_locked.guild = guild_locked
        if application_locked.status != "pending":
            raise GuildMembershipError("申请已被处理")

        membership = get_active_membership(application_locked.guild, reviewer, "你没有审批权限")
        membership = lock_active_member_for_guild(membership, error_msg="你没有审批权限")
        if not membership.can_manage:
            raise GuildPermissionError("你没有审批权限")

        application_locked.status = "rejected"
        application_locked.reviewed_by = reviewer
        application_locked.reviewed_at = timezone.now()
        application_locked.review_note = clean_note
        application_locked.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note"])

        return application_locked.applicant_id, application_locked.guild.name, clean_note


def _send_reject_application_followups(applicant_user_id: int, guild_name: str, note: str):
    _run_message_followup(
        "reject",
        user_id=applicant_user_id,
        title="入帮申请被拒绝",
        body=f"你向帮会【{guild_name}】提交的入帮申请已被拒绝。\n拒绝原因：{note if note else '无'}",
        guild_name=guild_name,
        applicant_user_id=applicant_user_id,
    )


def _leave_guild_state(member):
    if not member.is_active:
        raise GuildMembershipError("你不在帮会中")

    if member.is_leader:
        raise GuildPermissionError("帮主无法直接退出，请先转让帮主或解散帮会")

    guild = member.guild
    with transaction.atomic():
        list(Manor.objects.select_for_update().filter(user_id=member.user_id).order_by("pk"))
        guild_locked = Guild.objects.select_for_update().filter(pk=guild.pk, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        member_locked = lock_active_member_for_guild(member, error_msg="你不在帮会中")
        if member_locked.is_leader:
            raise GuildPermissionError("帮主无法直接退出，请先转让帮主或解散帮会")
        left_at = timezone.now()
        prev_joined_at = member_locked.joined_at
        from gameplay.services.resources import settle_resource_production_for_users_locked
        from guilds.services.membership_history import record_guild_leave_history_locked

        settle_resource_production_for_users_locked((member_locked.user_id,), now=left_at)

        member_locked.is_active = False
        member_locked.left_at = left_at
        # 主动退帮仍严格清零全部贡献（含待继承池兜底清零）。
        member_locked.pending_inherited_contribution = 0
        leave_update_fields = ["is_active", "left_at", "pending_inherited_contribution"]
        leave_update_fields.extend(apply_member_exit_reset(member_locked, today=timezone.localdate(left_at)))
        member_locked.save(update_fields=leave_update_fields)
        record_guild_leave_history_locked(
            member_locked.user_id,
            guild_locked.pk,
            joined_at=prev_joined_at,
            left_at=left_at,
            reason="left",
        )
        invalidate_member_hero_pool(member_locked)
        from .exchange_requests import cancel_pending_exchange_requests_for_member_locked

        cancel_pending_exchange_requests_for_member_locked(
            member_locked,
            now=left_at,
            reason="成员已离开帮会",
        )

        return guild_locked, member_locked.user_id, guild_locked.name


def _send_leave_guild_followups(guild, member_user_id: int, guild_name: str):
    display_name = resolve_display_name(member_user_id)
    _run_announcement_followup(
        "leave announcement",
        guild=guild,
        content=f"成员{display_name}离开了帮会。",
        member_user_id=member_user_id,
        guild_name=guild_name,
    )


def _kick_member_state(target_member, operator):
    operator_member = get_active_membership(target_member.guild, operator, "你没有移出成员的权限")
    if not operator_member.can_manage:
        raise GuildPermissionError("你没有移出成员的权限")
    if target_member.position in ["leader", "admin"]:
        raise GuildPermissionError("无法移出帮主或管理员")
    if target_member.user == operator:
        raise GuildPermissionError("无法移出自己")

    guild = target_member.guild
    with transaction.atomic():
        list(Manor.objects.select_for_update().filter(user_id=target_member.user_id).order_by("pk"))
        guild_locked = Guild.objects.select_for_update().filter(pk=guild.pk, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        operator_member = lock_active_member_for_guild(operator_member, error_msg="你没有移出成员的权限")
        if not operator_member.can_manage:
            raise GuildPermissionError("你没有移出成员的权限")

        target_locked = lock_active_member_for_guild(target_member, error_msg="该成员已不在帮会中")
        if target_locked.position in ["leader", "admin"]:
            raise GuildPermissionError("无法移出帮主或管理员")
        if target_locked.user_id == operator.id:
            raise GuildPermissionError("无法移出自己")

        left_at = timezone.now()
        prev_joined_at = target_locked.joined_at
        from gameplay.services.resources import settle_resource_production_for_users_locked
        from guilds.services.membership_history import record_guild_leave_history_locked

        settle_resource_production_for_users_locked((target_locked.user_id,), now=left_at)

        retained_contribution = retain_passive_exit_contribution(target_locked)
        target_locked.is_active = False
        target_locked.left_at = left_at
        kick_update_fields = ["is_active", "left_at", "pending_inherited_contribution"]
        kick_update_fields.extend(apply_member_exit_reset(target_locked, today=timezone.localdate(left_at)))
        target_locked.save(update_fields=kick_update_fields)
        record_guild_leave_history_locked(
            target_locked.user_id,
            guild_locked.pk,
            joined_at=prev_joined_at,
            left_at=left_at,
            reason="kicked",
        )
        invalidate_member_hero_pool(target_locked)
        from .exchange_requests import cancel_pending_exchange_requests_for_member_locked

        cancel_pending_exchange_requests_for_member_locked(
            target_locked,
            now=left_at,
            reason="成员已被移出帮会",
        )

        return guild_locked, target_locked.user_id, guild_locked.name, retained_contribution


def _send_kick_member_followups(guild, target_user_id: int, guild_name: str, retained_contribution: int = 0):
    display_name = resolve_display_name(target_user_id)
    retain_note = (
        f"\n你的剩余当前贡献度已按 50%（向下取整）保留 {retained_contribution} 点，下次加入或创建帮会时将自动继承。"
        if retained_contribution > 0
        else ""
    )
    _run_message_followup(
        "kick",
        user_id=target_user_id,
        title="被移出帮会",
        body=f"你已被移出帮会【{guild_name}】。{retain_note}",
        guild_name=guild_name,
        target_user_id=target_user_id,
    )
    _run_announcement_followup(
        "kick announcement",
        guild=guild,
        content=f"成员{display_name}被移出帮会。",
        target_user_id=target_user_id,
        guild_name=guild_name,
    )


def _appoint_admin_state(target_member, operator):
    operator_member = get_active_membership(target_member.guild, operator, "只有帮主可以任命管理员")
    if not operator_member.is_leader:
        raise GuildPermissionError("只有帮主可以任命管理员")
    if target_member.position != "member":
        raise GuildMembershipError("该成员已是管理人员")

    guild = target_member.guild
    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().filter(pk=target_member.guild_id, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        operator_member = lock_active_member_for_guild(operator_member, error_msg="只有帮主可以任命管理员")
        if not operator_member.is_leader:
            raise GuildPermissionError("只有帮主可以任命管理员")
        admin_count = guild_locked.members.filter(is_active=True, position="admin").count()
        if admin_count >= 2:
            raise GuildMembershipError("管理员数量已达上限（2人）")

        target_locked = lock_active_member_for_guild(target_member, error_msg="该成员已离开帮会")
        if target_locked.position != "member":
            raise GuildMembershipError("该成员已是管理人员")

        target_locked.position = "admin"
        target_locked.save(update_fields=["position"])

        return guild, guild.name, operator.id, target_locked.user_id


def _send_appoint_admin_followups(guild, guild_name: str, operator_user_id: int, target_user_id: int):
    operator_display_name = resolve_display_name(operator_user_id)
    target_display_name = resolve_display_name(target_user_id)
    _run_message_followup(
        "appoint-admin",
        user_id=target_user_id,
        title="职位变更",
        body=f"你已被任命为帮会【{guild_name}】的管理员！",
        guild_name=guild_name,
        target_user_id=target_user_id,
    )
    _run_announcement_followup(
        "appoint-admin announcement",
        guild=guild,
        content=f"{operator_display_name}任命{target_display_name}为管理员。",
        operator_user_id=operator_user_id,
        target_user_id=target_user_id,
        guild_name=guild_name,
    )


def _demote_admin_state(target_member, operator):
    operator_member = get_active_membership(target_member.guild, operator, "只有帮主可以罢免管理员")
    if not operator_member.is_leader:
        raise GuildPermissionError("只有帮主可以罢免管理员")
    if target_member.position != "admin":
        raise GuildMembershipError("该成员不是管理员")

    guild = target_member.guild
    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().filter(pk=guild.pk, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        operator_member = lock_active_member_for_guild(operator_member, error_msg="只有帮主可以罢免管理员")
        if not operator_member.is_leader:
            raise GuildPermissionError("只有帮主可以罢免管理员")
        target_locked = lock_active_member_for_guild(target_member, error_msg="该成员已离开帮会")
        if target_locked.position != "admin":
            raise GuildMembershipError("该成员不是管理员")
        target_locked.position = "member"
        target_locked.save(update_fields=["position"])

        return guild, guild.name, target_locked.user_id


def _send_demote_admin_followups(guild, guild_name: str, target_user_id: int):
    target_display_name = resolve_display_name(target_user_id)
    _run_message_followup(
        "demote-admin",
        user_id=target_user_id,
        title="职位变更",
        body="你已被罢免管理员职位，降为普通成员。",
        guild_name=guild_name,
        target_user_id=target_user_id,
    )
    _run_announcement_followup(
        "demote-admin announcement",
        guild=guild,
        content=f"{target_display_name}卸任管理员职位。",
        target_user_id=target_user_id,
        guild_name=guild_name,
    )


def _transfer_leadership_state(current_leader_member, new_leader_member):
    if not current_leader_member.is_leader:
        raise GuildPermissionError("你不是帮主")
    if current_leader_member.pk == new_leader_member.pk:
        raise GuildMembershipError("不能将帮主转让给自己")
    if new_leader_member.guild_id != current_leader_member.guild_id:
        raise GuildMembershipError("只能转让给本帮会成员")
    if not new_leader_member.is_active:
        raise GuildMembershipError("该成员已离开帮会")

    guild = current_leader_member.guild
    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().filter(pk=guild.pk, is_active=True).first()
        if guild_locked is None:
            raise GuildMembershipError("帮会已解散")
        # 按主键升序加锁，避免并发成员操作引发 AB-BA 死锁
        first_id, second_id = sorted((current_leader_member.pk, new_leader_member.pk))
        locked_members = {
            row.pk: row
            for row in GuildMember.objects.select_for_update()
            .filter(pk__in=[first_id, second_id], guild_id=guild.pk, is_active=True)
            .order_by("pk")
        }
        current_locked = locked_members.get(current_leader_member.pk)
        if current_locked is None or not current_locked.is_leader:
            raise GuildPermissionError("你不是帮主")
        new_locked = locked_members.get(new_leader_member.pk)
        if new_locked is None or not new_locked.is_active:
            raise GuildMembershipError("该成员已离开帮会")
        if current_locked.pk == new_locked.pk:
            raise GuildMembershipError("不能将帮主转让给自己")

        current_locked.position = "member"
        current_locked.save(update_fields=["position"])
        new_locked.position = "leader"
        new_locked.save(update_fields=["position"])

        return guild, guild.name, current_locked.user_id, new_locked.user_id


def _send_transfer_leadership_followups(guild, guild_name: str, current_leader_user_id: int, new_leader_user_id: int):
    current_leader_display_name = resolve_display_name(current_leader_user_id)
    new_leader_display_name = resolve_display_name(new_leader_user_id)
    _run_message_followup(
        "transfer-leadership",
        user_id=new_leader_user_id,
        title="职位变更",
        body=f"你已成为帮会【{guild_name}】的新任帮主！",
        guild_name=guild_name,
        new_leader_user_id=new_leader_user_id,
    )
    _run_announcement_followup(
        "transfer-leadership announcement",
        guild=guild,
        content=f"{current_leader_display_name}将帮主之位传给了{new_leader_display_name}！",
        current_leader_user_id=current_leader_user_id,
        new_leader_user_id=new_leader_user_id,
        guild_name=guild_name,
    )


def apply_to_guild(user, guild, message=""):
    """
    申请加入帮会

    Args:
        user: 申请人User对象
        guild: Guild对象
        message: 申请留言

    Returns:
        GuildApplication对象

    Raises:
        GuildMembershipError: 验证失败
    """
    clean_message = (message or "").strip()
    if len(clean_message) > GUILD_APPLICATION_TEXT_MAX_LENGTH:
        raise GuildValidationError(f"申请留言最多{GUILD_APPLICATION_TEXT_MAX_LENGTH}个字符")

    with transaction.atomic():
        # 严格保持 Manor -> Guild -> GuildMember 锁序，并使 auto_accept 与建单原子回滚避免残留 pending
        list(Manor.objects.select_for_update().filter(user_id=user.id).order_by("pk"))
        guild_locked = Guild.objects.select_for_update().filter(pk=guild.pk).first()
        if guild_locked is None or not guild_locked.is_active:
            raise GuildMembershipError("帮会不存在或已解散")

        existing_member = lock_existing_guild_member_by_user(user.id)
        if existing_member is not None and existing_member.is_active:
            raise GuildMembershipError("你已加入帮会")

        from guilds.services.membership_history import ensure_guild_rejoin_cooldown_elapsed

        ensure_guild_rejoin_cooldown_elapsed(user.id, action_label="申请加入帮会")

        current_count = GuildMember.objects.filter(guild=guild_locked, is_active=True).count()
        if current_count >= guild_locked.member_capacity:
            raise GuildMembershipError("帮会已满员")

        existing = GuildApplication.objects.filter(guild=guild_locked, applicant=user, status="pending").exists()
        if existing:
            raise GuildMembershipError("你已有待审批的申请")

        # 创建申请；数据库约束兜底处理并发重复 pending 申请。
        try:
            with transaction.atomic():
                application = GuildApplication.objects.create(
                    guild=guild_locked,
                    applicant=user,
                    message=clean_message,
                    status="pending",
                )
        except IntegrityError as exc:
            raise GuildMembershipError("你已有待审批的申请") from exc

        # 如果设置了自动接受，在同一事务内直接通过；失败则整体回滚不残留 pending 申请
        if guild_locked.auto_accept:
            approve_application(application, None, auto=True)
            application.refresh_from_db(fields=["status", "reviewed_by", "reviewed_at"])

    return application


def approve_application(application, reviewer, auto=False):
    """
    通过申请

    Args:
        application: GuildApplication对象
        reviewer: 审批人User对象（auto=True时可为None）
        auto: 是否自动审批

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    guild, applicant_user_id, guild_name, inherited_contribution = _approve_application_state(
        application, reviewer, auto=auto
    )
    _schedule_followup_after_commit(
        lambda: _send_approve_application_followups(
            guild,
            applicant_user_id,
            guild_name,
            inherited_contribution=inherited_contribution,
        )
    )


def reject_application(application, reviewer, note=""):
    """
    拒绝申请

    Args:
        application: GuildApplication对象
        reviewer: 审批人User对象
        note: 拒绝原因

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    applicant_user_id, guild_name, clean_note = _reject_application_state(application, reviewer, note=note)
    _schedule_followup_after_commit(
        lambda: _send_reject_application_followups(applicant_user_id, guild_name, clean_note)
    )


def leave_guild(member):
    """
    退出帮会

    Args:
        member: GuildMember对象

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    guild, member_user_id, guild_name = _leave_guild_state(member)
    _schedule_followup_after_commit(lambda: _send_leave_guild_followups(guild, member_user_id, guild_name))


def kick_member(target_member, operator):
    """
    辞退成员

    Args:
        target_member: 被辞退的GuildMember对象
        operator: 操作者User对象

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    guild, target_user_id, guild_name, retained_contribution = _kick_member_state(target_member, operator)
    _schedule_followup_after_commit(
        lambda: _send_kick_member_followups(
            guild,
            target_user_id,
            guild_name,
            retained_contribution=retained_contribution,
        )
    )


def appoint_admin(target_member, operator):
    """
    任命管理员

    Args:
        target_member: GuildMember对象
        operator: 操作者User对象

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    guild, guild_name, operator_user_id, target_user_id = _appoint_admin_state(target_member, operator)
    _schedule_followup_after_commit(
        lambda: _send_appoint_admin_followups(guild, guild_name, operator_user_id, target_user_id)
    )


def demote_admin(target_member, operator):
    """
    罢免管理员

    Args:
        target_member: GuildMember对象
        operator: 操作者User对象

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    guild, guild_name, target_user_id = _demote_admin_state(target_member, operator)
    _schedule_followup_after_commit(lambda: _send_demote_admin_followups(guild, guild_name, target_user_id))


def transfer_leadership(current_leader_member, new_leader_member):
    """
    转让帮主

    Args:
        current_leader_member: 当前帮主GuildMember对象
        new_leader_member: 新帮主GuildMember对象

    Raises:
        ValueError: 验证失败
    """
    guild, guild_name, current_leader_user_id, new_leader_user_id = _transfer_leadership_state(
        current_leader_member,
        new_leader_member,
    )
    _schedule_followup_after_commit(
        lambda: _send_transfer_leadership_followups(
            guild,
            guild_name,
            current_leader_user_id,
            new_leader_user_id,
        )
    )
