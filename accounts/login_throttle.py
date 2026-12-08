"""Shared login-attempt throttling and fail-closed local cache fallback."""

from __future__ import annotations

import logging
import time
import unicodedata
from threading import Lock
from typing import Any, Callable, Protocol

from django.conf import settings
from django.core.cache import cache

from core.config import SECURITY
from core.utils.infrastructure import DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.network import get_client_ip

logger = logging.getLogger(__name__)

LOGIN_ATTEMPT_LIMIT = SECURITY.LOGIN_ATTEMPT_LIMIT
LOGIN_IP_ATTEMPT_LIMIT = SECURITY.LOGIN_IP_ATTEMPT_LIMIT
LOGIN_ATTEMPT_WINDOW = SECURITY.LOGIN_ATTEMPT_WINDOW
LOGIN_LOCKOUT_DURATION = SECURITY.LOGIN_LOCKOUT_DURATION
LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS = DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS

_LOCAL_LOGIN_CACHE: dict[str, tuple[object, float, bool]] = {}
_LOCAL_LOGIN_CACHE_GUARD = Lock()
_LOCAL_LOGIN_CACHE_MAX_SIZE = 5000
_CACHE_MISS = object()


class DegradedCounterIncrementer(Protocol):
    def __call__(self, component: str, *, cache_unavailable: bool = False) -> None: ...


def normalize_login_throttle_username(username: str | None) -> str | None:
    normalized = unicodedata.normalize("NFKC", str(username or "")).strip().casefold()
    return normalized or None


def login_attempt_keys(ip: str, username: str | None = None) -> tuple[str, str | None]:
    username = normalize_login_throttle_username(username)
    return f"login_attempts:ip:{ip}", f"login_attempts:user:{username}" if username else None


def login_lock_keys(ip: str, username: str | None = None) -> tuple[str, str | None]:
    username = normalize_login_throttle_username(username)
    return f"login_lock:ip:{ip}", f"login_lock:user:{username}" if username else None


def get_login_client_ip(request: Any) -> str:
    return get_client_ip(request, trust_proxy=True)


def get_login_attempt_key(request: Any, username: str | None = None) -> tuple[str, str | None]:
    return login_attempt_keys(get_login_client_ip(request), username)


def get_login_lock_key(request: Any, username: str | None = None) -> tuple[str, str | None]:
    return login_lock_keys(get_login_client_ip(request), username)


def _cleanup_local_login_cache(now: float) -> None:
    expired_keys = [key for key, (_value, expire_at, _unsynced) in _LOCAL_LOGIN_CACHE.items() if expire_at <= now]
    for key in expired_keys[:1000]:
        _LOCAL_LOGIN_CACHE.pop(key, None)

    if len(_LOCAL_LOGIN_CACHE) <= _LOCAL_LOGIN_CACHE_MAX_SIZE:
        return

    for key, _value in sorted(_LOCAL_LOGIN_CACHE.items(), key=lambda item: item[1][1])[:500]:
        _LOCAL_LOGIN_CACHE.pop(key, None)


def local_login_cache_get(key: str, default: Any = None, *, unsynced_only: bool = False) -> Any:
    now = time.monotonic()
    with _LOCAL_LOGIN_CACHE_GUARD:
        record = _LOCAL_LOGIN_CACHE.get(key)
        if record is None:
            return default
        value, expire_at, unsynced = record
        if expire_at <= now:
            _LOCAL_LOGIN_CACHE.pop(key, None)
            return default
        return value if not unsynced_only or unsynced else default


def local_login_cache_set(
    key: str,
    value: Any,
    timeout: int,
    *,
    unsynced: bool = False,
    refresh: bool = True,
) -> None:
    now = time.monotonic()
    expire_at = now + max(1, int(timeout))
    with _LOCAL_LOGIN_CACHE_GUARD:
        record = _LOCAL_LOGIN_CACHE.get(key)
        # 共享缓存读取只补充镜像，不延长已知锁的本地有效期。
        if not refresh and record is not None and record[1] > now and record[0] == value:
            _LOCAL_LOGIN_CACHE[key] = (value, min(expire_at, record[1]), unsynced)
            return
        _LOCAL_LOGIN_CACHE[key] = (value, expire_at, unsynced)
        if len(_LOCAL_LOGIN_CACHE) > _LOCAL_LOGIN_CACHE_MAX_SIZE:
            _cleanup_local_login_cache(time.monotonic())


def local_login_cache_delete(key: str, *, synced_only: bool = False) -> None:
    with _LOCAL_LOGIN_CACHE_GUARD:
        record = _LOCAL_LOGIN_CACHE.get(key)
        if synced_only and record is not None and record[2]:
            return
        _LOCAL_LOGIN_CACHE.pop(key, None)


def normalize_lock_ttl(lock_key: str, *, lockout_duration: int | None = None) -> int:
    fallback_duration = LOGIN_LOCKOUT_DURATION if lockout_duration is None else lockout_duration
    if not hasattr(cache, "ttl"):
        return fallback_duration
    try:
        ttl = cache.ttl(lock_key)
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to read lock TTL from cache: key=%s",
            lock_key,
            exc_info=True,
            extra={"degraded": True, "component": "login_cache"},
        )
        return fallback_duration
    if ttl is None:
        return fallback_duration
    try:
        ttl_int = int(ttl)
    except (TypeError, ValueError):
        return fallback_duration
    if ttl_int < 0:
        return fallback_duration
    return ttl_int


def safe_cache_get(key: str, default: Any = None) -> Any:
    local_value = local_login_cache_get(key, default)
    try:
        cached = cache.get(key, _CACHE_MISS)
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to read cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": "login_cache"},
        )
        return local_value
    if cached is _CACHE_MISS or cached is None:
        # 清理已失效的共享镜像；写入失败的降级锁仍按原本地期限生效。
        local_login_cache_delete(key, synced_only=True)
        missing_default = default if cached is _CACHE_MISS else None
        return local_login_cache_get(key, missing_default, unsynced_only=True)
    timeout = normalize_lock_ttl(key, lockout_duration=max(LOGIN_ATTEMPT_WINDOW, LOGIN_LOCKOUT_DURATION))
    local_login_cache_set(key, cached, timeout=timeout, refresh=False)
    return cached


def safe_cache_set(key: str, value: Any, timeout: int) -> None:
    unsynced = False
    try:
        cache_backend: Any = cache
        unsynced = cache_backend.set(key, value, timeout=timeout) is False
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        unsynced = True
        logger.warning(
            "Failed to write cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": "login_cache"},
        )
    local_login_cache_set(key, value, timeout=timeout, unsynced=unsynced)


def safe_cache_delete(key: str) -> None:
    local_login_cache_delete(key)
    try:
        cache.delete(key)
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to delete cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": "login_cache"},
        )


def _fallback_debug_attempt_counter(
    key: str,
    *,
    login_attempt_window: int,
    safe_get: Callable[..., Any],
    safe_set: Callable[..., None],
) -> int:
    attempts = 1
    try:
        raw_attempts = safe_get(key, 0)
        attempts = int(raw_attempts or 0) + 1
    except (TypeError, ValueError):
        attempts = 1
    safe_set(key, attempts, timeout=login_attempt_window)
    return attempts


def increment_attempt_counter(
    key: str,
    *,
    limit: int | None = None,
    cache_obj: Any | None = None,
    settings_obj: Any | None = None,
    login_attempt_window: int | None = None,
    safe_get: Callable[..., Any] | None = None,
    safe_set: Callable[..., None] | None = None,
    local_set: Callable[..., None] | None = None,
    increment_degraded_counter: DegradedCounterIncrementer | None = None,
) -> int:
    active_cache = cache if cache_obj is None else cache_obj
    active_settings = settings if settings_obj is None else settings_obj
    attempt_limit = LOGIN_ATTEMPT_LIMIT if limit is None else limit
    attempt_window = LOGIN_ATTEMPT_WINDOW if login_attempt_window is None else login_attempt_window
    active_safe_get = safe_cache_get if safe_get is None else safe_get
    active_safe_set = safe_cache_set if safe_set is None else safe_set
    active_local_set = local_login_cache_set if local_set is None else local_set
    if increment_degraded_counter is None:
        from core.utils.task_monitoring import increment_degraded_counter as default_degraded_counter

        increment_degraded_counter = default_degraded_counter

    added: bool | None = None
    try:
        added = bool(active_cache.add(key, 1, timeout=attempt_window))
    except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to add login attempts cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": "login_cache"},
        )
        added = None

    if added is True:
        active_local_set(key, 1, timeout=attempt_window)
        return 1

    if added is False:
        try:
            try:
                attempts = int(active_cache.incr(key))
            except ValueError:
                # 键在 add() 返回 False 与 incr() 之间刚好过期（或值非整数），重新原子初始化。
                if active_cache.add(key, 1, timeout=attempt_window):
                    active_local_set(key, 1, timeout=attempt_window)
                    return 1
                try:
                    attempts = int(active_cache.incr(key))
                except ValueError:
                    active_cache.set(key, 1, timeout=attempt_window)
                    active_local_set(key, 1, timeout=attempt_window)
                    return 1
            # 只续期，不用旧计数覆盖其他请求已经原子递增的结果。
            active_cache.touch(key, timeout=attempt_window)
            active_local_set(key, attempts, timeout=attempt_window)
            return attempts
        except LOGIN_CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.warning(
                "Failed to increment login attempts cache key: key=%s degraded=True",
                key,
                exc_info=True,
                extra={"degraded": True, "component": "login_cache"},
            )
            if not active_settings.DEBUG:
                logger.warning(
                    "Login attempt counter cache unavailable: key=%s degraded=True fallback_mode=fail_closed",
                    key,
                    exc_info=False,
                )
                increment_degraded_counter("login_security_degraded", cache_unavailable=True)
                return attempt_limit
            logger.warning("Fallback to local login attempt counter path: key=%s", key)
            return _fallback_debug_attempt_counter(
                key,
                login_attempt_window=attempt_window,
                safe_get=active_safe_get,
                safe_set=active_safe_set,
            )

    logger.warning(
        "Login attempt counter cache unavailable: key=%s degraded=True fallback_mode=%s",
        key,
        "local" if active_settings.DEBUG else "fail_closed",
    )
    if not active_settings.DEBUG:
        increment_degraded_counter("login_security_degraded", cache_unavailable=True)
        return attempt_limit

    return _fallback_debug_attempt_counter(
        key,
        login_attempt_window=attempt_window,
        safe_get=active_safe_get,
        safe_set=active_safe_set,
    )


def check_login_attempts(request: Any, username: str | None = None) -> tuple[bool, int]:
    ip_lock_key, username_lock_key = get_login_lock_key(request, username)

    if safe_cache_get(ip_lock_key):
        return True, normalize_lock_ttl(ip_lock_key)

    if username_lock_key and safe_cache_get(username_lock_key):
        return True, normalize_lock_ttl(username_lock_key)

    return False, 0


def record_failed_attempt(request: Any, username: str | None = None) -> int:
    ip_key, username_key = get_login_attempt_key(request, username)
    ip_lock_key, username_lock_key = get_login_lock_key(request, username)

    ip_attempts = increment_attempt_counter(ip_key, limit=LOGIN_IP_ATTEMPT_LIMIT)
    if ip_attempts >= LOGIN_IP_ATTEMPT_LIMIT:
        safe_cache_set(ip_lock_key, 1, timeout=LOGIN_LOCKOUT_DURATION)

    user_attempts = 0
    if username_key:
        user_attempts = increment_attempt_counter(username_key)
        if user_attempts >= LOGIN_ATTEMPT_LIMIT and username_lock_key:
            safe_cache_set(username_lock_key, 1, timeout=LOGIN_LOCKOUT_DURATION)

    return user_attempts if username_key else ip_attempts


def clear_login_attempts(request: Any, username: str | None = None, *, clear_ip: bool = True) -> None:
    ip_key, username_key = get_login_attempt_key(request, username)
    ip_lock_key, username_lock_key = get_login_lock_key(request, username)
    if clear_ip:
        safe_cache_delete(ip_key)
        safe_cache_delete(ip_lock_key)
    if username_key:
        safe_cache_delete(username_key)
    if username_lock_key:
        safe_cache_delete(username_lock_key)
