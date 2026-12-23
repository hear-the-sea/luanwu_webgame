"""每日必做与活跃度奖励页面及领取视图。"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError
from core.utils import sanitize_error_message
from core.utils.rate_limit import rate_limit_redirect
from gameplay.selectors.daily_checklist import build_daily_checklist_context
from gameplay.services.daily_checklist import claim_all_daily_checklist_milestones, claim_daily_checklist_milestone
from gameplay.services.manor.core import get_manor
from gameplay.views.read_helpers import get_prepared_manor_for_read

logger = logging.getLogger(__name__)


class DailyChecklistView(LoginRequiredMixin, TemplateView):
    """每日必做与活跃度宝箱页面（严格只读 GET）。"""

    template_name = "gameplay/daily_checklist.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=None,
            logger=logger,
            source="gameplay.views.daily_checklist",
        )
        context["manor"] = manor
        context.update(build_daily_checklist_context(manor))
        return context


@login_required
@require_POST
@rate_limit_redirect(
    "daily_checklist_claim",
    limit=30,
    window_seconds=60,
    redirect_url="gameplay:daily_checklist",
)
def claim_daily_checklist_milestone_view(request: HttpRequest) -> HttpResponse:
    """领取单个已达成的活跃度奖励档位。"""
    milestone_key = str(request.POST.get("milestone_key") or "").strip()
    if not milestone_key:
        messages.error(request, "请选择要领取的活跃度奖励档位")
        return redirect("gameplay:daily_checklist")

    manor = get_manor(request.user)
    try:
        result = claim_daily_checklist_milestone(manor, milestone_key)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError:
        logger.exception(
            "Unexpected daily checklist milestone claim error: manor_id=%s user_id=%s milestone_key=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            milestone_key,
        )
        messages.error(request, "领取活跃度奖励失败，请稍后再试")
    else:
        messages.success(
            request,
            f"已领取「{result['milestone_label']}」活跃度奖励：{result['reward_summary']}，已存入仓库。",
        )

    return redirect("gameplay:daily_checklist")


@login_required
@require_POST
@rate_limit_redirect(
    "daily_checklist_claim_all",
    limit=15,
    window_seconds=60,
    redirect_url="gameplay:daily_checklist",
)
def claim_all_daily_checklist_milestones_view(request: HttpRequest) -> HttpResponse:
    """一键领取当前全部可领取的活跃度奖励档位。"""
    manor = get_manor(request.user)
    try:
        result = claim_all_daily_checklist_milestones(manor)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError:
        logger.exception(
            "Unexpected daily checklist claim-all error: manor_id=%s user_id=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
        )
        messages.error(request, "一键领取活跃度奖励失败，请稍后再试")
    else:
        messages.success(
            request,
            f"已一键领取 {result['claimed_count']} 档活跃度奖励：{result['reward_summary']}，已存入仓库。",
        )

    return redirect("gameplay:daily_checklist")
