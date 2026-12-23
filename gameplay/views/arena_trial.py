"""单人演武秘境页面与挑战视图。"""

from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.exceptions import GameError
from core.utils import safe_positive_int
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.rate_limit import rate_limit_redirect
from gameplay.selectors.arena.trial import get_arena_trial_page_context
from gameplay.services.arena.trial_core import (
    challenge_arena_trial_floor,
    get_or_create_active_trial_cycle,
    sweep_arena_trial_floors,
)
from gameplay.services.arena.trial_rules import get_trial_floor_config, load_arena_trial_rules
from gameplay.services.manor.core import get_manor
from gameplay.utils.template_loader import resolve_item_display_names_by_keys
from gameplay.views.arena import (
    ARENA_TAB_TRIAL,
    BaseArenaView,
    _handle_known_arena_error,
    _handle_unexpected_arena_error,
    _parse_guest_ids,
)

logger = logging.getLogger(__name__)


class ArenaTrialView(BaseArenaView):
    active_tab = ARENA_TAB_TRIAL
    template_name = "gameplay/arena/trial.html"
    show_arena_hero_card = False

    def _build_page_context(self, manor):
        selected_floor = safe_positive_int(self.request.GET.get("floor"), default=None)
        return get_arena_trial_page_context(manor, selected_floor=selected_floor)


@login_required
@require_POST
@rate_limit_redirect("arena_trial_challenge", limit=20, window_seconds=60)
def arena_trial_challenge_view(request):
    floor = safe_positive_int(request.POST.get("floor"), default=None)
    if floor is None:
        messages.error(request, "请选择有效的演武秘境层数")
        return redirect("gameplay:arena_trial")

    redirect_floor = floor
    total_floors = 35
    try:
        cycle = get_or_create_active_trial_cycle()
        rules = cycle.rules_snapshot or load_arena_trial_rules()
        total_floors = max(1, len(rules.get("floors") or []) or 35)
        floor_cfg = get_trial_floor_config(floor, rules=rules)
        required_teams = int((floor_cfg or {}).get("required_teams") or 1)
        team_guest_ids = [
            _parse_guest_ids(request.POST.getlist(f"team_{idx}_guests")) for idx in range(1, required_teams + 1)
        ]
        attempt = challenge_arena_trial_floor(
            manor=get_manor(request.user),
            floor=floor,
            team_guest_ids=team_guest_ids,
            cycle=cycle,
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena trial challenge error: user_id=%s floor=%s",
            log_args=(getattr(request.user, "id", None), floor),
        )
    else:
        rewards = attempt.reward_summary or {}
        if attempt.passed:
            reward_notes: list[str] = []
            if int(rewards.get("arena_coins") or 0) > 0:
                reward_notes.append(f"角斗币×{int(rewards['arena_coins'])}")
            if int(rewards.get("silver") or 0) > 0:
                reward_notes.append(f"银两×{int(rewards['silver']):,}")
            bound_items = rewards.get("bound_items") or {}
            if isinstance(bound_items, dict) and bound_items:
                item_names = resolve_item_display_names_by_keys(bound_items.keys())
                item_desc = "、".join(
                    f"{item_names.get(str(k), '未知物品')}×{int(v)}" for k, v in bound_items.items() if int(v or 0) > 0
                )
                if item_desc:
                    reward_notes.append(f"{item_desc}（绑定，已发往消息中心）")

            improved = rewards.get("improved_best")
            if reward_notes:
                messages.success(request, f"第 {attempt.floor} 层首次通关！获得 {'、'.join(reward_notes)}")
                redirect_floor = min(total_floors, attempt.floor + 1)
            elif isinstance(improved, dict):
                messages.success(
                    request,
                    f"第 {attempt.floor} 层刷新最佳纪录！原 {improved.get('previous_rounds')} 回合 → 新 {improved.get('new_rounds')} 回合",
                )
                redirect_floor = attempt.floor
            else:
                messages.success(request, f"第 {attempt.floor} 层重战通关（累计 {attempt.total_rounds} 回合）")
                redirect_floor = attempt.floor
        else:
            if rewards.get("timeout"):
                messages.warning(
                    request,
                    f"第 {attempt.floor} 层超时未通过：击退守军耗时 {rewards.get('actual_rounds')} 回合，超过限时 {rewards.get('max_rounds')} 回合上限",
                )
            else:
                messages.warning(request, f"第 {attempt.floor} 层挑战未通过，可查看该层战报并调整阵容后再战")
            redirect_floor = attempt.floor

    return redirect(f"{reverse('gameplay:arena_trial')}?floor={redirect_floor}")


@login_required
@require_POST
@rate_limit_redirect("arena_trial_sweep", limit=10, window_seconds=60)
def arena_trial_sweep_view(request):
    redirect_floor: int | None = None
    try:
        cycle = get_or_create_active_trial_cycle()
        rules = cycle.rules_snapshot or load_arena_trial_rules()
        total_floors = max(1, len(rules.get("floors") or []) or 35)
        result = sweep_arena_trial_floors(
            manor=get_manor(request.user),
            cycle=cycle,
        )
    except GameError as exc:
        _handle_known_arena_error(request, exc)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:  # pragma: no cover
        _handle_unexpected_arena_error(
            request,
            exc,
            log_message="Unexpected arena trial sweep error: user_id=%s",
            log_args=(getattr(request.user, "id", None),),
        )
    else:
        reward_notes: list[str] = []
        if int(result.get("arena_coins") or 0) > 0:
            reward_notes.append(f"角斗币×{int(result['arena_coins'])}（已入账）")
        mail_parts: list[str] = []
        if int(result.get("silver") or 0) > 0:
            mail_parts.append(f"银两×{int(result['silver']):,}")
        bound_items = result.get("bound_items") or {}
        if isinstance(bound_items, dict) and bound_items:
            total_item_count = sum(int(v or 0) for v in bound_items.values() if int(v or 0) > 0)
            if total_item_count > 0:
                mail_parts.append(f"绑定道具共 {total_item_count} 件")
        if mail_parts:
            reward_notes.append(f"{'、'.join(mail_parts)}（已合并发往消息中心）")
        summary = f"，获得 {'、'.join(reward_notes)}" if reward_notes else ""
        messages.success(
            request,
            f"已完成第 {result['from_floor']}~{result['to_floor']} 层一键扫荡（消耗 {result['ap_cost']} 行动力）{summary}",
        )
        redirect_floor = min(total_floors, int(result["to_floor"]) + 1)

    if redirect_floor is not None:
        return redirect(f"{reverse('gameplay:arena_trial')}?floor={redirect_floor}")
    return redirect("gameplay:arena_trial")
