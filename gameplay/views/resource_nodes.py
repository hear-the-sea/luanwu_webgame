"""大地图野外资源点页面与 JSON 接口视图（严格遵循四层写模型，读路径零副作用）。"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError
from core.utils import json_error, json_success, safe_int
from core.utils.rate_limit import rate_limit_json
from gameplay.constants import UIConstants
from gameplay.models import MapResourceNode
from gameplay.services.manor.core import get_manor
from gameplay.services.resource_nodes import (
    deploy_to_resource_node,
    get_manor_resource_node_summary,
    get_resource_node_deploy_context,
    list_resource_nodes,
    recall_resource_node_occupation,
    refresh_resource_node_activities,
    retreat_resource_node_march,
)
from gameplay.services.resource_nodes.config import VALID_TIERS
from gameplay.views.map import _request_json_object_or_error, _run_locked_map_json_action
from gameplay.views.read_helpers import get_prepared_manor_for_read

RESOURCE_NODES_REGION_KEY = "resource_nodes"
RESOURCE_NODES_REGION_LABEL = "野外资源点"
logger = logging.getLogger(__name__)


class ResourceNodeDeployView(LoginRequiredMixin, TemplateView):
    """野外资源点出征配置页面与独立弹窗片段视图（选门客 + 配护院 + 实时预览采集倍率）。"""

    template_name = "gameplay/resource_node_deploy.html"
    modal_template_name = "gameplay/partials/_resource_node_deploy_content.html"

    def _is_modal_request(self, request: HttpRequest) -> bool:
        return request.GET.get("modal") in {"1", "true"}

    def get_template_names(self) -> list[str]:
        if self._is_modal_request(self.request):
            return [self.modal_template_name]
        return [self.template_name]

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        context = self.get_context_data(**kwargs)
        is_modal = self._is_modal_request(request)
        context["is_modal"] = is_modal
        if not context.get("can_deploy", False):
            reason = context.get("deploy_reason") or "当前无法出征该资源点"
            prefix = "无法增援" if context.get("is_reinforcement") else "无法出征"
            if is_modal:
                return json_error(f"{prefix}：{reason}", status=400)
            messages.error(request, f"{prefix}：{reason}")
            return redirect(f"{reverse('gameplay:map')}?region={RESOURCE_NODES_REGION_KEY}")
        return self.render_to_response(context)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=None,
            logger=logger,
            source="gameplay.views.resource_nodes",
        )
        node_id = self.kwargs.get("node_id")
        node = get_object_or_404(
            MapResourceNode.objects.select_related(
                "current_occupation",
                "current_occupation__manor",
                "current_occupation__manor__user",
                "current_occupation__manor__user__guild_membership",
                "current_occupation__manor__user__guild_membership__guild",
            ),
            pk=node_id,
        )
        context.update(get_resource_node_deploy_context(manor, node))
        return context


@login_required
def resource_nodes_list_api(request: HttpRequest) -> JsonResponse:
    """获取大地图野外资源点分页列表与个人当前状态摘要（纯只读）。"""
    manor = get_manor(request.user)
    raw_tier = request.GET.get("tier", "").strip()
    tier = safe_int(raw_tier, None, min_val=min(VALID_TIERS), max_val=max(VALID_TIERS)) if raw_tier else None
    status_filter = request.GET.get("status", "all").strip()
    if status_filter not in {"all", "open", "occupied", "hermit"}:
        status_filter = "all"
    page = safe_int(request.GET.get("page", "1"), 1, min_val=1) or 1
    page_size = UIConstants.MAP_SEARCH_PAGE_SIZE

    payload = list_resource_nodes(
        manor,
        tier=tier,
        status_filter=status_filter,
        page=page,
        page_size=page_size,
    )
    return json_success(**payload)


@login_required
@require_POST
@rate_limit_json("resource_node_deploy", limit=20, window_seconds=60, error_message="出征过于频繁，请稍后再试")
def deploy_resource_node_api(request: HttpRequest) -> JsonResponse:
    """向野外资源点派兵出征（占领或抢夺）。"""
    manor = get_manor(request.user)
    data, error = _request_json_object_or_error(request)
    if error is not None:
        return error
    if data is None:
        return json_error("无效的请求数据")

    node_id = safe_int(data.get("node_id"), None, min_val=1)
    if node_id is None:
        return json_error("目标资源点参数无效")

    guest_ids = data.get("guest_ids", [])
    troop_loadout = data.get("troop_loadout", {})
    if not guest_ids:
        return json_error("请选择至少一名出征门客")

    return _run_locked_map_json_action(
        request,
        manor=manor,
        action_name="resource_node_deploy",
        scope="self",
        operation=lambda: deploy_to_resource_node(manor, node_id, guest_ids, troop_loadout),
        success_response=lambda occ: json_success(
            message=(
                f"已派兵增援 {occ.node.tier}级「{occ.node.name}」"
                if occ.is_reinforcement
                else f"已派兵前往 {occ.node.tier}级「{occ.node.name}」"
            ),
            occupation_id=occ.pk,
            is_reinforcement=bool(occ.is_reinforcement),
            travel_time=occ.travel_time,
            multiplier_percent=round(int(occ.effective_multiplier_bp) / 100.0, 1),
        ),
        log_message="Unexpected resource node deploy error: manor_id=%s user_id=%s node_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), node_id),
        known_exceptions=(GameError,),
    )


@login_required
@require_POST
@rate_limit_json("resource_node_retreat", limit=60, window_seconds=60, error_message="撤退操作过于频繁，请稍后再试")
def retreat_resource_node_api(request: HttpRequest, occupation_id: int) -> JsonResponse:
    """资源点行军途中撤退。"""
    manor = get_manor(request.user)
    return _run_locked_map_json_action(
        request,
        manor=manor,
        action_name="resource_node_retreat",
        scope=str(occupation_id),
        operation=lambda: retreat_resource_node_march(manor, occupation_id),
        success_response=lambda occ: json_success(
            message="部队已开始撤退返程",
            occupation_id=occ.pk,
            return_at=occ.return_at.isoformat() if occ.return_at else None,
        ),
        log_message="Unexpected resource node retreat error: manor_id=%s user_id=%s occ_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), occupation_id),
        known_exceptions=(GameError,),
    )


@login_required
@require_POST
@rate_limit_json("resource_node_recall", limit=60, window_seconds=60, error_message="召回操作过于频繁，请稍后再试")
def recall_resource_node_api(request: HttpRequest, occupation_id: int) -> JsonResponse:
    """占领期间主动召回（有敌军来袭时需传 confirm_flee=true 确认弃点遗落70%）。"""
    manor = get_manor(request.user)
    confirm_flee = False
    if request.body:
        data, error = _request_json_object_or_error(request)
        if error is not None:
            return error
        if data is not None:
            confirm_flee = data.get("confirm_flee") is True

    return _run_locked_map_json_action(
        request,
        manor=manor,
        action_name="resource_node_recall",
        scope=str(occupation_id),
        operation=lambda: recall_resource_node_occupation(manor, occupation_id, confirm_flee=confirm_flee),
        success_response=lambda occ: json_success(
            message=(
                "已弃点撤军返程（遗落70%未归队收益）"
                if occ.end_reason == occ.EndReason.FLED_UNDER_ATTACK
                else (
                    "该资源点已采空，部队正携 100% 满额收益踏上归程"
                    if occ.end_reason == occ.EndReason.NODE_DEPLETED
                    else "驻守部队已提前召回，将带回 80% 已采收益（损耗 20%）"
                )
            ),
            occupation_id=occ.pk,
            end_reason=occ.end_reason,
            return_at=occ.return_at.isoformat() if occ.return_at else None,
        ),
        log_message="Unexpected resource node recall error: manor_id=%s user_id=%s occ_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), occupation_id),
        known_exceptions=(GameError,),
    )


@login_required
@require_POST
@rate_limit_json("resource_node_refresh", limit=30, window_seconds=60, error_message="状态刷新过于频繁，请稍后再试")
def refresh_resource_node_activity_api(request: HttpRequest) -> JsonResponse:
    """显式触发当前玩家已到期的资源点活动补偿结算。"""
    manor = get_manor(request.user)
    return _run_locked_map_json_action(
        request,
        manor=manor,
        action_name="resource_node_refresh",
        scope="self",
        operation=lambda: refresh_resource_node_activities(manor),
        success_response=lambda refreshed: json_success(
            refreshed=int(refreshed or 0),
            summary=get_manor_resource_node_summary(manor),
        ),
        log_message="Unexpected resource node refresh error: manor_id=%s user_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None)),
    )
