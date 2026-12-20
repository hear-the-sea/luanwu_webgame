from __future__ import annotations

import asyncio
import logging
import time

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.cache import cache
from django.db import DatabaseError
from django_redis import get_redis_connection
from redis.exceptions import NoScriptError

from core.utils.cache_lock import acquire_best_effort_lock
from core.utils.cache_resilience import best_effort_cache_delete, best_effort_cache_get, best_effort_cache_set
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS, DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.selectors.stats import TOTAL_USERS_CACHE_KEY, TOTAL_USERS_CACHE_TIMEOUT, load_total_user_count
from gameplay.services.online_presence_backend import (
    ONLINE_USERS_CACHE_KEY,
    ONLINE_USERS_TTL_SECONDS,
    ONLINE_USERS_ZSET_KEY,
    ONLINE_WS_USERS_ZSET_KEY,
    count_online_users,
)
from websocket.close_codes import AUTHENTICATION_REQUIRED_CLOSE_CODE
from websocket.close_codes import INVALID_SESSION_CLOSE_CODE as STALE_SESSION_CLOSE_CODE
from websocket.runtime import websocket_db_sync_to_async

from .session_guard import SingleSessionWebSocketMixin, WebSocketSessionValidationResult

logger = logging.getLogger(__name__)

_ONLINE_STATS_REMOVE_SCRIPT = """
local count_key = KEYS[1]
local ws_zset_key = KEYS[2]
local user_id = ARGV[1]
local ttl = tonumber(ARGV[2])

local current = redis.call('GET', count_key)
if not current then
  redis.call('ZREM', ws_zset_key, user_id)
  return 0
end
current = tonumber(current)
if current <= 1 then
  redis.call('DEL', count_key)
  redis.call('ZREM', ws_zset_key, user_id)
  return 0
end

local new_count = redis.call('DECR', count_key)
redis.call('EXPIRE', count_key, ttl)
return new_count
"""
_online_stats_remove_script_sha: str | None = None


class OnlineStatsConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
    """WebSocket consumer for real-time online user statistics."""

    UNAUTHENTICATED_CLOSE_CODE = AUTHENTICATION_REQUIRED_CLOSE_CODE
    INVALID_SESSION_CLOSE_CODE = STALE_SESSION_CLOSE_CODE

    STATS_GROUP = "online_stats"
    ONLINE_USERS_KEY = ONLINE_USERS_ZSET_KEY
    ONLINE_WS_USERS_KEY = ONLINE_WS_USERS_ZSET_KEY
    ONLINE_USERS_TTL = ONLINE_USERS_TTL_SECONDS  # 30 minutes window for auto-cleanup
    ONLINE_USERS_HEARTBEAT_INTERVAL = 60  # refresh every 1 minute
    ONLINE_USER_CONN_COUNT_KEY_PREFIX = "online_user_conn_count:"

    ONLINE_COUNT_CACHE_KEY = ONLINE_USERS_CACHE_KEY
    ONLINE_COUNT_CACHE_TTL = 5
    TOTAL_COUNT_CACHE_KEY = TOTAL_USERS_CACHE_KEY
    TOTAL_COUNT_CACHE_TTL = TOTAL_USERS_CACHE_TIMEOUT

    BROADCAST_DEBOUNCE_SECONDS = 1
    BROADCAST_DEBOUNCE_CACHE_KEY = "stats:online:broadcast:debounce"

    user_id: int | None = None
    is_real_user: bool = False
    heartbeat_task: asyncio.Task | None = None
    _online_connection_registered: bool = False
    _online_connection_cleaned: bool = False
    _stats_group_joined: bool = False

    async def connect(self):
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            logger.warning(
                "WebSocket authentication failed for OnlineStatsConsumer",
                extra={
                    "path": self.scope.get("path"),
                    "client": self.scope.get("client"),
                },
            )
            await self.close(code=self.UNAUTHENTICATED_CLOSE_CODE)
            return
        validation_result = await self._ensure_valid_session()
        if validation_result is WebSocketSessionValidationResult.UNAVAILABLE:
            await self.close(code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE)
            return
        if validation_result is WebSocketSessionValidationResult.INVALID:
            await self.close(code=self.INVALID_SESSION_CLOSE_CODE)
            return
        if validation_result is not WebSocketSessionValidationResult.VALID:
            raise RuntimeError(f"Unexpected websocket session validation result: {validation_result!r}")

        self.user_id = user.id
        self.is_real_user = not (user.is_staff or user.is_superuser)

        await self.channel_layer.group_add(self.STATS_GROUP, self.channel_name)
        self._stats_group_joined = True
        try:
            await self.accept()

            if self.is_real_user:
                await self.add_online_connection(self.user_id)
                self._online_connection_registered = True
                self._online_connection_cleaned = False
            self.heartbeat_task = asyncio.create_task(self._heartbeat_loop())

            stats = await self.get_stats()
            await self.send_json(stats)
            await self._broadcast_stats_best_effort(stats)
        except BaseException:
            await self._cleanup_on_consumer_exit()
            raise

    async def _cancel_heartbeat_task(self) -> None:
        task = self.heartbeat_task
        self.heartbeat_task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                raise

    async def _remove_online_connection_once(self, *, only_if_registered: bool) -> None:
        if self._online_connection_cleaned or not self.is_real_user or self.user_id is None:
            return
        if only_if_registered and not self._online_connection_registered:
            return
        self._online_connection_cleaned = True
        try:
            await self.remove_online_connection(self.user_id)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning(
                "Online stats cleanup failed for user_id=%s: %s",
                self.user_id,
                exc,
            )

    async def _cleanup_on_consumer_exit(self) -> None:
        try:
            await self._cancel_heartbeat_task()
        finally:
            try:
                await self._remove_online_connection_once(only_if_registered=True)
            finally:
                if self._stats_group_joined:
                    self._stats_group_joined = False
                    await self._discard_channel_group_best_effort(self.STATS_GROUP)

    async def disconnect(self, close_code):
        await self._cancel_heartbeat_task()

        if self.user_id is None:
            return

        await self._remove_online_connection_once(only_if_registered=False)

        self._stats_group_joined = False
        await self.channel_layer.group_discard(self.STATS_GROUP, self.channel_name)

        stats = await self.get_stats()
        await self._broadcast_stats_best_effort(stats)

    def _acquire_broadcast_debounce_sync(self) -> bool:
        if int(self.BROADCAST_DEBOUNCE_SECONDS) > 0:
            debounce_seconds = max(1, int(self.BROADCAST_DEBOUNCE_SECONDS))
            acquired, _from_cache, _lock_token = acquire_best_effort_lock(
                self.BROADCAST_DEBOUNCE_CACHE_KEY,
                timeout_seconds=debounce_seconds,
                logger=logger,
                log_context="online stats broadcast debounce",
            )
            if not acquired:
                return False
        return True

    async def _acquire_broadcast_debounce(self) -> bool:
        """Acquire the debounce lock without blocking Daphne's event loop."""
        if int(self.BROADCAST_DEBOUNCE_SECONDS) <= 0:
            return True
        return await sync_to_async(self._acquire_broadcast_debounce_sync, thread_sensitive=False)()

    async def _send_stats_update(self, stats: dict) -> None:
        await self.channel_layer.group_send(
            self.STATS_GROUP,
            {
                "type": "stats_update",
                "stats": stats,
            },
        )

    async def _broadcast_stats_best_effort(self, stats: dict) -> None:
        if not await self._acquire_broadcast_debounce():
            return
        await self._send_stats_update(stats)

    async def _refresh_and_broadcast_stats_best_effort(self) -> None:
        """Refresh and broadcast once per debounce window for heartbeat callers."""
        if not await self._acquire_broadcast_debounce():
            return
        stats = await self.get_stats()
        await self._send_stats_update(stats)

    async def stats_update(self, event):
        await self.send_json(event["stats"])

    def _get_redis(self):
        return get_redis_connection("default")

    def _safe_cache_get(self, key: str):
        return best_effort_cache_get(cache, key, logger=logger, component="online_stats")

    def _safe_cache_set(self, key: str, value: int, timeout: int) -> None:
        best_effort_cache_set(cache, key, value, timeout, logger=logger, component="online_stats")

    def _safe_cache_delete(self, key: str) -> None:
        best_effort_cache_delete(cache, key, logger=logger, component="online_stats")

    def _touch_online_user_sync(self, user_id: int, now_ts: float) -> None:
        redis = self._get_redis()
        count_key = f"{self.ONLINE_USER_CONN_COUNT_KEY_PREFIX}{int(user_id)}"
        pipe = redis.pipeline()
        pipe.zadd(self.ONLINE_WS_USERS_KEY, {int(user_id): float(now_ts)})
        pipe.expire(self.ONLINE_WS_USERS_KEY, self.ONLINE_USERS_TTL * 2)
        pipe.expire(count_key, self.ONLINE_USERS_TTL * 2)
        pipe.execute()

    def _add_online_connection_sync(self, user_id: int, now_ts: float) -> None:
        redis = self._get_redis()
        count_key = f"{self.ONLINE_USER_CONN_COUNT_KEY_PREFIX}{int(user_id)}"
        pipe = redis.pipeline()
        pipe.incr(count_key)
        pipe.expire(count_key, self.ONLINE_USERS_TTL * 2)
        pipe.zadd(self.ONLINE_WS_USERS_KEY, {int(user_id): float(now_ts)})
        pipe.expire(self.ONLINE_WS_USERS_KEY, self.ONLINE_USERS_TTL * 2)
        results = pipe.execute()

        # 仅当用户新加入 WS 在线集合（或多标签首条连接）时立即失效人数缓存，避免多标签切换高频击穿缓存。
        zadd_added = results[2] if isinstance(results, (list, tuple)) and len(results) >= 3 else None
        if zadd_added is None or int(zadd_added) > 0:
            self._safe_cache_delete(self.ONLINE_COUNT_CACHE_KEY)

    def _remove_online_connection_sync(self, user_id: int) -> int:
        global _online_stats_remove_script_sha
        redis = self._get_redis()
        count_key = f"{self.ONLINE_USER_CONN_COUNT_KEY_PREFIX}{int(user_id)}"
        script_args = (
            2,
            count_key,
            self.ONLINE_WS_USERS_KEY,
            str(int(user_id)),
            str(int(self.ONLINE_USERS_TTL * 2)),
        )

        sha = _online_stats_remove_script_sha
        try:
            if sha is None:
                sha = redis.script_load(_ONLINE_STATS_REMOVE_SCRIPT)
                _online_stats_remove_script_sha = sha
            remaining_raw = redis.evalsha(sha, *script_args)
        except NoScriptError:
            _online_stats_remove_script_sha = None
            remaining_raw = redis.eval(_ONLINE_STATS_REMOVE_SCRIPT, *script_args)

        remaining = int(remaining_raw or 0)
        if remaining <= 0:
            self._safe_cache_delete(self.ONLINE_COUNT_CACHE_KEY)
        return remaining

    def _cleanup_expired_users_sync(self, now_ts: float) -> int:
        redis = self._get_redis()
        try:
            count_online_users(redis, now_ts=float(now_ts), ttl_seconds=self.ONLINE_USERS_TTL)
            return 0
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Online stats Redis cleanup failed; skipping: %s", exc)
            return 0

    def _get_online_count_sync(self) -> int:
        cached_count = self._safe_cache_get(self.ONLINE_COUNT_CACHE_KEY)
        if cached_count is not None:
            return int(cached_count)

        now_ts = time.time()
        redis = self._get_redis()
        count = int(count_online_users(redis, now_ts=now_ts, ttl_seconds=self.ONLINE_USERS_TTL) or 0)
        self._safe_cache_set(self.ONLINE_COUNT_CACHE_KEY, count, timeout=self.ONLINE_COUNT_CACHE_TTL)
        return count

    async def touch_online_user(self, user_id: int):
        await sync_to_async(self._touch_online_user_sync, thread_sensitive=False)(user_id, time.time())

    async def add_online_connection(self, user_id: int):
        await sync_to_async(self._add_online_connection_sync, thread_sensitive=False)(user_id, time.time())

    async def remove_online_connection(self, user_id: int):
        await sync_to_async(self._remove_online_connection_sync, thread_sensitive=False)(user_id)

    async def _heartbeat_loop(self) -> None:
        interval = max(30, min(self.ONLINE_USERS_HEARTBEAT_INTERVAL, self.ONLINE_USERS_TTL // 2))
        while True:
            try:
                await asyncio.sleep(interval)
                if not self.user_id:
                    return
                validation_result = await self._ensure_valid_session(force=True)
                if validation_result is WebSocketSessionValidationResult.UNAVAILABLE:
                    await self.close(code=self.SESSION_VALIDATION_UNAVAILABLE_CLOSE_CODE)
                    return
                if validation_result is WebSocketSessionValidationResult.INVALID:
                    await self.close(code=self.INVALID_SESSION_CLOSE_CODE)
                    return
                if self.is_real_user:
                    await self.touch_online_user(self.user_id)
                    await self._refresh_and_broadcast_stats_best_effort()
            except asyncio.CancelledError:
                return
            except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
                logger.debug("Online stats heartbeat Redis error; will retry: %s", exc)
                continue

    async def get_stats(self):
        try:
            online_count = await sync_to_async(self._get_online_count_sync, thread_sensitive=False)()
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Online stats Redis read failed; reporting 0 online users: %s", exc)
            online_count = 0

        try:
            total_count = await self.get_total_users()
        except DatabaseError as exc:
            logger.warning("Online stats DB read failed; reporting 0 total users: %s", exc)
            total_count = 0

        return {
            "online_count": online_count,
            "total_count": total_count,
        }

    @websocket_db_sync_to_async
    def get_total_users(self):
        try:
            return load_total_user_count()
        except DATABASE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Failed to COUNT total users; returning 0: %s", exc)
            return 0
