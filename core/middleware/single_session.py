from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from django.conf import settings
from django.contrib.auth import logout
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError
from django.http import HttpRequest, HttpResponse

from accounts.models import UserActiveSession
from accounts.utils import USER_SESSION_CACHE_PREFIX, USER_SESSION_CACHE_TTL
from core.utils.degradation import SESSION_SYNC_FAILURE, record_degradation
from core.utils.http import is_json_request
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.responses import json_error

logger = logging.getLogger(__name__)
_SESSION_VERIFY_CACHE_SUFFIX = ":verified"
_SESSION_VERIFY_CACHE_TTL_SECONDS = min(USER_SESSION_CACHE_TTL, 300) if USER_SESSION_CACHE_TTL > 0 else 300
_LOCAL_VERIFY_SKIP_TTL_SECONDS = min(_SESSION_VERIFY_CACHE_TTL_SECONDS, 60)
_LOCAL_VERIFY_MAX_ENTRIES = 8192
_local_verify_lock = threading.Lock()
_local_verified_until: dict[tuple[int, str], float] = {}
_SESSION_UNAVAILABLE_MESSAGE = "系统繁忙，请稍后再试"
_SESSION_UNAVAILABLE_HTML = (
    "<!DOCTYPE html>"
    '<html lang="zh-CN"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
    "<title>服务暂时不可用 - 春秋乱世庄园主</title></head>"
    '<body style="font-family:sans-serif;max-width:480px;margin:4rem auto;padding:1.5rem;text-align:center;'
    'background:#fdf8ee;color:#3d2b1f;border:1px solid #d4a359;border-radius:8px;">'
    "<h1>服务暂时不可用</h1><p>系统繁忙，请稍后再试。</p>"
    '<p><a href="/" style="color:#8b4513;">返回首页</a></p></body></html>'
)
EXPECTED_SESSION_VALIDATION_ERRORS: tuple[type[Exception], ...] = (
    DatabaseError,
    *CACHE_INFRASTRUCTURE_EXCEPTIONS,
)


class SessionValidationUnavailable(RuntimeError):
    """Raised when authoritative single-session validation cannot complete."""


def _load_active_session_key(user_id: int) -> str | None:
    cache_key = f"{USER_SESSION_CACHE_PREFIX}{user_id}"
    try:
        cached = cache.get(cache_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        cached = None

    if cached:
        return str(cached)

    session_key = UserActiveSession.objects.filter(user_id=user_id).values_list("session_key", flat=True).first()
    if session_key:
        try:
            cache.set(cache_key, session_key, timeout=USER_SESSION_CACHE_TTL)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.debug("Failed to cache active session key for user %s", user_id, exc_info=True)
    return session_key


def _load_active_session_key_from_db(user_id: int) -> str | None:
    session_key = UserActiveSession.objects.filter(user_id=user_id).values_list("session_key", flat=True).first()
    if session_key:
        cache_key = f"{USER_SESSION_CACHE_PREFIX}{user_id}"
        try:
            cache.set(cache_key, session_key, timeout=USER_SESSION_CACHE_TTL)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            logger.debug("Failed to refresh active session cache for user %s", user_id, exc_info=True)
    return session_key


def _ensure_active_session_key(user_id: int, current_session_key: str) -> str:
    cache_key = f"{USER_SESSION_CACHE_PREFIX}{user_id}"
    session_key = _load_active_session_key_from_db(user_id)
    if session_key:
        return session_key

    try:
        UserActiveSession.objects.create(user_id=user_id, session_key=current_session_key)
        session_key = current_session_key
    except IntegrityError:
        session_key = _load_active_session_key_from_db(user_id) or current_session_key

    try:
        cache.set(cache_key, session_key, timeout=USER_SESSION_CACHE_TTL)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.debug("Failed to write active session cache for user %s", user_id, exc_info=True)
    return session_key


def _is_locally_verified(user_id: int, current_session_key: str) -> bool:
    if _LOCAL_VERIFY_SKIP_TTL_SECONDS <= 0:
        return False
    now = time.monotonic()
    with _local_verify_lock:
        expires_at = _local_verified_until.get((user_id, current_session_key))
        return expires_at is not None and expires_at > now


def _remember_locally_verified(user_id: int, current_session_key: str) -> None:
    if _LOCAL_VERIFY_SKIP_TTL_SECONDS <= 0:
        return
    now = time.monotonic()
    with _local_verify_lock:
        if len(_local_verified_until) >= _LOCAL_VERIFY_MAX_ENTRIES:
            expired = [key for key, ts in _local_verified_until.items() if ts <= now]
            for key in expired:
                _local_verified_until.pop(key, None)
            if len(_local_verified_until) >= _LOCAL_VERIFY_MAX_ENTRIES:
                _local_verified_until.clear()
        _local_verified_until[(user_id, current_session_key)] = now + _LOCAL_VERIFY_SKIP_TTL_SECONDS


def _should_verify_matching_session(user_id: int, current_session_key: str = "") -> bool:
    if current_session_key and _is_locally_verified(user_id, current_session_key):
        return False
    verify_key = f"{USER_SESSION_CACHE_PREFIX}{user_id}{_SESSION_VERIFY_CACHE_SUFFIX}"
    try:
        needs_verify = bool(cache.add(verify_key, "1", timeout=_SESSION_VERIFY_CACHE_TTL_SECONDS))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.debug("Failed to write single-session verification marker for user %s", user_id, exc_info=True)
        # When cache markers are unavailable, fall back to DB verification instead of
        # trusting a potentially stale cache entry for the full session lifetime.
        return True
    if not needs_verify and current_session_key:
        _remember_locally_verified(user_id, current_session_key)
    return needs_verify


def _validate_active_session_key(user_id: int, current_session_key: str) -> bool:
    active_session_key = _load_active_session_key(user_id)
    if not active_session_key:
        active_session_key = _ensure_active_session_key(user_id, current_session_key)
    elif active_session_key == current_session_key and _should_verify_matching_session(user_id, current_session_key):
        active_session_key = _ensure_active_session_key(user_id, current_session_key)

    if active_session_key and active_session_key != current_session_key:
        db_session_key = _load_active_session_key_from_db(user_id)
        if not db_session_key or db_session_key != current_session_key:
            return False

    return True


def is_single_session_request_valid(user_id: int, current_session_key: str | None) -> bool:
    if not user_id or not current_session_key:
        return False
    try:
        return _validate_active_session_key(int(user_id), str(current_session_key))
    except EXPECTED_SESSION_VALIDATION_ERRORS as exc:
        raise SessionValidationUnavailable("single-session validation unavailable") from exc


def should_fail_open_on_single_session_unavailable() -> bool:
    return bool(getattr(settings, "SINGLE_SESSION_FAIL_OPEN", False))


def _build_session_unavailable_response(request: HttpRequest) -> HttpResponse:
    path = str(getattr(request, "path", "") or "")
    content_type = str(getattr(request, "content_type", "") or "").lower()
    wants_json = is_json_request(request) or "/api/" in path or content_type == "application/json"
    if wants_json:
        response: HttpResponse = json_error(_SESSION_UNAVAILABLE_MESSAGE, status=503)
    else:
        response = HttpResponse(
            _SESSION_UNAVAILABLE_HTML,
            status=503,
            content_type="text/html; charset=utf-8",
        )
    response["Retry-After"] = "2"
    response["Cache-Control"] = "no-store"
    return response


class SingleSessionMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            session = getattr(request, "session", None)
            current_session_key = getattr(session, "session_key", None)
            if current_session_key:
                try:
                    session_is_valid = is_single_session_request_valid(user.id, current_session_key)
                except SessionValidationUnavailable:
                    fail_open = should_fail_open_on_single_session_unavailable()
                    record_degradation(
                        SESSION_SYNC_FAILURE,
                        component="single_session_middleware",
                        detail=(
                            "session enforcement unavailable, allowing current request"
                            if fail_open
                            else "session enforcement unavailable, returning 503 service unavailable"
                        ),
                        user_id=user.id,
                    )
                    if fail_open:
                        logger.warning(
                            "Single-session validation unavailable; keeping authenticated request: user_id=%s",
                            user.id,
                            exc_info=True,
                        )
                    else:
                        logger.error(
                            "Single-session validation unavailable; returning 503 service unavailable: user_id=%s",
                            user.id,
                            exc_info=True,
                        )
                        return _build_session_unavailable_response(request)
                else:
                    if not session_is_valid:
                        logout(request)

        return self.get_response(request)
