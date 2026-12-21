from __future__ import annotations

import hashlib
import logging
import threading
import time
from functools import wraps
from typing import Callable

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.html import escape

from core.utils.http import is_json_request
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.network import get_client_ip
from core.utils.responses import json_error
from core.utils.validation import safe_redirect_url

logger = logging.getLogger(__name__)

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_MEMCACHE_KEY_LIMIT = 250
_LOCAL_FALLBACK_MAX_KEYS = 4096
_local_fallback_lock = threading.Lock()
_local_fallback_buckets: dict[str, tuple[int, float]] = {}


def clear_local_rate_limit_fallback() -> None:
    """清空进程内限流降级计数（供测试隔离使用）。"""
    with _local_fallback_lock:
        _local_fallback_buckets.clear()


def _increment_local_fallback_counter(cache_key: str, window_seconds: int) -> int:
    """缓存不可用时的有界进程内固定窗口计数器。"""
    now = time.monotonic()
    with _local_fallback_lock:
        entry = _local_fallback_buckets.get(cache_key)
        if entry is None or entry[1] <= now:
            if len(_local_fallback_buckets) >= _LOCAL_FALLBACK_MAX_KEYS:
                expired_keys = [
                    key for key, (_count, expires_at) in _local_fallback_buckets.items() if expires_at <= now
                ]
                for key in expired_keys:
                    _local_fallback_buckets.pop(key, None)
                if len(_local_fallback_buckets) >= _LOCAL_FALLBACK_MAX_KEYS:
                    _local_fallback_buckets.pop(next(iter(_local_fallback_buckets)), None)
            _local_fallback_buckets[cache_key] = (1, now + window_seconds)
            return 1
        next_count = entry[0] + 1
        _local_fallback_buckets[cache_key] = (next_count, entry[1])
        return next_count


def _cache_error_response(is_json: bool, error_message: str, request: HttpRequest, redirect_url: str | None = None):
    if is_json:
        return json_error("系统繁忙，请稍后再试", status=503)

    messages.error(request, error_message)
    if redirect_url:
        return redirect(redirect_url)

    next_url = safe_redirect_url(request, request.POST.get("next"), "")
    if next_url:
        return redirect(next_url)
    return redirect(safe_redirect_url(request, request.META.get("HTTP_REFERER"), "/"))


def _default_identifier(request: HttpRequest) -> str:
    user = getattr(request, "user", None)
    if user and getattr(user, "is_authenticated", False):
        return f"user:{user.pk}"
    ip = get_client_ip(request, trust_proxy=True)
    return f"ip:{ip}"


def _validate_rate_limit_options(limit: int, window_seconds: int) -> None:
    if limit <= 0:
        raise AssertionError("rate limit requires positive limit")
    if window_seconds <= 0:
        raise AssertionError("rate limit requires positive window_seconds")


def _should_bypass_rate_limit(request: HttpRequest, include_safe_methods: bool) -> bool:
    if not include_safe_methods and request.method in _SAFE_METHODS:
        return True

    user = getattr(request, "user", None)
    return bool(user and (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)))


def _safe_identifier(request: HttpRequest, key_func: Callable[[HttpRequest], str] | None = None) -> str:
    raw_identifier = key_func(request) if key_func else _default_identifier(request)
    identifier = str(raw_identifier).strip() if raw_identifier is not None else ""
    if identifier:
        return identifier
    return _default_identifier(request)


def _is_cache_safe_identifier(identifier: str) -> bool:
    return bool(identifier) and all(33 <= ord(ch) <= 126 for ch in identifier)


def _build_cache_key(scope: str, identifier: str) -> str:
    safe_scope = str(scope or "").strip()
    if not _is_cache_safe_identifier(safe_scope):
        safe_scope = "default"

    base = f"rl:{safe_scope}:"
    candidate = f"{base}{identifier}"
    if len(candidate) <= _MEMCACHE_KEY_LIMIT and _is_cache_safe_identifier(identifier):
        return candidate

    digest_source = f"{scope}|{identifier}"
    digest = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
    scope_prefix = safe_scope[:32] or "default"
    return f"rl:{scope_prefix}:h:{digest}"


def _increment_cache_counter(cache_key: str, window_seconds: int) -> int:
    # 窗口内 95%+ 请求已存在键，先 incr 可将正常路径从 2 次 RTT 降为 1 次；
    # 首次命中或键已过期时再走 add 建键，兼容所有缓存后端与并发创建竞争。
    try:
        return int(cache.incr(cache_key))
    except ValueError:
        if cache.add(cache_key, 1, timeout=window_seconds):
            return 1
        try:
            return int(cache.incr(cache_key))
        except ValueError:
            cache.set(cache_key, 1, timeout=window_seconds)
            return 1


def _get_rate_limit_count(cache_key: str, window_seconds: int, log_prefix: str) -> int | None:
    try:
        return _increment_cache_counter(cache_key, window_seconds)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.error("%s cache backend unavailable", log_prefix, exc_info=True)
        return None


def rate_limit_json(
    scope: str,
    *,
    limit: int,
    window_seconds: int,
    key_func: Callable[[HttpRequest], str] | None = None,
    error_message: str = "请求过于频繁，请稍后再试",
    include_safe_methods: bool = False,
) -> Callable:
    """
    Lightweight, cache-backed rate limiting for JSON views.

    This is intended for non-DRF endpoints (plain Django views).
    Fails closed (503) if cache is unavailable to keep critical operations safe.
    """
    _validate_rate_limit_options(limit, window_seconds)

    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        def wrapped(request: HttpRequest, *args, **kwargs):
            if _should_bypass_rate_limit(request, include_safe_methods):
                return view_func(request, *args, **kwargs)

            identifier = _safe_identifier(request, key_func)
            cache_key = _build_cache_key(scope, identifier)
            count = _get_rate_limit_count(cache_key, window_seconds, "Rate limit")
            if count is None:
                return _cache_error_response(True, error_message, request)

            if count > limit:
                return json_error(error_message, status=429)
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


def rate_limit_redirect(
    scope: str,
    *,
    limit: int,
    window_seconds: int,
    key_func: Callable[[HttpRequest], str] | None = None,
    error_message: str = "操作过于频繁，请稍后再试",
    redirect_url: str | None = None,
    include_safe_methods: bool = False,
    fallback_to_local: bool = False,
) -> Callable:
    """
    Lightweight, cache-backed rate limiting for redirect-based views.

    Returns a safe redirect with error message if cache is unavailable unless
    ``fallback_to_local=True`` is enabled for non-critical anti-spam throttles.
    """
    _validate_rate_limit_options(limit, window_seconds)

    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        def wrapped(request: HttpRequest, *args, **kwargs):
            if _should_bypass_rate_limit(request, include_safe_methods):
                return view_func(request, *args, **kwargs)

            wants_json = is_json_request(request)
            identifier = _safe_identifier(request, key_func)
            cache_key = _build_cache_key(scope, identifier)
            count = _get_rate_limit_count(cache_key, window_seconds, "Rate limit redirect")
            if count is None:
                if fallback_to_local:
                    count = _increment_local_fallback_counter(cache_key, window_seconds)
                elif wants_json:
                    return json_error("系统繁忙，请稍后再试", status=503)
                else:
                    return _cache_error_response(False, "系统繁忙，请稍后再试", request, redirect_url)

            if count > limit:
                if wants_json:
                    return json_error(error_message, status=429)
                return _cache_error_response(False, error_message, request, redirect_url)
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


def _get_rate_limit_count_with_local_fallback(cache_key: str, window_seconds: int, log_prefix: str) -> int:
    count = _get_rate_limit_count(cache_key, window_seconds, log_prefix)
    if count is None:
        return _increment_local_fallback_counter(cache_key, window_seconds)
    return count


def _too_many_requests_page_response(
    request: HttpRequest, error_message: str, retry_after_seconds: int
) -> HttpResponse:
    retry_after = str(max(1, int(retry_after_seconds)))
    if is_json_request(request):
        json_response = json_error(error_message, status=429)
        json_response["Retry-After"] = retry_after
        return json_response

    escaped_message = escape(error_message)
    body = (
        "<!DOCTYPE html>"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
        "<title>请求过于频繁 - 春秋乱世庄园主</title></head>"
        '<body style="font-family:sans-serif;max-width:480px;margin:4rem auto;padding:1.5rem;text-align:center;'
        'background:#fdf8ee;color:#3d2b1f;border:1px solid #d4a359;border-radius:8px;">'
        f"<h2>{escaped_message}</h2>"
        f"<p>当前页面访问频率过高，请等待约 {retry_after} 秒后再刷新重试。</p>"
        '<p><a href="/" style="color:#8b4513;">返回首页</a></p>'
        "</body></html>"
    )
    response = HttpResponse(body, status=429, content_type="text/html; charset=utf-8")
    response["Retry-After"] = retry_after
    return response


def rate_limit_page_get(
    scope: str,
    *,
    user_limit: int | None = None,
    ip_limit: int | None = None,
    window_seconds: int | None = None,
    retry_after_seconds: int = 5,
    error_message: str = "页面访问过于频繁，请稍后再试",
    enabled_setting: str = "HEAVY_PAGE_GET_RATE_LIMIT_ENABLED",
    user_limit_setting: str = "HEAVY_PAGE_GET_USER_LIMIT",
    ip_limit_setting: str = "HEAVY_PAGE_GET_IP_LIMIT",
    window_setting: str = "HEAVY_PAGE_GET_WINDOW_SECONDS",
) -> Callable:
    """
    Gentle dual-dimension (per-user + per-IP) rate limiter for heavy GET/HEAD pages.

    Returns HTTP 429 with ``Retry-After`` instead of redirecting back to the same URL,
    skips staff/superusers, and falls back to bounded in-process counters if Redis is
    unavailable so read-only page loads degrade gracefully.
    """
    if user_limit is not None and user_limit < 0:
        raise AssertionError("rate_limit_page_get requires non-negative user_limit")
    if ip_limit is not None and ip_limit < 0:
        raise AssertionError("rate_limit_page_get requires non-negative ip_limit")
    if window_seconds is not None and window_seconds <= 0:
        raise AssertionError("rate_limit_page_get requires positive window_seconds")

    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        def wrapped(request: HttpRequest, *args, **kwargs):
            if request.method not in {"GET", "HEAD"}:
                return view_func(request, *args, **kwargs)
            if not getattr(settings, enabled_setting, True):
                return view_func(request, *args, **kwargs)
            if _should_bypass_rate_limit(request, include_safe_methods=True):
                return view_func(request, *args, **kwargs)

            effective_window = (
                window_seconds if window_seconds is not None else max(1, int(getattr(settings, window_setting, 60)))
            )
            effective_user_limit = (
                user_limit if user_limit is not None else max(0, int(getattr(settings, user_limit_setting, 30)))
            )
            effective_ip_limit = (
                ip_limit if ip_limit is not None else max(0, int(getattr(settings, ip_limit_setting, 90)))
            )

            checks: list[tuple[str, str, int]] = []
            user = getattr(request, "user", None)
            if effective_user_limit > 0 and user and getattr(user, "is_authenticated", False):
                checks.append(("user", f"user:{user.pk}", effective_user_limit))
            if effective_ip_limit > 0:
                client_ip = get_client_ip(request, trust_proxy=True)
                checks.append(("ip", f"ip:{client_ip}", effective_ip_limit))

            for dimension, identifier, limit in checks:
                cache_key = _build_cache_key(f"{scope}:{dimension}", identifier)
                count = _get_rate_limit_count_with_local_fallback(
                    cache_key,
                    effective_window,
                    "Rate limit page GET",
                )
                if count > limit:
                    logger.warning(
                        "Heavy page GET rate limited: scope=%s dimension=%s identifier=%s count=%s limit=%s window=%ss",
                        scope,
                        dimension,
                        identifier,
                        count,
                        limit,
                        effective_window,
                    )
                    return _too_many_requests_page_response(request, error_message, retry_after_seconds)

            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator
