"""
打工系统视图
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError, WorkNotInProgressError
from core.utils import safe_positive_int, safe_redirect_url, sanitize_error_message
from core.utils.rate_limit import rate_limit_json, rate_limit_redirect
from core.utils.time_scale import scale_duration
from core.utils.view_error_mapping import flash_view_error
from gameplay.models import WorkAssignment, WorkTemplate
from gameplay.selectors.work import get_work_page_context
from gameplay.services.manor.core import get_manor, project_manor_activity_for_read
from gameplay.services.work import (
    assign_guest_to_work_with_refresh,
    claim_work_reward,
    claim_work_reward_with_refresh,
    get_work_action_point_cost,
    recall_guest_from_work_with_refresh,
    refresh_work_assignments,
)
from gameplay.templatetags.gameplay_extras import work_duration_hours
from gameplay.views.read_helpers import get_prepared_manor_for_read
from guests.models import Guest

from .runtime_refresh_support import run_refresh_api

logger = logging.getLogger(__name__)


def _refresh_work_runtime(manor: Any) -> int:
    return refresh_work_assignments(manor)


def _handle_unexpected_work_error(
    request: HttpRequest,
    exc: Exception,
    *,
    log_message: str,
    log_args: tuple[object, ...],
) -> None:
    flash_view_error(
        request,
        exc,
        log_message=log_message,
        log_args=log_args,
        logger_instance=logger,
    )


def _handle_known_work_error(request: HttpRequest, exc: GameError) -> None:
    messages.error(request, sanitize_error_message(exc))


def _resolve_work_redirect_url(request: HttpRequest) -> str:
    return safe_redirect_url(
        request,
        (request.POST.get("next") or request.GET.get("next") or "").strip(),
        reverse("gameplay:work"),
    )


class WorkView(LoginRequiredMixin, TemplateView):
    """打工页面"""

    template_name = "gameplay/work.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=project_manor_activity_for_read,
            logger=logger,
            source="work_view",
        )
        page = safe_positive_int(self.request.GET.get("page"), default=1) or 1

        context["manor"] = manor
        context.update(
            get_work_page_context(
                manor,
                current_tier=self.request.GET.get("tier") or "junior",
                page=page,
            )
        )
        return context


@login_required
@require_POST
@rate_limit_json("work_runtime_refresh", limit=30, window_seconds=60, error_message="状态刷新过于频繁，请稍后再试")
def refresh_work_assignments_api(request: HttpRequest) -> JsonResponse:
    manor = get_manor(request.user)
    return run_refresh_api(
        operation=lambda: _refresh_work_runtime(manor),
        logger_instance=logger,
        log_message="Unexpected work refresh error: manor_id=%s user_id=%s",
        log_args=(
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("work_assign", limit=30, window_seconds=60)
def assign_work_view(request: HttpRequest) -> HttpResponse:
    """派遣门客打工"""
    redirect_url = _resolve_work_redirect_url(request)
    manor = get_manor(request.user)
    guest_id = safe_positive_int(request.POST.get("guest_id"), default=None)
    work_key = (request.POST.get("work_key") or "").strip()

    if guest_id is None or not work_key:
        messages.error(request, "请选择门客与打工地点")
        return redirect(redirect_url)

    guest = get_object_or_404(Guest, id=guest_id, manor=manor)
    work_template = get_object_or_404(WorkTemplate, key=work_key)

    try:
        assign_guest_to_work_with_refresh(manor=manor, guest=guest, work_template=work_template)
        actual_duration = scale_duration(work_template.work_duration, minimum=1)
        duration_text = work_duration_hours(actual_duration)
        action_point_cost = get_work_action_point_cost(work_template.tier)
        messages.success(
            request,
            f"{guest.display_name} 已前往 {work_template.name} 打工，消耗行动力 {action_point_cost} 点，"
            f"预计 {duration_text} 后完成",
        )
    except GameError as exc:
        _handle_known_work_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_work_error(
            request,
            exc,
            log_message="Unexpected work assign error: manor_id=%s user_id=%s guest_id=%s work_key=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                guest_id,
                work_key,
            ),
        )

    return redirect(redirect_url)


@login_required
@require_POST
@rate_limit_redirect("work_recall", limit=30, window_seconds=60)
def recall_work_view(request: HttpRequest, pk: int) -> HttpResponse:
    """召回打工中的门客"""
    redirect_url = _resolve_work_redirect_url(request)
    manor = get_manor(request.user)

    assignment = get_object_or_404(
        WorkAssignment.objects.select_related("guest", "work_template"),
        id=pk,
        manor=manor,
    )
    if assignment.status == WorkAssignment.Status.COMPLETED and not assignment.reward_claimed:
        messages.info(request, f"{assignment.guest.display_name} 的打工已完成，请先领取报酬")
        return redirect(redirect_url)
    if assignment.status != WorkAssignment.Status.WORKING:
        raise Http404("打工任务不存在")

    try:
        recall_guest_from_work_with_refresh(manor=manor, assignment=assignment)
        messages.success(
            request, f"{assignment.guest.display_name} 已从 {assignment.work_template.name} 召回（无报酬）"
        )
    except GameError as exc:
        if isinstance(exc, WorkNotInProgressError):
            assignment.refresh_from_db(fields=["status", "reward_claimed"])
            if assignment.status == WorkAssignment.Status.COMPLETED and not assignment.reward_claimed:
                messages.info(request, f"{assignment.guest.display_name} 的打工已完成，请先领取报酬")
            else:
                _handle_known_work_error(request, exc)
        else:
            _handle_known_work_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_work_error(
            request,
            exc,
            log_message="Unexpected work recall error: manor_id=%s user_id=%s assignment_id=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                pk,
            ),
        )

    return redirect(redirect_url)


@login_required
@require_POST
@rate_limit_redirect("work_claim_reward", limit=30, window_seconds=60)
def claim_work_reward_view(request: HttpRequest, pk: int) -> HttpResponse:
    """领取打工报酬"""
    redirect_url = _resolve_work_redirect_url(request)
    manor = get_manor(request.user)

    assignment = get_object_or_404(WorkAssignment, id=pk, manor=manor)

    try:
        reward = claim_work_reward_with_refresh(manor=manor, assignment=assignment)
        chest_name = reward.get("item_name")
        chest_quantity = max(1, int(reward.get("item_quantity") or 1))
        chest_text = f"，获得{chest_name} ×{chest_quantity}" if chest_name else ""
        bonus_notes: list[str] = []
        if reward.get("silver_bonus_applied"):
            bonus_notes.append("招财进宝：银两 +100%")
        if reward.get("extra_chest_triggered"):
            bonus_notes.append("福匣添喜：额外获得 1 个打工宝箱")
        bonus_suffix = f"（{'；'.join(bonus_notes)}）" if bonus_notes else ""
        overflow_silver = int(reward.get("overflow_silver") or 0)
        overflow_suffix = f"（其中 {overflow_silver:,} 银两因银库已满未获得）" if overflow_silver > 0 else ""
        messages.success(
            request,
            f"{assignment.guest.display_name} 完成打工，获得银两 {reward['silver']:,}{chest_text}{bonus_suffix}{overflow_suffix}",
        )
    except GameError as exc:
        _handle_known_work_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_work_error(
            request,
            exc,
            log_message="Unexpected work reward claim error: manor_id=%s user_id=%s assignment_id=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                pk,
            ),
        )

    return redirect(redirect_url)


@login_required
@require_POST
@rate_limit_redirect("work_claim_all", limit=15, window_seconds=60)
def claim_all_work_rewards_view(request: HttpRequest) -> HttpResponse:
    """一键领取全部已完成且未领奖的打工报酬。"""
    redirect_url = _resolve_work_redirect_url(request)
    manor = get_manor(request.user)
    try:
        refresh_work_assignments(manor)
        assignments = list(
            WorkAssignment.objects.select_related("guest", "work_template")
            .filter(
                manor=manor,
                status=WorkAssignment.Status.COMPLETED,
                reward_claimed=False,
            )
            .order_by("id")
        )
        if not assignments:
            messages.info(request, "当前没有可领取的已完成打工")
            return redirect(redirect_url)

        claimed_count = 0
        total_silver = 0
        total_overflow_silver = 0
        chest_totals: dict[str, int] = {}
        error_count = 0
        first_error = ""
        for assignment in assignments:
            try:
                reward = claim_work_reward(assignment)
            except GameError as exc:
                error_count += 1
                if not first_error:
                    first_error = sanitize_error_message(exc)
                continue
            claimed_count += 1
            total_silver += int(reward.get("silver") or 0)
            total_overflow_silver += int(reward.get("overflow_silver") or 0)
            chest_name = str(reward.get("item_name") or "").strip()
            chest_qty = max(1, int(reward.get("item_quantity") or 1))
            if chest_name:
                chest_totals[chest_name] = chest_totals.get(chest_name, 0) + chest_qty

        if claimed_count:
            chest_text = "、".join(f"{name} ×{qty}" for name, qty in chest_totals.items())
            suffix = f"，获得 {chest_text}" if chest_text else ""
            overflow_suffix = (
                f"（其中 {total_overflow_silver:,} 银两因银库已满未获得）" if total_overflow_silver > 0 else ""
            )
            reason_text = f"：{first_error}" if first_error else ""
            error_suffix = f"（另有 {error_count} 项未能领取{reason_text}）" if error_count else ""
            messages.success(
                request,
                f"已一键领取 {claimed_count} 项打工报酬：银两 +{total_silver:,}{suffix}{overflow_suffix}{error_suffix}",
            )
        else:
            messages.info(request, "当前没有可领取的已完成打工")
    except GameError as exc:
        _handle_known_work_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_work_error(
            request,
            exc,
            log_message="Unexpected work claim-all error: manor_id=%s user_id=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
            ),
        )
    return redirect(redirect_url)
