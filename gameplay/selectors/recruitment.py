from __future__ import annotations

import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from common.constants.resources import ResourceType
from core.config import RECRUITMENT
from core.utils.cache_resilience import best_effort_cache_get, best_effort_cache_set
from gameplay.services.action_points import ACTION_POINT_EXPEDITION_COST
from guests.services.recruitment_queries import (
    _get_pool_daily_draw_limit,
    bulk_count_pool_draws_today,
    get_active_guest_recruitment,
    get_pool_recruitment_duration_seconds,
    list_candidates,
    list_pools,
)
from guests.services.recruitment_quota import RECRUITMENT_CARD_KEY, bulk_get_recruitment_extra_attempts

from ..models import InventoryItem, ItemTemplate
from ..services.utils.cache import CACHE_TIMEOUT_SHORT, recruitment_hall_context_cache_key

logger = logging.getLogger(__name__)


def _recruitment_hall_cache_key(manor_id: int) -> str:
    return recruitment_hall_context_cache_key(manor_id)


def _format_duration_cn(seconds: int) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, sec = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分钟")
    if sec or not parts:
        parts.append(f"{sec}秒")
    return "".join(parts)


def _serialize_recruit_records(records) -> list[dict]:
    payload: list[dict] = []
    for record in records:
        if not record.guest_id:
            continue
        payload.append(
            {
                "created_at": record.created_at,
                "guest_display_name": record.guest.display_name,
                "guest_rarity": record.guest.rarity,
            }
        )
    return payload


def _serialize_cached_payload(manor, *, now=None) -> dict:
    raw_candidates = list(
        list_candidates(manor, now=now).values(
            "id",
            "display_name",
            "rarity",
            "rarity_revealed",
            "created_at",
        )
    )
    earliest_created_at = raw_candidates[0]["created_at"] if raw_candidates else None
    candidates_expire_at = (
        earliest_created_at + timedelta(hours=max(1, int(RECRUITMENT.CANDIDATE_EXPIRE_HOURS)))
        if earliest_created_at is not None
        else None
    )
    candidates_payload = [
        {
            "id": row["id"],
            "display_name": row["display_name"],
            "rarity": row["rarity"],
            "rarity_revealed": row["rarity_revealed"],
        }
        for row in raw_candidates
    ]

    return {
        "candidates_payload": candidates_payload,
        "candidate_count": len(candidates_payload),
        "candidates_expire_at": candidates_expire_at,
    }


def _load_recruitment_records_payload(manor, records_limit: int) -> list[dict]:
    records = list(manor.recruit_records.select_related("guest__template").order_by("-created_at")[:records_limit])
    return _serialize_recruit_records(records)


def _safe_cache_get(key: str):
    return best_effort_cache_get(cache, key, logger=logger, component="recruitment_hall")


def _safe_cache_set(key: str, value: dict, timeout: int) -> None:
    best_effort_cache_set(cache, key, value, timeout, logger=logger, component="recruitment_hall")


def get_recruitment_hall_context(manor, records_limit: int, *, use_cache: bool = True) -> dict:
    pools = list(list_pools(core_only=True, include_entries=False))
    current_time = timezone.now()
    pool_ids = [int(pool.pk) for pool in pools if pool.pk]
    draws_today = bulk_count_pool_draws_today(int(manor.id), pool_ids, now=current_time)
    extra_attempts = bulk_get_recruitment_extra_attempts(manor, pools, target_date=timezone.localdate(current_time))
    base_daily_limit = _get_pool_daily_draw_limit()
    for pool in pools:
        duration_seconds = get_pool_recruitment_duration_seconds(pool)
        pool_id = int(pool.pk)
        extra_count = extra_attempts.get(pool_id, 0)
        daily_limit = base_daily_limit + extra_count
        recruited_today = draws_today.get(pool_id, 0)
        setattr(pool, "recruit_duration_seconds", duration_seconds)
        setattr(pool, "recruit_duration_display", _format_duration_cn(duration_seconds))
        setattr(pool, "daily_recruitment_limit", daily_limit)
        setattr(pool, "daily_recruited_count", recruited_today)
        setattr(pool, "daily_recruitment_remaining", max(0, daily_limit - recruited_today))
        setattr(pool, "recruitment_card_uses", extra_count)
    active_recruitment = get_active_guest_recruitment(manor)

    # 合并一次实时查询读取招募卡、加速卡与放大镜，避免缓存陈旧 item_id 或漏同步库存。
    tool_inventory_items = list(
        manor.inventory_items.filter(
            template__key__in=(RECRUITMENT_CARD_KEY, "recruitment_speedup_card", "fangdajing"),
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .select_related("template")
        .order_by("id")
    )
    recruitment_card_inventory = next(
        (item for item in tool_inventory_items if item.template.key == RECRUITMENT_CARD_KEY),
        None,
    )
    recruitment_card_template = (
        recruitment_card_inventory.template
        if recruitment_card_inventory
        else ItemTemplate.objects.filter(key=RECRUITMENT_CARD_KEY).first()
    )
    recruitment_card_count = int(recruitment_card_inventory.quantity) if recruitment_card_inventory else 0
    recruitment_speedup_card_count = sum(
        int(item.quantity or 0) for item in tool_inventory_items if item.template.key == "recruitment_speedup_card"
    )
    magnifying_payload = [
        {
            "id": item.id,
            "quantity": item.quantity,
            "template_name": item.template.name,
        }
        for item in tool_inventory_items
        if item.template.key == "fangdajing"
    ]

    cache_key = _recruitment_hall_cache_key(int(manor.id))
    cached_payload = _safe_cache_get(cache_key) if use_cache else None
    if cached_payload is not None:
        cached_expire_at = cached_payload.get("candidates_expire_at")
        if cached_expire_at is not None and cached_expire_at <= current_time:
            cached_payload = None
    if cached_payload is None:
        cached_payload = _serialize_cached_payload(manor, now=current_time)
        if use_cache:
            _safe_cache_set(cache_key, cached_payload, timeout=CACHE_TIMEOUT_SHORT)
    records_payload = _load_recruitment_records_payload(manor, records_limit)

    return {
        "manor": manor,
        "resource_labels": dict(ResourceType.choices),
        "pools": pools,
        "candidates": cached_payload["candidates_payload"],
        "candidates_payload": cached_payload["candidates_payload"],
        "candidate_count": cached_payload["candidate_count"],
        "candidates_expire_at": cached_payload.get("candidates_expire_at"),
        "active_recruitment": active_recruitment,
        "records": records_payload,
        "magnifying_glass_items": magnifying_payload,
        "recruitment_card": recruitment_card_template,
        "recruitment_card_count": recruitment_card_count,
        "recruitment_speedup_card_count": recruitment_speedup_card_count,
        "recruitment_action_point_cost": ACTION_POINT_EXPEDITION_COST,
    }
