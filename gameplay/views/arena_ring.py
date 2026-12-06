from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.exceptions import GameError
from core.utils.http import resolve_safe_return_url
from core.utils.rate_limit import rate_limit_redirect
from gameplay.selectors.arena.rings import (
    get_arena_rings_context,
    get_ring_event_detail_context,
    get_ring_inspection_context,
)
from gameplay.services.arena.ring_availability import arena_ring_enabled
from gameplay.services.manor.core import get_manor

from .arena import (
    ARENA_TAB_EVENTS,
    ARENA_TAB_RING,
    BaseArenaView,
    _handle_known_arena_error,
    _handle_unexpected_arena_error,
    _parse_guest_ids,
)

logger = logging.getLogger(__name__)
ARENA_RING_CLOSED_MESSAGE = "演武台暂时关闭，敬请期待"


def _arena_ring_closed_for(request: HttpRequest) -> bool:
    """关闭时普通玩家不可访问演武台页面；管理员保留只读查看以便检查数据。"""
    return not arena_ring_enabled() and not request.user.is_staff


class _BaseArenaRingView(BaseArenaView):
    def dispatch(self, request: HttpRequest, *args, **kwargs):
        if request.user.is_authenticated and _arena_ring_closed_for(request):
            messages.info(request, ARENA_RING_CLOSED_MESSAGE)
            return redirect("gameplay:arena")
        return super().dispatch(request, *args, **kwargs)


class ArenaRingsView(_BaseArenaRingView):
    active_tab = ARENA_TAB_RING
    template_name = "gameplay/arena/rings.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        return get_arena_rings_context(manor)


class ArenaRingEventDetailView(_BaseArenaRingView):
    active_tab = ARENA_TAB_EVENTS
    template_name = "gameplay/arena/ring_detail.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        context = get_ring_event_detail_context(
            manor, tenure_id=self.kwargs["tenure_id"], page=self.request.GET.get("page", 1)
        )
        if context is None:
            raise Http404("擂台赛事不存在或已超过 24 小时查看期限")
        context["return_url"] = resolve_safe_return_url(
            self.request,
            fallback_url=reverse("gameplay:arena_events"),
            excluded_prefixes=("/battle/report/",),
        )
        return context


class ArenaRingInspectionView(_BaseArenaRingView):
    active_tab = ARENA_TAB_RING
    template_name = "gameplay/arena/ring_inspection.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        context = get_ring_inspection_context(manor, inspection_id=self.kwargs["inspection_id"])
        if context is None:
            raise Http404("阵容查看记录不存在或已过期")
        return context


@login_required
@require_POST
@rate_limit_redirect("arena_ring_action", limit=20, window_seconds=60)
def arena_ring_action_view(request: HttpRequest, ring_key: str) -> HttpResponse:
    # 关闭期间管理员也仅保留只读访问，禁止通过操作接口产生登台、挑战或侦察写入。
    if not arena_ring_enabled():
        messages.info(request, ARENA_RING_CLOSED_MESSAGE)
        return redirect("gameplay:arena")

    from gameplay.services.arena import ring as ring_core

    manor = get_manor(request.user)
    kind = request.POST.get("action", "")
    try:
        try:
            version = int(request.POST.get("expected_version", ""))
            tenure_id = int(request.POST.get("expected_tenure_id", "0"))
            if version < 0 or tenure_id < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise GameError("擂台状态无效，请刷新后重试") from None
        operations = {
            "occupy": ring_core.occupy_ring,
            "challenge": ring_core.challenge_ring,
            "update": ring_core.update_ring_lineup,
            "leave": ring_core.leave_ring,
            "inspect": ring_core.inspect_ring,
        }
        operation = operations.get(kind)
        if operation is None:
            raise GameError("擂台操作无效")
        kwargs = {
            "manor": manor,
            "ring_key": ring_key,
            "action_token": request.POST.get("action_token", ""),
            "expected_version": version,
        }
        if kind != "occupy":
            kwargs["expected_tenure_id"] = tenure_id
        if kind in {"occupy", "challenge", "update"}:
            kwargs["guest_ids"] = _parse_guest_ids(request.POST.getlist("guest_ids"))
            kwargs["troop_loadout"] = {
                key.removeprefix("troop_"): request.POST[key] for key in request.POST if key.startswith("troop_")
            }
        result = operation(**kwargs)
        if kind == "inspect":
            if result.get("inspection_id"):
                return redirect("gameplay:arena_ring_inspection", inspection_id=result["inspection_id"])
            return redirect("gameplay:arena_rings")
        labels = {
            "occupy": "已登台，等待其他玩家挑战。",
            "challenge": "对战已结束，战报已记录，可在赛事查看中回看。",
            "update": "守擂阵容已更新，下场对战使用新阵容。",
            "leave": "已下台。",
        }
        messages.success(request, labels[kind])
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena ring action failed: manor_id=%s ring=%s kind=%s",
            log_args=(manor.id, ring_key, kind),
        )
    return redirect("gameplay:arena_rings")
