"""
生产系统视图：马房、畜牧、冶炼、锻造
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, resolve_url
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError
from core.utils import safe_positive_int, safe_redirect_url, sanitize_error_message
from core.utils.rate_limit import rate_limit_json, rate_limit_redirect
from core.utils.view_error_mapping import flash_view_error
from gameplay.constants import UIConstants
from gameplay.models import Manor
from gameplay.selectors.production import (
    get_forge_page_context,
    get_ranch_page_context,
    get_smithy_page_context,
    get_stable_page_context,
)
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings import ranch as ranch_service
from gameplay.services.buildings import smithy as smithy_service
from gameplay.services.buildings import stable as stable_service
from gameplay.services.buildings.stable import start_horse_production
from gameplay.services.manor.core import get_manor
from gameplay.services.resources import project_resource_production_for_read
from gameplay.views.production_forge_handlers import (
    handle_decompose_equipment,
    handle_reforge_equipment,
    handle_start_equipment_forging,
    handle_synthesize_blueprint_equipment,
)
from gameplay.views.read_helpers import get_prepared_manor_for_read

from .runtime_refresh_support import run_refresh_api

logger = logging.getLogger(__name__)


def _parse_positive_quantity(raw_quantity: str | None) -> int | None:
    return safe_positive_int(raw_quantity, default=None)


def _add_production_page(
    context: dict[str, Any],
    *,
    options_key: str,
    page_key: str,
    page: str | int,
    items_per_page: int = UIConstants.PRODUCTION_ITEMS_PER_PAGE,
) -> None:
    options = list(context.get(options_key) or [])
    context[page_key] = Paginator(options, items_per_page).get_page(page)


def _normalize_production_result_non_empty_string(raw_value: object, *, contract_name: str) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return raw_value.strip()


def _normalize_production_result_positive_int(raw_value: object, *, contract_name: str) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    raw_for_int: Any = raw_value
    try:
        parsed_value = int(raw_for_int)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}") from exc
    if parsed_value <= 0:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return parsed_value


def _build_basic_production_success_message(
    raw_result: object,
    *,
    name_attr: str,
    name_contract: str,
    action_label: str,
) -> str:
    item_name = _normalize_production_result_non_empty_string(
        getattr(raw_result, name_attr, None),
        contract_name=name_contract,
    )
    quantity = _normalize_production_result_positive_int(
        getattr(raw_result, "quantity", None),
        contract_name="production result quantity",
    )
    actual_duration = _normalize_production_result_positive_int(
        getattr(raw_result, "actual_duration", None),
        contract_name="production result actual_duration",
    )
    from gameplay.selectors.recruitment import _format_duration_cn

    quantity_text = f"×{quantity}" if quantity > 1 else ""
    return f"{item_name}{quantity_text} {action_label}，预计 {_format_duration_cn(actual_duration)} 后完成"


def _handle_unexpected_production_error(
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


def _get_prepared_production_manor(request: HttpRequest, *, source: str) -> Manor:
    return get_prepared_manor_for_read(
        request,
        project_fn=project_resource_production_for_read,
        logger=logger,
        source=source,
    )


def _run_basic_production_start(
    request: HttpRequest,
    *,
    item_key: str,
    raw_quantity: str | None,
    redirect_name: str,
    missing_key_message: str,
    start_operation: Callable[[Manor, str, int], Any],
    success_message: Callable[[Any], str],
    log_message: str,
) -> HttpResponse:
    manor = get_manor(request.user)
    redirect_url = safe_redirect_url(request, request.POST.get("next"), reverse(redirect_name))
    quantity = _parse_positive_quantity(raw_quantity)

    if not item_key:
        messages.error(request, missing_key_message)
        return redirect(redirect_url)
    if quantity is None:
        messages.error(request, "无效的数量")
        return redirect(redirect_url)

    try:
        production = start_operation(manor, item_key, quantity)
        messages.success(request, success_message(production))
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        _handle_unexpected_production_error(
            request,
            exc,
            log_message=log_message,
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                item_key,
                raw_quantity,
            ),
        )

    return redirect(redirect_url)


def _run_production_cancel(
    request: HttpRequest,
    *,
    production_id: int,
    redirect_target: str,
    cancel_operation: Callable[[Manor, int], Any],
    success_message: str | Callable[[Any], str],
    log_message: str,
) -> HttpResponse:
    manor = get_manor(request.user)

    try:
        production = cancel_operation(manor, production_id)
        message = success_message(production) if callable(success_message) else success_message
        messages.success(request, message)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        _handle_unexpected_production_error(
            request,
            exc,
            log_message=log_message,
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                production_id,
            ),
        )

    return redirect(safe_redirect_url(request, request.POST.get("next"), resolve_url(redirect_target)))


def _refresh_all_active_productions(manor: Manor) -> int:
    return (
        int(stable_service.refresh_horse_productions(manor))
        + int(ranch_service.refresh_livestock_productions(manor))
        + int(smithy_service.refresh_smelting_productions(manor))
        + int(forge_service.refresh_equipment_forgings(manor))
    )


class StableView(LoginRequiredMixin, TemplateView):
    """马房页面"""

    template_name = "gameplay/stable.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = _get_prepared_production_manor(self.request, source="stable_view")
        context["manor"] = manor
        context.update(get_stable_page_context(manor))
        _add_production_page(
            context,
            options_key="horse_options",
            page_key="horse_page_obj",
            page=self.request.GET.get("page", 1),
        )
        return context


@login_required
@require_POST
@rate_limit_json(
    "production_runtime_refresh", limit=30, window_seconds=60, error_message="状态刷新过于频繁，请稍后再试"
)
def refresh_production_runtime_api(request: HttpRequest) -> JsonResponse:
    manor = get_manor(request.user)
    return run_refresh_api(
        operation=lambda: _refresh_all_active_productions(manor),
        logger_instance=logger,
        log_message="Unexpected production refresh error: manor_id=%s user_id=%s",
        log_args=(
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("horse_production", limit=10, window_seconds=60)
def start_horse_production_view(request: HttpRequest) -> HttpResponse:
    """开始马匹生产"""
    horse_key = (request.POST.get("horse_key") or "").strip()
    return _run_basic_production_start(
        request,
        item_key=horse_key,
        raw_quantity=request.POST.get("quantity"),
        redirect_name="gameplay:stable",
        missing_key_message="请选择马匹类型",
        start_operation=start_horse_production,
        success_message=lambda production: _build_basic_production_success_message(
            production,
            name_attr="horse_name",
            name_contract="horse production result horse_name",
            action_label="开始生产",
        ),
        log_message="Unexpected horse production start error: manor_id=%s user_id=%s horse_key=%s quantity=%s",
    )


@login_required
@require_POST
@rate_limit_redirect("horse_production_cancel", limit=10, window_seconds=60)
def cancel_horse_production_view(request: HttpRequest, production_id: int) -> HttpResponse:
    """取消马匹生产，按 80%（向下取整）退还已消耗的粮食。"""
    return _run_production_cancel(
        request,
        production_id=production_id,
        redirect_target="gameplay:stable",
        cancel_operation=stable_service.cancel_horse_production,
        success_message="马匹生产已取消，已按 80%（向下取整）退还已消耗的粮食（受粮仓上限封顶，超出部分将丢失）",
        log_message="Unexpected horse production cancel error: manor_id=%s user_id=%s production_id=%s",
    )


class RanchView(LoginRequiredMixin, TemplateView):
    """畜牧场页面"""

    template_name = "gameplay/ranch.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = _get_prepared_production_manor(self.request, source="ranch_view")
        context["manor"] = manor
        context.update(get_ranch_page_context(manor))
        _add_production_page(
            context,
            options_key="livestock_options",
            page_key="livestock_page_obj",
            page=self.request.GET.get("page", 1),
        )
        return context


@login_required
@require_POST
@rate_limit_redirect("livestock_production", limit=10, window_seconds=60)
def start_livestock_production_view(request: HttpRequest) -> HttpResponse:
    """开始家畜养殖"""
    livestock_key = (request.POST.get("livestock_key") or "").strip()
    return _run_basic_production_start(
        request,
        item_key=livestock_key,
        raw_quantity=request.POST.get("quantity"),
        redirect_name="gameplay:ranch",
        missing_key_message="请选择家畜类型",
        start_operation=ranch_service.start_livestock_production,
        success_message=lambda production: _build_basic_production_success_message(
            production,
            name_attr="livestock_name",
            name_contract="livestock production result livestock_name",
            action_label="开始养殖",
        ),
        log_message="Unexpected livestock production start error: manor_id=%s user_id=%s livestock_key=%s quantity=%s",
    )


@login_required
@require_POST
@rate_limit_redirect("livestock_production_cancel", limit=10, window_seconds=60)
def cancel_livestock_production_view(request: HttpRequest, production_id: int) -> HttpResponse:
    """取消家畜养殖，按 80%（向下取整）退还已消耗的粮食。"""
    return _run_production_cancel(
        request,
        production_id=production_id,
        redirect_target="gameplay:ranch",
        cancel_operation=ranch_service.cancel_livestock_production,
        success_message="家畜养殖已取消，已按 80%（向下取整）退还已消耗的粮食（受粮仓上限封顶，超出部分将丢失）",
        log_message="Unexpected livestock production cancel error: manor_id=%s user_id=%s production_id=%s",
    )


class SmithyView(LoginRequiredMixin, TemplateView):
    """冶炼坊页面"""

    template_name = "gameplay/smithy.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = _get_prepared_production_manor(self.request, source="smithy_view")
        context["manor"] = manor
        context.update(get_smithy_page_context(manor, current_category=self.request.GET.get("category")))
        _add_production_page(
            context,
            options_key="selected_metal_options",
            page_key="smithy_page_obj",
            page=self.request.GET.get("page", 1),
            items_per_page=(
                UIConstants.SMITHY_MEDICINE_ITEMS_PER_PAGE
                if context["current_smithy_category"] == "medicine"
                else UIConstants.PRODUCTION_ITEMS_PER_PAGE
            ),
        )
        return context


@login_required
@require_POST
@rate_limit_redirect("smelting_production", limit=10, window_seconds=60)
def start_smelting_production_view(request: HttpRequest) -> HttpResponse:
    """开始冶炼坊制作"""
    metal_key = (request.POST.get("metal_key") or "").strip()
    return _run_basic_production_start(
        request,
        item_key=metal_key,
        raw_quantity=request.POST.get("quantity"),
        redirect_name="gameplay:smithy",
        missing_key_message="请选择物品类型",
        start_operation=smithy_service.start_smelting_production,
        success_message=lambda production: _build_basic_production_success_message(
            production,
            name_attr="metal_name",
            name_contract="smelting production result metal_name",
            action_label="开始制作",
        ),
        log_message="Unexpected smelting production start error: manor_id=%s user_id=%s metal_key=%s quantity=%s",
    )


def _smelting_cancel_success_message(production: Any) -> str:
    cost_type = str(getattr(production, "cost_type", "") or "").strip()
    if cost_type == "silver":
        return "物品制作已取消，已按 80%（向下取整）退还已消耗的银两（受银库上限封顶，超出部分将丢失）"
    if cost_type == "grain":
        return "物品制作已取消，已按 80%（向下取整）退还已消耗的粮食（受粮仓上限封顶，超出部分将丢失）"
    return "物品制作已取消，已按 80%（向下取整）退还已消耗的材料"


@login_required
@require_POST
@rate_limit_redirect("smelting_production_cancel", limit=10, window_seconds=60)
def cancel_smelting_production_view(request: HttpRequest, production_id: int) -> HttpResponse:
    """取消冶炼坊制作，按 80%（向下取整）退还已消耗的银两/材料。"""
    return _run_production_cancel(
        request,
        production_id=production_id,
        redirect_target="gameplay:smithy",
        cancel_operation=smithy_service.cancel_smelting_production,
        success_message=_smelting_cancel_success_message,
        log_message="Unexpected smelting production cancel error: manor_id=%s user_id=%s production_id=%s",
    )


class ForgeView(LoginRequiredMixin, TemplateView):
    """铁匠铺装备锻造页面"""

    template_name = "gameplay/forge.html"
    ITEMS_PER_PAGE = UIConstants.FORGE_ITEMS_PER_PAGE
    DECOMPOSE_ITEMS_PER_PAGE = UIConstants.FORGE_DECOMPOSE_ITEMS_PER_PAGE
    REFORGE_ITEMS_PER_PAGE = UIConstants.FORGE_REFORGE_ITEMS_PER_PAGE
    BLUEPRINT_ITEMS_PER_PAGE = UIConstants.FORGE_BLUEPRINTS_PER_PAGE

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        manor = _get_prepared_production_manor(self.request, source="forge_view")
        context["manor"] = manor
        context.update(
            get_forge_page_context(
                manor,
                current_mode=self.request.GET.get("mode") or "synthesize",
                current_category=self.request.GET.get("category") or "all",
                page=self.request.GET.get("page", 1),
                items_per_page=self.ITEMS_PER_PAGE,
                decompose_items_per_page=self.DECOMPOSE_ITEMS_PER_PAGE,
                reforge_items_per_page=self.REFORGE_ITEMS_PER_PAGE,
                blueprint_page=self.request.GET.get("blueprint_page", 1),
                blueprint_items_per_page=self.BLUEPRINT_ITEMS_PER_PAGE,
            )
        )
        return context


@login_required
@require_POST
@rate_limit_redirect("equipment_forging", limit=10, window_seconds=60)
def start_equipment_forging_view(request: HttpRequest) -> HttpResponse:
    """开始装备锻造"""
    category = request.POST.get("category", "all")
    manor = get_manor(request.user)
    return handle_start_equipment_forging(
        request,
        manor=manor,
        category=category,
        on_database_error=lambda exc: _handle_unexpected_production_error(
            request,
            exc,
            log_message="Unexpected equipment forging start error: manor_id=%s user_id=%s equipment_key=%s quantity=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                (request.POST.get("equipment_key") or "").strip(),
                request.POST.get("quantity"),
            ),
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("equipment_forging_cancel", limit=10, window_seconds=60)
def cancel_equipment_forging_view(request: HttpRequest, production_id: int) -> HttpResponse:
    """取消装备锻造，按 80%（向下取整）退还已消耗的材料。"""
    category = (request.POST.get("category") or "all").strip() or "all"
    redirect_target = f"{reverse('gameplay:forge')}?{urlencode({'mode': 'synthesize', 'category': category})}"
    return _run_production_cancel(
        request,
        production_id=production_id,
        redirect_target=redirect_target,
        cancel_operation=forge_service.cancel_equipment_forging,
        success_message="装备锻造已取消，已按 80%（向下取整）退还已消耗的材料",
        log_message="Unexpected equipment forging cancel error: manor_id=%s user_id=%s production_id=%s",
    )


@login_required
@require_POST
@rate_limit_redirect("equipment_decompose", limit=10, window_seconds=60)
def decompose_equipment_view(request: HttpRequest) -> HttpResponse:
    """分解装备"""
    category = request.POST.get("category", "all")
    manor = get_manor(request.user)
    return handle_decompose_equipment(
        request,
        manor=manor,
        category=category,
        on_database_error=lambda exc: _handle_unexpected_production_error(
            request,
            exc,
            log_message="Unexpected equipment decompose error: manor_id=%s user_id=%s equipment_key=%s quantity=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                (request.POST.get("equipment_key") or "").strip(),
                request.POST.get("quantity"),
            ),
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("blueprint_synthesize", limit=10, window_seconds=60)
def synthesize_blueprint_equipment_view(request: HttpRequest) -> HttpResponse:
    """按图纸合成装备"""
    category = request.POST.get("category", "all")
    manor = get_manor(request.user)
    return handle_synthesize_blueprint_equipment(
        request,
        manor=manor,
        category=category,
        on_database_error=lambda exc: _handle_unexpected_production_error(
            request,
            exc,
            log_message="Unexpected blueprint synthesize error: manor_id=%s user_id=%s blueprint_key=%s quantity=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                (request.POST.get("blueprint_key") or "").strip(),
                request.POST.get("quantity"),
            ),
        ),
    )


@login_required
@require_POST
@rate_limit_redirect("equipment_reforge", limit=15, window_seconds=60)
def reforge_equipment_view(request: HttpRequest) -> HttpResponse:
    """重置装备随机前缀"""
    category = request.POST.get("category", "all")
    manor = get_manor(request.user)
    return handle_reforge_equipment(
        request,
        manor=manor,
        category=category,
        on_database_error=lambda exc: _handle_unexpected_production_error(
            request,
            exc,
            log_message="Unexpected equipment reforge error: manor_id=%s user_id=%s equipment_key=%s binding_mode=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                (request.POST.get("equipment_key") or "").strip(),
                (request.POST.get("binding_mode") or "").strip(),
            ),
        ),
    )
