from __future__ import annotations

import logging
import math
import random
from collections.abc import Iterable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from battle.execution import BattleOptions, prepare_snapshot_battle_teams
from battle.models import BattleReport
from battle.services import simulate_report
from core.exceptions import GameError
from core.utils.db_locks import self_lock_targets
from gameplay.models import (
    ArenaLadderLineupSlot,
    ArenaLadderMatch,
    ArenaLadderParticipant,
    ArenaLadderSeason,
    Manor,
    ResourceEvent,
)
from gameplay.services.action_points import consume_action_points, get_current_action_points
from gameplay.services.arena.helpers import credit_coins
from gameplay.services.arena.match_helpers import resolve_report_winner
from gameplay.services.arena.snapshots import ArenaGuestSnapshotProxy, build_entry_guest_snapshot
from gameplay.services.arena.virtual_lineups import snapshot_power
from gameplay.services.resources import log_resource_gain, spend_resources_locked
from guests.guest_rules import compute_defense_debuffed_max_hp
from guests.models import Guest

from .ladder_rules import (
    get_tier_by_key,
    get_unified_lineup_caps,
    load_arena_ladder_rules,
    resolve_match_caps,
    resolve_tier_for_score,
    tier_order,
)

logger = logging.getLogger(__name__)

LADDER_TIER_CACHE_KEY_TEMPLATE = "arena_ladder:manor_tier:v3:{manor_id}"
LADDER_TIER_CACHE_TTL = 300


class ArenaLadderError(GameError):
    error_code = "ARENA_LADDER_ERROR"


def invalidate_manor_ladder_tier_cache(manor_id: int | None) -> None:
    if not manor_id:
        return
    cache_key = LADDER_TIER_CACHE_KEY_TEMPLATE.format(manor_id=int(manor_id))

    def _delete() -> None:
        try:
            cache.delete(cache_key)
        except Exception:
            logger.debug("ignore ladder tier cache invalidation failure for manor_id=%s", manor_id, exc_info=True)

    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(_delete, robust=True)
    else:
        _delete()


def get_active_ladder_season(*, now: datetime | None = None) -> ArenaLadderSeason | None:
    """只读获取当前进行中的排位赛季（GET 路径不得隐式写库）。"""
    return (
        ArenaLadderSeason.objects.filter(status=ArenaLadderSeason.Status.ACTIVE)
        .order_by("-season_number", "-id")
        .first()
    )


def _season_window_from_start(start_time: datetime, *, duration_days: int) -> tuple[datetime, datetime]:
    local_start = timezone.localtime(start_time)
    start_midnight = timezone.make_aware(
        datetime.combine(local_start.date(), time.min),
        timezone.get_current_timezone(),
    )
    ends_at = start_midnight + timedelta(days=max(1, int(duration_days)))
    return start_midnight, ends_at


@transaction.atomic
def get_or_create_active_ladder_season(*, now: datetime | None = None, lock: bool = False) -> ArenaLadderSeason:
    """写路径获取或初始化当前活跃的 45 天排位赛季；常规调用免锁读活跃赛季避免单行串行争用。"""
    current_time = now or timezone.now()
    existing_qs = ArenaLadderSeason.objects.filter(status=ArenaLadderSeason.Status.ACTIVE).order_by(
        "-season_number", "-id"
    )
    if lock:
        existing_qs = existing_qs.select_for_update()
    existing = existing_qs.first()
    if existing is not None:
        return existing

    rules = load_arena_ladder_rules()
    latest = ArenaLadderSeason.objects.select_for_update().order_by("-season_number", "-id").first()
    next_number = 1 if latest is None else int(latest.season_number) + 1
    starts_at, ends_at = _season_window_from_start(
        current_time,
        duration_days=int(rules["season"]["duration_days"]),
    )
    try:
        with transaction.atomic():
            return ArenaLadderSeason.objects.create(
                season_number=next_number,
                season_key=f"S{next_number}",
                starts_at=starts_at,
                ends_at=ends_at,
                status=ArenaLadderSeason.Status.ACTIVE,
                rules_snapshot=deepcopy(rules),
            )
    except IntegrityError:
        season = (
            ArenaLadderSeason.objects.filter(status=ArenaLadderSeason.Status.ACTIVE)
            .order_by("-season_number", "-id")
            .first()
        )
        if season is not None:
            return season
        raise


def ensure_ladder_eligible(manor: Manor, *, rules: dict[str, Any] | None = None) -> None:
    resolved = rules or load_arena_ladder_rules()
    min_prestige = int(resolved["entry"]["min_prestige"])
    if int(getattr(manor, "prestige", 0) or 0) < min_prestige:
        raise ArenaLadderError(f"需要庄园声望达到 {min_prestige} 方可进入群雄逐鹿排位赛")


def _reset_participant_daily_counters_if_needed(
    participant: ArenaLadderParticipant,
    *,
    today: date,
) -> list[str]:
    if participant.daily_date is not None and participant.daily_date >= today:
        return []
    participant.daily_date = today
    participant.daily_challenges_used = 0
    participant.daily_wins = 0
    participant.daily_extra_buys = 0
    participant.daily_refreshes_used = 0
    participant.daily_defense_count = 0
    participant.daily_defense_score_loss = 0
    participant.daily_defense_score_gain = 0
    participant.daily_defense_coins = 0
    return [
        "daily_date",
        "daily_challenges_used",
        "daily_wins",
        "daily_extra_buys",
        "daily_refreshes_used",
        "daily_defense_count",
        "daily_defense_score_loss",
        "daily_defense_score_gain",
        "daily_defense_coins",
    ]


def compute_participant_rank(season: ArenaLadderSeason, participant: ArenaLadderParticipant) -> int:
    """单次索引 COUNT 计算本赛季全服实时排名（含虚拟玩家）。"""
    higher = ArenaLadderParticipant.objects.filter(season=season).filter(
        Q(score__gt=participant.score)
        | Q(score=participant.score, peak_score__gt=participant.peak_score)
        | Q(score=participant.score, peak_score=participant.peak_score, id__lt=participant.id)
    )
    return int(higher.count()) + 1


def get_or_create_participant_locked(
    season: ArenaLadderSeason,
    manor: Manor,
    *,
    now: datetime | None = None,
    is_virtual: bool | None = None,
    initial_score: int | None = None,
    rules: dict[str, Any] | None = None,
) -> ArenaLadderParticipant:
    resolved = rules or load_arena_ladder_rules()
    current_time = now or timezone.now()
    today = timezone.localdate(current_time)

    participant = ArenaLadderParticipant.objects.select_for_update().filter(season=season, manor=manor).first()
    if participant is None:
        from gameplay.services.virtual_player_core.selectors import is_bot_manor

        resolved_virtual = bool(is_virtual) if is_virtual is not None else is_bot_manor(manor)
        score = int(initial_score) if initial_score is not None else int(resolved["season"]["initial_score"])
        tier = resolve_tier_for_score(score, rank=None, rules=resolved)
        try:
            with transaction.atomic():
                participant = ArenaLadderParticipant.objects.create(
                    season=season,
                    manor=manor,
                    score=score,
                    peak_score=score,
                    tier_key=str(tier["key"]),
                    peak_tier_key=str(tier["key"]),
                    is_virtual=resolved_virtual,
                    daily_date=today,
                )
            invalidate_manor_ladder_tier_cache(manor.pk)
            return participant
        except IntegrityError:
            participant = ArenaLadderParticipant.objects.select_for_update().get(season=season, manor=manor)

    dirty_fields = _reset_participant_daily_counters_if_needed(participant, today=today)
    if dirty_fields:
        participant.save(update_fields=[*dirty_fields, "updated_at"])
    return participant


def sync_participant_tier_locked(
    season: ArenaLadderSeason,
    participant: ArenaLadderParticipant,
    *,
    rank: int | None = None,
    allow_shield: bool = True,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按最新积分与排名同步段位、历史最高段位及晋级保级护盾。"""
    resolved = rules or load_arena_ladder_rules()
    effective_rank = rank if rank is not None else compute_participant_rank(season, participant)
    old_tier_key = str(participant.tier_key or "youxia")
    old_order = tier_order(old_tier_key, rules=resolved)

    computed_tier = resolve_tier_for_score(int(participant.score), rank=effective_rank, rules=resolved)
    new_tier_key = str(computed_tier["key"])
    new_order = int(computed_tier["order"])

    update_fields: list[str] = []
    if int(participant.score) > int(participant.peak_score):
        participant.peak_score = int(participant.score)
        update_fields.append("peak_score")

    if new_order > old_order:
        participant.tier_key = new_tier_key
        participant.promotion_shield_remaining = int(resolved["scoring"]["promotion_shield_matches"])
        update_fields.extend(["tier_key", "promotion_shield_remaining"])
    elif new_order < old_order:
        if int(participant.promotion_shield_remaining) > 0:
            if allow_shield:
                participant.promotion_shield_remaining = int(participant.promotion_shield_remaining) - 1
                update_fields.append("promotion_shield_remaining")
            # 非结算预检同步（allow_shield=False）亦尊重剩余晋级护盾，绝不提前剥夺护盾强行降段
            computed_tier = get_tier_by_key(old_tier_key, rules=resolved)
            new_tier_key = old_tier_key
        else:
            participant.tier_key = new_tier_key
            update_fields.append("tier_key")

    if tier_order(new_tier_key, rules=resolved) > tier_order(
        str(participant.peak_tier_key or "youxia"), rules=resolved
    ):
        participant.peak_tier_key = new_tier_key
        update_fields.append("peak_tier_key")

    if update_fields:
        participant.save(update_fields=[*dict.fromkeys(update_fields), "updated_at"])
        invalidate_manor_ladder_tier_cache(participant.manor_id)
    return computed_tier


def reconcile_wending_tier_boundary(
    season: ArenaLadderSeason,
    *,
    rules: dict[str, Any] | None = None,
) -> int:
    """校准高分段（≥2500 分或曾处于问鼎）的 Top 50 边界，避免被挤出第 50 名后官职/段位缓存滞后。"""
    resolved = rules or load_arena_ladder_rules()
    wending_tier = get_tier_by_key("wending", rules=resolved)
    min_score = int(wending_tier.get("min_score") or 2500)
    max_rank = int(wending_tier.get("max_rank") or 50)

    with transaction.atomic():
        candidates = list(
            ArenaLadderParticipant.objects.select_for_update()
            .filter(season=season)
            .filter(Q(score__gte=min_score) | Q(tier_key="wending"))
            .order_by("id")
        )
        if not candidates:
            return 0
        candidates.sort(key=lambda p: (-int(p.score), -int(p.peak_score), int(p.id)))

        now_ts = timezone.now()
        dirty_participants: list[ArenaLadderParticipant] = []
        for idx, p in enumerate(candidates, start=1):
            # 只要按全局分排序：分 >= min_score 的必然排在所有 < min_score 之前，所以 idx 即其真实全服排名
            effective_rank = idx if int(p.score) >= min_score else max_rank + 1
            expected = resolve_tier_for_score(int(p.score), rank=effective_rank, rules=resolved)
            expected_key = str(expected["key"])
            old_tier_key = str(p.tier_key or "youxia")
            if str(p.tier_key) == "wending" and expected_key != "wending" and int(p.promotion_shield_remaining) > 0:
                # 晋级护盾仅在主动进攻战败时消耗；排名/边界校准持有护盾时仅保留藩王段位而不扣盾。
                continue
            changed_row = False
            if str(p.tier_key) != expected_key:
                p.tier_key = expected_key
                if expected_key == "wending" and tier_order(expected_key, rules=resolved) > tier_order(
                    old_tier_key, rules=resolved
                ):
                    p.promotion_shield_remaining = int(resolved["scoring"]["promotion_shield_matches"])
                changed_row = True
            if tier_order(expected_key, rules=resolved) > tier_order(str(p.peak_tier_key or "youxia"), rules=resolved):
                p.peak_tier_key = expected_key
                changed_row = True
            if changed_row:
                p.updated_at = now_ts
                dirty_participants.append(p)
        if dirty_participants:
            ArenaLadderParticipant.objects.bulk_update(
                dirty_participants,
                ["tier_key", "peak_tier_key", "promotion_shield_remaining", "updated_at"],
                batch_size=100,
            )
            for p in dirty_participants:
                invalidate_manor_ladder_tier_cache(p.manor_id)
        return len(dirty_participants)


def _parse_guest_id_list(raw_ids: Iterable[int | str]) -> list[int]:
    ids: list[int] = []
    for raw in raw_ids:
        if isinstance(raw, bool):
            raise ArenaLadderError("门客选择参数无效")
        try:
            gid = int(raw)
        except (TypeError, ValueError) as exc:
            raise ArenaLadderError("门客选择参数无效") from exc
        if gid <= 0:
            raise ArenaLadderError("门客选择参数无效")
        ids.append(gid)
    return ids


def _resolve_manor_lineup_caps(
    manor: Manor,
    *,
    rules: dict[str, Any],
    enforce_tier_caps: bool = True,
) -> tuple[str, int, int]:
    """解析庄园保存阵容时应遵守的统一 (段位前缀, 总人数上限, 单队人数上限)。"""
    del manor, enforce_tier_caps
    max_total, max_per_team = get_unified_lineup_caps(rules=rules)
    return ("", max_total, max_per_team)


@transaction.atomic
def save_ladder_lineup(
    manor: Manor,
    *,
    side: str,
    team1_guest_ids: Iterable[int | str],
    team2_guest_ids: Iterable[int | str],
    skip_prestige_check: bool = False,
    auto_init_empty_defense: bool = False,
) -> dict[str, Any]:
    """整阵原子保存进攻/防守双队门客快照（一次性对全部所选门客实时拍照，杜绝装备复刻漏洞）。"""
    rules = load_arena_ladder_rules()
    if side not in {ArenaLadderLineupSlot.Side.ATTACK, ArenaLadderLineupSlot.Side.DEFENSE}:
        raise ArenaLadderError("无效的阵容方向")

    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    if not skip_prestige_check:
        ensure_ladder_eligible(locked_manor, rules=rules)

    t1_ids = _parse_guest_id_list(team1_guest_ids)
    t2_ids = _parse_guest_id_list(team2_guest_ids)
    all_ids = [*t1_ids, *t2_ids]
    tier_name, max_total, max_per_team = _resolve_manor_lineup_caps(
        locked_manor,
        rules=rules,
        enforce_tier_caps=not skip_prestige_check,
    )

    if not all_ids:
        raise ArenaLadderError("请至少选择 1 名门客上阵")
    if len(all_ids) != len(set(all_ids)):
        raise ArenaLadderError("一队与二队中不能重复选择同一门客")
    if len(all_ids) == 1 and not t1_ids:
        t1_ids = list(t2_ids)
        t2_ids = []
    if len(all_ids) > max_total:
        if tier_name:
            raise ArenaLadderError(f"当前「{tier_name}」段位最多选择 {max_total} 名门客")
        raise ArenaLadderError(f"最多选择 {max_total} 名门客")
    if len(t1_ids) > max_per_team or len(t2_ids) > max_per_team:
        if tier_name:
            raise ArenaLadderError(f"当前「{tier_name}」段位单队最多上阵 {max_per_team} 名门客")
        raise ArenaLadderError(f"单队最多上阵 {max_per_team} 名门客")
    if len(all_ids) >= 2 and (not t1_ids or not t2_ids):
        raise ArenaLadderError("上阵 2 名及以上门客时，一队和二队均需至少安排 1 名门客")

    locked_guests = list(
        Guest.objects.select_for_update(of=self_lock_targets())
        .filter(manor=locked_manor, pk__in=all_ids)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .order_by("id")
    )
    guests_by_id = {int(g.pk): g for g in locked_guests}
    if len(guests_by_id) != len(all_ids):
        raise ArenaLadderError("所选门客不存在或已不属于当前庄园")

    had_valid_attack_before = (
        ArenaLadderLineupSlot.objects.filter(
            manor=locked_manor,
            side=ArenaLadderLineupSlot.Side.ATTACK,
            guest__isnull=False,
            guest__manor=locked_manor,
        ).exists()
        if side == ArenaLadderLineupSlot.Side.ATTACK
        else True
    )

    ArenaLadderLineupSlot.objects.filter(manor=locked_manor, side=side).delete()

    slots_to_create: list[ArenaLadderLineupSlot] = []
    team1_power = 0
    team2_power = 0
    for team_no, ids in ((1, t1_ids), (2, t2_ids)):
        for order_idx, gid in enumerate(ids):
            guest = guests_by_id[gid]
            snap = build_entry_guest_snapshot(guest, use_prefetched_skills=True)
            snap["guest_id"] = int(guest.pk)
            snap["current_hp"] = int(snap["max_hp"])
            pwr = int(snapshot_power(snap, formula_version=2))
            if team_no == 1:
                team1_power += pwr
            else:
                team2_power += pwr
            slots_to_create.append(
                ArenaLadderLineupSlot(
                    manor=locked_manor,
                    side=side,
                    team_no=team_no,
                    slot_order=order_idx,
                    guest=guest,
                    original_guest_id=int(guest.pk),
                    snapshot=snap,
                    power=pwr,
                )
            )
    ArenaLadderLineupSlot.objects.bulk_create(slots_to_create)

    auto_initialized_defense = False
    if auto_init_empty_defense and side == ArenaLadderLineupSlot.Side.ATTACK:
        has_valid_defense = ArenaLadderLineupSlot.objects.filter(
            manor=locked_manor,
            side=ArenaLadderLineupSlot.Side.DEFENSE,
            guest__isnull=False,
            guest__manor=locked_manor,
        ).exists()
        if not has_valid_defense:
            ArenaLadderLineupSlot.objects.filter(
                manor=locked_manor,
                side=ArenaLadderLineupSlot.Side.DEFENSE,
            ).delete()
            defense_clones = [
                ArenaLadderLineupSlot(
                    manor=locked_manor,
                    side=ArenaLadderLineupSlot.Side.DEFENSE,
                    team_no=slot.team_no,
                    slot_order=slot.slot_order,
                    guest=slot.guest,
                    original_guest_id=slot.original_guest_id,
                    snapshot=deepcopy(slot.snapshot),
                    power=slot.power,
                )
                for slot in slots_to_create
            ]
            ArenaLadderLineupSlot.objects.bulk_create(defense_clones)
            auto_initialized_defense = True

    return {
        "side": side,
        "team1_count": len(t1_ids),
        "team2_count": len(t2_ids),
        "total_count": len(all_ids),
        "team1_power": team1_power,
        "team2_power": team2_power,
        "total_power": team1_power + team2_power,
        "auto_initialized_defense": auto_initialized_defense,
        "first_attack_setup": side == ArenaLadderLineupSlot.Side.ATTACK and not had_valid_attack_before,
    }


@transaction.atomic
def refresh_ladder_lineup_snapshots(
    manor: Manor,
    *,
    side: str,
    skip_prestige_check: bool = False,
) -> dict[str, Any]:
    """用当前有效门客的最新实时属性整阵重拍快照（自动剔除已失去的失效槽位）。"""
    if side not in {ArenaLadderLineupSlot.Side.ATTACK, ArenaLadderLineupSlot.Side.DEFENSE}:
        raise ArenaLadderError("无效的阵容方向")
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    existing = list(
        ArenaLadderLineupSlot.objects.filter(manor=locked_manor, side=side).order_by("team_no", "slot_order", "id")
    )
    if not existing:
        raise ArenaLadderError("当前尚未配置阵容，无法同步属性")

    candidate_ids = [int(s.guest_id) for s in existing if s.guest_id is not None]
    owned_ids = set(Guest.objects.filter(manor=locked_manor, pk__in=candidate_ids).values_list("id", flat=True))
    t1 = [int(s.guest_id) for s in existing if s.team_no == 1 and s.guest_id is not None and s.guest_id in owned_ids]
    t2 = [int(s.guest_id) for s in existing if s.team_no == 2 and s.guest_id is not None and s.guest_id in owned_ids]
    if not t1 and not t2:
        raise ArenaLadderError("当前阵容中的门客均已失效，请重新布阵")
    # 若段位回落导致历史快照超出当前段位上限，按顺序安全截断保留精锐再重拍
    rules = load_arena_ladder_rules()
    _, cap_total, cap_team = _resolve_manor_lineup_caps(
        manor,
        rules=rules,
        enforce_tier_caps=not skip_prestige_check,
    )
    t1 = t1[:cap_team]
    t2 = t2[: min(cap_team, max(0, cap_total - len(t1)))]
    if not t1 and t2:
        t1 = t2[:cap_team]
        t2 = []
    if len(t1) + len(t2) >= 2:
        if not t1:
            t1.append(t2.pop(0))
        elif not t2:
            t2.append(t1.pop())
    return save_ladder_lineup(
        manor,
        side=side,
        team1_guest_ids=t1,
        team2_guest_ids=t2,
        skip_prestige_check=skip_prestige_check,
    )


def load_effective_lineup_teams(
    manor_id: int,
    *,
    side: str,
    max_guests: int,
    max_per_team: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """加载有效阵容并执行二次归属校验 + 跨段人数截断，返回 (team1, team2, invalidated_count)。"""
    slots = list(
        ArenaLadderLineupSlot.objects.filter(manor_id=manor_id, side=side).order_by("team_no", "slot_order", "id")
    )
    if not slots:
        return [], [], 0

    raw_guest_ids = [int(s.guest_id) for s in slots if s.guest_id is not None]
    owned_ids = set(Guest.objects.filter(manor_id=manor_id, pk__in=raw_guest_ids).values_list("id", flat=True))

    valid_t1: list[dict[str, Any]] = []
    valid_t2: list[dict[str, Any]] = []
    invalidated_count = 0
    for slot in slots:
        if slot.guest_id is None or int(slot.guest_id) not in owned_ids or not slot.snapshot:
            invalidated_count += 1
            continue
        snap = deepcopy(slot.snapshot)
        snap["current_hp"] = int(snap["max_hp"])
        snap["guest_id"] = int(slot.guest_id)
        if slot.team_no == 1:
            valid_t1.append(snap)
        else:
            valid_t2.append(snap)

    cap_total = max(1, int(max_guests))
    cap_team = max(1, min(cap_total, int(max_per_team)))

    t1 = valid_t1[:cap_team]
    remaining = max(0, cap_total - len(t1))
    t2 = valid_t2[: min(remaining, cap_team)]

    if not t1 and t2:
        t1 = t2[:cap_team]
        t2 = []
    elif not t2 and len(t1) >= 2 and len(valid_t1) > len(t1) and cap_total > len(t1):
        # 仅一队有配置但有余量且总人数超过单队上限，仍保持严格尊重玩家分配，不强拆
        pass

    return t1, t2, invalidated_count


def apply_ladder_fatigue_to_snapshot(
    snapshot: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对第一轮获胜残队施加一层「久战疲敝」debuff（攻/防/敏按比例削弱，按比例扣减防御血量并夹紧残血）。"""
    resolved = rules or load_arena_ladder_rules()
    combat_cfg = resolved["combat"]
    atk_mult = max(0.1, 1.0 - int(combat_cfg["fatigue_attack_penalty_percent"]) / 100.0)
    def_mult = max(0.1, 1.0 - int(combat_cfg["fatigue_defense_penalty_percent"]) / 100.0)
    agi_mult = max(0.1, 1.0 - int(combat_cfg["fatigue_agility_penalty_percent"]) / 100.0)

    debuffed = deepcopy(snapshot)
    debuffed["attack"] = max(1, int(round(int(debuffed["attack"]) * atk_mult)))
    if debuffed.get("attack_attribute_component") is not None:
        debuffed["attack_attribute_component"] = max(
            0, int(round(int(debuffed["attack_attribute_component"]) * atk_mult))
        )
    if debuffed.get("force") is not None:
        debuffed["force"] = max(0, int(round(int(debuffed["force"]) * atk_mult)))
    if debuffed.get("intellect") is not None:
        debuffed["intellect"] = max(0, int(round(int(debuffed["intellect"]) * atk_mult)))

    orig_def_stat = max(0, int(debuffed.get("defense_stat") or 0))
    new_def_stat = max(0, int(round(orig_def_stat * def_mult)))
    debuffed["defense_stat"] = new_def_stat
    debuffed["defense"] = max(1, int(round(int(debuffed["defense"]) * def_mult)))
    new_max_hp = compute_defense_debuffed_max_hp(
        original_defense_stat=orig_def_stat,
        debuffed_defense_stat=new_def_stat,
        max_hp=int(debuffed["max_hp"]),
    )
    debuffed["max_hp"] = new_max_hp
    debuffed["current_hp"] = max(1, min(new_max_hp, int(debuffed["current_hp"])))
    debuffed["agility"] = max(1, int(round(int(debuffed.get("agility") or 1) * agi_mult)))
    return debuffed


def _snapshots_to_proxies(
    snapshots: Sequence[dict[str, Any]],
    *,
    fatigued: bool,
    rules: dict[str, Any],
) -> list[ArenaGuestSnapshotProxy]:
    proxies: list[ArenaGuestSnapshotProxy] = []
    for idx, raw in enumerate(snapshots):
        snap = apply_ladder_fatigue_to_snapshot(raw, rules=rules) if fatigued else deepcopy(raw)
        proxy = ArenaGuestSnapshotProxy(snap)
        proxy._combatant_slot = idx
        proxies.append(proxy)
    return proxies


def _extract_survivors(
    original_snapshots: Sequence[dict[str, Any]],
    team_report_data: Any,
) -> tuple[list[dict[str, Any]], int]:
    """根据战报各槽位剩余血量提取存活门客快照（保留残血供下一局车轮战继承）。"""
    hp_by_slot: dict[int, int] = {}
    if isinstance(team_report_data, list):
        for idx, member in enumerate(team_report_data):
            if not isinstance(member, dict):
                continue
            slot_raw = member.get("combatant_slot")
            slot_idx = int(slot_raw) if isinstance(slot_raw, int) and not isinstance(slot_raw, bool) else idx
            rem = max(0, int(member.get("remaining_hp") or 0))
            hp_by_slot[slot_idx] = rem

    survivors: list[dict[str, Any]] = []
    total_hp = 0
    for idx, snap in enumerate(original_snapshots):
        rem_hp = hp_by_slot.get(idx, 0)
        if rem_hp > 0:
            copied = deepcopy(snap)
            copied["current_hp"] = min(int(copied["max_hp"]), rem_hp)
            survivors.append(copied)
            total_hp += copied["current_hp"]
    return survivors, total_hp


@dataclass
class LadderBoutOutcome:
    bout_number: int
    label: str
    attacker_team_no: int
    defender_team_no: int
    attacker_fatigued: bool
    defender_fatigued: bool
    winner_side: str  # "attacker" | "defender" | "draw"
    attacker_survivors: list[dict[str, Any]]
    defender_survivors: list[dict[str, Any]]
    attacker_remaining_hp: int
    defender_remaining_hp: int
    rounds_fought: int
    winner_note: str
    report: BattleReport


@dataclass
class LadderWheelSimulationResult:
    attacker_won: bool
    bouts: list[LadderBoutOutcome]
    summary_note: str


def _simulate_single_bout(
    *,
    bout_number: int,
    label: str,
    attacker_manor: Manor,
    defender_manor: Manor,
    attacker_team_no: int,
    defender_team_no: int,
    attacker_snaps: list[dict[str, Any]],
    defender_snaps: list[dict[str, Any]],
    attacker_fatigued: bool,
    defender_fatigued: bool,
    seed: int,
    rules: dict[str, Any],
) -> LadderBoutOutcome:
    combat_cfg = rules["combat"]
    battle_type = str(combat_cfg["battle_type"])

    atk_proxies = _snapshots_to_proxies(attacker_snaps, fatigued=attacker_fatigued, rules=rules)
    def_proxies = _snapshots_to_proxies(defender_snaps, fatigued=defender_fatigued, rules=rules)

    prepared_teams = prepare_snapshot_battle_teams(
        attacker_manor,
        cast(list[Any], atk_proxies),
        BattleOptions(
            battle_type=battle_type,
            seed=seed,
            max_rounds=int(combat_cfg["max_rounds"]),
            troop_loadout={},
            fill_default_troops=False,
            defender_guests=cast(list[Any], def_proxies),
            defender_setup={"troop_loadout": {}},
            attacker_manor=None,
            attacker_guest_bonuses={},
            limit=len(atk_proxies),
            defender_limit=len(def_proxies),
            auto_reward=False,
            send_message=False,
            apply_damage=False,
            apply_victory_loyalty=False,
            recover_live_guest_hp=False,
            persist_report=False,
            opponent_name=defender_manor.display_name,
        ),
    )

    report = simulate_report(
        manor=attacker_manor,
        battle_type=battle_type,
        seed=seed,
        troop_loadout={},
        fill_default_troops=False,
        attacker_guests=cast(list[Guest], atk_proxies),
        defender_guests=cast(list[Guest], def_proxies),
        defender_setup={"troop_loadout": {}},
        attacker_manor=None,
        attacker_guest_bonuses={},
        max_squad=len(atk_proxies),
        defender_max_squad=len(def_proxies),
        auto_reward=False,
        send_message=False,
        apply_damage=False,
        use_lock=False,
        persist_report=False,
        prepared_teams=prepared_teams,
        opponent_name=defender_manor.display_name,
    )

    atk_survivors, atk_hp = _extract_survivors(attacker_snaps, report.attacker_team)
    def_survivors, def_hp = _extract_survivors(defender_snaps, report.defender_team)

    if atk_hp > 0 and def_hp <= 0:
        winner_side = "attacker"
        winner_note = "攻方全歼对手本队"
    elif def_hp > 0 and atk_hp <= 0:
        winner_side = "defender"
        winner_note = "守方全歼攻方本队"
    elif atk_hp <= 0 and def_hp <= 0:
        winner_side = "draw"
        winner_note = "双方本队同归于尽"
    else:
        # 达到最大回合数且双方均有存活门客：清空底层默认偏向守方的超时标记，交由血量/伤害公平裁决
        report.winner = "draw"
        winner_obj, winner_note = resolve_report_winner(
            report,
            attacker_entry="attacker",
            defender_entry="defender",
            rng=random.Random(seed ^ 0x5A5A),
        )
        winner_side = "attacker" if winner_obj == "attacker" else "defender"
        report.winner = winner_side

    rounds_fought = len(report.rounds) if isinstance(report.rounds, list) else 0
    return LadderBoutOutcome(
        bout_number=bout_number,
        label=label,
        attacker_team_no=attacker_team_no,
        defender_team_no=defender_team_no,
        attacker_fatigued=attacker_fatigued,
        defender_fatigued=defender_fatigued,
        winner_side=winner_side,
        attacker_survivors=atk_survivors,
        defender_survivors=def_survivors,
        attacker_remaining_hp=atk_hp,
        defender_remaining_hp=def_hp,
        rounds_fought=rounds_fought,
        winner_note=winner_note,
        report=report,
    )


def simulate_ladder_wheel_battle(
    *,
    attacker_manor: Manor,
    defender_manor: Manor,
    atk_t1: list[dict[str, Any]],
    atk_t2: list[dict[str, Any]],
    def_t1: list[dict[str, Any]],
    def_t2: list[dict[str, Any]],
    base_seed: int,
    rules: dict[str, Any] | None = None,
) -> LadderWheelSimulationResult:
    """锁外纯内存执行最多三小局的双队车轮战（胜方保留残血并叠疲敝 debuff 迎战对方二队）。"""
    resolved = rules or load_arena_ladder_rules()

    if not atk_t1:
        return LadderWheelSimulationResult(attacker_won=False, bouts=[], summary_note="攻方无有效上阵门客")
    if not def_t1:
        return LadderWheelSimulationResult(
            attacker_won=True,
            bouts=[],
            summary_note="对手防守阵容已全部失效，攻方不战而胜",
        )

    bouts: list[LadderBoutOutcome] = []

    # 第一战：攻方一队 vs 守方一队
    b1 = _simulate_single_bout(
        bout_number=1,
        label="第一战 · 一队交锋",
        attacker_manor=attacker_manor,
        defender_manor=defender_manor,
        attacker_team_no=1,
        defender_team_no=1,
        attacker_snaps=atk_t1,
        defender_snaps=def_t1,
        attacker_fatigued=False,
        defender_fatigued=False,
        seed=base_seed,
        rules=resolved,
    )
    bouts.append(b1)

    if b1.winner_side == "draw":
        if atk_t2 and def_t2:
            b2 = _simulate_single_bout(
                bout_number=2,
                label="第二战 · 二队决胜",
                attacker_manor=attacker_manor,
                defender_manor=defender_manor,
                attacker_team_no=2,
                defender_team_no=2,
                attacker_snaps=atk_t2,
                defender_snaps=def_t2,
                attacker_fatigued=False,
                defender_fatigued=False,
                seed=base_seed + 101,
                rules=resolved,
            )
            bouts.append(b2)
            return LadderWheelSimulationResult(
                attacker_won=(b2.winner_side == "attacker"),
                bouts=bouts,
                summary_note="一队同归于尽，二队决胜：" + ("攻方获胜" if b2.winner_side == "attacker" else "守方获胜"),
            )
        if atk_t2 and not def_t2:
            return LadderWheelSimulationResult(
                attacker_won=True, bouts=bouts, summary_note="一队同归于尽，攻方二队尚存获胜"
            )
        return LadderWheelSimulationResult(
            attacker_won=False, bouts=bouts, summary_note="一队同归于尽，守方判定守擂成功"
        )

    if b1.winner_side == "attacker":
        if not def_t2:
            return LadderWheelSimulationResult(attacker_won=True, bouts=bouts, summary_note="攻方一队直破对手全阵")
        # 第二战：攻方一队残队（带疲敝） vs 守方二队（满血）
        b2 = _simulate_single_bout(
            bout_number=2,
            label="第二战 · 攻方一队（疲敝） vs 守方二队",
            attacker_manor=attacker_manor,
            defender_manor=defender_manor,
            attacker_team_no=1,
            defender_team_no=2,
            attacker_snaps=b1.attacker_survivors,
            defender_snaps=def_t2,
            attacker_fatigued=True,
            defender_fatigued=False,
            seed=base_seed + 101,
            rules=resolved,
        )
        bouts.append(b2)
        if b2.winner_side == "attacker":
            return LadderWheelSimulationResult(attacker_won=True, bouts=bouts, summary_note="攻方一队带疲敝一穿二大胜")
        if b2.winner_side == "draw":
            won = bool(atk_t2)
            return LadderWheelSimulationResult(
                attacker_won=won,
                bouts=bouts,
                summary_note="第二战同归于尽，" + ("攻方二队犹存，攻方获胜" if won else "双方后备皆尽，守方获胜"),
            )
        # 守方二队反杀成功 -> 进入决胜战
        if not atk_t2:
            return LadderWheelSimulationResult(
                attacker_won=False, bouts=bouts, summary_note="守方二队反杀成功，攻方无后备队"
            )
        b3 = _simulate_single_bout(
            bout_number=3,
            label="决胜战 · 攻方二队 vs 守方二队（疲敝）",
            attacker_manor=attacker_manor,
            defender_manor=defender_manor,
            attacker_team_no=2,
            defender_team_no=2,
            attacker_snaps=atk_t2,
            defender_snaps=b2.defender_survivors,
            attacker_fatigued=False,
            defender_fatigued=True,
            seed=base_seed + 202,
            rules=resolved,
        )
        bouts.append(b3)
        return LadderWheelSimulationResult(
            attacker_won=(b3.winner_side == "attacker"),
            bouts=bouts,
            summary_note="决胜战："
            + ("攻方二队一举定胜" if b3.winner_side == "attacker" else "守方二队顶住疲敝，守擂成功"),
        )

    # b1.winner_side == "defender"
    if not atk_t2:
        return LadderWheelSimulationResult(attacker_won=False, bouts=bouts, summary_note="守方一队击溃攻方全阵")
    b2 = _simulate_single_bout(
        bout_number=2,
        label="第二战 · 攻方二队 vs 守方一队（疲敝）",
        attacker_manor=attacker_manor,
        defender_manor=defender_manor,
        attacker_team_no=2,
        defender_team_no=1,
        attacker_snaps=atk_t2,
        defender_snaps=b1.defender_survivors,
        attacker_fatigued=False,
        defender_fatigued=True,
        seed=base_seed + 101,
        rules=resolved,
    )
    bouts.append(b2)
    if b2.winner_side == "defender":
        return LadderWheelSimulationResult(attacker_won=False, bouts=bouts, summary_note="守方一队带疲敝一穿二守擂成功")
    if b2.winner_side == "draw":
        won = not bool(def_t2)
        return LadderWheelSimulationResult(
            attacker_won=won,
            bouts=bouts,
            summary_note="第二战同归于尽，" + ("守方无后备队，攻方获胜" if won else "守方二队犹存，守擂成功"),
        )
    if not def_t2:
        return LadderWheelSimulationResult(
            attacker_won=True, bouts=bouts, summary_note="攻方二队反杀成功，直破守方全阵"
        )
    b3 = _simulate_single_bout(
        bout_number=3,
        label="决胜战 · 攻方二队（疲敝） vs 守方二队",
        attacker_manor=attacker_manor,
        defender_manor=defender_manor,
        attacker_team_no=2,
        defender_team_no=2,
        attacker_snaps=b2.attacker_survivors,
        defender_snaps=def_t2,
        attacker_fatigued=True,
        defender_fatigued=False,
        seed=base_seed + 202,
        rules=resolved,
    )
    bouts.append(b3)
    return LadderWheelSimulationResult(
        attacker_won=(b3.winner_side == "attacker"),
        bouts=bouts,
        summary_note="决胜战："
        + ("攻方二队顶住疲敝，逆转获胜" if b3.winner_side == "attacker" else "守方二队以逸待劳，守擂成功"),
    )


def compute_ladder_score_deltas(
    *,
    attacker_won: bool,
    attacker_score: int,
    defender_score: int,
    attacker_rank: int,
    defender_rank: int,
    attacker_tier_key: str,
    attacker_streak_after: int,
    is_revenge: bool,
    defender_daily_loss_so_far: int,
    defender_daily_win_score_so_far: int,
    defender_daily_win_coins_so_far: int,
    defender_tier_key: str | None = None,
    same_attacker_defender_wins_today: int = 0,
    rules: dict[str, Any] | None = None,
) -> tuple[int, int, int]:
    """计算 (攻方积分变动, 守方积分变动, 守方防守奖励角斗币)。"""
    resolved = rules or load_arena_ladder_rules()
    sc = resolved["scoring"]
    entry_cfg = resolved["entry"]
    min_score = int(resolved["season"]["min_score"])
    atk_tier = get_tier_by_key(attacker_tier_key, rules=resolved)

    if attacker_won:
        diff = int(defender_score) - int(attacker_score)
        rank_gap = max(0, int(attacker_rank) - int(defender_rank))
        rank_bonus = min(int(sc["rank_gap_bonus_max"]), rank_gap // max(1, int(sc["rank_gap_bonus_step"])))
        raw_gain = int(sc["win_base"]) + (diff // int(sc["win_diff_divisor"])) + rank_bonus
        gain = max(int(sc["win_min"]), min(int(sc["win_max"]), raw_gain))
        if attacker_streak_after >= 5:
            gain += int(sc["streak_5_bonus"])
        elif attacker_streak_after >= 3:
            gain += int(sc["streak_3_bonus"])
        if is_revenge:
            revenge_bonus_percent = int(entry_cfg["revenge_bonus_percent"])
            if revenge_bonus_percent > 0:
                revenge_bonus = int(math.ceil(gain * revenge_bonus_percent / 100.0))
                gain += max(1, revenge_bonus)

        raw_def_loss = int(round(gain * float(sc["defender_loss_ratio"])))
        def_loss = max(int(sc["defender_loss_min"]), min(int(sc["defender_loss_max"]), raw_def_loss))
        remaining_daily_loss = max(0, int(sc["defender_daily_loss_cap"]) - int(defender_daily_loss_so_far))
        actual_def_loss = min(def_loss, remaining_daily_loss, max(0, int(defender_score) - min_score))
        return gain, -actual_def_loss, 0

    # 攻方失败
    if bool(atk_tier.get("loss_protected")):
        atk_loss = 0
    else:
        diff = int(attacker_score) - int(defender_score)
        raw_loss = int(sc["loss_base"]) + (diff // int(sc["win_diff_divisor"]))
        loss = max(int(sc["loss_min"]), min(int(sc["loss_max"]), raw_loss))
        atk_loss = min(loss, max(0, int(attacker_score) - min_score))

    max_score_gap = int(sc.get("defender_win_max_score_gap", 400))
    same_attacker_limit = int(sc.get("defender_win_same_attacker_daily_limit", 1))
    def_tier = get_tier_by_key(defender_tier_key, rules=resolved) if defender_tier_key else None
    cross_tier_protected_feed = bool(atk_tier.get("loss_protected")) and (
        def_tier is not None and not bool(def_tier.get("loss_protected"))
    )
    score_gap_too_wide = max_score_gap > 0 and (int(defender_score) - int(attacker_score)) >= max_score_gap
    same_attacker_exhausted = same_attacker_limit > 0 and int(same_attacker_defender_wins_today) >= same_attacker_limit

    if cross_tier_protected_feed or score_gap_too_wide or same_attacker_exhausted:
        def_score_gain = 0
        def_coins_gain = 0
    else:
        remaining_win_score = max(0, int(sc["defender_daily_win_score_cap"]) - int(defender_daily_win_score_so_far))
        def_score_gain = min(int(sc["defender_win_score"]), remaining_win_score)
        remaining_win_coins = max(0, int(sc["defender_daily_win_coins_cap"]) - int(defender_daily_win_coins_so_far))
        def_coins_gain = min(int(sc["defender_win_coins"]), remaining_win_coins)
    return -atk_loss, def_score_gain, def_coins_gain


def _resolve_early_second_tier_soft_landing_bounds(
    rules: dict[str, Any],
) -> tuple[str, str, int | None, int]:
    """按 arena_ladder.yaml 动态计算首段位 key、第二段位 key、第二段位前半程上限与软着陆最低对手分。"""
    tiers = sorted(rules.get("tiers") or [], key=lambda item: int(item.get("order", 0)))
    if not tiers:
        return "youxia", "xiaowei", None, 0
    first_tier = tiers[0]
    first_key = str(first_tier.get("key") or "youxia")
    first_min = int(first_tier.get("min_score") or 0)
    if len(tiers) < 2:
        return first_key, "", None, first_min
    second_tier = tiers[1]
    second_key = str(second_tier.get("key") or "")
    second_min = int(second_tier.get("min_score") or 0)
    third_min = int(tiers[2].get("min_score") or 0) if len(tiers) >= 3 else second_min * 2
    if third_min > second_min:
        early_upper: int | None = second_min + (third_min - second_min) // 2
    else:
        early_upper = None
    candidate_min_score = first_min + max(0, (second_min - first_min) // 2)
    return first_key, second_key, early_upper, candidate_min_score


def draw_ladder_candidates(
    season: ArenaLadderSeason,
    participant: ArenaLadderParticipant,
    *,
    now: datetime | None = None,
    rules: dict[str, Any] | None = None,
    rng: random.Random | None = None,
) -> list[int]:
    """按名次梯度分层随机抽取候选对手（越级/势均力敌/身后保底，默认 4 名）。"""
    resolved = rules or load_arena_ladder_rules()
    current_time = now or timezone.now()
    count = int(resolved["entry"]["candidate_count"])
    cooldown_seconds = int(resolved["scoring"]["defender_defeat_cooldown_seconds"])
    same_opp_limit = int(resolved["entry"]["daily_same_opponent_limit"])
    local_day_start = timezone.make_aware(
        datetime.combine(timezone.localdate(current_time), time.min),
        timezone.get_current_timezone(),
    )
    local_day_end = local_day_start + timedelta(days=1)

    ordered_rows = list(
        ArenaLadderParticipant.objects.filter(season=season)
        .order_by("-score", "-peak_score", "id")
        .values_list("manor_id", "last_defeated_at", "score")
    )
    if len(ordered_rows) <= 1:
        return []

    manor_ids_all = [int(mid) for mid, _, _ in ordered_rows]
    score_by_mid = {int(mid): int(sc) for mid, _, sc in ordered_rows}
    try:
        my_idx = manor_ids_all.index(int(participant.manor_id))
    except ValueError:
        my_idx = len(manor_ids_all) // 2

    # 今日已挑战满上限的对手尽量排除（仅统计常规挑战，与开战前校验口径保持一致）
    today_counts: dict[int, int] = {}
    for opp_id in ArenaLadderMatch.objects.filter(
        season=season,
        attacker_manor_id=participant.manor_id,
        is_revenge=False,
        created_at__gte=local_day_start,
        created_at__lt=local_day_end,
    ).values_list("defender_manor_id", flat=True):
        today_counts[int(opp_id)] = today_counts.get(int(opp_id), 0) + 1

    cooldown_cutoff = current_time - timedelta(seconds=cooldown_seconds)
    excluded_strict = {int(participant.manor_id)}
    soft_excluded = set()
    for mid, last_defeated_at, _sc in ordered_rows:
        mid_int = int(mid)
        if today_counts.get(mid_int, 0) >= same_opp_limit:
            excluded_strict.add(mid_int)
        elif last_defeated_at is not None and last_defeated_at > cooldown_cutoff:
            soft_excluded.add(mid_int)

    total = len(manor_ids_all)
    generator = rng or random.Random()
    picked: list[int] = []
    picked_set: set[int] = set(excluded_strict)

    first_tier_key, second_tier_key, early_second_tier_upper, soft_landing_min_score = (
        _resolve_early_second_tier_soft_landing_bounds(resolved)
    )
    my_tier_key = str(participant.tier_key or first_tier_key)
    is_youxia = my_tier_key == first_tier_key
    is_early_xiaowei = (
        bool(second_tier_key)
        and my_tier_key == second_tier_key
        and early_second_tier_upper is not None
        and int(participant.score) < early_second_tier_upper
    )
    need_power_matching = (is_youxia and count >= 2) or (is_early_xiaowei and count >= 4)

    eligible_cand_ids = [mid for mid in manor_ids_all if mid not in picked_set]
    empty_defense_ids: set[int] = set()
    def_power_list: list[tuple[int, int]] = []
    def_power_by_mid: dict[int, int] = {}
    my_effective_power = 0

    if need_power_matching and eligible_cand_ids:
        yx_cap_total, yx_cap_team = get_unified_lineup_caps(rules=resolved)
        my_atk_t1, my_atk_t2, _ = load_effective_lineup_teams(
            int(participant.manor_id),
            side=ArenaLadderLineupSlot.Side.ATTACK,
            max_guests=yx_cap_total,
            max_per_team=yx_cap_team,
        )
        if my_atk_t1 or my_atk_t2:
            my_effective_power = sum(int(snapshot_power(s, formula_version=2)) for s in (*my_atk_t1, *my_atk_t2))
        else:
            top_guests = list(
                Guest.objects.filter(manor_id=participant.manor_id)
                .select_related("template")
                .prefetch_related("skills", "gear_items__template")
                .order_by("-level", "id")[:yx_cap_total]
            )
            my_effective_power = sum(
                int(snapshot_power(build_entry_guest_snapshot(g, use_prefetched_skills=True), formula_version=2))
                for g in top_guests
            )

        def_slots_by_mid: dict[int, tuple[list[int], list[int]]] = {mid: ([], []) for mid in eligible_cand_ids}
        for mid, team_no, pwr in (
            ArenaLadderLineupSlot.objects.filter(
                manor_id__in=eligible_cand_ids,
                side=ArenaLadderLineupSlot.Side.DEFENSE,
                guest__isnull=False,
                guest__manor_id=F("manor_id"),
            )
            .order_by("manor_id", "team_no", "slot_order", "id")
            .values_list("manor_id", "team_no", "power")
        ):
            t1_p, t2_p = def_slots_by_mid[int(mid)]
            if int(team_no) == 1:
                t1_p.append(int(pwr))
            else:
                t2_p.append(int(pwr))

        for mid in eligible_cand_ids:
            t1_p, t2_p = def_slots_by_mid[mid]
            eff_t1 = t1_p[:yx_cap_team]
            rem_cap = max(0, yx_cap_total - len(eff_t1))
            eff_t2 = t2_p[: min(rem_cap, yx_cap_team)]
            if not eff_t1 and eff_t2:
                eff_t1 = eff_t2[:yx_cap_team]
                eff_t2 = []
            eff_pwr = sum(eff_t1) + sum(eff_t2)
            def_power_list.append((eff_pwr, mid))
            def_power_by_mid[mid] = eff_pwr
            if eff_pwr <= 0:
                empty_defense_ids.add(mid)

        def _pick_power_band_candidate(
            *,
            min_power: int,
            max_power: int,
            desired_power: int,
            min_score: int | None = None,
            window_size: int = 6,
        ) -> int | None:
            def _filter(*, allow_soft: bool, enforce_min_score: bool) -> list[tuple[int, int]]:
                rows: list[tuple[int, int]] = []
                for pwr, mid in def_power_list:
                    if mid in picked_set or pwr <= 0:
                        continue
                    if not allow_soft and mid in soft_excluded:
                        continue
                    if pwr < min_power or pwr > max_power:
                        continue
                    if enforce_min_score and min_score is not None and score_by_mid.get(mid, 0) < min_score:
                        continue
                    rows.append((pwr, mid))
                return rows

            pool = _filter(allow_soft=False, enforce_min_score=True) or _filter(allow_soft=True, enforce_min_score=True)
            if not pool and min_score is not None:
                pool = _filter(allow_soft=False, enforce_min_score=False) or _filter(
                    allow_soft=True, enforce_min_score=False
                )
            if not pool:
                return None
            pool.sort(key=lambda item: (abs(item[0] - desired_power), item[1]))
            top_window = pool[: max(1, window_size)]
            _chosen_pwr, chosen_mid = generator.choice(top_window)
            picked.append(chosen_mid)
            picked_set.add(chosen_mid)
            return chosen_mid

        if is_youxia:
            # 游侠梯度战力保护（避免“2 送分 + 2 绝望墙”两极分化）：
            # 槽位 1：稳健可赢（0.65x~0.90x，锚点 0.80x），保障每日 3 胜领奖体验；
            # 槽位 2：势均力敌（0.88x~1.10x，锚点 0.97x），适合明牌观察双队田忌赛马博弈；
            # 槽位 3（4 槽时）：小越级挑战（1.05x~1.32x，锚点 1.15x），提供可突破的成长目标；
            # 槽位 4：由名次桶填入排位冲刺对手（过滤过弱木桩）。
            friendly_power_cap = max(360, int(round(my_effective_power * 1.12)))
            friendly_slots_target = min(2, count // 2)

            if len(picked) < friendly_slots_target:
                picked_safe = _pick_power_band_candidate(
                    min_power=max(1, int(round(my_effective_power * 0.65))),
                    max_power=max(340, int(round(my_effective_power * 0.90))),
                    desired_power=max(260, int(round(my_effective_power * 0.80))),
                )
                if picked_safe is None:
                    picked_safe = _pick_power_band_candidate(
                        min_power=max(1, int(round(my_effective_power * 0.55))),
                        max_power=friendly_power_cap,
                        desired_power=max(280, int(round(my_effective_power * 0.85))),
                    )
                if picked_safe is None:
                    _pick_power_band_candidate(
                        min_power=1,
                        max_power=friendly_power_cap,
                        desired_power=max(280, int(round(my_effective_power * 0.85))),
                        window_size=2,
                    )

            if len(picked) < friendly_slots_target:
                picked_even = _pick_power_band_candidate(
                    min_power=max(1, int(round(my_effective_power * 0.88))),
                    max_power=max(420, int(round(my_effective_power * 1.10))),
                    desired_power=max(340, int(round(my_effective_power * 0.97))),
                )
                if picked_even is None:
                    picked_even = _pick_power_band_candidate(
                        min_power=max(1, int(round(my_effective_power * 0.55))),
                        max_power=friendly_power_cap,
                        desired_power=max(320, int(round(my_effective_power * 0.92))),
                    )
                if picked_even is None:
                    _pick_power_band_candidate(
                        min_power=1,
                        max_power=friendly_power_cap,
                        desired_power=max(320, int(round(my_effective_power * 0.92))),
                        window_size=2,
                    )

            # 若全池都比新手强（极端早期/小池），优先从非空防守阵容中兜底选出最弱对手，避免匹配 0 战空壳
            if len(picked) < friendly_slots_target and def_power_list:
                need_more = friendly_slots_target - len(picked)
                nonzero_remaining = [(pwr, mid) for pwr, mid in def_power_list if mid not in picked_set and pwr > 0]
                non_soft_weakest = [(pwr, mid) for pwr, mid in nonzero_remaining if mid not in soft_excluded]
                weak_pool = sorted(non_soft_weakest or nonzero_remaining, key=lambda item: (item[0], item[1]))
                if not weak_pool:
                    remaining_all = [(pwr, mid) for pwr, mid in def_power_list if mid not in picked_set]
                    non_soft_all = [(pwr, mid) for pwr, mid in remaining_all if mid not in soft_excluded]
                    weak_pool = sorted(non_soft_all or remaining_all, key=lambda item: (item[0], item[1]))
                for _pwr, mid in weak_pool[:need_more]:
                    picked.append(mid)
                    picked_set.add(mid)

            # 第 3 槽：在 4 槽模式下再补 1 名小越级挑战（1.05x~1.32x），让玩家有可攻克的高回报目标
            if count >= 4 and len(picked) < count - 1:
                _pick_power_band_candidate(
                    min_power=max(1, int(round(my_effective_power * 1.05))),
                    max_power=max(520, int(round(my_effective_power * 1.32))),
                    desired_power=max(420, int(round(my_effective_power * 1.15))),
                )
        elif is_early_xiaowei:
            # 第二段位（县侯）初期软着陆：阈值动态取 arena_ladder.yaml 当前段位区间前半段，避免与配置脱节。
            _pick_power_band_candidate(
                min_power=max(1, int(round(my_effective_power * 0.78))),
                max_power=max(500, int(round(my_effective_power * 1.05))),
                desired_power=max(400, int(round(my_effective_power * 0.90))),
                min_score=soft_landing_min_score,
                window_size=4,
            )
    elif eligible_cand_ids:
        non_empty_defense_ids = set(
            ArenaLadderLineupSlot.objects.filter(
                manor_id__in=eligible_cand_ids,
                side=ArenaLadderLineupSlot.Side.DEFENSE,
                guest__isnull=False,
                guest__manor_id=F("manor_id"),
            )
            .values_list("manor_id", flat=True)
            .distinct()
        )
        empty_defense_ids = {mid for mid in eligible_cand_ids if mid not in non_empty_defense_ids}

    def _pick_from_range(
        start_idx: int,
        end_idx: int,
        *,
        allow_soft: bool = False,
        allow_empty_defense: bool = False,
        min_power: int = 0,
    ) -> int | None:
        lo = max(0, start_idx)
        hi = min(total - 1, end_idx)
        if lo > hi:
            return None
        pool = [
            manor_ids_all[i]
            for i in range(lo, hi + 1)
            if manor_ids_all[i] not in picked_set
            and (allow_soft or manor_ids_all[i] not in soft_excluded)
            and (allow_empty_defense or manor_ids_all[i] not in empty_defense_ids)
            and (min_power <= 0 or def_power_by_mid.get(manor_ids_all[i], 0) >= min_power)
        ]
        if not pool:
            return None
        chosen = generator.choice(pool)
        picked.append(chosen)
        picked_set.add(chosen)
        return chosen

    # 4 个梯度桶（索引越小排名越靠前：高越级 / 中越级 / 势均力敌 / 身后保底）
    far_ahead_lo = max(0, my_idx - max(60, int(total * 0.35)))
    far_ahead_hi = max(0, my_idx - max(20, int(total * 0.15)))
    youxia_rank_min_power = (
        int(round(my_effective_power * 0.65)) if (is_youxia and def_power_by_mid and my_effective_power > 0) else 0
    )
    if is_youxia:
        # 游侠已有 2~3 个战力梯度槽，剩余 1~2 个名次槽优先挑满足实力底线的中越级/高越级作为排位冲刺目标
        buckets = [
            (max(0, my_idx - 20), max(0, my_idx - 4)),  # 中越级
            (far_ahead_lo, far_ahead_hi),  # 高越级
            (max(0, my_idx - 5), min(total - 1, my_idx + 5)),  # 势均力敌
            (min(total - 1, my_idx + 5), min(total - 1, my_idx + 30)),  # 身后保底
        ]
    else:
        buckets = [
            (far_ahead_lo, far_ahead_hi),  # 槽位 1：高越级
            (max(0, my_idx - 20), max(0, my_idx - 4)),  # 槽位 2：中越级
            (max(0, my_idx - 5), min(total - 1, my_idx + 5)),  # 槽位 3：势均力敌
            (min(total - 1, my_idx + 5), min(total - 1, my_idx + 30)),  # 槽位 4：身后保底
        ]
    for lo, hi in buckets:
        if len(picked) >= count:
            break
        if (
            _pick_from_range(
                lo,
                hi,
                allow_soft=False,
                allow_empty_defense=False,
                min_power=youxia_rank_min_power,
            )
            is None
        ):
            _pick_from_range(
                lo,
                hi,
                allow_soft=True,
                allow_empty_defense=False,
                min_power=youxia_rank_min_power,
            )

    # 榜首或小池兜底：先就近补齐满足实力底线且有效防守的对手，不足时再依次放开实力底线与空防兜底
    fallback_passes = (
        [(False, youxia_rank_min_power), (False, 0), (True, 0)]
        if youxia_rank_min_power > 0
        else [(False, 0), (True, 0)]
    )
    for allow_empty_def, min_pwr in fallback_passes:
        radius = 10
        while len(picked) < count and radius <= max(total, 50):
            added = _pick_from_range(
                my_idx - radius,
                my_idx + radius,
                allow_soft=False,
                allow_empty_defense=allow_empty_def,
                min_power=min_pwr,
            )
            if added is None:
                added = _pick_from_range(
                    my_idx - radius,
                    my_idx + radius,
                    allow_soft=True,
                    allow_empty_defense=allow_empty_def,
                    min_power=min_pwr,
                )
            if added is None:
                if my_idx - radius <= 0 and my_idx + radius >= total - 1:
                    break
                radius *= 2

    # 最终按排名从高到低展示给玩家（越靠前越强）
    idx_map = {mid: i for i, mid in enumerate(manor_ids_all)}
    picked.sort(key=lambda mid: idx_map.get(mid, total))
    return picked[:count]


@transaction.atomic
def ensure_participant_and_candidates(
    manor: Manor,
    *,
    now: datetime | None = None,
    redraw_if_unplayed: bool = False,
) -> ArenaLadderParticipant:
    """玩家打开或操作排位赛时确保已入榜且持有当前赛季候选对手。"""
    rules = load_arena_ladder_rules()
    current_time = now or timezone.now()
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    ensure_ladder_eligible(locked_manor, rules=rules)
    season = get_or_create_active_ladder_season(now=current_time)
    participant = get_or_create_participant_locked(season, locked_manor, now=current_time, rules=rules)
    sync_participant_tier_locked(season, participant, allow_shield=False, rules=rules)
    should_draw = not participant.candidate_manor_ids or (redraw_if_unplayed and int(participant.matches_played) == 0)
    if should_draw:
        participant.candidate_manor_ids = draw_ladder_candidates(season, participant, now=current_time, rules=rules)
        participant.save(update_fields=["candidate_manor_ids", "updated_at"])
    return participant


@transaction.atomic
def refresh_ladder_candidates(manor: Manor, *, now: datetime | None = None) -> dict[str, Any]:
    rules = load_arena_ladder_rules()
    current_time = now or timezone.now()
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    ensure_ladder_eligible(locked_manor, rules=rules)
    season = get_or_create_active_ladder_season(now=current_time)
    participant = get_or_create_participant_locked(season, locked_manor, now=current_time, rules=rules)

    free_limit = int(rules["entry"]["daily_free_refreshes"])
    silver_cost = 0
    if int(participant.daily_refreshes_used) >= free_limit:
        silver_cost = int(rules["entry"]["refresh_silver_cost"])
        if silver_cost > 0:
            spend_resources_locked(
                locked_manor,
                {"silver": silver_cost},
                note="群雄逐鹿刷新对手",
                reason=ResourceEvent.Reason.UPGRADE_COST,
            )

    candidates = draw_ladder_candidates(season, participant, now=current_time, rules=rules)
    participant.candidate_manor_ids = candidates
    participant.daily_refreshes_used = int(participant.daily_refreshes_used) + 1
    participant.save(update_fields=["candidate_manor_ids", "daily_refreshes_used", "updated_at"])
    return {
        "candidate_manor_ids": candidates,
        "silver_cost": silver_cost,
        "daily_refreshes_used": int(participant.daily_refreshes_used),
        "free_refreshes_remaining": max(0, free_limit - int(participant.daily_refreshes_used)),
    }


@transaction.atomic
def buy_extra_ladder_challenge(manor: Manor, *, now: datetime | None = None) -> dict[str, Any]:
    """消耗角斗币补买当日额外挑战次数（第 1 次 20 角斗币，第 2 次 30 角斗币）。"""
    rules = load_arena_ladder_rules()
    current_time = now or timezone.now()
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    ensure_ladder_eligible(locked_manor, rules=rules)
    season = get_or_create_active_ladder_season(now=current_time)
    participant = get_or_create_participant_locked(season, locked_manor, now=current_time, rules=rules)

    costs: list[int] = list(rules["entry"]["extra_purchase_costs"])
    bought = int(participant.daily_extra_buys)
    if bought >= len(costs):
        raise ArenaLadderError(f"今日最多额外购买 {len(costs)} 次排位挑战机会")

    coin_cost = int(costs[bought])
    if int(locked_manor.arena_coins) < coin_cost:
        raise ArenaLadderError(f"角斗币不足，补买需 {coin_cost} 枚（当前 {locked_manor.arena_coins} 枚）")

    Manor.objects.filter(pk=locked_manor.pk).update(arena_coins=F("arena_coins") - coin_cost)
    locked_manor.arena_coins = int(locked_manor.arena_coins) - coin_cost
    log_resource_gain(
        locked_manor,
        {"arena_coins": -coin_cost},
        ResourceEvent.Reason.UPGRADE_COST,
        "群雄逐鹿补买挑战次数",
    )

    participant.daily_extra_buys = bought + 1
    participant.save(update_fields=["daily_extra_buys", "updated_at"])

    total_allowed = int(rules["entry"]["daily_free_challenges"]) + int(participant.daily_extra_buys)
    return {
        "cost_coins": coin_cost,
        "arena_coins": int(locked_manor.arena_coins),
        "daily_extra_buys": int(participant.daily_extra_buys),
        "remaining_challenges": max(0, total_allowed - int(participant.daily_challenges_used)),
        "next_buy_cost": costs[bought + 1] if bought + 1 < len(costs) else None,
    }


def _match_to_result_payload(match: ArenaLadderMatch, *, summary_note: str = "") -> dict[str, Any]:
    return {
        "match_id": int(match.pk),
        "attacker_won": bool(match.attacker_won),
        "is_revenge": bool(match.is_revenge),
        "attacker_score_before": int(match.attacker_score_before),
        "attacker_score_after": int(match.attacker_score_after),
        "attacker_score_delta": int(match.attacker_score_delta),
        "defender_score_before": int(match.defender_score_before),
        "defender_score_after": int(match.defender_score_after),
        "defender_score_delta": int(match.defender_score_delta),
        "effective_guest_cap": int(match.effective_guest_cap),
        "effective_team_cap": int(match.effective_team_cap),
        "bouts": list(match.bouts_summary or []),
        "summary_note": summary_note,
    }


class _LadderMatchCreateConflict(Exception):
    def __init__(self, original: IntegrityError) -> None:
        super().__init__(str(original))
        self.original = original


def _lookup_existing_match_for_action_token(
    action_token: UUID | None,
    *,
    attacker_manor_id: int,
    for_update: bool = False,
) -> ArenaLadderMatch | None:
    if action_token is None:
        return None
    qs = ArenaLadderMatch.objects.select_for_update() if for_update else ArenaLadderMatch.objects
    existing_match = qs.filter(action_token=action_token).first()
    if existing_match is None:
        return None
    if int(existing_match.attacker_manor_id) != int(attacker_manor_id):
        raise ArenaLadderError("本次请求已失效或重复提交，请刷新页面后重试")
    return existing_match


def challenge_ladder_opponent(
    manor: Manor,
    *,
    target_manor_id: int | None = None,
    revenge_match_id: int | None = None,
    action_token: UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """发起群雄逐鹿挑战或复仇（短事务读并锁校验 -> 锁外双队车轮模拟 -> 短事务复核扣费落库）。"""
    rules = load_arena_ladder_rules()
    current_time = now or timezone.now()
    ap_cost = int(rules["entry"]["action_point_cost"])
    free_limit = int(rules["entry"]["daily_free_challenges"])
    same_opp_limit = int(rules["entry"]["daily_same_opponent_limit"])
    revenge_window = timedelta(hours=int(rules["entry"]["revenge_window_hours"]))

    existing_match = _lookup_existing_match_for_action_token(action_token, attacker_manor_id=int(manor.pk))
    if existing_match is not None:
        return _match_to_result_payload(existing_match)

    # 解析复仇目标
    is_revenge = revenge_match_id is not None
    resolved_target_id: int
    if is_revenge and revenge_match_id is not None:
        source_match = ArenaLadderMatch.objects.filter(pk=int(revenge_match_id)).first()
        if source_match is None:
            raise ArenaLadderError("要复仇的对战记录不存在")
        if int(source_match.defender_manor_id) != int(manor.pk) or not source_match.attacker_won:
            raise ArenaLadderError("只能对被对方击败的防守记录发起复仇")
        resolved_target_id = int(source_match.attacker_manor_id)
    else:
        if target_manor_id is None or int(target_manor_id) <= 0:
            raise ArenaLadderError("请选择要挑战的对手")
        resolved_target_id = int(target_manor_id)

    if resolved_target_id == int(manor.pk):
        raise ArenaLadderError("不能挑战自己")

    local_day_start = timezone.make_aware(
        datetime.combine(timezone.localdate(current_time), time.min),
        timezone.get_current_timezone(),
    )
    local_day_end = local_day_start + timedelta(days=1)

    def _lock_manor_pair() -> tuple[Manor | None, Manor | None]:
        manor_ids = sorted({int(manor.pk), resolved_target_id})
        locked_manors = {
            int(m.pk): m
            for m in Manor.objects.select_for_update(of=self_lock_targets())
            .select_related("user")
            .filter(pk__in=manor_ids)
            .order_by("id")
        }
        return locked_manors.get(int(manor.pk)), locked_manors.get(resolved_target_id)

    def _validate_and_lock_pair(
        atk_manor: Manor | None,
        def_manor: Manor | None,
    ) -> tuple[
        ArenaLadderSeason,
        Manor,
        Manor,
        ArenaLadderParticipant,
        ArenaLadderParticipant,
        ArenaLadderMatch | None,
    ]:
        if atk_manor is None or def_manor is None:
            raise ArenaLadderError("对手庄园不存在")
        ensure_ladder_eligible(atk_manor, rules=rules)

        season = get_or_create_active_ladder_season(now=current_time)
        if season.ends_at <= current_time:
            raise ArenaLadderError("本赛季正在结算中，请稍候片刻")

        # 统一按 Participant.id 升序锁定攻守双方，避免与按 id 升序扫描的校准/结算事务产生 AB-BA 死锁。
        locked_pair = {
            int(p.manor_id): p
            for p in ArenaLadderParticipant.objects.select_for_update()
            .filter(season=season, manor_id__in=[atk_manor.pk, def_manor.pk])
            .order_by("id")
        }
        def_p = locked_pair.get(int(def_manor.pk))
        if def_p is None:
            raise ArenaLadderError("该对手尚未加入本赛季排位榜")
        atk_p = locked_pair.get(int(atk_manor.pk))
        local_today = timezone.localdate(current_time)
        if atk_p is None:
            atk_p = get_or_create_participant_locked(season, atk_manor, now=current_time, rules=rules)
        else:
            dirty_atk = _reset_participant_daily_counters_if_needed(atk_p, today=local_today)
            if dirty_atk:
                atk_p.save(update_fields=[*dirty_atk, "updated_at"])
        dirty_def = _reset_participant_daily_counters_if_needed(def_p, today=local_today)
        if dirty_def:
            def_p.save(update_fields=[*dirty_def, "updated_at"])

        total_allowed = free_limit + int(atk_p.daily_extra_buys)
        if int(atk_p.daily_challenges_used) >= total_allowed:
            extra_costs = list(rules["entry"].get("extra_purchase_costs") or [])
            if int(atk_p.daily_extra_buys) >= len(extra_costs):
                raise ArenaLadderError("今日排位挑战与补买次数均已用尽，明日再来再战")
            raise ArenaLadderError("今日排位挑战次数已用尽，可消耗角斗币补买次数")

        if ap_cost > 0 and get_current_action_points(atk_manor, now=current_time) < ap_cost:
            raise ArenaLadderError(f"行动力不足，发起挑战需要 {ap_cost} 点行动力")

        locked_revenge_source: ArenaLadderMatch | None = None
        if is_revenge and revenge_match_id is not None:
            locked_revenge_source = (
                ArenaLadderMatch.objects.select_for_update()
                .filter(pk=int(revenge_match_id), season=season, defender_manor=atk_manor, attacker_won=True)
                .first()
            )
            if locked_revenge_source is None:
                raise ArenaLadderError("该防守战败记录不存在或不符合复仇条件")
            revenge_window_hours = int(rules["entry"]["revenge_window_hours"])
            if locked_revenge_source.created_at < current_time - revenge_window:
                raise ArenaLadderError(f"超过 {revenge_window_hours} 小时的对战记录不可复仇")
            if ArenaLadderMatch.objects.filter(revenge_of=locked_revenge_source).exists():
                raise ArenaLadderError("该场对战已经发起过复仇")
        else:
            if resolved_target_id not in [int(x) for x in (atk_p.candidate_manor_ids or [])]:
                raise ArenaLadderError("目标不在当前候选列表中，请先刷新对手")
            same_day_count = ArenaLadderMatch.objects.filter(
                season=season,
                attacker_manor=atk_manor,
                defender_manor=def_manor,
                is_revenge=False,
                created_at__gte=local_day_start,
                created_at__lt=local_day_end,
            ).count()
            if same_day_count >= same_opp_limit:
                raise ArenaLadderError(f"今日对该对手的挑战次数已达上限（{same_opp_limit} 次）")

        return season, atk_manor, def_manor, atk_p, def_p, locked_revenge_source

    # 阶段 1：短事务先锁 Manor 再查幂等凭证与固定攻防快照，避免 InnoDB REPEATABLE READ 读到旧快照
    with transaction.atomic():
        atk_manor_locked, def_manor_locked = _lock_manor_pair()
        existing_match = _lookup_existing_match_for_action_token(action_token, attacker_manor_id=int(manor.pk))
        if existing_match is not None:
            return _match_to_result_payload(existing_match)
        season, atk_manor, def_manor, atk_p, def_p, _rev = _validate_and_lock_pair(
            atk_manor_locked,
            def_manor_locked,
        )
        atk_rank_before = compute_participant_rank(season, atk_p)
        def_rank_before = compute_participant_rank(season, def_p)
        atk_tier_before = sync_participant_tier_locked(
            season, atk_p, rank=atk_rank_before, allow_shield=False, rules=rules
        )
        def_tier_before = sync_participant_tier_locked(
            season, def_p, rank=def_rank_before, allow_shield=False, rules=rules
        )
        guest_cap, team_cap = resolve_match_caps(str(atk_tier_before["key"]), str(def_tier_before["key"]), rules=rules)
        atk_t1, atk_t2, _ = load_effective_lineup_teams(
            int(atk_manor.pk),
            side=ArenaLadderLineupSlot.Side.ATTACK,
            max_guests=guest_cap,
            max_per_team=team_cap,
        )
        if not atk_t1:
            raise ArenaLadderError("请先设置有效的进攻门客阵容后再发起挑战")
        def_t1, def_t2, _ = load_effective_lineup_teams(
            int(def_manor.pk),
            side=ArenaLadderLineupSlot.Side.DEFENSE,
            max_guests=guest_cap,
            max_per_team=team_cap,
        )
        atk_manor_copy = Manor(id=atk_manor.pk, name=atk_manor.name)
        atk_manor_copy.user = atk_manor.user
        def_manor_copy = Manor(id=def_manor.pk, name=def_manor.name)
        def_manor_copy.user = def_manor.user

    # 阶段 2：锁外纯内存执行车轮战模拟
    base_seed = random.SystemRandom().randint(1, 2**31 - 1)
    sim_result = simulate_ladder_wheel_battle(
        attacker_manor=atk_manor_copy,
        defender_manor=def_manor_copy,
        atk_t1=atk_t1,
        atk_t2=atk_t2,
        def_t1=def_t1,
        def_t2=def_t2,
        base_seed=base_seed,
        rules=rules,
    )
    # 锁外预裁剪并压缩 3 局战报回合，缩短后续双庄园行锁持有时间。
    for bout in sim_result.bouts[:3]:
        if hasattr(bout.report, "prepare_rounds_for_storage"):
            bout.report.prepare_rounds_for_storage()

    # 阶段 3：短事务先锁 Manor 再查幂等凭证、二次校验、扣费、存战报、结算积分
    reconcile_season: ArenaLadderSeason | None = None
    refresh_candidates_season: ArenaLadderSeason | None = None
    refresh_candidates_participant: ArenaLadderParticipant | None = None
    try:
        with transaction.atomic():
            atk_manor_locked, def_manor_locked = _lock_manor_pair()
            existing_match = _lookup_existing_match_for_action_token(action_token, attacker_manor_id=int(manor.pk))
            if existing_match is not None:
                return _match_to_result_payload(existing_match)
            season, atk_manor, def_manor, atk_p, def_p, locked_rev = _validate_and_lock_pair(
                atk_manor_locked,
                def_manor_locked,
            )
            if ap_cost > 0:
                consume_action_points(atk_manor, ap_cost, now=current_time)

            atk_rank_now = compute_participant_rank(season, atk_p)
            def_rank_now = compute_participant_rank(season, def_p)
            atk_tier_key_before = str(atk_p.tier_key)
            def_tier_key_before = str(def_p.tier_key)

            same_attacker_defender_wins_today = 0
            if not sim_result.attacker_won:
                same_attacker_defender_wins_today = ArenaLadderMatch.objects.filter(
                    season=season,
                    attacker_manor=atk_manor,
                    defender_manor=def_manor,
                    attacker_won=False,
                    defender_score_delta__gt=0,
                    created_at__gte=local_day_start,
                    created_at__lt=local_day_end,
                ).count()

            atk_streak_after = int(atk_p.win_streak) + 1 if sim_result.attacker_won else 0
            atk_delta, def_delta, def_coins = compute_ladder_score_deltas(
                attacker_won=sim_result.attacker_won,
                attacker_score=int(atk_p.score),
                defender_score=int(def_p.score),
                attacker_rank=atk_rank_now,
                defender_rank=def_rank_now,
                attacker_tier_key=atk_tier_key_before,
                attacker_streak_after=atk_streak_after,
                is_revenge=is_revenge,
                defender_daily_loss_so_far=int(def_p.daily_defense_score_loss),
                defender_daily_win_score_so_far=int(def_p.daily_defense_score_gain),
                defender_daily_win_coins_so_far=int(def_p.daily_defense_coins),
                defender_tier_key=def_tier_key_before,
                same_attacker_defender_wins_today=same_attacker_defender_wins_today,
                rules=rules,
            )

            saved_reports: list[BattleReport | None] = [None, None, None]
            bouts_summary: list[dict[str, Any]] = []
            for idx, bout in enumerate(sim_result.bouts[:3]):
                bout.report.manor = atk_manor
                bout.report.save(force_insert=True)
                saved_reports[idx] = bout.report
                bouts_summary.append(
                    {
                        "bout_number": bout.bout_number,
                        "label": bout.label,
                        "attacker_team_no": bout.attacker_team_no,
                        "defender_team_no": bout.defender_team_no,
                        "attacker_fatigued": bout.attacker_fatigued,
                        "defender_fatigued": bout.defender_fatigued,
                        "winner_side": bout.winner_side,
                        "attacker_survivors": len(bout.attacker_survivors),
                        "defender_survivors": len(bout.defender_survivors),
                        "attacker_remaining_hp": bout.attacker_remaining_hp,
                        "defender_remaining_hp": bout.defender_remaining_hp,
                        "rounds_fought": bout.rounds_fought,
                        "winner_note": bout.winner_note,
                        "report_id": int(bout.report.pk),
                    }
                )

            atk_score_before = int(atk_p.score)
            def_score_before = int(def_p.score)
            atk_score_after = atk_score_before + atk_delta
            def_score_after = def_score_before + def_delta

            atk_p.score = atk_score_after
            atk_p.matches_played = int(atk_p.matches_played) + 1
            atk_p.daily_challenges_used = int(atk_p.daily_challenges_used) + 1
            if sim_result.attacker_won:
                atk_p.wins = int(atk_p.wins) + 1
                atk_p.daily_wins = int(atk_p.daily_wins) + 1
                atk_p.win_streak = atk_streak_after
            else:
                atk_p.losses = int(atk_p.losses) + 1
                atk_p.win_streak = 0
            atk_p.save(
                update_fields=[
                    "score",
                    "matches_played",
                    "wins",
                    "losses",
                    "win_streak",
                    "daily_challenges_used",
                    "daily_wins",
                    "updated_at",
                ]
            )

            def_p.score = def_score_after
            def_p.daily_defense_count = int(def_p.daily_defense_count) + 1
            actual_def_coins = 0
            if sim_result.attacker_won:
                def_p.daily_defense_score_loss = int(def_p.daily_defense_score_loss) + abs(def_delta)
                def_p.last_defeated_at = current_time
            else:
                def_p.daily_defense_score_gain = int(def_p.daily_defense_score_gain) + max(0, def_delta)
                if def_coins > 0 and not def_p.is_virtual:
                    credit_coins(def_manor, def_coins, "群雄逐鹿防守成功奖励")
                    def_p.daily_defense_coins = int(def_p.daily_defense_coins) + def_coins
                    actual_def_coins = def_coins
            def_p.save(
                update_fields=[
                    "score",
                    "daily_defense_count",
                    "daily_defense_score_loss",
                    "daily_defense_score_gain",
                    "daily_defense_coins",
                    "last_defeated_at",
                    "updated_at",
                ]
            )

            # 晋级护盾仅在主动进攻战败时消耗；离线防守战败或进攻获胜均不扣护盾。
            sync_participant_tier_locked(season, atk_p, allow_shield=(not sim_result.attacker_won), rules=rules)
            sync_participant_tier_locked(season, def_p, allow_shield=False, rules=rules)
            # 无论段位是否变化，只要发生积分结算均刷新首页官职缓存（覆盖 0 分 <-> 正分边界）
            invalidate_manor_ladder_tier_cache(atk_manor.pk)
            invalidate_manor_ladder_tier_cache(def_manor.pk)
            wending_min = int(get_tier_by_key("wending", rules=rules).get("min_score") or 2500)
            if (
                max(atk_score_before, atk_score_after, def_score_before, def_score_after) >= wending_min
                or atk_tier_key_before == "wending"
                or def_tier_key_before == "wending"
            ):
                reconcile_season = season

            try:
                with transaction.atomic():
                    match = ArenaLadderMatch.objects.create(
                        season=season,
                        attacker_manor=atk_manor,
                        defender_manor=def_manor,
                        action_token=action_token,
                        is_revenge=is_revenge,
                        revenge_of=locked_rev,
                        attacker_won=sim_result.attacker_won,
                        attacker_tier_before=atk_tier_key_before,
                        defender_tier_before=def_tier_key_before,
                        effective_guest_cap=guest_cap,
                        effective_team_cap=team_cap,
                        attacker_score_before=atk_score_before,
                        attacker_score_after=atk_score_after,
                        attacker_score_delta=atk_delta,
                        defender_score_before=def_score_before,
                        defender_score_after=def_score_after,
                        defender_score_delta=def_delta,
                        defender_coins_gained=actual_def_coins,
                        bouts_summary=bouts_summary,
                        bout_1_report=saved_reports[0],
                        bout_2_report=saved_reports[1],
                        bout_3_report=saved_reports[2],
                    )
            except IntegrityError as exc:
                raise _LadderMatchCreateConflict(exc) from exc

            if not is_revenge:
                refresh_candidates_season = season
                refresh_candidates_participant = atk_p
    except _LadderMatchCreateConflict as conflict:
        use_lock = transaction.get_connection().in_atomic_block
        existing_match = _lookup_existing_match_for_action_token(
            action_token,
            attacker_manor_id=int(manor.pk),
            for_update=use_lock,
        )
        if existing_match is not None:
            return _match_to_result_payload(existing_match)
        if is_revenge and revenge_match_id is not None:
            revenge_qs = ArenaLadderMatch.objects.select_for_update() if use_lock else ArenaLadderMatch.objects
            if revenge_qs.filter(revenge_of_id=int(revenge_match_id)).exists():
                raise ArenaLadderError("该场对战已经发起过复仇") from conflict.original
        raise conflict.original

    # 阶段 4：释放双庄园行锁后再抽新候选池，避免持对方庄园锁扫描全赛季参与表。
    if refresh_candidates_season is not None and refresh_candidates_participant is not None:
        new_candidates = draw_ladder_candidates(
            refresh_candidates_season,
            refresh_candidates_participant,
            now=current_time,
            rules=rules,
        )
        ArenaLadderParticipant.objects.filter(pk=refresh_candidates_participant.pk).update(
            candidate_manor_ids=new_candidates,
            updated_at=timezone.now(),
        )

    if reconcile_season is not None:
        # 阶段 3 提交释放双方行锁后，再以独立短事务校准问鼎 Top 50 边界，避免持局部行锁二次范围加锁死锁。
        reconcile_wending_tier_boundary(reconcile_season, rules=rules)

    return _match_to_result_payload(match, summary_note=sim_result.summary_note)
