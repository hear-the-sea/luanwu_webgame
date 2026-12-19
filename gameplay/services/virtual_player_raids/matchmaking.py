"""虚拟玩家反制踢馆的实力匹配与城墙/箭塔沙盘校准。"""

from __future__ import annotations

import logging
import math
import random
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from django.db.models import BigIntegerField, F, Q
from django.db.models.functions import Abs, Cast
from django.utils import timezone

from battle.city_defense import build_city_defense_combatants
from battle.execution import BattleOptions, execute_prepared_snapshot_battle, prepare_snapshot_battle_teams
from battle.random_context import BattleRandomContext
from gameplay.constants import PVPConstants
from gameplay.models import BotProfile, Manor, MissionRun, PlayerTroop, RaidRun, ResourceNodeOccupation, ScoutRecord
from gameplay.services.battle_snapshots import build_guest_battle_snapshots, build_guest_snapshot_proxies
from gameplay.services.expedition_limits import (
    ACTIVE_RAID_STATUSES,
    ACTIVE_RESOURCE_NODE_STATUSES,
    ACTIVE_SCOUT_STATUSES,
)
from gameplay.services.raid.utils import can_attack_target, get_prestige_protection_range
from gameplay.services.technology import build_player_battle_technology_payload, get_player_technologies
from guests.guest_combat_stats import resolve_guest_combat_stats
from guests.models import Guest, GuestStatus
from guests.query_utils import guest_template_rarity_rank_case
from guests.services.status import active_raid_guest_ids

from .config import VirtualPlayerRaidConfig, load_virtual_player_raid_config
from .personalities import (
    NEUTRAL_PERSONALITY,
    VirtualPlayerPersonalityConfig,
    compute_manor_resource_fill_ratio,
    effective_target_win_rate,
    effective_troop_ratio_steps,
    personality_matchmaking_distance_adjustment,
    resolve_bot_personality,
)

logger = logging.getLogger(__name__)

# SQL 预筛最大加载候选池，防止大地图虚拟玩家数量上千时产生全表扫描与 N+1 查询风暴。
MAX_SQL_CANDIDATE_POOL = 48
_CANDIDATE_SORT_JITTER_SPAN = 0.12


@dataclass(frozen=True, slots=True)
class BotRaidMatch:
    attacker_manor: Manor
    guest_ids: tuple[int, ...]
    troop_loadout: dict[str, int]
    estimated_win_rate: float | None
    is_empty_garrison_fallback: bool = False
    personality: str = ""


@dataclass(slots=True)
class _CandidateBot:
    profile: BotProfile
    manor: Manor
    guests: list[Guest]
    combat_troops: dict[str, int]
    troop_unit_powers: dict[str, float]
    squad_power: float
    deployable_power: float


def _guest_power(guest: Guest) -> float:
    stats = resolve_guest_combat_stats(guest)
    return float(
        max(1, int(stats.attack)) * 2.0
        + max(1, int(stats.defense)) * 1.5
        + max(1, int(stats.max_hp)) * 0.12
        + max(0, int(getattr(guest, "agility", 0) or 0)) * 0.8
    )


def _troop_template_unit_power(troop_template: Any) -> float:
    attack = max(1, int(getattr(troop_template, "base_attack", 20) or 20))
    defense = max(1, int(getattr(troop_template, "base_defense", 15) or 15))
    hp = max(10, int(getattr(troop_template, "base_hp", 80) or 80))
    return float(attack * 2.0 + defense * 1.5 + hp * 0.2)


def _troops_power(troops: dict[str, int], unit_powers: dict[str, float] | None = None) -> float:
    total = 0.0
    for key, count in troops.items():
        unit = unit_powers.get(key, 60.0) if unit_powers else 60.0
        total += float(max(0, int(count))) * unit
    return total


def _city_defenses_power(city_defenses: list[Any]) -> float:
    total = 0.0
    for unit in city_defenses:
        total += float(max(0, int(getattr(unit, "hp", 0)))) * 0.18
        total += float(max(0, int(getattr(unit, "attack", 0)))) * 3.5
        total += float(max(0, int(getattr(unit, "defense", 0)))) * 4.0
    return total


def _scale_loadout_for_squad(
    available_troops: dict[str, int],
    guests: list[Guest],
    ratio: float,
    *,
    troop_unit_powers: dict[str, float] | None = None,
) -> dict[str, int]:
    """按门客实际可带上限（而非庄园总存量）等比缩放兵力，确保降档真实生效。"""
    capacity = sum(max(0, int(resolve_guest_combat_stats(guest).troop_capacity)) for guest in guests)
    available_sum = sum(max(0, int(count)) for count in available_troops.values())
    if capacity <= 0 or available_sum <= 0:
        return {}

    clamped_ratio = max(0.0, min(1.0, float(ratio)))
    effective_max = min(capacity, available_sum)
    desired_total = int(round(effective_max * clamped_ratio))
    if desired_total <= 0:
        return {}

    # 优先按单兵战力从高到低分配，避免高阶兵在裁剪时被低阶兵挤掉。
    sorted_items = sorted(
        ((key, int(count)) for key, count in available_troops.items() if int(count) > 0),
        key=lambda item: (-(troop_unit_powers.get(item[0], 60.0) if troop_unit_powers else 60.0), -item[1], item[0]),
    )

    scaled: dict[str, int] = {}
    remaining = desired_total
    for key, count in sorted_items:
        if remaining <= 0:
            break
        share = int(round(count * (desired_total / available_sum)))
        take = min(count, remaining, max(0, share))
        if take > 0:
            scaled[key] = take
            remaining -= take

    if remaining > 0:
        for key, count in sorted_items:
            if remaining <= 0:
                break
            extra = min(count - scaled.get(key, 0), remaining)
            if extra > 0:
                scaled[key] = scaled.get(key, 0) + extra
                remaining -= extra

    return {key: count for key, count in scaled.items() if count > 0}


def _load_defender_lineup_readonly(target_manor: Manor) -> list[Guest]:
    """只读查询防守方当前空闲驻防阵容（与 select_player_defender_lineup 同排序，但不加行锁）。"""
    limit = max(0, int(getattr(target_manor, "max_squad_size", 0) or 0))
    if limit == 0:
        return []
    return list(
        target_manor.guests.filter(status=GuestStatus.IDLE)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .annotate(_template_rarity_rank=guest_template_rarity_rank_case("template__rarity"))
        .order_by("-_template_rarity_rank", "-level", "id")[:limit]
    )


def _load_recallable_defender_lineup_readonly(target_manor: Manor) -> list[Guest]:
    """当防守方当前暂无空闲留守门客时，按其可召回的主力非归闲阵容评估合理对手，防止空城刷免疫或惨遭碾压。"""
    limit = max(0, int(getattr(target_manor, "max_squad_size", 0) or 0))
    if limit == 0:
        return []
    return list(
        target_manor.guests.exclude(status__in=(GuestStatus.VACATION, GuestStatus.INJURED))
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .annotate(_template_rarity_rank=guest_template_rarity_rank_case("template__rarity"))
        .order_by("-_template_rarity_rank", "-level", "id")[:limit]
    )


def _load_defender_troops_with_powers(manor: Manor) -> tuple[dict[str, int], dict[str, float]]:
    troops: dict[str, int] = {}
    unit_powers: dict[str, float] = {}
    for row in PlayerTroop.objects.filter(manor=manor, count__gt=0).select_related("troop_template"):
        key = str(row.troop_template.key)
        troops[key] = int(row.count)
        unit_powers[key] = _troop_template_unit_power(row.troop_template)
    return troops, unit_powers


def _build_battle_ready_proxies(guests: list[Guest]) -> list[Any]:
    """生成用于沙盘试算的内存门客代理，并将健康血量投影至满血（反映 30~60 分钟行军抵达时的真实战力）。"""
    if not guests:
        return []
    snapshots = build_guest_battle_snapshots(guests, include_identity=True)
    for snap in snapshots:
        max_hp = int(snap.get("max_hp", 0) or 0)
        if max_hp > 0:
            snap["current_hp"] = max_hp
    return build_guest_snapshot_proxies(snapshots, include_guest_identity=True)


def simulate_matchup_win_rate(
    *,
    attacker_manor: Manor,
    attacker_guests: list[Guest],
    attacker_loadout: dict[str, int],
    defender_manor: Manor,
    defender_proxies: list[Any],
    defender_troops: dict[str, int],
    defender_city_defenses: list[Any],
    defender_tech_payload: dict[str, Any],
    trials: int,
    seed_base: int,
) -> float:
    """复用线上踢馆战斗引擎进行纯内存无副作用试算，返回攻方胜率。"""
    attacker_proxies = _build_battle_ready_proxies(attacker_guests)
    attacker_tech_levels = get_player_technologies(attacker_manor)

    options = BattleOptions(
        battle_type="raid",
        seed=seed_base,
        troop_loadout=dict(attacker_loadout),
        fill_default_troops=False,
        defender_setup={
            "troop_loadout": dict(defender_troops),
            "technology": defender_tech_payload,
        },
        defender_guests=list(defender_proxies),
        defender_limit=max(1, int(getattr(defender_manor, "max_squad_size", 1) or 1)),
        opponent_name=defender_manor.display_name,
        auto_reward=False,
        send_message=False,
        limit=max(1, int(getattr(attacker_manor, "max_squad_size", 1) or 1)),
        apply_damage=False,
        apply_victory_loyalty=False,
        recover_live_guest_hp=False,
        attacker_tech_levels=attacker_tech_levels,
        attacker_manor=None,
        defender_manor=None,
        persist_report=False,
    )
    prepared = prepare_snapshot_battle_teams(
        attacker_manor,
        attacker_proxies,  # type: ignore[arg-type]
        options,
        allow_empty_defenders=bool(defender_city_defenses),
    )
    if defender_city_defenses:
        prepared = replace(prepared, defender_city_defenses=deepcopy(defender_city_defenses))

    wins = 0
    total_trials = max(1, int(trials))
    for index in range(total_trials):
        trial_seed = max(1, (seed_base + index * 7919) % 2_000_000_000)
        trial_prepared = replace(prepared, random_context=BattleRandomContext.create(trial_seed))
        report = execute_prepared_snapshot_battle(attacker_manor, trial_prepared)
        if report.winner == "attacker":
            wins += 1
    return wins / total_trials


def _prestige_sql_filter(target_prestige: int) -> Q:
    cutoff = int(PVPConstants.RAID_PRESTIGE_PROTECTION_CUTOFF)
    if target_prestige >= cutoff:
        lower = cutoff if target_prestige >= cutoff + 4_000 else max(0, target_prestige - 4_000)
        return Q(manor__prestige__gte=lower)
    allowed_gap = get_prestige_protection_range(target_prestige, target_prestige) or 4_000
    return Q(
        manor__prestige__gte=max(0, target_prestige - allowed_gap),
        manor__prestige__lte=target_prestige + allowed_gap,
    )


def _active_expedition_counts_by_manor(manor_ids: list[int]) -> dict[int, int]:
    counts: dict[int, int] = {manor_id: 0 for manor_id in manor_ids}
    if not manor_ids:
        return counts
    for manor_id in MissionRun.objects.filter(
        manor_id__in=manor_ids,
        status=MissionRun.Status.ACTIVE,
        mission__is_defense=False,
    ).values_list("manor_id", flat=True):
        counts[int(manor_id)] = counts.get(int(manor_id), 0) + 1
    for manor_id in RaidRun.objects.filter(attacker_id__in=manor_ids, status__in=ACTIVE_RAID_STATUSES).values_list(
        "attacker_id", flat=True
    ):
        counts[int(manor_id)] = counts.get(int(manor_id), 0) + 1
    for manor_id in ScoutRecord.objects.filter(attacker_id__in=manor_ids, status__in=ACTIVE_SCOUT_STATUSES).values_list(
        "attacker_id", flat=True
    ):
        counts[int(manor_id)] = counts.get(int(manor_id), 0) + 1
    for manor_id in ResourceNodeOccupation.objects.filter(
        manor_id__in=manor_ids, status__in=ACTIVE_RESOURCE_NODE_STATUSES
    ).values_list("manor_id", flat=True):
        counts[int(manor_id)] = counts.get(int(manor_id), 0) + 1
    return counts


def _collect_eligible_candidates(
    target_manor: Manor,
    *,
    now: datetime,
    preferred_bot_manor_ids: tuple[int, ...] = (),
    strict_preferred_only: bool = False,
) -> list[_CandidateBot]:
    base_qs = (
        BotProfile.objects.filter(
            state__in=(BotProfile.State.ACTIVE, BotProfile.State.SLOWING),
            is_ladder_dedicated=False,
            arena_virtual_reserve__isnull=True,
        )
        .filter(_prestige_sql_filter(int(target_manor.prestige or 0)))
        .filter(Q(manor__newbie_protection_until__isnull=True) | Q(manor__newbie_protection_until__lte=now))
        .filter(Q(manor__peace_shield_until__isnull=True) | Q(manor__peace_shield_until__lte=now))
        .exclude(manor_id=target_manor.pk)
        .select_related("manor")
    )

    preferred_set = set(preferred_bot_manor_ids)
    if strict_preferred_only and preferred_set:
        profiles = list(base_qs.filter(manor_id__in=preferred_set))
    else:
        preferred_profiles = list(base_qs.filter(manor_id__in=preferred_set)) if preferred_set else []
        remaining_slots = max(0, MAX_SQL_CANDIDATE_POOL - len(preferred_profiles))
        other_profiles: list[BotProfile] = (
            list(
                base_qs.exclude(manor_id__in=preferred_set)
                .annotate(
                    _prestige_gap=Abs(Cast(F("manor__prestige"), BigIntegerField()) - int(target_manor.prestige or 0))
                )
                .order_by("_prestige_gap", "id")[:remaining_slots]
            )
            if remaining_slots > 0
            else []
        )
        profiles = [*preferred_profiles, *other_profiles]

    if not profiles:
        return []

    legal_profiles: list[BotProfile] = []
    for profile in profiles:
        can_attack, _reason = can_attack_target(
            profile.manor,
            target_manor,
            now=now,
            use_cached_recent_attacks=False,
            check_stale_bot=False,
            check_ladder_bot=False,
        )
        if can_attack:
            legal_profiles.append(profile)
    if not legal_profiles:
        return []

    candidate_manor_ids = [int(profile.manor_id) for profile in legal_profiles]
    expedition_counts = _active_expedition_counts_by_manor(candidate_manor_ids)
    available_profiles = [
        profile
        for profile in legal_profiles
        if expedition_counts.get(int(profile.manor_id), 0) < PVPConstants.RAID_MAX_CONCURRENT
    ]
    if not available_profiles:
        return []

    available_manor_ids = [int(profile.manor_id) for profile in available_profiles]
    idle_guests = list(
        Guest.objects.filter(manor_id__in=available_manor_ids, status=GuestStatus.IDLE)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
    )
    occupied_guest_ids = active_raid_guest_ids(guest.pk for guest in idle_guests) if idle_guests else set()
    guests_by_manor: dict[int, list[Guest]] = {}
    for guest in idle_guests:
        if guest.pk in occupied_guest_ids:
            continue
        guests_by_manor.setdefault(int(guest.manor_id), []).append(guest)

    troops_by_manor: dict[int, dict[str, int]] = {}
    unit_powers_by_manor: dict[int, dict[str, float]] = {}
    for row in (
        PlayerTroop.objects.filter(manor_id__in=available_manor_ids, count__gt=0)
        .exclude(troop_template__key=PVPConstants.SCOUT_TROOP_KEY)
        .select_related("troop_template")
    ):
        manor_id = int(row.manor_id)
        key = str(row.troop_template.key)
        troops_by_manor.setdefault(manor_id, {})[key] = int(row.count)
        unit_powers_by_manor.setdefault(manor_id, {})[key] = _troop_template_unit_power(row.troop_template)

    candidates: list[_CandidateBot] = []
    for profile in available_profiles:
        bot_manor = profile.manor
        manor_guests = guests_by_manor.get(int(bot_manor.pk), [])
        if not manor_guests:
            continue
        manor_guests.sort(key=lambda guest: (-_guest_power(guest), guest.pk))
        max_squad = max(1, int(getattr(bot_manor, "max_squad_size", 1) or 1))
        squad = manor_guests[:max_squad]

        combat_troops = troops_by_manor.get(int(bot_manor.pk), {})
        if not combat_troops and bot_manor.pk not in preferred_set:
            continue
        unit_powers = unit_powers_by_manor.get(int(bot_manor.pk), {})
        deployable_troops = _scale_loadout_for_squad(combat_troops, squad, 1.0, troop_unit_powers=unit_powers)
        squad_power = sum(_guest_power(guest) for guest in squad)
        deployable_power = squad_power + _troops_power(deployable_troops, unit_powers)
        candidates.append(
            _CandidateBot(
                profile=profile,
                manor=bot_manor,
                guests=squad,
                combat_troops=combat_troops,
                troop_unit_powers=unit_powers,
                squad_power=squad_power,
                deployable_power=deployable_power,
            )
        )
    return candidates


def _evaluate_candidate_configurations(
    cand: _CandidateBot,
    *,
    cand_idx: int,
    target_manor: Manor,
    defender_proxies: list[Any],
    defender_troops: dict[str, int],
    defender_city_defenses: list[Any],
    defender_tech_payload: dict[str, Any],
    config: VirtualPlayerRaidConfig,
    rng: random.Random,
    is_empty_garrison_fallback: bool,
    personality: VirtualPlayerPersonalityConfig = NEUTRAL_PERSONALITY,
) -> tuple[BotRaidMatch | None, bool]:
    """为单个候选虚拟玩家试算兵力档位（必要时小幅缩编门客人数），寻找 45%~65% 挑战区间。"""
    mm = config.matchmaking
    desired_win_rate = effective_target_win_rate(mm.target_win_rate_min, mm.target_win_rate_max, personality)
    best_match: BotRaidMatch | None = None
    best_distance = float("inf")
    hit_sweet_spot = False
    sweet_spot_tolerance = 0.05

    fallback_steps: tuple[float, ...] = ()
    if cand.combat_troops:
        if is_empty_garrison_fallback and not defender_city_defenses:
            cap = min(float(mm.empty_garrison_troop_ratio), float(personality.max_troop_ratio))
            steps_tuple, _ = effective_troop_ratio_steps(mm.troop_ratio_steps, cap)
            steps = list(steps_tuple)
        else:
            steps_tuple, fallback_steps = effective_troop_ratio_steps(mm.troop_ratio_steps, personality.max_troop_ratio)
            steps = list(steps_tuple)
    else:
        steps = [1.0]
    seen_configs: set[tuple[tuple[int, ...], tuple[tuple[str, int], ...]]] = set()

    def _probe(squad: list[Guest], ratio: float, tag: int) -> float | None:
        nonlocal best_match, best_distance, hit_sweet_spot
        loadout = _scale_loadout_for_squad(
            cand.combat_troops,
            squad,
            ratio,
            troop_unit_powers=cand.troop_unit_powers,
        )
        sig = (tuple(guest.pk for guest in squad), tuple(sorted(loadout.items())))
        if sig in seen_configs:
            return None
        seen_configs.add(sig)
        seed_base = rng.randint(1, 1_500_000_000) + cand_idx * 97 + tag * 13
        win_rate = simulate_matchup_win_rate(
            attacker_manor=cand.manor,
            attacker_guests=squad,
            attacker_loadout=loadout,
            defender_manor=target_manor,
            defender_proxies=defender_proxies,
            defender_troops=defender_troops,
            defender_city_defenses=defender_city_defenses,
            defender_tech_payload=defender_tech_payload,
            trials=mm.simulation_trials,
            seed_base=seed_base,
        )
        if mm.min_acceptable_win_rate <= win_rate <= mm.max_acceptable_win_rate:
            in_sweet_spot = mm.target_win_rate_min <= win_rate <= mm.target_win_rate_max
            match = BotRaidMatch(
                attacker_manor=cand.manor,
                guest_ids=tuple(guest.pk for guest in squad),
                troop_loadout=loadout,
                estimated_win_rate=round(win_rate, 4),
                is_empty_garrison_fallback=is_empty_garrison_fallback,
                personality=personality.key,
            )
            dist = abs(win_rate - desired_win_rate)
            if (in_sweet_spot and not hit_sweet_spot) or (in_sweet_spot == hit_sweet_spot and dist < best_distance):
                best_distance = dist
                best_match = match
                if in_sweet_spot:
                    hit_sweet_spot = True
        return win_rate

    lowest_win_rate: float | None = None
    first_win_rate: float | None = None
    for step_idx, ratio in enumerate(steps):
        try:
            win_rate = _probe(cand.guests, ratio, step_idx)
        except Exception:
            logger.warning(
                "Bot raid matchup simulation skipped due to error: attacker=%s defender=%s",
                cand.manor.pk,
                target_manor.pk,
                exc_info=True,
            )
            return best_match, hit_sweet_spot
        if win_rate is None:
            continue
        if first_win_rate is None:
            first_win_rate = win_rate
        lowest_win_rate = win_rate
        if mm.target_win_rate_min <= win_rate <= mm.target_win_rate_max:
            if abs(win_rate - desired_win_rate) <= sweet_spot_tolerance or win_rate <= desired_win_rate:
                return best_match, True
        # 满兵力档位下已经低于底线，降兵力只会更弱，直接结束主档位试算。
        if step_idx == 0 and win_rate < mm.min_acceptable_win_rate:
            break

    if hit_sweet_spot:
        return best_match, True

    # 守备留兵上限导致连底线都达不到时，才回退尝试更高兵力档位（空城无城防场景绝不突破上限）。
    if (
        best_match is None
        and fallback_steps
        and first_win_rate is not None
        and first_win_rate < mm.min_acceptable_win_rate
    ):
        for fb_idx, fb_ratio in enumerate(fallback_steps, start=len(steps) + 1):
            try:
                win_rate = _probe(cand.guests, fb_ratio, fb_idx)
            except Exception:
                return best_match, False
            if win_rate is None:
                continue
            lowest_win_rate = min(lowest_win_rate, win_rate) if lowest_win_rate is not None else win_rate
            if mm.target_win_rate_min <= win_rate <= mm.target_win_rate_max:
                return best_match, True

    # 若降到常规最低兵力仍过强（例如玩家把护院都存在钱庄），继续下探极低兵力/纯门客档位。
    if lowest_win_rate is not None and lowest_win_rate > mm.max_acceptable_win_rate and cand.combat_troops:
        for extra_idx, extra_ratio in enumerate((0.10, 0.0), start=len(steps) + len(fallback_steps) + 2):
            try:
                win_rate = _probe(cand.guests, extra_ratio, extra_idx)
            except Exception:
                return best_match, False
            if win_rate is None:
                continue
            lowest_win_rate = win_rate
            if mm.target_win_rate_min <= win_rate <= mm.target_win_rate_max:
                return best_match, True

    # 若满编即便降到最低兵力仍过强，尝试略微缩减 1~2 名出征门客避免碾压。
    if lowest_win_rate is not None and lowest_win_rate > mm.max_acceptable_win_rate and len(cand.guests) > 1:
        sub_sizes = [size for size in (len(cand.guests) - 1, max(1, len(cand.guests) - 2)) if size < len(cand.guests)]
        seen_sizes: set[int] = set()
        tag_offset = len(steps) + len(fallback_steps) + 6
        for size in sub_sizes:
            if size in seen_sizes:
                continue
            seen_sizes.add(size)
            sub_squad = cand.guests[:size]
            for sub_ratio in (0.70, 0.40, 0.0):
                tag_offset += 1
                try:
                    win_rate = _probe(sub_squad, sub_ratio, tag_offset)
                except Exception:
                    return best_match, False
                if win_rate is not None and mm.target_win_rate_min <= win_rate <= mm.target_win_rate_max:
                    return best_match, True

    return best_match, hit_sweet_spot


def select_bot_raid_match(
    target_manor: Manor,
    *,
    now: datetime | None = None,
    config: VirtualPlayerRaidConfig | None = None,
    rng: random.Random | None = None,
    preferred_bot_manor_id: int | None = None,
    strict_preferred_only: bool = False,
) -> BotRaidMatch | None:
    """为目标真实庄园挑选合规且胜率处于挑战区间的虚拟玩家及出征阵容。"""
    current_time = now or timezone.now()
    resolved_config = config or load_virtual_player_raid_config()
    resolved_rng = rng or random.Random()
    mm = resolved_config.matchmaking

    preferred_ids = (int(preferred_bot_manor_id),) if preferred_bot_manor_id else ()
    candidates = _collect_eligible_candidates(
        target_manor,
        now=current_time,
        preferred_bot_manor_ids=preferred_ids,
        strict_preferred_only=strict_preferred_only,
    )
    if not candidates:
        return None

    defender_guests = _load_defender_lineup_readonly(target_manor)
    is_empty_garrison_fallback = False
    if not defender_guests:
        # 玩家所有门客正在外出打工/踢馆时，按可召回主力阵容匹配同档位强敌：
        # 既防玩家借空城卡出永久免打，又能保证玩家收到来袭警报召回主力后势均力敌。
        defender_guests = _load_recallable_defender_lineup_readonly(target_manor)
        is_empty_garrison_fallback = True
        if not defender_guests:
            # 庄园本身一名门客都没有（纯萌新/刚被清空），不趁火打劫。
            return None

    defender_troops, defender_troop_powers = _load_defender_troops_with_powers(target_manor)
    defender_city_defenses = build_city_defense_combatants(target_manor, side="defender", now=current_time)
    defender_tech_payload = build_player_battle_technology_payload(target_manor)
    defender_proxies = _build_battle_ready_proxies(defender_guests)

    # 若为空城状态，同时设定硬性门客战力封顶，避免超标对手趁虚推平。
    if is_empty_garrison_fallback:
        recallable_guest_power = sum(_guest_power(guest) for guest in defender_guests)
        power_cap = max(recallable_guest_power, 1.0) * mm.empty_garrison_max_power_ratio
        candidates = [cand for cand in candidates if cand.squad_power <= power_cap]
        if not candidates:
            return None

    defender_effective_power = max(
        1.0,
        sum(_guest_power(guest) for guest in defender_guests)
        + _troops_power(defender_troops, defender_troop_powers)
        + _city_defenses_power(defender_city_defenses),
    )
    preferred_archetypes = set(resolved_config.preferred_archetypes)
    prefer_victim = bool(preferred_bot_manor_id) and (
        strict_preferred_only or resolved_rng.random() < resolved_config.victim_retaliation_chance
    )
    target_fill_ratio = compute_manor_resource_fill_ratio(target_manor)
    personality_by_id = {
        cand.manor.pk: resolve_bot_personality(cand.manor.pk, resolved_config.personalities) for cand in candidates
    }
    # 轻微随机扰动候选排序，避免长期反复挑中同一个虚拟玩家穿帮。
    jitter_by_id = {
        cand.manor.pk: 1.0 + resolved_rng.uniform(-_CANDIDATE_SORT_JITTER_SPAN, _CANDIDATE_SORT_JITTER_SPAN)
        for cand in candidates
    }

    def _candidate_sort_key(cand: _CandidateBot) -> tuple[int, int, int, float, int]:
        victim_rank = 0 if (prefer_victim and cand.manor.pk == preferred_bot_manor_id) else 1
        archetype_rank = 0 if cand.profile.archetype in preferred_archetypes else 1
        region_rank = 0 if cand.manor.region == target_manor.region else 1
        personality = personality_by_id[cand.manor.pk]
        ratio = max(1.0, cand.deployable_power * jitter_by_id[cand.manor.pk]) / (
            defender_effective_power * personality.target_power_ratio
        )
        distance = abs(math.log(max(0.05, ratio)))
        distance += personality_matchmaking_distance_adjustment(
            personality,
            target_fill_ratio=target_fill_ratio,
            bot_fill_ratio=compute_manor_resource_fill_ratio(cand.manor),
        )
        return (victim_rank, archetype_rank, region_rank, distance, cand.manor.pk)

    candidates.sort(key=_candidate_sort_key)
    shortlist = candidates[: mm.max_candidates_to_simulate]

    best_match: BotRaidMatch | None = None
    best_distance = float("inf")

    for cand_idx, cand in enumerate(shortlist):
        personality = personality_by_id[cand.manor.pk]
        cand_match, hit_sweet_spot = _evaluate_candidate_configurations(
            cand,
            cand_idx=cand_idx,
            target_manor=target_manor,
            defender_proxies=defender_proxies,
            defender_troops=defender_troops,
            defender_city_defenses=defender_city_defenses,
            defender_tech_payload=defender_tech_payload,
            config=resolved_config,
            rng=resolved_rng,
            is_empty_garrison_fallback=is_empty_garrison_fallback,
            personality=personality,
        )
        if cand_match is None:
            continue
        if hit_sweet_spot:
            return cand_match
        if cand_match.estimated_win_rate is not None:
            desired_win_rate = effective_target_win_rate(mm.target_win_rate_min, mm.target_win_rate_max, personality)
            dist = abs(cand_match.estimated_win_rate - desired_win_rate)
            if dist < best_distance:
                best_distance = dist
                best_match = cand_match

    return best_match
