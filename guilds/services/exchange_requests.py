"""帮会资产领用审批服务。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

import guilds.constants as guild_constants
from battle.models import TroopTemplate
from core.exceptions import GuildMembershipError, GuildPermissionError, GuildWarehouseError, TroopCapacityFullError
from core.utils.db_locks import self_lock_targets
from gameplay.models import ItemTemplate, Manor
from gameplay.services.manor.troop_capacity import ensure_manor_troop_capacity_locked
from gameplay.utils.template_loader import get_item_templates_by_keys

from ..models import Guild, GuildExchangeLog, GuildExchangeRequest, GuildExchangeWhitelist, GuildMember, GuildWarehouse
from .cavalry import CAVALRY_ITEM_KEY, _finalize_cavalry_training_locked
from .cavalry import _validate_guild as _validate_cavalry_guild
from .cavalry import _validate_quantity as _validate_cavalry_quantity
from .cavalry import get_cavalry_recruitment_config
from .member_notifications import send_system_message_to_user
from .utils import lock_active_member_for_guild
from .warehouse import (
    MANOR_RESOURCE_ITEM_KEYS,
    NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS,
    _get_current_week_start_at,
    _get_item_display_image_url,
    _get_projected_resource_quantity,
    _should_exchange_projected_resource_item,
    calculate_resource_exchange_cost,
    ensure_guild_item_exchangeable_key,
    execute_exchange_locked,
    get_member_weekly_exchange_quantity,
    is_resource_exchange_item,
    is_warehouse_item_exchangeable,
    resolve_warehouse_item_display_meta,
    resolve_warehouse_item_display_name,
    resolve_warehouse_item_display_name_with_db,
)
from .warehouse_config import get_weekly_personal_limit

logger = logging.getLogger(__name__)


def _today_start_at() -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate(), datetime.min.time()))


def _get_reserved_contribution_locked(guild_locked: Guild, member_locked: GuildMember) -> int:
    total = (
        GuildExchangeRequest.objects.filter(
            guild=guild_locked,
            member=member_locked,
            status="pending",
        ).aggregate(
            total=Sum("contribution_cost")
        )["total"]
        or 0
    )
    return max(0, int(total))


def _validate_exchange_request_submission_locked(
    manor_locked: Manor,
    guild_locked: Guild,
    member_locked: GuildMember,
    item_key: str,
    quantity: int,
) -> int:
    if not guild_locked.is_active:
        raise GuildWarehouseError("帮会已解散")

    from guilds.services.membership_history import ensure_member_tenure_eligible

    ensure_member_tenure_eligible(
        member_locked,
        min_seconds=guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS,
        action_label="兑换帮会仓库物资",
        error_cls=GuildWarehouseError,
    )

    ensure_guild_item_exchangeable_key(item_key)

    if item_key == CAVALRY_ITEM_KEY:
        _validate_cavalry_quantity(quantity, operation_label="申请")
    else:
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise GuildWarehouseError("兑换数量必须为正整数")
        if is_resource_exchange_item(item_key):
            calculate_resource_exchange_cost(item_key, quantity)

    member_locked.reset_daily_limits()

    if GuildExchangeRequest.objects.filter(
        guild=guild_locked,
        member=member_locked,
        item_key=item_key,
        status="pending",
    ).exists():
        raise GuildWarehouseError("您已提交该物品的领用申请，请等待审批")

    today_pending_count = GuildExchangeRequest.objects.filter(
        guild=guild_locked,
        member=member_locked,
        status="pending",
        created_at__gte=_today_start_at(),
    ).count()
    if member_locked.daily_exchange_count + today_pending_count >= guild_constants.DAILY_EXCHANGE_LIMIT:
        raise GuildWarehouseError(f"今日兑换次数已达上限（{guild_constants.DAILY_EXCHANGE_LIMIT}次）")

    weekly_limit = get_weekly_personal_limit(item_key)
    if weekly_limit > 0:
        weekly_exchanged = get_member_weekly_exchange_quantity(member_locked, item_key)
        weekly_pending = int(
            GuildExchangeRequest.objects.filter(
                guild=guild_locked,
                member=member_locked,
                item_key=item_key,
                status="pending",
                created_at__gte=_get_current_week_start_at(),
            ).aggregate(total=Sum("quantity"))["total"]
            or 0
        )
        used_quantity = weekly_exchanged + weekly_pending
        if used_quantity + quantity > weekly_limit:
            if used_quantity >= weekly_limit:
                raise GuildWarehouseError(f"本周该物品兑换次数已达上限（{weekly_limit}件）")
            remaining = max(0, weekly_limit - used_quantity)
            raise GuildWarehouseError(f"本周该物品剩余可兑换{remaining}件")

    if item_key == CAVALRY_ITEM_KEY:
        _validate_cavalry_guild(guild_locked)
        _finalize_cavalry_training_locked(guild_locked, timezone.now())
        stock = GuildWarehouse.objects.select_for_update().filter(guild=guild_locked, item_key=CAVALRY_ITEM_KEY).first()
        if stock is None or stock.quantity < quantity:
            raise GuildWarehouseError(f"嗜血铁骑库存不足，剩余{stock.quantity if stock else 0}名")
        if not TroopTemplate.objects.filter(key=CAVALRY_ITEM_KEY).exists():
            raise GuildWarehouseError("嗜血铁骑暂时无法兑换，请稍后再试")
        try:
            ensure_manor_troop_capacity_locked(manor_locked, quantity)
        except TroopCapacityFullError as exc:
            raise GuildWarehouseError(str(exc)) from exc
        total_cost = quantity * get_cavalry_recruitment_config()["contribution_per_unit"]
    elif _should_exchange_projected_resource_item(guild=guild_locked, item_key=item_key):
        available_quantity = _get_projected_resource_quantity(guild_locked, item_key)
        if available_quantity < quantity:
            raise GuildWarehouseError(f"库存不足，剩余{available_quantity}件")
        if item_key not in MANOR_RESOURCE_ITEM_KEYS and not ItemTemplate.objects.filter(key=item_key).exists():
            raise GuildWarehouseError("物品不存在")
        total_cost = calculate_resource_exchange_cost(item_key, quantity)
    else:
        warehouse_item = (
            GuildWarehouse.objects.select_for_update().filter(guild=guild_locked, item_key=item_key).first()
        )
        if not warehouse_item:
            raise GuildWarehouseError("物品不存在")
        if warehouse_item.quantity < quantity:
            raise GuildWarehouseError(f"库存不足，剩余{warehouse_item.quantity}件")

        if item_key not in MANOR_RESOURCE_ITEM_KEYS:
            template = ItemTemplate.objects.filter(key=item_key).first()
            display_meta = resolve_warehouse_item_display_meta(item_key)
            if template is None and not display_meta:
                raise GuildWarehouseError("物品不存在")
            if not is_warehouse_item_exchangeable(
                item_key,
                template=template,
                display_meta=display_meta,
                contribution_cost=warehouse_item.contribution_cost,
            ):
                raise GuildWarehouseError("此物品不可在帮会资产中直接使用")

        total_cost = (
            calculate_resource_exchange_cost(item_key, quantity)
            if is_resource_exchange_item(item_key)
            else int(warehouse_item.contribution_cost) * quantity
        )

    reserved_contribution = _get_reserved_contribution_locked(guild_locked, member_locked)
    available_contribution = max(0, int(member_locked.current_contribution or 0) - reserved_contribution)
    if available_contribution < total_cost:
        if reserved_contribution > 0:
            raise GuildWarehouseError(
                f"贡献度不足，需可用贡献{total_cost}（当前待审批申请已预占{reserved_contribution}）"
            )
        raise GuildWarehouseError(f"贡献度不足，需要{total_cost}贡献")

    return total_cost


def submit_exchange_request(
    member: GuildMember,
    item_key: str,
    quantity: int = 1,
    note: str = "",
) -> GuildExchangeRequest | GuildExchangeLog:
    """成员提交帮会资产领用；白名单物品免审批直接发放，其余创建待审批申请。"""
    normalized_key = str(item_key or "").strip()
    clean_note = (note or "").strip()[:120]

    with transaction.atomic():
        manor_locked = Manor.objects.select_for_update().get(user=member.user)
        guild_locked = Guild.objects.select_for_update().get(pk=member.guild_id)
        try:
            member_locked = lock_active_member_for_guild(member, model=GuildMember)
        except GuildMembershipError as exc:
            raise GuildWarehouseError(str(exc)) from exc
        member_locked.guild = guild_locked

        total_cost = _validate_exchange_request_submission_locked(
            manor_locked,
            guild_locked,
            member_locked,
            normalized_key,
            quantity,
        )

        if GuildExchangeWhitelist.objects.filter(guild=guild_locked, item_key=normalized_key).exists():
            return execute_exchange_locked(
                manor_locked,
                guild_locked,
                member_locked,
                normalized_key,
                quantity,
                reviewed_by=None,
                is_whitelist=True,
            )

        try:
            request_obj = GuildExchangeRequest.objects.create(
                guild=guild_locked,
                member=member_locked,
                item_key=normalized_key,
                quantity=quantity,
                contribution_cost=total_cost,
                note=clean_note,
                status="pending",
            )
        except IntegrityError as exc:
            raise GuildWarehouseError("您已提交该物品的领用申请，请等待审批") from exc

    return request_obj


def _send_exchange_review_message(
    *,
    user_id: int,
    guild_name: str,
    approved: bool,
    item_key: str,
    quantity: int,
    contribution_cost: int,
    review_note: str = "",
    is_whitelist: bool = False,
) -> None:
    item_name = resolve_warehouse_item_display_name_with_db(item_key)
    if approved:
        title = "帮会领用申请已通过"
        if is_whitelist:
            body = (
                f"您在【{guild_name}】申请领用的【{item_name} ×{quantity}】已因加入免审批白名单自动通过，"
                f"消耗贡献 {contribution_cost}，物品已发放。"
            )
        else:
            body = (
                f"您在【{guild_name}】申请领用的【{item_name} ×{quantity}】已获批通过，"
                f"消耗贡献 {contribution_cost}，物品已发放。"
            )
        action = "approve_exchange_request"
    else:
        reason = review_note.strip() or "无"
        title = "帮会领用申请未通过"
        body = f"您在【{guild_name}】申请领用的【{item_name} ×{quantity}】未获通过。\n驳回原因：{reason}"
        action = "reject_exchange_request"

    send_system_message_to_user(
        user_id,
        title=title,
        body=body,
        action=action,
        guild_name=guild_name,
        logger=logger,
    )


def approve_exchange_request(
    exchange_request: GuildExchangeRequest,
    reviewer: Any,
    *,
    is_whitelist: bool = False,
    review_note: str = "",
    require_whitelisted: bool = False,
) -> GuildExchangeRequest:
    """帮主或管理员审核通过领用申请，原子完成扣款、扣库存与物资发放。"""
    clean_review_note = (review_note or "").strip()[:200]
    try:
        applicant_member_id, applicant_user_id, guild_id = (
            GuildExchangeRequest.objects.select_related("member")
            .values_list("member_id", "member__user_id", "guild_id")
            .get(pk=exchange_request.pk)
        )
    except GuildExchangeRequest.DoesNotExist as exc:
        raise GuildWarehouseError("领用申请不存在") from exc

    reviewer_member_id = (
        GuildMember.objects.filter(guild_id=guild_id, user=reviewer, is_active=True)
        .values_list("id", flat=True)
        .first()
    )
    if reviewer_member_id is None:
        raise GuildPermissionError("您没有审批权限")

    with transaction.atomic():
        manor_locked = Manor.objects.select_for_update().get(user_id=applicant_user_id)
        guild_locked = Guild.objects.select_for_update().get(pk=guild_id)
        if not guild_locked.is_active:
            raise GuildWarehouseError("帮会已解散")

        locked_members = {
            row.pk: row
            for row in (
                GuildMember.objects.select_for_update(of=self_lock_targets())
                .select_related("guild", "user")
                .filter(pk__in=sorted({int(applicant_member_id), int(reviewer_member_id)}))
                .order_by("pk")
            )
        }
        reviewer_locked = locked_members.get(int(reviewer_member_id))
        if (
            reviewer_locked is None
            or not reviewer_locked.is_active
            or reviewer_locked.guild_id != guild_locked.pk
            or not reviewer_locked.can_manage
        ):
            raise GuildPermissionError("您没有审批权限")

        applicant_locked = locked_members.get(int(applicant_member_id))
        if applicant_locked is None or not applicant_locked.is_active or applicant_locked.guild_id != guild_locked.pk:
            raise GuildWarehouseError("申请人已不在本帮会")
        applicant_locked.guild = guild_locked

        req_locked = GuildExchangeRequest.objects.select_for_update().get(pk=exchange_request.pk)
        if (req_locked.guild_id, req_locked.member_id) != (guild_locked.pk, applicant_locked.pk):
            raise GuildWarehouseError("领用申请状态异常，请刷新后重试")
        if req_locked.status != "pending":
            raise GuildWarehouseError("该领用申请已被处理")
        if (
            require_whitelisted
            and not GuildExchangeWhitelist.objects.filter(
                guild=guild_locked,
                item_key=req_locked.item_key,
            ).exists()
        ):
            raise GuildWarehouseError("该物品已移出免审批白名单")

        exchange_log = execute_exchange_locked(
            manor_locked,
            guild_locked,
            applicant_locked,
            req_locked.item_key,
            req_locked.quantity,
            reviewed_by=reviewer,
            is_whitelist=is_whitelist,
        )
        actual_cost = exchange_log.contribution_cost

        now = timezone.now()
        req_locked.status = "approved"
        req_locked.contribution_cost = actual_cost
        req_locked.reviewed_by = reviewer
        req_locked.reviewed_at = now
        update_fields = ["status", "contribution_cost", "reviewed_by", "reviewed_at"]
        if clean_review_note:
            req_locked.review_note = clean_review_note
            update_fields.append("review_note")
        req_locked.save(update_fields=update_fields)

        item_key = req_locked.item_key
        quantity = req_locked.quantity
        guild_name = guild_locked.name
        transaction.on_commit(
            lambda: _send_exchange_review_message(
                user_id=applicant_user_id,
                guild_name=guild_name,
                approved=True,
                item_key=item_key,
                quantity=quantity,
                contribution_cost=actual_cost,
                is_whitelist=is_whitelist,
            )
        )

    return req_locked


def reject_exchange_request(
    exchange_request: GuildExchangeRequest,
    reviewer: Any,
    note: str = "",
) -> GuildExchangeRequest:
    """帮主或管理员拒绝领用申请。"""
    clean_note = (note or "").strip()[:200]
    try:
        guild_id = GuildExchangeRequest.objects.values_list("guild_id", flat=True).get(pk=exchange_request.pk)
    except GuildExchangeRequest.DoesNotExist as exc:
        raise GuildWarehouseError("领用申请不存在") from exc

    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().get(pk=guild_id)
        reviewer_locked = (
            GuildMember.objects.select_for_update().filter(guild=guild_locked, user=reviewer, is_active=True).first()
        )
        if reviewer_locked is None or not reviewer_locked.can_manage:
            raise GuildPermissionError("您没有审批权限")

        req_locked = (
            GuildExchangeRequest.objects.select_for_update(of=self_lock_targets())
            .select_related("member")
            .get(pk=exchange_request.pk)
        )
        if req_locked.guild_id != guild_locked.pk:
            raise GuildWarehouseError("领用申请状态异常，请刷新后重试")
        if req_locked.status != "pending":
            raise GuildWarehouseError("该领用申请已被处理")

        req_locked.status = "rejected"
        req_locked.reviewed_by = reviewer
        req_locked.reviewed_at = timezone.now()
        req_locked.review_note = clean_note
        req_locked.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note"])

        applicant_user_id = req_locked.member.user_id
        guild_name = guild_locked.name
        item_key = req_locked.item_key
        quantity = req_locked.quantity
        transaction.on_commit(
            lambda: _send_exchange_review_message(
                user_id=applicant_user_id,
                guild_name=guild_name,
                approved=False,
                item_key=item_key,
                quantity=quantity,
                contribution_cost=req_locked.contribution_cost,
                review_note=clean_note,
            )
        )

    return req_locked


def cancel_exchange_request(exchange_request: GuildExchangeRequest, user: Any) -> GuildExchangeRequest:
    """申请人撤回自己的待审批领用申请。"""
    try:
        guild_id, member_id = GuildExchangeRequest.objects.values_list("guild_id", "member_id").get(
            pk=exchange_request.pk
        )
    except GuildExchangeRequest.DoesNotExist as exc:
        raise GuildWarehouseError("领用申请不存在") from exc

    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().get(pk=guild_id)
        GuildMember.objects.select_for_update().filter(pk=member_id).first()
        req_locked = (
            GuildExchangeRequest.objects.select_for_update(of=self_lock_targets())
            .select_related("member")
            .get(pk=exchange_request.pk)
        )
        if req_locked.guild_id != guild_locked.pk or req_locked.member.user_id != user.id:
            raise GuildPermissionError("只能撤回自己提交的领用申请")
        if req_locked.status != "pending":
            raise GuildWarehouseError("该申请已处理，无法撤回")

        req_locked.status = "cancelled"
        req_locked.reviewed_at = timezone.now()
        req_locked.save(update_fields=["status", "reviewed_at"])

    return req_locked


def cancel_pending_exchange_requests_for_member_locked(
    member: GuildMember,
    *,
    now: datetime | None = None,
    reason: str = "成员已离开帮会",
) -> int:
    """成员退帮或被辞退时，在锁内取消其全部待审批领用申请。"""
    cancelled_at = now or timezone.now()
    return GuildExchangeRequest.objects.filter(
        guild_id=member.guild_id,
        member=member,
        status="pending",
    ).update(
        status="cancelled",
        reviewed_at=cancelled_at,
        review_note=reason[:200],
    )


def cancel_pending_exchange_requests_for_guild_locked(
    guild: Guild,
    *,
    now: datetime | None = None,
    reason: str = "帮会已解散",
) -> int:
    """帮会解散时，在锁内取消全部待审批领用申请。"""
    cancelled_at = now or timezone.now()
    return GuildExchangeRequest.objects.filter(
        guild=guild,
        status="pending",
    ).update(
        status="cancelled",
        reviewed_at=cancelled_at,
        review_note=reason[:200],
    )


def get_pending_exchange_request_counts(guild: Guild, member: GuildMember) -> tuple[int, int]:
    """返回 (全帮待审批数, 当前成员待审批数)。"""
    counts = GuildExchangeRequest.objects.filter(guild=guild, status="pending").aggregate(
        guild_pending=Count("id"),
        my_pending=Count("id", filter=Q(member=member)),
    )
    return int(counts["guild_pending"] or 0), int(counts["my_pending"] or 0)


def resolve_live_stock_map(guild: Guild, item_keys: set[str]) -> dict[str, int]:
    if not item_keys:
        return {}
    warehouse_quantities = dict(
        GuildWarehouse.objects.filter(guild=guild, item_key__in=item_keys).values_list("item_key", "quantity")
    )
    stock_by_key: dict[str, int] = {}
    for key in item_keys:
        if key in warehouse_quantities:
            stock_by_key[key] = max(0, int(warehouse_quantities[key] or 0))
        elif _should_exchange_projected_resource_item(guild=guild, item_key=key):
            stock_by_key[key] = _get_projected_resource_quantity(guild, key)
        else:
            stock_by_key[key] = 0
    return stock_by_key


_resolve_live_stock_map = resolve_live_stock_map


def load_exchange_requests_page_data(
    guild: Guild,
    member: GuildMember,
    *,
    history_limit: int = 30,
) -> dict[str, Any]:
    """加载领用审批页数据（管理查看全帮，普通成员查看本人）。"""
    pending_qs = GuildExchangeRequest.objects.filter(guild=guild, status="pending").select_related(
        "member__user__manor"
    )
    history_qs = (
        GuildExchangeRequest.objects.filter(guild=guild)
        .exclude(status="pending")
        .select_related("member__user__manor", "reviewed_by__manor")
    )
    if not member.can_manage:
        pending_qs = pending_qs.filter(member=member)
        history_qs = history_qs.filter(member=member)

    pending_requests = list(pending_qs.order_by("created_at", "id"))
    history_requests = list(history_qs.order_by("-reviewed_at", "-id")[:history_limit])

    all_requests = pending_requests + history_requests
    item_keys = {str(req.item_key or "").strip() for req in all_requests if str(req.item_key or "").strip()}
    templates_dict = get_item_templates_by_keys(item_keys)
    template_names = {
        key: tpl.name for key, tpl in templates_dict.items() if getattr(tpl, "name", "") and tpl.name != key
    }
    live_stock_by_key = _resolve_live_stock_map(guild, {req.item_key for req in pending_requests})

    for req in all_requests:
        key = str(req.item_key or "").strip()
        template = templates_dict.get(key)
        display_meta = resolve_warehouse_item_display_meta(key)
        setattr(req, "item_display_name", resolve_warehouse_item_display_name(key, template_names))
        setattr(
            req,
            "item_display_rarity",
            getattr(template, "rarity", "") or display_meta.get("rarity") or "gray",
        )
        setattr(req, "item_display_image_url", _get_item_display_image_url(key, template, display_meta))
        setattr(req, "item_display_icon", getattr(template, "icon", "") or display_meta.get("icon", ""))

        current_stock = live_stock_by_key.get(key, 0)
        stock_sufficient = current_stock >= int(req.quantity or 0)
        is_non_exchangeable = key in NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS
        applicant_tenure_wait = 0
        if req.status == "pending" and getattr(req, "member", None) is not None:
            from guilds.services.membership_history import format_wait_duration, get_member_tenure_remaining_seconds

            applicant_tenure_wait = get_member_tenure_remaining_seconds(
                req.member,
                min_seconds=guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS,
            )
        setattr(req, "current_stock", current_stock)
        setattr(req, "stock_sufficient", stock_sufficient)
        setattr(
            req,
            "can_approve",
            bool(
                member.can_manage
                and req.status == "pending"
                and stock_sufficient
                and not is_non_exchangeable
                and applicant_tenure_wait <= 0
            ),
        )
        if is_non_exchangeable:
            approve_reason = "该资源已禁止领用兑换，请拒绝此申请"
        elif applicant_tenure_wait > 0:
            tenure_label = format_wait_duration(guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS)
            approve_reason = f"申请人入帮未满{tenure_label}，还需等待{format_wait_duration(applicant_tenure_wait)}"
        elif not stock_sufficient:
            approve_reason = "库存不足，暂时无法通过"
        else:
            approve_reason = ""
        setattr(req, "approve_disabled_reason", approve_reason)
        setattr(req, "can_cancel", bool(req.member_id == member.id and req.status == "pending"))

    return {
        "pending_requests": pending_requests,
        "history_requests": history_requests,
        "pending_count": len(pending_requests),
    }
