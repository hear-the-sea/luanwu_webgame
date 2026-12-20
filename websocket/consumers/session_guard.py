from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from enum import Enum
from importlib import import_module
from typing import Any

from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, load_backend
from django.utils.crypto import constant_time_compare
from django_redis import get_redis_connection

from core.maintenance import is_maintenance_bypass_user, is_site_maintenance_active, seconds_until_maintenance_start
from core.middleware.single_session import (
    EXPECTED_SESSION_VALIDATION_ERRORS,
    SessionValidationUnavailable,
    is_single_session_request_valid,
    should_fail_open_on_single_session_unavailable,
)
from core.utils.degradation import SESSION_SYNC_FAILURE, record_degradation
from core.utils.infrastructure import INFRASTRUCTURE_EXCEPTIONS
from websocket.backends.connection_limiter import (
    ConnectionCapacityDecision,
    acquire_connection_slot,
    refresh_connection_slot,
    release_connection_slot,
)
from websocket.backends.worker_lease import get_websocket_worker_lease_manager
from websocket.capacity_state import WebSocketIPCapacityState, get_websocket_ip_capacity_state
from websocket.close_codes import CONNECTION_LIMIT_REACHED_CLOSE_CODE as CAPACITY_LIMIT_CLOSE_CODE
from websocket.close_codes import INVALID_SESSION_CLOSE_CODE as MAINTENANCE_CLOSE_CODE
from websocket.close_codes import PAYLOAD_TOO_LARGE_CLOSE_CODE as OVERSIZED_PAYLOAD_CLOSE_CODE
from websocket.close_codes import SERVICE_UNAVAILABLE_CLOSE_CODE
from websocket.exceptions import WebSocketConnectionLimitUnavailable
from websocket.runtime import CLOSED_WEBSOCKET_EXCEPTIONS
from websocket.runtime import is_closed_websocket_runtime_error as _is_closed_websocket_runtime_error
from websocket.runtime import websocket_db_call

logger = logging.getLogger(__name__)


class WebSocketSessionValidationUnavailable(RuntimeError):
    """Raised when websocket session validation cannot reach authoritative state."""


class WebSocketSessionValidationResult(Enum):
    VALID = "valid"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"

    def __bool__(self) -> bool:
        return self is self.VALID


WEBSOCKET_SESSION_VALIDATION_EXCEPTIONS: tuple[type[Exception], ...] = EXPECTED_SESSION_VALIDATION_ERRORS
WEBSOCKET_CAPACITY_EXCEPTIONS: tuple[type[Exception], ...] = (
    WebSocketConnectionLimitUnavailable,
    *INFRASTRUCTURE_EXCEPTIONS,
)


def is_websocket_session_valid(scope: dict) -> bool:
    user = scope.get("user")
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if is_site_maintenance_active() and not is_maintenance_bypass_user(user):
        return False

    session = scope.get("session")
    if session is None:
        logger.warning("WebSocket session missing for authenticated user: user_id=%s", getattr(user, "id", None))
        return False

    current_session_key = getattr(session, "session_key", None)
    if not current_session_key:
        return False

    try:
        # A connection's scope caches both user and session for its whole lifetime.
        # Reload through the configured store so expiry and revocation take effect.
        fresh_session = import_module(settings.SESSION_ENGINE).SessionStore(session_key=current_session_key)
        session_data = fresh_session.load()
        if str(session_data.get(SESSION_KEY)) != str(user.id):
            return False
        backend_path = session_data.get(BACKEND_SESSION_KEY)
        if backend_path not in settings.AUTHENTICATION_BACKENDS:
            return False
        current_user = load_backend(backend_path).get_user(user.id)
        if current_user is None or not current_user.is_active:
            return False
        if not current_user.is_staff and not current_user.is_superuser:
            if hasattr(current_user, "is_currently_banned") and current_user.is_currently_banned():
                return False
        session_hash = session_data.get(HASH_SESSION_KEY)
        if not session_hash or not (
            constant_time_compare(session_hash, current_user.get_session_auth_hash())
            or any(
                constant_time_compare(session_hash, fallback_hash)
                for fallback_hash in current_user.get_session_auth_fallback_hash()
            )
        ):
            return False
        return is_single_session_request_valid(int(user.id), str(current_session_key))
    except WEBSOCKET_SESSION_VALIDATION_EXCEPTIONS as exc:
        raise WebSocketSessionValidationUnavailable("session authentication check unavailable") from exc
    except SessionValidationUnavailable as exc:
        raise WebSocketSessionValidationUnavailable("single-session validation unavailable") from exc


class SingleSessionWebSocketMixin:
    SESSION_VALIDATION_CACHE_SECONDS = 30.0
    SESSION_VALIDATION_JITTER_RATIO = 0.2
    SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE = SERVICE_UNAVAILABLE_CLOSE_CODE
    CONNECTION_LIMIT_REACHED_CLOSE_CODE = CAPACITY_LIMIT_CLOSE_CODE
    MAX_MESSAGE_BYTES = 65536
    PAYLOAD_TOO_LARGE_CLOSE_CODE = OVERSIZED_PAYLOAD_CLOSE_CODE
    INVALID_PAYLOAD_MAX_PER_WINDOW = 10
    INVALID_PAYLOAD_WINDOW_SECONDS = 10.0
    INVALID_PAYLOAD_LOG_INTERVAL_SECONDS = 30.0
    _single_session_valid_until: float = 0.0
    _single_session_checked_by_dispatch: bool = False
    _connection_slot_acquired: bool = False
    _connection_slot_heartbeat_task: asyncio.Task | None = None
    _connection_slot_worker_id: str | None = None
    _connection_capacity_state: WebSocketIPCapacityState | None = None
    _websocket_closing: bool = False
    _control_rate_windows: dict[str, tuple[float, int]] | None = None

    async def close(self, code: int | None = None, reason: str | None = None) -> None:
        if self._websocket_closing:
            return
        self._websocket_closing = True
        try:
            await super().close(code=code, reason=reason)  # type: ignore[misc]
        except CLOSED_WEBSOCKET_EXCEPTIONS:
            return
        except RuntimeError as exc:
            if _is_closed_websocket_runtime_error(exc):
                return
            raise

    async def send(self, text_data: str | None = None, bytes_data: bytes | None = None, close: bool = False) -> None:
        if self._websocket_closing:
            return
        try:
            await super().send(text_data=text_data, bytes_data=bytes_data, close=close)  # type: ignore[misc]
        except CLOSED_WEBSOCKET_EXCEPTIONS:
            # 客户端关闭可能早于 disconnect 消息；只处理协议已断开的竞争。
            self._websocket_closing = True
        except RuntimeError as exc:
            if _is_closed_websocket_runtime_error(exc):
                self._websocket_closing = True
                return
            raise

    async def send_json(self, content: Any, close: bool = False) -> None:
        if self._websocket_closing:
            return
        # Channels 的 send_json 直接调用基类 send；显式复用本层的协议保护。
        await self.send(text_data=await self.encode_json(content), close=close)  # type: ignore[attr-defined]

    def _session_validation_now(self) -> float:
        return time.monotonic()

    def _has_recent_session_validation(self) -> bool:
        return self._session_validation_now() < float(getattr(self, "_single_session_valid_until", 0.0) or 0.0)

    def _remember_session_validation(self) -> None:
        base_seconds = float(
            getattr(settings, "WEBSOCKET_SESSION_VALIDATION_CACHE_SECONDS", self.SESSION_VALIDATION_CACHE_SECONDS)
        )
        jitter_ratio = max(0.0, min(0.5, float(getattr(self, "SESSION_VALIDATION_JITTER_RATIO", 0.0))))
        if base_seconds > 0 and jitter_ratio > 0:
            effective_seconds = base_seconds * random.uniform(1.0 - jitter_ratio, 1.0 + jitter_ratio)
        else:
            effective_seconds = max(0.0, base_seconds)
        self._single_session_valid_until = self._session_validation_now() + effective_seconds

    def _consume_control_budget(self, bucket: str, *, limit: int, window_seconds: float) -> bool:
        """Apply a lightweight per-connection fixed-window limit for control and error frames."""
        if limit <= 0 or window_seconds <= 0:
            return True
        now = self._session_validation_now()
        windows = getattr(self, "_control_rate_windows", None)
        if windows is None:
            windows = {}
            self._control_rate_windows = windows
        window_start, count = windows.get(bucket, (0.0, 0))
        if count <= 0 or (now - window_start) >= window_seconds:
            windows[bucket] = (now, 1)
            return True
        if count >= limit:
            return False
        windows[bucket] = (window_start, count + 1)
        return True

    def _log_invalid_payload_warning(self, bucket: str, message: str, *extra_args: Any) -> None:
        if not self._consume_control_budget(
            bucket,
            limit=1,
            window_seconds=self.INVALID_PAYLOAD_LOG_INTERVAL_SECONDS,
        ):
            return
        logger.warning(
            message,
            self.__class__.__name__,
            getattr(self.scope.get("user"), "id", None),  # type: ignore[attr-defined]
            self.scope.get("path"),  # type: ignore[attr-defined]
            *extra_args,
        )

    async def _send_invalid_payload_error(self) -> None:
        if not self._consume_control_budget(
            "invalid_payload",
            limit=self.INVALID_PAYLOAD_MAX_PER_WINDOW,
            window_seconds=self.INVALID_PAYLOAD_WINDOW_SECONDS,
        ):
            return
        await self.send_json({"type": "error", "code": "invalid_payload", "message": "消息格式错误"})

    async def _reject_oversized_payload(self, *, size: int) -> None:
        self._log_invalid_payload_warning(
            "log:oversized",
            "Oversized WebSocket payload rejected: consumer=%s user_id=%s path=%s size=%s",
            size,
        )
        await self.send_json({"type": "error", "code": "payload_too_large", "message": "消息过长"})
        await self.close(code=self.PAYLOAD_TOO_LARGE_CLOSE_CODE)

    async def receive(self, text_data: str | None = None, bytes_data: bytes | None = None, **kwargs: Any) -> None:
        if self._websocket_closing:
            return
        max_bytes = max(1, int(self.MAX_MESSAGE_BYTES))
        if bytes_data is not None and len(bytes_data) > max_bytes:
            await self._reject_oversized_payload(size=len(bytes_data))
            return
        if bytes_data is not None or not text_data:
            await self._send_invalid_payload_error()
            return
        if len(text_data) > max_bytes:
            await self._reject_oversized_payload(size=len(text_data))
            return
        try:
            encoded_size = len(text_data.encode("utf-8"))
        except UnicodeEncodeError:
            self._log_invalid_payload_warning(
                "log:malformed",
                "Malformed WebSocket payload ignored: consumer=%s user_id=%s path=%s",
            )
            await self._send_invalid_payload_error()
            return
        if encoded_size > max_bytes:
            await self._reject_oversized_payload(size=encoded_size)
            return
        try:
            content = await self.decode_json(text_data)  # type: ignore[attr-defined]
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
            self._log_invalid_payload_warning(
                "log:malformed",
                "Malformed WebSocket payload ignored: consumer=%s user_id=%s path=%s",
            )
            await self._send_invalid_payload_error()
            return
        if not isinstance(content, dict):
            self._log_invalid_payload_warning(
                "log:non_object",
                "Non-object WebSocket payload ignored: consumer=%s user_id=%s path=%s payload_type=%s",
                type(content).__name__,
            )
            await self._send_invalid_payload_error()
            return
        await self.receive_json(content, **kwargs)  # type: ignore[attr-defined]

    async def _discard_channel_group_best_effort(self, group_name: str | None) -> None:
        """Best-effort channel group discard used on abnormal/cancelled consumer exits."""
        channel_layer = getattr(self, "channel_layer", None)
        channel_name = getattr(self, "channel_name", None)
        if not group_name or channel_layer is None or not channel_name:
            return
        try:
            await channel_layer.group_discard(group_name, channel_name)
        except INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning(
                "WebSocket group_discard cleanup failed: consumer=%s group=%s error=%s",
                self.__class__.__name__,
                group_name,
                exc,
            )

    async def _cleanup_on_consumer_exit(self) -> None:
        """子类可覆写的异步退出清理钩子，确保未触发 disconnect 时也能取消后台任务。"""
        return None

    async def __call__(self, scope: dict, receive: Any, send: Any) -> Any:
        try:
            return await super().__call__(scope, receive, send)  # type: ignore[misc]
        finally:
            self._websocket_closing = True
            try:
                await self._cleanup_on_consumer_exit()
            finally:
                await self._release_connection_slot()

    async def dispatch(self, message):
        message_type = str(message.get("type", ""))
        if self._websocket_closing and message_type != "websocket.disconnect":
            return
        should_cleanup = message_type == "websocket.disconnect"
        if should_cleanup:
            self._websocket_closing = True
        try:
            if not await self._guard_single_session(message):
                return
            if message_type == "websocket.connect" and not await self._guard_connection_capacity():
                return
            self._single_session_checked_by_dispatch = True
            await super().dispatch(message)
        except BaseException:
            # 任何阶段（含会话校验/通道层异常/取消）未捕获退出都会终止 consumer 且不再收到
            # websocket.disconnect，必须清理子类后台任务并释放连接槽位，防止永久泄漏。
            self._websocket_closing = True
            should_cleanup = True
            raise
        finally:
            self._single_session_checked_by_dispatch = False
            if should_cleanup:
                try:
                    await self._cleanup_on_consumer_exit()
                finally:
                    await self._release_connection_slot()

    def _connection_slot_redis(self):
        try:
            return get_redis_connection("default")
        except INFRASTRUCTURE_EXCEPTIONS as exc:
            raise WebSocketConnectionLimitUnavailable("WebSocket connection limiter unavailable") from exc

    def _acquire_connection_slot_sync(
        self, user_id: int, user_connection_id: str, worker_id: str
    ) -> ConnectionCapacityDecision:
        return acquire_connection_slot(
            self._connection_slot_redis(),
            user_id=user_id,
            worker_id=worker_id,
            connection_id=user_connection_id,
            limit=int(settings.WEBSOCKET_MAX_CONNECTIONS_PER_USER),
            ttl_seconds=int(settings.WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS),
        )

    def _refresh_connection_slot_sync(self, user_id: int, user_connection_id: str, worker_id: str) -> bool:
        return refresh_connection_slot(
            self._connection_slot_redis(),
            user_id=user_id,
            worker_id=worker_id,
            connection_id=user_connection_id,
            ttl_seconds=int(settings.WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS),
        )

    def _release_connection_slot_sync(self, user_id: int, user_connection_id: str, worker_id: str) -> None:
        release_connection_slot(
            self._connection_slot_redis(),
            user_id=user_id,
            worker_id=worker_id,
            connection_id=user_connection_id,
        )

    async def _acquire_connection_slot(
        self, user_id: int, user_connection_id: str, worker_id: str
    ) -> ConnectionCapacityDecision:
        return await sync_to_async(self._acquire_connection_slot_sync, thread_sensitive=False)(
            user_id,
            user_connection_id,
            worker_id,
        )

    async def _refresh_connection_slot(self, user_id: int, user_connection_id: str, worker_id: str) -> bool:
        return await sync_to_async(self._refresh_connection_slot_sync, thread_sensitive=False)(
            user_id,
            user_connection_id,
            worker_id,
        )

    async def _release_connection_slot_backend(self, user_id: int, user_connection_id: str, worker_id: str) -> None:
        await sync_to_async(self._release_connection_slot_sync, thread_sensitive=False)(
            user_id,
            user_connection_id,
            worker_id,
        )

    async def _guard_connection_capacity(self) -> bool:
        user = self.scope.get("user")  # type: ignore[attr-defined]
        user_id = int(user.id)
        user_connection_id = str(self.channel_name)  # type: ignore[attr-defined]
        worker_lease_manager = getattr(self, "_worker_lease_manager", None)
        if worker_lease_manager is None:
            worker_lease_manager = get_websocket_worker_lease_manager()
        try:
            worker_id = await worker_lease_manager.ensure_started()
            decision = await self._acquire_connection_slot(user_id, user_connection_id, worker_id)
        except WEBSOCKET_CAPACITY_EXCEPTIONS:
            logger.error(
                "WebSocket connection limiter unavailable; rejecting connection: user_id=%s path=%s",
                user_id,
                self.scope.get("path"),  # type: ignore[attr-defined]
                exc_info=True,
            )
            await self._reject_websocket_session(
                message_type="websocket.connect",
                close_code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE,
            )
            return False

        if not decision.allowed:
            logger.info(
                "WebSocket connection capacity rejected: active_slots=%s limit=%s",
                decision.active_count,
                settings.WEBSOCKET_MAX_CONNECTIONS_PER_USER,
                extra={
                    "user_id": user_id,
                    "path": self.scope.get("path"),  # type: ignore[attr-defined]
                    "close_code": self.CONNECTION_LIMIT_REACHED_CLOSE_CODE,
                    "active_slots": decision.active_count,
                    "expired_pruned": decision.expired_pruned,
                    "dead_worker_pruned": decision.dead_worker_pruned,
                    "malformed_members": decision.malformed_members,
                    "worker_id": worker_id[:8],
                },
            )
            await self._reject_websocket_session(
                message_type="websocket.connect",
                close_code=self.CONNECTION_LIMIT_REACHED_CLOSE_CODE,
            )
            return False

        if decision.dead_worker_pruned:
            logger.info(
                "WebSocket user dead worker slots pruned",
                extra={
                    "user_id": user_id,
                    "path": self.scope.get("path"),  # type: ignore[attr-defined]
                    "active_slots": decision.active_count,
                    "expired_pruned": decision.expired_pruned,
                    "dead_worker_pruned": decision.dead_worker_pruned,
                    "malformed_members": decision.malformed_members,
                    "worker_id": worker_id[:8],
                },
            )

        self._connection_slot_acquired = True
        self._connection_slot_worker_id = worker_id
        capacity_state = get_websocket_ip_capacity_state(self.scope)  # type: ignore[attr-defined]
        self._connection_capacity_state = capacity_state
        if capacity_state is not None:
            capacity_state["managed_by_session_guard"] = True
        self._connection_slot_heartbeat_task = asyncio.create_task(
            self._connection_slot_heartbeat_loop(user_id, user_connection_id, worker_id)
        )
        return True

    async def _connection_slot_heartbeat_loop(self, user_id: int, user_connection_id: str, worker_id: str) -> None:
        interval = max(1, int(settings.WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS) // 3)
        ip_interval = max(10, int(settings.WEBSOCKET_IP_CONNECTION_SLOT_TTL_SECONDS) // 3)
        next_ip_refresh = self._session_validation_now() + ip_interval
        capacity_state = self._connection_capacity_state
        try:
            while True:
                sleep_seconds: float = float(interval)
                user = getattr(self, "scope", {}).get("user")
                if not is_maintenance_bypass_user(user):
                    if is_site_maintenance_active():
                        logger.info(
                            "Closing WebSocket due to site maintenance: consumer=%s user_id=%s path=%s",
                            self.__class__.__name__,
                            user_id,
                            getattr(self, "scope", {}).get("path"),
                        )
                        await self.close(code=self._maintenance_close_code())  # type: ignore[attr-defined]
                        return
                    remaining = seconds_until_maintenance_start()
                    if remaining is not None and 0.0 < remaining < sleep_seconds:
                        sleep_seconds = max(0.1, remaining + 0.05)
                await asyncio.sleep(sleep_seconds)
                if self._websocket_closing:
                    return
                if is_site_maintenance_active() and not is_maintenance_bypass_user(user):
                    logger.info(
                        "Closing WebSocket due to site maintenance: consumer=%s user_id=%s path=%s",
                        self.__class__.__name__,
                        user_id,
                        getattr(self, "scope", {}).get("path"),
                    )
                    await self.close(code=self._maintenance_close_code())  # type: ignore[attr-defined]
                    return
                refresh_now = self._session_validation_now()
                refreshed = True
                ip_refreshed = True
                refresh_pair = capacity_state["refresh_pair"] if capacity_state else None
                if refresh_now >= next_ip_refresh and refresh_pair is not None:
                    refreshed, ip_refreshed = await refresh_pair(
                        user_id,
                        user_connection_id,
                        worker_id,
                        int(settings.WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS),
                    )
                    next_ip_refresh = refresh_now + ip_interval
                else:
                    refreshed = await self._refresh_connection_slot(user_id, user_connection_id, worker_id)
                if not refreshed or not ip_refreshed:
                    logger.warning(
                        "WebSocket connection capacity slot missing or expired; closing connection",
                        extra={
                            "user_id": user_id,
                            "path": getattr(self, "scope", {}).get("path"),
                            "close_code": self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE,
                        },
                    )
                    await self.close(code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE)  # type: ignore[attr-defined]
                    return
        except asyncio.CancelledError:
            return
        except WebSocketConnectionLimitUnavailable:
            logger.error(
                "WebSocket connection slot heartbeat unavailable; closing connection: user_id=%s",
                user_id,
                exc_info=True,
            )
            await self.close(code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE)  # type: ignore[attr-defined]

    async def _release_connection_slot(self) -> None:
        heartbeat = self._connection_slot_heartbeat_task
        self._connection_slot_heartbeat_task = None
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling():
                        raise
                except Exception:
                    logger.exception(
                        "WebSocket connection slot heartbeat failed during cleanup: user_id=%s",
                        getattr(self.scope.get("user"), "id", None),  # type: ignore[attr-defined]
                    )
        finally:
            slot_acquired = self._connection_slot_acquired
            self._connection_slot_acquired = False
            worker_id = self._connection_slot_worker_id
            self._connection_slot_worker_id = None
            self._connection_capacity_state = None
            if slot_acquired and worker_id is not None:
                user = self.scope.get("user")  # type: ignore[attr-defined]
                try:
                    await self._release_connection_slot_backend(
                        int(user.id),
                        str(self.channel_name),  # type: ignore[attr-defined]
                        worker_id,
                    )
                except WebSocketConnectionLimitUnavailable:
                    logger.warning(
                        "WebSocket connection slot release unavailable: user_id=%s",
                        getattr(user, "id", None),
                        exc_info=True,
                    )

    async def _guard_single_session(self, message: dict) -> bool:
        message_type = str(message.get("type", ""))
        if message_type == "websocket.disconnect":
            return True

        if is_site_maintenance_active() and not is_maintenance_bypass_user(self.scope.get("user")):  # type: ignore[attr-defined]
            logger.info(
                "Closing WebSocket during site maintenance: consumer=%s user_id=%s path=%s message_type=%s",
                self.__class__.__name__,
                getattr(self.scope.get("user"), "id", None),  # type: ignore[attr-defined]
                self.scope.get("path"),  # type: ignore[attr-defined]
                message_type,
            )
            await self._reject_websocket_session(
                message_type=message_type,
                close_code=self._maintenance_close_code(),
            )
            return False

        validation_result = await self._ensure_valid_session(force=(message_type == "websocket.connect"))
        if validation_result is WebSocketSessionValidationResult.UNAVAILABLE:
            logger.info(
                "Closing WebSocket while session validation is unavailable: "
                "consumer=%s user_id=%s path=%s message_type=%s",
                self.__class__.__name__,
                getattr(self.scope.get("user"), "id", None),  # type: ignore[attr-defined]
                self.scope.get("path"),  # type: ignore[attr-defined]
                message_type,
            )
            await self._reject_websocket_session(
                message_type=message_type,
                close_code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE,
            )
            return False

        if validation_result is WebSocketSessionValidationResult.VALID:
            return True

        if validation_result is WebSocketSessionValidationResult.INVALID:
            logger.info(
                "Closing stale WebSocket session: consumer=%s user_id=%s path=%s message_type=%s",
                self.__class__.__name__,
                getattr(self.scope.get("user"), "id", None),  # type: ignore[attr-defined]
                self.scope.get("path"),  # type: ignore[attr-defined]
                message_type,
            )
            await self._reject_websocket_session(message_type=message_type)
            return False

        raise RuntimeError(f"Unexpected websocket session validation result: {validation_result!r}")

    def _maintenance_close_code(self) -> int:
        return self._session_rejection_close_code() or MAINTENANCE_CLOSE_CODE

    def _session_rejection_close_code(self) -> int | None:
        user = self.scope.get("user")  # type: ignore[attr-defined]
        code_attribute = (
            "UNAUTHENTICATED_CLOSE_CODE"
            if not user or not getattr(user, "is_authenticated", False)
            else "INVALID_SESSION_CLOSE_CODE"
        )
        return getattr(self, code_attribute, None)

    async def _reject_websocket_session(self, *, message_type: str, close_code: int | None = None) -> None:
        if close_code is None:
            close_code = self._session_rejection_close_code()
        if message_type == "websocket.connect" and close_code is not None:
            try:
                await self.accept()  # type: ignore[attr-defined]
            except CLOSED_WEBSOCKET_EXCEPTIONS:
                self._websocket_closing = True
                return
            except RuntimeError as exc:
                if _is_closed_websocket_runtime_error(exc):
                    self._websocket_closing = True
                    return
                raise
        if close_code is None:
            await self.close()  # type: ignore[attr-defined]
        else:
            await self.close(code=close_code)  # type: ignore[attr-defined]

    async def _ensure_valid_session(self, *, force: bool = False) -> WebSocketSessionValidationResult:
        user = self.scope.get("user")  # type: ignore[attr-defined]
        if not user or not getattr(user, "is_authenticated", False):
            return WebSocketSessionValidationResult.INVALID
        if not force and self._has_recent_session_validation():
            return WebSocketSessionValidationResult.VALID

        try:
            is_valid = await websocket_db_call(
                is_websocket_session_valid,
                adapter=database_sync_to_async,
            )(
                self.scope  # type: ignore[attr-defined]
            )
        except WebSocketSessionValidationUnavailable:
            fail_open = should_fail_open_on_single_session_unavailable()
            record_degradation(
                SESSION_SYNC_FAILURE,
                component="single_session_websocket",
                detail=(
                    "websocket session validation unavailable, keeping connection"
                    if fail_open
                    else "websocket session validation unavailable, closing connection"
                ),
                user_id=getattr(user, "id", None),
            )
            if fail_open:
                logger.warning(
                    "WebSocket session validation unavailable; keeping connection: consumer=%s user_id=%s path=%s",
                    self.__class__.__name__,
                    getattr(user, "id", None),
                    self.scope.get("path"),  # type: ignore[attr-defined]
                    exc_info=True,
                )
                self._remember_session_validation()
                return WebSocketSessionValidationResult.VALID

            logger.error(
                "WebSocket session validation unavailable; closing connection: consumer=%s user_id=%s path=%s",
                self.__class__.__name__,
                getattr(user, "id", None),
                self.scope.get("path"),  # type: ignore[attr-defined]
                exc_info=True,
            )
            return WebSocketSessionValidationResult.UNAVAILABLE

        if is_valid:
            self._remember_session_validation()
            return WebSocketSessionValidationResult.VALID
        return WebSocketSessionValidationResult.INVALID
