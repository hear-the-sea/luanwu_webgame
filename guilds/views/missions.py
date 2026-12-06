"""帮会任务视图。"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.utils import safe_int, safe_redirect_url, sanitize_error_message
from core.utils.rate_limit import rate_limit_json, rate_limit_redirect
from gameplay.views.runtime_refresh_support import run_refresh_api

from ..decorators import require_guild_member
from ..models import GuildMissionRun
from ..services import guild_dispatch as guild_dispatch_service
from ..services import guild_mission_queries as guild_mission_query_service
from ..services import guild_missions as guild_mission_service
from ..services import guild_troops as guild_troop_service
from .helpers import execute_guild_action

logger = logging.getLogger(__name__)


@login_required
@require_guild_member
def missions(request: Any) -> HttpResponse:
    selected_mission_key = str(request.GET.get("mission", "")).strip()
    context = guild_mission_query_service.get_guild_mission_page_context(
        request.guild_member,
        selected_mission_key=selected_mission_key,
    )
    return render(request, "guilds/missions.html", context)


@login_required
@require_guild_member
@require_POST
@rate_limit_json(
    "guild_mission_runtime_refresh", limit=30, window_seconds=60, error_message="状态刷新过于频繁，请稍后再试"
)
def refresh_mission_runs_api(request: Any) -> JsonResponse:
    member = request.guild_member
    return run_refresh_api(
        operation=lambda: guild_mission_service.refresh_due_guild_mission_runs(member.guild),
        logger_instance=logger,
        log_message="Unexpected guild mission refresh error: guild_id=%s user_id=%s",
        log_args=(
            getattr(member.guild, "id", None),
            getattr(request.user, "id", None),
        ),
    )


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_launch_mission", limit=10, window_seconds=60)
def launch_mission(request: Any) -> HttpResponse:
    member = request.guild_member
    template_key = str(request.POST.get("template_key", "")).strip()
    pool_entry_ids = request.POST.getlist("pool_entry_ids")
    troop_loadout = guild_dispatch_service.parse_troop_loadout_from_post(request.POST)

    execute_guild_action(
        request,
        action=lambda: guild_mission_service.launch_guild_mission(
            guild=member.guild,
            operator=request.user,
            template_key=template_key,
            pool_entry_ids=pool_entry_ids,
            troop_loadout=troop_loadout,
        ),
        success_message="帮会任务已出征",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:missions")


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_retreat_mission", limit=10, window_seconds=60)
def retreat_mission(request: Any) -> HttpResponse:
    member = request.guild_member
    return_url = safe_redirect_url(request, request.POST.get("next"), reverse("guilds:missions"))
    run_id = safe_int(request.POST.get("run_id"), default=None, min_val=1)
    if run_id is None:
        messages.error(request, "参数错误")
        return redirect(return_url)

    run = get_object_or_404(GuildMissionRun, pk=run_id, guild=member.guild)
    execute_guild_action(
        request,
        action=lambda: guild_mission_service.request_retreat(run=run, operator=request.user),
        success_message="帮会任务已撤回",
        error_message_formatter=sanitize_error_message,
    )
    return redirect(return_url)


@login_required
@require_guild_member
@require_POST
@rate_limit_redirect("guild_donate_troops", limit=20, window_seconds=60)
def donate_troops(request: Any) -> HttpResponse:
    member = request.guild_member
    troop_key = str(request.POST.get("troop_key", "")).strip()
    quantity = safe_int(request.POST.get("quantity"), default=0)
    resolved_quantity = int(quantity or 0)

    execute_guild_action(
        request,
        action=lambda: guild_troop_service.donate_troops(
            member=member,
            troop_key=troop_key,
            quantity=resolved_quantity,
        ),
        success_message=lambda gained: f"护院已捐赠到帮会护院池，获得{gained}贡献",
        error_message_formatter=sanitize_error_message,
    )
    return redirect("guilds:detail", guild_id=member.guild_id)
