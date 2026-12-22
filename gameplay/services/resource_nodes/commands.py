"""野外资源点四层写模型命令：出征、撤退、80%主动召回/70%弃点、抵达开战、固定矿池采空与每10分钟隐士判定。"""

from __future__ import annotations

import logging
import math
import random
from datetime import date, datetime, timedelta
from functools import partial
from importlib import import_module
from typing import Any, Mapping

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.constants.resources import ResourceType
from core.exceptions import ActionPointsInsufficientError, GameError, TroopLoadoutError
from core.utils.celery import safe_apply_async
from core.utils.db_locks import self_lock_targets
from core.utils.time_scale import get_time_scale
from gameplay.models import (
    ItemTemplate,
    Manor,
    ManorResourceNodeState,
    MapResourceNode,
    Message,
    ResourceEvent,
    ResourceNodeOccupation,
    ResourceNodeSpawnState,
)
from gameplay.models.resource_nodes import POOL_PROGRESS_SCALE
from gameplay.services.action_points import consume_action_points
from gameplay.services.expedition_limits import (
    format_personal_expedition_limit_message,
    get_active_personal_expedition_count,
    get_personal_expedition_limit,
)
from gameplay.services.inventory.core import add_item_to_inventory_locked
from gameplay.services.manor.troop_dispatch import deduct_dispatch_troops_locked
from gameplay.services.pvp_runtime.lifecycle import TravelTimeline
from gameplay.services.raid.combat.troop_ops import _return_troops_to_storage, trim_troop_loadout_to_capacity
from gameplay.services.resources import grant_resources_locked
from gameplay.services.technology import build_player_battle_technology_payload
from gameplay.services.utils.messages import create_message
from guests.guest_rules import compute_guest_troop_capacity
from guests.models import Guest, GuestStatus, GuestTemplate
from guests.services.status import persist_guest_status_transitions

from .combat import build_full_hp_snapshots_for_occupation, run_wild_resource_npc_battle, run_wild_resource_pvp_battle
from .config import ResourceNodeConfig, get_resource_node_config
from .hermit import (
    build_hermit_claim_mail_payload,
    resolve_hermit_depletion_locked,
    resolve_hermit_periodic_ticks_locked,
)
from .queries import ACTIVE_NODE_STATUSES, ACTIVE_OCCUPATION_SLOT_STATUSES, _get_manor_guild_id
from .yield_math import (
    build_initial_pool_from_hourly_yield,
    calculate_gathering_multiplier_bp,
    compute_estimated_deplete_seconds,
    compute_resource_node_hold_seconds,
    compute_resource_node_travel_seconds,
    empty_yield_dict,
    merge_yield_dicts,
    normalize_yield_dict,
    settle_pool_extraction,
    split_robbery_yield,
    yield_has_assets,
)

logger = logging.getLogger(__name__)


def _schedule_task(task_name: str, occupation_id: int, countdown: int) -> None:
    try:
        tasks_mod = import_module("gameplay.tasks.resource_nodes")
        task = getattr(tasks_mod, task_name, None)
    except Exception:
        logger.warning("Failed to import resource_nodes task %s", task_name, exc_info=True)
        return
    if task is None:
        return
    safe_apply_async(
        task,
        args=[int(occupation_id)],
        countdown=max(1, int(countdown)),
        logger=logger,
        log_message=f"resource_nodes:{task_name} dispatch failed",
        log_extra={"component": "resource_nodes", "task_name": task_name, "occupation_id": int(occupation_id)},
        defer_long_eta=True,
    )


def _format_yield_text(yield_dict: Mapping[str, Any] | None) -> str:
    norm = normalize_yield_dict(yield_dict)
    parts: list[str] = []
    resource_labels = dict(ResourceType.choices)
    for key, amount in norm["resources"].items():
        parts.append(f"{resource_labels.get(key, key)}×{amount}")
    if norm["items"]:
        names = dict(ItemTemplate.objects.filter(key__in=norm["items"].keys()).values_list("key", "name"))
        for key, qty in norm["items"].items():
            parts.append(f"{names.get(key, key)}×{qty}")
    return "、".join(parts) if parts else "无"


def _format_duration_cn(seconds: int) -> str:
    safe_sec = max(1, int(seconds))
    hours, rem = divmod(safe_sec, 3600)
    minutes = rem // 60
    if hours > 0 and minutes > 0:
        return f"{hours}小时{minutes}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{max(1, minutes)}分钟"


def _make_readonly_manor_state_snapshot(
    manor: Manor,
    *,
    now: datetime,
) -> ManorResourceNodeState:
    """纯只读构建与 _get_or_create_locked_manor_state 等价的内存态配额快照（含跨零点前日配额）。"""
    today = timezone.localdate(now)
    existing = ManorResourceNodeState.objects.filter(manor=manor).first()
    if existing is None:
        return ManorResourceNodeState(manor=manor, stat_date=today, daily_occupied_seconds=0, daily_robbery_count=0)
    snapshot = ManorResourceNodeState(
        manor=manor,
        stat_date=existing.stat_date,
        daily_occupied_seconds=int(existing.daily_occupied_seconds),
        daily_robbery_count=int(existing.daily_robbery_count),
    )
    if snapshot.stat_date != today:
        snapshot._prev_stat_date = snapshot.stat_date  # type: ignore[attr-defined]
        snapshot._prev_daily_occupied_seconds = int(snapshot.daily_occupied_seconds)  # type: ignore[attr-defined]
        snapshot.stat_date = today
        snapshot.daily_occupied_seconds = 0
        snapshot.daily_robbery_count = 0
    return snapshot


def _get_or_create_locked_manor_state(manor: Manor, *, now: datetime) -> ManorResourceNodeState:
    today = timezone.localdate(now)
    state, _ = ManorResourceNodeState.objects.select_for_update().get_or_create(
        manor=manor,
        defaults={"stat_date": today},
    )
    if state.stat_date != today:
        # 暂存切换前一日的已占领秒数，供跨零点分段结算准确应用前日 12h 上限，且不把前日时长误计入次日配额。
        state._prev_stat_date = state.stat_date  # type: ignore[attr-defined]
        state._prev_daily_occupied_seconds = int(state.daily_occupied_seconds)  # type: ignore[attr-defined]
        state.stat_date = today
        state.daily_occupied_seconds = 0
        state.daily_robbery_count = 0
    return state


def _ensure_node_pool_initialized(node: MapResourceNode, config: ResourceNodeConfig) -> None:
    """兼容存量或手工构造的资源点：若尚未固化矿池则按基础时产补齐初始与剩余储量。"""
    if yield_has_assets(node.initial_pool):
        if int(node.pool_units_total or 0) <= 0:
            node.pool_units_total = POOL_PROGRESS_SCALE
        return
    initial_pool = build_initial_pool_from_hourly_yield(
        node.base_hourly_yield or {},
        pool_base_hours=config.rules.pool_base_hours,
        rng=random.Random(int(node.pk or 1)),
    )
    node.initial_pool = initial_pool
    node.remaining_pool = normalize_yield_dict(initial_pool)
    node.pool_units_total = POOL_PROGRESS_SCALE
    node.pool_units_remaining = POOL_PROGRESS_SCALE


def _validate_deploy_inputs(
    guest_ids: list[Any],
    troop_loadout: Mapping[str, Any] | None,
) -> tuple[list[int], dict[str, int]]:
    if not isinstance(guest_ids, list) or not guest_ids:
        raise GameError("请选择至少一名出征门客")
    normalized_guest_ids: list[int] = []
    for raw_gid in guest_ids:
        if isinstance(raw_gid, bool):
            raise GameError("门客参数无效")
        try:
            gid = int(raw_gid)
        except (TypeError, ValueError) as exc:
            raise GameError("门客参数无效") from exc
        if gid <= 0:
            raise GameError("门客参数无效")
        if gid not in normalized_guest_ids:
            normalized_guest_ids.append(gid)

    raw_loadout = {} if troop_loadout is None else troop_loadout
    if not isinstance(raw_loadout, Mapping):
        raise GameError("护院配置无效")
    normalized_troops: dict[str, int] = {}
    for raw_key, raw_count in raw_loadout.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise GameError("护院配置无效")
        if isinstance(raw_count, bool) or isinstance(raw_count, float):
            raise GameError("护院配置无效")
        if raw_count is None or raw_count == "":
            continue
        try:
            count = int(raw_count)
        except (TypeError, ValueError) as exc:
            raise GameError("护院配置无效") from exc
        if count < 0:
            raise GameError("护院数量不能为负")
        if count > 0:
            normalized_troops[raw_key.strip()] = count

    return normalized_guest_ids, normalized_troops


def _is_under_newbie_protection(manor: Manor, now: datetime) -> bool:
    """判断庄园当前是否处于新手保护期（免战牌不影响野外资源点争夺）。"""
    return bool(manor.newbie_protection_until and manor.newbie_protection_until > now)


def _has_enemy_marching_to_node(node: MapResourceNode, holder_manor: Manor, *, now: datetime) -> bool:
    """检查目标资源点是否存在敌方（非本人、非同帮会、抵达时不处于新手保护期且不会撞上易主保护期）正在行军逼近的部队。"""
    holder_guild_id = _get_manor_guild_id(holder_manor)
    marching_rows = (
        ResourceNodeOccupation.objects.filter(
            node=node,
            status=ResourceNodeOccupation.Status.MARCHING,
            is_reinforcement=False,
        )
        .exclude(manor_id=holder_manor.pk)
        .select_related("manor__user__guild_membership")
    )
    for occ in marching_rows:
        if holder_guild_id is not None and _get_manor_guild_id(occ.manor) == holder_guild_id:
            continue
        arrival_check_time = occ.arrive_at or now
        if _is_under_newbie_protection(occ.manor, arrival_check_time):
            continue
        if node.protection_until and node.protection_until > arrival_check_time:
            continue
        return True
    return False


def _settle_occupation_segment_locked(
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    *,
    seg_start: datetime,
    seg_end: datetime,
    daily_before: int,
    time_scale_mult: float,
    config: ResourceNodeConfig,
) -> tuple[int, bool]:
    elapsed_real = (seg_end - seg_start).total_seconds()
    if elapsed_real <= 0 or int(node.pool_units_remaining) <= 0:
        return 0, int(node.pool_units_remaining) <= 0
    new_accrued, new_remaining_pool, new_units_rem, new_rem_state, elapsed_game, is_depleted = settle_pool_extraction(
        initial_pool=node.initial_pool or {},
        remaining_pool=node.remaining_pool or {},
        pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
        pool_units_remaining=int(node.pool_units_remaining),
        effective_multiplier_bp=int(occ.effective_multiplier_bp),
        elapsed_real_seconds=elapsed_real,
        time_scale_multiplier=time_scale_mult,
        daily_occupied_seconds_before=int(daily_before),
        rules=config.rules,
        remainder_state=occ.yield_remainder,
        accrued_yield=occ.accrued_yield,
    )
    occ.accrued_yield = new_accrued
    occ.yield_remainder = new_rem_state
    occ.last_settled_at = seg_end
    node.remaining_pool = new_remaining_pool
    node.pool_units_remaining = int(new_units_rem)
    return int(elapsed_game), is_depleted


def _resolve_daily_before_for_date(manor_state: ManorResourceNodeState, target_date: date) -> int:
    """按目标自然日取对应当日的已占领秒数（兼容跨零点切日后的前日暂存配额）。"""
    if manor_state.stat_date == target_date:
        return int(manor_state.daily_occupied_seconds or 0)
    prev_stat_date = getattr(manor_state, "_prev_stat_date", None)
    if prev_stat_date == target_date:
        return int(getattr(manor_state, "_prev_daily_occupied_seconds", 0) or 0)
    return 0


def _settle_occupation_locked(
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    manor_state: ManorResourceNodeState,
    *,
    up_to: datetime,
    config: ResourceNodeConfig,
) -> bool:
    """在已锁事务内按固定矿池扣减结算 [last_settled_at, up_to] 的产出（跨零点按自然日切分），返回矿池是否已采空。"""
    _ensure_node_pool_initialized(node, config)
    anchor = occ.last_settled_at or occ.occupied_at
    if anchor is None:
        return int(node.pool_units_remaining) <= 0
    if up_to <= anchor:
        return int(node.pool_units_remaining) <= 0

    time_scale_mult = float(get_time_scale().multiplier)
    anchor_date = timezone.localdate(anchor)
    up_to_date = timezone.localdate(up_to)
    if anchor_date < up_to_date:
        # 跨自然日切分：先用前日配额结清 [anchor, 次日 00:00) 且绝不计入次日配额，再以次日配额结清 [次日 00:00, up_to]。
        today_start = timezone.localtime(up_to).replace(hour=0, minute=0, second=0, microsecond=0)
        prev_daily = _resolve_daily_before_for_date(manor_state, anchor_date)
        _prev_elapsed, is_depleted = _settle_occupation_segment_locked(
            occ,
            node,
            seg_start=anchor,
            seg_end=today_start,
            daily_before=prev_daily,
            time_scale_mult=time_scale_mult,
            config=config,
        )
        if is_depleted or up_to <= today_start:
            return is_depleted
        elapsed_today, is_depleted = _settle_occupation_segment_locked(
            occ,
            node,
            seg_start=today_start,
            seg_end=up_to,
            daily_before=_resolve_daily_before_for_date(manor_state, up_to_date),
            time_scale_mult=time_scale_mult,
            config=config,
        )
        if up_to_date == manor_state.stat_date:
            manor_state.daily_occupied_seconds = int(manor_state.daily_occupied_seconds) + elapsed_today
        return is_depleted

    elapsed_game, is_depleted = _settle_occupation_segment_locked(
        occ,
        node,
        seg_start=anchor,
        seg_end=up_to,
        daily_before=_resolve_daily_before_for_date(manor_state, up_to_date),
        time_scale_mult=time_scale_mult,
        config=config,
    )
    if up_to_date == manor_state.stat_date:
        manor_state.daily_occupied_seconds = int(manor_state.daily_occupied_seconds) + elapsed_game
    return is_depleted


def _estimate_live_deplete_time(
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    manor_state: ManorResourceNodeState,
    *,
    up_to: datetime,
    config: ResourceNodeConfig,
) -> datetime | None:
    """若当前占领在 [anchor, up_to] 内（含跨零点增速）已经采空，返回精确采空时刻；否则返回 None。"""
    _ensure_node_pool_initialized(node, config)
    anchor = occ.last_settled_at or occ.occupied_at
    if anchor is None or up_to <= anchor:
        return None

    time_scale_mult = float(get_time_scale().multiplier)
    rem_units = int(node.pool_units_remaining)
    rem_pool = node.remaining_pool or {}
    rem_state = occ.yield_remainder or {}
    accrued = occ.accrued_yield or {}

    anchor_date = timezone.localdate(anchor)
    up_to_date = timezone.localdate(up_to)
    seg_start = anchor
    seg_daily_before = _resolve_daily_before_for_date(manor_state, up_to_date)

    if anchor_date < up_to_date:
        today_start = timezone.localtime(up_to).replace(hour=0, minute=0, second=0, microsecond=0)
        prev_daily = _resolve_daily_before_for_date(manor_state, anchor_date)
        accrued, rem_pool, rem_units, rem_state, _g1, depleted_day1 = settle_pool_extraction(
            initial_pool=node.initial_pool or {},
            remaining_pool=rem_pool,
            pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
            pool_units_remaining=rem_units,
            effective_multiplier_bp=int(occ.effective_multiplier_bp),
            elapsed_real_seconds=(today_start - anchor).total_seconds(),
            time_scale_multiplier=time_scale_mult,
            daily_occupied_seconds_before=prev_daily,
            rules=config.rules,
            remainder_state=rem_state,
            accrued_yield=accrued,
        )
        if depleted_day1:
            exact_sec = compute_estimated_deplete_seconds(
                pool_units_remaining=int(node.pool_units_remaining),
                pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
                effective_multiplier_bp=int(occ.effective_multiplier_bp),
                daily_occupied_seconds_before=prev_daily,
                time_scale_multiplier=time_scale_mult,
                rules=config.rules,
            )
            return min(today_start, anchor + timedelta(seconds=exact_sec))
        seg_start = today_start
        seg_daily_before = _resolve_daily_before_for_date(manor_state, up_to_date)

    if up_to <= seg_start:
        return None
    _, _, _, _, _, depleted_seg2 = settle_pool_extraction(
        initial_pool=node.initial_pool or {},
        remaining_pool=rem_pool,
        pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
        pool_units_remaining=rem_units,
        effective_multiplier_bp=int(occ.effective_multiplier_bp),
        elapsed_real_seconds=(up_to - seg_start).total_seconds(),
        time_scale_multiplier=time_scale_mult,
        daily_occupied_seconds_before=seg_daily_before,
        rules=config.rules,
        remainder_state=rem_state,
        accrued_yield=accrued,
    )
    if not depleted_seg2:
        return None
    exact_sec = compute_estimated_deplete_seconds(
        pool_units_remaining=rem_units,
        pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
        effective_multiplier_bp=int(occ.effective_multiplier_bp),
        daily_occupied_seconds_before=seg_daily_before,
        time_scale_multiplier=time_scale_mult,
        rules=config.rules,
    )
    return min(up_to, seg_start + timedelta(seconds=exact_sec))


def _deliver_hermit_outcome_locked(
    *,
    outcome: dict[str, Any],
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    manor: Manor,
    spawn_state: ResourceNodeSpawnState | None,
    now: datetime,
    config: ResourceNodeConfig,
) -> None:
    """在已锁事务内兑现隐士奇遇结果（发隐士可领取邮件或高士赠礼，并启动全服冷却）。"""
    if outcome.get("triggered"):
        occ.hermit_outcome = outcome
        trigger_mode = str(outcome.get("trigger_mode") or "periodic")
        if outcome.get("kind") == "hermit":
            tpl = GuestTemplate.objects.filter(key=outcome["template_key"], is_hermit=True).first()
            if tpl is not None:
                expires_at = datetime.fromisoformat(str(outcome["expires_at"]))
                title, body, attachments = build_hermit_claim_mail_payload(
                    template=tpl,
                    node_name=node.name,
                    node_tier=int(node.tier),
                    expires_at=expires_at,
                    trigger_mode=trigger_mode,
                )
                create_message(
                    manor=manor,
                    kind=Message.Kind.REWARD,
                    title=title,
                    body=body,
                    attachments=attachments,
                )
        elif outcome.get("kind") == "fallback_gift":
            gift = outcome.get("gift") or {}
            occ.protected_bonus = merge_yield_dicts(occ.protected_bonus, gift)
            if trigger_mode == "periodic":
                gift_reason = (
                    "你当前处于个人隐士结缘冷却期内"
                    if outcome.get("reason") == "personal_cooldown"
                    else "你已集齐全部隐士"
                )
                create_message(
                    manor=manor,
                    kind=Message.Kind.REWARD,
                    title=f"山野奇遇：获赠高士赠礼（{node.tier}级「{node.name}」）",
                    body=(
                        f"你在 {node.tier}级野外资源点「{node.name}」驻守期间偶遇世外高人，"
                        f"因{gift_reason}，获赠高士赠礼：{_format_yield_text(gift)}（不可被抢夺，将随部队归队入账）。"
                    ),
                )

    if spawn_state is not None and node.has_hermit and node.hermit_resolved:
        spawn_state.next_hermit_spawn_after = now + timedelta(seconds=config.hermit.global_cooldown_seconds)
        spawn_state.save(update_fields=["next_hermit_spawn_after", "updated_at"])


def _advance_hermit_ticks_locked(
    *,
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    manor: Manor,
    manor_state: ManorResourceNodeState,
    spawn_state: ResourceNodeSpawnState | None,
    up_to: datetime,
    config: ResourceNodeConfig,
    rng: random.Random | None = None,
) -> bool:
    """推进采集期间已到期的每 10 分钟隐士周期判定，返回是否推进了判定进度。"""
    if not node.has_hermit or node.hermit_resolved:
        return False
    hit_outcome, ticks_consumed = resolve_hermit_periodic_ticks_locked(
        manor=manor,
        node=node,
        occ=occ,
        manor_state=manor_state,
        up_to=up_to,
        config=config,
        rng=rng,
    )
    if ticks_consumed <= 0:
        return False
    if hit_outcome is not None:
        _deliver_hermit_outcome_locked(
            outcome=hit_outcome,
            occ=occ,
            node=node,
            manor=manor,
            spawn_state=spawn_state,
            now=up_to,
            config=config,
        )
    return True


def _merge_troop_loadouts(
    base: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None,
) -> dict[str, int]:
    """合并两支队伍的护院编成（逐兵种累加正整数数量）。"""
    merged: dict[str, int] = {}
    for source in (base, extra):
        if not isinstance(source, Mapping):
            continue
        for key, raw_count in source.items():
            count = int(raw_count or 0)
            if count > 0:
                merged[str(key)] = merged.get(str(key), 0) + count
    return merged


def _merge_technology_snapshots(
    base: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """合并科技快照：各科技条目取较高等级，确保增援合流后包含最新科技与帮会兵种科技。"""
    merged: dict[str, Any] = {}
    merged_levels: dict[str, int] = {}
    for source in (base, extra):
        if not isinstance(source, Mapping):
            continue
        for key, val in source.items():
            if key != "levels":
                merged[str(key)] = val
        raw_levels = source.get("levels")
        if isinstance(raw_levels, Mapping):
            for tech_key, raw_level in raw_levels.items():
                if isinstance(raw_level, bool):
                    continue
                try:
                    level = int(raw_level)
                except (TypeError, ValueError):
                    continue
                key_str = str(tech_key)
                if level > merged_levels.get(key_str, 0):
                    merged_levels[key_str] = level
    merged["levels"] = merged_levels
    return merged


def _retreat_own_inflight_reinforcements_locked(
    *,
    node: MapResourceNode,
    holder_manor: Manor,
    now: datetime,
    reason_text: str,
    exclude_occ_id: int | None = None,
) -> list[tuple[int, int]]:
    """主队离开资源点时，令仍在行军途中的己方增援部队按方案 1 安全对称折返（零战斗、零损失）。"""
    qs = ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets()).filter(
        node=node,
        manor_id=holder_manor.pk,
        is_reinforcement=True,
        status=ResourceNodeOccupation.Status.MARCHING,
    )
    if exclude_occ_id is not None:
        qs = qs.exclude(pk=exclude_occ_id)
    reinforcements = list(qs.order_by("pk"))
    if not reinforcements:
        return []

    scheduled: list[tuple[int, int]] = []
    for reinf in reinforcements:
        schedule = TravelTimeline.from_activity(reinf).retreat_schedule(now=now)
        reinf.status = ResourceNodeOccupation.Status.RETREATED
        reinf.end_reason = ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
        reinf.return_at = schedule.return_at
        reinf.save(update_fields=["status", "end_reason", "return_at"])
        scheduled.append((int(reinf.pk), max(1, int(schedule.elapsed_seconds))))

    create_message(
        manor=holder_manor,
        kind=Message.Kind.SYSTEM,
        title=f"增援安全折返：{node.tier}级「{node.name}」",
        body=(
            f"因你在 {node.tier}级「{node.name}」的驻守已结束（{reason_text}），"
            f"正在赶往增援的 {len(reinforcements)} 支增援部队已自动安全折返，全员门客与护院零折损。"
        ),
    )
    return scheduled


def _finish_occupation_due_locked(
    *,
    occ: ResourceNodeOccupation,
    node: MapResourceNode,
    manor: Manor,
    manor_state: ManorResourceNodeState,
    spawn_state: ResourceNodeSpawnState | None,
    settle_time: datetime,
    now: datetime,
    config: ResourceNodeConfig,
    rng: random.Random | None = None,
    exclude_reinforcement_id: int | None = None,
) -> tuple[int, bool]:
    """在已持锁事务内收口已采空或达最长驻守上限的占领记录，返回 (countdown_seconds, is_depleted)。"""
    _advance_hermit_ticks_locked(
        occ=occ,
        node=node,
        manor=manor,
        manor_state=manor_state,
        spawn_state=spawn_state,
        up_to=settle_time,
        config=config,
        rng=rng,
    )
    is_depleted = _settle_occupation_locked(occ, node, manor_state, up_to=settle_time, config=config)

    if is_depleted:
        if node.has_hermit and not node.hermit_resolved:
            deplete_outcome = resolve_hermit_depletion_locked(
                manor=manor,
                node=node,
                manor_state=manor_state,
                now=now,
                config=config,
                rng=rng,
            )
            _deliver_hermit_outcome_locked(
                outcome=deplete_outcome,
                occ=occ,
                node=node,
                manor=manor,
                spawn_state=spawn_state,
                now=now,
                config=config,
            )
        node.status = MapResourceNode.Status.DEPLETED
        node.current_occupation = None
        node.protection_until = None
        node.remaining_pool = empty_yield_dict()
        node.dropped_loot = empty_yield_dict()
        node.pool_units_remaining = 0
        occ.end_reason = ResourceNodeOccupation.EndReason.NODE_DEPLETED
    else:
        # 达单次 12 小时最长驻守兜底上限但矿池未空：保留剩余储量释放回无主状态，不触发采空隐士终极判定。
        node.current_occupation = None
        node.protection_until = None
        if node.expires_at > now:
            node.status = MapResourceNode.Status.OPEN
        else:
            node.status = MapResourceNode.Status.EXPIRED
            node.dropped_loot = empty_yield_dict()
            if spawn_state is not None and node.has_hermit and not node.hermit_resolved:
                spawn_state.next_hermit_spawn_after = now + timedelta(seconds=config.hermit.global_cooldown_seconds)
                spawn_state.save(update_fields=["next_hermit_spawn_after", "updated_at"])
        occ.end_reason = ResourceNodeOccupation.EndReason.MAX_HOLD_REACHED

    return_seconds = max(1, int(occ.travel_time))
    occ.status = ResourceNodeOccupation.Status.RETURNING
    occ.return_at = settle_time + timedelta(seconds=return_seconds)
    occ.save(
        update_fields=[
            "status",
            "end_reason",
            "accrued_yield",
            "yield_remainder",
            "protected_bonus",
            "hermit_outcome",
            "last_settled_at",
            "last_hermit_tick_at",
            "return_at",
        ]
    )
    node.save(
        update_fields=[
            "status",
            "current_occupation",
            "protection_until",
            "dropped_loot",
            "initial_pool",
            "remaining_pool",
            "pool_units_total",
            "pool_units_remaining",
            "hermit_resolved",
            "hermit_ticks_used",
        ]
    )
    manor_state.save(
        update_fields=[
            "stat_date",
            "daily_occupied_seconds",
            "daily_robbery_count",
            "hermit_cooldown_until",
            "updated_at",
        ]
    )
    aborted_reinf = _retreat_own_inflight_reinforcements_locked(
        node=node,
        holder_manor=manor,
        now=now,
        reason_text="资源点已采空" if is_depleted else "已达最长驻守上限",
        exclude_occ_id=exclude_reinforcement_id,
    )
    for reinf_id, reinf_cd in aborted_reinf:
        transaction.on_commit(
            partial(_schedule_task, "finalize_resource_node_return_task", reinf_id, reinf_cd),
            robust=True,
        )
    countdown_seconds = max(1, int((occ.return_at - now).total_seconds()))
    return countdown_seconds, is_depleted


class _ResourceNodeDeployLockRetry(Exception):
    """出征前预取的当前占领者庄园在加锁瞬间已易主，回滚后按最新占领者重锁一次。"""

    def __init__(self, holder_manor_id: int | None) -> None:
        super().__init__("resource_node_deploy_lock_retry")
        self.holder_manor_id = holder_manor_id


def deploy_to_resource_node(
    manor: Manor,
    node_id: int,
    guest_ids: list[Any],
    troop_loadout: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
) -> ResourceNodeOccupation:
    """派兵出征野外资源点（占领无主点、抢夺他人占领点，或向己方正在占领的点位增援）。"""
    resolved_config = config or get_resource_node_config()
    norm_guest_ids, norm_troops = _validate_deploy_inputs(guest_ids, troop_loadout)
    current_time = now or timezone.now()

    # 在进入事务前预读当前占领者庄园 ID，确保 atomic() 内在任何普通 SELECT 之前先完成
    # MapResourceNode -> Manor(pk ASC) 行锁，避免 MySQL REPEATABLE READ 冻结陈旧 ReadView 绕过单点上限。
    prefetched_node_meta = (
        MapResourceNode.objects.filter(pk=node_id)
        .values("status", "current_occupation_id", "current_occupation__manor_id")
        .first()
    )
    if prefetched_node_meta is None:
        raise GameError("目标资源点不存在")
    prefetched_holder_manor_id: int | None = (
        int(prefetched_node_meta["current_occupation__manor_id"])
        if prefetched_node_meta["status"] == MapResourceNode.Status.OCCUPIED
        and prefetched_node_meta["current_occupation__manor_id"] is not None
        else None
    )

    occupation: ResourceNodeOccupation | None = None
    for attempt in range(2):
        try:
            with transaction.atomic():
                # 严格锁序：MapResourceNode -> Manor(pk ASC) -> ResourceNodeOccupation(pk ASC) -> Guest(pk ASC)
                # 首段只执行 FOR UPDATE，绝不在锁 Manor 之前执行普通 SELECT。
                node = MapResourceNode.objects.select_for_update().filter(pk=node_id).first()
                if node is None:
                    raise GameError("目标资源点不存在")

                manor_ids = sorted(
                    {int(manor.pk), *([int(prefetched_holder_manor_id)] if prefetched_holder_manor_id else [])}
                )
                locked_manors = {
                    int(row.pk): row
                    for row in Manor.objects.select_for_update(of=self_lock_targets())
                    .select_related("user", "user__guild_membership")
                    .filter(pk__in=manor_ids)
                    .order_by("pk")
                }
                attacker_locked = locked_manors[int(manor.pk)]

                if node.status not in ACTIVE_NODE_STATUSES or int(node.pool_units_remaining) <= 0:
                    raise GameError("该资源点已枯竭消失，无法出征")
                if node.status == MapResourceNode.Status.OPEN and node.expires_at <= current_time:
                    raise GameError("该资源点已过期，无法出征")

                current_holder = None
                if node.status == MapResourceNode.Status.OCCUPIED and node.current_occupation_id is not None:
                    current_holder = ResourceNodeOccupation.objects.filter(pk=node.current_occupation_id).first()
                if current_holder is not None and int(current_holder.manor_id) not in locked_manors:
                    raise _ResourceNodeDeployLockRetry(int(current_holder.manor_id))
                if (
                    current_holder is not None
                    and current_holder.max_hold_until is not None
                    and current_holder.max_hold_until <= current_time
                ):
                    raise GameError("该资源点正在结算驻守，暂无法出征")
                holder_locked = locked_manors.get(int(current_holder.manor_id)) if current_holder else None

                if (
                    current_holder is not None
                    and holder_locked is not None
                    and current_holder.status == ResourceNodeOccupation.Status.OCCUPYING
                ):
                    holder_state_ro = _make_readonly_manor_state_snapshot(holder_locked, now=current_time)
                    if (
                        _estimate_live_deplete_time(
                            current_holder,
                            node,
                            holder_state_ro,
                            up_to=current_time,
                            config=resolved_config,
                        )
                        is not None
                    ):
                        raise GameError("该资源点已采空，正在自动结算归队，无法出征")

                is_self_occupying = bool(
                    current_holder is not None
                    and holder_locked is not None
                    and holder_locked.pk == attacker_locked.pk
                    and current_holder.status == ResourceNodeOccupation.Status.OCCUPYING
                )
                is_reinforcement = False

                if is_self_occupying and current_holder is not None:
                    other_active_exists = (
                        ResourceNodeOccupation.objects.filter(
                            manor=attacker_locked,
                            status__in=ACTIVE_OCCUPATION_SLOT_STATUSES,
                        )
                        .exclude(node=node)
                        .exists()
                    )
                    if other_active_exists:
                        raise GameError(
                            f"单次只能占领或前往 {resolved_config.rules.max_concurrent_active} 个资源点，请等待当前占领结束或召回后再出征"
                        )

                    same_node_active_occs = list(
                        ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
                        .filter(
                            node=node,
                            manor=attacker_locked,
                            status__in=ACTIVE_OCCUPATION_SLOT_STATUSES,
                        )
                        .order_by("pk")
                    )
                    locked_holder = next(
                        (row for row in same_node_active_occs if row.pk == current_holder.pk),
                        None,
                    )
                    if (
                        locked_holder is None
                        or locked_holder.status != ResourceNodeOccupation.Status.OCCUPYING
                        or (locked_holder.max_hold_until is not None and locked_holder.max_hold_until <= current_time)
                    ):
                        raise GameError("该资源点已采空或占领结束，无法增援")

                    used_guest_count = sum(len(row.guest_snapshots or []) for row in same_node_active_occs)
                    remaining_slots = max(0, int(attacker_locked.max_squad_size) - used_guest_count)
                    if remaining_slots <= 0:
                        raise GameError(
                            f"该资源点驻守及在途增援门客已达悠嘻宝塔上限（{attacker_locked.max_squad_size} 人），无法继续增援"
                        )
                    if len(norm_guest_ids) > remaining_slots:
                        raise GameError(
                            f"当前最多还可增援 {remaining_slots} 名门客（悠嘻宝塔上限 {attacker_locked.max_squad_size} 人）"
                        )
                    is_reinforcement = True
                else:
                    active_node_ids = set(
                        ResourceNodeOccupation.objects.filter(
                            manor=attacker_locked,
                            status__in=ACTIVE_OCCUPATION_SLOT_STATUSES,
                        ).values_list("node_id", flat=True)
                    )
                    if node.pk in active_node_ids:
                        raise GameError("先遣部队尚在行军途中，需成功占领资源点后方可增援")
                    if len(active_node_ids) >= resolved_config.rules.max_concurrent_active:
                        raise GameError(
                            f"单次只能占领或前往 {resolved_config.rules.max_concurrent_active} 个资源点，请等待当前占领结束或召回后再出征"
                        )

                    if current_holder is not None and holder_locked is not None:
                        if holder_locked.pk == attacker_locked.pk:
                            raise GameError("当前无法增援该资源点")
                        attacker_guild = _get_manor_guild_id(attacker_locked)
                        holder_guild = _get_manor_guild_id(holder_locked)
                        if attacker_guild is not None and attacker_guild == holder_guild:
                            raise GameError("不能抢夺同帮会成员占领的资源点")
                        if _is_under_newbie_protection(attacker_locked, current_time):
                            raise GameError("新手保护期内无法抢夺他人占领的资源点")
                        if node.protection_until and node.protection_until > current_time:
                            raise GameError("该资源点处于易主保护期内，请稍后再试")
                    else:
                        if (
                            _is_under_newbie_protection(attacker_locked, current_time)
                            and int(node.tier) > resolved_config.rules.protected_max_open_tier
                        ):
                            raise GameError(
                                f"新手保护期内仅可占领 1~{resolved_config.rules.protected_max_open_tier} 级无主资源点"
                            )

                    if len(norm_guest_ids) > attacker_locked.max_squad_size:
                        raise GameError(f"最多只能派遣 {attacker_locked.max_squad_size} 名门客出征")

                expedition_limit = get_personal_expedition_limit()
                if get_active_personal_expedition_count(attacker_locked) >= expedition_limit:
                    raise GameError(format_personal_expedition_limit_message(expedition_limit))

                guests = list(
                    Guest.objects.select_for_update(of=self_lock_targets())
                    .select_related("template")
                    .prefetch_related("skills", "gear_items__template")
                    .filter(pk__in=norm_guest_ids, manor=attacker_locked)
                    .order_by("pk")
                )
                if len(guests) != len(norm_guest_ids):
                    raise GameError("所选门客不存在或不属于你的庄园")
                for guest in guests:
                    if guest.status != GuestStatus.IDLE:
                        raise GameError(
                            f"门客「{guest.display_name}」当前处于{guest.get_status_display()}状态，无法出征"
                        )

                travel_seconds = compute_resource_node_travel_seconds(
                    attacker_locked,
                    resolved_config.rules,
                    guests=guests,
                )
                arrive_at = current_time + timedelta(seconds=travel_seconds)
                if node.status == MapResourceNode.Status.OPEN and node.expires_at <= arrive_at:
                    raise GameError("该资源点即将过期，无法在消失前抵达")

                total_troops = sum(norm_troops.values())
                max_troop_capacity = sum(int(compute_guest_troop_capacity(guest)) for guest in guests)
                if total_troops > max_troop_capacity:
                    raise GameError(f"携带护院数量（{total_troops}）超出所选门客总带兵上限（{max_troop_capacity}）")

                action_verb = "增援" if is_reinforcement else "出征"
                try:
                    consume_action_points(
                        attacker_locked,
                        resolved_config.rules.action_points_cost,
                        now=current_time,
                        insufficient_message=f"行动力不足，{action_verb}资源点需要 {resolved_config.rules.action_points_cost} 点行动力",
                    )
                except ActionPointsInsufficientError as exc:
                    raise GameError(str(exc)) from exc

                if norm_troops:
                    try:
                        deduct_dispatch_troops_locked(attacker_locked, norm_troops)
                    except TroopLoadoutError as exc:
                        raise GameError(str(exc)) from exc

                persist_guest_status_transitions(
                    guests,
                    GuestStatus.DEPLOYED,
                    now=current_time,
                    source="resource_node_deploy",
                )

                multiplier_bp = calculate_gathering_multiplier_bp(
                    guest_count=len(guests),
                    troop_count=total_troops,
                    config=resolved_config.gathering_multiplier,
                )
                snapshots = build_full_hp_snapshots_for_occupation(guests)
                tech_snapshot = build_player_battle_technology_payload(attacker_locked)
                if int(norm_troops.get("bloodthirsty_cavalry") or 0) > 0:
                    from guilds.services.technology import get_manor_guild_troop_tech_levels

                    levels = dict(tech_snapshot.get("levels") or {})
                    for tech_key, level in get_manor_guild_troop_tech_levels(attacker_locked).items():
                        levels.setdefault(tech_key, int(level))
                    tech_snapshot = {**tech_snapshot, "levels": levels}

                occupation = ResourceNodeOccupation.objects.create(
                    node=node,
                    manor=attacker_locked,
                    status=ResourceNodeOccupation.Status.MARCHING,
                    is_reinforcement=is_reinforcement,
                    guest_snapshots=snapshots,
                    technology_snapshot=tech_snapshot,
                    initial_troops=norm_troops,
                    travel_time=travel_seconds,
                    started_at=current_time,
                    arrive_at=arrive_at,
                    effective_multiplier_bp=multiplier_bp,
                )
                occupation.guests.set(guests)

                if holder_locked is not None and not is_reinforcement:
                    robbery_pct = int(round(resolved_config.rules.robbery_ratio * 100))
                    create_message(
                        manor=holder_locked,
                        kind=Message.Kind.SYSTEM,
                        title=f"资源点警报：「{node.name}」正遭敌军进犯",
                        body=(
                            f"{attacker_locked.display_name} 已派兵向你占领的 {node.tier}级「{node.name}」进发，"
                            f"预计于 {timezone.localtime(arrive_at).strftime('%m-%d %H:%M:%S')} 抵达交战！\n"
                            f"（交战双方门客与护院均满状态零折损；若战败且对方未达今日掠夺上限，将被抢夺 {robbery_pct}% 当前未归队收益）"
                        ),
                    )

                transaction.on_commit(
                    partial(_schedule_task, "process_resource_node_arrival_task", occupation.pk, travel_seconds),
                    robust=True,
                )
            break
        except _ResourceNodeDeployLockRetry as exc:
            prefetched_holder_manor_id = exc.holder_manor_id
            if attempt >= 1:
                raise GameError("该资源点归属刚刚发生变化，请刷新后重试")

    assert occupation is not None
    return occupation


def retreat_resource_node_march(
    manor: Manor,
    occupation_id: int,
    *,
    now: datetime | None = None,
) -> ResourceNodeOccupation:
    """行军抵达前主动撤退（按已行军时长对称折返）。"""
    current_time = now or timezone.now()
    with transaction.atomic():
        Manor.objects.select_for_update().filter(pk=manor.pk).first()
        occ = (
            ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
            .select_related("node")
            .filter(pk=occupation_id, manor_id=manor.pk)
            .first()
        )
        if occ is None:
            raise GameError("出征记录不存在")
        if occ.status != ResourceNodeOccupation.Status.MARCHING:
            raise GameError("仅行军中的部队可以中途撤退")
        if occ.arrive_at is not None and occ.arrive_at <= current_time:
            raise GameError("部队已抵达资源点，无法撤退")

        schedule = TravelTimeline.from_activity(occ).retreat_schedule(now=current_time)
        occ.status = ResourceNodeOccupation.Status.RETREATED
        occ.end_reason = ResourceNodeOccupation.EndReason.RETREATED_ENROUTE
        occ.return_at = schedule.return_at
        occ.save(update_fields=["status", "end_reason", "return_at"])

        countdown = max(1, int(schedule.elapsed_seconds))
        transaction.on_commit(
            partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, countdown),
            robust=True,
        )
    return occ


def recall_resource_node_occupation(
    manor: Manor,
    occupation_id: int,
    *,
    confirm_flee: bool = False,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> ResourceNodeOccupation:
    """占领期间主动提前召回：无敌情保留80%（损20%）；有敌情须确认弃点撤军（遗落70%留30%）。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()

    # 在事务外预读路由元数据，确保进入 atomic() 后首条 SQL 为 SELECT ... FOR UPDATE（避免 MySQL REPEATABLE READ 过时 ReadView）
    occ_meta = (
        ResourceNodeOccupation.objects.filter(pk=occupation_id, manor_id=manor.pk)
        .values("id", "node_id", "node__has_hermit")
        .first()
    )
    if occ_meta is None:
        raise GameError("占领记录不存在")

    with transaction.atomic():
        spawn_state = None
        if occ_meta["node__has_hermit"]:
            spawn_state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(singleton_key="default")

        node = MapResourceNode.objects.select_for_update().filter(pk=occ_meta["node_id"]).first()
        if node is None:
            raise GameError("资源点不存在")
        locked_manor = (
            Manor.objects.select_for_update(of=self_lock_targets())
            .select_related("user__guild_membership")
            .get(pk=manor.pk)
        )
        manor_state = _get_or_create_locked_manor_state(locked_manor, now=current_time)
        occ = (
            ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
            .filter(pk=occupation_id, manor_id=locked_manor.pk)
            .first()
        )
        if occ is None or occ.status != ResourceNodeOccupation.Status.OCCUPYING:
            raise GameError("当前队伍未处于占领驻守状态")
        if occ.max_hold_until is not None and occ.max_hold_until <= current_time:
            raise GameError("该资源点已采空或达驻守上限，正在自动结算归队，请刷新查看")

        has_incoming = _has_enemy_marching_to_node(node, locked_manor, now=current_time)
        if not has_incoming and occ.recall_locked_until and occ.recall_locked_until > current_time:
            remain_min = max(1, math.ceil((occ.recall_locked_until - current_time).total_seconds() / 60))
            raise GameError(f"夺点立足保护期内暂不可主动召回（剩余约 {remain_min} 分钟）")
        if has_incoming and not confirm_flee:
            robbery_pct = int(round(resolved_config.rules.robbery_ratio * 100))
            raise GameError(
                f"当前有敌军正在赶来抢夺，无法按普通召回撤离；如需弃点撤军请确认（将遗落 {robbery_pct}% 当前未归队收益）"
            )

        live_deplete_at = _estimate_live_deplete_time(
            occ, node, manor_state, up_to=current_time, config=resolved_config
        )
        effective_settle_time = live_deplete_at or current_time
        _advance_hermit_ticks_locked(
            occ=occ,
            node=node,
            manor=locked_manor,
            manor_state=manor_state,
            spawn_state=spawn_state,
            up_to=effective_settle_time,
            config=resolved_config,
            rng=rng,
        )
        is_depleted = _settle_occupation_locked(
            occ, node, manor_state, up_to=effective_settle_time, config=resolved_config
        )

        # 若召回瞬间矿池恰好已经采空，按正常采空 100% 满额归队并触发采空隐士终极判定（不扣 20%）。
        if is_depleted:
            countdown, _ = _finish_occupation_due_locked(
                occ=occ,
                node=node,
                manor=locked_manor,
                manor_state=manor_state,
                spawn_state=spawn_state,
                settle_time=effective_settle_time,
                now=current_time,
                config=resolved_config,
                rng=rng,
            )
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, countdown),
                robust=True,
            )
            return occ

        robbable = merge_yield_dicts(occ.accrued_yield, occ.loot_yield)
        if has_incoming:
            dropped, kept = split_robbery_yield(robbable, robbery_ratio=resolved_config.rules.robbery_ratio)
            node.dropped_loot = merge_yield_dicts(node.dropped_loot, dropped)
            occ.accrued_yield = kept
            occ.loot_yield = empty_yield_dict()
            occ.lost_to_robbery = dropped
            occ.end_reason = ResourceNodeOccupation.EndReason.FLED_UNDER_ATTACK
        else:
            # 无敌情主动提前召回：保留 80% 已采收益（损耗 20%，不退回矿池），首破赏金 100% 保留。
            loss_ratio = max(0.0, 1.0 - float(resolved_config.rules.early_recall_keep_ratio))
            lost, kept = split_robbery_yield(robbable, robbery_ratio=loss_ratio)
            occ.accrued_yield = kept
            occ.loot_yield = empty_yield_dict()
            occ.lost_to_robbery = lost
            occ.end_reason = ResourceNodeOccupation.EndReason.MANUAL_RECALL

        if node.current_occupation_id == occ.pk:
            node.current_occupation = None
            node.protection_until = None
            if has_incoming:
                grace_until = current_time + timedelta(
                    seconds=max(3600, int(resolved_config.rules.base_travel_time_seconds) * 2)
                )
                if node.expires_at < grace_until:
                    node.expires_at = grace_until
                node.status = MapResourceNode.Status.OPEN
            elif node.expires_at > current_time:
                node.status = MapResourceNode.Status.OPEN
            else:
                node.status = MapResourceNode.Status.EXPIRED
                node.dropped_loot = empty_yield_dict()
                if spawn_state is not None and node.has_hermit and not node.hermit_resolved:
                    spawn_state.next_hermit_spawn_after = current_time + timedelta(
                        seconds=resolved_config.hermit.global_cooldown_seconds
                    )
                    spawn_state.save(update_fields=["next_hermit_spawn_after", "updated_at"])
            node.save(
                update_fields=[
                    "status",
                    "current_occupation",
                    "protection_until",
                    "expires_at",
                    "initial_pool",
                    "remaining_pool",
                    "pool_units_total",
                    "pool_units_remaining",
                    "dropped_loot",
                    "hermit_resolved",
                    "hermit_ticks_used",
                ]
            )

        return_seconds = max(1, int(occ.travel_time))
        occ.status = ResourceNodeOccupation.Status.RETURNING
        occ.return_at = current_time + timedelta(seconds=return_seconds)
        occ.save(
            update_fields=[
                "status",
                "end_reason",
                "accrued_yield",
                "loot_yield",
                "lost_to_robbery",
                "protected_bonus",
                "hermit_outcome",
                "yield_remainder",
                "last_settled_at",
                "last_hermit_tick_at",
                "return_at",
            ]
        )
        manor_state.save(
            update_fields=[
                "stat_date",
                "daily_occupied_seconds",
                "daily_robbery_count",
                "hermit_cooldown_until",
                "updated_at",
            ]
        )

        aborted_reinf = _retreat_own_inflight_reinforcements_locked(
            node=node,
            holder_manor=locked_manor,
            now=current_time,
            reason_text="主队已弃点撤军" if has_incoming else "主队已主动召回",
        )
        for reinf_id, reinf_cd in aborted_reinf:
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", reinf_id, reinf_cd),
                robust=True,
            )

        transaction.on_commit(
            partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, return_seconds),
            robust=True,
        )
    return occ


class _ResourceNodeArrivalLockRetry(Exception):
    """抵达结算前预取的当前占领者庄园在加锁瞬间已易主，回滚后按最新占领者重锁一次。"""

    def __init__(self, defender_manor_id: int | None) -> None:
        super().__init__("resource_node_arrival_lock_retry")
        self.defender_manor_id = defender_manor_id


def process_resource_node_arrival(
    occupation_id: int,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> bool:
    """处理行军抵达：攻打 NPC 驻军或与当前占领者爆发零战损野战 PvP，抢夺 70% 并接力采集剩余矿池。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()

    # 在事务外预读路由元数据（含当前占领者庄园 ID），保证进入 atomic() 首段只执行 FOR UPDATE
    # （绝不在锁 Manor 之前执行普通 SELECT），避免 MySQL REPEATABLE READ 冻结陈旧 ReadView。
    meta = (
        ResourceNodeOccupation.objects.filter(pk=occupation_id)
        .values(
            "id",
            "node_id",
            "manor_id",
            "status",
            "node__has_hermit",
            "node__status",
            "node__current_occupation__manor_id",
        )
        .first()
    )
    if meta is None or meta["status"] != ResourceNodeOccupation.Status.MARCHING:
        return False

    prefetched_defender_manor_id: int | None = (
        int(meta["node__current_occupation__manor_id"])
        if meta["node__status"] == MapResourceNode.Status.OCCUPIED
        and meta["node__current_occupation__manor_id"] is not None
        else None
    )

    for attempt in range(2):
        try:
            return _process_resource_node_arrival_once(
                occupation_id=int(occupation_id),
                node_id=int(meta["node_id"]),
                attacker_manor_id=int(meta["manor_id"]),
                node_has_hermit=bool(meta["node__has_hermit"]),
                prefetched_defender_manor_id=prefetched_defender_manor_id,
                current_time=current_time,
                resolved_config=resolved_config,
                rng=rng,
            )
        except _ResourceNodeArrivalLockRetry as exc:
            prefetched_defender_manor_id = exc.defender_manor_id
            if attempt >= 1:
                logger.warning(
                    "process_resource_node_arrival ownership changed repeatedly occ_id=%s; rescheduling",
                    occupation_id,
                    extra={"component": "resource_nodes", "occupation_id": int(occupation_id)},
                )
                _schedule_task("process_resource_node_arrival_task", int(occupation_id), 1)
                return False
    return False


def _process_resource_node_arrival_once(
    *,
    occupation_id: int,
    node_id: int,
    attacker_manor_id: int,
    node_has_hermit: bool,
    prefetched_defender_manor_id: int | None,
    current_time: datetime,
    resolved_config: ResourceNodeConfig,
    rng: random.Random | None,
) -> bool:
    with transaction.atomic():
        # 严格锁序：ResourceNodeSpawnState? -> MapResourceNode -> Manor(pk ASC) -> ManorResourceNodeState -> ResourceNodeOccupation(pk ASC)
        # 首段只执行 FOR UPDATE，绝不在锁 Manor 之前执行普通 SELECT。
        spawn_state = None
        if node_has_hermit:
            spawn_state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(singleton_key="default")

        node = MapResourceNode.objects.select_for_update().filter(pk=node_id).first()
        if node is None:
            return False

        lock_manor_ids = sorted(
            {int(attacker_manor_id), *([int(prefetched_defender_manor_id)] if prefetched_defender_manor_id else [])}
        )
        locked_manors = {
            int(m.pk): m
            for m in Manor.objects.select_for_update(of=self_lock_targets())
            .select_related("user", "user__guild_membership")
            .filter(pk__in=lock_manor_ids)
            .order_by("pk")
        }
        attacker_manor = locked_manors.get(int(attacker_manor_id))
        if attacker_manor is None:
            return False

        _ensure_node_pool_initialized(node, resolved_config)

        defender_occ_id = node.current_occupation_id if node.status == MapResourceNode.Status.OCCUPIED else None
        defender_manor_id: int | None = None
        if defender_occ_id is not None:
            defender_manor_id = (
                ResourceNodeOccupation.objects.filter(pk=defender_occ_id).values_list("manor_id", flat=True).first()
            )
            if defender_manor_id is not None and int(defender_manor_id) not in locked_manors:
                raise _ResourceNodeArrivalLockRetry(int(defender_manor_id))

        defender_manor = locked_manors.get(int(defender_manor_id)) if defender_manor_id else None
        active_manor_ids = sorted({int(attacker_manor_id), *([int(defender_manor_id)] if defender_manor_id else [])})

        manor_states: dict[int, ManorResourceNodeState] = {}
        for mid in active_manor_ids:
            manor_states[mid] = _get_or_create_locked_manor_state(locked_manors[mid], now=current_time)

        occ_ids = sorted({int(occupation_id), *([int(defender_occ_id)] if defender_occ_id else [])})
        locked_occs = {
            int(row.pk): row
            for row in ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
            .filter(pk__in=occ_ids)
            .order_by("pk")
        }
        attacker_occ = locked_occs.get(int(occupation_id))
        if attacker_occ is None or attacker_occ.status != ResourceNodeOccupation.Status.MARCHING:
            return False
        if attacker_occ.arrive_at is not None and attacker_occ.arrive_at > current_time:
            return False

        defender_occ = locked_occs.get(int(defender_occ_id)) if defender_occ_id else None
        attacker_occ.manor = attacker_manor
        if defender_occ is not None and defender_manor is not None:
            defender_occ.manor = defender_manor

        # 若前任占领已到采空/最长驻守截止时刻（或因唯一门客释放已无驻守门客），先在同事务内收口前任。
        if (
            node.status == MapResourceNode.Status.OCCUPIED
            and defender_occ is not None
            and defender_occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and (
                not (defender_occ.guest_snapshots or [])
                or (defender_occ.max_hold_until is not None and defender_occ.max_hold_until <= current_time)
            )
        ):
            def_state_due = manor_states[int(defender_occ.manor_id)]
            due_base_settle = (
                min(current_time, defender_occ.max_hold_until)
                if defender_occ.max_hold_until is not None
                else current_time
            )
            due_exact_deplete = _estimate_live_deplete_time(
                defender_occ, node, def_state_due, up_to=due_base_settle, config=resolved_config
            )
            due_settle_time = (
                min(due_base_settle, due_exact_deplete) if due_exact_deplete is not None else due_base_settle
            )
            def_countdown, _ = _finish_occupation_due_locked(
                occ=defender_occ,
                node=node,
                manor=defender_manor,  # type: ignore[arg-type]
                manor_state=def_state_due,
                spawn_state=spawn_state,
                settle_time=due_settle_time,
                now=current_time,
                config=resolved_config,
                rng=rng,
                exclude_reinforcement_id=int(attacker_occ.pk),
            )
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", defender_occ.pk, def_countdown),
                robust=True,
            )

        # 若当前仍有玩家占领，先推进其已到期的 10 分钟隐士判定与固定矿池扣减（若刚好采空则直接收口）。
        if (
            node.status == MapResourceNode.Status.OCCUPIED
            and defender_occ is not None
            and defender_occ.status == ResourceNodeOccupation.Status.OCCUPYING
            and defender_manor is not None
        ):
            def_state = manor_states[int(defender_occ.manor_id)]
            def_deplete_at = _estimate_live_deplete_time(
                defender_occ, node, def_state, up_to=current_time, config=resolved_config
            )
            def_settle_time = def_deplete_at or current_time
            _advance_hermit_ticks_locked(
                occ=defender_occ,
                node=node,
                manor=defender_manor,
                manor_state=def_state,
                spawn_state=spawn_state,
                up_to=def_settle_time,
                config=resolved_config,
                rng=rng,
            )
            def_depleted = _settle_occupation_locked(
                defender_occ, node, def_state, up_to=def_settle_time, config=resolved_config
            )
            if def_depleted:
                def_countdown, _ = _finish_occupation_due_locked(
                    occ=defender_occ,
                    node=node,
                    manor=defender_manor,
                    manor_state=def_state,
                    spawn_state=spawn_state,
                    settle_time=def_settle_time,
                    now=current_time,
                    config=resolved_config,
                    rng=rng,
                    exclude_reinforcement_id=int(attacker_occ.pk),
                )
                transaction.on_commit(
                    partial(_schedule_task, "finalize_resource_node_return_task", defender_occ.pk, def_countdown),
                    robust=True,
                )

        # 情况 0：增援队伍抵达（仅可并入己方仍在占领中的主队；若已易主/撤离/采空/超编则按方案 1 零损失安全返程）
        if attacker_occ.is_reinforcement:
            can_merge = bool(
                node.status == MapResourceNode.Status.OCCUPIED
                and int(node.pool_units_remaining) > 0
                and defender_occ is not None
                and defender_occ.status == ResourceNodeOccupation.Status.OCCUPYING
                and defender_occ.manor_id == attacker_occ.manor_id
            )
            merged_snapshots: list[dict[str, Any]] = []
            merge_fail_reason = "原驻守状态已结束或资源点已易主/枯竭"
            if can_merge and defender_occ is not None:
                merged_snapshots = [dict(s) for s in (defender_occ.guest_snapshots or [])]
                existing_guest_ids = {
                    int(s["guest_id"])
                    for s in merged_snapshots
                    if isinstance(s, Mapping) and s.get("guest_id") is not None
                }
                for snap in list(attacker_occ.guest_snapshots or []):
                    snap_gid = snap.get("guest_id") if isinstance(snap, Mapping) else None
                    if snap_gid is not None and int(snap_gid) in existing_guest_ids:
                        continue
                    merged_snapshots.append(dict(snap))
                    if snap_gid is not None:
                        existing_guest_ids.add(int(snap_gid))
                if len(merged_snapshots) > int(attacker_manor.max_squad_size):
                    can_merge = False
                    merge_fail_reason = f"合并后门客人数超出悠嘻宝塔上限（{attacker_manor.max_squad_size}名）"

            if not can_merge or defender_occ is None:
                # 若当前由其他玩家占领中，先将前序结算结果落盘，避免丢失其进度
                if (
                    node.status == MapResourceNode.Status.OCCUPIED
                    and defender_occ is not None
                    and defender_occ.status == ResourceNodeOccupation.Status.OCCUPYING
                ):
                    defender_occ.save(
                        update_fields=[
                            "accrued_yield",
                            "yield_remainder",
                            "protected_bonus",
                            "hermit_outcome",
                            "last_settled_at",
                            "last_hermit_tick_at",
                        ]
                    )
                    node.save(
                        update_fields=[
                            "initial_pool",
                            "remaining_pool",
                            "pool_units_total",
                            "pool_units_remaining",
                            "hermit_resolved",
                            "hermit_ticks_used",
                        ]
                    )
                    manor_states[int(defender_occ.manor_id)].save(
                        update_fields=[
                            "stat_date",
                            "daily_occupied_seconds",
                            "daily_robbery_count",
                            "hermit_cooldown_until",
                            "updated_at",
                        ]
                    )
                elif node.status == MapResourceNode.Status.OPEN and node.expires_at <= current_time:
                    node.status = MapResourceNode.Status.EXPIRED
                    node.dropped_loot = empty_yield_dict()
                    node.save(update_fields=["status", "dropped_loot"])
                    if spawn_state is not None and node.has_hermit and not node.hermit_resolved:
                        spawn_state.next_hermit_spawn_after = current_time + timedelta(
                            seconds=resolved_config.hermit.global_cooldown_seconds
                        )
                        spawn_state.save(update_fields=["next_hermit_spawn_after", "updated_at"])

                ret_sec = max(1, int(attacker_occ.travel_time))
                attacker_occ.status = ResourceNodeOccupation.Status.RETURNING
                attacker_occ.end_reason = ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
                attacker_occ.return_at = current_time + timedelta(seconds=ret_sec)
                attacker_occ.save(update_fields=["status", "end_reason", "return_at"])
                transaction.on_commit(
                    partial(_schedule_task, "finalize_resource_node_return_task", attacker_occ.pk, ret_sec),
                    robust=True,
                )
                create_message(
                    manor=attacker_manor,
                    kind=Message.Kind.SYSTEM,
                    title=f"增援返程：{node.tier}级「{node.name}」",
                    body=(
                        f"你的增援部队抵达 {node.tier}级「{node.name}」时，因{merge_fail_reason}未能合流，"
                        f"增援部队未发生战斗，正全员零折损安全返程。"
                    ),
                )
                return True

            # 合流并入己方主占领队：转移 M2M 门客、合并快照/护院/科技、按新倍率重算预计采空时刻
            reinforce_guests = list(attacker_occ.guests.select_for_update(of=self_lock_targets()).order_by("pk"))
            if reinforce_guests:
                defender_occ.guests.add(*reinforce_guests)
                attacker_occ.guests.clear()

            added_guest_count = len(attacker_occ.guest_snapshots or [])
            added_troop_count = sum(int(v or 0) for v in (attacker_occ.initial_troops or {}).values())
            merged_troops = _merge_troop_loadouts(defender_occ.initial_troops, attacker_occ.initial_troops)
            merged_tech = _merge_technology_snapshots(
                defender_occ.technology_snapshot,
                attacker_occ.technology_snapshot,
            )
            new_multiplier_bp = calculate_gathering_multiplier_bp(
                guest_count=len(merged_snapshots),
                troop_count=sum(merged_troops.values()),
                config=resolved_config.gathering_multiplier,
            )
            def_state = manor_states[int(defender_occ.manor_id)]
            time_scale_mult = float(get_time_scale().multiplier)
            deplete_seconds = compute_estimated_deplete_seconds(
                pool_units_remaining=int(node.pool_units_remaining),
                pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
                effective_multiplier_bp=new_multiplier_bp,
                daily_occupied_seconds_before=int(def_state.daily_occupied_seconds),
                time_scale_multiplier=time_scale_mult,
                rules=resolved_config.rules,
            )
            hard_cap_at = (
                defender_occ.occupied_at + timedelta(seconds=compute_resource_node_hold_seconds(resolved_config.rules))
                if defender_occ.occupied_at is not None
                else current_time + timedelta(seconds=deplete_seconds)
            )
            new_max_hold_until = min(current_time + timedelta(seconds=deplete_seconds), hard_cap_at)
            if new_max_hold_until <= current_time:
                new_max_hold_until = current_time + timedelta(seconds=1)
            new_countdown = max(1, int((new_max_hold_until - current_time).total_seconds()))

            defender_occ.guest_snapshots = merged_snapshots
            defender_occ.initial_troops = merged_troops
            defender_occ.technology_snapshot = merged_tech
            defender_occ.effective_multiplier_bp = new_multiplier_bp
            defender_occ.max_hold_until = new_max_hold_until
            defender_occ.save(
                update_fields=[
                    "guest_snapshots",
                    "initial_troops",
                    "technology_snapshot",
                    "effective_multiplier_bp",
                    "max_hold_until",
                    "accrued_yield",
                    "yield_remainder",
                    "protected_bonus",
                    "hermit_outcome",
                    "last_settled_at",
                    "last_hermit_tick_at",
                ]
            )
            node.save(
                update_fields=[
                    "initial_pool",
                    "remaining_pool",
                    "pool_units_total",
                    "pool_units_remaining",
                    "hermit_resolved",
                    "hermit_ticks_used",
                ]
            )
            def_state.save(
                update_fields=[
                    "stat_date",
                    "daily_occupied_seconds",
                    "daily_robbery_count",
                    "hermit_cooldown_until",
                    "updated_at",
                ]
            )

            attacker_occ.status = ResourceNodeOccupation.Status.COMPLETED
            attacker_occ.end_reason = ResourceNodeOccupation.EndReason.REINFORCED
            attacker_occ.completed_at = current_time
            attacker_occ.troops_released = True
            attacker_occ.save(update_fields=["status", "end_reason", "completed_at", "troops_released"])

            transaction.on_commit(
                partial(_schedule_task, "complete_resource_node_occupation_task", defender_occ.pk, new_countdown),
                robust=True,
            )
            capped_by_hold = current_time + timedelta(seconds=deplete_seconds) >= hard_cap_at
            reinf_eta_note = (
                f"预计最长驻守 {_format_duration_cn(new_countdown)} 后携全额收益自动归队（届时未采空部分将释放回无主状态）。"
                if capped_by_hold
                else f"预计 {_format_duration_cn(new_countdown)} 后采空并自动归队。"
            )
            create_message(
                manor=attacker_manor,
                kind=Message.Kind.SYSTEM,
                title=f"增援合流成功：{node.tier}级「{node.name}」",
                body=(
                    f"你的增援部队（{added_guest_count}名门客 / {added_troop_count}名护院）已顺利并入 "
                    f"{node.tier}级「{node.name}」主驻军！\n"
                    f"合流后总驻守：{len(merged_snapshots)}名门客 / {sum(merged_troops.values())}名护院，"
                    f"最新采集效率：{new_multiplier_bp / 100:.1f}%，"
                    f"{reinf_eta_note}"
                ),
            )
            return True

        # 情况 1：点位已采空消失或过期
        if (
            node.status in {MapResourceNode.Status.DEPLETED, MapResourceNode.Status.EXPIRED}
            or int(node.pool_units_remaining) <= 0
            or (node.status == MapResourceNode.Status.OPEN and node.expires_at <= current_time)
        ):
            is_expired_node = node.status == MapResourceNode.Status.EXPIRED or (
                node.status == MapResourceNode.Status.OPEN and node.expires_at <= current_time
            )
            gone_reason = "已过期消失" if is_expired_node else "已采空消失"
            if node.status == MapResourceNode.Status.OPEN and node.expires_at <= current_time:
                node.status = MapResourceNode.Status.EXPIRED
                node.dropped_loot = empty_yield_dict()
                node.save(update_fields=["status", "dropped_loot"])
                if spawn_state is not None and node.has_hermit and not node.hermit_resolved:
                    spawn_state.next_hermit_spawn_after = current_time + timedelta(
                        seconds=resolved_config.hermit.global_cooldown_seconds
                    )
                    spawn_state.save(update_fields=["next_hermit_spawn_after", "updated_at"])
            ret_sec = max(1, int(attacker_occ.travel_time))
            attacker_occ.status = ResourceNodeOccupation.Status.RETURNING
            attacker_occ.end_reason = ResourceNodeOccupation.EndReason.NODE_UNAVAILABLE
            attacker_occ.return_at = current_time + timedelta(seconds=ret_sec)
            attacker_occ.save(update_fields=["status", "end_reason", "return_at"])
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", attacker_occ.pk, ret_sec),
                robust=True,
            )
            create_message(
                manor=attacker_manor,
                kind=Message.Kind.SYSTEM,
                title=f"出征返程：「{node.name}」已消失",
                body=f"你的部队抵达 {node.tier}级「{node.name}」时该资源点{gone_reason}，部队正全员安全返程。",
            )
            return True

        atk_state = manor_states[int(attacker_occ.manor_id)]
        time_scale_mult = float(get_time_scale().multiplier)

        # 情况 2：无主点 -> 挑战 NPC 驻军，胜出后采集当前剩余矿池
        if node.status == MapResourceNode.Status.OPEN or defender_occ is None:
            report = run_wild_resource_npc_battle(
                attacker_occ=attacker_occ,
                node=node,
                config=resolved_config,
            )
            attacker_occ.battle_report = report
            if report.winner == "attacker":
                if not node.npc_cleared and yield_has_assets(node.first_clear_reward):
                    attacker_occ.protected_bonus = merge_yield_dicts(
                        attacker_occ.protected_bonus,
                        node.first_clear_reward,
                    )
                    node.npc_cleared = True
                robbery_capped = int(atk_state.daily_robbery_count) >= int(resolved_config.rules.daily_robbery_limit)
                dropped_skipped_by_cap = False
                if yield_has_assets(node.dropped_loot):
                    if robbery_capped:
                        dropped_skipped_by_cap = True
                    else:
                        attacker_occ.loot_yield = merge_yield_dicts(attacker_occ.loot_yield, node.dropped_loot)
                        node.dropped_loot = empty_yield_dict()
                        atk_state.daily_robbery_count = int(atk_state.daily_robbery_count) + 1

                deplete_seconds = compute_estimated_deplete_seconds(
                    pool_units_remaining=int(node.pool_units_remaining),
                    pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
                    effective_multiplier_bp=int(attacker_occ.effective_multiplier_bp),
                    daily_occupied_seconds_before=int(atk_state.daily_occupied_seconds),
                    time_scale_multiplier=time_scale_mult,
                    rules=resolved_config.rules,
                )
                attacker_occ.status = ResourceNodeOccupation.Status.OCCUPYING
                attacker_occ.occupied_at = current_time
                attacker_occ.last_settled_at = current_time
                attacker_occ.last_hermit_tick_at = current_time
                attacker_occ.max_hold_until = current_time + timedelta(seconds=deplete_seconds)
                attacker_occ.save(
                    update_fields=[
                        "status",
                        "occupied_at",
                        "last_settled_at",
                        "last_hermit_tick_at",
                        "max_hold_until",
                        "protected_bonus",
                        "loot_yield",
                        "battle_report",
                    ]
                )
                node.status = MapResourceNode.Status.OCCUPIED
                node.current_occupation = attacker_occ
                node.save(
                    update_fields=[
                        "status",
                        "current_occupation",
                        "npc_cleared",
                        "dropped_loot",
                        "initial_pool",
                        "remaining_pool",
                        "pool_units_total",
                        "pool_units_remaining",
                    ]
                )
                atk_state.save(
                    update_fields=[
                        "stat_date",
                        "daily_occupied_seconds",
                        "daily_robbery_count",
                        "hermit_cooldown_until",
                        "updated_at",
                    ]
                )

                transaction.on_commit(
                    partial(_schedule_task, "complete_resource_node_occupation_task", attacker_occ.pk, deplete_seconds),
                    robust=True,
                )
                bonus_note = (
                    f"\n首破驻军赏金（不可被抢）：{_format_yield_text(attacker_occ.protected_bonus)}"
                    if yield_has_assets(attacker_occ.protected_bonus)
                    else ""
                )
                robbery_pct = int(round(resolved_config.rules.robbery_ratio * 100))
                robbery_limit = int(resolved_config.rules.daily_robbery_limit)
                max_hold_real = max(
                    1,
                    int(math.ceil(int(resolved_config.rules.max_hold_seconds) / max(1.0, time_scale_mult))),
                )
                npc_eta_note = (
                    f"预计最长驻守 {_format_duration_cn(deplete_seconds)} 后携 100% 收益自动归队（届时未采空部分将释放回无主状态）。"
                    if deplete_seconds >= max_hold_real
                    else f"预计 {_format_duration_cn(deplete_seconds)} 后采空并携 100% 收益自动归队。"
                )
                if yield_has_assets(attacker_occ.loot_yield):
                    dropped_note = f"\n缴获前任弃点遗留物资：{_format_yield_text(attacker_occ.loot_yield)}"
                elif dropped_skipped_by_cap:
                    dropped_note = (
                        f"\n（今日掠夺/拾取弃点物资次数已达上限 {robbery_limit} 次，未能拾取前任弃点遗留物资）"
                    )
                else:
                    dropped_note = ""
                create_message(
                    manor=attacker_manor,
                    kind=Message.Kind.BATTLE,
                    title=f"占领成功：{node.tier}级「{node.name}」",
                    body=(
                        f"你的部队击败了 {node.tier}级「{node.name}」驻军并开始采集该矿池（当前剩余 {node.remaining_ratio * 100:.1f}%）！"
                        f"当前采集效率：{attacker_occ.effective_multiplier_bp / 100:.1f}%，"
                        f"{npc_eta_note}{bonus_note}{dropped_note}"
                    ),
                    battle_report=report,
                )
            else:
                ret_sec = max(1, int(attacker_occ.travel_time))
                attacker_occ.status = ResourceNodeOccupation.Status.RETURNING
                attacker_occ.end_reason = ResourceNodeOccupation.EndReason.BATTLE_LOST
                attacker_occ.return_at = current_time + timedelta(seconds=ret_sec)
                attacker_occ.save(update_fields=["status", "end_reason", "return_at", "battle_report"])
                transaction.on_commit(
                    partial(_schedule_task, "finalize_resource_node_return_task", attacker_occ.pk, ret_sec),
                    robust=True,
                )
                create_message(
                    manor=attacker_manor,
                    kind=Message.Kind.BATTLE,
                    title=f"占领失败：{node.tier}级「{node.name}」",
                    body=f"你的部队未能击败 {node.tier}级「{node.name}」驻军，正全员零折损返程。",
                    battle_report=report,
                )
            return True

        # 情况 3：点位已被玩家占领 -> 先检查友军免战、攻方新手保护期免战与点位易主保护期免战
        attacker_guild = _get_manor_guild_id(attacker_manor)
        defender_guild = _get_manor_guild_id(defender_manor) if defender_manor else None
        is_friendly_holder = defender_occ.manor_id == attacker_occ.manor_id or (
            attacker_guild is not None and attacker_guild == defender_guild
        )
        is_newbie_blocked = _is_under_newbie_protection(attacker_manor, current_time)
        is_capture_protected = bool(
            node.protection_until
            and (
                node.protection_until > current_time
                or (attacker_occ.arrive_at is not None and node.protection_until > attacker_occ.arrive_at)
            )
        )
        if is_friendly_holder or is_newbie_blocked or is_capture_protected:
            ret_sec = max(1, int(attacker_occ.travel_time))
            attacker_occ.status = ResourceNodeOccupation.Status.RETURNING
            attacker_occ.end_reason = (
                ResourceNodeOccupation.EndReason.FRIENDLY_TAKEOVER
                if is_friendly_holder
                else ResourceNodeOccupation.EndReason.NODE_UNAVAILABLE
            )
            attacker_occ.return_at = current_time + timedelta(seconds=ret_sec)
            attacker_occ.save(update_fields=["status", "end_reason", "return_at"])
            # 同步落盘防守方本段扣减后的矿池进度，避免丢失结算结果。
            defender_occ.save(
                update_fields=[
                    "accrued_yield",
                    "yield_remainder",
                    "protected_bonus",
                    "hermit_outcome",
                    "last_settled_at",
                    "last_hermit_tick_at",
                ]
            )
            node.save(
                update_fields=[
                    "initial_pool",
                    "remaining_pool",
                    "pool_units_total",
                    "pool_units_remaining",
                    "hermit_resolved",
                    "hermit_ticks_used",
                ]
            )
            manor_states[int(defender_occ.manor_id)].save(
                update_fields=[
                    "stat_date",
                    "daily_occupied_seconds",
                    "daily_robbery_count",
                    "hermit_cooldown_until",
                    "updated_at",
                ]
            )
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", attacker_occ.pk, ret_sec),
                robust=True,
            )
            if is_friendly_holder:
                mail_title = f"免战返程：「{node.name}」已由友军占领"
                mail_body = f"你的部队抵达 {node.tier}级「{node.name}」时该点已由己方或同帮会成员占领，已自动免战返程。"
            elif is_newbie_blocked:
                mail_title = f"免战返程：「{node.name}」已由他人占领"
                mail_body = (
                    f"你的部队抵达 {node.tier}级「{node.name}」时该资源点已被其他庄主抢先占领，"
                    f"因当前处于新手保护期无法发起抢夺，部队已自动安全返程。"
                )
            else:
                mail_title = f"免战返程：「{node.name}」处于易主保护期"
                mail_body = (
                    f"你的部队抵达 {node.tier}级「{node.name}」时该资源点正处于易主保护期内，"
                    f"部队未发生交战，已自动安全返程。"
                )
            create_message(
                manor=attacker_manor,
                kind=Message.Kind.SYSTEM,
                title=mail_title,
                body=mail_body,
            )
            return True

        # 爆发满状态、零兵损、零扣血野战 PvP
        report = run_wild_resource_pvp_battle(
            attacker_occ=attacker_occ,
            defender_occ=defender_occ,
            node=node,
        )
        attacker_occ.battle_report = report
        defender_occ.battle_report = report
        def_state = manor_states[int(defender_occ.manor_id)]

        if report.winner == "attacker":
            robbable = merge_yield_dicts(defender_occ.accrued_yield, defender_occ.loot_yield)
            robbery_capped = int(atk_state.daily_robbery_count) >= int(resolved_config.rules.daily_robbery_limit)
            if robbery_capped or not yield_has_assets(robbable):
                loot_stolen = empty_yield_dict()
                defender_kept = robbable
            else:
                loot_stolen, defender_kept = split_robbery_yield(
                    robbable,
                    robbery_ratio=resolved_config.rules.robbery_ratio,
                )
            dropped_taken = empty_yield_dict()
            if not robbery_capped and yield_has_assets(node.dropped_loot):
                dropped_taken = normalize_yield_dict(node.dropped_loot)
                node.dropped_loot = empty_yield_dict()
            if not robbery_capped and (yield_has_assets(loot_stolen) or yield_has_assets(dropped_taken)):
                atk_state.daily_robbery_count = int(atk_state.daily_robbery_count) + 1

            # 原占领者带回 30%（+ 不可抢首破赏金与奇遇赠礼）返程
            def_ret_sec = max(1, int(defender_occ.travel_time))
            defender_occ.status = ResourceNodeOccupation.Status.RETURNING
            defender_occ.end_reason = ResourceNodeOccupation.EndReason.DEFEATED
            defender_occ.accrued_yield = defender_kept
            defender_occ.loot_yield = empty_yield_dict()
            defender_occ.lost_to_robbery = loot_stolen
            defender_occ.return_at = current_time + timedelta(seconds=def_ret_sec)
            defender_occ.save(
                update_fields=[
                    "status",
                    "end_reason",
                    "accrued_yield",
                    "loot_yield",
                    "lost_to_robbery",
                    "protected_bonus",
                    "hermit_outcome",
                    "yield_remainder",
                    "last_settled_at",
                    "last_hermit_tick_at",
                    "return_at",
                    "battle_report",
                ]
            )

            # 抢夺者接管点位、拿走旧占领者 70% 已采收益，并接着采集剩余矿池直到采空！
            deplete_seconds = compute_estimated_deplete_seconds(
                pool_units_remaining=int(node.pool_units_remaining),
                pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
                effective_multiplier_bp=int(attacker_occ.effective_multiplier_bp),
                daily_occupied_seconds_before=int(atk_state.daily_occupied_seconds),
                time_scale_multiplier=time_scale_mult,
                rules=resolved_config.rules,
            )
            attacker_occ.loot_yield = merge_yield_dicts(loot_stolen, dropped_taken)
            attacker_occ.status = ResourceNodeOccupation.Status.OCCUPYING
            attacker_occ.occupied_at = current_time
            attacker_occ.last_settled_at = current_time
            attacker_occ.last_hermit_tick_at = current_time
            attacker_occ.max_hold_until = current_time + timedelta(seconds=deplete_seconds)
            recall_lock_sec = int(resolved_config.rules.capture_recall_lock_seconds)
            attacker_occ.recall_locked_until = (
                current_time + timedelta(seconds=recall_lock_sec) if recall_lock_sec > 0 else None
            )
            attacker_occ.save(
                update_fields=[
                    "status",
                    "occupied_at",
                    "last_settled_at",
                    "last_hermit_tick_at",
                    "max_hold_until",
                    "recall_locked_until",
                    "loot_yield",
                    "battle_report",
                ]
            )

            prot_sec = int(resolved_config.rules.capture_protection_seconds)
            node.status = MapResourceNode.Status.OCCUPIED
            node.current_occupation = attacker_occ
            node.protection_until = current_time + timedelta(seconds=prot_sec) if prot_sec > 0 else None
            node.save(
                update_fields=[
                    "status",
                    "current_occupation",
                    "protection_until",
                    "dropped_loot",
                    "initial_pool",
                    "remaining_pool",
                    "pool_units_total",
                    "pool_units_remaining",
                    "hermit_resolved",
                    "hermit_ticks_used",
                ]
            )

            atk_state.save(
                update_fields=[
                    "stat_date",
                    "daily_occupied_seconds",
                    "daily_robbery_count",
                    "hermit_cooldown_until",
                    "updated_at",
                ]
            )
            def_state.save(
                update_fields=[
                    "stat_date",
                    "daily_occupied_seconds",
                    "daily_robbery_count",
                    "hermit_cooldown_until",
                    "updated_at",
                ]
            )

            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", defender_occ.pk, def_ret_sec),
                robust=True,
            )
            transaction.on_commit(
                partial(_schedule_task, "complete_resource_node_occupation_task", attacker_occ.pk, deplete_seconds),
                robust=True,
            )
            if defender_manor is not None:
                aborted_reinf = _retreat_own_inflight_reinforcements_locked(
                    node=node,
                    holder_manor=defender_manor,
                    now=current_time,
                    reason_text="资源点已被敌军夺取",
                    exclude_occ_id=int(attacker_occ.pk),
                )
                for reinf_id, reinf_cd in aborted_reinf:
                    transaction.on_commit(
                        partial(_schedule_task, "finalize_resource_node_return_task", reinf_id, reinf_cd),
                        robust=True,
                    )

            loot_text = _format_yield_text(attacker_occ.loot_yield)
            robbery_pct = int(round(resolved_config.rules.robbery_ratio * 100))
            robbery_limit = int(resolved_config.rules.daily_robbery_limit)
            max_hold_real = max(
                1,
                int(math.ceil(int(resolved_config.rules.max_hold_seconds) / max(1.0, time_scale_mult))),
            )
            pvp_eta_note = (
                f"预计最长驻守 {_format_duration_cn(deplete_seconds)} 后携全额收益自动归队（届时未采空部分将释放回无主状态）。"
                if deplete_seconds >= max_hold_real
                else f"预计 {_format_duration_cn(deplete_seconds)} 后采空并自动归队。"
            )
            cap_note = (
                f"（今日掠夺/拾取弃点物资次数已达上限 {robbery_limit} 次，本次仅夺取据点）" if robbery_capped else ""
            )
            create_message(
                manor=attacker_manor,
                kind=Message.Kind.BATTLE,
                title=f"抢夺成功：{node.tier}级「{node.name}」",
                body=(
                    f"你的部队击败了 {defender_manor.display_name if defender_manor else '敌方'}，"
                    f"成功夺取 {node.tier}级「{node.name}」（矿池剩余 {node.remaining_ratio * 100:.1f}%）！\n"
                    f"暂存战利品（随部队归队入账）：{loot_text}{cap_note}\n"
                    f"当前采集效率：{attacker_occ.effective_multiplier_bp / 100:.1f}%，{pvp_eta_note}"
                ),
                battle_report=report,
            )
            if defender_manor is not None:
                kept_total = merge_yield_dicts(defender_kept, defender_occ.protected_bonus)
                if yield_has_assets(loot_stolen):
                    stolen_line = f"被抢夺收益（{robbery_pct}%）：{_format_yield_text(loot_stolen)}"
                elif robbery_capped:
                    stolen_line = "被抢夺收益：无（对方今日掠夺次数已满，收益全额保留）"
                else:
                    stolen_line = "被抢夺收益：无"
                create_message(
                    manor=defender_manor,
                    kind=Message.Kind.BATTLE,
                    title=f"资源点失守：{node.tier}级「{node.name}」",
                    body=(
                        f"你在 {node.tier}级「{node.name}」的驻守部队被 {attacker_manor.display_name} 击败，门客与护院均零折损返程中。\n"
                        f"{stolen_line}\n"
                        f"保底带回收益：{_format_yield_text(kept_total)}"
                    ),
                    battle_report=report,
                )
        else:
            # 防守方胜：防守方满状态继续采集剩余矿池，进攻方零折损返程
            atk_ret_sec = max(1, int(attacker_occ.travel_time))
            attacker_occ.status = ResourceNodeOccupation.Status.RETURNING
            attacker_occ.end_reason = ResourceNodeOccupation.EndReason.BATTLE_LOST
            attacker_occ.return_at = current_time + timedelta(seconds=atk_ret_sec)
            attacker_occ.save(update_fields=["status", "end_reason", "return_at", "battle_report"])
            defender_occ.save(
                update_fields=[
                    "accrued_yield",
                    "yield_remainder",
                    "protected_bonus",
                    "hermit_outcome",
                    "last_settled_at",
                    "last_hermit_tick_at",
                    "battle_report",
                ]
            )
            node.save(
                update_fields=[
                    "initial_pool",
                    "remaining_pool",
                    "pool_units_total",
                    "pool_units_remaining",
                    "hermit_resolved",
                    "hermit_ticks_used",
                ]
            )
            def_state.save(
                update_fields=[
                    "stat_date",
                    "daily_occupied_seconds",
                    "daily_robbery_count",
                    "hermit_cooldown_until",
                    "updated_at",
                ]
            )

            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", attacker_occ.pk, atk_ret_sec),
                robust=True,
            )
            create_message(
                manor=attacker_manor,
                kind=Message.Kind.BATTLE,
                title=f"抢夺失利：{node.tier}级「{node.name}」",
                body=(
                    f"你的部队未能击破 {defender_manor.display_name if defender_manor else '守军'} 在 "
                    f"{node.tier}级「{node.name}」的防线，正全员零折损返程。"
                ),
                battle_report=report,
            )
            if defender_manor is not None:
                create_message(
                    manor=defender_manor,
                    kind=Message.Kind.BATTLE,
                    title=f"守点捷报：{node.tier}级「{node.name}」",
                    body=(
                        f"你在 {node.tier}级「{node.name}」的驻守部队成功击退了 {attacker_manor.display_name} 的抢夺，"
                        f"全员满状态继续采集！"
                    ),
                    battle_report=report,
                )
        return True


def complete_resource_node_occupation(
    occupation_id: int,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
    check_live_depletion: bool = False,
) -> bool:
    """采空（或达 12 小时兜底上限）收口：采空则资源点消失并触发采空隐士判定，部队 100% 满载自动回归。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()

    meta = (
        ResourceNodeOccupation.objects.filter(pk=occupation_id)
        .values("id", "node_id", "manor_id", "status", "max_hold_until", "node__has_hermit")
        .first()
    )
    if meta is None or meta["status"] != ResourceNodeOccupation.Status.OCCUPYING:
        return False
    if meta["max_hold_until"] is not None and meta["max_hold_until"] > current_time:
        if not check_live_depletion:
            return False
        # 跨夜点位每分钟扫描前先在锁外只读预筛，未达采空则直接返回，避免无意义的多表行锁争用。
        ro_occ = (
            ResourceNodeOccupation.objects.select_related("node", "manor")
            .filter(pk=occupation_id, status=ResourceNodeOccupation.Status.OCCUPYING)
            .first()
        )
        if ro_occ is None:
            return False
        ro_state = _make_readonly_manor_state_snapshot(ro_occ.manor, now=current_time)
        if (
            _estimate_live_deplete_time(ro_occ, ro_occ.node, ro_state, up_to=current_time, config=resolved_config)
            is None
        ):
            return False

    with transaction.atomic():
        spawn_state = None
        if meta["node__has_hermit"]:
            spawn_state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(singleton_key="default")

        node = MapResourceNode.objects.select_for_update().filter(pk=meta["node_id"]).first()
        if node is None:
            return False
        locked_manor = Manor.objects.select_for_update().get(pk=meta["manor_id"])
        manor_state = _get_or_create_locked_manor_state(locked_manor, now=current_time)
        occ = ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets()).filter(pk=occupation_id).first()
        if occ is None or occ.status != ResourceNodeOccupation.Status.OCCUPYING:
            return False
        is_due_by_time = occ.max_hold_until is None or occ.max_hold_until <= current_time
        if not is_due_by_time:
            if not check_live_depletion:
                return False
            # 跨零点重置日上限后采速回升可能提前采空：纯内存预演并精确截断至采空时刻，未空则不提前收口。
            exact_deplete_at = _estimate_live_deplete_time(
                occ, node, manor_state, up_to=current_time, config=resolved_config
            )
            if exact_deplete_at is None:
                return False
            settle_time = exact_deplete_at
        else:
            base_settle = occ.max_hold_until or current_time
            exact_deplete_at = _estimate_live_deplete_time(
                occ, node, manor_state, up_to=base_settle, config=resolved_config
            )
            settle_time = min(base_settle, exact_deplete_at) if exact_deplete_at is not None else base_settle

        countdown, _is_depleted = _finish_occupation_due_locked(
            occ=occ,
            node=node,
            manor=locked_manor,
            manor_state=manor_state,
            spawn_state=spawn_state,
            settle_time=settle_time,
            now=current_time,
            config=resolved_config,
            rng=rng,
        )

        transaction.on_commit(
            partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, countdown),
            robust=True,
        )
    return True


def process_hermit_node_ticks(
    *,
    manor: Manor | None = None,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> int:
    """扫描当前活跃且尚未结算隐士的资源点（全服最多 1 处），推进每 10 分钟周期隐士判定。"""
    resolved_config = config or get_resource_node_config()

    qs = ResourceNodeOccupation.objects.filter(
        status=ResourceNodeOccupation.Status.OCCUPYING,
        node__status=MapResourceNode.Status.OCCUPIED,
        node__has_hermit=True,
        node__hermit_resolved=False,
    )
    if manor is not None:
        qs = qs.filter(manor=manor)

    occ_ids = list(qs.order_by("id").values_list("id", flat=True)[:10])
    processed = 0
    for occ_id in occ_ids:
        item_now = now or timezone.now()
        try:
            meta = (
                ResourceNodeOccupation.objects.filter(pk=occ_id).values("id", "node_id", "manor_id", "status").first()
            )
            if meta is None or meta["status"] != ResourceNodeOccupation.Status.OCCUPYING:
                continue
            with transaction.atomic():
                spawn_state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(
                    singleton_key="default"
                )
                node = MapResourceNode.objects.select_for_update().filter(pk=meta["node_id"]).first()
                if node is None or not node.has_hermit or node.hermit_resolved:
                    continue
                locked_manor = Manor.objects.select_for_update().get(pk=meta["manor_id"])
                manor_state = _get_or_create_locked_manor_state(locked_manor, now=item_now)
                occ = ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets()).filter(pk=occ_id).first()
                if occ is None or occ.status != ResourceNodeOccupation.Status.OCCUPYING:
                    continue
                # 先按完整时间线测算精确采空时刻，再决定是否截断跨零点结清与周期判定，避免前日已采空却多滚周期。
                tick_cutoff = min(item_now, occ.max_hold_until) if occ.max_hold_until else item_now
                live_deplete_at = _estimate_live_deplete_time(
                    occ, node, manor_state, up_to=tick_cutoff, config=resolved_config
                )
                if live_deplete_at is not None:
                    tick_cutoff = min(tick_cutoff, live_deplete_at)

                # 若跨自然日，先按前日配额把 [anchor, min(今日 00:00, tick_cutoff)) 落盘结清，避免保存次日清零状态时丢失前日上限约束。
                anchor = occ.last_settled_at or occ.occupied_at
                rolled_over_settled = False
                if anchor is not None and timezone.localdate(anchor) < timezone.localdate(item_now):
                    today_start = timezone.localtime(item_now).replace(hour=0, minute=0, second=0, microsecond=0)
                    settle_cutoff = min(today_start, tick_cutoff)
                    if settle_cutoff > anchor:
                        rolled_over_depleted = _settle_occupation_locked(
                            occ, node, manor_state, up_to=settle_cutoff, config=resolved_config
                        )
                        rolled_over_settled = True
                        if rolled_over_depleted:
                            # 昨夜已采空：立即按采空终态收口并调度返程，避免落库 pool_units_remaining=0 却保持 OCCUPYING/OCCUPIED。
                            countdown, _is_depleted = _finish_occupation_due_locked(
                                occ=occ,
                                node=node,
                                manor=locked_manor,
                                manor_state=manor_state,
                                spawn_state=spawn_state,
                                settle_time=settle_cutoff,
                                now=item_now,
                                config=resolved_config,
                                rng=rng,
                            )
                            transaction.on_commit(
                                partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, countdown),
                                robust=True,
                            )
                            processed += 1
                            continue

                changed = _advance_hermit_ticks_locked(
                    occ=occ,
                    node=node,
                    manor=locked_manor,
                    manor_state=manor_state,
                    spawn_state=spawn_state,
                    up_to=tick_cutoff,
                    config=resolved_config,
                    rng=rng,
                )
                if not changed and not rolled_over_settled:
                    continue
                node_fields = ["hermit_resolved", "hermit_ticks_used"]
                occ_fields = ["last_hermit_tick_at", "hermit_outcome", "protected_bonus"]
                if rolled_over_settled:
                    node_fields.extend(["initial_pool", "remaining_pool", "pool_units_total", "pool_units_remaining"])
                    occ_fields.extend(["accrued_yield", "yield_remainder", "last_settled_at"])
                node.save(update_fields=node_fields)
                occ.save(update_fields=occ_fields)
                manor_state.save(
                    update_fields=[
                        "stat_date",
                        "daily_occupied_seconds",
                        "daily_robbery_count",
                        "hermit_cooldown_until",
                        "updated_at",
                    ]
                )
                processed += 1
        except Exception:
            logger.exception(
                "process_hermit_node_ticks failed for occ_id=%s",
                occ_id,
                extra={"component": "resource_nodes", "occ_id": occ_id},
            )
    return processed


def finalize_resource_node_return(
    occupation_id: int,
    *,
    now: datetime | None = None,
) -> bool:
    """返程归队终态收口：100%返还护院、释放门客、普通收益自动入账并发送结算通知邮件。"""
    current_time = now or timezone.now()

    meta = (
        ResourceNodeOccupation.objects.filter(pk=occupation_id).values("id", "manor_id", "status", "return_at").first()
    )
    if meta is None or meta["status"] not in {
        ResourceNodeOccupation.Status.RETURNING,
        ResourceNodeOccupation.Status.RETREATED,
    }:
        return False
    if meta["return_at"] is not None and meta["return_at"] > current_time:
        return False

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=meta["manor_id"])
        occ = (
            ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
            .select_related("node")
            .filter(pk=occupation_id)
            .first()
        )
        if occ is None or occ.status not in {
            ResourceNodeOccupation.Status.RETURNING,
            ResourceNodeOccupation.Status.RETREATED,
        }:
            return False
        if occ.return_at is not None and occ.return_at > current_time:
            return False

        guests = list(occ.guests.select_for_update(of=self_lock_targets()).select_related("template").order_by("pk"))
        deployed_guests = [g for g in guests if g.status == GuestStatus.DEPLOYED]
        if deployed_guests:
            from battle.deployment import collect_active_deployment_guest_ids

            still_occupied_ids = collect_active_deployment_guest_ids(
                [int(g.pk) for g in deployed_guests],
                exclude_resource_node_occ_id=int(occ.pk),
            )
            releasable_guests = [g for g in deployed_guests if int(g.pk) not in still_occupied_ids]
            if releasable_guests:
                persist_guest_status_transitions(
                    releasable_guests,
                    GuestStatus.IDLE,
                    now=current_time,
                    source="resource_node_return",
                )

        if not occ.troops_released and occ.initial_troops:
            # 严格遵守护院归还契约：先结清离队期间生产再按 8,000 上限回填庄园、溢出回存钱庄。
            _return_troops_to_storage(locked_manor, dict(occ.initial_troops))
        occ.troops_released = True

        total_yield = merge_yield_dicts(occ.accrued_yield, occ.loot_yield, occ.protected_bonus)
        granted_resources: dict[str, int] = {}
        overflow_resources: dict[str, int] = {}
        granted_items: dict[str, int] = {}
        overflow_items: dict[str, int] = {}

        if total_yield["resources"]:
            granted_resources, overflow_resources = grant_resources_locked(
                locked_manor,
                total_yield["resources"],
                reason=ResourceEvent.Reason.TASK_REWARD,
                note=f"野外资源点收益：{occ.node.tier}级{occ.node.name}",
            )

        if total_yield["items"]:
            templates_map = {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=total_yield["items"].keys())}
            for item_key, qty in total_yield["items"].items():
                tpl = templates_map.get(item_key)
                if tpl is None or qty <= 0:
                    continue
                try:
                    with transaction.atomic():
                        add_item_to_inventory_locked(
                            locked_manor,
                            item_key,
                            int(qty),
                            template=tpl,
                        )
                    granted_items[item_key] = int(qty)
                except GameError:
                    overflow_items[item_key] = int(qty)

        occ.status = ResourceNodeOccupation.Status.COMPLETED
        occ.completed_at = current_time
        occ.save(update_fields=["status", "completed_at", "troops_released"])

        overflow_payload = normalize_yield_dict({"resources": overflow_resources, "items": overflow_items})
        hermit_outcome = occ.hermit_outcome or {}
        has_any_yield = yield_has_assets(total_yield)
        has_any_loss = yield_has_assets(occ.lost_to_robbery)
        has_any_overflow = yield_has_assets(overflow_payload)
        has_hermit_outcome = bool(hermit_outcome.get("triggered"))
        is_empty_return = not (has_any_yield or has_any_loss or has_any_overflow or has_hermit_outcome)
        if occ.end_reason == ResourceNodeOccupation.EndReason.BATTLE_LOST and is_empty_return:
            # 占领/抢夺失败抵达时已发送战报消息，无收益无损失的空返不再补发结算邮件。
            return True

        node = occ.node
        reason_label = occ.get_end_reason_display() or "返程归队"
        yield_text = _format_yield_text({"resources": granted_resources, "items": granted_items})
        squad_noun = "增援部队" if occ.is_reinforcement else "部队"
        rules_cfg = get_resource_node_config().rules
        early_loss_pct = int(round(max(0.0, 1.0 - float(rules_cfg.early_recall_keep_ratio)) * 100))
        robbery_pct = int(round(float(rules_cfg.robbery_ratio) * 100))
        lines = [
            f"你的{squad_noun}已从 {node.tier}级「{node.name}」安全归队（{reason_label}），全员门客与护院完好无损。",
        ]
        if yield_has_assets({"resources": granted_resources, "items": granted_items}):
            lines.append(f"本次已自动入库收益：{yield_text}")
        if has_any_loss:
            if occ.end_reason == ResourceNodeOccupation.EndReason.MANUAL_RECALL:
                lines.append(f"本次提前召回损耗（{early_loss_pct}%）：{_format_yield_text(occ.lost_to_robbery)}")
            else:
                lines.append(f"本次被抢夺/遗落收益（{robbery_pct}%）：{_format_yield_text(occ.lost_to_robbery)}")
        if has_any_overflow:
            lines.append(f"仓库空间不足，以下溢出物资已附于本消息附件中：{_format_yield_text(overflow_payload)}")
        if has_hermit_outcome:
            if hermit_outcome.get("kind") == "hermit":
                lines.append(
                    f"山野奇遇：你结缘了隐士「{hermit_outcome.get('guest_name', '隐士')}」，请前往消息中心查收专属隐士领取消息！"
                )
            elif hermit_outcome.get("kind") == "fallback_gift":
                gift_reason = (
                    "你当前处于个人隐士结缘冷却期内"
                    if hermit_outcome.get("reason") == "personal_cooldown"
                    else "你已集齐全部隐士"
                )
                gift_text = _format_yield_text(hermit_outcome.get("gift"))
                lines.append(f"山野奇遇：因{gift_reason}，高士赠礼（{gift_text}）已随本次收益带回庄园！")

        mail_attachments: dict[str, Any] = {}
        if overflow_payload["resources"]:
            mail_attachments["resources"] = overflow_payload["resources"]
        if overflow_payload["items"]:
            mail_attachments["items"] = overflow_payload["items"]
        mail_kind = Message.Kind.REWARD if has_any_yield else Message.Kind.SYSTEM
        if occ.is_reinforcement and not has_any_yield:
            mail_title = f"增援部队归队：{node.tier}级「{node.name}」"
        elif is_empty_return:
            mail_title = f"出征部队归队：{node.tier}级「{node.name}」"
        else:
            mail_title = f"资源点收益结算：{node.tier}级「{node.name}」"
        # 收益结算邮件绝不绑定 battle_report，避免 view_message 跳转战报页导致结算明细与溢出附件无法查看/领取。
        create_message(
            manor=locked_manor,
            kind=mail_kind,
            title=mail_title,
            body="\n".join(lines),
            battle_report=None,
            attachments=mail_attachments or None,
        )
    return True


def refresh_resource_node_activities(
    manor: Manor | None = None,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> int:
    """显式补偿推进：先收口已采空或跨零点提前采空的占领，再推进隐士周期判定、行军抵达与返程归队。"""
    current_time = now or timezone.now()
    processed = 0

    # 1) 收口已采空或达最长驻守上限的占领（含跨零点恢复全速后提前采空的占领记录，避免采空后再白滚周期隐士判定）
    due_hold_qs = ResourceNodeOccupation.objects.filter(
        status=ResourceNodeOccupation.Status.OCCUPYING,
        max_hold_until__lte=current_time,
    )
    if manor is not None:
        due_hold_qs = due_hold_qs.filter(manor=manor)
    for occ_id in due_hold_qs.order_by("max_hold_until", "id").values_list("id", flat=True)[:limit]:
        try:
            if complete_resource_node_occupation(int(occ_id), now=now or timezone.now()):
                processed += 1
        except Exception:
            logger.exception(
                "refresh_resource_node_activities: complete due hold failed occ_id=%s",
                occ_id,
                extra={"component": "resource_nodes", "stage": "due_hold", "occ_id": int(occ_id)},
            )

    today_start = timezone.localtime(current_time).replace(hour=0, minute=0, second=0, microsecond=0)
    overnight_qs = ResourceNodeOccupation.objects.filter(
        status=ResourceNodeOccupation.Status.OCCUPYING,
        max_hold_until__gt=current_time,
        occupied_at__lt=today_start,
    )
    if manor is not None:
        overnight_qs = overnight_qs.filter(manor=manor)
    for occ_id in overnight_qs.order_by("occupied_at", "id").values_list("id", flat=True)[:limit]:
        try:
            if complete_resource_node_occupation(int(occ_id), now=now or timezone.now(), check_live_depletion=True):
                processed += 1
        except Exception:
            logger.exception(
                "refresh_resource_node_activities: overnight check failed occ_id=%s",
                occ_id,
                extra={"component": "resource_nodes", "stage": "overnight", "occ_id": int(occ_id)},
            )

    # 2) 推进仍处于占领中且带隐士标记点位的 10 分钟周期判定（全服最多 1 处活跃隐士点）
    try:
        processed += process_hermit_node_ticks(manor=manor, now=now)
    except Exception:
        logger.exception(
            "refresh_resource_node_activities: hermit tick scan failed",
            extra={"component": "resource_nodes", "stage": "hermit_ticks"},
        )

    # 3) 推进已抵达的行军（若指定 manor，同时推进指向其当前占领点位的到期敌军来袭，避免防守方倒计时归零卡死）
    if manor is None:
        due_march_ids = list(
            ResourceNodeOccupation.objects.filter(
                status=ResourceNodeOccupation.Status.MARCHING,
                arrive_at__lte=current_time,
            )
            .order_by("arrive_at", "id")
            .values_list("id", flat=True)[:limit]
        )
    else:
        held_node_ids = list(
            ResourceNodeOccupation.objects.filter(
                manor=manor,
                status=ResourceNodeOccupation.Status.OCCUPYING,
            ).values_list("node_id", flat=True)
        )
        march_filter = Q(manor=manor)
        if held_node_ids:
            march_filter |= Q(node_id__in=held_node_ids, is_reinforcement=False)
        due_march_ids = list(
            ResourceNodeOccupation.objects.filter(
                march_filter,
                status=ResourceNodeOccupation.Status.MARCHING,
                arrive_at__lte=current_time,
            )
            .order_by("arrive_at", "id")
            .values_list("id", flat=True)[:limit]
        )
    for occ_id in due_march_ids:
        try:
            if process_resource_node_arrival(int(occ_id), now=now or timezone.now()):
                processed += 1
        except Exception:
            logger.exception(
                "refresh_resource_node_activities: arrival failed occ_id=%s",
                occ_id,
                extra={"component": "resource_nodes", "stage": "arrival", "occ_id": int(occ_id)},
            )

    # 4) 收口已归队的返程
    due_return_qs = ResourceNodeOccupation.objects.filter(
        status__in=(ResourceNodeOccupation.Status.RETURNING, ResourceNodeOccupation.Status.RETREATED),
        return_at__lte=current_time,
    )
    if manor is not None:
        due_return_qs = due_return_qs.filter(manor=manor)
    for occ_id in due_return_qs.order_by("return_at", "id").values_list("id", flat=True)[:limit]:
        try:
            if finalize_resource_node_return(int(occ_id), now=now or timezone.now()):
                processed += 1
        except Exception:
            logger.exception(
                "refresh_resource_node_activities: finalize return failed occ_id=%s",
                occ_id,
                extra={"component": "resource_nodes", "stage": "return", "occ_id": int(occ_id)},
            )

    return processed


def recalculate_resource_node_occupation(
    occupation_id: int,
    *,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
    rng: random.Random | None = None,
) -> bool:
    """驻守编制变动后（如唯一门客离队），先按旧倍率结清已采时段，再按新编制重算采集倍率与预计采空时刻。"""
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()

    meta = (
        ResourceNodeOccupation.objects.filter(pk=occupation_id)
        .values("id", "node_id", "manor_id", "status", "node__has_hermit")
        .first()
    )
    if meta is None or meta["status"] != ResourceNodeOccupation.Status.OCCUPYING:
        return False

    with transaction.atomic():
        # 严格锁序：ResourceNodeSpawnState? -> MapResourceNode -> Manor -> ManorResourceNodeState -> ResourceNodeOccupation
        spawn_state = None
        if meta["node__has_hermit"]:
            spawn_state, _ = ResourceNodeSpawnState.objects.select_for_update().get_or_create(singleton_key="default")

        node = MapResourceNode.objects.select_for_update().filter(pk=meta["node_id"]).first()
        if node is None:
            return False
        locked_manor = Manor.objects.select_for_update().get(pk=meta["manor_id"])
        manor_state = _get_or_create_locked_manor_state(locked_manor, now=current_time)
        occ = ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets()).filter(pk=occupation_id).first()
        if occ is None or occ.status != ResourceNodeOccupation.Status.OCCUPYING:
            return False

        hard_cap_at = (
            occ.occupied_at + timedelta(seconds=compute_resource_node_hold_seconds(resolved_config.rules))
            if occ.occupied_at is not None
            else None
        )
        base_settle = min(current_time, hard_cap_at) if hard_cap_at is not None else current_time
        live_deplete_at = _estimate_live_deplete_time(occ, node, manor_state, up_to=base_settle, config=resolved_config)
        effective_settle_time = min(base_settle, live_deplete_at) if live_deplete_at is not None else base_settle

        _advance_hermit_ticks_locked(
            occ=occ,
            node=node,
            manor=locked_manor,
            manor_state=manor_state,
            spawn_state=spawn_state,
            up_to=effective_settle_time,
            config=resolved_config,
            rng=rng,
        )
        is_depleted = _settle_occupation_locked(
            occ, node, manor_state, up_to=effective_settle_time, config=resolved_config
        )
        if is_depleted or not (occ.guest_snapshots or []):
            countdown, _ = _finish_occupation_due_locked(
                occ=occ,
                node=node,
                manor=locked_manor,
                manor_state=manor_state,
                spawn_state=spawn_state,
                settle_time=effective_settle_time,
                now=current_time,
                config=resolved_config,
                rng=rng,
            )
            transaction.on_commit(
                partial(_schedule_task, "finalize_resource_node_return_task", occ.pk, countdown),
                robust=True,
            )
            return True

        new_multiplier_bp = calculate_gathering_multiplier_bp(
            guest_count=len(occ.guest_snapshots or []),
            troop_count=sum(int(v or 0) for v in (occ.initial_troops or {}).values()),
            config=resolved_config.gathering_multiplier,
        )
        time_scale_mult = float(get_time_scale().multiplier)
        deplete_seconds = compute_estimated_deplete_seconds(
            pool_units_remaining=int(node.pool_units_remaining),
            pool_units_total=int(node.pool_units_total or POOL_PROGRESS_SCALE),
            effective_multiplier_bp=new_multiplier_bp,
            daily_occupied_seconds_before=int(manor_state.daily_occupied_seconds),
            time_scale_multiplier=time_scale_mult,
            rules=resolved_config.rules,
        )
        resolved_hard_cap = (
            hard_cap_at if hard_cap_at is not None else current_time + timedelta(seconds=deplete_seconds)
        )
        new_max_hold_until = min(current_time + timedelta(seconds=deplete_seconds), resolved_hard_cap)
        if new_max_hold_until <= current_time:
            new_max_hold_until = current_time + timedelta(seconds=1)
        new_countdown = max(1, int((new_max_hold_until - current_time).total_seconds()))

        occ.effective_multiplier_bp = new_multiplier_bp
        occ.max_hold_until = new_max_hold_until
        occ.save(
            update_fields=[
                "effective_multiplier_bp",
                "max_hold_until",
                "accrued_yield",
                "yield_remainder",
                "protected_bonus",
                "hermit_outcome",
                "last_settled_at",
                "last_hermit_tick_at",
            ]
        )
        node.save(
            update_fields=[
                "initial_pool",
                "remaining_pool",
                "pool_units_total",
                "pool_units_remaining",
                "hermit_resolved",
                "hermit_ticks_used",
            ]
        )
        manor_state.save(
            update_fields=[
                "stat_date",
                "daily_occupied_seconds",
                "daily_robbery_count",
                "hermit_cooldown_until",
                "updated_at",
            ]
        )
        transaction.on_commit(
            partial(_schedule_task, "complete_resource_node_occupation_task", occ.pk, new_countdown),
            robust=True,
        )
    return True


def reconcile_resource_node_occupations_after_guest_removal_locked(
    manor: Manor,
    *,
    removed_guest_id: int,
    now: datetime | None = None,
    config: ResourceNodeConfig | None = None,
) -> dict[str, Any]:
    """当唯一门客（如吕布）在踢馆战败/叛逃被释放时，同步调和该庄园的活跃野外资源点队伍。

    调用方须处于 ``transaction.atomic()`` 并已持有 ``manor`` 行锁；本函数严格仅锁定
    ``ResourceNodeOccupation``（遵守 Manor -> ResourceNodeOccupation 锁序，绝不反向锁 MapResourceNode）。
    """
    current_time = now or timezone.now()
    resolved_config = config or get_resource_node_config()
    removed_id_str = str(removed_guest_id)
    returned_troop_count = 0
    recalled_count = 0

    active_occs = list(
        ResourceNodeOccupation.objects.select_for_update(of=self_lock_targets())
        .filter(
            manor_id=manor.pk,
            status__in=(
                ResourceNodeOccupation.Status.MARCHING,
                ResourceNodeOccupation.Status.OCCUPYING,
            ),
        )
        .order_by("pk")
    )
    if not active_occs:
        return {"changed": False, "recalled_count": 0, "returned_troop_count": 0}

    from battle.deployment import collect_active_deployment_guest_ids
    from guests.guest_combat_stats import resolve_guest_combat_stats

    changed_any = False
    for occ in active_occs:
        snapshots = occ.guest_snapshots
        if not isinstance(snapshots, list):
            continue
        remaining = [
            snap
            for snap in snapshots
            if not (isinstance(snap, Mapping) and str(snap.get("guest_id")) == removed_id_str)
        ]
        if len(remaining) == len(snapshots):
            continue

        changed_any = True
        loadout = {str(k): int(v) for k, v in (occ.initial_troops or {}).items() if int(v or 0) > 0}
        if not remaining:
            if loadout and not occ.troops_released:
                _return_troops_to_storage(manor, loadout)
                returned_troop_count += sum(loadout.values())
            occ.guest_snapshots = []
            occ.initial_troops = {}
            occ.troops_released = True
            if occ.status == ResourceNodeOccupation.Status.MARCHING:
                stray_guests = list(
                    occ.guests.select_for_update(of=self_lock_targets()).exclude(pk=removed_guest_id).order_by("pk")
                )
                if stray_guests:
                    still_occupied = collect_active_deployment_guest_ids(
                        [int(g.pk) for g in stray_guests],
                        exclude_resource_node_occ_id=int(occ.pk),
                    )
                    releasable = [
                        g for g in stray_guests if g.status == GuestStatus.DEPLOYED and int(g.pk) not in still_occupied
                    ]
                    if releasable:
                        persist_guest_status_transitions(
                            releasable,
                            GuestStatus.IDLE,
                            now=current_time,
                            source="resource_node_unique_guest_recall",
                        )
                occ.status = ResourceNodeOccupation.Status.COMPLETED
                occ.end_reason = (
                    ResourceNodeOccupation.EndReason.REINFORCEMENT_ABORTED
                    if occ.is_reinforcement
                    else ResourceNodeOccupation.EndReason.RETREATED_ENROUTE
                )
                occ.return_at = current_time
                occ.completed_at = current_time
                occ.save(
                    update_fields=[
                        "guest_snapshots",
                        "initial_troops",
                        "troops_released",
                        "status",
                        "end_reason",
                        "return_at",
                        "completed_at",
                    ]
                )
                recalled_count += 1
            else:
                # 正在占领中且无剩余门客：置 max_hold_until=now 并在提交后按正确锁序立刻收口释放资源点。
                # 保留原 effective_multiplier_bp，使收口结算准确按移除前倍率结清 [last_settled_at, current_time]。
                occ.max_hold_until = current_time
                occ.save(
                    update_fields=[
                        "guest_snapshots",
                        "initial_troops",
                        "troops_released",
                        "max_hold_until",
                    ]
                )
                recalled_count += 1
                transaction.on_commit(
                    partial(_schedule_task, "complete_resource_node_occupation_task", occ.pk, 1),
                    robust=True,
                )
            continue

        # 仍有剩余门客：同步裁减超限护院；行军中就地更新倍率，占领中则提交后先按旧倍率结清再重算倍率与采空时刻。
        occ.guest_snapshots = remaining
        update_fields = ["guest_snapshots"]
        if loadout and not occ.troops_released:
            remaining_capacity = 0
            for snap in remaining:
                raw_cap = snap.get("troop_capacity") if isinstance(snap, Mapping) else None
                if raw_cap is not None and not isinstance(raw_cap, bool):
                    try:
                        remaining_capacity += max(0, int(raw_cap))
                        continue
                    except (TypeError, ValueError):
                        pass
                snap_gid = snap.get("guest_id") if isinstance(snap, Mapping) else None
                if snap_gid is not None:
                    live_guest = Guest.objects.select_related("template").filter(pk=int(snap_gid)).first()
                    if live_guest is not None:
                        remaining_capacity += int(resolve_guest_combat_stats(live_guest).troop_capacity)
            kept, excess = trim_troop_loadout_to_capacity(loadout, remaining_capacity)
            if excess:
                _return_troops_to_storage(manor, excess)
                returned_troop_count += sum(excess.values())
                occ.initial_troops = kept
                loadout = kept
                update_fields.append("initial_troops")
        if occ.status == ResourceNodeOccupation.Status.MARCHING:
            occ.effective_multiplier_bp = calculate_gathering_multiplier_bp(
                guest_count=len(remaining),
                troop_count=sum(loadout.values()),
                config=resolved_config.gathering_multiplier,
            )
            update_fields.append("effective_multiplier_bp")
            occ.save(update_fields=update_fields)
        else:
            occ.save(update_fields=update_fields)
            transaction.on_commit(
                partial(_schedule_task, "recalculate_resource_node_occupation_task", occ.pk, 1),
                robust=True,
            )

    return {
        "changed": changed_any,
        "recalled_count": recalled_count,
        "returned_troop_count": returned_troop_count,
    }
