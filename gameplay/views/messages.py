"""
消息系统视图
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
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.exceptions import GameError
from core.utils import is_json_request, json_error, json_success
from core.utils.rate_limit import rate_limit_redirect
from core.utils.validation import safe_positive_int, safe_redirect_url
from core.utils.view_error_mapping import flash_view_error, json_error_response_for_exception
from gameplay.constants import UIConstants
from gameplay.models import Message, ResourceType
from gameplay.models.items import (
    message_hermit_guest_is_expired,
    normalize_bound_message_items,
    normalize_message_attachment_buckets,
    normalize_message_guest_return,
    normalize_message_hermit_guest,
    normalize_message_qiannv_guest,
)
from gameplay.services.manor.core import get_manor
from gameplay.services.scout_reports import split_scout_report_details
from gameplay.services.utils.messages import (
    MessageDeleteResult,
    claim_all_message_attachments,
    claim_message_attachments,
    delete_all_messages,
    delete_messages,
    delete_read_messages,
    list_messages,
    mark_all_messages_read,
    mark_messages_read,
    unread_message_count,
)
from gameplay.views.read_helpers import get_prepared_manor_for_read

logger = logging.getLogger(__name__)
MAX_SELECTED_MESSAGE_IDS = 200
_MAX_MESSAGE_ID = (1 << 63) - 1
MESSAGE_FILTER_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("battle", "战报"),
    ("system", "系统"),
    ("trade", "交易"),
    ("guild", "帮会"),
)
_VALID_MESSAGE_CATEGORIES = {key for key, _label in MESSAGE_FILTER_CATEGORIES}
_TRADE_MESSAGE_FILTER_Q = (
    Q(title__icontains="交易") | Q(title__icontains="拍卖") | Q(title__icontains="集市") | Q(title__icontains="商铺")
)
_GUILD_MESSAGE_FILTER_Q = Q(title__icontains="帮会")


def _normalize_message_list_filters(query_params: Any) -> dict[str, Any]:
    raw_category = str(query_params.get("category") or "all").strip().lower()
    category = raw_category if raw_category in _VALID_MESSAGE_CATEGORIES else "all"
    only_unread = str(query_params.get("unread") or "").strip().lower() in {"1", "true", "yes"}
    only_unclaimed = str(query_params.get("unclaimed") or "").strip().lower() in {"1", "true", "yes"}
    raw_page = safe_positive_int(query_params.get("page"), default=None)
    return {
        "category": category,
        "only_unread": only_unread,
        "only_unclaimed": only_unclaimed,
        "page": raw_page,
    }


def _build_messages_query_string(
    *,
    category: str = "all",
    only_unread: bool = False,
    only_unclaimed: bool = False,
    page: int | None = None,
) -> str:
    params: dict[str, str] = {}
    if category and category != "all" and category in _VALID_MESSAGE_CATEGORIES:
        params["category"] = category
    if only_unread:
        params["unread"] = "1"
    if only_unclaimed:
        params["unclaimed"] = "1"
    if page is not None and page > 1:
        params["page"] = str(page)
    return urlencode(params)


def _apply_message_list_filters(queryset: Any, *, category: str, only_unread: bool, only_unclaimed: bool) -> Any:
    if category == "battle":
        queryset = queryset.filter(kind=Message.Kind.BATTLE)
    elif category == "trade":
        queryset = queryset.filter(_TRADE_MESSAGE_FILTER_Q)
    elif category == "guild":
        queryset = queryset.filter(_GUILD_MESSAGE_FILTER_Q)
    elif category == "system":
        queryset = queryset.filter(kind__in=[Message.Kind.SYSTEM, Message.Kind.REWARD]).exclude(
            _TRADE_MESSAGE_FILTER_Q | _GUILD_MESSAGE_FILTER_Q
        )
    if only_unread:
        queryset = queryset.filter(is_read=False)
    if only_unclaimed:
        queryset = queryset.filter(is_claimed=False, is_deletion_protected=True)
    return queryset


def _parse_selected_message_ids(raw_ids: list[str]) -> tuple[list[int], str | None]:
    """校验并按原顺序去重前端提交的 message_ids。"""
    seen: set[int] = set()
    parsed_ids: list[int] = []
    for raw_id in raw_ids:
        message_id = safe_positive_int(raw_id, default=None)
        if message_id is None or message_id > _MAX_MESSAGE_ID:
            return [], "消息 ID 参数无效"
        if message_id not in seen:
            seen.add(message_id)
            parsed_ids.append(message_id)
            if len(parsed_ids) > MAX_SELECTED_MESSAGE_IDS:
                return [], f"单次最多选择 {MAX_SELECTED_MESSAGE_IDS} 条消息"
    return parsed_ids, None


def _invalid_message_ids_response(request: HttpRequest, *, manor: Any, error_message: str) -> HttpResponse:
    if is_json_request(request):
        return json_error(error_message, status=400, unread_count=_safe_unread_message_count(manor))
    messages.error(request, error_message)
    return _messages_list_redirect()


def _safe_unread_message_count(manor: Any) -> int:
    try:
        return int(unread_message_count(manor))
    except DatabaseError as exc:
        logger.warning(
            "Failed to read unread_message_count: manor_id=%s error=%s",
            getattr(manor, "id", None),
            exc,
            exc_info=True,
        )
        return 0


def _build_attachment_details(message: Any) -> dict[str, Any]:
    attachment_details: dict[str, Any] = {
        "resources": [],
        "items": [],
        "guest_return": None,
        "qiannv_guest": None,
        "hermit_guest": None,
    }
    if not message.has_attachments:
        return attachment_details

    attachments = message.attachments
    raw_guest_return = normalize_message_guest_return(attachments)
    raw_qiannv_guest = normalize_message_qiannv_guest(attachments)
    raw_hermit_guest = normalize_message_hermit_guest(attachments)
    if message.is_claimed and isinstance(attachments, dict):
        claimed = attachments.get("claimed")
        if isinstance(claimed, dict):
            attachments = claimed
            raw_guest_return = normalize_message_guest_return(claimed) or raw_guest_return
            raw_qiannv_guest = normalize_message_qiannv_guest(claimed) or raw_qiannv_guest
            raw_hermit_guest = normalize_message_hermit_guest(claimed) or raw_hermit_guest

    resources, items = normalize_message_attachment_buckets(attachments)
    bound_items = normalize_bound_message_items(attachments)
    resource_labels = dict(ResourceType.choices)
    for key, amount in resources.items():
        attachment_details["resources"].append(
            {
                "key": key,
                "name": resource_labels.get(key, "未知资源"),
                "amount": amount,
            }
        )

    item_keys = list(items.keys() | bound_items.keys())
    if item_keys:
        from gameplay.utils.template_loader import get_item_templates_by_keys

        item_templates_map = get_item_templates_by_keys(item_keys)
    else:
        item_templates_map = {}
    for bucket, is_bound in ((items, False), (bound_items, True)):
        for item_key, quantity in bucket.items():
            item_template = item_templates_map.get(item_key)
            attachment_details["items"].append(
                {
                    "key": item_key,
                    "name": item_template.name if item_template else "未知物品",
                    "icon": item_template.icon if item_template else None,
                    "image": item_template.image if item_template else None,
                    "quantity": quantity,
                    "is_bound": is_bound,
                }
            )

    if raw_guest_return is not None:
        expires_at_raw = str(raw_guest_return.get("expires_at") or "").strip()
        expires_at_dt = parse_datetime(expires_at_raw) if expires_at_raw else None
        expires_at_display = (
            timezone.localtime(expires_at_dt).strftime("%Y-%m-%d %H:%M")
            if expires_at_dt is not None and not timezone.is_naive(expires_at_dt)
            else ""
        )
        destination = str(raw_guest_return.get("destination") or "").strip()
        destination_label = {"manor": "聚贤庄", "xiaoyao": "逍遥山庄"}.get(destination, "")
        skills = raw_guest_return.get("skills")
        is_expired = (
            bool(raw_guest_return.get("expired", False))
            or (expires_at_dt is not None and not timezone.is_naive(expires_at_dt) and expires_at_dt <= timezone.now())
        ) and not message.is_claimed
        attachment_details["guest_return"] = {
            "prisoner_id": int(raw_guest_return["prisoner_id"]),
            "guest_name": str(raw_guest_return.get("guest_name") or "门客"),
            "level": max(1, int(raw_guest_return.get("level", 1) or 1)),
            "rarity": str(raw_guest_return.get("rarity") or ""),
            "rarity_label": str(raw_guest_return.get("rarity_label") or ""),
            "skills": [str(name) for name in skills] if isinstance(skills, list) else [],
            "is_world_unique": bool(raw_guest_return.get("is_world_unique", False)),
            "expires_at_display": expires_at_display,
            "expired": is_expired,
            "destination_label": destination_label,
        }

    if raw_qiannv_guest is not None:
        attachment_details["qiannv_guest"] = {
            "role": str(raw_qiannv_guest["role"]),
            "template_key": str(raw_qiannv_guest.get("template_key") or ""),
            "guest_name": str(raw_qiannv_guest.get("guest_name") or "门客"),
            "rarity": str(raw_qiannv_guest.get("rarity") or ""),
            "rarity_label": str(raw_qiannv_guest.get("rarity_label") or ""),
        }

    if raw_hermit_guest is not None:
        expires_at_raw = str(raw_hermit_guest.get("expires_at") or "").strip()
        expires_at_dt = parse_datetime(expires_at_raw) if expires_at_raw else None
        expires_at_display = (
            timezone.localtime(expires_at_dt).strftime("%Y-%m-%d %H:%M")
            if expires_at_dt is not None and not timezone.is_naive(expires_at_dt)
            else ""
        )
        is_expired = (
            bool(raw_hermit_guest.get("expired", False))
            if message.is_claimed
            else message_hermit_guest_is_expired({"hermit_guest": raw_hermit_guest})
        )
        attachment_details["hermit_guest"] = {
            "template_key": str(raw_hermit_guest.get("template_key") or ""),
            "guest_name": str(raw_hermit_guest.get("guest_name") or "隐士"),
            "rarity": str(raw_hermit_guest.get("rarity") or "black"),
            "rarity_label": str(raw_hermit_guest.get("rarity_label") or "隐士"),
            "expires_at_display": expires_at_display,
            "expired": is_expired,
            "converted_to_gift": bool(raw_hermit_guest.get("converted_to_gift", False)),
        }

    return attachment_details


def _resolve_message_action_redirect(request: HttpRequest, default_url_name: str, **kwargs: Any) -> HttpResponse:
    default_url = reverse(default_url_name, kwargs=kwargs) if kwargs else reverse(default_url_name)
    next_url = safe_redirect_url(request, request.POST.get("next"), "")
    if next_url:
        return redirect(next_url)

    referer_url = safe_redirect_url(request, request.META.get("HTTP_REFERER"), "")
    if referer_url:
        return redirect(referer_url)

    return redirect(default_url)


def _messages_list_redirect() -> HttpResponse:
    return redirect("gameplay:messages")


def _message_deletion_feedback(result: MessageDeleteResult) -> str:
    deleted_count = result.deleted_count
    protected_count = result.protected_count
    if protected_count and deleted_count:
        return f"已删除 {deleted_count} 条消息，{protected_count} 条未领取附件消息已保留"
    if protected_count:
        return f"{protected_count} 条未领取附件消息已保留，领取附件后方可删除"
    return f"已删除 {deleted_count} 条消息"


def _message_deletion_response(
    request: HttpRequest,
    *,
    manor: Any,
    result: MessageDeleteResult,
    message_ids: list[int] | None = None,
) -> HttpResponse:
    if is_json_request(request):
        response_data: dict[str, Any] = {
            "deleted_count": result.deleted_count,
            "protected_count": result.protected_count,
            "unread_count": _safe_unread_message_count(manor),
        }
        if message_ids is not None:
            response_data["message_ids"] = list(message_ids)
        return json_success(**response_data)

    feedback = _message_deletion_feedback(result)
    if result.deleted_count > 0:
        messages.success(request, feedback)
    else:
        messages.info(request, feedback)
    return _messages_list_redirect()


def _run_selected_message_action(
    request: HttpRequest,
    *,
    action: Callable[[Any, list[int]], Any],
    success_message: str,
    empty_message: str,
) -> HttpResponse:
    manor = get_manor(request.user)
    raw_message_ids = request.POST.getlist("message_ids")
    is_json = is_json_request(request)
    if not raw_message_ids:
        if is_json:
            return json_success(message_ids=[], unread_count=_safe_unread_message_count(manor))
        messages.info(request, empty_message)
        return _messages_list_redirect()

    message_ids, error_message = _parse_selected_message_ids(raw_message_ids)
    if error_message is not None:
        return _invalid_message_ids_response(request, manor=manor, error_message=error_message)

    action(manor, message_ids)
    if is_json:
        return json_success(
            message_ids=message_ids,
            unread_count=_safe_unread_message_count(manor),
        )
    messages.success(request, success_message.format(count=len(message_ids)))
    return _messages_list_redirect()


def _claim_attachment_exception_response(
    request: HttpRequest,
    *,
    manor: Any,
    message_id: int,
    is_json: bool,
    exc: Exception,
    log_message: str | None = None,
    log_args: tuple[object, ...] = (),
) -> HttpResponse | None:
    unread_count = _safe_unread_message_count(manor)
    if is_json:
        return json_error_response_for_exception(
            exc,
            log_message=log_message,
            log_args=log_args,
            logger_instance=logger,
            message_id=message_id,
            unread_count=unread_count,
        )
    flash_view_error(
        request,
        exc,
        log_message=log_message,
        log_args=log_args,
        logger_instance=logger,
    )
    return None


def _format_claimed_summary(claimed_summary: dict[str, int]) -> tuple[str, list[dict[str, Any]]]:
    resource_labels = dict(ResourceType.choices)
    parts: list[str] = []
    claimed_payload: list[dict[str, Any]] = []

    # 收集所有物品 key，批量查询
    item_keys_to_lookup = list(
        {
            key[11:] if key.startswith("bound_item_") else key[5:]
            for key in claimed_summary
            if key.startswith(("item_", "bound_item_"))
        }
    )
    if item_keys_to_lookup:
        from gameplay.utils.template_loader import get_item_templates_by_keys

        item_templates_map = get_item_templates_by_keys(item_keys_to_lookup)
    else:
        item_templates_map = {}

    for key, value in claimed_summary.items():
        if key.startswith("guest_return_"):
            guest_label = key[13:] or "门客"
            parts.append(f"门客「{guest_label}」")
            claimed_payload.append({"kind": "guest_return", "key": key, "name": guest_label, "amount": value})
        elif key.startswith("qiannv_guest_"):
            guest_label = key[13:] or "门客"
            parts.append(f"门客「{guest_label}」")
            claimed_payload.append({"kind": "qiannv_guest", "key": key, "name": guest_label, "amount": value})
        elif key.startswith("hermit_guest_"):
            guest_label = key[13:] or "隐士"
            parts.append(f"隐士「{guest_label}」")
            claimed_payload.append({"kind": "hermit_guest", "key": key, "name": guest_label, "amount": value})
        elif key.startswith(("item_", "bound_item_")):
            is_bound = key.startswith("bound_item_")
            item_key = key[11:] if is_bound else key[5:]
            item_template = item_templates_map.get(item_key)
            item_name = item_template.name if item_template else "未知物品"
            binding_label = "（绑定）" if is_bound else ""
            parts.append(f"{item_name}{binding_label}×{value}")
            item_payload = {"kind": "item", "key": item_key, "name": item_name, "amount": value}
            if is_bound:
                item_payload["is_bound"] = True
            claimed_payload.append(item_payload)
        else:
            label = resource_labels.get(key, "未知资源")
            parts.append(f"{label}×{value}")
            claimed_payload.append({"kind": "resource", "key": key, "name": label, "amount": value})

    summary_text = "、".join(parts) if parts else "附件"
    return summary_text, claimed_payload


class MessageListView(LoginRequiredMixin, TemplateView):
    """消息列表页面"""

    template_name = "gameplay/messages.html"
    MESSAGES_PER_PAGE = UIConstants.MESSAGES_PER_PAGE

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """
        Render the message center where players manage battle/system messages.

        Adds the unread count to the template so the UI can display a
        contextual hint ("当前有 X 条未读通知").
        """
        context = super().get_context_data(**kwargs)
        manor = get_prepared_manor_for_read(
            self.request,
            project_fn=None,
            logger=logger,
            source="gameplay.views.messages",
        )
        context["manor"] = manor

        filters = _normalize_message_list_filters(self.request.GET)
        current_category = filters["category"]
        only_unread = filters["only_unread"]
        only_unclaimed = filters["only_unclaimed"]

        all_messages = _apply_message_list_filters(
            list_messages(manor),
            category=current_category,
            only_unread=only_unread,
            only_unclaimed=only_unclaimed,
        )
        paginator = Paginator(all_messages, self.MESSAGES_PER_PAGE)
        page_number: str | int = self.request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        filter_query_string = _build_messages_query_string(
            category=current_category,
            only_unread=only_unread,
            only_unclaimed=only_unclaimed,
        )
        list_query_string = _build_messages_query_string(
            category=current_category,
            only_unread=only_unread,
            only_unclaimed=only_unclaimed,
            page=page_obj.number,
        )
        category_tabs = [
            {
                "key": key,
                "label": label,
                "is_active": key == current_category,
                "query_string": _build_messages_query_string(
                    category=key,
                    only_unread=only_unread,
                    only_unclaimed=only_unclaimed,
                ),
            }
            for key, label in MESSAGE_FILTER_CATEGORIES
        ]
        unread_toggle_query = _build_messages_query_string(
            category=current_category,
            only_unread=not only_unread,
            only_unclaimed=only_unclaimed,
        )
        unclaimed_toggle_query = _build_messages_query_string(
            category=current_category,
            only_unread=only_unread,
            only_unclaimed=not only_unclaimed,
        )

        context["message_list"] = page_obj
        context["page_obj"] = page_obj
        context["unread_count"] = _safe_unread_message_count(manor)
        context["current_category"] = current_category
        context["only_unread"] = only_unread
        context["only_unclaimed"] = only_unclaimed
        context["category_tabs"] = category_tabs
        context["filter_query_string"] = filter_query_string
        context["list_query_string"] = list_query_string
        context["unread_toggle_query"] = unread_toggle_query
        context["unclaimed_toggle_query"] = unclaimed_toggle_query
        return context


@login_required
def view_message(request: HttpRequest, pk: int) -> HttpResponse:
    """
    显示消息详情页面

    对于战报消息，跳转到战报详情页；
    对于其他类型消息，显示完整的消息内容和附件信息。

    支持JSON请求：当请求头包含 Accept: application/json 或 X-Requested-With: XMLHttpRequest 时，
    返回JSON格式的响应，包含消息状态和最新的未读消息计数。
    """
    manor = get_manor(request.user)
    message = get_object_or_404(
        manor.messages,
        pk=pk,
    )

    is_json = is_json_request(request)

    was_unread = not message.is_read

    # 对于JSON请求，返回结构化的响应数据
    if is_json:
        response_data: dict[str, Any] = {
            "message_id": message.pk,
            "was_unread": was_unread,
            "unread_count": _safe_unread_message_count(manor),
        }

        if message.battle_report_id:
            response_data["redirect_url"] = reverse("battle:report_detail", kwargs={"pk": message.battle_report_id})

        return json_success(**response_data)

    # 战报消息跳转到战报详情
    if message.battle_report_id:
        return redirect("battle:report_detail", pk=message.battle_report_id)

    attachment_details = _build_attachment_details(message)
    list_filters = _normalize_message_list_filters(request.GET)
    back_query_string = _build_messages_query_string(
        category=list_filters["category"],
        only_unread=list_filters["only_unread"],
        only_unclaimed=list_filters["only_unclaimed"],
        page=list_filters["page"],
    )
    back_to_list_url = reverse("gameplay:messages")
    if back_query_string:
        back_to_list_url = f"{back_to_list_url}?{back_query_string}"

    context = {
        "message": message,
        "attachment_details": attachment_details,
        "scout_report": split_scout_report_details(kind=message.kind, title=message.title, body=message.body),
        "back_to_list_url": back_to_list_url,
    }

    return render(request, "gameplay/message_detail.html", context)


@login_required
@require_POST
@rate_limit_redirect("message_delete_selected", limit=30, window_seconds=60, redirect_url="gameplay:messages")
def delete_messages_view(request: HttpRequest) -> HttpResponse:
    """Delete only the messages that have been selected via checkboxes."""
    manor = get_manor(request.user)
    raw_message_ids = request.POST.getlist("message_ids")
    if not raw_message_ids:
        if is_json_request(request):
            return _message_deletion_response(
                request,
                manor=manor,
                result=MessageDeleteResult(deleted_count=0, protected_count=0),
                message_ids=[],
            )
        messages.info(request, "请先选择需要删除的消息")
        return _messages_list_redirect()

    message_ids, error_message = _parse_selected_message_ids(raw_message_ids)
    if error_message is not None:
        return _invalid_message_ids_response(request, manor=manor, error_message=error_message)

    result = delete_messages(manor, message_ids)
    return _message_deletion_response(request, manor=manor, result=result, message_ids=message_ids)


@login_required
@require_POST
@rate_limit_redirect("message_delete_read", limit=15, window_seconds=60, redirect_url="gameplay:messages")
def delete_read_messages_view(request: HttpRequest) -> HttpResponse:
    """删除所有已读消息，自动跳过未领取附件消息。"""
    manor = get_manor(request.user)
    result = delete_read_messages(manor)
    return _message_deletion_response(request, manor=manor, result=result)


@login_required
@require_POST
@rate_limit_redirect("message_delete_all", limit=15, window_seconds=60, redirect_url="gameplay:messages")
def delete_all_messages_view(request: HttpRequest) -> HttpResponse:
    """Handle the 'one click clear' button."""
    manor = get_manor(request.user)
    result = delete_all_messages(manor)
    return _message_deletion_response(request, manor=manor, result=result)


@login_required
@require_POST
@rate_limit_redirect("message_mark_read", limit=60, window_seconds=60, redirect_url="gameplay:messages")
def mark_messages_read_view(request: HttpRequest) -> HttpResponse:
    """Mark the selected messages as read without deleting them."""
    return _run_selected_message_action(
        request,
        action=mark_messages_read,
        success_message="已标记 {count} 条消息为已读",
        empty_message="请先选择需要标记的消息",
    )


@login_required
@require_POST
@rate_limit_redirect("message_mark_all_read", limit=15, window_seconds=60, redirect_url="gameplay:messages")
def mark_all_messages_read_view(request: HttpRequest) -> HttpResponse:
    """Mark every stored message as read."""
    manor = get_manor(request.user)
    mark_all_messages_read(manor)
    messages.success(request, "已全部标记为已读")
    return _messages_list_redirect()


@login_required
@require_POST
@rate_limit_redirect("message_claim_all", limit=15, window_seconds=60, redirect_url="gameplay:messages")
def claim_all_attachments_view(request: HttpRequest) -> HttpResponse:
    """一键领取全部未领取的消息附件。"""
    manor = get_manor(request.user)
    is_json = is_json_request(request)

    try:
        result = claim_all_message_attachments(manor)
    except DatabaseError as exc:
        unread_count = _safe_unread_message_count(manor)
        log_message = "Unexpected error in claim_all_attachments_view: manor_id=%s user_id=%s"
        log_args = (getattr(manor, "id", None), getattr(request.user, "id", None))
        if is_json:
            return json_error_response_for_exception(
                exc,
                log_message=log_message,
                log_args=log_args,
                logger_instance=logger,
                unread_count=unread_count,
            )
        flash_view_error(
            request,
            exc,
            log_message=log_message,
            log_args=log_args,
            logger_instance=logger,
        )
        return _messages_list_redirect()

    unread_count = _safe_unread_message_count(manor)
    if result.claimed_count > 0:
        summary_text, claimed_payload = _format_claimed_summary(result.claimed_summary)
    else:
        summary_text, claimed_payload = "", []

    if is_json:
        return json_success(
            claimed_count=result.claimed_count,
            failed_count=result.failed_count,
            summary=summary_text,
            claimed=claimed_payload,
            unread_count=unread_count,
        )

    if result.claimed_count == 0 and result.failed_count == 0:
        messages.info(request, "暂无可领取的附件")
    elif result.claimed_count > 0 and result.failed_count == 0:
        messages.success(request, f"已领取 {result.claimed_count} 条消息附件：{summary_text}")
    elif result.claimed_count > 0:
        reason = f"（{result.first_error}）" if result.first_error else ""
        messages.warning(
            request,
            f"已领取 {result.claimed_count} 条消息附件：{summary_text}；另有 {result.failed_count} 条未能领取{reason}",
        )
    else:
        messages.error(request, result.first_error or f"{result.failed_count} 条消息附件领取失败")
    return _messages_list_redirect()


@login_required
@require_POST
@rate_limit_redirect("message_claim_attachment", limit=40, window_seconds=60, redirect_url="gameplay:messages")
def claim_attachment_view(request: HttpRequest, pk: int) -> HttpResponse:
    """
    领取消息附件。

    将附件中的资源和道具发放到玩家账户。
    """
    manor = get_manor(request.user)
    message = get_object_or_404(
        manor.messages,
        pk=pk,
    )
    is_json = is_json_request(request)

    try:
        claimed_summary = claim_message_attachments(message)
        summary_text, claimed_payload = _format_claimed_summary(claimed_summary)
        unread_count = _safe_unread_message_count(manor)

        if is_json:
            return json_success(
                message_id=pk,
                summary=summary_text,
                claimed=claimed_payload,
                unread_count=unread_count,
            )

        messages.success(request, f"附件领取成功：{summary_text}")
    except GameError as exc:
        error_response = _claim_attachment_exception_response(
            request,
            manor=manor,
            message_id=pk,
            is_json=is_json,
            exc=exc,
        )
        if error_response is not None:
            return error_response
    except DatabaseError as exc:
        error_response = _claim_attachment_exception_response(
            request,
            manor=manor,
            message_id=pk,
            is_json=is_json,
            exc=exc,
            log_message="Unexpected error in claim_attachment_view: manor_id=%s user_id=%s message_id=%s",
            log_args=(
                getattr(manor, "id", None),
                getattr(request.user, "id", None),
                pk,
            ),
        )
        if error_response is not None:
            return error_response

    return _resolve_message_action_redirect(request, "gameplay:view_message", pk=pk)
