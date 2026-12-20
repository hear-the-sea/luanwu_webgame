"""Signed one-time email token helpers for password reset."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac

from .email_providers import EMAIL_PROVIDER_RESEND
from .email_verification import deliver_provider_email
from .models import User

PASSWORD_RESET_SALT = "accounts.password-reset.v1"
PASSWORD_RESET_FINGERPRINT_SALT = "accounts.password-reset.password-fingerprint.v1"
PASSWORD_RESET_DEFAULT_MAX_AGE_SECONDS = 1800
PASSWORD_RESET_URL_MARKER = "/password-reset/confirm/"


@dataclass(frozen=True)
class PasswordResetTokenPayload:
    user_id: int
    email: str
    password_fingerprint: str


def get_password_reset_token_max_age_seconds() -> int:
    return max(
        60,
        int(getattr(settings, "PASSWORD_RESET_TOKEN_MAX_AGE_SECONDS", PASSWORD_RESET_DEFAULT_MAX_AGE_SECONDS)),
    )


def format_password_reset_ttl_label(seconds: int | None = None) -> str:
    effective_seconds = get_password_reset_token_max_age_seconds() if seconds is None else max(60, int(seconds))
    if effective_seconds >= 3600 and effective_seconds % 3600 == 0:
        return f"{effective_seconds // 3600} 小时"
    return f"{max(1, effective_seconds // 60)} 分钟"


def is_user_eligible_for_password_reset(user: User | None) -> bool:
    if user is None or not user.pk:
        return False
    if not user.is_active or not user.email_verified:
        return False
    if not user.is_staff and not user.is_superuser:
        if hasattr(user, "is_currently_banned") and user.is_currently_banned():
            return False
    if not user.email:
        return False
    return bool(user.has_usable_password())


def password_reset_fingerprint(user: User) -> str:
    """Bind a reset token to the user's current password hash and email."""
    if not user.pk or not user.email:
        raise ValueError("password reset fingerprint requires a persisted user with an email")
    value = f"{int(user.pk)}:{str(user.email)}:{str(user.password)}"
    return salted_hmac(
        PASSWORD_RESET_FINGERPRINT_SALT,
        value,
        secret=settings.SECRET_KEY,
        algorithm="sha256",
    ).hexdigest()[:32]


def build_password_reset_token(user: User) -> str:
    if not is_user_eligible_for_password_reset(user):
        raise ValueError("password reset requires an active user with a verified email and usable password")
    signer = TimestampSigner(salt=PASSWORD_RESET_SALT)
    return signer.sign_object(
        {
            "user_id": int(user.pk),
            "email": str(user.email),
            "pwd": password_reset_fingerprint(user),
        }
    )


def parse_password_reset_token(token: str) -> PasswordResetTokenPayload | None:
    if not isinstance(token, str) or not token:
        return None
    signer = TimestampSigner(salt=PASSWORD_RESET_SALT)
    try:
        payload: Any = signer.unsign_object(token, max_age=get_password_reset_token_max_age_seconds())
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None

    if not isinstance(payload, dict):
        return None
    user_id = payload.get("user_id")
    email = payload.get("email")
    pwd = payload.get("pwd")
    if (
        not isinstance(user_id, int)
        or isinstance(user_id, bool)
        or user_id <= 0
        or not isinstance(email, str)
        or not email
        or not isinstance(pwd, str)
        or not pwd
    ):
        return None
    return PasswordResetTokenPayload(user_id=user_id, email=email, password_fingerprint=pwd)


def is_password_reset_payload_valid_for_user(
    payload: PasswordResetTokenPayload,
    user: User | None,
) -> bool:
    if not is_user_eligible_for_password_reset(user):
        return False
    assert user is not None
    if int(user.pk) != payload.user_id or str(user.email) != payload.email:
        return False
    return constant_time_compare(password_reset_fingerprint(user), payload.password_fingerprint)


def resolve_password_reset_token(token: str) -> tuple[User, PasswordResetTokenPayload] | None:
    payload = parse_password_reset_token(token)
    if payload is None:
        return None
    user = User.objects.filter(pk=payload.user_id, email=payload.email).first()
    if not is_password_reset_payload_valid_for_user(payload, user):
        return None
    assert user is not None
    return user, payload


def get_user_from_password_reset_token(token: str) -> User | None:
    resolved = resolve_password_reset_token(token)
    return resolved[0] if resolved is not None else None


def extract_password_reset_token_from_url(raw_url: str) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    path_value = urlsplit(raw_url.strip()).path or ""
    if PASSWORD_RESET_URL_MARKER not in path_value:
        return None
    tail = path_value.split(PASSWORD_RESET_URL_MARKER, 1)[1].strip("/")
    if not tail or "/" in tail:
        return None
    return unquote(tail)


def is_password_reset_url_valid_for_user(raw_url: str, user: User | None) -> bool:
    token = extract_password_reset_token_from_url(raw_url)
    if not token:
        return False
    payload = parse_password_reset_token(token)
    if payload is None:
        return False
    return is_password_reset_payload_valid_for_user(payload, user)


def password_reset_confirm_url(request, token: str) -> str:
    return request.build_absolute_uri(reverse("accounts:password_reset_confirm", kwargs={"token": token}))


def send_password_reset_message(
    *,
    request=None,
    user: User,
    token: str | None = None,
    reset_url_value: str | None = None,
    provider: str = EMAIL_PROVIDER_RESEND,
) -> int:
    if not user.email:
        raise ValueError("password reset requires a user email")

    if reset_url_value:
        url = reset_url_value
    elif request is not None and token:
        url = password_reset_confirm_url(request, token)
    else:
        raise ValueError("password reset requires a reset URL or request/token pair")

    ttl_label = format_password_reset_ttl_label()
    message = (
        f"你好，{user.username}：\n\n"
        "我们收到了通过邮箱修改账号密码的请求。请点击下面的链接完成邮箱验证并设置新密码：\n"
        f"{url}\n\n"
        f"该链接将在 {ttl_label} 后失效，且修改密码后会自动失效。\n"
        "如果这不是你本人的操作，请忽略本邮件，你的账号密码不会被更改。"
    )
    return deliver_provider_email(
        subject="【春秋乱世庄园主】邮箱验证与密码修改",
        message=message,
        recipient_email=user.email,
        provider=provider,
    )
