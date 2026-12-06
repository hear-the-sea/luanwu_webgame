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
from core.utils.rate_limit import rate_limit_redirect
from gameplay.models import ArenaLadderLineupSlot
from gameplay.selectors.arena.ladder import build_ladder_page_context
from gameplay.services.arena.ladder_core import (
    buy_extra_ladder_challenge,
    challenge_ladder_opponent,
    ensure_participant_and_candidates,
    refresh_ladder_candidates,
    refresh_ladder_lineup_snapshots,
    save_ladder_lineup,
)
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
        return build_ladder_page_context(manor)


@login_required
@require_POST
@rate_limit_redirect("arena_ladder_lineup", limit=30, window_seconds=60)
def arena_ladder_save_lineup_view(request):
    side = (request.POST.get("side") or ArenaLadderLineupSlot.Side.ATTACK).strip()
    try:
        team1_ids = _parse_guest_ids(request.POST.getlist("team1_guest_ids"))
        team2_ids = _parse_guest_ids(request.POST.getlist("team2_guest_ids"))
        result = save_ladder_lineup(
            request.user.manor,
            side=side,
            team1_guest_ids=team1_ids,
            team2_guest_ids=team2_ids,
        )
        ensure_participant_and_candidates(request.user.manor)
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except Exception as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder save lineup error: user_id=%s side=%s",
            log_args=(getattr(request.user, "id", None), side),
        )
    else:
        side_label = "进攻" if side == ArenaLadderLineupSlot.Side.ATTACK else "防守"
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
        result = refresh_ladder_lineup_snapshots(request.user.manor, side=side)
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except Exception as exc:  # pragma: no cover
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
        manor = request.user.manor
        ensure_participant_and_candidates(manor)
        if request.POST.get("enroll_only") == "1":
            messages.success(request, "已成功入驻本赛季群雄逐鹿排位榜并抽取候选对手！")
        else:
            res = refresh_ladder_candidates(manor)
            cost_note = f"（消耗 {res['silver_cost']:,} 银两）" if res["silver_cost"] > 0 else "（免费刷新）"
            refreshed_cnt = len(res["candidate_manor_ids"])
            messages.success(request, f"已为你刷新 {refreshed_cnt} 名新的排位候选对手{cost_note}。")
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except Exception as exc:  # pragma: no cover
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
        res = buy_extra_ladder_challenge(request.user.manor)
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except Exception as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena ladder buy chance error: user_id=%s",
            log_args=(getattr(request.user, "id", None),),
        )
    else:
        messages.success(
            request,
            f"消耗 {res['cost_coins']} 角斗币补买 1 次排位挑战机会，今日剩余挑战 {res['remaining_challenges']} 次。",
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
            request.user.manor,
            target_manor_id=target_manor_id,
            revenge_match_id=revenge_match_id,
            action_token=action_token,
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except Exception as exc:  # pragma: no cover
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
        if res["attacker_won"]:
            messages.success(
                request,
                f"{prefix}胜利{note}！积分 {sign}{delta}（当前 {res['attacker_score_after']}），对手积分变动 {res['defender_score_delta']}。",
            )
        else:
            messages.warning(
                request,
                f"{prefix}惜败{note}，积分 {sign}{delta}（当前 {res['attacker_score_after']}），可在下方战报复盘调整双队阵型。",
            )
    return redirect("gameplay:arena_ladder")
