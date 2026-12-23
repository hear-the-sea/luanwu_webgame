from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import timedelta
from typing import cast
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView as DjangoLoginView
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import CreateView, RedirectView, View

from core.config import ANTI_ALT, SECURITY
from core.utils.cache_lock import release_cache_key_if_owner
from core.utils.rate_limit import rate_limit_redirect
from gameplay.models import Manor
from gameplay.services.manor.core import ManorNameConflictError

from .anti_alt.appeals import submit_ban_appeal, verify_appeal_token
from .anti_alt.challenge import ChallengeUnavailableError, issue_risk_challenge, verify_risk_challenge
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
    get_email_verification_ttl_label,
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
from .models import AccountBanAppeal, AccountSanction, User, UserAccessEvent, UserAccessSignal
from .register_runtime import apply_registration_integrity_errors, prepare_signup_user, save_signup_user
from .tasks import schedule_email_verification_delivery_after_commit

# 从 core.config 导入配置
REGISTRATION_IP_LIMIT = SECURITY.REGISTRATION_IP_LIMIT
REGISTRATION_EMAIL_LIMIT = SECURITY.REGISTRATION_EMAIL_LIMIT
REGISTRATION_RATE_WINDOW = SECURITY.REGISTRATION_RATE_WINDOW
EMAIL_QUOTA_EXHAUSTED_MESSAGE = "本月验证邮件额度已用尽，注册暂时关闭，请下月再试。"
EMAIL_DAILY_QUOTA_EXHAUSTED_MESSAGE = "今日验证邮件额度已用尽，注册暂时关闭，请明日再试。"
EMAIL_PROVIDER_UNAVAILABLE_MESSAGE = "验证邮件服务暂时不可用，请稍后再试。"
EMAIL_VERIFICATION_RESEND_COOLDOWN_MESSAGE = "验证邮件刚刚发送过，请稍后再试。"
EMAIL_VERIFICATION_RECOVERY_ERROR_MESSAGE = "系统繁忙，请稍后再试。"
EMAIL_VERIFICATION_RECOVERY_QUOTA_MESSAGE = "本月验证邮件额度已用尽，暂时无法发送，请下月再试。"
EMAIL_VERIFICATION_RESEND_QUOTA_MESSAGE = "本月验证邮件额度已用尽，暂时无法重新发送，请下月再试。"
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
        messages.success(self.request, "欢迎回来，庄主大人！")
        return super().form_valid(form)

    def form_invalid(self, form):
        non_field_errors = form.errors.get("__all__")
        if non_field_errors is not None:
            for error in non_field_errors.as_data():
                if getattr(error, "code", None) == "account_banned":
                    appeal_token = getattr(form, "banned_appeal_token", "")
                    sanction_id = getattr(form, "banned_sanction_id", None)
                    if appeal_token:
                        appeal_url = f"{reverse('accounts:appeal')}?token={appeal_token}"
                        if sanction_id is not None:
                            messages.error(
                                self.request,
                                format_html(
                                    '{}（处罚单号 #{}）<a href="{}" class="underline">点击提交自助申诉</a>。',
                                    str(error.message),
                                    int(sanction_id),
                                    appeal_url,
                                ),
                            )
                        else:
                            messages.error(
                                self.request,
                                format_html(
                                    '{} <a href="{}" class="underline">点击提交自助申诉</a>。',
                                    str(error.message),
                                    appeal_url,
                                ),
                            )
                    else:
                        messages.error(self.request, str(error.message))
                    return super().form_invalid(form)

        # 登录失败，记录尝试次数（基于 IP + 用户名双重限制）
        raw_identifier = form.cleaned_data.get("username") or self.request.POST.get("username", "")
        throttle_username = resolve_login_throttle_username(raw_identifier)
        record_failed_attempt(self.request, throttle_username)
        is_locked, _remaining = check_login_attempts(self.request, throttle_username)
        if is_locked:
            # 安全修复：触发锁定时只提示限流信息，避免与 invalid_login 表单错误冲突。
            messages.error(self.request, "登录尝试次数过多，请稍后再试")
            return render(self.request, self.template_name, {"form": self.form_class()})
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
        "verification_ttl_label": get_email_verification_ttl_label(),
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
    return "今日验证邮件额度已用尽，暂时无法重新发送，请明日再试。"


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

    RISK_CHALLENGE_SESSION_KEY = "anti_alt_reg_challenge_required"
    RISK_CHALLENGE_DID_CACHE_PREFIX = "anti_alt:reg_chal_did:"
    RISK_CHALLENGE_DID_TTL_SECONDS = 600

    def _risk_challenge_did_cache_key(self, device_token_hash: str) -> str:
        return f"{self.RISK_CHALLENGE_DID_CACHE_PREFIX}{device_token_hash[:24]}" if device_token_hash else ""

    def _ip_is_near_registration_limit(self, request) -> bool:
        ip = _get_client_ip(request)
        if not ip or ip == "unknown":
            return False
        ip_limit = max(1, int(getattr(settings, "REGISTRATION_IP_LIMIT", REGISTRATION_IP_LIMIT)))
        threshold = max(1, ip_limit - 2)
        cutoff = timezone.now() - timedelta(seconds=REGISTRATION_RATE_WINDOW)
        try:
            recent_count = UserAccessEvent.objects.filter(
                event_type=UserAccessEvent.EventType.REGISTER,
                ip_address=ip,
                created_at__gte=cutoff,
            ).count()
            return recent_count >= threshold
        except DatabaseError:
            logger.warning("Failed to check recent registration count by IP", exc_info=True)
            return False

    def _should_require_risk_challenge(self, request) -> bool:
        if not getattr(settings, "ANTI_ALT_RISK_CHALLENGE_ENABLED", False):
            return False
        device_token_hash, has_device_cookie = get_request_device_context(request)
        if not has_device_cookie:
            return True
        if request.session.get(self.RISK_CHALLENGE_SESSION_KEY):
            return True
        did_key = self._risk_challenge_did_cache_key(device_token_hash)
        if did_key:
            try:
                if cache.get(did_key):
                    return True
            except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                logger.warning("Failed to check pending risk challenge cache key; failing closed", exc_info=True)
                return True
        if device_has_reached_registration_limit(device_token_hash):
            return True
        if self._ip_is_near_registration_limit(request):
            return True
        # Seal GET / -> POST /accounts/register/ bypass using a fresh cookied wg_did with no signal history.
        try:
            if not UserAccessSignal.objects.filter(device_token_hash=device_token_hash).exists():
                return True
        except DatabaseError:
            logger.warning("Failed to check device signal history for risk challenge", exc_info=True)
            return True
        return False

    def _mark_risk_challenge_pending(self, request) -> None:
        request.session[self.RISK_CHALLENGE_SESSION_KEY] = True
        device_token_hash, has_device_cookie = get_request_device_context(request)
        if not has_device_cookie:
            did_key = self._risk_challenge_did_cache_key(device_token_hash)
            if did_key:
                try:
                    cache.set(did_key, "1", timeout=self.RISK_CHALLENGE_DID_TTL_SECONDS)
                except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                    pass

    def _clear_risk_challenge_pending(self, request) -> None:
        request.session.pop(self.RISK_CHALLENGE_SESSION_KEY, None)
        device_token_hash, _has_device_cookie = get_request_device_context(request)
        did_key = self._risk_challenge_did_cache_key(device_token_hash)
        if did_key:
            try:
                cache.delete(did_key)
            except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                pass

    def _build_risk_challenge(self, request):
        if not self._should_require_risk_challenge(request):
            return None, False
        try:
            challenge = issue_risk_challenge("register")
        except ChallengeUnavailableError:
            logger.warning("Risk challenge issuance unavailable for register view", exc_info=True)
            return None, True
        self._mark_risk_challenge_pending(request)
        return challenge, False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
        context["anti_alt_max_allowed_accounts"] = max_allowed
        exhausted, quota_message = _resolve_email_quota_state(registration=True)
        context["registration_email_quota_exhausted"] = exhausted
        context["registration_email_quota_message"] = quota_message
        if "risk_challenge" not in context and "risk_challenge_unavailable" not in context and not exhausted:
            challenge, unavailable = self._build_risk_challenge(self.request)
            if challenge is not None:
                context["risk_challenge"] = challenge
            if unavailable:
                context["risk_challenge_unavailable"] = True
        return context

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        context_data = getattr(response, "context_data", None)
        if isinstance(context_data, dict) and context_data.get("risk_challenge_unavailable"):
            response.status_code = 503
        return response

    def form_invalid(self, form, *, risk_challenge=None, risk_challenge_unavailable: bool = False):
        extra = {}
        if risk_challenge is not None:
            extra["risk_challenge"] = risk_challenge
        if risk_challenge_unavailable:
            extra["risk_challenge_unavailable"] = True
        context = self.get_context_data(form=form, **extra)
        status = 503 if context.get("risk_challenge_unavailable") else 200
        return self.render_to_response(context, status=status)

    def form_valid(self, form):
        exhausted, quota_message = _resolve_email_quota_state(registration=True)
        if exhausted:
            form.add_error(None, quota_message)
            return self.form_invalid(form)

        if self._should_require_risk_challenge(self.request):
            challenge_id = (self.request.POST.get("_risk_challenge_id") or "").strip()
            challenge_answer = (self.request.POST.get("_risk_challenge_answer") or "").strip()
            challenge_res = verify_risk_challenge(challenge_id, challenge_answer, "register")
            if not challenge_res.ok:
                probe_challenge, probe_unavailable = self._build_risk_challenge(self.request)
                if probe_unavailable or challenge_res.reason == "cache_unavailable":
                    return self.form_invalid(form, risk_challenge_unavailable=True)
                form.add_error(None, "请先完成安全验证后再提交注册。")
                return self.form_invalid(form, risk_challenge=probe_challenge)
            self._clear_risk_challenge_pending(self.request)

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
                max_allowed = int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS))
                form.add_error(
                    None,
                    f"当前设备关联的活跃账号已达上限（最多 {max_allowed} 个），暂无法继续注册。如属家人或室友共用设备，请联系管理员协助核实。",
                )
                return self.form_invalid(form)

        user = prepare_signup_user(form=form)
        user.is_active = False
        user.email_verified = False
        canonical_lock_key = ""
        canonical_lock_token: str | None = None
        canonical_lock_claimed = False
        canonical_email_value = canonicalize_email(user.email)
        if canonical_email_value:
            canonical_digest = hashlib.sha256(canonical_email_value.encode("utf-8")).hexdigest()[:32]
            canonical_lock_key = f"anti_alt:reg_canon_email:{canonical_digest}"
            candidate_token = uuid.uuid4().hex
            try:
                canonical_lock_claimed = bool(cache.add(canonical_lock_key, candidate_token, timeout=15))
                if not canonical_lock_claimed:
                    form.add_error("email", "该邮箱正在处理中，请稍后再试")
                    return self.form_invalid(form)
                canonical_lock_token = candidate_token
            except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                logger.warning("Failed to acquire canonical email lock; continuing with DB check", exc_info=True)
                canonical_lock_claimed = False

        reservation: EmailSendReservation | None = None
        try:
            with transaction.atomic():
                # Re-check canonical_email inside the signup transaction because MySQL 8
                # cannot express a partial unique constraint excluding empty canonical_email values.
                if canonical_email_value and (
                    User.objects.filter(Q(email__iexact=user.email) | Q(canonical_email=canonical_email_value)).exists()
                ):
                    form.add_error("email", "该邮箱已注册")
                    return self.form_invalid(form)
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
            form.add_error(None, "注册失败，请稍后再试。")
            return self.form_invalid(form)
        finally:
            if canonical_lock_claimed and canonical_lock_key:
                release_cache_key_if_owner(
                    canonical_lock_key,
                    lock_token=canonical_lock_token,
                    logger=logger,
                    log_context="RegisterView canonical email lock",
                )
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
            messages.info(request, "验证会话已失效，请通过注册邮箱重新找回验证邮件。")
            return redirect("accounts:email_verification_recovery")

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
                    resend_error="发送验证邮件失败，请稍后再试。",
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
                    "verification_ttl_label": get_email_verification_ttl_label(),
                },
                status=400,
            )

        try:
            verified_user = User.objects.get(pk=user.pk)
        except User.DoesNotExist:
            return render(
                request,
                "accounts/email_verification_result.html",
                {"verified": False, "verification_ttl_label": get_email_verification_ttl_label()},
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
                    "verification_ttl_label": get_email_verification_ttl_label(),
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
                        {"verified": False, "verification_ttl_label": get_email_verification_ttl_label()},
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
                {"verified": False, "verification_ttl_label": get_email_verification_ttl_label()},
                status=400,
            )

        request.session.pop(EMAIL_VERIFICATION_RESEND_SESSION_KEY, None)
        record_access_event(
            request,
            verified_user,
            event_type=UserAccessEvent.EventType.VERIFY_EMAIL,
        )
        if not verified_user.is_staff and not verified_user.is_superuser and verified_user.is_currently_banned():
            from .anti_alt.appeals import issue_appeal_token

            sanction_id = (
                AccountSanction.objects.filter(
                    user_id=verified_user.pk,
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
            resolved_sanction_id = int(sanction_id) if sanction_id is not None else None
            appeal_token = issue_appeal_token(int(verified_user.pk), sanction_id=resolved_sanction_id)
            appeal_url = f"{reverse('accounts:appeal')}?token={appeal_token}"
            ban_message = format_ban_message(verified_user)
            if resolved_sanction_id is not None:
                messages.error(
                    request,
                    format_html(
                        '{}（处罚单号 #{}）<a href="{}" class="underline">点击提交自助申诉</a>。',
                        ban_message,
                        resolved_sanction_id,
                        appeal_url,
                    ),
                )
            else:
                messages.error(
                    request,
                    format_html(
                        '{} <a href="{}" class="underline">点击提交自助申诉</a>。',
                        ban_message,
                        appeal_url,
                    ),
                )
            return redirect("accounts:login")
        configured_backends = getattr(settings, "AUTHENTICATION_BACKENDS", ())
        auth_backend = configured_backends[0] if configured_backends else "django.contrib.auth.backends.ModelBackend"
        login(request, verified_user, backend=auth_backend)
        messages.success(request, "邮箱验证成功，欢迎进入庄园。")
        return redirect("home")


class ProfileView(LoginRequiredMixin, RedirectView):
    """兼容旧版账号资料入口，统一跳转至设置页（包含账号信息、绑定邮箱与改密入口）。"""

    pattern_name = "gameplay:settings"
    permanent = False


APPEAL_IP_LIMIT = max(1, int(getattr(settings, "ANTI_ALT_APPEAL_IP_LIMIT", 10)))
APPEAL_IP_WINDOW_SECONDS = max(60, int(getattr(settings, "ANTI_ALT_APPEAL_IP_WINDOW_SECONDS", 3600)))


@method_decorator(never_cache, name="dispatch")
class AppealView(View):
    """Self-service ban appeal page authenticated solely by a short-lived signed token."""

    template_name = "accounts/appeal.html"

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response["Referrer-Policy"] = "same-origin"
        return response

    def _resolve_token_context(self, token: str):
        parsed = verify_appeal_token(token)
        if parsed is None:
            return None, None, "申诉链接无效或已过期，请重新尝试登录以获取最新申诉链接。"
        user_id = parsed["user_id"]
        if not isinstance(user_id, int):
            return None, None, "申诉链接无效或已过期，请重新尝试登录以获取最新申诉链接。"
        sanction_id = parsed["sanction_id"]
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return None, None, "申诉链接无效或已过期，请重新尝试登录以获取最新申诉链接。"
        active_ban_types = (
            AccountSanction.ActionType.ALT_BAN,
            AccountSanction.ActionType.MAIN_TEMP_BAN,
            AccountSanction.ActionType.MANUAL_BAN,
        )
        sanction = None
        if sanction_id is not None:
            # Restrict to currently active ban sanctions so stale 7-day links cannot bind to a prior restored cluster.
            sanction = (
                AccountSanction.objects.select_related("cluster")
                .filter(
                    pk=sanction_id,
                    user_id=user.pk,
                    status=AccountSanction.Status.ACTIVE,
                    action_type__in=active_ban_types,
                )
                .first()
            )
        if sanction is None:
            sanction = (
                AccountSanction.objects.select_related("cluster")
                .filter(
                    user_id=user.pk,
                    status=AccountSanction.Status.ACTIVE,
                    action_type__in=active_ban_types,
                )
                .order_by("-starts_at", "-id")
                .first()
            )
        return user, sanction, ""

    def _build_context(
        self,
        *,
        token: str,
        user: User,
        sanction: AccountSanction | None,
        error_message: str = "",
        success_message: str = "",
        selected_category: str = "",
        player_note: str = "",
    ) -> dict[str, object]:
        pending_appeal = (
            AccountBanAppeal.objects.filter(user_id=user.pk, status=AccountBanAppeal.Status.PENDING)
            .order_by("-created_at", "-id")
            .first()
        )
        return {
            "token_valid": True,
            "appeal_token": token,
            "is_currently_banned": user.is_currently_banned(),
            "ban_status_display": user.get_ban_status_display(),
            "ban_reason": user.ban_reason or "违反游戏多账号管理规则",
            "banned_until": user.banned_until,
            "sanction": sanction,
            "pending_appeal": pending_appeal,
            "reason_choices": AccountBanAppeal.ReasonCategory.choices,
            "selected_category": selected_category,
            "player_note": player_note,
            "error_message": error_message,
            "success_message": success_message,
        }

    def _increment_rate_counter(self, key: str, *, timeout: int) -> int | None:
        for _ in range(3):
            if cache.add(key, 1, timeout=timeout):
                return 1
            try:
                return int(cache.incr(key))
            except ValueError:
                continue
        return None

    def _check_post_rate_limit(self, request) -> str:
        ip = _get_client_ip(request)
        key = f"anti_alt:appeal_ip:{ip}"
        ip_limit = max(1, int(getattr(settings, "ANTI_ALT_APPEAL_IP_LIMIT", APPEAL_IP_LIMIT)))
        window_seconds = max(60, int(getattr(settings, "ANTI_ALT_APPEAL_IP_WINDOW_SECONDS", APPEAL_IP_WINDOW_SECONDS)))
        try:
            count = self._increment_rate_counter(key, timeout=window_seconds)
            if count is None:
                return "unavailable"
            return "ok" if count <= ip_limit else "limited"
        except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning("Appeal rate-limit cache unavailable; failing closed", exc_info=True)
            return "unavailable"

    def _render_page(self, request, context: dict[str, object], *, status: int = 200) -> HttpResponse:
        # Render standalone without request context processors (skips gameplay notifications DB queries).
        rendered = render_to_string(
            self.template_name,
            context={**context, "csrf_token": get_token(request)},
        )
        return HttpResponse(rendered, status=status, content_type="text/html; charset=utf-8")

    def get(self, request):
        token = (request.GET.get("token") or "").strip()
        user, sanction, err = self._resolve_token_context(token)
        if user is None:
            return self._render_page(
                request,
                {"token_valid": False, "error_message": err},
                status=400,
            )
        return self._render_page(
            request,
            self._build_context(token=token, user=user, sanction=sanction),
        )

    def post(self, request):
        token = (request.POST.get("token") or request.GET.get("token") or "").strip()
        user, sanction, err = self._resolve_token_context(token)
        if user is None:
            return self._render_page(
                request,
                {"token_valid": False, "error_message": err},
                status=400,
            )
        # Verify signed token before consuming the shared NAT IP quota so forged spam cannot lock out real players.
        rl_status = self._check_post_rate_limit(request)
        if rl_status == "unavailable":
            return self._render_page(
                request,
                self._build_context(
                    token=token,
                    user=user,
                    sanction=sanction,
                    error_message="申诉服务暂时不可用，请稍后再试。",
                    selected_category=(request.POST.get("reason_category") or "").strip(),
                    player_note=(request.POST.get("player_note") or "").strip(),
                ),
                status=503,
            )
        if rl_status != "ok":
            return self._render_page(
                request,
                self._build_context(
                    token=token,
                    user=user,
                    sanction=sanction,
                    error_message="申诉提交过于频繁，请稍后再试。",
                    selected_category=(request.POST.get("reason_category") or "").strip(),
                    player_note=(request.POST.get("player_note") or "").strip(),
                ),
                status=429,
            )

        reason_category = (request.POST.get("reason_category") or "").strip()
        player_note = (request.POST.get("player_note") or "").strip()
        try:
            appeal, created = submit_ban_appeal(
                user,
                reason_category=reason_category,
                player_note=player_note,
                sanction=sanction,
            )
        except ValueError as exc:
            return self._render_page(
                request,
                self._build_context(
                    token=token,
                    user=user,
                    sanction=sanction,
                    error_message=str(exc),
                    selected_category=reason_category,
                    player_note=player_note,
                ),
                status=400,
            )

        success_message = (
            f"申诉已提交（申诉单号 #{appeal.pk}），管理员将结合相关记录尽快复核。"
            if created
            else f"你已有待处理的申诉（申诉单号 #{appeal.pk}），请耐心等待复核。"
        )
        return self._render_page(
            request,
            self._build_context(
                token=token,
                user=user,
                sanction=sanction,
                success_message=success_message,
            ),
        )


@method_decorator(never_cache, name="dispatch")
class ClientTelemetryReportView(View):
    """Receive throttled client layered fingerprint / focus beacons for anti-alt monitoring."""

    HOURLY_REPORT_LIMIT = 30
    MAX_BODY_BYTES = 4096

    def post(self, request):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return JsonResponse({"ok": False, "error": "authentication_required"}, status=401)
        if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True) or not is_monitored_real_user(user):
            return JsonResponse({"ok": True})

        content_type = str(getattr(request, "content_type", "") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return JsonResponse({"ok": False, "error": "invalid_content_type"}, status=415)

        raw_bytes = request.body or b""
        if len(raw_bytes) > self.MAX_BODY_BYTES:
            return JsonResponse({"ok": False, "error": "payload_too_large"}, status=400)

        raw_body = raw_bytes.decode("utf-8", errors="ignore").strip()
        if not raw_body:
            return JsonResponse({"ok": False, "error": "invalid_json"}, status=400)
        try:
            parsed_body = json.loads(raw_body)
        except (TypeError, ValueError, RecursionError):
            return JsonResponse({"ok": False, "error": "invalid_json"}, status=400)
        if not isinstance(parsed_body, dict):
            return JsonResponse({"ok": False, "error": "invalid_json"}, status=400)

        raw_exact = str(parsed_body.get("exact_hash") or "").strip().lower()
        raw_stable = str(parsed_body.get("stable_hash") or "").strip().lower()
        if raw_exact and raw_stable and raw_exact == raw_stable:
            return JsonResponse({"ok": False, "error": "invalid_fingerprint"}, status=400)

        fp_payload = parse_client_fp_payload(parsed_body, user_agent=extract_user_agent(request))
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
            # Check hourly cap before reserving throttle_key so hitting the cap never locks out
            # other event types, and increment hourly_key only for the winner of cache.add(throttle_key)
            # so concurrent bursts do not burn multiple hourly slots.
            current_hourly = int(cache.get(hourly_key) or 0)
            if current_hourly >= self.HOURLY_REPORT_LIMIT:
                return JsonResponse({"ok": True})
            claimed = bool(cache.add(throttle_key, "1", timeout=throttle_ttl))
            if claimed:
                hourly_count: int | None = None
                for _ in range(3):
                    if cache.add(hourly_key, 1, timeout=3600):
                        hourly_count = 1
                        break
                    try:
                        hourly_count = int(cache.incr(hourly_key))
                        break
                    except ValueError:
                        continue
                if hourly_count is None or hourly_count > self.HOURLY_REPORT_LIMIT:
                    return JsonResponse({"ok": True})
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
