"""
帮会核心视图：大厅、列表、创建、详情
"""

from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import ensure_csrf_cookie

import guilds.constants as guild_constants
from core.utils import safe_int, safe_ordering
from core.utils.rate_limit import rate_limit_redirect
from gameplay.models import Manor

from ..decorators import require_guild_leader
from ..models import Guild
from ..services import guild as guild_service
from ..services.technology_production import get_guild_technology_daily_upkeep
from ..services.warehouse import get_guild_material_balances
from .contribution import build_guild_resource_context
from .helpers import execute_guild_action, load_guild_leader, load_recent_announcements


@login_required
def guild_hall(request: Any) -> HttpResponse:
    """帮会大厅 - 入口页面"""
    user = request.user

    # 检查是否已加入帮会
    if hasattr(user, "guild_membership") and user.guild_membership.is_active:
        # 已加入帮会，重定向到帮会详情
        return redirect("guilds:detail", guild_id=user.guild_membership.guild.id)

    # 未加入帮会，显示帮会列表（预加载活跃成员数与帮主，消除模板 N+1）
    guilds = (
        Guild.objects.with_member_count()
        .with_leader()
        .filter(is_active=True)
        .order_by("-level", "-created_at")[: guild_constants.GUILD_HALL_DISPLAY_LIMIT]
    )

    context = {
        "guilds": guilds,
        "can_create": True,
    }

    return render(request, "guilds/hall.html", context)


@login_required
def guild_list(request: Any) -> HttpResponse:
    """帮会列表"""
    ordering = safe_ordering(
        request.GET.get("ordering", "-level"),
        "-level",
        allowed=guild_service.ALLOWED_GUILD_LIST_ORDERINGS,
    )
    search = request.GET.get("search", "")
    page = safe_int(request.GET.get("page", 1), default=1, min_val=1)
    page_size = guild_constants.GUILD_LIST_PAGE_SIZE

    guilds = guild_service.get_guild_list(ordering=ordering, search=search, page=page, page_size=page_size)

    context = {
        "guilds": guilds,
        "ordering": ordering,
        "search": search,
        "page": page,
    }

    return render(request, "guilds/list.html", context)


@login_required
def guild_search(request: Any) -> HttpResponse:
    """搜索帮会"""
    query = request.GET.get("q", "")

    if query:
        # 预加载活跃成员数与帮主，消除模板 N+1
        guilds = (
            Guild.objects.with_member_count()
            .with_leader()
            .filter(Q(name__icontains=query) & Q(is_active=True))
            .order_by("-level")[:10]
        )
    else:
        guilds = []

    context = {
        "guilds": guilds,
        "query": query,
    }

    return render(request, "guilds/search.html", context)


@login_required
@rate_limit_redirect("guild_create", limit=3, window_seconds=60)
def create_guild(request: Any) -> HttpResponse:
    """创建帮会"""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()
        emblem = request.POST.get("emblem", "default")

        outcome = execute_guild_action(
            request,
            action=lambda: guild_service.create_guild(
                user=request.user,
                name=name,
                description=description,
                emblem=emblem,
            ),
            success_message=lambda guild: f"恭喜！帮会【{guild.name}】创建成功！",
        )
        if outcome.succeeded and outcome.result is not None:
            return redirect("guilds:detail", guild_id=outcome.result.id)

    # GET请求，显示创建表单
    manor = get_object_or_404(Manor, user=request.user)

    # 获取可用金条数量（从仓库扣除拍卖行冻结部分；建帮允许使用绑定金条）
    from gameplay.models import InventoryItem
    from trade.services.auction.gold_bars import get_frozen_gold_bars_locked

    raw_gold_bar_count = (
        InventoryItem.objects.filter(
            manor=manor,
            template__key="gold_bar",
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .values_list("quantity", flat=True)
        .first()
        or 0
    )
    frozen_gold_bars = get_frozen_gold_bars_locked(manor) if raw_gold_bar_count else 0
    gold_bar_count = max(0, int(raw_gold_bar_count) - int(frozen_gold_bars))

    context = {
        "manor": manor,
        "gold_bar_count": gold_bar_count,
        "creation_cost": guild_constants.GUILD_CREATION_COST,
    }

    return render(request, "guilds/create.html", context)


@login_required
@ensure_csrf_cookie
def guild_detail(request: Any, guild_id: int) -> HttpResponse:
    """帮会详情页面"""
    guild = get_object_or_404(Guild.objects.with_member_count(), id=guild_id, is_active=True)
    user = request.user

    # 检查是否是本帮会成员
    is_member = False
    member = None
    if hasattr(user, "guild_membership") and user.guild_membership.is_active:
        if user.guild_membership.guild_id == guild.id:
            is_member = True
            member = user.guild_membership
            # 复用已查出的 Guild 实例，避免后续访问 member.guild 时再次查询 guilds 表。
            member.guild = guild

    leader = load_guild_leader(guild)
    announcements = load_recent_announcements(guild, limit=1)

    context = {
        "guild": guild,
        "is_member": is_member,
        "member": member,
        "leader": leader,
        "member_count": guild.current_member_count,
        "announcements": announcements,
        "guild_upgrade_cost": guild_service.calculate_guild_upgrade_cost(guild.level),
    }
    if is_member and member is not None:
        from ..models import GuildExchangeRequest

        manor = get_object_or_404(Manor, user=request.user)
        # build_guild_resource_context 已包含 guild_material_balances，无需重复查询。
        context.update(build_guild_resource_context(member, manor=manor))
        context["tech_production_daily_upkeep"] = get_guild_technology_daily_upkeep(guild)
        if member.can_manage:
            context["pending_exchange_request_count"] = GuildExchangeRequest.objects.filter(
                guild=guild, status="pending"
            ).count()

    return render(request, "guilds/detail.html", context)


@login_required
@require_guild_leader
@rate_limit_redirect("guild_info", limit=10, window_seconds=60)
def guild_info(request: Any, guild_id: int) -> HttpResponse:
    """帮会信息设置"""
    guild = get_object_or_404(Guild, id=guild_id, is_active=True)
    member = request.guild_member

    # 验证是否为本帮会成员（防止跨帮会越权）
    if member.guild_id != guild.id:
        messages.error(request, "你不是该帮会成员")
        return redirect("guilds:detail", guild_id=member.guild_id)

    if request.method == "POST":
        description = request.POST.get("description", "")
        auto_accept = request.POST.get("auto_accept") == "on"

        outcome = execute_guild_action(
            request,
            action=lambda: guild_service.update_guild_info(
                guild=guild,
                operator=request.user,
                description=description,
                auto_accept=auto_accept,
            ),
            success_message="帮会信息已更新",
        )
        if outcome.succeeded:
            return redirect("guilds:detail", guild_id=guild.id)

    context = {
        "guild": guild,
        "member": member,
        "guild_material_balances": get_guild_material_balances(guild),
    }

    return render(request, "guilds/info.html", context)
