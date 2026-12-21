"""
帮会仓库视图
"""

import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.utils import safe_int, sanitize_error_message
from core.utils.rate_limit import rate_limit_page_get, rate_limit_redirect

from ..decorators import require_guild_manager, require_guild_member
from ..models import GuildExchangeLog, GuildExchangeRequest
from ..services import exchange_requests as exchange_request_service
from ..services import exchange_whitelist as exchange_whitelist_service
from ..services import warehouse as warehouse_service
from ..services.assets import get_guild_troop_assets
from ..services.cavalry import (
    finalize_guild_cavalry_training,
    get_guild_cavalry_recruitment_state,
    recruit_guild_cavalry,
)
from .helpers import build_guild_member_context, execute_guild_action

# item_key 格式验证正则（只允许小写字母、数字、下划线）
ITEM_KEY_PATTERN = re.compile(r"^[a-z0-9_]+$")


def _resolve_whitelist_return_url(request) -> str:
    if request.POST.get("next") == "warehouse":
        page = safe_int(request.POST.get("page"), default=1, min_val=1)
        return_url = reverse("guilds:warehouse")
        if page > 1:
            return f"{return_url}?page={page}"
        return return_url
    return reverse("guilds:exchange_requests")


def _format_exchange_success_message(result) -> str:
    if isinstance(result, GuildExchangeLog):
        item_name = warehouse_service.resolve_warehouse_item_display_name_with_db(result.item_key)
        return f"已免审批兑换 {item_name} ×{result.quantity}（消耗 {result.contribution_cost} 贡献）"
    return "已提交领用申请，请等待帮主或管理员审批"


def _format_whitelist_add_message(result: dict) -> str:
    name = result["item_display_name"]
    approved = int(result["auto_approved_count"])
    remaining = int(result["remaining_pending_count"])
    if approved > 0 and remaining > 0:
        return (
            f"已将【{name}】加入免审批白名单，自动发放 {approved} 条待审批申请，"
            f"另有 {remaining} 条因条件或库存不足保留待审"
        )
    if approved > 0:
        return f"已将【{name}】加入免审批白名单，并自动发放 {approved} 条待审批申请"
    if remaining > 0:
        return f"已将【{name}】加入免审批白名单，{remaining} 条已有待审批申请因条件或库存不足保留待审"
    if not result["created"]:
        return f"【{name}】已在免审批白名单中"
    return f"已将【{name}】加入免审批白名单，成员领用将直接发放"


def _format_whitelist_remove_message(result: dict) -> str:
    name = result["item_display_name"]
    if result["removed"]:
        return f"已将【{name}】移出免审批白名单"
    return f"【{name}】不在免审批白名单中"


@login_required
@require_guild_member
@rate_limit_page_get("page_guild_warehouse_get")
def warehouse(request):
    """帮会资产：护院详情、物品与领用申请。"""
    member = request.guild_member
    finalize_guild_cavalry_training(member.guild_id)

    # 获取分页参数
    page = safe_int(request.GET.get("page", 1), default=1, min_val=1)

    cavalry = get_guild_cavalry_recruitment_state(member.guild, member)
    # 获取仓库物品列表（分页），复用已加载的铁骑状态避免重复查询
    warehouse_data = warehouse_service.get_warehouse_items(
        member.guild, page=page, per_page=8, member=member, cavalry_state=cavalry
    )
    guild_pending, my_pending = exchange_request_service.get_pending_exchange_request_counts(member.guild, member)
    context = build_guild_member_context(
        member,
        warehouse_items=warehouse_data["items"],
        pagination=warehouse_data,
        reserved_contribution=warehouse_data["reserved_contribution"],
        available_contribution=warehouse_data["available_contribution"],
        pending_exchange_request_count=guild_pending,
        my_pending_exchange_request_count=my_pending,
        cavalry=cavalry,
        troop_assets=get_guild_troop_assets(member.guild, cavalry=cavalry),
    )

    return render(request, "guilds/warehouse.html", context)


@login_required
@require_guild_manager
@require_POST
@rate_limit_redirect("guild_recruit_cavalry", limit=10, window_seconds=60)
def recruit_cavalry(request):
    """管理者在天赋弹窗中使用帮会资源开始训练。"""
    quantity = safe_int(request.POST.get("quantity"), default=0)
    member = request.guild_member
    execute_guild_action(
        request,
        action=lambda: recruit_guild_cavalry(member.guild, request.user, quantity),
        success_message=lambda result: f"已开始训练 {result['quantity']} 名嗜血铁骑，整批完成后将计入帮会仓库。",
        error_message_formatter=sanitize_error_message,
    )
    return redirect(f"{reverse('guilds:technology')}?node=wolf_bloodthirsty_cavalry")


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_exchange_item", limit=20, window_seconds=60)
def exchange_item(request, item_key):
    """兑换物品"""
    page = safe_int(request.POST.get("page"), default=1, min_val=1)
    return_url = reverse("guilds:warehouse")
    if page > 1:
        return_url = f"{return_url}?page={page}"
    # 验证 item_key 格式（防止注入攻击）
    if not item_key or not ITEM_KEY_PATTERN.match(item_key):
        messages.error(request, "无效的物品标识")
        return redirect(return_url)

    member = request.guild_member
    max_quantity = 100_000_000 if warehouse_service.is_resource_exchange_item(item_key) else 100
    quantity = (
        safe_int(request.POST.get("quantity"), default=0)
        if item_key == "bloodthirsty_cavalry"
        else safe_int(request.POST.get("quantity", 1), default=1, min_val=1, max_val=max_quantity)
    )
    note = request.POST.get("note", "").strip()

    execute_guild_action(
        request,
        action=lambda: warehouse_service.submit_exchange_request(member, item_key, quantity, note),
        success_message=_format_exchange_success_message,
        error_message_formatter=sanitize_error_message,
    )

    return redirect(return_url)


@login_required
@require_guild_member
def exchange_request_list(request):
    """领用审批列表（管理员查看全帮待审与白名单配置，成员查看本人申请）。"""
    member = request.guild_member
    finalize_guild_cavalry_training(member.guild_id)
    page_data = exchange_request_service.load_exchange_requests_page_data(member.guild, member)
    whitelist_data = (
        exchange_whitelist_service.load_exchange_whitelist_panel_data(member.guild)
        if member.can_manage
        else {
            "whitelist_entries": [],
            "whitelist_count": 0,
            "whitelist_candidate_groups": [],
            "has_whitelist_candidates": False,
        }
    )
    context = build_guild_member_context(
        member,
        pending_requests=page_data["pending_requests"],
        history_requests=page_data["history_requests"],
        pending_count=page_data["pending_count"],
        whitelist_entries=whitelist_data["whitelist_entries"],
        whitelist_count=whitelist_data["whitelist_count"],
        whitelist_candidate_groups=whitelist_data["whitelist_candidate_groups"],
        has_whitelist_candidates=whitelist_data["has_whitelist_candidates"],
    )
    return render(request, "guilds/exchange_requests.html", context)


@login_required
@require_guild_manager
@require_POST
@rate_limit_redirect("guild_exchange_whitelist_add", limit=20, window_seconds=60)
def add_exchange_whitelist_view(request):
    """帮主或管理员将物品加入免审批领用白名单。"""
    return_url = _resolve_whitelist_return_url(request)
    item_key = request.POST.get("item_key", "").strip()
    if not item_key or not ITEM_KEY_PATTERN.match(item_key):
        messages.error(request, "无效的物品标识")
        return redirect(return_url)

    member = request.guild_member
    execute_guild_action(
        request,
        action=lambda: exchange_whitelist_service.add_exchange_whitelist_item(member.guild, request.user, item_key),
        success_message=_format_whitelist_add_message,
        error_message_formatter=sanitize_error_message,
    )
    return redirect(return_url)


@login_required
@require_guild_manager
@require_POST
@rate_limit_redirect("guild_exchange_whitelist_remove", limit=20, window_seconds=60)
def remove_exchange_whitelist_view(request):
    """帮主或管理员将物品移出免审批领用白名单。"""
    return_url = _resolve_whitelist_return_url(request)
    item_key = request.POST.get("item_key", "").strip()
    if not item_key or not ITEM_KEY_PATTERN.match(item_key):
        messages.error(request, "无效的物品标识")
        return redirect(return_url)

    member = request.guild_member
    execute_guild_action(
        request,
        action=lambda: exchange_whitelist_service.remove_exchange_whitelist_item(member.guild, request.user, item_key),
        success_message=_format_whitelist_remove_message,
        error_message_formatter=sanitize_error_message,
    )
    return redirect(return_url)


@login_required
@require_guild_manager
@require_POST
@rate_limit_redirect("guild_exchange_approve", limit=20, window_seconds=60)
def approve_exchange_request_view(request, request_id):
    """审核通过领用申请。"""
    member = request.guild_member
    exchange_request = get_object_or_404(
        GuildExchangeRequest.objects.select_related("member__user__manor"),
        id=request_id,
        guild=member.guild,
    )
    execute_guild_action(
        request,
        action=lambda: exchange_request_service.approve_exchange_request(exchange_request, request.user),
        success_message=lambda _result: f"已通过{exchange_request.member.user.manor.display_name}的领用申请",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:exchange_requests")


@login_required
@require_guild_manager
@require_POST
@rate_limit_redirect("guild_exchange_reject", limit=20, window_seconds=60)
def reject_exchange_request_view(request, request_id):
    """驳回领用申请。"""
    member = request.guild_member
    exchange_request = get_object_or_404(
        GuildExchangeRequest.objects.select_related("member__user__manor"),
        id=request_id,
        guild=member.guild,
    )
    note = request.POST.get("note", "").strip()
    execute_guild_action(
        request,
        action=lambda: exchange_request_service.reject_exchange_request(exchange_request, request.user, note),
        success_message=lambda _result: f"已拒绝{exchange_request.member.user.manor.display_name}的领用申请",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:exchange_requests")


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_exchange_cancel", limit=20, window_seconds=60)
def cancel_exchange_request_view(request, request_id):
    """申请人撤回自己的待审申请。"""
    member = request.guild_member
    exchange_request = get_object_or_404(
        GuildExchangeRequest,
        id=request_id,
        guild=member.guild,
    )
    execute_guild_action(
        request,
        action=lambda: exchange_request_service.cancel_exchange_request(exchange_request, request.user),
        success_message="已撤回领用申请",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:exchange_requests")


@login_required
@require_guild_member
def exchange_logs(request):
    """兑换日志"""
    member = request.guild_member
    guild_pending, my_pending = exchange_request_service.get_pending_exchange_request_counts(member.guild, member)
    context = build_guild_member_context(
        member,
        logs=warehouse_service.get_exchange_logs(member.guild, 50),
        pending_exchange_request_count=guild_pending,
        my_pending_exchange_request_count=my_pending,
    )

    return render(request, "guilds/exchange_logs.html", context)
