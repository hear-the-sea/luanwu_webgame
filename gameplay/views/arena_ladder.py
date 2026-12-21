"""群雄逐鹿（排位竞技场）页面与交互视图。"""

from __future__ import annotations

import logging
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from core.exceptions import GameError
from core.utils import safe_positive_int
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.rate_limit import rate_limit_redirect
from gameplay.models import ArenaLadderLineupSlot, ArenaLadderParticipant
from gameplay.selectors.arena.ladder import build_ladder_page_context
from gameplay.services.arena.ladder_core import (
    buy_extra_ladder_challenge,
    challenge_ladder_opponent,
    ensure_participant_and_candidates,
    get_active_ladder_season,
    refresh_ladder_candidates,
    refresh_ladder_lineup_snapshots,
    save_ladder_lineup,
)
from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
from gameplay.services.manor.core import get_manor
from gameplay.views.arena import (
    ARENA_TAB_LADDER,
    BaseArenaView,
    _handle_known_arena_error,
    _handle_unexpected_arena_error,
    _parse_guest_ids,
)

logger = logging.getLogger(__name__)


def _parse_action_token(raw: str | None) -> UUID | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return UUID(text)
    except (ValueError, AttributeError):
        return None


class ArenaLadderView(BaseArenaView):
    active_tab = ARENA_TAB_LADDER
    template_name = "gameplay/arena/ladder.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        rules = load_arena_ladder_rules()
        min_prestige = int(rules["entry"]["min_prestige"])
        is_prefetch = bool(getattr(self, "request", None) and self.request.headers.get("X-Nav-Prefetch") == "1")
        if not is_prefetch and int(getattr(manor, "prestige", 0) or 0) >= min_prestige:
            season = get_active_ladder_season()
            existing = (
                ArenaLadderParticipant.objects.filter(season=season, manor=manor)
                .values("id", "candidate_manor_ids")
                .first()
                if season is not None
                else None
            )
            needs_enroll_or_draw = existing is None
            if existing is not None and not existing["candidate_manor_ids"] and season is not None:
                # 仅在赛季中确实存在其他对手时才触发补抽，避免单人赛季每次 GET 重复加行锁写库
                needs_enroll_or_draw = (
                    ArenaLadderParticipant.objects.filter(season=season).exclude(manor=manor).exists()
                )
            if needs_enroll_or_draw:
                try:
                    ensure_participant_and_candidates(manor)
                except GameError:
                    logger.debug("auto-enroll arena ladder skipped for manor_id=%s", manor.pk, exc_info=True)
        return build_ladder_page_context(manor)


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_lineup", limit=30, window_seconds=60)
def arena_ladder_save_lineup_view(request):
    side = (request.POST.get("side") or ArenaLadderLineupSlot.Side.ATTACK).strip()
    try:
        manor = get_manor(request.user)
        team1_ids = _parse_guest_ids(request.POST.getlist("team1_guest_ids"))
        team2_ids = _parse_guest_ids(request.POST.getlist("team2_guest_ids"))
        result = save_ladder_lineup(
            manor,
            side=side,
            team1_guest_ids=team1_ids,
            team2_guest_ids=team2_ids,
            auto_init_empty_defense=True,
        )
        auto_initialized_defense = bool(result.get("auto_initialized_defense"))
        ensure_participant_and_candidates(
            manor,
            redraw_if_unplayed=bool(result.get("first_attack_setup")),
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder save lineup error: user_id=%s side=%s",
            log_args=(getattr(request.user, "id", None), side),
        )
    else:
        side_label = "进攻" if side == ArenaLadderLineupSlot.Side.ATTACK else "防守"
        if auto_initialized_defense:
            messages.success(
                request,
                (
                    f"已保存进攻双队快照（一队 {result['team1_count']} 人、二队 {result['team2_count']} 人），"
                    "并已自动同步为初始防守阵容，可在「防守阵容」中随时单独调整。"
                ),
            )
        else:
            messages.success(
                request,
                f"已保存{side_label}双队快照：一队 {result['team1_count']} 人、二队 {result['team2_count']} 人。",
            )
    return redirect("gameplay:arena_ladder")


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_sync", limit=30, window_seconds=60)
def arena_ladder_sync_lineup_view(request):
    side = (request.POST.get("side") or ArenaLadderLineupSlot.Side.ATTACK).strip()
    try:
        result = refresh_ladder_lineup_snapshots(get_manor(request.user), side=side)
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder sync lineup error: user_id=%s side=%s",
            log_args=(getattr(request.user, "id", None), side),
        )
    else:
        side_label = "进攻" if side == ArenaLadderLineupSlot.Side.ATTACK else "防守"
        messages.success(
            request,
            f"已按最新门客属性同步{side_label}阵容快照（一队 {result['team1_count']} 人、二队 {result['team2_count']} 人）。",
        )
    return redirect("gameplay:arena_ladder")


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_refresh", limit=30, window_seconds=60)
def arena_ladder_refresh_view(request):
    try:
        manor = get_manor(request.user)
        ensure_participant_and_candidates(manor)
        res = refresh_ladder_candidates(manor)
        cost_note = f"（消耗 {res['silver_cost']:,} 银两）" if res["silver_cost"] > 0 else "（免费刷新）"
        refreshed_cnt = len(res["candidate_manor_ids"])
        messages.success(request, f"已为你刷新 {refreshed_cnt} 名新的排位候选对手{cost_note}。")
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder refresh error: user_id=%s",
            log_args=(getattr(request.user, "id", None),),
        )
    return redirect("gameplay:arena_ladder")


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_buy", limit=20, window_seconds=60)
def arena_ladder_buy_chance_view(request):
    try:
        res = buy_extra_ladder_challenge(get_manor(request.user))
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder buy chance error: user_id=%s",
            log_args=(getattr(request.user, "id", None),),
        )
    else:
        messages.success(
            request,
            f"消耗 {res['cost_coins']} 枚角斗币补买 1 次排位挑战机会，今日剩余挑战 {res['remaining_challenges']} 次。",
        )
    return redirect("gameplay:arena_ladder")


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_challenge", limit=20, window_seconds=60)
def arena_ladder_challenge_view(request):
    target_manor_id = safe_positive_int(request.POST.get("target_manor_id"), default=None)
    revenge_match_id = safe_positive_int(request.POST.get("revenge_match_id"), default=None)
    action_token = _parse_action_token(request.POST.get("action_token"))

    try:
        res = challenge_ladder_opponent(
            get_manor(request.user),
            target_manor_id=target_manor_id,
            revenge_match_id=revenge_match_id,
            action_token=action_token,
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder challenge error: user_id=%s target=%s revenge=%s",
            log_args=(getattr(request.user, "id", None), target_manor_id, revenge_match_id),
        )
    else:
        delta = int(res["attacker_score_delta"])
        sign = "+" if delta >= 0 else ""
        prefix = "复仇" if res["is_revenge"] else "排位挑战"
        note = f"（{res['summary_note']}）" if res.get("summary_note") else ""
        defender_delta = int(res["defender_score_delta"])
        defender_sign = "+" if defender_delta >= 0 else ""
        if res["attacker_won"]:
            messages.success(
                request,
                f"{prefix}胜利{note}！积分 {sign}{delta}（当前 {res['attacker_score_after']}），对手积分变动 {defender_sign}{defender_delta}。",
            )
        else:
            messages.warning(
                request,
                f"{prefix}惜败{note}，积分 {sign}{delta}（当前 {res['attacker_score_after']}），可在下方战报复盘调整双队阵型。",
            )
    return redirect("gameplay:arena_ladder")
