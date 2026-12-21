from __future__ import annotations

import logging

from django.db import DatabaseError

from ..utils import filter_payload


def resolve_display_name_sync(
    *,
    user_id: int,
    cache_key: str,
    user_model,
    cache_ttl: int,
    cache_get_fn,
    cache_set_fn,
    logger_instance: logging.Logger,
) -> str:
    cached = cache_get_fn(cache_key)
    if cached is not None:
        return cached

    try:
        user = user_model.objects.select_related("manor").get(id=user_id)
    except user_model.DoesNotExist:
        logger_instance.info("World chat user not found when resolving display name: user_id=%s", user_id)
        return "未知玩家"
    except DatabaseError:
        logger_instance.exception("Database error when resolving world chat display name: user_id=%s", user_id)
        return "未知玩家"

    manor = getattr(user, "manor", None)
    if manor is not None:
        try:
            display_name = str(manor.display_name)
        except (AttributeError, TypeError, ValueError) as exc:
            logger_instance.debug("Invalid manor display_name for world chat user_id=%s: %s", user_id, exc)
            display_name = user.get_full_name() or user.username or "未知玩家"
    else:
        display_name = user.get_full_name() or user.username or "未知玩家"

    cache_set_fn(cache_key, display_name, cache_ttl)
    return display_name


async def send_connect_payloads(
    send_json_fn,
    *,
    channel: str,
    user_id: int | None,
    display_name: str,
    history: list[dict],
    history_degraded: bool,
    history_status_message: str,
) -> None:
    await send_json_fn(
        {
            "type": "history",
            "channel": channel,
            "messages": history,
        }
    )
    await send_json_fn(
        {
            "type": "status",
            "channel": channel,
            "status": "connected",
            "user": {"id": user_id, "name": display_name},
            "history_degraded": history_degraded,
            "history_status_message": history_status_message,
        }
    )


def filter_chat_message_payload(payload: dict) -> dict:
    safe_payload = filter_payload(
        payload,
        ["type", "channel", "id", "operation_id", "ts", "sender", "text"],
    )
    if "ts" not in safe_payload and "timestamp" in payload:
        safe_payload["ts"] = payload["timestamp"]
    if "text" not in safe_payload and "message" in payload:
        safe_payload["text"] = payload["message"]
    return safe_payload
