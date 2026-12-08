"""Redis-backed concurrent WebSocket connection accounting."""

from __future__ import annotations

import time
from dataclasses import dataclass

from core.utils.infrastructure import INFRASTRUCTURE_EXCEPTIONS
from websocket.backends.slot_lease import (
    LUA_PRUNE_ZSET_SLOTS_TEMPLATE,
    prune_zset_slots_python,
    refresh_zset_slot,
    release_zset_slot,
)
from websocket.backends.worker_lease import WORKER_KEY_PREFIX, encode_worker_owned_member
from websocket.exceptions import WebSocketConnectionLimitUnavailable

ACQUIRE_CONNECTION_SLOT_SCRIPT = (
    """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local member = ARGV[2]
local ttl = tonumber(ARGV[3])
local key_ttl = tonumber(ARGV[4])
local worker_key_prefix = ARGV[5]
"""
    + LUA_PRUNE_ZSET_SLOTS_TEMPLATE.format(key_var="key")
    + """
if active_count >= limit then
  redis.call('EXPIRE', key, key_ttl)
  return {0, active_count, expired_pruned, dead_worker_pruned, malformed_members}
end
redis.call('ZADD', key, now + ttl, member)
redis.call('EXPIRE', key, key_ttl)
return {1, active_count + 1, expired_pruned, dead_worker_pruned, malformed_members}
"""
)

REFRESH_CONNECTION_SLOT_SCRIPT = """
local key = KEYS[1]
local member = ARGV[1]
local ttl = tonumber(ARGV[2])
local key_ttl = tonumber(ARGV[3])
if not redis.call('ZSCORE', key, member) then return 0 end
local redis_time = redis.call('TIME')
local now = tonumber(redis_time[1]) + tonumber(redis_time[2]) / 1000000
redis.call('ZADD', key, now + ttl, member)
redis.call('EXPIRE', key, key_ttl)
return 1
"""

RELEASE_CONNECTION_SLOT_SCRIPT = """
local key = KEYS[1]
local member = ARGV[1]
local removed = redis.call('ZREM', key, member)
if redis.call('ZCARD', key) == 0 then redis.call('DEL', key) end
return removed
"""


@dataclass(frozen=True)
class ConnectionCapacityDecision:
    allowed: bool
    active_count: int
    expired_pruned: int
    dead_worker_pruned: int
    malformed_members: int

    def __bool__(self) -> bool:
        return self.allowed


def _connection_key(user_id: int) -> str:
    return f"websocket:connections:user:{int(user_id)}"


def _decision_from_redis(result) -> ConnectionCapacityDecision:
    values = list(result or ())
    if len(values) != 5:
        raise ValueError(f"Unexpected WebSocket capacity decision: {result!r}")
    return ConnectionCapacityDecision(
        allowed=bool(int(values[0] or 0)),
        active_count=int(values[1] or 0),
        expired_pruned=int(values[2] or 0),
        dead_worker_pruned=int(values[3] or 0),
        malformed_members=int(values[4] or 0),
    )


def acquire_connection_slot(
    redis,
    *,
    user_id: int,
    worker_id: str,
    connection_id: str,
    limit: int,
    ttl_seconds: int,
    now_ts: float | None = None,
) -> ConnectionCapacityDecision:
    now = float(time.time() if now_ts is None else now_ts)
    ttl = max(2, int(ttl_seconds))
    key = _connection_key(user_id)
    member = encode_worker_owned_member(worker_id, connection_id)
    try:
        if hasattr(redis, "eval"):
            result = redis.eval(
                ACQUIRE_CONNECTION_SLOT_SCRIPT,
                1,
                key,
                str(max(1, int(limit))),
                member,
                str(ttl),
                str(ttl * 2),
                WORKER_KEY_PREFIX,
            )
            return _decision_from_redis(result)

        stats = prune_zset_slots_python(redis, key=key, now=now)
        if stats.active_count >= max(1, int(limit)):
            redis.expire(key, ttl * 2)
            return ConnectionCapacityDecision(
                False,
                stats.active_count,
                stats.expired_pruned,
                stats.dead_worker_pruned,
                stats.malformed_members,
            )
        redis.zadd(key, {member: now + ttl})
        redis.expire(key, ttl * 2)
        return ConnectionCapacityDecision(
            True,
            stats.active_count + 1,
            stats.expired_pruned,
            stats.dead_worker_pruned,
            stats.malformed_members,
        )
    except INFRASTRUCTURE_EXCEPTIONS as exc:
        raise WebSocketConnectionLimitUnavailable("WebSocket connection limiter unavailable") from exc


def refresh_connection_slot(
    redis,
    *,
    user_id: int,
    worker_id: str,
    connection_id: str,
    ttl_seconds: int,
    now_ts: float | None = None,
) -> bool:
    now = float(time.time() if now_ts is None else now_ts)
    ttl = max(2, int(ttl_seconds))
    key = _connection_key(user_id)
    member = encode_worker_owned_member(worker_id, connection_id)
    try:
        return refresh_zset_slot(
            redis,
            key=key,
            member=member,
            ttl=ttl,
            now=now,
            script=REFRESH_CONNECTION_SLOT_SCRIPT,
            eval_args=(member, str(ttl), str(ttl * 2)),
        )
    except INFRASTRUCTURE_EXCEPTIONS as exc:
        raise WebSocketConnectionLimitUnavailable("WebSocket connection limiter unavailable") from exc


def release_connection_slot(redis, *, user_id: int, worker_id: str, connection_id: str) -> None:
    key = _connection_key(user_id)
    member = encode_worker_owned_member(worker_id, connection_id)
    try:
        release_zset_slot(redis, key=key, member=member, script=RELEASE_CONNECTION_SLOT_SCRIPT)
    except INFRASTRUCTURE_EXCEPTIONS as exc:
        raise WebSocketConnectionLimitUnavailable("WebSocket connection limiter unavailable") from exc
