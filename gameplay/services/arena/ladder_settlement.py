from __future__ import annotations

import logging
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from core.utils.cache_lock import acquire_best_effort_lock, release_best_effort_lock
from gameplay.models import (
    ArenaLadderDailyRewardLog,
    ArenaLadderDailySettlement,
    ArenaLadderMatch,
    ArenaLadderParticipant,
    ArenaLadderSeason,
    ItemTemplate,
    Manor,
    Message,
)
from gameplay.services.arena.helpers import credit_coins
from gameplay.services.utils.messages import create_message

from .ladder_core import (
    _season_window_from_start,
    compute_participant_rank,
    get_active_ladder_season,
    invalidate_manor_ladder_tier_cache,
    reconcile_wending_tier_boundary,
)
from .ladder_rules import compute_soft_reset_score, get_tier_by_key, load_arena_ladder_rules, resolve_tier_for_score

logger = logging.getLogger(__name__)

_DAILY_SETTLEMENT_LOCK_KEY_TEMPLATE = "arena_ladder:daily_settlement:{settlement_date}"
_DAILY_SETTLEMENT_LOCK_TIMEOUT = 300


def _format_reward_text(
    *,
    arena_coins: int,
    silver: int,
    items: dict[str, int],
    item_names: dict[str, str],
) -> str:
    parts: list[str] = []
    if arena_coins > 0:
        parts.append(f"角斗币 ×{arena_coins}（已直接入账）")
    if silver > 0:
        parts.append(f"银两 ×{silver:,}（见附件）")
    for key, qty in items.items():
        if qty > 0:
            name = item_names.get(key, key)
            parts.append(f"{name} ×{qty}（非绑定，见附件）")
    return "、".join(parts) if parts else "无"


def _build_reward_attachments(*, silver: int, items: dict[str, int], valid_item_keys: set[str]) -> dict[str, Any]:
    attachments: dict[str, Any] = {}
    if silver > 0:
        attachments["resources"] = {"silver": int(silver)}
    filtered_items = {k: int(v) for k, v in items.items() if int(v) > 0 and k in valid_item_keys}
    if filtered_items:
        attachments["items"] = filtered_items
    return attachments


def _merge_reward_bundles(*bundles: dict[str, Any]) -> dict[str, Any]:
    total_coins = 0
    total_silver = 0
    total_items: dict[str, int] = {}
    for bundle in bundles:
        if not isinstance(bundle, dict):
            continue
        total_coins += max(0, int(bundle.get("arena_coins") or 0))
        total_silver += max(0, int(bundle.get("silver") or 0))
        raw_items = bundle.get("items")
        if isinstance(raw_items, dict):
            for key, qty in raw_items.items():
                amount = max(0, int(qty or 0))
                if key and amount > 0:
                    total_items[str(key)] = total_items.get(str(key), 0) + amount
    return {"arena_coins": total_coins, "silver": total_silver, "items": total_items}


def _find_season_rank_reward(rank: int, rank_rewards: list[dict[str, Any]]) -> dict[str, Any] | None:
    for entry in rank_rewards:
        if int(entry["min_rank"]) <= rank <= int(entry["max_rank"]):
            return entry
    return None


def settle_arena_ladder_daily(
    *,
    target_date: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """每日 0 点结算上一自然日的段位奖励（当日进攻胜场 ≥ 3 且声望 ≥ 500；所有道具非绑定）。"""
    current_time = now or timezone.now()
    settle_date = target_date or (timezone.localdate(current_time) - timedelta(days=1))
    existing_settled = (
        ArenaLadderDailySettlement.objects.filter(
            settlement_date=settle_date,
            status=ArenaLadderDailySettlement.Status.SETTLED,
        )
        .values("rewarded_count")
        .first()
    )
    if existing_settled is not None:
        return {
            "settlement_date": settle_date.isoformat(),
            "rewarded": int(existing_settled["rewarded_count"]),
            "skipped": True,
        }

    lock_key = _DAILY_SETTLEMENT_LOCK_KEY_TEMPLATE.format(settlement_date=settle_date.isoformat())
    acquired, from_cache, lock_token = acquire_best_effort_lock(
        lock_key,
        timeout_seconds=_DAILY_SETTLEMENT_LOCK_TIMEOUT,
        logger=logger,
        log_context="arena ladder daily settlement",
    )
    if not acquired:
        return {"settlement_date": settle_date.isoformat(), "rewarded": 0, "skipped": True}

    try:
        tz = timezone.get_current_timezone()
        day_start = timezone.make_aware(datetime.combine(settle_date, time.min), tz)
        day_end = day_start + timedelta(days=1)

        # 优先按结算日实际发生的对局归属赛季定位，杜绝赛季切换当日 00:00 被新赛季软重置降段或漏发
        match_season_id = (
            ArenaLadderMatch.objects.filter(created_at__gte=day_start, created_at__lt=day_end)
            .order_by("-created_at", "-id")
            .values_list("season_id", flat=True)
            .first()
        )
        if match_season_id is not None:
            season = ArenaLadderSeason.objects.filter(pk=int(match_season_id)).first()
        else:
            season = ArenaLadderSeason.objects.filter(starts_at__lt=day_end).order_by(
                "-season_number", "-id"
            ).first() or get_active_ladder_season(now=current_time)
        if season is None:
            return {"settlement_date": settle_date.isoformat(), "rewarded": 0, "skipped": True}

        rules = load_arena_ladder_rules()
        min_prestige = int(rules["entry"]["min_prestige"])
        min_daily_wins = int(rules["daily_rewards"]["min_daily_wins"])
        daily_tiers_cfg: dict[str, dict[str, Any]] = rules["daily_rewards"]["tiers"]

        # 幂等创建或锁定日结批次
        with transaction.atomic():
            batch = ArenaLadderDailySettlement.objects.select_for_update().filter(settlement_date=settle_date).first()
            if batch is None:
                try:
                    with transaction.atomic():
                        batch = ArenaLadderDailySettlement.objects.create(
                            season=season,
                            settlement_date=settle_date,
                            status=ArenaLadderDailySettlement.Status.PENDING,
                        )
                except IntegrityError:
                    batch = ArenaLadderDailySettlement.objects.select_for_update().get(settlement_date=settle_date)
            if batch.status == ArenaLadderDailySettlement.Status.SETTLED:
                return {
                    "settlement_date": settle_date.isoformat(),
                    "rewarded": int(batch.rewarded_count),
                    "skipped": True,
                }
            if int(batch.season_id) != int(season.pk):
                season = batch.season

        # 直接从不可变的对战记录按自然日窗口与归属赛季聚合胜场，杜绝跨日重置竞态与跨赛季串算
        wins_by_manor: dict[int, int] = {
            int(mid): int(cnt)
            for mid, cnt in ArenaLadderMatch.objects.filter(
                season=season,
                attacker_won=True,
                created_at__gte=day_start,
                created_at__lt=day_end,
            )
            .values("attacker_manor_id")
            .annotate(win_count=Count("id"))
            .values_list("attacker_manor_id", "win_count")
            if int(cnt) >= min_daily_wins
        }

        if not wins_by_manor:
            with transaction.atomic():
                locked_batch = ArenaLadderDailySettlement.objects.select_for_update().get(pk=batch.pk)
                if locked_batch.status != ArenaLadderDailySettlement.Status.SETTLED:
                    locked_batch.status = ArenaLadderDailySettlement.Status.SETTLED
                    locked_batch.rewarded_count = 0
                    locked_batch.settled_at = current_time
                    locked_batch.save(update_fields=["status", "rewarded_count", "settled_at"])
            return {"settlement_date": settle_date.isoformat(), "rewarded": 0, "skipped": False}

        # 加载当日涉及的所有有效物品模板名称（只读一次）
        all_item_keys: set[str] = set()
        for bundle in daily_tiers_cfg.values():
            all_item_keys.update((bundle.get("items") or {}).keys())
        item_names = dict(ItemTemplate.objects.filter(key__in=all_item_keys).values_list("key", "name"))
        valid_item_keys = set(item_names.keys())

        # 发放前校准本赛季问鼎 Top 50 边界，确保奖励严格按真实段位发放
        if season.status == ArenaLadderSeason.Status.ACTIVE:
            reconcile_wending_tier_boundary(season, rules=rules)

        # 筛选符合条件的真实玩家档案
        already_sent = set(
            ArenaLadderDailyRewardLog.objects.filter(settlement=batch).values_list("manor_id", flat=True)
        )
        participants = list(
            ArenaLadderParticipant.objects.filter(
                season=season,
                is_virtual=False,
                manor_id__in=list(wins_by_manor.keys()),
                manor__prestige__gte=min_prestige,
            )
            .select_related("manor")
            .order_by("manor_id")
        )

        rewarded_now = 0
        for participant in participants:
            mid = int(participant.manor_id)
            if mid in already_sent:
                continue
            tier_key = str(participant.tier_key or "youxia")
            tier_info = get_tier_by_key(tier_key, rules=rules)
            bundle = daily_tiers_cfg.get(tier_key) or daily_tiers_cfg.get("youxia") or {}
            coins = int(bundle.get("arena_coins") or 0)
            silver = int(bundle.get("silver") or 0)
            items_map = dict(bundle.get("items") or {})
            wins_count = wins_by_manor[mid]

            with transaction.atomic():
                locked_manor = Manor.objects.select_for_update().filter(pk=mid).first()
                if locked_manor is None:
                    continue
                if ArenaLadderDailyRewardLog.objects.filter(settlement=batch, manor_id=mid).exists():
                    continue
                attachments = _build_reward_attachments(
                    silver=silver,
                    items=items_map,
                    valid_item_keys=valid_item_keys,
                )
                try:
                    with transaction.atomic():
                        ArenaLadderDailyRewardLog.objects.create(
                            settlement=batch,
                            manor=locked_manor,
                            tier_key=tier_key,
                            wins_count=wins_count,
                            arena_coins=coins,
                            silver=silver,
                            items=attachments.get("items") or {},
                        )
                except IntegrityError:
                    logger.info(
                        "Skip duplicate daily ladder reward log: settlement_date=%s manor_id=%s",
                        settle_date,
                        mid,
                    )
                    continue

                if coins > 0:
                    credit_coins(locked_manor, coins, f"群雄逐鹿 {settle_date} 每日段位奖励")

                reward_text = _format_reward_text(
                    arena_coins=coins,
                    silver=silver,
                    items=attachments.get("items") or {},
                    item_names=item_names,
                )
                claim_hint = "\n请点击下方按钮领取附件。" if attachments else ""
                create_message(
                    locked_manor,
                    Message.Kind.REWARD,
                    title=f"群雄逐鹿每日段位奖励（{tier_info['name']}）",
                    body=(
                        f"你在 {settle_date.year}年{settle_date.month}月{settle_date.day}日 的群雄逐鹿排位赛中斩获 {wins_count} 场胜利，"
                        f"当前段位为「{tier_info['name']}」。\n"
                        f"奖励明细：{reward_text}。"
                        f"{claim_hint}"
                    ),
                    attachments=attachments or None,
                )
                rewarded_now += 1

        with transaction.atomic():
            locked_batch = ArenaLadderDailySettlement.objects.select_for_update().get(pk=batch.pk)
            total_logs = ArenaLadderDailyRewardLog.objects.filter(settlement=locked_batch).count()
            locked_batch.status = ArenaLadderDailySettlement.Status.SETTLED
            locked_batch.rewarded_count = total_logs
            locked_batch.settled_at = current_time
            locked_batch.save(update_fields=["status", "rewarded_count", "settled_at"])

        return {
            "settlement_date": settle_date.isoformat(),
            "rewarded": rewarded_now,
            "skipped": False,
        }
    finally:
        release_best_effort_lock(
            lock_key,
            from_cache=from_cache,
            lock_token=lock_token,
            logger=logger,
            log_context="arena ladder daily settlement",
        )


def settle_expired_ladder_seasons(*, now: datetime | None = None) -> dict[str, int]:
    """结算已到期的 45 天排位赛季：发赛季最高段位保底奖 + 前 50 名冲榜奖（全非绑定），软重置开启新赛季。"""
    current_time = now or timezone.now()
    rules = load_arena_ladder_rules()
    has_unpaid_real_participants = Exists(
        ArenaLadderParticipant.objects.filter(
            season_id=OuterRef("pk"),
            is_virtual=False,
            season_reward_settled=False,
        )
    )
    due_season_ids = list(
        ArenaLadderSeason.objects.filter(
            Q(status=ArenaLadderSeason.Status.ACTIVE, ends_at__lte=current_time)
            | (Q(status=ArenaLadderSeason.Status.SETTLED) & has_unpaid_real_participants)
        )
        .order_by("season_number", "id")
        .values_list("id", flat=True)
    )
    if not due_season_ids:
        return {"settled_seasons": 0, "rewarded_players": 0}

    tier_rewards_cfg: dict[str, dict[str, Any]] = rules["season_rewards"]["tier_rewards"]
    rank_rewards_cfg: list[dict[str, Any]] = rules["season_rewards"]["rank_rewards"]

    all_item_keys: set[str] = set()
    for bundle in [*tier_rewards_cfg.values(), *rank_rewards_cfg]:
        all_item_keys.update((bundle.get("items") or {}).keys())
    item_names = dict(ItemTemplate.objects.filter(key__in=all_item_keys).values_list("key", "name"))
    valid_item_keys = set(item_names.keys())

    settled_seasons = 0
    rewarded_players = 0

    for season_id in due_season_ids:
        reward_targets: list[tuple[int, int, int, int, str, int]] = []
        season_number = 0
        new_manor_ids: list[int] = []

        # 阶段 A：短事务内仅锁赛季与参赛者，定榜、关闭旧赛季并开启软重置新赛季（绝不反向锁 Manor，避免与对战路径死锁）
        with transaction.atomic():
            season = ArenaLadderSeason.objects.select_for_update().filter(pk=season_id).first()
            if season is None:
                continue
            season_number = int(season.season_number)
            if season.status == ArenaLadderSeason.Status.ACTIVE:
                if season.ends_at > current_time:
                    continue
                # 先按 id 升序锁定全赛季参赛者，再校准问鼎边界，避免先锁高分段子集再回扫小 id 行导致锁序反转。
                locked_participants = list(
                    ArenaLadderParticipant.objects.select_for_update().filter(season=season).order_by("id")
                )
                if reconcile_wending_tier_boundary(season, rules=rules) > 0:
                    locked_participants = list(ArenaLadderParticipant.objects.filter(season=season).order_by("id"))
                ordered_participants = sorted(
                    locked_participants,
                    key=lambda p: (-int(p.score), -int(p.peak_score), int(p.id)),
                )

                rank_dirty: list[ArenaLadderParticipant] = []
                for rank_idx, participant in enumerate(ordered_participants, start=1):
                    if participant.final_rank != rank_idx:
                        participant.final_rank = rank_idx
                        rank_dirty.append(participant)
                    if not participant.is_virtual and not participant.season_reward_settled:
                        reward_targets.append(
                            (
                                int(participant.manor_id),
                                int(participant.pk),
                                rank_idx,
                                int(participant.score),
                                str(participant.peak_tier_key or participant.tier_key or "youxia"),
                                int(participant.matches_played),
                            )
                        )
                if rank_dirty:
                    ArenaLadderParticipant.objects.bulk_update(rank_dirty, ["final_rank"], batch_size=200)

                season.status = ArenaLadderSeason.Status.SETTLED
                season.settled_at = current_time
                season.save(update_fields=["status", "settled_at"])

                next_number = season_number + 1
                starts_at, ends_at = _season_window_from_start(
                    current_time,
                    duration_days=int(rules["season"]["duration_days"]),
                )
                new_season = ArenaLadderSeason.objects.create(
                    season_number=next_number,
                    season_key=f"S{next_number}",
                    starts_at=starts_at,
                    ends_at=ends_at,
                    status=ArenaLadderSeason.Status.ACTIVE,
                    rules_snapshot=deepcopy(rules),
                )

                # 软重置所有旧赛季参与者进入新赛季：新分 = soft_reset_base + (旧分 - soft_reset_base) * soft_reset_ratio
                today = timezone.localdate(current_time)
                reset_rows: list[tuple[ArenaLadderParticipant, int]] = []
                for old_p in ordered_participants:
                    new_score = compute_soft_reset_score(int(old_p.score), rules=rules)
                    reset_rows.append((old_p, new_score))
                reset_rows.sort(key=lambda item: (-item[1], -int(item[0].score), int(item[0].id)))

                new_participants: list[ArenaLadderParticipant] = []
                for new_rank, (old_p, new_score) in enumerate(reset_rows, start=1):
                    new_tier = resolve_tier_for_score(new_score, rank=new_rank, rules=rules)
                    new_participants.append(
                        ArenaLadderParticipant(
                            season=new_season,
                            manor_id=old_p.manor_id,
                            score=new_score,
                            peak_score=new_score,
                            tier_key=str(new_tier["key"]),
                            peak_tier_key=str(new_tier["key"]),
                            is_virtual=old_p.is_virtual,
                            daily_date=today,
                        )
                    )
                    new_manor_ids.append(int(old_p.manor_id))
                if new_participants:
                    ArenaLadderParticipant.objects.bulk_create(new_participants, batch_size=200)

                settled_seasons += 1
            elif season.status == ArenaLadderSeason.Status.SETTLED:
                # 阶段 B 断点续发：已定榜赛季仅补发尚未结算的真实玩家，不重复软重置或创建新赛季
                unpaid_participants = list(
                    ArenaLadderParticipant.objects.filter(
                        season=season,
                        is_virtual=False,
                        season_reward_settled=False,
                    ).order_by("manor_id", "id")
                )
                for participant in unpaid_participants:
                    persisted_rank = (
                        int(participant.final_rank)
                        if participant.final_rank is not None
                        else compute_participant_rank(season, participant)
                    )
                    reward_targets.append(
                        (
                            int(participant.manor_id),
                            int(participant.pk),
                            persisted_rank,
                            int(participant.score),
                            str(participant.peak_tier_key or participant.tier_key or "youxia"),
                            int(participant.matches_played),
                        )
                    )
            else:
                continue

        for manor_id in new_manor_ids:
            invalidate_manor_ladder_tier_cache(manor_id)

        # 阶段 B：按 manor_id 升序逐玩家短事务发放赛季大奖（先锁 Manor 再锁 Participant，与对战锁序严格一致）
        reward_targets.sort(key=lambda item: item[0])
        for manor_id, participant_id, fallback_rank, _score, _peak_tier, _matches in reward_targets:
            with transaction.atomic():
                locked_manor = Manor.objects.select_for_update().filter(pk=manor_id).first()
                if locked_manor is None:
                    continue
                locked_p = ArenaLadderParticipant.objects.select_for_update().filter(pk=participant_id).first()
                if locked_p is None or locked_p.is_virtual or locked_p.season_reward_settled:
                    continue
                rank_idx = int(locked_p.final_rank) if locked_p.final_rank is not None else fallback_rank
                final_score = int(locked_p.score)
                peak_tier_key = str(locked_p.peak_tier_key or locked_p.tier_key or "youxia")
                matches_played = int(locked_p.matches_played)
                if matches_played <= 0:
                    locked_p.season_reward_settled = True
                    locked_p.save(update_fields=["season_reward_settled", "updated_at"])
                    continue

                peak_tier = get_tier_by_key(peak_tier_key, rules=rules)
                tier_bundle = tier_rewards_cfg.get(peak_tier_key) or {}
                rank_bundle = _find_season_rank_reward(rank_idx, rank_rewards_cfg) or {}
                merged = _merge_reward_bundles(tier_bundle, rank_bundle)

                coins = int(merged["arena_coins"])
                silver = int(merged["silver"])
                items_map = dict(merged["items"])
                if coins > 0:
                    credit_coins(locked_manor, coins, f"群雄逐鹿第 {season_number} 赛季冲刺大奖")

                attachments = _build_reward_attachments(
                    silver=silver,
                    items=items_map,
                    valid_item_keys=valid_item_keys,
                )
                reward_text = _format_reward_text(
                    arena_coins=coins,
                    silver=silver,
                    items=attachments.get("items") or {},
                    item_names=item_names,
                )
                rank_note = "（含额外冲榜奖励）" if rank_bundle else ""
                create_message(
                    locked_manor,
                    Message.Kind.REWARD,
                    title=f"群雄逐鹿第 {season_number} 赛季结算大奖",
                    body=(
                        f"群雄逐鹿第 {season_number} 赛季圆满收官！\n"
                        f"你本赛季最高达到「{peak_tier['name']}」段位，最终积分 {final_score}，全服排名第 {rank_idx} 名{rank_note}。\n"
                        f"赛季大奖：{reward_text}。\n"
                        f"新赛季积分已按赛季积分折算规则开启，再战江湖吧！"
                    ),
                    attachments=attachments or None,
                )
                locked_p.season_reward_settled = True
                locked_p.save(update_fields=["season_reward_settled", "updated_at"])
                rewarded_players += 1

    return {"settled_seasons": settled_seasons, "rewarded_players": rewarded_players}
