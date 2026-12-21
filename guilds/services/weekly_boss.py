"""帮会周常多阶段讨伐首领核心服务：三阶段共享血池、每日2刀同日门客锁定、护院与门客真实战损、阶段及周结分红。"""

from __future__ import annotations

import copy
import logging
import random
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from battle.combatants_pkg import build_scaled_ai_guests
from battle.execution import BattleOptions, execute_battle
from battle.random_context import MAX_PERSISTED_SEED
from battle.report_events import iter_damage_events
from core.exceptions import GuildMembershipError, GuildValidationError
from core.utils.db_locks import self_lock_targets
from gameplay.models import Manor, Message
from gameplay.services.battle_snapshots import validate_battle_troop_loadout
from gameplay.services.recruitment.troops import (
    _build_troops_lost,
    _extract_casualties_for_loadout,
    _return_surviving_troops_batch,
)
from gameplay.services.resources import grant_resources_locked
from gameplay.utils.template_loader import ensure_item_templates_from_yaml
from guests.guest_rules import compute_guest_troop_capacity
from guests.models import Guest, GuestStatus
from guests.services.status import active_raid_guest_ids

from ..models import Guild, GuildMember, GuildWeeklyBossAttack, GuildWeeklyBossCycle, GuildWeeklyBossInstance
from .contribution import grant_member_contribution_locked
from .guild_missions import get_guild_mission_week_bounds
from .utils import lock_active_member_for_guild
from .warehouse import add_item_to_warehouse
from .weekly_boss_rules import get_boss_stage_config, load_guild_weekly_boss_rules

logger = logging.getLogger(__name__)


def _filter_existing_bound_items(raw_items: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(raw_items, dict) or not raw_items:
        return {}
    cleaned = {str(k).strip(): int(v) for k, v in raw_items.items() if str(k).strip() and int(v or 0) > 0}
    if not cleaned:
        return {}
    templates = ensure_item_templates_from_yaml(cleaned.keys())
    return {k: v for k, v in cleaned.items() if k in templates}


def _select_boss_for_week(week_start: datetime, *, rules: dict[str, Any]) -> dict[str, Any]:
    bosses = rules.get("bosses") or []
    iso_year, iso_week, _ = week_start.isocalendar()
    index = (iso_year * 53 + iso_week) % len(bosses)
    return copy.deepcopy(bosses[index])


DEFAULT_MIN_EFFECTIVE_DAMAGE_RATIO = 0.01
DEFAULT_PARTICIPATION_CONSOLATION_BOUND_ITEMS: dict[str, int] = {"experience_fruit": 1}


def _resolve_min_effective_damage_ratio(dividend_pools: dict[str, Any]) -> float:
    raw = dividend_pools.get("min_effective_damage_ratio", DEFAULT_MIN_EFFECTIVE_DAMAGE_RATIO)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MIN_EFFECTIVE_DAMAGE_RATIO
    return min(1.0, max(0.0, value))


def _allocate_proportional_shares(
    totals_by_member: list[tuple[int, int]],
    *,
    pool_amount: int,
    min_amount: int,
    min_damage_ratio: float = DEFAULT_MIN_EFFECTIVE_DAMAGE_RATIO,
) -> dict[int, int]:
    """按伤害占比严格在 pool_amount 内瓜分分红池（总和恒定 <= pool_amount，杜绝保底超发）。"""
    if not totals_by_member or pool_amount <= 0:
        return {}

    normalized = [(int(uid), max(0, int(dmg))) for uid, dmg in totals_by_member]
    grand_total = sum(dmg for _uid, dmg in normalized)
    if grand_total <= 0:
        return {}

    ratio_threshold = min(1.0, max(0.0, float(min_damage_ratio)))
    positive_members = [(uid, dmg) for uid, dmg in normalized if dmg > 0]
    if not positive_members:
        return {}

    if ratio_threshold > 0:
        eligible = [(uid, dmg) for uid, dmg in positive_members if (dmg / grand_total) + 1e-12 >= ratio_threshold]
        # 极端情况下（所有有效输出人均占比均低于阈值）退回全体有效输出成员，但仍严格封顶 pool_amount。
        if not eligible:
            eligible = positive_members
    else:
        eligible = positive_members

    ordered = sorted(eligible, key=lambda pair: (-pair[1], pair[0]))
    eligible_total = sum(dmg for _uid, dmg in ordered)
    count = len(ordered)
    safe_min = max(0, int(min_amount))

    allocations: dict[int, int] = {}
    if safe_min > 0 and safe_min * count <= pool_amount:
        remaining_pool = pool_amount - safe_min * count
        for uid, dmg in ordered:
            allocations[uid] = safe_min + (remaining_pool * dmg // eligible_total)
    else:
        for uid, dmg in ordered:
            allocations[uid] = pool_amount * dmg // eligible_total

    leftover = pool_amount - sum(allocations.values())
    for idx in range(leftover):
        uid = ordered[idx % count][0]
        allocations[uid] += 1

    return {uid: amt for uid, amt in allocations.items() if amt > 0}


def _freeze_due_weekly_boss_cycle_rankings(
    cycle_id: int,
    *,
    settled_at: datetime,
) -> tuple[str, dict[str, Any], list[tuple[int, int, int | None]]] | None:
    """阶段 A：短事务内冻结到期周期的最终竞速排名（需至少击破 1 阶段方可上榜），并保留未上榜活跃帮会的保底分红队列。"""
    with transaction.atomic():
        cycle = GuildWeeklyBossCycle.objects.select_for_update().filter(pk=cycle_id).first()
        if cycle is None or cycle.status != GuildWeeklyBossCycle.Status.ACTIVE or cycle.ends_at > settled_at:
            return None

        rules = cycle.rules_snapshot or load_guild_weekly_boss_rules()
        frozen_rows = list(
            GuildWeeklyBossInstance.objects.filter(cycle=cycle, final_rank__isnull=False)
            .order_by("final_rank", "guild_id")
            .values_list("pk", "guild_id", "final_rank")
        )
        if not frozen_rows:
            candidates = list(
                GuildWeeklyBossInstance.objects.select_for_update(of=self_lock_targets())
                .filter(cycle=cycle, cleared_stages__gte=1, total_damage_dealt__gt=0, guild__is_active=True)
                .order_by("pk")
            )
            max_dt = datetime.max.replace(tzinfo=dt_timezone.utc)
            candidates.sort(
                key=lambda inst: (
                    -int(inst.cleared_stages or 0),
                    inst.cleared_at is None,
                    inst.cleared_at or max_dt,
                    -int(inst.total_damage_dealt or 0),
                    int(inst.guild_id),
                )
            )
            for rank_idx, instance in enumerate(candidates, start=1):
                instance.final_rank = rank_idx
            if candidates:
                GuildWeeklyBossInstance.objects.bulk_update(candidates, ["final_rank"])
            frozen_rows = [(inst.pk, inst.guild_id, inst.final_rank) for inst in candidates]

        normalized_rows: list[tuple[int, int, int | None]] = [
            (int(pk), int(gid), int(rank)) for pk, gid, rank in frozen_rows if rank is not None
        ]
        # 未击破 1 阶段的出刀帮会不上全服竞速榜（rank=None），但仍需正常发放 0 阶段保底帮内分红。
        unranked_rows = list(
            GuildWeeklyBossInstance.objects.filter(
                cycle=cycle,
                final_rank__isnull=True,
                total_damage_dealt__gt=0,
                guild__is_active=True,
                dividend_settled=False,
            )
            .order_by("-total_damage_dealt", "guild_id")
            .values_list("pk", "guild_id")
        )
        normalized_rows.extend((int(pk), int(gid), None) for pk, gid in unranked_rows)
        return cycle.boss_name, rules, normalized_rows


def _grant_weekly_boss_race_rewards_locked(
    *,
    locked_guild: Guild,
    cleared_stages: int,
    rank_idx: int,
    race_rewards: list[dict[str, Any]],
) -> None:
    for tier in race_rewards:
        min_r = int(tier.get("min_rank") or 1)
        max_r = int(tier.get("max_rank") or min_r)
        min_stages = int(tier.get("min_cleared_stages") or 0)
        if min_r <= rank_idx <= max_r and cleared_stages >= min_stages:
            ruby = max(0, int(tier.get("guild_red_ruby") or 0))
            if ruby > 0:
                add_item_to_warehouse(
                    locked_guild,
                    "red_ruby",
                    ruby,
                    0,
                    count_as_production=False,
                    preserve_existing_cost=True,
                )
            warehouse_items = tier.get("warehouse_items") or {}
            if isinstance(warehouse_items, dict) and warehouse_items:
                templates = ensure_item_templates_from_yaml(warehouse_items.keys())
                for item_key, item_meta in warehouse_items.items():
                    qty = max(0, int((item_meta or {}).get("quantity") or 0))
                    cost = max(0, int((item_meta or {}).get("contribution_cost") or 0))
                    if qty > 0 and item_key in templates:
                        add_item_to_warehouse(
                            locked_guild,
                            item_key,
                            qty,
                            cost,
                            count_as_production=False,
                            preserve_existing_cost=(cost == 0),
                        )
            break


WEEKLY_BOSS_RACE_CACHE_TTL = 20


def weekly_boss_race_cache_key(cycle_id: int) -> str:
    return f"guilds:weekly_boss:race_top20:v2:{int(cycle_id)}"


def invalidate_weekly_boss_race_cache(cycle_id: int | None) -> None:
    if not cycle_id:
        return
    from django.core.cache import cache

    from core.utils.cache_resilience import best_effort_cache_delete

    best_effort_cache_delete(
        cache,
        weekly_boss_race_cache_key(int(cycle_id)),
        logger=logger,
        component="weekly_boss_race",
    )


def get_weekly_boss_race_top20(cycle_id: int) -> list[dict[str, Any]]:
    """读取周常讨伐全服前 20 竞速榜（带 20 秒短缓存，并在出刀后自动失效）。"""
    from django.core.cache import cache

    from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

    cache_key = weekly_boss_race_cache_key(cycle_id)
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, list):
            return cached
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.debug("weekly boss race cache get failed: cycle_id=%s", cycle_id, exc_info=True)

    rows = [
        {
            "guild_id": int(inst.guild_id),
            "guild_name": inst.guild.name,
            "cleared_stages": int(inst.cleared_stages),
            "total_damage_dealt": int(inst.total_damage_dealt),
        }
        for inst in (
            GuildWeeklyBossInstance.objects.filter(
                cycle_id=cycle_id,
                guild__is_active=True,
                cleared_stages__gte=1,
                total_damage_dealt__gt=0,
            )
            .select_related("guild")
            .order_by("-cleared_stages", F("cleared_at").asc(nulls_last=True), "-total_damage_dealt", "guild_id")[:20]
        )
    ]
    try:
        cache.set(cache_key, rows, timeout=WEEKLY_BOSS_RACE_CACHE_TTL)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.debug("weekly boss race cache set failed: cycle_id=%s", cycle_id, exc_info=True)
    return rows


def _settle_weekly_boss_instance_atomic(
    *,
    cycle_id: int,
    boss_name: str,
    instance_id: int,
    guild_id: int,
    rank_idx: int | None,
    race_rewards: list[dict[str, Any]],
    by_stages: dict[str, Any],
    top_bonus_cfg: dict[str, Any],
    dividend_pools: dict[str, Any] | None = None,
    known_settled_user_ids: set[int] | None = None,
) -> None:
    """阶段 B：按帮会拆分短事务，严格遵循 Manor(pk ASC) -> Guild -> GuildWeeklyBossInstance 锁序。"""
    candidate_manor_ids = sorted(
        {
            int(mid)
            for mid in GuildWeeklyBossAttack.objects.filter(instance_id=instance_id).values_list("manor_id", flat=True)
        }
    )

    for _ in range(3):
        with transaction.atomic():
            manors_map = (
                {m.pk: m for m in Manor.objects.select_for_update().filter(pk__in=candidate_manor_ids).order_by("pk")}
                if candidate_manor_ids
                else {}
            )
            locked_guild = Guild.objects.select_for_update().filter(pk=guild_id).first()
            locked_instance = (
                GuildWeeklyBossInstance.objects.select_for_update(of=self_lock_targets()).filter(pk=instance_id).first()
            )
            if locked_instance is None or locked_instance.dividend_settled:
                return

            raw_damage_rows = list(
                GuildWeeklyBossAttack.objects.filter(instance=locked_instance)
                .values("manor_id", "user_id")
                .annotate(dmg=Sum("damage_dealt"))
                .order_by("-dmg", "user_id")
            )
            fresh_manor_ids = {int(row["manor_id"]) for row in raw_damage_rows}
            if fresh_manor_ids.difference(candidate_manor_ids):
                candidate_manor_ids = sorted(set(candidate_manor_ids) | fresh_manor_ids)
                continue

            if locked_guild is not None and locked_guild.is_active:
                # 1. 帮会周竞速排名奖励进帮会仓库（仅击破至少 1 阶段的上榜帮会参与竞速奖）
                if rank_idx is not None:
                    _grant_weekly_boss_race_rewards_locked(
                        locked_guild=locked_guild,
                        cleared_stages=int(locked_instance.cleared_stages or 0),
                        rank_idx=rank_idx,
                        race_rewards=race_rewards,
                    )

                # 2. 帮内参与成员按伤害占比分红（邮件发放银两/道具 + 角斗币直接入账；每人每周期仅领一份分红）
                candidate_user_ids = [int(row["user_id"]) for row in raw_damage_rows]
                unchecked_user_ids = (
                    [uid for uid in candidate_user_ids if uid not in known_settled_user_ids]
                    if known_settled_user_ids is not None
                    else candidate_user_ids
                )
                settled_user_ids: set[int] = (
                    set(known_settled_user_ids) if known_settled_user_ids is not None else set()
                )
                if unchecked_user_ids:
                    settled_user_ids.update(
                        int(uid)
                        for uid in GuildWeeklyBossAttack.objects.filter(
                            user_id__in=unchecked_user_ids,
                            instance__cycle_id=cycle_id,
                            instance__dividend_settled=True,
                            instance__guild__is_active=True,
                        )
                        .exclude(instance_id=locked_instance.pk)
                        .values_list("user_id", flat=True)
                    )
                raw_pairs = [(int(row["manor_id"]), int(row["dmg"] or 0)) for row in raw_damage_rows]
                damage_rows = [row for row in raw_damage_rows if int(row["user_id"]) not in settled_user_ids]
                if damage_rows:
                    resolved_dividend_pools = dividend_pools or {}
                    stage_pool = by_stages.get(str(locked_instance.cleared_stages)) or by_stages.get("0") or {}
                    min_damage_ratio = _resolve_min_effective_damage_ratio(resolved_dividend_pools)
                    consolation_raw = resolved_dividend_pools.get(
                        "participation_consolation_bound_items",
                        DEFAULT_PARTICIPATION_CONSOLATION_BOUND_ITEMS,
                    )
                    consolation_items = _filter_existing_bound_items(
                        consolation_raw if isinstance(consolation_raw, dict) else {}
                    )
                    # 0 阶段未破阶帮会需累计打满一阶段血量 1% 以上才开放分红池，防止单人小号帮打 1 点伤害白嫖整池。
                    stage0_min_guild_damage = max(1, int(int(locked_instance.stage_max_hp or 0) * min_damage_ratio))
                    guild_meets_stage0_threshold = (
                        int(locked_instance.cleared_stages or 0) >= 1
                        or int(locked_instance.total_damage_dealt or 0) >= stage0_min_guild_damage
                    )
                    # 基于未剔除前的帮会真实全员伤害计算 1% 门槛、比例分母与帮内排名，
                    # 防止已在他帮领奖的主力大号被剔除后导致分母坍缩、摸微伤的小号独吞 100% 奖池与第 1 名洗髓丹。
                    coin_shares = (
                        _allocate_proportional_shares(
                            raw_pairs,
                            pool_amount=int(stage_pool.get("pool_coins") or 200),
                            min_amount=int(stage_pool.get("min_coins") or 30),
                            min_damage_ratio=min_damage_ratio,
                        )
                        if guild_meets_stage0_threshold
                        else {}
                    )
                    silver_shares = (
                        _allocate_proportional_shares(
                            raw_pairs,
                            pool_amount=int(stage_pool.get("pool_silver") or 150000),
                            min_amount=int(stage_pool.get("min_silver") or 20000),
                            min_damage_ratio=min_damage_ratio,
                        )
                        if guild_meets_stage0_threshold
                        else {}
                    )
                    messages_payload: list[dict[str, Any]] = []
                    coin_updated_manors: list[Manor] = []
                    for member_rank, row in enumerate(raw_damage_rows, start=1):
                        if int(row["user_id"]) in settled_user_ids:
                            continue
                        manor_obj = manors_map.get(int(row["manor_id"]))
                        if manor_obj is None:
                            continue
                        coins = coin_shares.get(manor_obj.pk, 0)
                        silver = silver_shares.get(manor_obj.pk, 0)
                        is_dividend_eligible = coins > 0 or silver > 0
                        if coins > 0:
                            manor_obj.arena_coins = int(manor_obj.arena_coins or 0) + coins
                            coin_updated_manors.append(manor_obj)
                        bonus_items = (
                            _filter_existing_bound_items(top_bonus_cfg.get(str(member_rank)))
                            if is_dividend_eligible and locked_instance.cleared_stages >= 1
                            else {}
                        )
                        attachments: dict[str, Any] = {}
                        if silver > 0:
                            attachments["resources"] = {"silver": silver}
                        if is_dividend_eligible:
                            if bonus_items:
                                attachments["bound_items"] = bonus_items
                        elif consolation_items:
                            attachments["bound_items"] = dict(consolation_items)
                        rank_summary = (
                            f"全服竞速第 {rank_idx} 名"
                            if rank_idx is not None
                            else (
                                "未击破 1 阶段（未上全服竞速榜）"
                                if locked_instance.cleared_stages < 1
                                else "未上全服竞速榜"
                            )
                        )
                        if is_dividend_eligible:
                            body = (
                                f"本周帮会击破 {locked_instance.cleared_stages}/3 阶段，{rank_summary}；"
                                f"你在帮内输出排第 {member_rank} 名（伤害 {int(row['dmg'] or 0):,}），"
                                f"获角斗币×{coins}（已入账）"
                                + (f"、银两 {silver:,}" if silver > 0 else "")
                                + "及分红附件。"
                            )
                        else:
                            min_pct = f"{min_damage_ratio * 100:g}"
                            consolation_suffix = "，特发绑定参与鼓励附件。" if consolation_items else "。"
                            reason_phrase = (
                                f"因本帮累计伤害未达一阶段血量 {min_pct}% 分红门槛"
                                if not guild_meets_stage0_threshold
                                else f"因有效输出占比未达 {min_pct}% 分红门槛"
                            )
                            body = (
                                f"本周帮会击破 {locked_instance.cleared_stages}/3 阶段，{rank_summary}；"
                                f"你在帮内输出排第 {member_rank} 名（伤害 {int(row['dmg'] or 0):,}），"
                                f"{reason_phrase}，本次不参与角斗币与银两分红{consolation_suffix}"
                            )
                        messages_payload.append(
                            {
                                "manor": manor_obj,
                                "kind": Message.Kind.REWARD,
                                "title": f"帮会周常讨伐周结分红（{boss_name}）",
                                "body": body,
                                "attachments": attachments,
                            }
                        )
                    if coin_updated_manors:
                        Manor.objects.bulk_update(coin_updated_manors, ["arena_coins"])
                    if messages_payload:
                        from gameplay.services.utils.messages import bulk_create_messages

                        bulk_create_messages(messages_payload)
                if known_settled_user_ids is not None:
                    known_settled_user_ids.update(int(row["user_id"]) for row in raw_damage_rows)

            locked_instance.final_rank = rank_idx
            locked_instance.dividend_settled = True
            locked_instance.save(update_fields=["final_rank", "dividend_settled"])
            return

    raise RuntimeError(f"Weekly boss settlement lock scope unstable: instance_id={instance_id}")


def settle_due_weekly_boss_cycles(*, now: datetime | None = None) -> int:
    """结算所有已跨周的帮会周常讨伐周期（帮会竞速奖 + 帮内按伤害占比分红）。"""

    settled_at = now or timezone.now()
    due_cycle_ids = list(
        GuildWeeklyBossCycle.objects.filter(status=GuildWeeklyBossCycle.Status.ACTIVE, ends_at__lte=settled_at)
        .order_by("ends_at", "id")
        .values_list("pk", flat=True)
    )
    if not due_cycle_ids:
        return 0

    settled_count = 0
    for cycle_id in due_cycle_ids:
        frozen = _freeze_due_weekly_boss_cycle_rankings(cycle_id, settled_at=settled_at)
        if frozen is None:
            continue
        boss_name, rules, frozen_rows = frozen
        race_rewards = list(rules.get("weekly_race_rewards") or [])
        dividend_cfg = rules.get("member_dividend_pools") or {}
        by_stages = dividend_cfg.get("by_cleared_stages") or {}
        top_bonus_cfg = dividend_cfg.get("top_member_bonus_items") or {}

        known_settled_user_ids: set[int] = set()
        for instance_id, guild_id, rank_idx in frozen_rows:
            _settle_weekly_boss_instance_atomic(
                cycle_id=cycle_id,
                boss_name=boss_name,
                instance_id=instance_id,
                guild_id=guild_id,
                rank_idx=rank_idx,
                race_rewards=race_rewards,
                by_stages=by_stages,
                top_bonus_cfg=top_bonus_cfg,
                dividend_pools=dividend_cfg,
                known_settled_user_ids=known_settled_user_ids,
            )

        with transaction.atomic():
            cycle = GuildWeeklyBossCycle.objects.select_for_update().filter(pk=cycle_id).first()
            if cycle is None or cycle.status != GuildWeeklyBossCycle.Status.ACTIVE:
                continue
            has_unsettled = (
                GuildWeeklyBossInstance.objects.filter(
                    cycle=cycle,
                    dividend_settled=False,
                )
                .filter(Q(final_rank__isnull=False) | Q(total_damage_dealt__gt=0, guild__is_active=True))
                .exists()
            )
            if has_unsettled:
                continue
            cycle.status = GuildWeeklyBossCycle.Status.SETTLED
            cycle.settled_at = settled_at
            cycle.save(update_fields=["status", "settled_at"])
            settled_count += 1
    return settled_count


def _build_active_weekly_boss_cycle_spec(*, now: datetime) -> tuple[str, dict[str, Any]]:
    week_start, week_end = get_guild_mission_week_bounds(now=now)
    iso_year, iso_week, _ = week_start.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"
    rules = load_guild_weekly_boss_rules()
    boss_cfg = _select_boss_for_week(week_start, rules=rules)
    snapshot = {**copy.deepcopy(rules), "active_boss": boss_cfg}
    defaults = {
        "boss_key": str(boss_cfg["key"]),
        "boss_name": str(boss_cfg["name"]),
        "starts_at": week_start,
        "ends_at": week_end,
        "status": GuildWeeklyBossCycle.Status.ACTIVE,
        "rules_snapshot": snapshot,
    }
    return week_key, defaults


def _initial_stage_hp_for_cycle(cycle: GuildWeeklyBossCycle) -> int:
    boss_cfg = (cycle.rules_snapshot or {}).get("active_boss") or {}
    stage1 = get_boss_stage_config(boss_cfg, 1)
    return max(1, int(stage1.get("stage_max_hp") or 8000000))


def get_active_weekly_boss_cycle_for_read(*, now: datetime | None = None) -> GuildWeeklyBossCycle:
    """只读获取本周周常首领周期：未落库时返回内存视图对象，避免 GET 路径写库或触发跨帮结算。"""
    current_now = now or timezone.now()
    week_key, defaults = _build_active_weekly_boss_cycle_spec(now=current_now)
    existing = GuildWeeklyBossCycle.objects.filter(week_key=week_key).first()
    if existing is not None:
        return existing
    return GuildWeeklyBossCycle(week_key=week_key, **defaults)


def get_guild_weekly_boss_instance_for_read(
    guild: Guild,
    *,
    cycle: GuildWeeklyBossCycle | None = None,
    now: datetime | None = None,
) -> GuildWeeklyBossInstance:
    """只读获取帮会本周周常首领实例：未落库时返回默认满血 1 阶段内存实例。"""
    resolved_cycle = cycle if cycle is not None else get_active_weekly_boss_cycle_for_read(now=now)
    if resolved_cycle.pk is not None:
        existing = (
            GuildWeeklyBossInstance.objects.select_related("cycle", "guild")
            .filter(cycle=resolved_cycle, guild=guild)
            .first()
        )
        if existing is not None:
            return existing
    stage_hp = _initial_stage_hp_for_cycle(resolved_cycle)
    return GuildWeeklyBossInstance(
        cycle=resolved_cycle,
        guild=guild,
        current_stage=1,
        cleared_stages=0,
        stage_max_hp=stage_hp,
        stage_remaining_hp=stage_hp,
        total_damage_dealt=0,
    )


def get_or_create_active_weekly_boss_cycle(*, now: datetime | None = None) -> GuildWeeklyBossCycle:
    """获取或创建本周周常首领周期（到期旧周期统一交由 Celery Beat `settle_due_weekly_boss_cycles` 结算）。"""
    current_now = now or timezone.now()
    week_key, defaults = _build_active_weekly_boss_cycle_spec(now=current_now)
    existing = GuildWeeklyBossCycle.objects.filter(week_key=week_key).first()
    if existing is not None:
        return existing

    try:
        with transaction.atomic():
            cycle, _created = GuildWeeklyBossCycle.objects.get_or_create(
                week_key=week_key,
                defaults=defaults,
            )
            return cycle
    except IntegrityError:
        return GuildWeeklyBossCycle.objects.get(week_key=week_key)


def get_or_create_guild_weekly_boss_instance(guild: Guild, *, now: datetime | None = None) -> GuildWeeklyBossInstance:
    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    existing = GuildWeeklyBossInstance.objects.select_related("cycle", "guild").filter(cycle=cycle, guild=guild).first()
    if existing is not None:
        return existing

    stage_hp = _initial_stage_hp_for_cycle(cycle)
    try:
        with transaction.atomic():
            instance, _created = GuildWeeklyBossInstance.objects.get_or_create(
                cycle=cycle,
                guild=guild,
                defaults={
                    "current_stage": 1,
                    "cleared_stages": 0,
                    "stage_max_hp": stage_hp,
                    "stage_remaining_hp": stage_hp,
                },
            )
            return instance
    except IntegrityError:
        return GuildWeeklyBossInstance.objects.select_related("cycle", "guild").get(cycle=cycle, guild=guild)


def _sum_attacker_applied_damage(report: Any) -> int:
    total = 0
    for event in iter_damage_events(getattr(report, "rounds", None) or []):
        if event.get("side") != "attacker":
            continue
        dmg = int(event.get("applied_damage", event.get("damage")) or 0)
        if dmg > 0:
            total += dmg
    return total


def _build_stage_defenders(stage_cfg: dict[str, Any], *, seed: int) -> tuple[list[Any], dict[str, Any]]:
    defenders = build_scaled_ai_guests(
        list(stage_cfg.get("guests") or []),
        level=int(stage_cfg.get("enemy_level") or 95),
        stat_scale=float(stage_cfg.get("stat_scale") or 1.0),
        hp_scale=float(stage_cfg.get("hp_scale") or 1.0),
        rng=random.Random(seed),
    )
    defender_setup: dict[str, Any] = {}
    troops = {str(k): int(v) for k, v in (stage_cfg.get("troops") or {}).items() if int(v or 0) > 0}
    if troops:
        defender_setup["troop_loadout"] = troops
    tech = stage_cfg.get("technology") or {}
    if isinstance(tech, dict) and tech:
        defender_setup["technology"] = copy.deepcopy(tech)
    return defenders, defender_setup


def _reward_stage_clear(
    *,
    locked_guild: Guild,
    cycle: GuildWeeklyBossCycle,
    stage_number: int,
    stage_name: str,
    rules: dict[str, Any],
) -> None:
    clear_cfg = (rules.get("stage_clear_rewards") or {}).get(stage_number) or (
        rules.get("stage_clear_rewards") or {}
    ).get(str(stage_number))
    if not isinstance(clear_cfg, dict):
        return

    ruby = max(0, int(clear_cfg.get("guild_red_ruby") or 0))
    if ruby > 0:
        add_item_to_warehouse(locked_guild, "red_ruby", ruby, 0, count_as_production=False)
    added_labels: list[str] = []
    if ruby > 0:
        added_labels.append(f"红宝石×{ruby}")
    warehouse_items = clear_cfg.get("warehouse_items") or {}
    if isinstance(warehouse_items, dict) and warehouse_items:
        templates = ensure_item_templates_from_yaml(warehouse_items.keys())
        for item_key, item_meta in warehouse_items.items():
            qty = max(0, int((item_meta or {}).get("quantity") or 0))
            cost = max(0, int((item_meta or {}).get("contribution_cost") or 0))
            if qty > 0 and item_key in templates:
                add_item_to_warehouse(locked_guild, item_key, qty, cost, count_as_production=False)
                added_labels.append(f"{templates[item_key].name}×{qty}")

    if not added_labels:
        return
    manor_ids = list(
        GuildMember.objects.filter(guild=locked_guild, is_active=True).values_list("user__manor__id", flat=True)
    )
    valid_manors = list(Manor.objects.filter(pk__in=[mid for mid in manor_ids if mid]))
    if not valid_manors:
        return
    reward_summary = "、".join(added_labels)
    guild_id = locked_guild.pk
    boss_name = cycle.boss_name

    def _send_notice() -> None:
        from gameplay.services.utils.messages import bulk_create_messages

        rows = [
            {
                "manor": manor_obj,
                "kind": Message.Kind.SYSTEM,
                "title": f"帮会周常破阶喜报（{stage_name}）",
                "body": f"本帮已击破「{boss_name} · {stage_name}」，帮会仓库入库：{reward_summary}。",
            }
            for manor_obj in Manor.objects.filter(pk__in=[m.pk for m in valid_manors])
        ]
        bulk_create_messages(rows)

    _ = guild_id
    transaction.on_commit(_send_notice)


def _send_attack_report_message(
    *,
    manor_id: int,
    boss_name: str,
    stage_name: str,
    effective_damage: int,
    contribution_reward: int,
    silver_reward: int,
    killed_stage: bool,
    troops_lost: dict[str, int],
    report_id: int,
) -> None:
    from battle.models import BattleReport
    from gameplay.services.utils.messages import create_message

    manor_obj = Manor.objects.filter(pk=manor_id).first()
    report_obj = BattleReport.objects.filter(pk=report_id).first()
    if manor_obj is None or report_obj is None:
        return

    lost_total = sum(max(0, int(val or 0)) for val in (troops_lost or {}).values())
    parts = [f"对「{boss_name} · {stage_name}」造成有效伤害 {effective_damage:,}。"]
    if contribution_reward > 0 or silver_reward > 0:
        parts.append(f"即时奖励：贡献度 +{contribution_reward}、银两 +{silver_reward:,}。")
    else:
        parts.append("本次未造成有效伤害，无即时奖励。")
    if lost_total > 0:
        parts.append(f"本次护院阵亡合计 {lost_total:,} 人。")
    if killed_stage:
        parts.append("恭喜！本刀成功击破当前阶段！")

    create_message(
        manor=manor_obj,
        kind=Message.Kind.BATTLE,
        title=f"帮会周常讨伐战报（{boss_name} · {stage_name}）",
        body="".join(parts),
        battle_report=report_obj,
    )


def execute_weekly_boss_attack(
    *,
    member: GuildMember,
    guest_ids: list[int],
    troop_loadout: dict[str, int] | None = None,
    now: datetime | None = None,
) -> GuildWeeklyBossAttack:
    """执行一次帮会周常多阶段讨伐出刀：护院与门客真实战损、同日门客锁定。"""

    current_now = now or timezone.now()
    today = timezone.localtime(current_now).date()
    week_start, _week_end = get_guild_mission_week_bounds(now=current_now)
    week_start_date = timezone.localtime(week_start).date()

    cycle = get_or_create_active_weekly_boss_cycle(now=current_now)
    rules = cycle.rules_snapshot or load_guild_weekly_boss_rules()
    max_attempts = int(rules.get("daily_attempts_per_member") or 2)
    max_guests = int(rules.get("max_guests_per_attack") or 5)

    # 先清理传入兵力字典
    raw_loadout = {
        str(k).strip(): int(v) for k, v in (troop_loadout or {}).items() if str(k).strip() and int(v or 0) > 0
    }
    validated_loadout = validate_battle_troop_loadout(raw_loadout) if raw_loadout else {}

    normalized_guest_ids: list[int] = []
    seen_guest_ids: set[int] = set()
    for gid in guest_ids:
        if gid <= 0 or gid in seen_guest_ids:
            continue
        seen_guest_ids.add(gid)
        normalized_guest_ids.append(gid)
    if not normalized_guest_ids:
        raise GuildValidationError("请至少选择 1 名出战门客")
    if len(normalized_guest_ids) > max_guests:
        raise GuildValidationError(f"每次讨伐最多派遣 {max_guests} 名门客")

    with transaction.atomic():
        # 严格保持锁序：Manor -> Guild -> GuildMember -> GuildWeeklyBossInstance
        locked_manor = Manor.objects.select_for_update().get(user_id=member.user_id)
        locked_guild = Guild.objects.select_for_update().filter(pk=member.guild_id, is_active=True).first()
        if locked_guild is None:
            raise GuildMembershipError("帮会不存在或已解散")
        locked_member = lock_active_member_for_guild(member, model=GuildMember)

        # 确保本周实例存在后再加行锁
        instance_obj = GuildWeeklyBossInstance.objects.filter(cycle=cycle, guild=locked_guild).first()
        if instance_obj is None:
            boss_cfg_init = (cycle.rules_snapshot or {}).get("active_boss") or {}
            stage1_init = get_boss_stage_config(boss_cfg_init, 1)
            instance_obj = GuildWeeklyBossInstance.objects.create(
                cycle=cycle,
                guild=locked_guild,
                current_stage=1,
                cleared_stages=0,
                stage_max_hp=max(1, int(stage1_init.get("stage_max_hp") or 8000000)),
                stage_remaining_hp=max(1, int(stage1_init.get("stage_max_hp") or 8000000)),
            )
        lock_targets = self_lock_targets()
        locked_instance = (
            GuildWeeklyBossInstance.objects.select_for_update(of=lock_targets)
            .select_related("cycle")
            .get(pk=instance_obj.pk)
        )
        attack_now = now if now is not None else timezone.now()
        if (
            locked_instance.dividend_settled
            or locked_instance.final_rank is not None
            or locked_instance.cycle.status != GuildWeeklyBossCycle.Status.ACTIVE
            or attack_now >= locked_instance.cycle.ends_at
        ):
            raise GuildValidationError("本周帮会讨伐周期已结束结算，请刷新后挑战新周期")
        if locked_instance.cleared_stages >= 3 or locked_instance.stage_remaining_hp <= 0:
            raise GuildValidationError("本周讨伐首领三个阶段已全部击破")

        today_attacks = list(
            GuildWeeklyBossAttack.objects.filter(
                instance__cycle=cycle,
                user_id=locked_member.user_id,
                attack_date=today,
            ).values_list("guest_ids", flat=True)
        )
        if len(today_attacks) >= max_attempts:
            raise GuildValidationError(f"今日讨伐次数已达上限（{max_attempts} 次）")

        if (
            GuildWeeklyBossAttack.objects.filter(
                instance__cycle=cycle,
                user_id=locked_member.user_id,
            )
            .exclude(instance__guild_id=locked_guild.pk)
            .exists()
        ):
            raise GuildValidationError("本周已在其他帮会参与过讨伐，同一周期仅限在一个帮会出战")

        locked_guest_ids_today = {int(gid) for row in today_attacks for gid in (row or [])}
        if locked_guest_ids_today.intersection(normalized_guest_ids):
            raise GuildValidationError("所选门客中包含今日已出战的门客，明日重置后可再次上阵")

        guest_map = {
            g.pk: g
            for g in Guest.objects.select_for_update(of=lock_targets)
            .select_related("template")
            .prefetch_related("skills", "gear_items__template")
            .filter(manor=locked_manor, pk__in=normalized_guest_ids)
            .order_by("id")
        }
        if len(guest_map) != len(normalized_guest_ids):
            raise GuildValidationError("只能选择本庄园的门客")

        selected_guests = [guest_map[gid] for gid in normalized_guest_ids]
        if any(g.status == GuestStatus.INJURED for g in selected_guests):
            raise GuildValidationError("所选门客中包含重伤门客，请先疗伤后再出战")
        if any(g.status != GuestStatus.IDLE for g in selected_guests):
            raise GuildValidationError("所选门客中包含非空闲门客，请等待空闲后再出战")
        if active_raid_guest_ids(g.pk for g in selected_guests):
            raise GuildValidationError("所选门客仍在踢馆队伍中，请等待归队后再出战")

        boss_cfg = (cycle.rules_snapshot or {}).get("active_boss") or {}
        stage_number = int(locked_instance.current_stage)
        stage_cfg = get_boss_stage_config(boss_cfg, stage_number)
        stage_name = str(stage_cfg.get("name") or f"第{stage_number}阶段")

        if validated_loadout:
            if not stage_cfg.get("allow_troops", True):
                raise GuildValidationError("本阶段禁止派遣护院")
            total_cap = sum(compute_guest_troop_capacity(g) for g in selected_guests)
            total_troops = sum(validated_loadout.values())
            if total_troops > total_cap:
                raise GuildValidationError(f"派遣护院总数（{total_troops}）超出所选门客带兵上限（{total_cap}）")
            from gameplay.services.manor.troop_dispatch import deduct_dispatch_troops_locked

            deduct_dispatch_troops_locked(locked_manor, validated_loadout)

        seed_basis = abs(
            hash((cycle.week_key, locked_guild.pk, locked_member.user_id, stage_number, current_now.timestamp()))
        )
        attack_seed = (seed_basis % MAX_PERSISTED_SEED) or 1
        defenders, defender_setup = _build_stage_defenders(stage_cfg, seed=attack_seed)

        report = execute_battle(
            locked_manor,
            selected_guests,
            selected_guests,
            BattleOptions(
                battle_type="guild_boss",
                seed=attack_seed,
                troop_loadout=validated_loadout,
                fill_default_troops=False,
                defender_guests=defenders,
                defender_setup=defender_setup,
                limit=len(selected_guests),
                defender_limit=max(1, len(defenders)),
                opponent_name=f"{cycle.boss_name} · {stage_name}",
                auto_reward=False,
                send_message=False,
                apply_damage=True,
                apply_victory_loyalty=False,
                recover_live_guest_hp=True,
                validate_attacker_troop_capacity=False,
            ),
        )
        from gameplay.services.qixi_magpie import record_qixi_magpie_progress_from_report

        record_qixi_magpie_progress_from_report(
            report,
            source_key=f"battle_report:{report.pk}" if getattr(report, "pk", None) else None,
            attacker_manor_id=locked_manor.pk,
            allowed_sides=("attacker",),
        )

        # 真实护院战损结算并归还幸存护院
        troops_lost: dict[str, int] = {}
        if validated_loadout:
            casualties = _extract_casualties_for_loadout(validated_loadout, report)
            troops_lost = _build_troops_lost(validated_loadout, casualties)
            _return_surviving_troops_batch(locked_manor, validated_loadout, report)

        raw_damage = _sum_attacker_applied_damage(report)
        effective_damage = min(int(locked_instance.stage_remaining_hp), max(0, raw_damage))

        atk_reward_cfg = rules.get("attack_rewards") or {}
        contrib_step = max(1, int(atk_reward_cfg.get("damage_contribution_step") or 20000))
        silver_step = max(1, int(atk_reward_cfg.get("damage_silver_step") or 15000))
        if effective_damage > 0:
            contribution_reward = int(atk_reward_cfg.get("base_contribution") or 150) + min(
                int(atk_reward_cfg.get("max_bonus_contribution") or 250),
                effective_damage // contrib_step * 25,
            )
            silver_reward = int(atk_reward_cfg.get("base_silver") or 25000) + min(
                int(atk_reward_cfg.get("max_bonus_silver") or 35000),
                effective_damage // silver_step * 2500,
            )
        else:
            contribution_reward = 0
            silver_reward = 0

        # 个人即时帮贡与银两到账（统一跨周周一重置边界与上限保护）
        if contribution_reward > 0:
            grant_member_contribution_locked(locked_member, contribution_reward, today=week_start_date)
        if silver_reward > 0:
            grant_resources_locked(locked_manor, {"silver": silver_reward}, note=f"帮会周常讨伐（{stage_name}）")

        # 扣减阶段共享血池并判断是否破阶
        new_remaining = max(0, int(locked_instance.stage_remaining_hp) - effective_damage)
        killed_stage = new_remaining == 0
        locked_instance.total_damage_dealt = int(locked_instance.total_damage_dealt) + effective_damage
        locked_instance.stage_remaining_hp = new_remaining

        if killed_stage:
            flags = dict(locked_instance.stage_rewarded_flags or {})
            if str(stage_number) not in flags:
                flags[str(stage_number)] = True
                locked_instance.stage_rewarded_flags = flags
                _reward_stage_clear(
                    locked_guild=locked_guild,
                    cycle=cycle,
                    stage_number=stage_number,
                    stage_name=stage_name,
                    rules=rules,
                )
            locked_instance.cleared_stages = max(int(locked_instance.cleared_stages), stage_number)
            if stage_number < 3:
                next_stage = stage_number + 1
                next_cfg = get_boss_stage_config(boss_cfg, next_stage)
                next_hp = max(1, int(next_cfg.get("stage_max_hp") or 10000000))
                locked_instance.current_stage = next_stage
                locked_instance.stage_max_hp = next_hp
                locked_instance.stage_remaining_hp = next_hp
            else:
                locked_instance.cleared_at = current_now

        locked_instance.save(
            update_fields=[
                "current_stage",
                "cleared_stages",
                "stage_max_hp",
                "stage_remaining_hp",
                "total_damage_dealt",
                "stage_rewarded_flags",
                "cleared_at",
            ]
        )
        cycle_id_for_cache = int(cycle.pk)
        transaction.on_commit(lambda: invalidate_weekly_boss_race_cache(cycle_id_for_cache))

        attack = GuildWeeklyBossAttack.objects.create(
            instance=locked_instance,
            member=locked_member,
            user_id=locked_member.user_id,
            manor=locked_manor,
            attack_date=today,
            stage_number=stage_number,
            guest_ids=normalized_guest_ids,
            guest_names=[g.display_name for g in selected_guests],
            troop_loadout=validated_loadout,
            troops_lost=troops_lost,
            damage_dealt=effective_damage,
            killed_stage=killed_stage,
            contribution_reward=contribution_reward,
            silver_reward=silver_reward,
            battle_report=report,
        )

        if report.pk:
            manor_id = locked_manor.pk
            report_id = report.pk
            boss_name = cycle.boss_name
            lost_snapshot = dict(troops_lost)
            transaction.on_commit(
                lambda: _send_attack_report_message(
                    manor_id=manor_id,
                    boss_name=boss_name,
                    stage_name=stage_name,
                    effective_damage=effective_damage,
                    contribution_reward=contribution_reward,
                    silver_reward=silver_reward,
                    killed_stage=killed_stage,
                    troops_lost=lost_snapshot,
                    report_id=report_id,
                )
            )

        return attack
