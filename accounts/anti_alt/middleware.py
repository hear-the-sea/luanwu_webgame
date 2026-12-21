"""Middleware for persistent device cookie issuance, ban enforcement, and throttled telemetry."""

from __future__ import annotations

import logging
from typing import Callable

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.html import format_html

from accounts.models import AccountSanction, User
from accounts.utils import invalidate_user_sessions
from core.utils.http import is_json_request
from core.utils.infrastructure import DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS

from .sanctions import expire_due_temporary_ban, format_ban_message
from .telemetry import attach_device_cookie, get_request_device_context, record_throttled_active_slice

logger = logging.getLogger(__name__)


def _is_static_or_media_path(path: str) -> bool:
    static_url = getattr(settings, "STATIC_URL", None)
    if static_url and path.startswith(static_url):
        return True
    media_url = getattr(settings, "MEDIA_URL", None)
    if media_url and path.startswith(media_url):
        return True
    return path in {"/favicon.ico", "/sw.js"}


def _is_health_check_path(path: str) -> bool:
    return path == "/health" or path.startswith("/health/")


def _is_appeal_path(path: str) -> bool:
    return path == "/accounts/appeal" or path.startswith("/accounts/appeal/")


def _resolve_latest_active_ban_sanction_id(user: User) -> int | None:
    try:
        return (
            AccountSanction.objects.filter(
                user_id=user.pk,
                status=AccountSanction.Status.ACTIVE,
                action_type__in=(
                    AccountSanction.ActionType.ALT_BAN,
                    AccountSanction.ActionType.MAIN_TEMP_BAN,
                    AccountSanction.ActionType.MANUAL_BAN,
                ),
            )
            .order_by("-starts_at", "-id")
            .values_list("pk", flat=True)
            .first()
        )
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to resolve active ban sanction id for user %s", user.pk, exc_info=True)
        return None


def _build_appeal_link(user: User, sanction_id: int | None) -> str:
    from .appeals import issue_appeal_token

    token = issue_appeal_token(int(user.pk), sanction_id=sanction_id)
    return f"{reverse('accounts:appeal')}?token={token}"


def _is_client_telemetry_post(request: HttpRequest, path: str) -> bool:
    return request.method == "POST" and path == "/accounts/telemetry/client/"


def _is_prefetch_or_ajax(request: HttpRequest) -> bool:
    if request.META.get("HTTP_X_NAV_PREFETCH") == "1":
        return True
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return True
    return is_json_request(request) or "/api/" in str(getattr(request, "path", "") or "")


class AntiAltGuardMiddleware:
    """Enforce active account bans, maintain signed device cookies, and capture throttled slices."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def _build_banned_response(
        self,
        request: HttpRequest,
        message_text: str,
        *,
        sanction_id: int | None = None,
        appeal_url: str = "",
    ) -> HttpResponse:
        path = str(getattr(request, "path", "") or "")
        if is_json_request(request) or "/api/" in path:
            payload: dict[str, object] = {"ok": False, "error": message_text}
            if sanction_id is not None:
                payload["sanction_id"] = int(sanction_id)
            if appeal_url:
                payload["appeal_url"] = appeal_url
            return JsonResponse(payload, status=403)
        try:
            if sanction_id is not None and appeal_url:
                messages.error(
                    request,
                    format_html(
                        '{}（处罚单号 #{}）<a href="{}" class="underline">点击提交自助申诉</a>。',
                        message_text,
                        int(sanction_id),
                        appeal_url,
                    ),
                )
            elif appeal_url:
                messages.error(
                    request,
                    format_html(
                        '{} <a href="{}" class="underline">点击提交自助申诉</a>。',
                        message_text,
                        appeal_url,
                    ),
                )
            else:
                messages.error(request, message_text)
        except Exception:
            logger.debug("Could not attach ban flash message", exc_info=True)
        return redirect("accounts:login")

    def _deliver_pending_warning_notice(self, request: HttpRequest, user: User) -> None:
        if request.method != "GET" or _is_prefetch_or_ajax(request):
            return
        pending_notice = str(getattr(user, "anti_alt_pending_notice", "") or "").strip()
        if not pending_notice:
            return
        try:
            updated = (
                User.objects.filter(pk=user.pk).exclude(anti_alt_pending_notice="").update(anti_alt_pending_notice="")
            )
            if updated:
                user.anti_alt_pending_notice = ""
                messages.warning(request, pending_notice)
        except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning("Failed to deliver pending anti-alt notice for user %s", user.pk, exc_info=True)
        except Exception:
            logger.debug("Could not deliver pending anti-alt flash notice", exc_info=True)

    def __call__(self, request: HttpRequest) -> HttpResponse:
        path = str(getattr(request, "path", "") or "")
        if _is_static_or_media_path(path) or _is_health_check_path(path):
            return self.get_response(request)

        # Ensure a signed device context is ready for auth views and telemetry.
        get_request_device_context(request)

        user = getattr(request, "user", None)
        if (
            user is not None
            and getattr(user, "is_authenticated", False)
            and not getattr(user, "is_staff", False)
            and not getattr(user, "is_superuser", False)
        ):
            if hasattr(user, "has_expired_temporary_ban") and user.has_expired_temporary_ban():
                try:
                    expire_due_temporary_ban(user)
                except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                    logger.warning("Failed to lazily expire temporary ban for user %s", user.pk, exc_info=True)

            if hasattr(user, "is_currently_banned") and user.is_currently_banned():
                if _is_appeal_path(path):
                    response = self.get_response(request)
                    new_token = getattr(request, "_anti_alt_new_device_token", None)
                    if new_token:
                        attach_device_cookie(response, new_token)
                    return response
                ban_message = format_ban_message(user)
                sanction_id = _resolve_latest_active_ban_sanction_id(user)
                appeal_url = _build_appeal_link(user, sanction_id)
                user_id = int(user.pk)
                logout(request)
                invalidate_user_sessions(user_id)
                response = self._build_banned_response(
                    request,
                    ban_message,
                    sanction_id=sanction_id,
                    appeal_url=appeal_url,
                )
                new_token = getattr(request, "_anti_alt_new_device_token", None)
                if new_token:
                    attach_device_cookie(response, new_token)
                return response

            self._deliver_pending_warning_notice(request, user)
            if not _is_client_telemetry_post(request, path):
                record_throttled_active_slice(request, user)

        response = self.get_response(request)
        new_token = getattr(request, "_anti_alt_new_device_token", None)
        if new_token:
            attach_device_cookie(response, new_token)
        return response
