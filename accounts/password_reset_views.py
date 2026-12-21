"""Views for requesting and confirming email-verified password changes."""

from __future__ import annotations

import logging
from typing import cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.generic import View

from core.config import SECURITY
from core.utils.rate_limit import rate_limit_redirect

from .email_delivery import create_email_verification_delivery
from .email_providers import alternate_email_provider
from .email_quota import (
    EmailProviderUnavailable,
    EmailQuotaExceeded,
    EmailSendReservation,
    get_email_quota_status,
    reserve_email_send_slot,
)
from .forms import PasswordResetConfirmForm, PasswordResetRequestForm
from .login_throttle import LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS, clear_login_attempts, get_login_client_ip
from .models import EmailVerificationDelivery, User
from .password_reset import (
    build_password_reset_token,
    format_password_reset_ttl_label,
    is_password_reset_payload_valid_for_user,
    is_user_eligible_for_password_reset,
    password_reset_confirm_url,
    resolve_password_reset_token,
)
from .tasks import schedule_email_verification_delivery_after_commit
from .utils import invalidate_user_sessions

logger = logging.getLogger(__name__)

PASSWORD_RESET_EMAIL_WINDOW_SECONDS = SECURITY.REGISTRATION_RATE_WINDOW
PASSWORD_RESET_IP_LIMIT = max(1, int(getattr(settings, "PASSWORD_RESET_IP_LIMIT", 20)))
PASSWORD_RESET_EMAIL_LIMIT = max(1, int(getattr(settings, "PASSWORD_RESET_EMAIL_LIMIT", 10)))
PASSWORD_RESET_IP_WINDOW_SECONDS = max(1, int(getattr(settings, "PASSWORD_RESET_IP_WINDOW_SECONDS", 3600)))
PASSWORD_RESET_CONFIRM_IP_LIMIT = max(1, int(getattr(settings, "PASSWORD_RESET_CONFIRM_IP_LIMIT", 30)))

PASSWORD_RESET_MONTHLY_QUOTA_MESSAGE = "本月验证邮件额度已用尽，暂时无法发送密码修改邮件，请下月再试。"
PASSWORD_RESET_DAILY_QUOTA_MESSAGE = "今日验证邮件额度已用尽，暂时无法发送密码修改邮件，请明日再试。"
PASSWORD_RESET_PROVIDER_UNAVAILABLE_MESSAGE = "验证邮件服务暂时不可用，请稍后再试。"
PASSWORD_RESET_ERROR_MESSAGE = "系统繁忙，请稍后再试。"
PASSWORD_RESET_INELIGIBLE_MESSAGE = "当前账号暂无法通过邮箱修改密码，请确认账号正常且已绑定已验证邮箱。"


def _resolve_password_reset_ineligible_message(user: User | None) -> str:
    if user is None or not user.pk:
        return PASSWORD_RESET_INELIGIBLE_MESSAGE
    if not user.email or not user.email_verified:
        return "当前账号尚未绑定已验证邮箱，暂无法通过邮箱修改密码。"
    if not user.is_staff and not user.is_superuser:
        if hasattr(user, "is_currently_banned") and user.is_currently_banned():
            return "当前账号处于封禁状态，暂无法通过邮箱修改密码。"
    if not user.is_active:
        return "当前账号未激活或已停用，暂无法通过邮箱修改密码。"
    return "当前账号状态暂不支持通过邮箱修改密码，请联系管理员。"


def _password_reset_cooldown_seconds() -> int:
    return max(1, int(getattr(settings, "PASSWORD_RESET_COOLDOWN_SECONDS", 60)))


def _password_reset_cache_key(user_id: int) -> str:
    return f"password-reset:user:{user_id}"


def _password_reset_ip_identifier(request: HttpRequest) -> str:
    return f"ip:{get_login_client_ip(request)}"


def _password_reset_email_identifier(request: HttpRequest) -> str:
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        user_email = (getattr(user, "email", "") or "").strip().lower()
        if user_email:
            return f"email:{user_email}"
        return f"user:{user.pk}"
    email = (request.POST.get("email", "") or "").strip().lower()
    if email:
        return f"email:{email}"
    return f"missing-email:{get_login_client_ip(request)}"


def _password_reset_quota_message(status=None) -> str:
    resolved_status = get_email_quota_status() if status is None else status
    if resolved_status.monthly_exhausted:
        return PASSWORD_RESET_MONTHLY_QUOTA_MESSAGE
    if resolved_status.daily_exhausted:
        return PASSWORD_RESET_DAILY_QUOTA_MESSAGE
    if not resolved_status.provider_configured:
        return PASSWORD_RESET_PROVIDER_UNAVAILABLE_MESSAGE
    return PASSWORD_RESET_MONTHLY_QUOTA_MESSAGE


def _password_reset_quota_exception_message(exc: EmailQuotaExceeded) -> str:
    if exc.scope == "monthly":
        return PASSWORD_RESET_MONTHLY_QUOTA_MESSAGE
    return PASSWORD_RESET_DAILY_QUOTA_MESSAGE


def _claim_password_reset_cooldown(user_id: int) -> bool | None:
    try:
        return bool(
            cache.add(
                _password_reset_cache_key(user_id),
                "1",
                timeout=_password_reset_cooldown_seconds(),
            )
        )
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.error("Failed to claim password reset cooldown", exc_info=True)
        return None


def _release_password_reset_cooldown(user_id: int) -> None:
    try:
        cache.delete(_password_reset_cache_key(user_id))
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.error("Failed to release password reset cooldown", exc_info=True)


def _remember_provider(user: User, provider: str) -> None:
    if user.email_verification_last_provider == provider:
        return
    user.email_verification_last_provider = provider
    user.save(update_fields=("email_verification_last_provider",))


def _enqueue_password_reset_email(request: HttpRequest, target_user: User) -> None:
    """Atomically reserve email quota and enqueue one password-reset outbox row."""
    with transaction.atomic():
        reservation: EmailSendReservation = reserve_email_send_slot(
            preferred_provider=alternate_email_provider(target_user.email_verification_last_provider),
        )
        reset_token = build_password_reset_token(target_user)
        _remember_provider(target_user, reservation.provider)
        delivery = create_email_verification_delivery(
            user=target_user,
            reservation=reservation,
            verification_url=password_reset_confirm_url(request, reset_token),
            purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
        )
        schedule_email_verification_delivery_after_commit(delivery.id)


def _apply_sensitive_response_headers(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "no-store"
    # 必须使用 same-origin 而非 no-referrer：浏览器在 no-referrer 页面提交同源表单时
    # 会将 Origin 请求头降级为 null，触发 Django CSRF Origin 校验 403；
    # same-origin 同样对跨站外链完全隐藏 Referer，防止链接中的重置 token 泄露。
    response["Referrer-Policy"] = "same-origin"
    return response


@method_decorator(
    rate_limit_redirect(
        "password_reset_email",
        limit=PASSWORD_RESET_EMAIL_LIMIT,
        window_seconds=PASSWORD_RESET_EMAIL_WINDOW_SECONDS,
        key_func=_password_reset_email_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:password_reset_request")),
        error_message="该邮箱的密码修改请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
@method_decorator(
    rate_limit_redirect(
        "password_reset_ip",
        limit=PASSWORD_RESET_IP_LIMIT,
        window_seconds=PASSWORD_RESET_IP_WINDOW_SECONDS,
        key_func=_password_reset_ip_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:password_reset_request")),
        error_message="密码修改邮件请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
class PasswordResetRequestView(View):
    template_name = "accounts/password_reset_request.html"

    def _render(
        self,
        request: HttpRequest,
        *,
        form: PasswordResetRequestForm | None = None,
        status: int = 200,
        **extra_context: object,
    ) -> HttpResponse:
        is_authenticated = bool(request.user.is_authenticated)
        current_user = cast(User, request.user) if is_authenticated else None
        can_reset_current = is_user_eligible_for_password_reset(current_user) if current_user is not None else False
        context: dict[str, object] = {
            "is_authenticated_flow": is_authenticated,
            "cooldown_seconds": _password_reset_cooldown_seconds(),
            "reset_ttl_label": format_password_reset_ttl_label(),
            "can_reset_current_account": can_reset_current,
            "ineligible_message": (
                ""
                if (not is_authenticated or can_reset_current)
                else _resolve_password_reset_ineligible_message(current_user)
            ),
            "current_account_email": (current_user.email if current_user is not None else None),
            "form": form if form is not None else PasswordResetRequestForm(),
        }
        context.update(extra_context)
        return render(request, self.template_name, context, status=status)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._render(request)

    def post(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated:
            return self._handle_authenticated_post(request)
        return self._handle_anonymous_post(request)

    def _handle_authenticated_post(self, request: HttpRequest) -> HttpResponse:
        user_pk = request.user.pk
        if user_pk is None:
            return self._render(
                request,
                can_reset_current_account=False,
                request_error=PASSWORD_RESET_INELIGIBLE_MESSAGE,
                status=400,
            )
        try:
            current_user = User.objects.filter(pk=user_pk).first()
        except DatabaseError:
            logger.error("Failed to load authenticated user for password reset", exc_info=True)
            return self._render(request, request_error=PASSWORD_RESET_ERROR_MESSAGE, status=503)

        if not is_user_eligible_for_password_reset(current_user):
            return self._render(
                request,
                can_reset_current_account=False,
                ineligible_message=_resolve_password_reset_ineligible_message(current_user),
                request_error=_resolve_password_reset_ineligible_message(current_user),
                status=400,
            )
        assert current_user is not None

        quota_status = get_email_quota_status()
        if quota_status.exhausted:
            return self._render(
                request,
                request_quota_exhausted=True,
                request_quota_message=_password_reset_quota_message(quota_status),
            )

        cooldown_claimed = _claim_password_reset_cooldown(int(current_user.pk))
        if cooldown_claimed is None:
            return self._render(request, request_error=PASSWORD_RESET_ERROR_MESSAGE, status=503)
        if not cooldown_claimed:
            return self._render(
                request,
                request_error="密码修改验证邮件刚刚发送过，请稍后再试。",
            )

        try:
            _enqueue_password_reset_email(request, current_user)
        except EmailQuotaExceeded as exc:
            _release_password_reset_cooldown(int(current_user.pk))
            return self._render(
                request,
                request_quota_exhausted=True,
                request_quota_message=_password_reset_quota_exception_message(exc),
            )
        except EmailProviderUnavailable:
            _release_password_reset_cooldown(int(current_user.pk))
            return self._render(
                request,
                request_error=PASSWORD_RESET_PROVIDER_UNAVAILABLE_MESSAGE,
                status=503,
            )
        except (DatabaseError, ValueError):
            _release_password_reset_cooldown(int(current_user.pk))
            logger.error("Failed to enqueue password reset email for authenticated user", exc_info=True)
            return self._render(request, request_error=PASSWORD_RESET_ERROR_MESSAGE, status=503)

        return self._render(
            request,
            request_submitted=True,
            current_account_email=current_user.email,
        )

    def _handle_anonymous_post(self, request: HttpRequest) -> HttpResponse:
        form = PasswordResetRequestForm(request.POST)
        if not form.is_valid():
            return self._render(request, form=form)

        quota_status = get_email_quota_status()
        if quota_status.exhausted:
            return self._render(
                request,
                form=PasswordResetRequestForm(),
                request_quota_exhausted=True,
                request_quota_message=_password_reset_quota_message(quota_status),
            )

        email = form.cleaned_data["email"]
        try:
            target_user = User.objects.filter(
                email__iexact=email,
                is_active=True,
                email_verified=True,
            ).first()
        except DatabaseError:
            logger.error("Failed to look up password reset target user", exc_info=True)
            return self._render(request, form=form, request_error=PASSWORD_RESET_ERROR_MESSAGE, status=503)

        if target_user is not None and is_user_eligible_for_password_reset(target_user):
            cooldown_claimed = _claim_password_reset_cooldown(int(target_user.pk))
            if cooldown_claimed is None:
                return self._render(request, form=form, request_error=PASSWORD_RESET_ERROR_MESSAGE, status=503)

            if cooldown_claimed:
                try:
                    _enqueue_password_reset_email(request, target_user)
                except EmailQuotaExceeded as exc:
                    _release_password_reset_cooldown(int(target_user.pk))
                    return self._render(
                        request,
                        form=PasswordResetRequestForm(),
                        request_quota_exhausted=True,
                        request_quota_message=_password_reset_quota_exception_message(exc),
                    )
                except EmailProviderUnavailable:
                    _release_password_reset_cooldown(int(target_user.pk))
                    return self._render(
                        request,
                        form=form,
                        request_error=PASSWORD_RESET_PROVIDER_UNAVAILABLE_MESSAGE,
                        status=503,
                    )
                except (DatabaseError, ValueError):
                    _release_password_reset_cooldown(int(target_user.pk))
                    logger.error("Failed to enqueue password reset email", exc_info=True)
                    return self._render(
                        request,
                        form=form,
                        request_error=PASSWORD_RESET_ERROR_MESSAGE,
                        status=503,
                    )

        return self._render(
            request,
            form=PasswordResetRequestForm(),
            request_submitted=True,
        )


@method_decorator(
    rate_limit_redirect(
        "password_reset_confirm_ip",
        limit=PASSWORD_RESET_CONFIRM_IP_LIMIT,
        window_seconds=PASSWORD_RESET_IP_WINDOW_SECONDS,
        key_func=_password_reset_ip_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:password_reset_request")),
        error_message="密码修改请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
class PasswordResetConfirmView(View):
    template_name = "accounts/password_reset_confirm.html"

    def _render_invalid(self, request: HttpRequest) -> HttpResponse:
        response = render(
            request,
            self.template_name,
            {
                "validlink": False,
                "reset_ttl_label": format_password_reset_ttl_label(),
            },
            status=400,
        )
        return _apply_sensitive_response_headers(response)

    def _render_form(
        self,
        request: HttpRequest,
        *,
        target_user: User,
        form: PasswordResetConfirmForm,
        token: str,
        status: int = 200,
        confirm_error: str = "",
    ) -> HttpResponse:
        response = render(
            request,
            self.template_name,
            {
                "validlink": True,
                "target_username": target_user.username,
                "reset_token": token,
                "form": form,
                "confirm_error": confirm_error,
                "reset_ttl_label": format_password_reset_ttl_label(),
            },
            status=status,
        )
        return _apply_sensitive_response_headers(response)

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        resolved = resolve_password_reset_token(token)
        if resolved is None:
            return self._render_invalid(request)
        target_user, _payload = resolved
        return self._render_form(
            request,
            target_user=target_user,
            form=PasswordResetConfirmForm(target_user),
            token=token,
        )

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        resolved = resolve_password_reset_token(token)
        if resolved is None:
            return self._render_invalid(request)
        target_user, payload = resolved

        form = PasswordResetConfirmForm(target_user, request.POST)
        if not form.is_valid():
            return self._render_form(
                request,
                target_user=target_user,
                form=form,
                token=token,
            )

        new_password = form.cleaned_data["new_password1"]
        try:
            with transaction.atomic():
                locked_user = User.objects.select_for_update().filter(pk=target_user.pk).first()
                if not is_password_reset_payload_valid_for_user(payload, locked_user):
                    return self._render_invalid(request)
                assert locked_user is not None

                locked_user.set_password(new_password)
                locked_user.save(update_fields=("password",))
                EmailVerificationDelivery.objects.filter(
                    user_id=locked_user.pk,
                    purpose=EmailVerificationDelivery.Purpose.PASSWORD_RESET,
                    status__in=(
                        EmailVerificationDelivery.Status.PENDING,
                        EmailVerificationDelivery.Status.RETRY,
                    ),
                ).update(
                    status=EmailVerificationDelivery.Status.FAILED,
                    next_attempt_at=None,
                    lease_until=None,
                    last_error_code="password_already_changed",
                    last_error="user password was already changed",
                    updated_at=timezone.now(),
                )
        except DatabaseError:
            logger.error("Failed to save new password during email password reset", exc_info=True)
            return self._render_form(
                request,
                target_user=target_user,
                form=form,
                token=token,
                status=503,
                confirm_error=PASSWORD_RESET_ERROR_MESSAGE,
            )

        clear_login_attempts(request, locked_user.username, clear_ip=False)
        invalidate_user_sessions(int(locked_user.pk))

        if request.user.is_authenticated and request.user.pk == locked_user.pk:
            logout(request)
            messages.success(request, "密码修改成功，请使用新密码重新登录。")
            return _apply_sensitive_response_headers(redirect("accounts:login"))

        if request.user.is_authenticated:
            messages.success(request, f"账号「{locked_user.username}」的密码已修改成功。")
            return _apply_sensitive_response_headers(redirect("home"))

        messages.success(request, "密码修改成功，请使用新密码登录。")
        return _apply_sensitive_response_headers(redirect("accounts:login"))
