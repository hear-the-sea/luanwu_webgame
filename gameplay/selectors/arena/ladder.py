from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import Any

from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

from battle.view_helpers import load_avatar_map
from gameplay.models import ArenaLadderLineupSlot, ArenaLadderMatch, ArenaLadderParticipant, Manor
from gameplay.services.action_points import get_current_action_points
from gameplay.services.arena.ladder_core import (
    LADDER_TIER_CACHE_KEY_TEMPLATE,
    LADDER_TIER_CACHE_TTL,
    compute_ladder_score_deltas,
    compute_participant_rank,
    get_active_ladder_season,
)
from gameplay.services.arena.ladder_rules import (
    get_tier_by_key,
    get_unified_lineup_caps,
    load_arena_ladder_rules,
    resolve_match_caps,
)
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.arena.virtual_lineups import snapshot_power
from guests.models import Guest

logger = logging.getLogger(__name__)


def get_manor_ladder_official_title(manor: Manor) -> dict[str, Any]:
    """只读获取主页侧栏展示的官职：初始为「平民」，参与群雄逐鹿获得排位积分后显示对应段位。"""
    rules = load_arena_ladder_rules()
    min_prestige = int(rules["entry"]["min_prestige"])
    default_below = str(rules["entry"]["default_title_below_prestige"])
    if int(getattr(manor, "prestige", 0) or 0) < min_prestige:
        return {"label": default_below, "tier_key": "", "badge_tone": "neutral", "eligible": False}

    cache_key = LADDER_TIER_CACHE_KEY_TEMPLATE.format(manor_id=int(manor.pk))
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("label"):
            return dict(cached)
    except Exception:
        logger.debug("ladder tier cache.get failed for manor_id=%s", manor.pk, exc_info=True)

    season = get_active_ladder_season()
    row = (
        ArenaLadderParticipant.objects.filter(season=season, manor_id=manor.pk).values("tier_key", "score").first()
        if season is not None
        else None
    )
    if row is None or int(row.get("score") or 0) <= 0:
        payload = {
            "label": default_below,
            "tier_key": "",
            "badge_tone": "neutral",
            "eligible": True,
        }
    else:
        tier_key = str(row.get("tier_key") or "youxia")
        tier = get_tier_by_key(tier_key, rules=rules)
        payload = {
            "label": str(tier["name"]),
            "tier_key": str(tier["key"]),
            "badge_tone": str(tier["badge_tone"]),
            "eligible": True,
        }
    try:
        cache.set(cache_key, payload, timeout=LADDER_TIER_CACHE_TTL)
    except Exception:
        logger.debug("ladder tier cache.set failed for manor_id=%s", manor.pk, exc_info=True)
    return payload


def _bulk_participant_ranks(
    season,
    participants: list[ArenaLadderParticipant],
) -> dict[int, int]:
    """用单次条件聚合 COUNT 批量计算多名参赛者实时排名，消除天梯页 N+1 COUNT(*)。"""
    unique_participants: dict[int, ArenaLadderParticipant] = {}
    for p in participants:
        if p is not None and p.pk is not None:
            unique_participants[int(p.pk)] = p
    if not unique_participants:
        return {}
    if len(unique_participants) == 1:
        only_p = next(iter(unique_participants.values()))
        return {int(only_p.pk): compute_participant_rank(season, only_p)}
    aggregates = {
        f"r_{pid}": Count(
            "id",
            filter=(
                Q(score__gt=p.score)
                | Q(score=p.score, peak_score__gt=p.peak_score)
                | Q(score=p.score, peak_score=p.peak_score, id__lt=p.id)
            ),
        )
        for pid, p in unique_participants.items()
    }
    raw_counts = ArenaLadderParticipant.objects.filter(season=season).aggregate(**aggregates)
    return {pid: int(raw_counts.get(f"r_{pid}") or 0) + 1 for pid in unique_participants}


def _resolve_slot_avatar_url(
    slot: ArenaLadderLineupSlot,
    *,
    live_guest: Guest | None,
    avatar_map: dict[str, str],
) -> str:
    if live_guest is not None:
        url = live_guest.avatar_url
        if url:
            return url
    snap = slot.snapshot or {}
    stored = snap.get("avatar_url")
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    return avatar_map.get(str(snap.get("template_key") or ""), "")


def _serialize_lineup_side(
    manor_id: int,
    *,
    side: str,
    slots: list[ArenaLadderLineupSlot] | None = None,
    owned_guests_by_id: dict[int, Guest] | None = None,
    live_guest_metrics: dict[int, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    resolved_slots = (
        slots
        if slots is not None
        else list(
            ArenaLadderLineupSlot.objects.filter(manor_id=manor_id, side=side).order_by("team_no", "slot_order", "id")
        )
    )
    if owned_guests_by_id is None:
        raw_guest_ids = [int(s.guest_id) for s in resolved_slots if s.guest_id is not None]
        resolved_guests_by_id = (
            {
                int(g.pk): g
                for g in Guest.objects.filter(manor_id=manor_id, pk__in=raw_guest_ids).select_related("template")
            }
            if raw_guest_ids
            else {}
        )
    else:
        resolved_guests_by_id = owned_guests_by_id
    fallback_tpl_keys = {
        str((s.snapshot or {}).get("template_key") or "")
        for s in resolved_slots
        if (s.snapshot or {}).get("template_key")
        and (s.guest_id is None or int(s.guest_id) not in resolved_guests_by_id)
    }
    avatar_map = load_avatar_map(fallback_tpl_keys) if fallback_tpl_keys else {}

    team1: list[dict[str, Any]] = []
    team2: list[dict[str, Any]] = []
    invalidated_count = 0
    upgraded_count = 0
    total_power = 0

    for slot in resolved_slots:
        live_guest = resolved_guests_by_id.get(int(slot.guest_id)) if slot.guest_id is not None else None
        valid = live_guest is not None and bool(slot.snapshot)
        if not valid:
            invalidated_count += 1
        snap = slot.snapshot or {}
        snap_level = int(snap.get("level") or 1)
        if valid and live_guest_metrics is not None and slot.guest_id is not None:
            metrics = live_guest_metrics.get(int(slot.guest_id))
            if metrics is not None and (metrics[0] > snap_level or metrics[1] > int(slot.power)):
                upgraded_count += 1
        entry = {
            "slot_id": int(slot.pk),
            "guest_id": int(slot.guest_id) if slot.guest_id is not None else None,
            "original_guest_id": int(slot.original_guest_id),
            "display_name": str(snap.get("display_name") or "未知门客"),
            "rarity": str(snap.get("rarity") or "black"),
            "archetype": str(snap.get("archetype") or "military"),
            "level": snap_level,
            "power": int(slot.power),
            "avatar_url": _resolve_slot_avatar_url(slot, live_guest=live_guest, avatar_map=avatar_map),
            "valid": valid,
            "team_no": int(slot.team_no),
            "slot_order": int(slot.slot_order),
        }
        if valid:
            total_power += int(slot.power)
        if slot.team_no == 1:
            team1.append(entry)
        else:
            team2.append(entry)

    return {
        "team1": team1,
        "team2": team2,
        "team1_valid_count": sum(1 for item in team1 if item["valid"]),
        "team2_valid_count": sum(1 for item in team2 if item["valid"]),
        "valid_count": sum(1 for item in (*team1, *team2) if item["valid"]),
        "invalidated_count": invalidated_count,
        "upgraded_count": upgraded_count,
        "needs_sync": upgraded_count > 0,
        "total_power": total_power,
    }


def _bulk_defense_summaries(manor_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not manor_ids:
        return {}
    slots = list(
        ArenaLadderLineupSlot.objects.filter(
            manor_id__in=manor_ids,
            side=ArenaLadderLineupSlot.Side.DEFENSE,
        ).order_by("manor_id", "team_no", "slot_order", "id")
    )
    guest_ids = [int(s.guest_id) for s in slots if s.guest_id is not None]
    owned_by_pair = {
        (int(g.manor_id), int(g.pk)): g
        for g in Guest.objects.filter(manor_id__in=manor_ids, pk__in=guest_ids).select_related("template")
    }
    tpl_keys = {
        str((s.snapshot or {}).get("template_key") or "") for s in slots if (s.snapshot or {}).get("template_key")
    }
    avatar_map = load_avatar_map(tpl_keys) if tpl_keys else {}

    grouped: dict[int, dict[str, Any]] = {
        mid: {"team1": [], "team2": [], "total_power": 0, "valid_count": 0} for mid in manor_ids
    }
    for slot in slots:
        mid = int(slot.manor_id)
        live_guest = owned_by_pair.get((mid, int(slot.guest_id))) if slot.guest_id is not None else None
        if live_guest is None or not slot.snapshot:
            continue
        snap = slot.snapshot
        info = {
            "display_name": str(snap.get("display_name") or "门客"),
            "rarity": str(snap.get("rarity") or "black"),
            "level": int(snap.get("level") or 1),
            "power": int(slot.power),
            "avatar_url": _resolve_slot_avatar_url(slot, live_guest=live_guest, avatar_map=avatar_map),
        }
        bucket = grouped[mid]
        if slot.team_no == 1:
            bucket["team1"].append(info)
        else:
            bucket["team2"].append(info)
        bucket["total_power"] += int(slot.power)
        bucket["valid_count"] += 1
    return grouped


def build_ladder_page_context(manor: Manor, *, now: datetime | None = None) -> dict[str, Any]:
    """严格只读构建 /arena/ladder/ 页面上下文（GET 不写库）。"""
    rules = load_arena_ladder_rules()
    current_time = now or timezone.now()
    today = timezone.localdate(current_time)
    min_prestige = int(rules["entry"]["min_prestige"])
    eligible = int(getattr(manor, "prestige", 0) or 0) >= min_prestige

    season = get_active_ladder_season(now=current_time)
    participant = (
        ArenaLadderParticipant.objects.filter(season=season, manor=manor).first() if season is not None else None
    )

    my_score = int(participant.score) if participant else int(rules["season"]["initial_score"])
    my_tier_key = str(participant.tier_key) if participant else "youxia"
    my_tier = get_tier_by_key(my_tier_key, rules=rules)

    # 当日进度统计（跨日展示归零，只读不写库）
    if participant is not None and participant.daily_date == today:
        daily_used = int(participant.daily_challenges_used)
        daily_extra_buys = int(participant.daily_extra_buys)
        daily_refreshes = int(participant.daily_refreshes_used)
    else:
        daily_used = 0
        daily_extra_buys = 0
        daily_refreshes = 0

    local_day_start = timezone.make_aware(
        datetime.combine(today, time.min),
        timezone.get_current_timezone(),
    )
    # 精准读取今日进攻胜场（与日结口径完全一致；带 season 条件命中 arena_ladder_atk_hist_idx）
    daily_wins = (
        ArenaLadderMatch.objects.filter(
            season=season,
            attacker_manor=manor,
            attacker_won=True,
            created_at__gte=local_day_start,
        ).count()
        if eligible and season is not None
        else 0
    )

    free_limit = int(rules["entry"]["daily_free_challenges"])
    extra_costs: list[int] = list(rules["entry"]["extra_purchase_costs"])
    total_challenges_allowed = free_limit + daily_extra_buys
    remaining_challenges = max(0, total_challenges_allowed - daily_used)
    next_buy_cost = extra_costs[daily_extra_buys] if daily_extra_buys < len(extra_costs) else None
    free_refreshes_remaining = max(0, int(rules["entry"]["daily_free_refreshes"]) - daily_refreshes)

    # 候选 4 名对手（按配置上限截断，兼容旧候选缓存）
    candidate_limit = int(rules["entry"]["candidate_count"])
    candidates_payload: list[dict[str, Any]] = []
    cand_ids = (
        [int(mid) for mid in participant.candidate_manor_ids[:candidate_limit]]
        if (season is not None and participant is not None and participant.candidate_manor_ids)
        else []
    )
    cand_participants = (
        {
            int(p.manor_id): p
            for p in ArenaLadderParticipant.objects.filter(season=season, manor_id__in=cand_ids).select_related(
                "manor", "manor__user"
            )
        }
        if (season is not None and cand_ids)
        else {}
    )
    ranks_by_participant_id = (
        _bulk_participant_ranks(season, [participant, *cand_participants.values()])
        if (season is not None and participant is not None)
        else {}
    )
    my_rank = ranks_by_participant_id.get(int(participant.pk)) if participant is not None else None
    if season is not None and participant is not None and cand_ids:
        defense_map = _bulk_defense_summaries(list(cand_participants.keys()))
        same_day_counts = dict(
            ArenaLadderMatch.objects.filter(
                season=season,
                attacker_manor=manor,
                defender_manor_id__in=cand_ids,
                is_revenge=False,
                created_at__gte=local_day_start,
            )
            .values("defender_manor_id")
            .annotate(c=Count("id"))
            .values_list("defender_manor_id", "c")
        )
        same_opp_limit = int(rules["entry"]["daily_same_opponent_limit"])

        for mid in cand_ids:
            cp = cand_participants.get(mid)
            if cp is None:
                continue
            ctier = get_tier_by_key(str(cp.tier_key), rules=rules)
            hide_lineup = bool(ctier.get("hide_lineup", False))
            match_guest_cap, match_team_cap = resolve_match_caps(my_tier_key, str(cp.tier_key), rules=rules)
            def_summary = defense_map.get(mid, {"team1": [], "team2": [], "total_power": 0, "valid_count": 0})
            if hide_lineup:
                eff_t1: list[dict[str, Any]] = []
                eff_t2: list[dict[str, Any]] = []
                eff_power: int | None = None
                eff_valid_count: int | None = None
            else:
                cap_total = max(1, int(match_guest_cap))
                cap_team = max(1, min(cap_total, int(match_team_cap)))
                eff_t1 = list(def_summary["team1"][:cap_team])
                remaining_cap = max(0, cap_total - len(eff_t1))
                eff_t2 = list(def_summary["team2"][: min(remaining_cap, cap_team)])
                if not eff_t1 and eff_t2:
                    eff_t1 = eff_t2[:cap_team]
                    eff_t2 = []
                eff_power = sum(int(item["power"]) for item in eff_t1) + sum(int(item["power"]) for item in eff_t2)
                eff_valid_count = len(eff_t1) + len(eff_t2)
            used_against = int(same_day_counts.get(mid, 0))
            opp_rank = ranks_by_participant_id.get(int(cp.pk)) or compute_participant_rank(season, cp)
            win_score_gain, _, _ = compute_ladder_score_deltas(
                attacker_won=True,
                attacker_score=my_score,
                defender_score=int(cp.score),
                attacker_rank=int(my_rank or opp_rank),
                defender_rank=opp_rank,
                attacker_tier_key=my_tier_key,
                attacker_streak_after=int(participant.win_streak) + 1,
                is_revenge=False,
                defender_daily_loss_so_far=0,
                defender_daily_win_score_so_far=0,
                defender_daily_win_coins_so_far=0,
                rules=rules,
            )
            candidates_payload.append(
                {
                    "manor_id": mid,
                    "display_name": cp.manor.display_name,
                    "score": int(cp.score),
                    "rank": opp_rank,
                    "win_score_gain": int(win_score_gain),
                    "tier_key": str(ctier["key"]),
                    "tier_name": str(ctier["name"]),
                    "badge_tone": str(ctier["badge_tone"]),
                    "hide_lineup": hide_lineup,
                    "match_guest_cap": match_guest_cap,
                    "match_team_cap": match_team_cap,
                    "defense_team1": eff_t1,
                    "defense_team2": eff_t2,
                    "defense_power": eff_power,
                    "defense_valid_count": eff_valid_count,
                    "today_challenged": used_against,
                    "can_challenge_more": used_against < same_opp_limit,
                }
            )

    # 攻防阵容与庄园全部可编排门客（合并一次查询并复用门客映射，避免同页重复查表）
    owned_guests = list(
        Guest.objects.filter(manor=manor)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .order_by("-level", "id")
    )
    owned_guests_by_id = {int(g.pk): g for g in owned_guests}
    owned_guests_payload: list[dict[str, Any]] = []
    live_guest_metrics: dict[int, tuple[int, int]] = {}
    for g in owned_guests:
        snap = build_entry_guest_snapshot(g, use_prefetched_skills=True)
        live_power = int(snapshot_power(snap, formula_version=2))
        live_level = int(g.level)
        live_guest_metrics[int(g.pk)] = (live_level, live_power)
        owned_guests_payload.append(
            {
                "id": int(g.pk),
                "display_name": str(g.display_name),
                "rarity": str(g.rarity),
                "level": live_level,
                "power": live_power,
                "avatar_url": str(g.avatar_url or ""),
            }
        )
    owned_guests_payload.sort(key=lambda item: (-int(item["power"]), -int(item["level"]), int(item["id"])))

    all_lineup_slots = list(
        ArenaLadderLineupSlot.objects.filter(manor_id=int(manor.pk)).order_by("team_no", "slot_order", "id")
    )
    attack_slots = [slot for slot in all_lineup_slots if slot.side == ArenaLadderLineupSlot.Side.ATTACK]
    defense_slots = [slot for slot in all_lineup_slots if slot.side == ArenaLadderLineupSlot.Side.DEFENSE]
    attack_lineup = _serialize_lineup_side(
        int(manor.pk),
        side=ArenaLadderLineupSlot.Side.ATTACK,
        slots=attack_slots,
        owned_guests_by_id=owned_guests_by_id,
        live_guest_metrics=live_guest_metrics,
    )
    defense_lineup = _serialize_lineup_side(
        int(manor.pk),
        side=ArenaLadderLineupSlot.Side.DEFENSE,
        slots=defense_slots,
        owned_guests_by_id=owned_guests_by_id,
        live_guest_metrics=live_guest_metrics,
    )

    # 最近对战与可复仇防守记录（独立查询防守战败记录，避免被 25 场进攻记录挤出复仇窗口）
    recent_matches: list[dict[str, Any]] = []
    revenge_records: list[dict[str, Any]] = []
    if season is not None:
        revenge_cutoff = current_time - timedelta(hours=int(rules["entry"]["revenge_window_hours"]))
        recent_match_rows = list(
            ArenaLadderMatch.objects.filter(season=season)
            .filter(Q(attacker_manor=manor) | Q(defender_manor=manor))
            .select_related("attacker_manor__user", "defender_manor__user")
            .order_by("-created_at", "-id")[:25]
        )
        defense_loss_rows = list(
            ArenaLadderMatch.objects.filter(
                season=season,
                defender_manor=manor,
                attacker_won=True,
                created_at__gte=revenge_cutoff,
            )
            .select_related("attacker_manor__user", "defender_manor__user")
            .order_by("-created_at", "-id")[:25]
        )
        all_match_ids = list({int(m.pk) for m in recent_match_rows} | {int(m.pk) for m in defense_loss_rows})
        already_revenged_ids = set(
            ArenaLadderMatch.objects.filter(
                season=season,
                revenge_of_id__in=all_match_ids,
            ).values_list("revenge_of_id", flat=True)
        )

        def _serialize_ladder_match(match: ArenaLadderMatch) -> dict[str, Any]:
            is_attacker = int(match.attacker_manor_id) == int(manor.pk)
            won = bool(match.attacker_won) if is_attacker else (not bool(match.attacker_won))
            delta = int(match.attacker_score_delta) if is_attacker else int(match.defender_score_delta)
            opponent = match.defender_manor if is_attacker else match.attacker_manor
            can_revenge = (
                (not is_attacker)
                and bool(match.attacker_won)
                and match.created_at >= revenge_cutoff
                and int(match.pk) not in already_revenged_ids
            )
            return {
                "id": int(match.pk),
                "is_attacker": is_attacker,
                "is_revenge": bool(match.is_revenge),
                "opponent_manor_id": int(opponent.pk),
                "opponent_name": opponent.display_name,
                "won": won,
                "score_delta": delta,
                "defender_coins_gained": int(match.defender_coins_gained) if not is_attacker else 0,
                "bouts": list(match.bouts_summary or []),
                "can_revenge": can_revenge,
                "already_revenged": int(match.pk) in already_revenged_ids,
                "created_at": match.created_at,
            }

        recent_matches = [_serialize_ladder_match(match) for match in recent_match_rows]
        revenge_records = [_serialize_ladder_match(match) for match in defense_loss_rows]

    # 全服 Top 10 排行榜（展示前 10 名）
    leaderboard: list[dict[str, Any]] = []
    if season is not None:
        top_rows = list(
            ArenaLadderParticipant.objects.filter(season=season)
            .select_related("manor__user")
            .order_by("-score", "-peak_score", "id")[:10]
        )
        for idx, p in enumerate(top_rows, start=1):
            ptier = get_tier_by_key(str(p.tier_key), rules=rules)
            leaderboard.append(
                {
                    "rank": idx,
                    "manor_id": int(p.manor_id),
                    "display_name": p.manor.display_name,
                    "score": int(p.score),
                    "tier_key": str(ptier["key"]),
                    "tier_name": str(ptier["name"]),
                    "badge_tone": str(ptier["badge_tone"]),
                    "wins": int(p.wins),
                    "matches_played": int(p.matches_played),
                    "is_self": int(p.manor_id) == int(manor.pk),
                }
            )

    from gameplay.utils.template_loader import resolve_item_display_names_by_keys

    daily_reward_cfg = rules["daily_rewards"]["tiers"].get(my_tier_key) or {}
    season_tier_rewards_cfg: dict[str, dict[str, Any]] = rules["season_rewards"]["tier_rewards"]
    season_rank_rewards_cfg: list[dict[str, Any]] = rules["season_rewards"]["rank_rewards"]

    all_reward_item_keys: set[str] = set()
    for t_cfg in rules["daily_rewards"]["tiers"].values():
        all_reward_item_keys.update((t_cfg.get("items") or {}).keys())
    for s_cfg in season_tier_rewards_cfg.values():
        all_reward_item_keys.update((s_cfg.get("items") or {}).keys())
    for r_cfg in season_rank_rewards_cfg:
        all_reward_item_keys.update((r_cfg.get("items") or {}).keys())
    item_display_names = resolve_item_display_names_by_keys(all_reward_item_keys) if all_reward_item_keys else {}

    def _format_reward_items(bundle: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"key": str(k), "name": item_display_names.get(str(k), str(k)), "quantity": int(q)}
            for k, q in (bundle.get("items") or {}).items()
            if int(q or 0) > 0
        ]

    tiers_display = []
    for tier in rules["tiers"]:
        bundle = rules["daily_rewards"]["tiers"].get(tier["key"]) or {}
        season_bundle = season_tier_rewards_cfg.get(tier["key"]) or {}
        tiers_display.append(
            {
                **tier,
                "daily_arena_coins": int(bundle.get("arena_coins") or 0),
                "daily_silver": int(bundle.get("silver") or 0),
                "daily_items": _format_reward_items(bundle),
                "season_arena_coins": int(season_bundle.get("arena_coins") or 0),
                "season_silver": int(season_bundle.get("silver") or 0),
                "season_items": _format_reward_items(season_bundle),
            }
        )

    season_rank_rewards = []
    for entry in season_rank_rewards_cfg:
        min_r = int(entry["min_rank"])
        max_r = int(entry["max_rank"])
        label = f"第 {min_r} 名" if min_r == max_r else f"第 {min_r}-{max_r} 名"
        season_rank_rewards.append(
            {
                "label": label,
                "arena_coins": int(entry.get("arena_coins") or 0),
                "silver": int(entry.get("silver") or 0),
                "items": _format_reward_items(entry),
            }
        )

    daily_reward_preview = {
        "arena_coins": int(daily_reward_cfg.get("arena_coins") or 0),
        "silver": int(daily_reward_cfg.get("silver") or 0),
        "items": _format_reward_items(daily_reward_cfg),
    }

    my_max_guests, my_max_per_team = get_unified_lineup_caps(rules=rules)
    attack_lineup_over_cap = bool(
        attack_lineup["valid_count"] > my_max_guests
        or attack_lineup["team1_valid_count"] > my_max_per_team
        or attack_lineup["team2_valid_count"] > my_max_per_team
    )
    defense_lineup_over_cap = bool(
        defense_lineup["valid_count"] > my_max_guests
        or defense_lineup["team1_valid_count"] > my_max_per_team
        or defense_lineup["team2_valid_count"] > my_max_per_team
    )
    my_official_title = str(my_tier["name"]) if (eligible and participant is not None and my_score > 0) else "平民"

    return {
        "eligible": eligible,
        "min_prestige": min_prestige,
        "rules": rules,
        "season": season,
        "participant": participant,
        "my_score": my_score,
        "my_rank": my_rank,
        "my_tier": my_tier,
        "my_official_title": my_official_title,
        "lineup_max_guests": my_max_guests,
        "lineup_max_per_team": my_max_per_team,
        "my_peak_tier": get_tier_by_key(str(participant.peak_tier_key), rules=rules) if participant else my_tier,
        "current_action_points": get_current_action_points(manor, now=current_time),
        "action_point_cost": int(rules["entry"]["action_point_cost"]),
        "daily_wins": daily_wins,
        "min_daily_wins": int(rules["daily_rewards"]["min_daily_wins"]),
        "daily_used": daily_used,
        "total_challenges_allowed": total_challenges_allowed,
        "remaining_challenges": remaining_challenges,
        "next_buy_cost": next_buy_cost,
        "free_refreshes_remaining": free_refreshes_remaining,
        "refresh_silver_cost": int(rules["entry"]["refresh_silver_cost"]),
        "daily_reward_preview": daily_reward_preview,
        "candidates": candidates_payload,
        "attack_lineup": attack_lineup,
        "defense_lineup": defense_lineup,
        "attack_lineup_over_cap": attack_lineup_over_cap,
        "defense_lineup_over_cap": defense_lineup_over_cap,
        "owned_guests": owned_guests_payload,
        "recent_matches": recent_matches,
        "revenge_records": revenge_records[:15],
        "leaderboard": leaderboard,
        "tiers": tiers_display,
        "season_rank_rewards": season_rank_rewards,
    }
