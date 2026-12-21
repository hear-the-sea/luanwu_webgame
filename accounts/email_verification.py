from __future__ import annotations

import logging
import smtplib
import socket
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.urls import reverse

from .email_providers import EMAIL_PROVIDER_RESEND, get_email_provider_connection
from .models import User

logger = logging.getLogger(__name__)

EMAIL_VERIFICATION_LEGACY_SALT = "accounts.email-verification"
EMAIL_VERIFICATION_SALT = "accounts.email-verification.v2"
EMAIL_VERIFICATION_RESEND_SALT = "accounts.email-verification-resend"
EMAIL_VERIFICATION_RESEND_TOKEN_MAX_AGE_SECONDS = 7 * 86400


class EmailVerificationDeliveryError(RuntimeError):
    """Raised when the verification message cannot be handed to the email backend."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "unknown",
        can_failover: bool = False,
        handoff_unknown: bool = True,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.can_failover = can_failover
        self.handoff_unknown = handoff_unknown
        self.retryable = retryable


def build_email_verification_token(user: User) -> str:
    return _build_email_token(user, salt=EMAIL_VERIFICATION_SALT)


def build_email_verification_resend_token(user: User) -> str:
    """Create a resend-only credential that cannot activate an account."""
    return _build_email_token(user, salt=EMAIL_VERIFICATION_RESEND_SALT)


def _build_email_token(user: User, *, salt: str) -> str:
    if not user.pk or not user.email:
        raise ValueError("email verification requires a persisted user with an email")
    signer = TimestampSigner(salt=salt)
    return signer.sign_object({"user_id": int(user.pk), "email": str(user.email)})


def get_user_from_email_verification_token(token: str, *, allow_expired: bool = False) -> User | None:
    """Resolve a signed token; expiry bypass is only for resend recovery."""
    return _get_user_from_email_token(token, salt=EMAIL_VERIFICATION_SALT, allow_expired=allow_expired)


def get_user_from_email_verification_resend_token(token: str) -> User | None:
    activation_max_age = int(getattr(settings, "EMAIL_VERIFICATION_TOKEN_MAX_AGE_SECONDS", 86400))
    configured_resend_max_age = int(
        getattr(
            settings,
            "EMAIL_VERIFICATION_RESEND_TOKEN_MAX_AGE_SECONDS",
            EMAIL_VERIFICATION_RESEND_TOKEN_MAX_AGE_SECONDS,
        )
    )
    resend_max_age = max(activation_max_age, configured_resend_max_age)
    # Legacy activation credentials were exposed in pages. They may recover
    # email delivery, but only v2 credentials delivered by email can activate.
    for salt in (EMAIL_VERIFICATION_RESEND_SALT, EMAIL_VERIFICATION_SALT, EMAIL_VERIFICATION_LEGACY_SALT):
        user = _get_user_from_email_token(token, salt=salt, max_age=resend_max_age)
        if user is not None:
            return user
    return None


def _get_user_from_email_token(
    token: str,
    *,
    salt: str,
    allow_expired: bool = False,
    max_age: int | None = None,
) -> User | None:
    signer = TimestampSigner(salt=salt)
    if allow_expired:
        effective_max_age: int | None = None
    elif max_age is not None:
        effective_max_age = max_age
    else:
        effective_max_age = int(getattr(settings, "EMAIL_VERIFICATION_TOKEN_MAX_AGE_SECONDS", 86400))
    try:
        payload: Any = signer.unsign_object(token, max_age=effective_max_age)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None

    if not isinstance(payload, dict):
        return None
    user_id = payload.get("user_id")
    email = payload.get("email")
    if not isinstance(user_id, int) or user_id <= 0 or not isinstance(email, str) or not email:
        return None
    return User.objects.filter(pk=user_id, email=email).first()


def verification_url(request, token: str) -> str:
    return request.build_absolute_uri(reverse("accounts:verify_email", kwargs={"token": token}))


def deliver_provider_email(
    *,
    subject: str,
    message: str,
    recipient_email: str,
    provider: str = EMAIL_PROVIDER_RESEND,
) -> int:
    if not recipient_email:
        raise ValueError("email delivery requires a recipient email")

    try:
        connection = get_email_provider_connection(provider)
    except ValueError as exc:
        logger.warning(
            "Email provider is not configured: provider=%s",
            provider,
            exc_info=True,
        )
        raise EmailVerificationDeliveryError(
            "email provider is not configured",
            code="provider_configuration",
            can_failover=True,
            handoff_unknown=False,
        ) from exc

    try:
        sent_count = send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient_email],
            fail_silently=False,
            connection=connection,
        )
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError) as exc:
        logger.warning(
            "Email provider rejected the SMTP connection: provider=%s",
            provider,
            exc_info=True,
        )
        raise EmailVerificationDeliveryError(
            "email provider rejected the SMTP connection",
            code="provider_connection",
            can_failover=True,
            handoff_unknown=False,
        ) from exc
    except (socket.gaierror, ConnectionError, TimeoutError, OSError) as exc:
        logger.warning(
            "Email provider transport connection failed: provider=%s",
            provider,
            exc_info=True,
        )
        raise EmailVerificationDeliveryError(
            "email provider transport connection failed",
            code="provider_transport",
            can_failover=True,
            handoff_unknown=False,
            retryable=True,
        ) from exc
    except smtplib.SMTPException as exc:
        logger.warning(
            "SMTP provider returned an indeterminate delivery error: provider=%s",
            provider,
            exc_info=True,
        )
        raise EmailVerificationDeliveryError(
            "SMTP delivery result is unknown",
            code="provider_unknown",
            can_failover=False,
            handoff_unknown=True,
        ) from exc
    if sent_count != 1:
        raise EmailVerificationDeliveryError(
            "email backend did not accept the message",
            code="not_accepted",
            can_failover=True,
            handoff_unknown=False,
        )
    return sent_count


def format_token_ttl_label(seconds: int) -> str:
    effective_seconds = max(60, int(seconds))
    if effective_seconds >= 3600 and effective_seconds % 3600 == 0:
        return f"{effective_seconds // 3600} 小时"
    return f"{max(1, effective_seconds // 60)} 分钟"


def get_email_verification_ttl_label() -> str:
    return format_token_ttl_label(int(getattr(settings, "EMAIL_VERIFICATION_TOKEN_MAX_AGE_SECONDS", 86400)))


def send_email_verification_message(
    *,
    request=None,
    user: User,
    token: str | None = None,
    verification_url_value: str | None = None,
    provider: str = EMAIL_PROVIDER_RESEND,
) -> int:
    if not user.email:
        raise ValueError("email verification requires a user email")

    if verification_url_value:
        url = verification_url_value
    elif request is not None and token:
        url = verification_url(request, token)
    else:
        raise ValueError("email verification requires a verification URL or request/token pair")

    ttl_label = get_email_verification_ttl_label()
    message = (
        f"{user.username}，你好：\n\n"
        "欢迎来到春秋乱世庄园主！请点击下面的链接验证你的邮箱，完成注册：\n"
        f"{url}\n\n"
        "若无法直接点击，请将链接复制到浏览器地址栏打开。\n"
        f"该链接将在 {ttl_label} 后失效。\n"
        "如果这不是你本人的操作，请忽略本邮件。\n\n"
        "——《春秋乱世庄园主》运营团队（本邮件由系统自动发送，请勿直接回复）"
    )
    return deliver_provider_email(
        subject="【春秋乱世庄园主】请验证你的邮箱",
        message=message,
        recipient_email=user.email,
        provider=provider,
    )
