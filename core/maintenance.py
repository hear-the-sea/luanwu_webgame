"""全站维护/停服拦截配置解析与状态判定（HTTP 与 WebSocket 共用）。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http import HttpRequest
from django.utils import timezone

logger = logging.getLogger(__name__)

DEFAULT_MAINTENANCE_ALLOWED_USERNAMES = ("admin",)
DEFAULT_MAINTENANCE_REOPEN_DISPLAY = "待定"
DEFAULT_MAINTENANCE_SHOW_DOMAIN_NOTICE = False
DEFAULT_MAINTENANCE_NEW_URL = ""
DEFAULT_MAINTENANCE_NEW_DOMAIN = ""
DEFAULT_MAINTENANCE_LEGACY_DOMAIN = ""

MAINTENANCE_EXEMPT_EXACT_PATHS = frozenset(
    {
        "/health/live",
        "/health/live/",
        "/health/ready",
        "/health/ready/",
        "/favicon.ico",
        "/sw.js",
        "/admin/login",
        "/admin/login/",
        "/admin/logout",
        "/admin/logout/",
    }
)
MAINTENANCE_EXEMPT_PREFIXES = (
    "/static/",
    "/media/",
)
_ADMIN_ENTRY_PATHS = frozenset({"/admin", "/admin/"})


def parse_maintenance_datetime(raw_value: object) -> datetime | None:
    """解析维护生效/结束时间；未显式带时区时按 Django 默认时区（Asia/Shanghai）解释。"""
    text = str(raw_value or "").strip()
    if not text:
        return None
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        logger.error("Invalid site maintenance datetime configuration: %r", raw_value)
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_default_timezone())
    return parsed


def get_maintenance_start_at() -> datetime | None:
    return parse_maintenance_datetime(getattr(settings, "SITE_MAINTENANCE_START_AT", ""))


def get_maintenance_end_at() -> datetime | None:
    return parse_maintenance_datetime(getattr(settings, "SITE_MAINTENANCE_END_AT", ""))


def get_maintenance_allowed_usernames() -> frozenset[str]:
    raw = getattr(settings, "SITE_MAINTENANCE_ALLOWED_USERNAMES", DEFAULT_MAINTENANCE_ALLOWED_USERNAMES)
    if isinstance(raw, str):
        items = (part.strip().lower() for part in raw.split(","))
    else:
        items = (str(part or "").strip().lower() for part in raw)
    allowed = frozenset(item for item in items if item)
    return allowed or frozenset(DEFAULT_MAINTENANCE_ALLOWED_USERNAMES)


def is_site_maintenance_active(*, now: datetime | None = None) -> bool:
    """判断当前是否处于全站维护/停服拦截窗口。"""
    if bool(getattr(settings, "SITE_MAINTENANCE_ENABLED", False)):
        return True

    start_at = get_maintenance_start_at()
    if start_at is None:
        return False

    current_time = now or timezone.now()
    if current_time < start_at:
        return False

    end_at = get_maintenance_end_at()
    if end_at is not None and current_time >= end_at:
        return False

    return True


def seconds_until_maintenance_start(*, now: datetime | None = None) -> float | None:
    """若配置了尚未到点的定时切服时间，返回距离生效的剩余秒数，否则返回 None。"""
    if bool(getattr(settings, "SITE_MAINTENANCE_ENABLED", False)):
        return 0.0
    start_at = get_maintenance_start_at()
    if start_at is None:
        return None
    current_time = now or timezone.now()
    remaining = (start_at - current_time).total_seconds()
    return max(0.0, remaining)


def is_maintenance_bypass_user(user: object | None) -> bool:
    """仅放行处于激活状态且在白名单中的管理员账号（默认仅 admin）。"""
    if user is None:
        return False
    if not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    username = str(getattr(user, "username", "") or "").strip().lower()
    if not username:
        return False
    return username in get_maintenance_allowed_usernames()


def is_maintenance_exempt_path(path: str, *, user: object | None = None) -> bool:
    """判定无需被维护页拦截的系统/管理员登录路径。"""
    normalized_path = str(path or "")
    if normalized_path in MAINTENANCE_EXEMPT_EXACT_PATHS:
        return True
    if any(normalized_path.startswith(prefix) for prefix in MAINTENANCE_EXEMPT_PREFIXES):
        return True
    # 未登录访问 /admin/ 时放行给 Django Admin 跳转至 /admin/login/，方便 admin 登录。
    if normalized_path in _ADMIN_ENTRY_PATHS and not getattr(user, "is_authenticated", False):
        return True
    return False


def _extract_request_hostname(request: HttpRequest) -> str:
    try:
        host = request.get_host()
    except (DisallowedHost, KeyError, AttributeError):
        host = str(request.META.get("HTTP_HOST", "") or "")
    return host.split(":", 1)[0].strip().lower()


def get_maintenance_display_config() -> dict[str, Any]:
    reopen_display = str(
        getattr(settings, "SITE_MAINTENANCE_REOPEN_DISPLAY", DEFAULT_MAINTENANCE_REOPEN_DISPLAY)
        or DEFAULT_MAINTENANCE_REOPEN_DISPLAY
    ).strip()
    show_domain_notice = bool(
        getattr(settings, "SITE_MAINTENANCE_SHOW_DOMAIN_NOTICE", DEFAULT_MAINTENANCE_SHOW_DOMAIN_NOTICE)
    )
    new_url = str(
        getattr(settings, "SITE_MAINTENANCE_NEW_URL", DEFAULT_MAINTENANCE_NEW_URL) or DEFAULT_MAINTENANCE_NEW_URL
    ).strip()
    new_domain = str(
        getattr(settings, "SITE_MAINTENANCE_NEW_DOMAIN", DEFAULT_MAINTENANCE_NEW_DOMAIN)
        or DEFAULT_MAINTENANCE_NEW_DOMAIN
    ).strip()
    legacy_domain = str(
        getattr(settings, "SITE_MAINTENANCE_LEGACY_DOMAIN", DEFAULT_MAINTENANCE_LEGACY_DOMAIN)
        or DEFAULT_MAINTENANCE_LEGACY_DOMAIN
    ).strip()
    custom_message = str(getattr(settings, "SITE_MAINTENANCE_MESSAGE", "") or "").strip()
    return {
        "reopen_display": reopen_display,
        "show_domain_notice": show_domain_notice,
        "new_url": new_url,
        "new_domain": new_domain,
        "legacy_domain": legacy_domain,
        "custom_message": custom_message,
    }


def build_maintenance_error_message() -> str:
    cfg = get_maintenance_display_config()
    if cfg["show_domain_notice"] and cfg["new_domain"]:
        legacy_hint = f"旧网址（{cfg['legacy_domain']}）即将作废" if cfg["legacy_domain"] else "旧网址即将作废"
        return (
            f"服务器停服维护中，预计恢复时间：{cfg['reopen_display']}。"
            f"请收藏并改用新网址 {cfg['new_domain']}，{legacy_hint}。"
        )
    return f"服务器停服维护中，预计恢复时间：{cfg['reopen_display']}，感谢你的理解与支持。"


def get_maintenance_template_context(request: HttpRequest) -> dict[str, Any]:
    cfg = get_maintenance_display_config()
    hostname = _extract_request_hostname(request)
    legacy_domain = cfg["legacy_domain"].lower()
    is_legacy_host = bool(legacy_domain and (hostname == legacy_domain or hostname.endswith(f".{legacy_domain}")))
    return {
        **cfg,
        "request_hostname": hostname,
        "is_legacy_host": is_legacy_host,
    }


__all__ = [
    "DEFAULT_MAINTENANCE_ALLOWED_USERNAMES",
    "DEFAULT_MAINTENANCE_LEGACY_DOMAIN",
    "DEFAULT_MAINTENANCE_NEW_DOMAIN",
    "DEFAULT_MAINTENANCE_NEW_URL",
    "DEFAULT_MAINTENANCE_REOPEN_DISPLAY",
    "MAINTENANCE_EXEMPT_EXACT_PATHS",
    "MAINTENANCE_EXEMPT_PREFIXES",
    "build_maintenance_error_message",
    "get_maintenance_allowed_usernames",
    "get_maintenance_display_config",
    "get_maintenance_end_at",
    "get_maintenance_start_at",
    "get_maintenance_template_context",
    "is_maintenance_bypass_user",
    "is_maintenance_exempt_path",
    "is_site_maintenance_active",
    "parse_maintenance_datetime",
    "seconds_until_maintenance_start",
]
