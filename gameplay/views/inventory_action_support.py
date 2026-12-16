"""
仓库视图动作支持：错误映射、成功消息契约与请求参数归一化
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from django.contrib import messages
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect

from core.exceptions import GameError
from core.utils import json_error, json_success, safe_positive_int, sanitize_error_message
from core.utils.view_error_mapping import action_error_response


def parse_positive_quantity(raw_quantity: str | None, default: int = 1) -> int | None:
    """Parse quantity from user input, allowing empty to fall back to default."""
    if raw_quantity is None or raw_quantity == "":
        return default
    return safe_positive_int(raw_quantity, default=None)


def resolve_target_guest_item_action(item: Any) -> str | None:
    payload = item.template.effect_payload
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise AssertionError(f"invalid inventory target-guest item effect_payload: {payload!r}")
    action = payload.get("action")
    if action is None:
        return None
    if not isinstance(action, str):
        raise AssertionError(f"invalid inventory target-guest item action: {action!r}")
    return action.strip() or None


def normalize_inventory_success_message(raw_value: object, *, contract_name: str) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return raw_value.strip()


def build_inventory_use_success_message(payload: Mapping[str, Any], *, item_name: str) -> str:
    if "_primary_message" in payload:
        summary = normalize_inventory_success_message(
            payload["_primary_message"],
            contract_name="inventory use_item primary success message",
        )
    elif "_message" in payload:
        summary = normalize_inventory_success_message(
            payload["_message"],
            contract_name="inventory use_item success message",
        )
    else:
        summary = "效果已生效"
    if "\n" in summary:
        return f"{item_name} 使用成功：\n{summary}"
    return f"{item_name} 使用成功：{summary}"


def build_inventory_use_extra_messages(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_extra = payload.get("_extra_messages")
    if raw_extra is None:
        return []
    if not isinstance(raw_extra, list | tuple):
        raise AssertionError(f"invalid inventory use_item extra messages: {raw_extra!r}")
    normalized: list[dict[str, str]] = []
    for entry in raw_extra:
        if isinstance(entry, str):
            text = normalize_inventory_success_message(
                entry,
                contract_name="inventory use_item extra message",
            )
            normalized.append({"message": text})
            continue
        if not isinstance(entry, Mapping):
            raise AssertionError(f"invalid inventory use_item extra message entry: {entry!r}")
        text = normalize_inventory_success_message(
            entry.get("message"),
            contract_name="inventory use_item extra message",
        )
        item: dict[str, str] = {"message": text}
        raw_title = entry.get("title")
        if raw_title is not None:
            if not isinstance(raw_title, str):
                raise AssertionError(f"invalid inventory use_item extra message title: {raw_title!r}")
            title = raw_title.strip()
            if title:
                item["title"] = title
        normalized.append(item)
    return normalized


def inventory_error_response(
    request: HttpRequest,
    is_ajax: bool,
    error: str,
    redirect_url: str = "gameplay:warehouse",
    *,
    status: int = 400,
) -> HttpResponse:
    if is_ajax:
        return json_error(error, status=status)
    messages.error(request, error)
    return redirect(redirect_url)


def known_inventory_error_response(
    request: HttpRequest,
    is_ajax: bool,
    exc: GameError,
    *,
    redirect_url: str = "gameplay:warehouse",
) -> HttpResponse:
    return inventory_error_response(request, is_ajax, sanitize_error_message(exc), redirect_url=redirect_url)


def unexpected_inventory_error_response(
    request: HttpRequest,
    exc: DatabaseError,
    *,
    is_ajax: bool,
    redirect_url: str,
    log_message: str,
    log_args: tuple[object, ...],
    logger_instance: logging.Logger,
) -> HttpResponse:
    return action_error_response(
        request,
        exc,
        is_ajax=is_ajax,
        redirect_to=redirect_url,
        fallback_status=500,
        log_message=log_message,
        log_args=log_args,
        logger_instance=logger_instance,
    )


def success_response(
    request: HttpRequest,
    *,
    is_ajax: bool,
    message: str,
    redirect_url: str = "gameplay:warehouse",
    extra_data: Mapping[str, Any] | None = None,
    extra_messages: Sequence[Mapping[str, str]] | None = None,
) -> HttpResponse:
    extra_message_list = [dict(entry) for entry in extra_messages] if extra_messages else []
    if is_ajax:
        payload_data = dict(extra_data) if extra_data else {}
        if extra_message_list:
            payload_data["extra_messages"] = extra_message_list
        return json_success(message=message, **payload_data)
    messages.success(request, message)
    for entry in extra_message_list:
        title = entry.get("title", "").strip()
        body = entry["message"]
        messages.success(request, f"【{title}】\n{body}" if title else body)
    return redirect(redirect_url)
