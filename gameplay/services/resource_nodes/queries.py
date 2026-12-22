"""野外资源点纯只读查询与展示序列化服务（严格零写副作用，实时投影固定矿池剩余储量）。"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from typing import Any

from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from common.constants.resources import ResourceType
from core.utils.time_scale import get_time_scale
from gameplay.constants import REGION_DICT
from gameplay.models import ItemTemplate, Manor, ManorResourceNodeState, MapResourceNode, ResourceNodeOccupation
from gameplay.models.resource_nodes import POOL_PROGRESS_SCALE
from gameplay.services.expedition_limits import (
    PersonalExpeditionUsage,
    format_personal_expedition_limit_message,
    get_personal_expedition_usage,
)
from gameplay.services.recruitment.queries import get_player_troops
from guests.models import GuestStatus

from .config import VALID_TIERS, ResourceNodeConfig, get_resource_node_config
from .yield_math import (
    build_initial_pool_from_hourly_yield,
    compute_resource_node_hold_seconds,
    compute_resource_node_travel_seconds,
    merge_yield_dicts,
    normalize_yield_dict,
    settle_pool_extraction,
    yield_has_assets,
)

ACTIVE_OCCUPATION_SLOT_STATUSES = (
    ResourceNodeOccupation.Status.MARCHING,
    ResourceNodeOccupation.Status.OCCUPYING,
)
ACTIVE_VISIBLE_OCCUPATION_STATUSES = (
    ResourceNodeOccupation.Status.MARCHING,
    ResourceNodeOccupation.Status.OCCUPYING,
    ResourceNodeOccupation.Status.RETURNING,
    ResourceNodeOccupation.Status.RETREATED,
)
ACTIVE_NODE_STATUSES = (MapResourceNode.Status.OPEN, MapResourceNode.Status.OCCUPIED)


def _get_manor_guild_id(manor: Any) -> int | None:
    user = getattr(manor, "user", None)
    if user is None:
        return None
    membership = getattr(user, "guild_membership", None)
    if membership is None or not getattr(membership, "is_active", False):
        return None
    return int(membership.guild_id)


def _get_manor_guild_name(manor: Any) -> str:
    user = getattr(manor, "user", None)
    if user is None:
        return ""
    membership = getattr(user, "guild_membership", None)
    if membership is None or not getattr(membership, "is_active", False):
        return ""
    guild = getattr(membership, "guild", None)
    return str(getattr(guild, "name", "") or "")


def _load_item_names(keys: set[str]) -> dict[str, str]:
    if not keys:
        return {}
    return dict(ItemTemplate.objects.filter(key__in=keys).values_list("key", "name"))


def _collect_item_keys_from_yield_spec(spec: dict[str, Any]) -> set[str]:
    keys = set((spec.get("items") or {}).keys())
    for pool in spec.get("item_pools") or []:
        keys.update(pool.get("items") or [])
    return {str(k) for k in keys if str(k)}


def _resolve_node_pool_for_read(
    node: MapResourceNode,
    config: ResourceNodeConfig,
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], int, int]:
    """纯只读获取资源点初始与当前落库矿池（兼容未写入 initial_pool 的存量行）。"""
    total_units = max(1, int(node.pool_units_total or POOL_PROGRESS_SCALE))
    rem_units = max(0, min(total_units, int(node.pool_units_remaining)))
    if yield_has_assets(node.initial_pool):
        return (
            normalize_yield_dict(node.initial_pool),
            normalize_yield_dict(node.remaining_pool),
            total_units,
            rem_units,
        )
    fallback = build_initial_pool_from_hourly_yield(
        node.base_hourly_yield or {},
        pool_base_hours=config.rules.pool_base_hours,
        rng=random.Random(int(node.pk or 1)),
    )
    return fallback, normalize_yield_dict(fallback), POOL_PROGRESS_SCALE, POOL_PROGRESS_SCALE


def _load_manor_daily_state_map(manor_ids: set[int]) -> dict[int, tuple[date | None, int]]:
    if not manor_ids:
        return {}
    return {
        int(row["manor_id"]): (row["stat_date"], int(row["daily_occupied_seconds"] or 0))
        for row in ManorResourceNodeState.objects.filter(manor_id__in=manor_ids).values(
            "manor_id", "stat_date", "daily_occupied_seconds"
        )
    }


def _project_live_pool_and_accrued(
    *,
    node: MapResourceNode,
    occ: ResourceNodeOccupation | None,
    daily_occupied_seconds: int,
    now: datetime,
    time_scale_mult: float,
    config: ResourceNodeConfig,
    owner_stat_date: date | None = None,
    owner_raw_daily_seconds: int | None = None,
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], int, int, dict[str, dict[str, int]]]:
    """纯只读投影当前时刻的矿池剩余量与占领者累计收益（不落库，跨自然日按两段配额精确切分）。"""
    init_pool, rem_pool, total_units, rem_units = _resolve_node_pool_for_read(node, config)
    live_accrued = normalize_yield_dict(occ.accrued_yield if occ else {})
    anchor = (occ.last_settled_at or occ.occupied_at) if occ is not None else None
    if occ is None or occ.status != ResourceNodeOccupation.Status.OCCUPYING or anchor is None:
        return init_pool, rem_pool, total_units, rem_units, live_accrued

    settle_end = min(now, occ.max_hold_until) if occ.max_hold_until else now
    if settle_end <= anchor:
        return init_pool, rem_pool, total_units, rem_units, live_accrued

    anchor_date = timezone.localdate(anchor)
    end_date = timezone.localdate(settle_end)
    rem_state: dict[str, Any] = dict(occ.yield_remainder or {})

    if anchor_date < end_date:
        today_start = timezone.localtime(settle_end).replace(hour=0, minute=0, second=0, microsecond=0)
        prev_daily = (
            int(owner_raw_daily_seconds or 0) if owner_stat_date is not None and owner_stat_date == anchor_date else 0
        )
        live_accrued, rem_pool, rem_units, rem_state, _g1, depleted_day1 = settle_pool_extraction(
            initial_pool=init_pool,
            remaining_pool=rem_pool,
            pool_units_total=total_units,
            pool_units_remaining=rem_units,
            effective_multiplier_bp=int(occ.effective_multiplier_bp),
            elapsed_real_seconds=max(0.0, (today_start - anchor).total_seconds()),
            time_scale_multiplier=time_scale_mult,
            daily_occupied_seconds_before=prev_daily,
            rules=config.rules,
            remainder_state=rem_state,
            accrued_yield=live_accrued,
        )
        if depleted_day1 or settle_end <= today_start:
            return init_pool, rem_pool, total_units, rem_units, live_accrued
        seg_start = today_start
        seg_daily = (
            int(owner_raw_daily_seconds or 0)
            if owner_stat_date == end_date
            else (daily_occupied_seconds if owner_stat_date is None else 0)
        )
    else:
        seg_start = anchor
        seg_daily = (
            int(owner_raw_daily_seconds or 0)
            if owner_stat_date == anchor_date
            else (daily_occupied_seconds if owner_stat_date is None else 0)
        )

    elapsed_real = max(0.0, (settle_end - seg_start).total_seconds())
    live_accrued, live_rem_pool, live_rem_units, _rem_state, _game_sec, _depleted = settle_pool_extraction(
        initial_pool=init_pool,
        remaining_pool=rem_pool,
        pool_units_total=total_units,
        pool_units_remaining=rem_units,
        effective_multiplier_bp=int(occ.effective_multiplier_bp),
        elapsed_real_seconds=elapsed_real,
        time_scale_multiplier=time_scale_mult,
        daily_occupied_seconds_before=seg_daily,
        rules=config.rules,
        remainder_state=rem_state,
        accrued_yield=live_accrued,
    )
    return init_pool, live_rem_pool, total_units, live_rem_units, live_accrued


def _has_first_clear_reward(node: MapResourceNode) -> bool:
    """判断无主资源点是否仍带有未领取的首破赏金（不泄露具体数额）。"""
    return (not bool(node.npc_cleared)) and yield_has_assets(node.first_clear_reward)


def _serialize_yield_amounts(
    yield_dict: dict[str, Any],
    item_names: dict[str, str],
) -> list[dict[str, Any]]:
    resource_labels = dict(ResourceType.choices)
    rows: list[dict[str, Any]] = []
    for res_key, amount in (yield_dict.get("resources") or {}).items():
        if int(amount or 0) > 0:
            rows.append(
                {
                    "kind": "resource",
                    "key": str(res_key),
                    "label": resource_labels.get(str(res_key), str(res_key)),
                    "amount": int(amount),
                }
            )
    for item_key, amount in (yield_dict.get("items") or {}).items():
        if int(amount or 0) > 0:
            rows.append(
                {
                    "kind": "item",
                    "key": str(item_key),
                    "label": item_names.get(str(item_key), str(item_key)),
                    "amount": int(amount),
                }
            )
    return rows


def _serialize_yield_categories(
    yield_dict: dict[str, Any],
    item_names: dict[str, str],
) -> list[dict[str, str]]:
    """仅返回非零产出的资源/道具品类标签，隐藏具体数量以保留探索感并防抓包窥探。"""
    return [
        {
            "kind": str(entry["kind"]),
            "key": str(entry["key"]),
            "label": str(entry["label"]),
        }
        for entry in _serialize_yield_amounts(yield_dict, item_names)
    ]


def _collect_manor_active_node_usage(
    manor: Manor,
) -> tuple[set[int], dict[int, int], dict[int, int]]:
    """纯只读统计庄园当前活跃占领/行军节点集合及各节点在途增援门客/护院数。"""
    rows = ResourceNodeOccupation.objects.filter(
        manor=manor,
        status__in=ACTIVE_OCCUPATION_SLOT_STATUSES,
    ).values("node_id", "status", "is_reinforcement", "guest_snapshots", "initial_troops")
    active_node_ids: set[int] = set()
    in_flight_guests_by_node: dict[int, int] = {}
    in_flight_troops_by_node: dict[int, int] = {}
    for row in rows:
        nid = int(row["node_id"])
        active_node_ids.add(nid)
        if row["is_reinforcement"] and row["status"] == ResourceNodeOccupation.Status.MARCHING:
            in_flight_guests_by_node[nid] = in_flight_guests_by_node.get(nid, 0) + len(row["guest_snapshots"] or [])
            troop_cnt = sum(int(v or 0) for v in (row["initial_troops"] or {}).values())
            in_flight_troops_by_node[nid] = in_flight_troops_by_node.get(nid, 0) + troop_cnt
    return active_node_ids, in_flight_guests_by_node, in_flight_troops_by_node


def _can_manor_deploy_to_node(
    *,
    viewer_manor: Manor,
    viewer_guild_id: int | None,
    active_node_ids: set[int],
    in_flight_reinf_guests: int = 0,
    expedition_usage: PersonalExpeditionUsage | None = None,
    node: MapResourceNode,
    now: datetime,
    config: ResourceNodeConfig,
    live_rem_units: int | None = None,
) -> tuple[bool, str]:
    effective_rem = int(node.pool_units_remaining) if live_rem_units is None else int(live_rem_units)
    if node.status not in ACTIVE_NODE_STATUSES or effective_rem <= 0:
        return False, "该资源点已枯竭消失"
    if node.status == MapResourceNode.Status.OPEN:
        if node.expires_at <= now:
            return False, "该资源点已过期"
        travel_seconds = compute_resource_node_travel_seconds(viewer_manor, config.rules)
        if node.expires_at <= now + timedelta(seconds=travel_seconds):
            return False, "该资源点即将过期，无法在消失前抵达"

    occ = node.current_occupation if node.status == MapResourceNode.Status.OCCUPIED else None
    is_self_occupying = bool(
        occ is not None and occ.manor_id == viewer_manor.pk and occ.status == ResourceNodeOccupation.Status.OCCUPYING
    )
    if is_self_occupying and occ is not None:
        if occ.max_hold_until and occ.max_hold_until <= now:
            return False, "该资源点即将采空消失"
        if bool(active_node_ids - {int(node.pk)}):
            return False, f"单次仅可占领或前往 {config.rules.max_concurrent_active} 个资源点"
        used_guests = len(occ.guest_snapshots or []) + max(0, int(in_flight_reinf_guests))
        remaining_slots = max(0, int(viewer_manor.max_squad_size) - used_guests)
        if remaining_slots <= 0:
            return False, f"驻守及在途增援门客已达悠嘻宝塔上限（{viewer_manor.max_squad_size}名）"
        if expedition_usage is not None and expedition_usage.is_full:
            return False, format_personal_expedition_limit_message(expedition_usage.limit)
        return True, ""

    if int(node.pk) in active_node_ids:
        return False, "先遣部队尚在行军途中，占领后方可增援"
    if len(active_node_ids) >= config.rules.max_concurrent_active:
        return False, f"单次仅可占领或前往 {config.rules.max_concurrent_active} 个资源点"

    is_newbie_protected = bool(viewer_manor.newbie_protection_until and viewer_manor.newbie_protection_until > now)
    if node.status == MapResourceNode.Status.OPEN:
        if is_newbie_protected and int(node.tier) > config.rules.protected_max_open_tier:
            return False, f"新手保护期内仅可占领 1~{config.rules.protected_max_open_tier} 级无主资源点"
        if expedition_usage is not None and expedition_usage.is_full:
            return False, format_personal_expedition_limit_message(expedition_usage.limit)
        return True, ""

    # 已占领点（他人占领）
    if occ is None:
        if expedition_usage is not None and expedition_usage.is_full:
            return False, format_personal_expedition_limit_message(expedition_usage.limit)
        return True, ""
    if occ.max_hold_until and occ.max_hold_until <= now:
        return False, "该资源点即将采空消失"
    if occ.manor_id == viewer_manor.pk:
        return False, "当前无法增援该资源点"
    if viewer_guild_id is not None and _get_manor_guild_id(occ.manor) == viewer_guild_id:
        return False, "同帮会成员正在占领该资源点"
    if is_newbie_protected:
        return False, "新手保护期内无法抢夺他人占领的资源点"
    if node.protection_until and node.protection_until > now:
        return False, "该资源点处于易主保护期内"
    if expedition_usage is not None and expedition_usage.is_full:
        return False, format_personal_expedition_limit_message(expedition_usage.limit)
    return True, ""


def get_manor_resource_node_summary(
    manor: Manor,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    expedition_usage: PersonalExpeditionUsage | None = None,
) -> dict[str, Any]:
    """纯只读获取庄园当前的资源点占领/行军/返程状态、矿池剩余比例与实时收益摘要。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()
    resolved_expedition_usage = expedition_usage or get_personal_expedition_usage(manor)
    time_scale_mult = float(get_time_scale().multiplier)
    today = timezone.localdate(current_time)

    state = ManorResourceNodeState.objects.filter(manor=manor).first()
    daily_occupied_seconds = int(state.daily_occupied_seconds) if state and state.stat_date == today else 0
    daily_robbery_count = int(state.daily_robbery_count) if state and state.stat_date == today else 0

    active_occupations = list(
        ResourceNodeOccupation.objects.filter(
            manor=manor,
            status__in=ACTIVE_VISIBLE_OCCUPATION_STATUSES,
        )
        .select_related("node", "node__current_occupation")
        .order_by("-started_at", "-id")
    )

    holder_manor_ids: set[int] = {int(manor.pk)}
    for occ in active_occupations:
        cur = occ.node.current_occupation if occ.node.status == MapResourceNode.Status.OCCUPIED else None
        if cur is not None:
            holder_manor_ids.add(int(cur.manor_id))
    holder_daily_states = _load_manor_daily_state_map(holder_manor_ids)

    active_slot_node_ids = {
        int(occ.node_id) for occ in active_occupations if occ.status in ACTIVE_OCCUPATION_SLOT_STATUSES
    }
    slot_used = len(active_slot_node_ids)
    in_flight_reinf_guests_by_node: dict[int, int] = {}
    for occ in active_occupations:
        if occ.is_reinforcement and occ.status == ResourceNodeOccupation.Status.MARCHING:
            nid = int(occ.node_id)
            in_flight_reinf_guests_by_node[nid] = in_flight_reinf_guests_by_node.get(nid, 0) + len(
                occ.guest_snapshots or []
            )
    held_node_ids = [occ.node_id for occ in active_occupations if occ.status == ResourceNodeOccupation.Status.OCCUPYING]
    incoming_map: dict[int, tuple[int, datetime | None]] = {}
    if held_node_ids:
        held_node_protection_map = {
            int(occ.node_id): occ.node.protection_until
            for occ in active_occupations
            if occ.status == ResourceNodeOccupation.Status.OCCUPYING
        }
        viewer_guild_id = _get_manor_guild_id(manor)
        incoming_qs = (
            ResourceNodeOccupation.objects.filter(
                node_id__in=held_node_ids,
                status=ResourceNodeOccupation.Status.MARCHING,
                is_reinforcement=False,
            )
            .exclude(manor_id=manor.pk)
            .select_related("manor__user__guild_membership")
        )
        for marching_occ in incoming_qs:
            if viewer_guild_id is not None and _get_manor_guild_id(marching_occ.manor) == viewer_guild_id:
                continue
            arrival_check_time = marching_occ.arrive_at or current_time
            if (
                marching_occ.manor.newbie_protection_until
                and marching_occ.manor.newbie_protection_until > arrival_check_time
            ):
                continue
            node_protection_until = held_node_protection_map.get(int(marching_occ.node_id))
            if node_protection_until and node_protection_until > arrival_check_time:
                continue
            prev_cnt, prev_earliest = incoming_map.get(int(marching_occ.node_id), (0, None))
            cand_arrive = marching_occ.arrive_at
            next_earliest = (
                cand_arrive
                if prev_earliest is None or (cand_arrive is not None and cand_arrive < prev_earliest)
                else prev_earliest
            )
            incoming_map[int(marching_occ.node_id)] = (prev_cnt + 1, next_earliest)

    item_keys: set[str] = set()
    for occ in active_occupations:
        item_keys.update(_collect_item_keys_from_yield_spec(occ.node.base_hourly_yield or {}))
        item_keys.update((occ.node.initial_pool or {}).get("items", {}).keys())
        item_keys.update((occ.node.remaining_pool or {}).get("items", {}).keys())
        item_keys.update((occ.accrued_yield or {}).get("items", {}).keys())
        item_keys.update((occ.loot_yield or {}).get("items", {}).keys())
        item_keys.update((occ.protected_bonus or {}).get("items", {}).keys())
    item_names = _load_item_names(item_keys)

    serialized_occupations: list[dict[str, Any]] = []
    for occ in active_occupations:
        node = occ.node
        if occ.status == ResourceNodeOccupation.Status.OCCUPYING:
            pool_occ: ResourceNodeOccupation | None = occ
        elif node.status == MapResourceNode.Status.OCCUPIED and node.current_occupation is not None:
            pool_occ = node.current_occupation
        else:
            pool_occ = None

        pool_owner_stat_date: date | None = None
        pool_owner_raw_daily: int | None = None
        pool_owner_today_daily = 0
        if pool_occ is not None:
            pool_owner_stat_date, pool_owner_raw_daily = holder_daily_states.get(int(pool_occ.manor_id), (None, 0))
            pool_owner_today_daily = pool_owner_raw_daily if pool_owner_stat_date == today else 0

        _init_pool, live_rem_pool, total_units, live_rem_units, projected_accrued = _project_live_pool_and_accrued(
            node=node,
            occ=pool_occ,
            daily_occupied_seconds=pool_owner_today_daily,
            now=current_time,
            time_scale_mult=time_scale_mult,
            config=resolved_config,
            owner_stat_date=pool_owner_stat_date,
            owner_raw_daily_seconds=pool_owner_raw_daily,
        )
        live_accrued = (
            projected_accrued
            if occ.status == ResourceNodeOccupation.Status.OCCUPYING
            else normalize_yield_dict(occ.accrued_yield)
        )
        combined_yield = merge_yield_dicts(live_accrued, occ.loot_yield, occ.protected_bonus)
        incoming_count, earliest_attack = (
            incoming_map.get(occ.node_id, (0, None))
            if occ.status == ResourceNodeOccupation.Status.OCCUPYING
            else (0, None)
        )
        is_recall_locked = bool(
            occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and occ.recall_locked_until
            and occ.recall_locked_until > current_time
        )
        is_hold_done = bool(
            occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and (live_rem_units <= 0 or (occ.max_hold_until and occ.max_hold_until <= current_time))
        )
        can_retreat = bool(
            occ.status == ResourceNodeOccupation.Status.MARCHING and occ.arrive_at and occ.arrive_at > current_time
        )
        can_recall = bool(
            occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and not is_hold_done
            and (not is_recall_locked or incoming_count > 0)
        )
        remaining_percent = round((live_rem_units / float(max(1, total_units))) * 100.0, 1)
        is_reinforcement = bool(occ.is_reinforcement)
        status_display = (
            "增援行军中"
            if is_reinforcement and occ.status == ResourceNodeOccupation.Status.MARCHING
            else occ.get_status_display()
        )
        tower_max_squad_size = int(manor.max_squad_size)
        in_flight_guest_count = (
            in_flight_reinf_guests_by_node.get(int(node.pk), 0)
            if occ.status == ResourceNodeOccupation.Status.OCCUPYING
            else 0
        )
        remaining_squad_slots = (
            max(0, tower_max_squad_size - len(occ.guest_snapshots or []) - in_flight_guest_count)
            if occ.status == ResourceNodeOccupation.Status.OCCUPYING
            else 0
        )
        can_reinforce = bool(
            occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and not is_hold_done
            and remaining_squad_slots > 0
            and not bool(active_slot_node_ids - {int(node.pk)})
            and not resolved_expedition_usage.is_full
        )
        serialized_occupations.append(
            {
                "id": occ.pk,
                "node_id": node.pk,
                "node_name": node.name,
                "node_tier": int(node.tier),
                "has_hermit": bool(node.is_active_hermit),
                "status": occ.status,
                "status_display": status_display,
                "is_reinforcement": is_reinforcement,
                "end_reason": occ.end_reason,
                "guest_count": len(occ.guest_snapshots or []),
                "troop_count": sum(int(v) for v in (occ.initial_troops or {}).values()),
                "in_flight_guest_count": in_flight_guest_count,
                "tower_max_squad_size": tower_max_squad_size,
                "remaining_squad_slots": remaining_squad_slots,
                "can_reinforce": can_reinforce,
                "multiplier_bp": int(occ.effective_multiplier_bp),
                "multiplier_percent": round(int(occ.effective_multiplier_bp) / 100.0, 1),
                "node_remaining_percent": remaining_percent,
                "node_remaining_pool": _serialize_yield_categories(live_rem_pool, item_names),
                "next_state_at": occ.next_state_at.isoformat() if occ.next_state_at else None,
                "occupied_at": occ.occupied_at.isoformat() if occ.occupied_at else None,
                "last_settled_at": occ.last_settled_at.isoformat() if occ.last_settled_at else None,
                "max_hold_until": occ.max_hold_until.isoformat() if occ.max_hold_until else None,
                "recall_locked_until": occ.recall_locked_until.isoformat() if occ.recall_locked_until else None,
                "is_recall_locked": is_recall_locked,
                "incoming_count": incoming_count,
                "earliest_incoming_at": earliest_attack.isoformat() if earliest_attack else None,
                "can_retreat": can_retreat,
                "can_recall": can_recall,
                "requires_flee_confirm": incoming_count > 0,
                "early_recall_keep_percent": int(round(resolved_config.rules.early_recall_keep_ratio * 100)),
                "robbery_percent": int(round(resolved_config.rules.robbery_ratio * 100)),
                "estimated_yield": _serialize_yield_amounts(combined_yield, item_names),
            }
        )

    return {
        "slot_used": slot_used,
        "slot_limit": int(resolved_config.rules.max_concurrent_active),
        "active_expedition_count": resolved_expedition_usage.total,
        "max_expeditions": resolved_expedition_usage.limit,
        "expedition_limit_reached": resolved_expedition_usage.is_full,
        "resource_node_expedition_count": resolved_expedition_usage.resource_nodes,
        "daily_occupied_seconds": daily_occupied_seconds,
        "daily_full_rate_seconds": int(resolved_config.rules.daily_full_rate_seconds),
        "daily_robbery_count": daily_robbery_count,
        "daily_robbery_limit": int(resolved_config.rules.daily_robbery_limit),
        "early_recall_keep_percent": int(round(resolved_config.rules.early_recall_keep_ratio * 100)),
        "robbery_percent": int(round(resolved_config.rules.robbery_ratio * 100)),
        "occupations": serialized_occupations,
        "travel_time_seconds": compute_resource_node_travel_seconds(manor, resolved_config.rules),
        "hold_duration_seconds": compute_resource_node_hold_seconds(resolved_config.rules),
    }


def list_resource_nodes(
    viewer_manor: Manor,
    *,
    tier: int | None = None,
    status_filter: str = "all",
    page: int = 1,
    page_size: int = 12,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
) -> dict[str, Any]:
    """纯只读分页查询当前大地图活跃野外资源点（含固定矿池实时剩余量）。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()
    time_scale_mult = float(get_time_scale().multiplier)
    today = timezone.localdate(current_time)
    viewer_guild_id = _get_manor_guild_id(viewer_manor)

    active_node_ids, in_flight_guests_by_node, _in_flight_troops_by_node = _collect_manor_active_node_usage(
        viewer_manor
    )
    expedition_usage = get_personal_expedition_usage(viewer_manor)

    qs = MapResourceNode.objects.filter(
        status__in=ACTIVE_NODE_STATUSES,
        pool_units_remaining__gt=0,
    ).select_related(
        "current_occupation",
        "current_occupation__manor",
        "current_occupation__manor__user",
        "current_occupation__manor__user__guild_membership",
        "current_occupation__manor__user__guild_membership__guild",
    )
    # 过滤掉已过期且无主的点（纯读过滤，绝不写库）
    qs = qs.exclude(status=MapResourceNode.Status.OPEN, expires_at__lte=current_time)

    if tier in VALID_TIERS:
        qs = qs.filter(tier=tier)
    if status_filter == "open":
        qs = qs.filter(status=MapResourceNode.Status.OPEN)
    elif status_filter == "occupied":
        qs = qs.filter(status=MapResourceNode.Status.OCCUPIED)
    elif status_filter == "hermit":
        qs = qs.filter(has_hermit=True, hermit_resolved=False)

    qs = qs.annotate(
        active_hermit_rank=Case(
            When(has_hermit=True, hermit_resolved=False, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    ).order_by("-active_hermit_rank", "-tier", "status", "id")
    total = qs.count()
    safe_page = max(1, int(page))
    safe_size = max(1, min(50, int(page_size)))
    offset = (safe_page - 1) * safe_size
    nodes = list(qs[offset : offset + safe_size])

    owner_manor_ids = {
        int(node.current_occupation.manor_id)
        for node in nodes
        if node.status == MapResourceNode.Status.OCCUPIED and node.current_occupation is not None
    }
    owner_daily_states = _load_manor_daily_state_map(owner_manor_ids)

    item_keys: set[str] = set()
    for node in nodes:
        item_keys.update(_collect_item_keys_from_yield_spec(node.base_hourly_yield or {}))
        item_keys.update((node.initial_pool or {}).get("items", {}).keys())
        item_keys.update((node.remaining_pool or {}).get("items", {}).keys())
        item_keys.update((node.dropped_loot or {}).get("items", {}).keys())
        if node.current_occupation is not None:
            item_keys.update((node.current_occupation.accrued_yield or {}).get("items", {}).keys())
            item_keys.update((node.current_occupation.loot_yield or {}).get("items", {}).keys())
    item_names = _load_item_names(item_keys)

    travel_seconds = compute_resource_node_travel_seconds(viewer_manor, resolved_config.rules)
    results: list[dict[str, Any]] = []
    for node in nodes:
        occ = node.current_occupation if node.status == MapResourceNode.Status.OCCUPIED else None
        garrison = resolved_config.garrisons[int(node.tier)]
        owner_stat_date, owner_raw_daily = (
            owner_daily_states.get(int(occ.manor_id), (None, 0)) if occ is not None else (None, 0)
        )
        owner_daily = owner_raw_daily if owner_stat_date == today else 0
        init_pool, live_rem_pool, total_units, live_rem_units, live_accrued = _project_live_pool_and_accrued(
            node=node,
            occ=occ,
            daily_occupied_seconds=owner_daily,
            now=current_time,
            time_scale_mult=time_scale_mult,
            config=resolved_config,
            owner_stat_date=owner_stat_date,
            owner_raw_daily_seconds=owner_raw_daily,
        )
        is_self_occupying = bool(
            occ is not None
            and occ.manor_id == viewer_manor.pk
            and occ.status == ResourceNodeOccupation.Status.OCCUPYING
        )
        in_flight_guests = in_flight_guests_by_node.get(int(node.pk), 0) if is_self_occupying else 0
        remaining_squad_slots = (
            max(0, int(viewer_manor.max_squad_size) - len(occ.guest_snapshots or []) - in_flight_guests)
            if is_self_occupying and occ is not None
            else 0
        )
        can_deploy, deploy_reason = _can_manor_deploy_to_node(
            viewer_manor=viewer_manor,
            viewer_guild_id=viewer_guild_id,
            active_node_ids=active_node_ids,
            in_flight_reinf_guests=in_flight_guests,
            expedition_usage=expedition_usage,
            node=node,
            now=current_time,
            config=resolved_config,
            live_rem_units=live_rem_units,
        )
        remaining_percent = round((live_rem_units / float(max(1, total_units))) * 100.0, 1)
        if is_self_occupying:
            if can_deploy:
                action_label = "增援"
            elif live_rem_units <= 0 or (
                occ is not None and occ.max_hold_until is not None and occ.max_hold_until <= current_time
            ):
                action_label = "结算中"
            elif remaining_squad_slots <= 0:
                action_label = "已满编"
            elif expedition_usage.is_full:
                action_label = "出征已满"
            else:
                action_label = "结算中"
        else:
            action_label = "抢夺" if occ is not None else "占领"

        owner_info = None
        if occ is not None:
            owner_robbable = merge_yield_dicts(live_accrued, occ.loot_yield)
            is_owner_self = occ.manor_id == viewer_manor.pk
            owner_info = {
                "manor_id": occ.manor_id,
                "manor_name": occ.manor.display_name,
                "guild_name": _get_manor_guild_name(occ.manor),
                "is_self": is_owner_self,
                "occupied_at": occ.occupied_at.isoformat() if occ.occupied_at else None,
                "max_hold_until": occ.max_hold_until.isoformat() if occ.max_hold_until else None,
                "multiplier_percent": round(int(occ.effective_multiplier_bp) / 100.0, 1),
                "robbable_yield": _serialize_yield_categories(owner_robbable, item_names),
            }
            if is_owner_self:
                owner_info["guest_count"] = len(occ.guest_snapshots or [])
                owner_info["troop_count"] = sum(int(v) for v in (occ.initial_troops or {}).values())
        results.append(
            {
                "id": node.pk,
                "template_key": node.template_key,
                "name": node.name,
                "description": node.description,
                "tier": int(node.tier),
                "node_kind": node.node_kind,
                "node_kind_display": node.get_node_kind_display(),
                "region": node.region,
                "region_display": REGION_DICT.get(node.region, node.region),
                "coordinate_x": int(node.coordinate_x),
                "coordinate_y": int(node.coordinate_y),
                "status": node.status,
                "status_display": node.get_status_display(),
                "has_hermit": bool(node.is_active_hermit),
                "garrison_label": garrison.label,
                "has_first_clear_reward": _has_first_clear_reward(node),
                "remaining_pool": _serialize_yield_categories(live_rem_pool, item_names),
                "dropped_loot": _serialize_yield_categories(node.dropped_loot or {}, item_names),
                "remaining_percent": remaining_percent,
                "owner": owner_info,
                "is_protected": bool(node.protection_until and node.protection_until > current_time),
                "protection_until": node.protection_until.isoformat() if node.protection_until else None,
                "expires_at": node.expires_at.isoformat() if node.expires_at else None,
                "travel_seconds": travel_seconds,
                "can_deploy": can_deploy,
                "deploy_reason": deploy_reason,
                "action_label": action_label,
                "is_reinforcement": is_self_occupying,
                "remaining_squad_slots": remaining_squad_slots,
                "in_flight_guest_count": in_flight_guests,
                "tower_max_squad_size": int(viewer_manor.max_squad_size),
            }
        )

    return {
        "results": results,
        "total": total,
        "page": safe_page,
        "page_size": safe_size,
        "has_more": safe_page * safe_size < total,
        "summary": get_manor_resource_node_summary(
            viewer_manor,
            now=current_time,
            config=resolved_config,
            expedition_usage=expedition_usage,
        ),
    }


def get_resource_node_deploy_context(
    manor: Manor,
    node: MapResourceNode,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
) -> dict[str, Any]:
    """为野外资源点出征配置页面准备纯只读上下文（含固定矿池实时剩余量与预计采空耗时配置）。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()
    time_scale_mult = float(get_time_scale().multiplier)
    today = timezone.localdate(current_time)
    viewer_guild_id = _get_manor_guild_id(manor)
    active_node_ids, in_flight_guests_by_node, in_flight_troops_by_node = _collect_manor_active_node_usage(manor)
    expedition_usage = get_personal_expedition_usage(manor)
    available_guests = list(
        manor.guests.filter(status=GuestStatus.IDLE)
        .select_related("template")
        .prefetch_related("skills")
        .order_by("-level", "template__name")
    )
    from gameplay.utils.travel import squad_has_rudolph_sleigh_express

    for guest in available_guests:
        setattr(guest, "has_rudolph_sleigh_express", squad_has_rudolph_sleigh_express((guest,)))
    occ = node.current_occupation if node.status == MapResourceNode.Status.OCCUPIED else None
    is_reinforcement = bool(
        occ is not None and occ.manor_id == manor.pk and occ.status == ResourceNodeOccupation.Status.OCCUPYING
    )
    occupied_guest_count = len(occ.guest_snapshots or []) if is_reinforcement and occ is not None else 0
    occupied_troop_count = (
        sum(int(v or 0) for v in (occ.initial_troops or {}).values()) if is_reinforcement and occ is not None else 0
    )
    in_flight_guest_count = in_flight_guests_by_node.get(int(node.pk), 0) if is_reinforcement else 0
    in_flight_troop_count = in_flight_troops_by_node.get(int(node.pk), 0) if is_reinforcement else 0
    existing_guest_count = occupied_guest_count + in_flight_guest_count
    existing_troop_count = occupied_troop_count + in_flight_troop_count
    tower_max_squad_size = int(manor.max_squad_size)
    remaining_squad_slots = (
        max(0, tower_max_squad_size - existing_guest_count) if is_reinforcement else tower_max_squad_size
    )

    owner_stat_date: date | None = None
    owner_raw_daily = 0
    if occ is not None:
        owner_state = ManorResourceNodeState.objects.filter(manor_id=occ.manor_id).first()
        if owner_state is not None:
            owner_stat_date = owner_state.stat_date
            owner_raw_daily = int(owner_state.daily_occupied_seconds or 0)
    owner_daily = owner_raw_daily if owner_stat_date == today else 0

    init_pool, live_rem_pool, total_units, live_rem_units, live_accrued = _project_live_pool_and_accrued(
        node=node,
        occ=occ,
        daily_occupied_seconds=owner_daily,
        now=current_time,
        time_scale_mult=time_scale_mult,
        config=resolved_config,
        owner_stat_date=owner_stat_date,
        owner_raw_daily_seconds=owner_raw_daily,
    )
    can_deploy, deploy_reason = _can_manor_deploy_to_node(
        viewer_manor=manor,
        viewer_guild_id=viewer_guild_id,
        active_node_ids=active_node_ids,
        in_flight_reinf_guests=in_flight_guest_count,
        expedition_usage=expedition_usage,
        node=node,
        now=current_time,
        config=resolved_config,
        live_rem_units=live_rem_units,
    )
    remaining_ratio = max(0.0, min(1.0, float(live_rem_units) / float(max(1, total_units))))
    remaining_percent = round(remaining_ratio * 100.0, 1)

    item_keys = _collect_item_keys_from_yield_spec(node.base_hourly_yield or {})
    item_keys.update(init_pool.get("items", {}).keys())
    item_keys.update(live_rem_pool.get("items", {}).keys())
    item_keys.update((node.dropped_loot or {}).get("items", {}).keys())
    if occ is not None:
        item_keys.update(live_accrued.get("items", {}).keys())
        item_keys.update((occ.loot_yield or {}).get("items", {}).keys())
    item_names = _load_item_names(item_keys)

    garrison = resolved_config.garrisons[int(node.tier)]
    travel_seconds = compute_resource_node_travel_seconds(manor, resolved_config.rules)
    hold_seconds = compute_resource_node_hold_seconds(resolved_config.rules)
    viewer_daily = owner_daily
    if occ is None or occ.manor_id != manor.pk:
        viewer_state = ManorResourceNodeState.objects.filter(manor=manor).first()
        viewer_daily = (
            int(viewer_state.daily_occupied_seconds or 0)
            if viewer_state is not None and viewer_state.stat_date == today
            else 0
        )
    daily_full_remaining_seconds = max(0, int(resolved_config.rules.daily_full_rate_seconds) - viewer_daily)
    if is_reinforcement and occ is not None and occ.occupied_at is not None:
        hard_cap_at = occ.occupied_at + timedelta(seconds=hold_seconds)
        remaining_hold_real_seconds = max(0.0, (hard_cap_at - current_time).total_seconds())
        remaining_max_hold_hours = round((remaining_hold_real_seconds * max(1.0, time_scale_mult)) / 3600.0, 4)
    else:
        remaining_max_hold_hours = round(float(resolved_config.rules.max_hold_seconds) / 3600.0, 4)
    remaining_pool_labels = _serialize_yield_categories(live_rem_pool, item_names)
    dropped_loot_labels = _serialize_yield_categories(node.dropped_loot or {}, item_names)
    is_robbery_target = occ is not None and not is_reinforcement
    owner_robbable_labels = (
        _serialize_yield_categories(merge_yield_dicts(live_accrued, occ.loot_yield), item_names)
        if is_robbery_target and occ is not None
        else []
    )

    return {
        "manor": manor,
        "node": node,
        "node_is_active_hermit": bool(node.is_active_hermit),
        "node_region_display": REGION_DICT.get(node.region, node.region),
        "garrison_label": garrison.label,
        "has_first_clear_reward": _has_first_clear_reward(node),
        "current_owner_name": occ.manor.display_name if occ else "",
        "current_owner_guild": _get_manor_guild_name(occ.manor) if occ else "",
        "remaining_percent": remaining_percent,
        "remaining_pool_labels": remaining_pool_labels,
        "dropped_loot_labels": dropped_loot_labels,
        "owner_robbable_labels": owner_robbable_labels,
        "early_recall_keep_percent": int(round(resolved_config.rules.early_recall_keep_ratio * 100)),
        "robbery_percent": int(round(resolved_config.rules.robbery_ratio * 100)),
        "deploy_config_json": {
            "remaining_ratio": remaining_ratio,
            "pool_base_hours": float(resolved_config.rules.pool_base_hours),
            "max_hold_hours": round(float(resolved_config.rules.max_hold_seconds) / 3600.0, 1),
            "remaining_max_hold_hours": remaining_max_hold_hours,
            "daily_full_remaining_seconds": daily_full_remaining_seconds,
            "daily_overflow_efficiency": float(resolved_config.rules.daily_overflow_efficiency),
            "time_scale_multiplier": time_scale_mult,
            "base_travel_time_seconds": int(resolved_config.rules.base_travel_time_seconds),
            "is_under_march_order": bool(getattr(manor, "is_under_march_order", False)),
            "travel_time_seconds": int(travel_seconds),
            "is_reinforcement": is_reinforcement,
            "existing_guest_count": existing_guest_count,
            "existing_troop_count": existing_troop_count,
            "multiplier_config": {
                "base": resolved_config.gathering_multiplier.base,
                "per_guest": resolved_config.gathering_multiplier.per_guest,
                "max_guest_bonus": resolved_config.gathering_multiplier.max_guest_bonus,
                "per_100_troops": resolved_config.gathering_multiplier.per_100_troops,
                "max_troop_bonus": resolved_config.gathering_multiplier.max_troop_bonus,
                "max_multiplier": resolved_config.gathering_multiplier.max_multiplier,
            },
        },
        "available_guests": available_guests,
        "player_troops": get_player_troops(manor, include_bank=True),
        "max_squad_size": remaining_squad_slots,
        "tower_max_squad_size": tower_max_squad_size,
        "occupied_guest_count": occupied_guest_count,
        "occupied_troop_count": occupied_troop_count,
        "in_flight_guest_count": in_flight_guest_count,
        "in_flight_troop_count": in_flight_troop_count,
        "existing_guest_count": existing_guest_count,
        "existing_troop_count": existing_troop_count,
        "travel_seconds": travel_seconds,
        "travel_minutes": round(travel_seconds / 60.0, 1),
        "hold_seconds": hold_seconds,
        "action_points_cost": int(resolved_config.rules.action_points_cost),
        "can_deploy": can_deploy,
        "deploy_reason": deploy_reason,
        "is_robbery_target": is_robbery_target,
        "is_reinforcement": is_reinforcement,
        "active_expedition_count": expedition_usage.total,
        "max_expeditions": expedition_usage.limit,
        "expedition_limit_reached": expedition_usage.is_full,
    }
