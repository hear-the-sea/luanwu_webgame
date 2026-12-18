from __future__ import annotations

import logging
from typing import cast
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView as DjangoLoginView
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import CreateView, TemplateView, View

from core.config import SECURITY
from core.utils.rate_limit import rate_limit_redirect
from gameplay.models import Manor
from gameplay.services.manor.core import ManorNameConflictError

from .anti_alt.email_policy import canonicalize_email
from .anti_alt.sanctions import format_ban_message
from .anti_alt.telemetry import (
    device_has_reached_registration_limit,
    extract_user_agent,
    get_request_device_context,
    is_monitored_real_user,
    parse_client_fp_payload,
    record_access_event,
)
from .backends import resolve_login_throttle_username
from .email_delivery import create_email_verification_delivery
from .email_providers import EMAIL_PROVIDER_RESEND, alternate_email_provider
from .email_quota import (
    EmailProviderUnavailable,
    EmailQuotaExceeded,
    EmailSendReservation,
    get_email_quota_status,
    is_email_send_quota_exhausted,
    reserve_email_send_slot,
)
from .email_verification import (
    build_email_verification_resend_token,
    build_email_verification_token,
    get_user_from_email_verification_resend_token,
    get_user_from_email_verification_token,
    verification_url,
)
from .forms import EmailVerificationRecoveryForm, LoginForm, SignUpForm
from .login_throttle import (
    LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS,
    check_login_attempts,
    clear_login_attempts,
    get_login_client_ip,
    record_failed_attempt,
)
from .models import User, UserAccessEvent
from .register_runtime import apply_registration_integrity_errors, prepare_signup_user, save_signup_user
from .tasks import schedule_email_verification_delivery_after_commit

# 从 core.config 导入配置
REGISTRATION_IP_LIMIT = SECURITY.REGISTRATION_IP_LIMIT
REGISTRATION_EMAIL_LIMIT = SECURITY.REGISTRATION_EMAIL_LIMIT
REGISTRATION_RATE_WINDOW = SECURITY.REGISTRATION_RATE_WINDOW
EMAIL_QUOTA_EXHAUSTED_MESSAGE = "本月注册验证邮件额度已用尽，注册暂时关闭，请下月再试。"
EMAIL_DAILY_QUOTA_EXHAUSTED_MESSAGE = "今日验证邮件额度已用尽，注册暂时关闭，请明日再试。"
EMAIL_PROVIDER_UNAVAILABLE_MESSAGE = "验证邮件服务暂时不可用，请稍后再试。"
EMAIL_VERIFICATION_RESEND_COOLDOWN_MESSAGE = "验证邮件刚刚发送过，请稍后再试。"
EMAIL_VERIFICATION_RECOVERY_ERROR_MESSAGE = "系统繁忙，请稍后再试。"
EMAIL_VERIFICATION_RECOVERY_QUOTA_MESSAGE = "本月验证邮件额度已用尽，暂时无法发送，请下月再试。"
EMAIL_VERIFICATION_RESEND_QUOTA_MESSAGE = "本月注册验证邮件额度已用尽，暂时无法重新发送，请下月再试。"
EMAIL_VERIFICATION_RESEND_SESSION_KEY = "pending_email_verification_user_id"
EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS = max(
    1,
    int(getattr(settings, "EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS", 60)),
)
EMAIL_VERIFICATION_RESEND_IP_LIMIT = max(
    1,
    int(getattr(settings, "EMAIL_VERIFICATION_RESEND_IP_LIMIT", 20)),
)
EMAIL_VERIFICATION_RECOVERY_EMAIL_LIMIT = max(
    1,
    int(getattr(settings, "EMAIL_VERIFICATION_RECOVERY_EMAIL_LIMIT", 10)),
)
EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS = max(
    1,
    int(getattr(settings, "EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS", 3600)),
)
logger = logging.getLogger(__name__)


def _get_client_ip(request) -> str:
    return get_login_client_ip(request)


class LoginView(DjangoLoginView):
    form_class = LoginForm
    template_name = "registration/login.html"
    redirect_authenticated_user = True

    @method_decorator(sensitive_post_parameters())
    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        """已登录用户直接跳回目标页，未登录用户检查限流锁定"""
        if self.redirect_authenticated_user and request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)
        username_hint = None
        if request.method == "POST":
            username_hint = resolve_login_throttle_username(request.POST.get("username", ""))
        is_locked, _remaining = check_login_attempts(request, username_hint)
        if is_locked:
            # 安全修复：使用模糊的提示信息，不泄露精确的锁定时间
            messages.error(request, "登录尝试次数过多，请稍后再试")
            return render(request, self.template_name, {"form": self.form_class()})
        return super().dispatch(request, *args, **kwargs)

    def get_redirect_url(self):
        redirect_to = super().get_redirect_url()
        if redirect_to and urlsplit(redirect_to).path == self.request.path:
            return ""
        return redirect_to

    def form_valid(self, form):
        # 登录成功只清理用户名桶；IP 桶保留共享出口上的整体攻击信号。
        user = form.get_user()
        raw_identifier = getattr(user, "username", "") or form.cleaned_data.get("username", "")
        throttle_username = resolve_login_throttle_username(raw_identifier)
        clear_login_attempts(self.request, throttle_username, clear_ip=False)
        messages.success(self.request, "欢迎回来，领主大人！")
        return super().form_valid(form)

    def form_invalid(self, form):
        non_field_errors = form.errors.get("__all__")
        if non_field_errors is not None:
            for error in non_field_errors.as_data():
                if getattr(error, "code", None) == "account_banned":
                    messages.error(self.request, str(error.message))
                    return super().form_invalid(form)

        # 登录失败，记录尝试次数（基于 IP + 用户名双重限制）
        raw_identifier = form.cleaned_data.get("username") or self.request.POST.get("username", "")
        throttle_username = resolve_login_throttle_username(raw_identifier)
        record_failed_attempt(self.request, throttle_username)
        is_locked, _remaining = check_login_attempts(self.request, throttle_username)
        if not is_locked:
            messages.warning(self.request, "用户名或密码错误，请重试")
        else:
            # 安全修复：使用模糊的提示信息
            messages.error(self.request, "登录尝试次数过多，请稍后再试")
        return super().form_invalid(form)


def _registration_email_identifier(request) -> str:
    email = canonicalize_email(request.POST.get("email", ""))
    if email:
        return f"email:{email}"
    username = (request.POST.get("username", "") or "").strip().lower()
    return f"missing-email:{username or 'anonymous'}"


def _email_verification_recovery_identifier(request) -> str:
    email = (request.POST.get("email", "") or "").strip().lower()
    if email:
        return f"email:{email}"
    return f"missing-email:{_get_client_ip(request)}"


def _get_pending_email_verification_user(request, *, token: str | None = None) -> User | None:
    if token:
        token_user = get_user_from_email_verification_resend_token(token)
        if token_user is not None and not token_user.is_active and not token_user.email_verified:
            return token_user

    raw_user_id = request.session.get(EMAIL_VERIFICATION_RESEND_SESSION_KEY)
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        user_id = 0

    if user_id > 0:
        pending_user = User.objects.filter(
            pk=user_id,
            is_active=False,
            email_verified=False,
        ).first()
        if pending_user is not None:
            return pending_user

    return None


def _email_verification_pending_context(user: User, **extra) -> dict[str, object]:
    context: dict[str, object] = {
        "email": user.email,
        "resend_available": True,
        "resend_cooldown_seconds": EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS,
    }
    context.update(extra)
    return context


def _email_verification_resend_cache_key(user_id: int) -> str:
    return f"email-verification-resend:user:{user_id}"


_DEFAULT_IS_EMAIL_SEND_QUOTA_EXHAUSTED = is_email_send_quota_exhausted


def _email_quota_message(*, registration: bool = False, status=None) -> str:
    resolved_status = get_email_quota_status() if status is None else status
    if resolved_status.monthly_exhausted:
        return EMAIL_QUOTA_EXHAUSTED_MESSAGE if registration else "本月验证邮件额度已用尽，请下月再试。"
    if resolved_status.daily_exhausted:
        return EMAIL_DAILY_QUOTA_EXHAUSTED_MESSAGE if registration else "今日验证邮件额度已用尽，请明日再试。"
    if not resolved_status.provider_configured:
        return EMAIL_PROVIDER_UNAVAILABLE_MESSAGE
    return EMAIL_QUOTA_EXHAUSTED_MESSAGE if registration else "本月验证邮件额度已用尽，请下月再试。"


def _resolve_email_quota_state(*, registration: bool = False) -> tuple[bool, str]:
    """在单次配额查询内同时得到耗尽状态与提示文案，同时兼容测试对 is_email_send_quota_exhausted 的补丁。"""
    if is_email_send_quota_exhausted is not _DEFAULT_IS_EMAIL_SEND_QUOTA_EXHAUSTED:
        exhausted = bool(is_email_send_quota_exhausted())
        message = _email_quota_message(registration=registration) if exhausted else ""
        return exhausted, message
    status = get_email_quota_status()
    return status.exhausted, _email_quota_message(registration=registration, status=status)


def _email_quota_exception_message(
    exc: EmailQuotaExceeded,
    *,
    registration: bool = False,
    recovery: bool = False,
) -> str:
    if exc.scope == "monthly":
        if registration:
            return EMAIL_QUOTA_EXHAUSTED_MESSAGE
        if recovery:
            return EMAIL_VERIFICATION_RECOVERY_QUOTA_MESSAGE
        return EMAIL_VERIFICATION_RESEND_QUOTA_MESSAGE
    if registration:
        return EMAIL_DAILY_QUOTA_EXHAUSTED_MESSAGE
    if recovery:
        return "今日验证邮件额度已用尽，暂时无法发送，请明日再试。"
    return "今日注册验证邮件额度已用尽，暂时无法重新发送，请明日再试。"


def _remember_email_verification_provider(user: User, provider: str) -> None:
    if user.email_verification_last_provider == provider:
        return
    user.email_verification_last_provider = provider
    user.save(update_fields=("email_verification_last_provider",))


def _preferred_email_provider_for_resend(user: User) -> str:
    return alternate_email_provider(user.email_verification_last_provider)


def _claim_email_verification_resend_cooldown(user_id: int) -> bool | None:
    try:
        return bool(
            cache.add(
                _email_verification_resend_cache_key(user_id),
                "1",
                timeout=EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS,
            )
        )
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.error("Failed to claim email verification resend cooldown", exc_info=True)
        return None


def _release_email_verification_resend_cooldown(user_id: int) -> None:
    try:
        cache.delete(_email_verification_resend_cache_key(user_id))
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.error("Failed to release email verification resend cooldown", exc_info=True)


def _client_ip_rate_limit_identifier(request) -> str:
    """始终按客户端 IP 生成限流桶标识，避免已登录态回退到 user.pk 绕过 IP 限流。"""
    return f"ip:{_get_client_ip(request)}"


@method_decorator(
    rate_limit_redirect(
        "registration_ip",
        limit=REGISTRATION_IP_LIMIT,
        window_seconds=REGISTRATION_RATE_WINDOW,
        key_func=_client_ip_rate_limit_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:register")),
        error_message="当前网络的注册请求过于频繁，请稍后再试",
    ),
    name="_rate_limited_dispatch",
)
@method_decorator(
    rate_limit_redirect(
        "registration_email",
        limit=REGISTRATION_EMAIL_LIMIT,
        window_seconds=REGISTRATION_RATE_WINDOW,
        key_func=_registration_email_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:register")),
        error_message="该邮箱的注册请求过于频繁，请稍后再试",
    ),
    name="_rate_limited_dispatch",
)
class RegisterView(CreateView):
    model = User
    form_class = SignUpForm
    template_name = "accounts/register.html"
    success_url = reverse_lazy("home")

    def dispatch(self, request, *args, **kwargs):
        if not settings.REGISTRATION_RATE_LIMIT_ENABLED:
            return super().dispatch(request, *args, **kwargs)
        return self._rate_limited_dispatch(request, *args, **kwargs)

    def _rate_limited_dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        exhausted, quota_message = _resolve_email_quota_state(registration=True)
        context["registration_email_quota_exhausted"] = exhausted
        context["registration_email_quota_message"] = quota_message
        return context

    def form_valid(self, form):
        exhausted, quota_message = _resolve_email_quota_state(registration=True)
        if exhausted:
            form.add_error(None, quota_message)
            return self.form_invalid(form)

        device_token_hash, has_device_cookie = get_request_device_context(self.request)
        fp_payload = parse_client_fp_payload(
            self.request.POST.get("_client_fp"),
            user_agent=extract_user_agent(self.request),
        )
        if getattr(settings, "ANTI_ALT_DEVICE_REG_LIMIT_ENABLED", True):
            check_device_hash = device_token_hash if has_device_cookie else ""
            if device_has_reached_registration_limit(
                check_device_hash,
                local_token_hash=fp_payload.local_token_hash,
            ):
                max_allowed = int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", 2))
                form.add_error(
                    None,
                    f"当前设备已达每人最多 {max_allowed} 个账号的限制，无法继续注册新账号。",
                )
                return self.form_invalid(form)

        user = prepare_signup_user(form=form)
        user.is_active = False
        user.email_verified = False
        reservation: EmailSendReservation | None = None
        try:
            with transaction.atomic():
                # The quota reservation, pending user, and durable outbox row
                # commit together. No external network call occurs here.
                reservation = reserve_email_send_slot(preferred_provider=EMAIL_PROVIDER_RESEND)
                user.email_verification_last_provider = reservation.provider
                save_signup_user(user, transaction_atomic=transaction.atomic)
                token = build_email_verification_token(user)
                delivery = create_email_verification_delivery(
                    user=user,
                    reservation=reservation,
                    verification_url=verification_url(self.request, token),
                )
                schedule_email_verification_delivery_after_commit(delivery.id)
        except EmailQuotaExceeded as exc:
            form.add_error(None, _email_quota_exception_message(exc, registration=True))
            return self.form_invalid(form)
        except EmailProviderUnavailable:
            form.add_error(None, EMAIL_PROVIDER_UNAVAILABLE_MESSAGE)
            return self.form_invalid(form)
        except ManorNameConflictError:
            form.add_error("manor_name", "该庄园名称已被使用")
            return self.form_invalid(form)
        except IntegrityError:
            apply_registration_integrity_errors(
                form=form,
                user_model=User,
                manor_model=Manor,
            )
            return self.form_invalid(form)
        except DatabaseError:
            logger.error("Failed to create pending email-verified user", exc_info=True)
            form.add_error(None, "注册失败，请稍后重试。")
            return self.form_invalid(form)
        self.object = user
        self.request.session[EMAIL_VERIFICATION_RESEND_SESSION_KEY] = self.object.pk
        record_access_event(
            self.request,
            self.object,
            event_type=UserAccessEvent.EventType.REGISTER,
            fp_payload=fp_payload,
        )

        return render(
            self.request,
            "accounts/email_verification_pending.html",
            _email_verification_pending_context(self.object, resend_token=build_email_verification_resend_token(user)),
        )


def _enqueue_email_verification_resend(request, pending_user: User) -> None:
    """在单一事务内扣减发送配额并入队重发验证邮件。"""
    with transaction.atomic():
        reservation: EmailSendReservation = reserve_email_send_slot(
            preferred_provider=_preferred_email_provider_for_resend(pending_user),
        )
        verification_token = build_email_verification_token(pending_user)
        _remember_email_verification_provider(pending_user, reservation.provider)
        delivery = create_email_verification_delivery(
            user=pending_user,
            reservation=reservation,
            verification_url=verification_url(request, verification_token),
        )
        schedule_email_verification_delivery_after_commit(delivery.id)


@method_decorator(
    rate_limit_redirect(
        "email_verification_recovery_email",
        limit=EMAIL_VERIFICATION_RECOVERY_EMAIL_LIMIT,
        window_seconds=REGISTRATION_RATE_WINDOW,
        key_func=_email_verification_recovery_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:email_verification_recovery")),
        error_message="该邮箱的验证邮件请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
@method_decorator(
    rate_limit_redirect(
        "email_verification_resend_ip",
        limit=EMAIL_VERIFICATION_RESEND_IP_LIMIT,
        window_seconds=EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS,
        key_func=_client_ip_rate_limit_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:email_verification_recovery")),
        error_message="验证邮件请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
class EmailVerificationRecoveryView(View):
    template_name = "accounts/email_verification_recovery.html"

    def _render(self, request, form: EmailVerificationRecoveryForm, *, status: int = 200, **context):
        context.setdefault("resend_cooldown_seconds", EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS)
        if context.get("recovery_quota_exhausted") and "recovery_quota_message" not in context:
            context["recovery_quota_message"] = _email_quota_message()
        context["form"] = form
        return render(request, self.template_name, context, status=status)

    def get(self, request):
        return self._render(request, EmailVerificationRecoveryForm())

    def post(self, request):
        form = EmailVerificationRecoveryForm(request.POST)
        if not form.is_valid():
            return self._render(request, form)

        exhausted, quota_message = _resolve_email_quota_state(registration=False)
        if exhausted:
            return self._render(
                request,
                EmailVerificationRecoveryForm(),
                recovery_quota_exhausted=True,
                recovery_quota_message=quota_message,
            )

        email = form.cleaned_data["email"]
        try:
            pending_user = User.objects.filter(
                email__iexact=email,
                is_active=False,
                email_verified=False,
            ).first()
        except DatabaseError:
            logger.error("Failed to look up email verification recovery user", exc_info=True)
            return self._render(
                request,
                form,
                recovery_error=EMAIL_VERIFICATION_RECOVERY_ERROR_MESSAGE,
                status=503,
            )

        if pending_user is not None:
            cooldown_claimed = _claim_email_verification_resend_cooldown(pending_user.pk)
            if cooldown_claimed is None:
                return self._render(
                    request,
                    form,
                    recovery_error=EMAIL_VERIFICATION_RECOVERY_ERROR_MESSAGE,
                    status=503,
                )

            if cooldown_claimed:
                try:
                    _enqueue_email_verification_resend(request, pending_user)
                except EmailQuotaExceeded as exc:
                    _release_email_verification_resend_cooldown(pending_user.pk)
                    return self._render(
                        request,
                        EmailVerificationRecoveryForm(),
                        recovery_quota_exhausted=True,
                        recovery_quota_message=_email_quota_exception_message(exc, recovery=True),
                    )
                except EmailProviderUnavailable:
                    _release_email_verification_resend_cooldown(pending_user.pk)
                    return self._render(
                        request,
                        form,
                        recovery_error=EMAIL_PROVIDER_UNAVAILABLE_MESSAGE,
                        status=503,
                    )
                except (DatabaseError, ValueError):
                    _release_email_verification_resend_cooldown(pending_user.pk)
                    logger.error("Failed to recover email verification message", exc_info=True)
                    return self._render(
                        request,
                        form,
                        recovery_error=EMAIL_VERIFICATION_RECOVERY_ERROR_MESSAGE,
                        status=503,
                    )

        return self._render(
            request,
            EmailVerificationRecoveryForm(),
            recovery_submitted=True,
        )


@method_decorator(
    rate_limit_redirect(
        "email_verification_resend_ip",
        limit=EMAIL_VERIFICATION_RESEND_IP_LIMIT,
        window_seconds=EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS,
        key_func=_client_ip_rate_limit_identifier,
        redirect_url=cast(str, reverse_lazy("accounts:register")),
        error_message="验证邮件请求过于频繁，请稍后再试",
    ),
    name="dispatch",
)
class ResendEmailVerificationView(View):
    def post(self, request):
        token = (request.POST.get("token", "") or "").strip() or None
        pending_user = _get_pending_email_verification_user(request, token=token)
        if pending_user is None:
            request.session.pop(EMAIL_VERIFICATION_RESEND_SESSION_KEY, None)
            messages.info(request, "验证信息已失效，请重新注册。")
            return redirect("accounts:register")

        request.session[EMAIL_VERIFICATION_RESEND_SESSION_KEY] = pending_user.pk
        cooldown_claimed = _claim_email_verification_resend_cooldown(pending_user.pk)
        if cooldown_claimed is None:
            return render(
                request,
                "accounts/email_verification_pending.html",
                _email_verification_pending_context(
                    pending_user,
                    resend_error="系统繁忙，请稍后再试。",
                    resend_token=token,
                ),
                status=503,
            )
        if not cooldown_claimed:
            return render(
                request,
                "accounts/email_verification_pending.html",
                _email_verification_pending_context(
                    pending_user,
                    resend_error=EMAIL_VERIFICATION_RESEND_COOLDOWN_MESSAGE,
                    resend_token=token,
                ),
            )

        try:
            _enqueue_email_verification_resend(request, pending_user)
        except EmailQuotaExceeded as exc:
            _release_email_verification_resend_cooldown(pending_user.pk)
            return render(
                request,
                "accounts/email_verification_pending.html",
                _email_verification_pending_context(
                    pending_user,
                    resend_quota_exhausted=True,
                    resend_quota_message=_email_quota_exception_message(exc),
                    resend_token=token,
                ),
            )
        except EmailProviderUnavailable:
            _release_email_verification_resend_cooldown(pending_user.pk)
            return render(
                request,
                "accounts/email_verification_pending.html",
                _email_verification_pending_context(
                    pending_user,
                    resend_error=EMAIL_PROVIDER_UNAVAILABLE_MESSAGE,
                    resend_token=token,
                ),
                status=503,
            )
        except (DatabaseError, ValueError):
            _release_email_verification_resend_cooldown(pending_user.pk)
            logger.error("Failed to resend email verification message", exc_info=True)
            return render(
                request,
                "accounts/email_verification_pending.html",
                _email_verification_pending_context(
                    pending_user,
                    resend_error="发送验证邮件失败，请稍后重试。",
                    resend_token=token,
                ),
                status=503,
            )

        return render(
            request,
            "accounts/email_verification_pending.html",
            _email_verification_pending_context(
                pending_user,
                resend_success=True,
                resend_token=build_email_verification_resend_token(pending_user),
            ),
        )


@method_decorator(never_cache, name="dispatch")
class VerifyEmailView(View):
    def get(self, request, token: str):
        user = get_user_from_email_verification_token(token)
        if user is None:
            resend_user = _get_pending_email_verification_user(request, token=token)
            return render(
                request,
                "accounts/email_verification_result.html",
                {
                    "verified": False,
                    "resend_user": resend_user,
                    "resend_token": token if resend_user is not None else None,
                    "resend_cooldown_seconds": EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS,
                },
                status=400,
            )

        try:
            verified_user = User.objects.get(pk=user.pk)
        except User.DoesNotExist:
            return render(
                request,
                "accounts/email_verification_result.html",
                {"verified": False},
                status=400,
            )

        if verified_user.email_verified:
            return render(
                request,
                "accounts/email_verification_result.html",
                {"already_verified": True},
            )
        return render(
            request,
            "accounts/email_verification_result.html",
            {"verification_pending": True, "verification_token": token},
        )

    def post(self, request, token: str):
        user = get_user_from_email_verification_token(token)
        if user is None:
            resend_user = _get_pending_email_verification_user(request, token=token)
            return render(
                request,
                "accounts/email_verification_result.html",
                {
                    "verified": False,
                    "resend_user": resend_user,
                    "resend_token": token if resend_user is not None else None,
                    "resend_cooldown_seconds": EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS,
                },
                status=400,
            )

        try:
            with transaction.atomic():
                verified_user = User.objects.select_for_update().get(pk=user.pk)
                # 邮箱可能在凭据解析后被管理员修改；只激活令牌实际绑定的邮箱。
                if verified_user.email != user.email:
                    return render(
                        request,
                        "accounts/email_verification_result.html",
                        {"verified": False},
                        status=400,
                    )
                if verified_user.email_verified:
                    return render(
                        request,
                        "accounts/email_verification_result.html",
                        {"already_verified": True},
                    )
                verified_user.email_verified = True
                verified_user.is_active = True
                verified_user.save(update_fields=("email_verified", "is_active"))
        except User.DoesNotExist:
            return render(
                request,
                "accounts/email_verification_result.html",
                {"verified": False},
                status=400,
            )

        request.session.pop(EMAIL_VERIFICATION_RESEND_SESSION_KEY, None)
        record_access_event(
            request,
            verified_user,
            event_type=UserAccessEvent.EventType.VERIFY_EMAIL,
        )
        if not verified_user.is_staff and not verified_user.is_superuser and verified_user.is_currently_banned():
            messages.error(request, format_ban_message(verified_user))
            return redirect("accounts:login")
        configured_backends = getattr(settings, "AUTHENTICATION_BACKENDS", ())
        auth_backend = configured_backends[0] if configured_backends else "django.contrib.auth.backends.ModelBackend"
        login(request, verified_user, backend=auth_backend)
        messages.success(request, "邮箱验证成功，欢迎进入庄园。")
        return redirect("home")


class ProfileView(LoginRequiredMixin, TemplateView):
    template_name = "accounts/profile.html"


@method_decorator(never_cache, name="dispatch")
class ClientTelemetryReportView(View):
    """Receive throttled client layered fingerprint / focus beacons for anti-alt monitoring."""

    HOURLY_REPORT_LIMIT = 30

    def post(self, request):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return JsonResponse({"ok": False, "error": "authentication_required"}, status=401)
        if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True) or not is_monitored_real_user(user):
            return JsonResponse({"ok": True})

        raw_body = request.body[:4096].decode("utf-8", errors="ignore") if request.body else ""
        fp_payload = parse_client_fp_payload(raw_body, user_agent=extract_user_agent(request))
        if not (fp_payload.exact_fp_hash or fp_payload.stable_fp_hash or fp_payload.local_token_hash):
            return JsonResponse({"ok": True})

        event_type = (
            UserAccessEvent.EventType.FOCUS_SWITCH if fp_payload.focus_event else UserAccessEvent.EventType.FP_REPORT
        )
        throttle_ttl = 25 if fp_payload.focus_event else 300
        # Key strictly by (user_id, event_type) — never include attacker-controlled hashes in rate keys.
        throttle_key = f"anti_alt:client_report:{user.pk}:{event_type}"
        hourly_key = f"anti_alt:client_report_hour:{user.pk}"
        try:
            claimed = bool(cache.add(throttle_key, "1", timeout=throttle_ttl))
            if claimed:
                if not cache.add(hourly_key, 1, timeout=3600):
                    try:
                        hourly_count = int(cache.incr(hourly_key))
                    except ValueError:
                        cache.set(hourly_key, 1, timeout=3600)
                        hourly_count = 1
                    if hourly_count > self.HOURLY_REPORT_LIMIT:
                        claimed = False
        except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
            claimed = False
        if not claimed:
            return JsonResponse({"ok": True})

        record_access_event(
            request,
            user,
            event_type=event_type,
            fp_payload=fp_payload,
        )
        return JsonResponse({"ok": True})
