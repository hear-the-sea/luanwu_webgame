from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

import gameplay.services.arena.coop_core as arena_coop_core
import gameplay.services.arena.core as arena_core
import gameplay.services.arena.wheel_core as arena_wheel_core
from core.exceptions import ArenaGuestSelectionError, GameError
from core.utils import resolve_safe_return_url, safe_positive_int, sanitize_error_message
from core.utils.rate_limit import rate_limit_json, rate_limit_redirect
from core.utils.view_error_mapping import flash_view_error
from gameplay.selectors.arena.details import (
    get_arena_coop_event_detail_context,
    get_arena_event_detail_context,
    get_arena_wheel_event_detail_context,
)
from gameplay.selectors.arena.events import get_arena_events_context
from gameplay.selectors.arena.registration import get_arena_exchange_context, get_arena_registration_context
from gameplay.services.arena.ring_availability import arena_ring_enabled
from gameplay.services.manor.core import get_manor, project_manor_activity_for_read
from gameplay.utils.template_loader import get_item_template_names_by_keys
from gameplay.views.read_helpers import get_prepared_manor_for_read

from .runtime_refresh_support import run_refresh_api

logger = logging.getLogger(__name__)

ARENA_TAB_REGISTRATION = "registration"
ARENA_TAB_EVENTS = "events"
ARENA_TAB_EXCHANGE = "exchange"
ARENA_TAB_RING = "ring"
ARENA_TAB_LADDER = "ladder"
ARENA_TAB_TRIAL = "trial"
ARENA_EXCHANGE_REWARD_PAGE_SIZE = 11  # 固定春秋币兑换卡占一格，凑满每页 12 个展示位。


def _get_registration_silver_cost() -> int:
    return arena_core.ARENA_REGISTRATION_SILVER_COST


def _handle_known_arena_error(request: HttpRequest, exc: GameError) -> None:
    messages.error(request, sanitize_error_message(exc))


def _handle_unexpected_arena_error(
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


def _parse_guest_ids(raw_values: list[str]) -> list[int]:
    parsed: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        guest_id = safe_positive_int(raw, default=None)
        if guest_id is None:
            raise ArenaGuestSelectionError("门客选择有误")
        if guest_id in seen:
            continue
        seen.add(guest_id)
        parsed.append(guest_id)
    return parsed


def _resolve_safe_next_url(request: HttpRequest, *, default_view_name: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return reverse(default_view_name)


def _can_view_arena_ring(user: object) -> bool:
    return arena_ring_enabled() or bool(getattr(user, "is_staff", False))


class BaseArenaView(LoginRequiredMixin, TemplateView):
    active_tab = ARENA_TAB_REGISTRATION
    template_name = "gameplay/arena/registration.html"
    show_arena_hero_card = True

    def _build_page_context(self, manor):
        raise NotImplementedError

    def _build_tabs(self):
        tabs = [
            {
                "key": ARENA_TAB_REGISTRATION,
                "label": "赛事报名",
                "url": reverse("gameplay:arena"),
                "active": self.active_tab == ARENA_TAB_REGISTRATION,
            },
        ]
        if _can_view_arena_ring(self.request.user):
            tabs.append(
                {
                    "key": ARENA_TAB_RING,
                    "label": "演武台",
                    "url": reverse("gameplay:arena_rings"),
                    "active": self.active_tab == ARENA_TAB_RING,
                }
            )
        tabs.extend(
            [
                {
                    "key": ARENA_TAB_LADDER,
                    "label": "群雄逐鹿",
                    "url": reverse("gameplay:arena_ladder"),
                    "active": self.active_tab == ARENA_TAB_LADDER,
                },
                {
                    "key": ARENA_TAB_TRIAL,
                    "label": "演武秘境",
                    "url": reverse("gameplay:arena_trial"),
                    "active": self.active_tab == ARENA_TAB_TRIAL,
                },
                {
                    "key": ARENA_TAB_EVENTS,
                    "label": "赛事查看",
                    "url": reverse("gameplay:arena_events"),
                    "active": self.active_tab == ARENA_TAB_EVENTS,
                },
                {
                    "key": ARENA_TAB_EXCHANGE,
                    "label": "奖励兑换",
                    "url": reverse("gameplay:arena_exchange_page"),
                    "active": self.active_tab == ARENA_TAB_EXCHANGE,
                },
            ]
        )
        return tabs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=project_manor_activity_for_read,
            logger=logger,
            source=f"{self.__class__.__name__.lower()}_view",
        )
        context.update(self._build_page_context(manor))
        context["arena_tabs"] = self._build_tabs()
        context["arena_active_tab"] = self.active_tab
        context["show_arena_hero_card"] = self.show_arena_hero_card
        return context


class ArenaView(BaseArenaView):
    active_tab = ARENA_TAB_REGISTRATION
    template_name = "gameplay/arena/registration.html"

    def _build_page_context(self, manor):
        return get_arena_registration_context(manor)


class ArenaEventsView(BaseArenaView):
    active_tab = ARENA_TAB_EVENTS
    template_name = "gameplay/arena/events.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        context = get_arena_events_context(manor)
        if arena_ring_enabled():
            from gameplay.selectors.arena.rings import get_ring_event_rows

            context.update(get_ring_event_rows(manor, self.request.GET))
        else:
            context["ring_history_groups"] = []
        completed_rows = context["completed_event_card_rows"]
        completed_rows.sort(key=lambda row: row["meta_datetime"], reverse=True)
        event_page = Paginator(completed_rows, 30).get_page(self.request.GET.get("page", 1))
        context["completed_event_card_rows"] = event_page
        context["event_page"] = event_page
        return context


class ArenaExchangePageView(BaseArenaView):
    active_tab = ARENA_TAB_EXCHANGE
    template_name = "gameplay/arena/exchange.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        context = get_arena_exchange_context(manor)
        reward_page = Paginator(context["reward_rows"], ARENA_EXCHANGE_REWARD_PAGE_SIZE).get_page(
            self.request.GET.get("page", 1)
        )
        context["reward_rows"] = reward_page
        context["reward_page"] = reward_page
        return context


class ArenaEventDetailView(BaseArenaView):
    active_tab = ARENA_TAB_EVENTS
    template_name = "gameplay/arena/event_detail.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        tournament_id = safe_positive_int(self.kwargs.get("tournament_id"), default=None)
        if tournament_id is None:
            raise Http404("赛事不存在")
        selected_round = safe_positive_int(self.request.GET.get("round"), default=None)
        context = get_arena_event_detail_context(manor, tournament_id=tournament_id, selected_round=selected_round)
        if context is None:
            raise Http404("赛事不存在或已不可查看")
        context["return_url"] = resolve_safe_return_url(
            self.request,
            fallback_url=reverse("gameplay:arena_events"),
            excluded_prefixes=("/battle/report/",),
        )
        return context


class ArenaCoopEventDetailView(BaseArenaView):
    active_tab = ARENA_TAB_EVENTS
    template_name = "gameplay/arena/coop_detail.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        event_id = safe_positive_int(self.kwargs.get("event_id"), default=None)
        if event_id is None:
            raise Http404("共斗场次不存在")
        context = get_arena_coop_event_detail_context(manor, event_id=event_id)
        if context is None:
            raise Http404("共斗场次不存在或已不可查看")
        context["return_url"] = resolve_safe_return_url(
            self.request,
            fallback_url=reverse("gameplay:arena_events"),
            excluded_prefixes=("/battle/report/",),
        )
        return context


class ArenaWheelEventDetailView(BaseArenaView):
    active_tab = ARENA_TAB_EVENTS
    template_name = "gameplay/arena/wheel_detail.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        event_id = safe_positive_int(self.kwargs.get("event_id"), default=None)
        if event_id is None:
            raise Http404("车轮战场次不存在")
        context = get_arena_wheel_event_detail_context(manor, event_id=event_id)
        if context is None:
            raise Http404("车轮战场次不存在或已不可查看")
        context["return_url"] = resolve_safe_return_url(
            self.request,
            fallback_url=reverse("gameplay:arena_events"),
            excluded_prefixes=("/battle/report/",),
        )
        return context


@login_required
@require_POST
@rate_limit_redirect("arena_register", limit=20, window_seconds=60)
def arena_register_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        guest_ids = _parse_guest_ids(request.POST.getlist("guest_ids"))
        result = arena_core.register_arena_entry(manor, guest_ids)
        if result.auto_started:
            messages.success(
                request,
                f"报名成功！消耗银两 {_get_registration_silver_cost():,}。本场已满 {result.entry_count} 人，天下布武已自动开赛。",
            )
        else:
            messages.success(
                request,
                f"报名成功！消耗银两 {_get_registration_silver_cost():,}。当前已报名 {result.entry_count}/{result.tournament.player_limit} 人。",
            )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena register failed: user_id=%s manor_id=%s",
            log_args=(
                getattr(request.user, "id", None),
                getattr(manor, "id", None),
            ),
        )

    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_cancel", limit=20, window_seconds=60)
def arena_cancel_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        arena_core.cancel_arena_entry(manor)
        messages.success(
            request,
            f"已撤销本次天下布武报名，可重新报名（报名费 {_get_registration_silver_cost():,} 银两不返还）。",
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena cancel failed: user_id=%s manor_id=%s",
            log_args=(
                getattr(request.user, "id", None),
                getattr(manor, "id", None),
            ),
        )

    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_coop_register", limit=20, window_seconds=60)
def arena_coop_register_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        guest_ids = _parse_guest_ids(request.POST.getlist("guest_ids"))
        result = arena_coop_core.register_arena_coop_entry(manor, guest_ids)
        if result.moved_to_preparing:
            messages.success(request, "报名成功！围攻光明顶人数已满，已进入开战准备期。")
        else:
            messages.success(
                request, f"报名成功！当前围攻光明顶人数 {result.entry_count}/{result.event.player_limit}。"
            )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena coop register failed: user_id=%s manor_id=%s",
            log_args=(getattr(request.user, "id", None), getattr(manor, "id", None)),
        )
    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_coop_cancel", limit=20, window_seconds=60)
def arena_coop_cancel_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        arena_coop_core.cancel_arena_coop_entry(manor)
        messages.success(request, "已撤销本次围攻光明顶报名，可重新报名。")
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena coop cancel failed: user_id=%s manor_id=%s",
            log_args=(getattr(request.user, "id", None), getattr(manor, "id", None)),
        )
    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_wheel_register", limit=20, window_seconds=60)
def arena_wheel_register_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        guest_ids = _parse_guest_ids(request.POST.getlist("guest_ids"))
        result = arena_wheel_core.register_arena_wheel_entry(manor, guest_ids)
        if result.moved_to_preparing:
            prepare_minutes = max(1, arena_wheel_core.ARENA_WHEEL_PREPARE_DURATION_SECONDS // 60)
            messages.success(
                request,
                f"报名成功！金羽擂台已满 {arena_wheel_core.ARENA_WHEEL_PLAYER_LIMIT} 人，进入 {prepare_minutes} 分钟准备期。",
            )
        else:
            messages.success(request, f"报名成功！当前金羽擂台人数 {result.entry_count}/{result.event.player_limit}。")
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena wheel register failed: user_id=%s manor_id=%s",
            log_args=(getattr(request.user, "id", None), getattr(manor, "id", None)),
        )
    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_wheel_cancel", limit=20, window_seconds=60)
def arena_wheel_cancel_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    try:
        arena_wheel_core.cancel_arena_wheel_entry(manor)
        messages.success(request, "已撤销本次金羽擂台报名，可重新报名（报名费不返还）。")
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena wheel cancel failed: user_id=%s manor_id=%s",
            log_args=(getattr(request.user, "id", None), getattr(manor, "id", None)),
        )
    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_exchange", limit=30, window_seconds=60)
def arena_exchange_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena")
    reward_key = (request.POST.get("reward_key") or "").strip()
    quantity = safe_positive_int(request.POST.get("quantity"), default=None)

    if not reward_key:
        messages.error(request, "请选择要兑换的奖励")
        return redirect(redirect_target)
    if quantity is None:
        messages.error(request, "兑换数量无效")
        return redirect(redirect_target)

    try:
        result = arena_core.exchange_arena_reward(manor, reward_key, quantity=quantity)
        random_draw_summary = ""
        if result.random_granted_items:
            item_names = get_item_template_names_by_keys(result.random_granted_items.keys())
            parts: list[str] = []
            for item_key in sorted(result.random_granted_items.keys()):
                item_name = item_names.get(item_key, "未知物品")
                item_amount = result.random_granted_items[item_key]
                parts.append(f"{item_name}×{item_amount}")
            random_draw_summary = f" 本次抽到：{'、'.join(parts)}。"
        messages.success(
            request,
            f"兑换成功：{result.reward.name} ×{result.quantity}，消耗 {result.total_cost} 枚角斗币。{random_draw_summary}",
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena exchange failed: user_id=%s manor_id=%s reward=%s quantity=%s",
            log_args=(
                getattr(request.user, "id", None),
                getattr(manor, "id", None),
                reward_key,
                quantity,
            ),
        )

    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_redirect("arena_currency_exchange", limit=30, window_seconds=60)
def arena_currency_exchange_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_target = _resolve_safe_next_url(request, default_view_name="gameplay:arena_exchange_page")
    quantity = safe_positive_int(request.POST.get("quantity"), default=None)
    if quantity is None:
        messages.error(request, "兑换数量无效")
        return redirect(redirect_target)

    try:
        result = arena_core.exchange_arena_coins_for_chunqiu_coins(manor, quantity=quantity)
        messages.success(
            request,
            f"兑换成功：消耗角斗币 {result.arena_coins_spent} 枚，获得春秋币 {result.quantity} 枚。",
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DatabaseError as exc:
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="arena currency exchange failed: user_id=%s manor_id=%s quantity=%s",
            log_args=(
                getattr(request.user, "id", None),
                getattr(manor, "id", None),
                quantity,
            ),
        )

    return redirect(redirect_target)


@login_required
@require_POST
@rate_limit_json("arena_runtime_refresh", limit=30, window_seconds=60, error_message="状态刷新过于频繁，请稍后再试")
def refresh_arena_activity_api(request: HttpRequest) -> JsonResponse:
    manor = get_manor(request.user)

    def refresh_all_arena_activity():
        result = arena_core.refresh_arena_activity(manor)
        if arena_ring_enabled():
            from gameplay.services.arena.ring import refresh_due_rings

            refresh_due_rings()
        return result

    return run_refresh_api(
        operation=refresh_all_arena_activity,
        logger_instance=logger,
        log_message="Unexpected arena refresh error: manor_id=%s user_id=%s",
        log_args=(
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
        ),
    )
