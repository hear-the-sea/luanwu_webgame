"""逍遥山庄门客页面与操作。"""

from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError
from core.utils import safe_redirect_url, sanitize_error_message
from core.utils.rate_limit import rate_limit_redirect
from gameplay.services.manor.core import get_manor
from gameplay.services.xiaoyao_upgrade import get_xiaoyao_card_upgrade_state, upgrade_xiaoyao_with_cards
from gameplay.views.read_helpers import get_prepared_manor_for_read
from guests.models import GuestStatus
from guests.services.vacation import move_guest_to_xiaoyao, return_guest_from_xiaoyao

logger = logging.getLogger(__name__)


class XiaoyaoShanzhuangView(LoginRequiredMixin, TemplateView):
    template_name = "gameplay/xiaoyao_shanzhuang.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=None,
            logger=logger,
            source="gameplay.views.xiaoyao",
        )
        guests = list(
            manor.guests.filter(status=GuestStatus.VACATION).select_related("template").order_by("-level", "id")
        )
        context.update(
            manor=manor,
            guests=guests,
            capacity=manor.xiaoyao_capacity,
            active_guest_count=manor.active_guest_count,
            xiaoyao_upgrade=get_xiaoyao_card_upgrade_state(manor),
        )
        return context


@login_required
@require_POST
@rate_limit_redirect("xiaoyao_card_upgrade", limit=20, window_seconds=60)
def upgrade_xiaoyao_shanzhuang_view(request: HttpRequest) -> HttpResponse:
    """使用逍遥卡立即提升已满 10 级的逍遥山庄 1 级。"""
    redirect_url = safe_redirect_url(
        request,
        (request.POST.get("next") or "").strip(),
        reverse("gameplay:xiaoyao_shanzhuang"),
    )
    try:
        result = upgrade_xiaoyao_with_cards(get_manor(request.user))
        messages.success(request, result["message"])
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        logger.exception("Upgrade xiaoyao with cards failed: user_id=%s", request.user.pk)
        messages.error(request, sanitize_error_message(exc))
    return redirect(redirect_url)


@login_required
@require_POST
@rate_limit_redirect("xiaoyao_move_in", limit=20, window_seconds=60)
def move_guest_to_xiaoyao_view(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        name = move_guest_to_xiaoyao(get_manor(request.user), pk)
        messages.success(request, f"{name} 已入住逍遥山庄")
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        logger.exception("Move guest to xiaoyao failed: user_id=%s guest_id=%s", request.user.pk, pk)
        messages.error(request, sanitize_error_message(exc))
    return redirect("guests:detail", pk=pk)


@login_required
@require_POST
@rate_limit_redirect("xiaoyao_return", limit=20, window_seconds=60)
def return_guest_from_xiaoyao_view(request: HttpRequest, pk: int) -> HttpResponse:
    try:
        name = return_guest_from_xiaoyao(get_manor(request.user), pk)
        messages.success(request, f"{name} 已返回庄园")
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        logger.exception("Return guest from xiaoyao failed: user_id=%s guest_id=%s", request.user.pk, pk)
        messages.error(request, sanitize_error_message(exc))
    return redirect("gameplay:xiaoyao_shanzhuang")
