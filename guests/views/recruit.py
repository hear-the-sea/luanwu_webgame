"""
门客招募视图：招募、候选处理、放大镜
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import (
    GameError,
    RecruitmentAlreadyInProgressError,
    RecruitmentCandidateStateError,
    RecruitmentDailyLimitExceededError,
    RecruitmentError,
    RecruitmentItemOwnershipError,
    WorldUniqueGuestError,
)
from core.utils import is_json_request, json_error, safe_positive_int, sanitize_error_message
from core.utils.locked_actions import (
    ActionLockSpec,
    acquire_scoped_action_lock,
    execute_locked_action,
    release_scoped_action_lock,
)
from core.utils.rate_limit import rate_limit_redirect
from core.utils.view_error_mapping import DEFAULT_VIEW_INFRASTRUCTURE_EXCEPTIONS
from gameplay.services.manor.core import get_manor

from ..forms import RecruitForm
from ..models import RecruitmentCandidate, RecruitmentPool
from ..services.recruitment import (
    start_guest_recruitment,
    use_magnifying_glass_for_candidates,
    use_recruitment_speedup_card,
)
from ..services.recruitment_guests import bulk_finalize_candidates, discard_candidates, retain_candidates
from ..services.recruitment_quota import add_recruitment_extra_attempt_with_item_cost
from ..services.recruitment_shared import CORE_POOL_TIERS, RETAINERS_PER_CANDIDATE, get_candidate_expiration_cutoff
from .recruit_responses import CandidateActionOutcome, RecruitViewResolutionError
from .recruit_responses import candidate_action_success_response as _candidate_action_success_response
from .recruit_responses import format_duration as _format_duration
from .recruit_responses import json_recruitment_hall_success as _json_recruitment_hall_success
from .recruit_responses import recruitment_hall_resolution_error_response as _recruitment_hall_resolution_error_response
from .recruit_responses import recruitment_hall_response as _recruitment_hall_response

logger = logging.getLogger(__name__)
ALLOWED_CANDIDATE_ACTIONS = frozenset({"accept", "retain", "discard"})
ALLOWED_CANDIDATE_SCOPES = frozenset({"selected", "all"})
RECRUIT_SUCCESS_NAME_PREVIEW_LIMIT = 12
RECRUIT_ACTION_LOCK_SECONDS = 5
RECRUIT_ACTION_LOCK_NAMESPACE = "recruit:view_lock"
RECRUIT_ACTION_LOCK_SPEC = ActionLockSpec(
    namespace=RECRUIT_ACTION_LOCK_NAMESPACE,
    timeout_seconds=RECRUIT_ACTION_LOCK_SECONDS,
    logger=logger,
    log_context="recruit action lock",
)


@dataclass(frozen=True)
class _CandidateActionRequest:
    action: str
    candidates: list[RecruitmentCandidate]
    lock_scope: str
    target_count: int


def _load_selected_candidates(manor: Any, candidate_ids: list[int]) -> list[RecruitmentCandidate]:
    return list(RecruitmentCandidate.objects.filter(manor=manor, id__in=candidate_ids))


def _parse_positive_candidate_ids(raw_values: list[str]) -> list[int] | None:
    parsed: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        value = safe_positive_int(raw, default=None)
        if value is None:
            return None
        if value in seen:
            continue
        parsed.append(value)
        seen.add(value)
    return parsed


def _finalize_candidates(candidates: list[RecruitmentCandidate]) -> tuple[list[Any], list[Any]]:
    return bulk_finalize_candidates(candidates)


def _acquire_recruit_action_lock(action: str, manor_id: int, scope: str) -> tuple[bool, str, str | None]:
    return acquire_scoped_action_lock(RECRUIT_ACTION_LOCK_SPEC, action, manor_id, scope)


def _release_recruit_action_lock(lock_key: str, lock_token: str | None) -> None:
    release_scoped_action_lock(RECRUIT_ACTION_LOCK_SPEC, lock_key, lock_token)


def _run_locked_recruit_action(
    *,
    request: HttpRequest,
    manor: Any,
    is_ajax: bool,
    lock_action: str,
    lock_scope: str,
    operation: Callable[[], HttpResponse],
    database_log_message: str,
    unexpected_log_message: str,
    log_args: tuple[object, ...],
) -> HttpResponse:
    def _conflict_response() -> HttpResponse:
        return _recruitment_hall_response(
            request,
            manor,
            "请求处理中，请稍后重试",
            is_ajax=is_ajax,
            status=409,
            message_level="warning",
        )

    def _known_error_response(exc: Exception) -> HttpResponse:
        return _recruitment_hall_response(
            request,
            manor,
            sanitize_error_message(exc),
            is_ajax=is_ajax,
            refresh_state=isinstance(
                exc,
                (
                    RecruitmentAlreadyInProgressError,
                    RecruitmentDailyLimitExceededError,
                    RecruitmentError,
                    RecruitmentItemOwnershipError,
                    RecruitmentCandidateStateError,
                    WorldUniqueGuestError,
                ),
            ),
            status=400,
            message_level="error",
        )

    def _infrastructure_error_response(exc: Exception, *, log_message: str) -> HttpResponse:
        if log_message:
            logger.exception(log_message, *log_args)
        return _recruitment_hall_response(
            request,
            manor,
            sanitize_error_message(exc),
            is_ajax=is_ajax,
            status=500,
            message_level="error",
        )

    return execute_locked_action(
        action_name=lock_action,
        owner_id=int(manor.id),
        scope=lock_scope,
        acquire_lock_fn=_acquire_recruit_action_lock,
        release_lock_fn=_release_recruit_action_lock,
        operation=operation,
        on_lock_conflict=_conflict_response,
        on_success=lambda response: response,
        known_exceptions=(GameError,),
        on_known_error=_known_error_response,
        on_database_error=lambda exc: _infrastructure_error_response(exc, log_message=database_log_message),
        on_unexpected_error=lambda exc: _infrastructure_error_response(exc, log_message=unexpected_log_message),
        unexpected_exceptions=DEFAULT_VIEW_INFRASTRUCTURE_EXCEPTIONS,
    )


def _normalize_candidate_action(raw_action: str | None) -> str | None:
    if raw_action in (None, ""):
        return "accept"
    if raw_action in ALLOWED_CANDIDATE_ACTIONS:
        return raw_action
    return None


def _normalize_candidate_scope(raw_scope: str | None) -> str | None:
    if raw_scope in (None, "", "selected"):
        return "selected"
    if raw_scope in ALLOWED_CANDIDATE_SCOPES:
        return raw_scope
    return None


def _resolve_candidate_action_request(
    *,
    manor: Any,
    raw_scope: str | None,
    raw_action: str | None,
    raw_candidate_ids: list[str],
) -> tuple[_CandidateActionRequest | None, RecruitViewResolutionError | None]:
    scope = _normalize_candidate_scope(raw_scope)
    if scope is None:
        return None, RecruitViewResolutionError("选择范围有误，请刷新后重试")

    if scope == "selected":
        if not raw_candidate_ids:
            return None, RecruitViewResolutionError("请先勾选候选门客。", message_level="warning")
        candidate_ids = _parse_positive_candidate_ids(raw_candidate_ids)
        if candidate_ids is None:
            return None, RecruitViewResolutionError("候选门客选择有误")
        candidates = _load_selected_candidates(manor, candidate_ids)
        if not candidates:
            return None, RecruitViewResolutionError("未找到选中的候选门客。", refresh_state=True)
        action = _normalize_candidate_action(raw_action)
        if action is None:
            return None, RecruitViewResolutionError("无法识别的操作，请刷新后重试")
    else:
        action = _normalize_candidate_action(raw_action)
        if action is None:
            return None, RecruitViewResolutionError("无法识别的操作，请刷新后重试")
        candidates = list(RecruitmentCandidate.objects.filter(manor=manor).order_by("id"))
        if not candidates:
            return None, RecruitViewResolutionError("当前没有可操作的候选门客。", refresh_state=True)

    return (
        _CandidateActionRequest(
            action=action,
            candidates=candidates,
            lock_scope=f"candidate-actions:{int(manor.id)}",
            target_count=len(candidates),
        ),
        None,
    )


def _execute_candidate_action(action: str, candidates: list[RecruitmentCandidate]) -> CandidateActionOutcome:
    if action == "discard":
        discarded_count = discard_candidates(candidates)
        return CandidateActionOutcome(action=action, affected_count=discarded_count)

    if action == "retain":
        result = retain_candidates(candidates)
        if len(result) == 3:
            retained, error_message, retainers_gained = result
        else:
            retained, error_message = result
            retainers_gained = retained * RETAINERS_PER_CANDIDATE
        return CandidateActionOutcome(
            action=action,
            affected_count=retained,
            retainers_gained=retainers_gained,
            error_message=error_message,
        )

    succeeded, failed = _finalize_candidates(candidates)
    return CandidateActionOutcome(action=action, succeeded=succeeded, failed=failed)


@method_decorator(require_POST, name="dispatch")
@method_decorator(rate_limit_redirect("recruit_draw", limit=10, window_seconds=60), name="dispatch")
class RecruitView(LoginRequiredMixin, TemplateView):
    http_method_names = ["post"]

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        manor = get_manor(request.user)
        is_ajax = is_json_request(request)
        form = RecruitForm(request.POST)
        if not form.is_valid():
            if is_ajax:
                return json_error("请选择有效的卡池", status=400)
            messages.error(request, "请选择有效的卡池")
            return redirect("gameplay:recruitment_hall")
        pool = form.cleaned_data["pool"]

        def _perform_draw() -> HttpResponse:
            recruitment = start_guest_recruitment(manor, pool)
            eta_text = _format_duration(recruitment.duration_seconds)
            message = f"{pool.name} 已开始招募，预计 {eta_text} 后完成。"
            if is_ajax:
                return _json_recruitment_hall_success(request, manor, message, use_cache=False)
            messages.success(request, message)
            return redirect("gameplay:recruitment_hall")

        return _run_locked_recruit_action(
            request=request,
            manor=manor,
            is_ajax=is_ajax,
            lock_action="draw",
            lock_scope=str(pool.key),
            operation=_perform_draw,
            database_log_message="Unexpected recruit draw database error: manor_id=%s user_id=%s pool_key=%s",
            unexpected_log_message="Unexpected recruit draw error: manor_id=%s user_id=%s pool_key=%s",
            log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), getattr(pool, "key", None)),
        )


@login_required
@require_POST
@rate_limit_redirect("recruitment_card", limit=60, window_seconds=60)
def use_recruitment_card_view(request: HttpRequest) -> HttpResponse:
    """为指定招募卡池增加1次今日招募额度。"""
    manor = get_manor(request.user)
    is_ajax = is_json_request(request)
    pool_id = safe_positive_int(request.POST.get("pool_id"), default=None)
    pool = RecruitmentPool.objects.filter(pk=pool_id, tier__in=CORE_POOL_TIERS).first() if pool_id is not None else None
    if pool is None:
        return _recruitment_hall_response(
            request,
            manor,
            "请选择有效的招募方式。",
            is_ajax=is_ajax,
            status=400,
        )

    def _perform_use() -> HttpResponse:
        extra_count = add_recruitment_extra_attempt_with_item_cost(manor, pool)
        message = f"招募卡已生效：{pool.name} 今日额度 +1（本日已额外增加 {extra_count} 次）。"
        return _recruitment_hall_response(request, manor, message, is_ajax=is_ajax, use_cache=False)

    return _run_locked_recruit_action(
        request=request,
        manor=manor,
        is_ajax=is_ajax,
        lock_action="recruitment_card",
        lock_scope=str(pool.key),
        operation=_perform_use,
        database_log_message="Unexpected recruitment card database error: manor_id=%s user_id=%s pool_key=%s",
        unexpected_log_message="Unexpected recruitment card error: manor_id=%s user_id=%s pool_key=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), getattr(pool, "key", None)),
    )


@login_required
@require_POST
@rate_limit_redirect("recruitment_speedup_card", limit=60, window_seconds=60)
def use_recruitment_speedup_card_view(request: HttpRequest) -> HttpResponse:
    """使用招募加速卡，立即完成当前正在进行的门客招募。"""
    manor = get_manor(request.user)
    is_ajax = is_json_request(request)

    def _perform_speedup() -> HttpResponse:
        summary = use_recruitment_speedup_card(manor)
        message = str(summary.get("_message") or "招募已立即完成，请查看候选门客。")
        return _recruitment_hall_response(request, manor, message, is_ajax=is_ajax, use_cache=False)

    return _run_locked_recruit_action(
        request=request,
        manor=manor,
        is_ajax=is_ajax,
        lock_action="recruitment_speedup_card",
        lock_scope="active",
        operation=_perform_speedup,
        database_log_message="Unexpected recruitment speedup card database error: manor_id=%s user_id=%s",
        unexpected_log_message="Unexpected recruitment speedup card error: manor_id=%s user_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None)),
    )


@login_required
@require_POST
@rate_limit_redirect("recruit_accept", limit=10, window_seconds=60)
def accept_candidate_view(request: HttpRequest) -> HttpResponse:
    manor = get_manor(request.user)
    is_ajax = is_json_request(request)
    action_request, resolution_error = _resolve_candidate_action_request(
        manor=manor,
        raw_scope=request.POST.get("scope"),
        raw_action=request.POST.get("action"),
        raw_candidate_ids=request.POST.getlist("candidate_ids"),
    )
    if resolution_error is not None:
        return _recruitment_hall_resolution_error_response(request, manor, resolution_error, is_ajax=is_ajax)
    assert action_request is not None

    def _perform_accept() -> HttpResponse:
        outcome = _execute_candidate_action(action_request.action, action_request.candidates)
        return _candidate_action_success_response(
            request,
            manor,
            outcome,
            is_ajax=is_ajax,
            preview_limit=RECRUIT_SUCCESS_NAME_PREVIEW_LIMIT,
        )

    return _run_locked_recruit_action(
        request=request,
        manor=manor,
        is_ajax=is_ajax,
        lock_action="candidate_action",
        lock_scope=action_request.lock_scope,
        operation=_perform_accept,
        database_log_message="Unexpected recruit accept database error: manor_id=%s user_id=%s action=%s candidate_count=%s",
        unexpected_log_message="Unexpected recruit accept error: manor_id=%s user_id=%s action=%s candidate_count=%s",
        log_args=(
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            action_request.action,
            action_request.target_count,
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("recruit_reveal", limit=10, window_seconds=60)
def use_magnifying_glass_view(request: HttpRequest) -> HttpResponse:
    """使用放大镜显现候选门客的稀有度"""
    manor = get_manor(request.user)
    is_ajax = is_json_request(request)
    item_id_int = safe_positive_int(request.POST.get("item_id"), default=None)
    if item_id_int is None:
        return _recruitment_hall_response(request, manor, "未找到放大镜道具", is_ajax=is_ajax, status=400)

    def _perform_reveal() -> HttpResponse:
        count = use_magnifying_glass_for_candidates(manor, item_id_int)
        if count > 0:
            return _recruitment_hall_response(
                request,
                manor,
                f"使用放大镜成功：显现 {count} 名候选门客的稀有度",
                is_ajax=is_ajax,
                use_cache=False,
            )
        has_active_candidates = RecruitmentCandidate.objects.filter(
            manor=manor,
            created_at__gt=get_candidate_expiration_cutoff(),
        ).exists()
        return _recruitment_hall_response(
            request,
            manor,
            "当前候选门客的稀有度已全部显现" if has_active_candidates else "当前没有可显现稀有度的候选门客",
            is_ajax=is_ajax,
            refresh_state=True,
            status=400,
            message_level="info",
        )

    return _run_locked_recruit_action(
        request=request,
        manor=manor,
        is_ajax=is_ajax,
        lock_action="reveal",
        lock_scope=str(item_id_int),
        operation=_perform_reveal,
        database_log_message="Unexpected magnifying-glass database error: manor_id=%s user_id=%s item_id=%s",
        unexpected_log_message="Unexpected magnifying-glass error: manor_id=%s user_id=%s item_id=%s",
        log_args=(getattr(manor, "id", None), getattr(request.user, "id", None), item_id_int),
    )
