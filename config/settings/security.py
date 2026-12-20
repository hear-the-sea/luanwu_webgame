"""
Security configuration - CSRF, CORS, SSL, HSTS, etc.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from common.utils.config_validation import is_placeholder_value, is_valid_production_sender_email
from core.utils.network import parse_ip_network

from .base import (
    BASE_DIR,
    DEBUG,
    DEFAULT_FROM_EMAIL,
    EMAIL_BACKEND,
    EMAIL_BREVO_HOST,
    EMAIL_BREVO_HOST_PASSWORD,
    EMAIL_BREVO_HOST_USER,
    EMAIL_RESEND_HOST,
    EMAIL_RESEND_HOST_PASSWORD,
    EMAIL_RESEND_HOST_USER,
    RUNNING_TESTS,
    TRUSTED_PROXY_IPS,
    _production_default_flag,
    env,
)

_SMTP_EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
_LOWERCASE_DNS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _validate_production_csrf_origins(*, strict_mode: bool, origins: list[str]) -> None:
    if not strict_mode:
        return
    if not origins:
        raise RuntimeError(
            "DJANGO_CSRF_TRUSTED_ORIGINS must be set in production. " "Provide comma-separated https:// origins."
        )
    for origin in origins:
        parsed = urlsplit(origin)
        hostname = parsed.hostname
        try:
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError(
                f"DJANGO_CSRF_TRUSTED_ORIGINS entry {origin!r} must have a valid port in 1..65535."
            ) from exc

        host_valid = False
        expected_netloc = ""
        if hostname:
            if parsed.netloc.startswith("["):
                if "%" in hostname:
                    host_valid = False
                else:
                    try:
                        ipv6 = ipaddress.IPv6Address(hostname)
                    except ValueError:
                        host_valid = False
                    else:
                        host_valid = ipv6.scope_id is None and hostname == hostname.lower()
                        expected_netloc = f"[{hostname}]"
            elif _LOWERCASE_DNS_HOST_RE.match(hostname):
                labels = hostname.split(".")
                if labels[-1].isdigit():
                    try:
                        ipv4 = ipaddress.IPv4Address(hostname)
                    except ValueError:
                        host_valid = False
                    else:
                        host_valid = str(ipv4) == hostname
                        expected_netloc = hostname
                else:
                    host_valid = True
                    expected_netloc = hostname
        if port is not None:
            if not (1 <= port <= 65535):
                host_valid = False
            expected_netloc = f"{expected_netloc}:{port}"

        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or not host_valid
            or "*" in origin
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
            or origin != f"https://{expected_netloc}"
        ):
            raise RuntimeError(
                f"DJANGO_CSRF_TRUSTED_ORIGINS entry {origin!r} must be an explicit https:// origin "
                "without wildcards, userinfo, path, query, or fragment."
            )


def _validate_proxy_ssl_configuration(
    *,
    strict_mode: bool,
    use_proxy: bool,
    trusted_proxy_ips: list[str],
) -> None:
    if not (strict_mode and use_proxy):
        return
    if not trusted_proxy_ips:
        raise RuntimeError("DJANGO_TRUSTED_PROXY_IPS must be configured when DJANGO_USE_PROXY=1 in production.")
    for entry in trusted_proxy_ips:
        network = parse_ip_network(entry)
        if network is None:
            raise RuntimeError(f"DJANGO_TRUSTED_PROXY_IPS entry {entry!r} must be a valid IP address or CIDR.")
        if network.prefixlen == 0:
            raise RuntimeError(f"DJANGO_TRUSTED_PROXY_IPS entry {entry!r} must not trust an unrestricted /0 network.")


def _validate_production_email_config(
    *,
    strict_mode: bool,
    email_backend: str,
    email_host: str,
    email_host_user: str,
    email_host_password: str,
    default_from_email: str,
    brevo_host: str = "",
    brevo_user: str = "",
    brevo_password: str = "",
) -> None:
    if not strict_mode:
        return
    if email_backend != _SMTP_EMAIL_BACKEND:
        raise RuntimeError(
            f"Production requires EMAIL_BACKEND={_SMTP_EMAIL_BACKEND} (got {email_backend!r}). "
            "Set EMAIL_HOST (or EMAIL_RESEND_HOST) and SMTP credentials explicitly."
        )
    required_primary = {
        "EMAIL_HOST/EMAIL_RESEND_HOST": email_host,
        "EMAIL_HOST_USER/EMAIL_RESEND_HOST_USER": email_host_user,
        "EMAIL_HOST_PASSWORD/EMAIL_RESEND_HOST_PASSWORD": email_host_password,
    }
    for name, value in required_primary.items():
        if not str(value or "").strip() or is_placeholder_value(value):
            raise RuntimeError(f"Production requires a non-placeholder {name} for SMTP email delivery.")

    if not is_valid_production_sender_email(default_from_email):
        raise RuntimeError("Production requires a valid non-example DEFAULT_FROM_EMAIL.")

    brevo_values = {
        "BREVO_EMAIL_HOST": brevo_host,
        "BREVO_EMAIL_HOST_USER": brevo_user,
        "BREVO_EMAIL_HOST_PASSWORD": brevo_password,
    }
    if any(str(value or "").strip() for value in brevo_values.values()):
        for name, value in brevo_values.items():
            if not str(value or "").strip() or is_placeholder_value(value):
                raise RuntimeError(f"Incomplete or placeholder secondary SMTP setting: {name}.")


def _validate_dotenv_permissions(dotenv_path: Path) -> None:
    """Reject dotenv files that expose secrets to group or other users."""

    if not dotenv_path.is_file():
        return

    mode = stat.S_IMODE(dotenv_path.stat().st_mode)
    if mode & 0o077:
        raise RuntimeError(
            f"{dotenv_path.name} must not be readable by group or other users; "
            "run 'chmod 600 .env' on the deployment host."
        )


if not DEBUG and not RUNNING_TESTS and env("DJANGO_ENFORCE_DOTENV_PERMISSIONS", "1") == "1":
    _validate_dotenv_permissions(BASE_DIR / ".env")

# Security: SECRET_KEY must be set via environment variable in production
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if not DEBUG:
        raise RuntimeError(
            "DJANGO_SECRET_KEY must be set in environment for production. "
            "Generate one with: python -c 'from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())'"
        )
    import warnings

    from django.core.management.utils import get_random_secret_key

    SECRET_KEY = get_random_secret_key()
    warnings.warn(
        "DJANGO_SECRET_KEY not set. Using temporary random key for development only. "
        "Run 'python -c \"from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())\"' to generate one.",
        RuntimeWarning,
    )

if not DEBUG and (
    SECRET_KEY == "please-change-me-in-production"
    or len(SECRET_KEY) < 50
    or len(set(SECRET_KEY)) < 5
    or SECRET_KEY.startswith("django-insecure-")
):
    raise RuntimeError(
        "DJANGO_SECRET_KEY must be at least 50 characters, contain at least 5 unique characters, "
        "and must not use public placeholder or django-insecure- values in production."
    )

# ALLOWED_HOSTS configuration
allowed_hosts_str = env("DJANGO_ALLOWED_HOSTS", "")
ALLOWED_HOSTS = []
if allowed_hosts_str:
    ALLOWED_HOSTS = [host.strip() for host in allowed_hosts_str.split(",") if host.strip() and host.strip() != "*"]

if not DEBUG and not ALLOWED_HOSTS:
    raise RuntimeError(
        "ALLOWED_HOSTS must be set in production environment. "
        "Set DJANGO_ALLOWED_HOSTS in your environment with comma-separated domains."
    )

if DEBUG and not ALLOWED_HOSTS:
    ALLOWED_HOSTS = ["localhost", "127.0.0.1"]

# Session Security
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

# CSRF Security
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_HTTPONLY = False  # Allow frontend JavaScript to read CSRF token
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_FAILURE_VIEW = "core.views.csrf.csrf_failure"

csrf_origins_str = env("DJANGO_CSRF_TRUSTED_ORIGINS", "")
CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in csrf_origins_str.split(",") if origin.strip()]
_strict_security_config = (
    env("DJANGO_STRICT_INFRA_CONFIG", _production_default_flag(debug=DEBUG, running_tests=RUNNING_TESTS)) == "1"
)
_validate_production_csrf_origins(strict_mode=_strict_security_config, origins=CSRF_TRUSTED_ORIGINS)

# SSL/HTTPS Configuration
SECURE_SSL_REDIRECT = env("DJANGO_SECURE_SSL_REDIRECT", "1" if not DEBUG else "0") == "1"

_use_proxy = env("DJANGO_USE_PROXY", "0") == "1"
_validate_proxy_ssl_configuration(
    strict_mode=_strict_security_config,
    use_proxy=_use_proxy,
    trusted_proxy_ips=TRUSTED_PROXY_IPS,
)
SECURE_PROXY_SSL_HEADER: tuple[str, str] | None
if _use_proxy:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
else:
    SECURE_PROXY_SSL_HEADER = None

_validate_production_email_config(
    strict_mode=_strict_security_config,
    email_backend=EMAIL_BACKEND,
    email_host=EMAIL_RESEND_HOST,
    email_host_user=EMAIL_RESEND_HOST_USER,
    email_host_password=EMAIL_RESEND_HOST_PASSWORD,
    default_from_email=DEFAULT_FROM_EMAIL,
    brevo_host=EMAIL_BREVO_HOST,
    brevo_user=EMAIL_BREVO_HOST_USER,
    brevo_password=EMAIL_BREVO_HOST_PASSWORD,
)

# HSTS Configuration
SECURE_HSTS_SECONDS = int(env("DJANGO_SECURE_HSTS_SECONDS", "31536000" if not DEBUG else "0"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG

# Content Security
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# File Upload Limits
FILE_UPLOAD_MAX_MEMORY_SIZE = int(env("DJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE", str(10 * 1024 * 1024)))
DATA_UPLOAD_MAX_MEMORY_SIZE = int(env("DJANGO_DATA_UPLOAD_MAX_MEMORY_SIZE", str(10 * 1024 * 1024)))

# Referrer Policy
SECURE_REFERRER_POLICY = "same-origin"

# CORS Configuration
CORS_ALLOW_CREDENTIALS = True

cors_allowed_origins_str = env("DJANGO_CORS_ALLOWED_ORIGINS", "")
CORS_ALLOWED_ORIGINS = [origin.strip() for origin in cors_allowed_origins_str.split(",") if origin.strip()]

if DEBUG and not CORS_ALLOWED_ORIGINS:
    CORS_ALLOWED_ORIGINS = [
        "http://localhost:3000",
        "http://localhost:8000",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:8000",
    ]

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "hx-request",
    "hx-current-url",
    "hx-target",
    "hx-trigger",
]

CORS_ALLOW_METHODS = [
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
]
