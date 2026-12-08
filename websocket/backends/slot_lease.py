"""Shared Redis ZSET slot-lease helpers for WebSocket user & IP capacity limiters."""

from __future__ import annotations

from dataclasses import dataclass

from websocket.backends.worker_lease import (
    decode_worker_owned_member,
    is_versioned_worker_owned_member,
    worker_lease_key,
)

# Shared Lua snippet: given local `key` (or connections_key) and `worker_key_prefix`,
# prunes expired and dead-worker v2 members and sets:
#   `now`, `expired_pruned`, `dead_worker_pruned`, `malformed_members`, `active_count`.
LUA_PRUNE_ZSET_SLOTS_TEMPLATE = """
local redis_time = redis.call('TIME')
local now = tonumber(redis_time[1]) + tonumber(redis_time[2]) / 1000000
local expired_pruned = redis.call('ZREMRANGEBYSCORE', {key_var}, '-inf', now)
local dead_worker_pruned = 0
local malformed_members = 0

for _, existing_member in ipairs(redis.call('ZRANGE', {key_var}, 0, -1)) do
  if string.sub(existing_member, 1, 3) == 'v2|' then
    local worker_id, connection_id = string.match(existing_member, '^v2|([0-9a-f]+)|(.+)$')
    if not worker_id or string.len(worker_id) ~= 32 or not connection_id then
      malformed_members = malformed_members + 1
    elseif redis.call('EXISTS', worker_key_prefix .. worker_id) == 0 then
      dead_worker_pruned = dead_worker_pruned + redis.call('ZREM', {key_var}, existing_member)
    end
  end
end

local active_count = redis.call('ZCARD', {key_var})
"""


@dataclass(frozen=True)
class PrunedSlotStats:
    active_count: int
    expired_pruned: int
    dead_worker_pruned: int
    malformed_members: int


def prune_zset_slots_python(redis, *, key: str, now: float) -> PrunedSlotStats:
    """Python fallback for pruning expired & dead-worker slots when Lua eval is absent."""
    before_prune = int(redis.zcard(key) or 0)
    redis.zremrangebyscore(key, "-inf", now)
    expired_pruned = before_prune - int(redis.zcard(key) or 0)
    dead_worker_pruned = 0
    malformed_members = 0
    for existing_member in redis.zrange(key, 0, -1):
        decoded = decode_worker_owned_member(existing_member)
        if decoded is None:
            if is_versioned_worker_owned_member(existing_member):
                malformed_members += 1
            continue
        existing_worker_id, _existing_connection_id = decoded
        if not redis.exists(worker_lease_key(existing_worker_id)):
            dead_worker_pruned += int(redis.zrem(key, existing_member) or 0)
    active_count = int(redis.zcard(key) or 0)
    return PrunedSlotStats(
        active_count=active_count,
        expired_pruned=expired_pruned,
        dead_worker_pruned=dead_worker_pruned,
        malformed_members=malformed_members,
    )


def refresh_zset_slot(
    redis,
    *,
    key: str,
    member: str,
    ttl: int,
    now: float,
    script: str,
    eval_args: tuple[str, ...],
) -> bool:
    if hasattr(redis, "eval"):
        result = redis.eval(script, 1, key, *eval_args)
        return bool(int(result or 0))
    if redis.zscore(key, member) is None:
        return False
    redis.zadd(key, {member: now + ttl})
    redis.expire(key, ttl * 2)
    return True


def release_zset_slot(redis, *, key: str, member: str, script: str) -> None:
    if hasattr(redis, "eval"):
        redis.eval(script, 1, key, member)
        return
    redis.zrem(key, member)
    if int(redis.zcard(key) or 0) == 0:
        redis.delete(key)
