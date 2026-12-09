from __future__ import annotations

import logging
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from core.config import GUEST
from core.exceptions import GuestNotRequirementError
from core.utils.cache_lock import acquire_best_effort_lock, release_best_effort_lock
from core.utils.db_locks import self_lock_targets
from gameplay.models import (
    ArenaLadderLineupSlot,
    ArenaLadderParticipant,
    ArenaLadderSeason,
    BotRuntimeRoutingState,
    ItemTemplate,
    Manor,
)
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.arena.virtual_lineups import snapshot_power
from gameplay.services.manor.naming import is_manor_name_available, validate_manor_name
from gameplay.services.virtual_player_core.config import BootstrapMode, MaintenanceMode
from gameplay.services.virtual_player_core.identity import (
    ManorNameDiversityTracker,
    extract_manor_name_stem,
    generate_unique_manor_name,
)
from gameplay.services.virtual_player_core.profile_store import (
    create_dedicated_ladder_bot_profile,
    normalize_dedicated_ladder_rookie_profiles,
)
from gameplay.services.virtual_player_core.selectors import (
    count_dedicated_ladder_bot_profiles_by_tier,
    get_ladder_bot_meta_by_manor_ids,
    list_active_ordinary_bot_manor_ids,
    list_active_ordinary_bot_manors_for_ladder,
    list_active_real_manor_ids_for_ladder,
    list_dedicated_ladder_bot_manors,
)
from gameplay.services.virtual_player_core.skill_policy import (
    extract_skill_book_skill_key,
    is_virtual_player_skill_allowed,
)
from guests.growth_engine import allocate_level_up_attributes, apply_training_completion, reroll_guest_growth
from guests.models import (
    GearItem,
    GearSlot,
    GearTemplate,
    Guest,
    GuestArchetype,
    GuestRarity,
    GuestSkill,
    GuestStatus,
    GuestTemplate,
    Skill,
    SkillKind,
)
from guests.rarity import GUEST_RARITY_ORDER
from guests.services.custom_guest import CUSTOM_GUEST_TEMPLATE_KEYS
from guests.services.equipment_stats import apply_set_bonuses, apply_template_stats_to_guest, slot_capacity
from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
from guests.services.skills import (
    NO_ACTIVE_SKILL_PASSIVE_KEYS,
    assert_guest_meets_skill_requirements,
    collect_non_equipment_skill_attributes,
    is_unforgettable_skill,
)
from guests.services.training import auto_allocate_bot_manor_guest_points_locked, auto_allocate_guest_attribute_points

from .ladder_core import (
    _reset_participant_daily_counters_if_needed,
    compute_ladder_score_deltas,
    get_or_create_active_ladder_season,
    get_or_create_participant_locked,
    invalidate_manor_ladder_tier_cache,
    reconcile_wending_tier_boundary,
    save_ladder_lineup,
    sync_participant_tier_locked,
)
from .ladder_rules import (
    get_tier_by_key,
    get_unified_lineup_caps,
    load_arena_ladder_rules,
    resolve_tier_for_score,
    tier_order,
)

logger = logging.getLogger(__name__)

_DEDICATED_ARCHETYPES = ("balanced", "dojo", "guard", "rich")
_EQUIP_SLOTS_SINGLE = (
    GearSlot.WEAPON,
    GearSlot.ARMOR,
    GearSlot.HELMET,
    GearSlot.SHOES,
    GearSlot.MOUNT,
)
_EQUIP_SLOTS_SET = frozenset({GearSlot.WEAPON, GearSlot.ARMOR, GearSlot.HELMET, GearSlot.SHOES})
_EQUIP_SLOTS_ALL = (
    *_EQUIP_SLOTS_SINGLE,
    GearSlot.ORNAMENT,
    GearSlot.DEVICE,
)
_RARITY_RANK: dict[str, int] = {rarity: idx for idx, rarity in enumerate(GUEST_RARITY_ORDER)}
_MAX_XISUIDAN_PER_GUEST = 10
_POWER_CAP_MULTIPLIER = 1.05
_TOP_BENCHMARK_QUANTILE = 0.95
_TOP_BENCHMARK_OUTLIER_SAMPLE_THRESHOLD = 20
_TOP_POWER_TO_P90_CAP_RATIO = 1.35
_CORE_ROSTER_SIZE = 10
_RESERVE_XISUIDAN_RATIO = 0.75
_RESERVE_EXTRA_GEAR_RATIO = 0.70
_SKILL_PREFERENCE_QUANTILE_THRESHOLD = 0.80
_VIRTUAL_SCORE_SOFT_CEILING_OFFSET = 600
_ROOKIE_QUANTILE_THRESHOLD = 0.50
_ROOKIE_SCORE_SOFT_CEILING = 900
_LADDER_VIRTUAL_SYNC_LOCK_KEY = "arena_ladder:virtual_pool_sync"
_LADDER_VIRTUAL_SYNC_LOCK_TIMEOUT = 600


def _is_rookie_quantile(quantile: float) -> bool:
    return float(quantile) < _ROOKIE_QUANTILE_THRESHOLD


def _rookie_score_ceiling_for_quantile(quantile: float, *, max_ceiling: int) -> int:
    """按游侠常驻新秀实力分位分层设定积分软顶，避免低战新秀全部挤到 900 分导致 0 分萌新过快被吹进校尉。"""
    q = max(0.05, min(0.49, float(quantile)))
    if q < 0.14:
        cap = 300
    elif q < 0.23:
        cap = 450
    elif q < 0.32:
        cap = 600
    elif q < 0.41:
        cap = 750
    else:
        cap = _ROOKIE_SCORE_SOFT_CEILING
    return min(int(max_ceiling), cap)


@dataclass(frozen=True)
class LadderRealBenchmark:
    sample_count: int
    p50_guest_count: int
    p90_guest_count: int
    p50_avg_level: int
    p90_avg_level: int
    p98_avg_level: int
    p50_high_rarity_ratio: float
    p90_high_rarity_ratio: float
    p50_guest_power: int
    p90_guest_power: int
    p98_guest_power: int
    p50_xisuidan: float
    p90_xisuidan: float
    p50_gear_count: float
    p90_gear_count: float


def _percentile(values: list[float], q: float, default: float) -> float:
    if not values:
        return default
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return float(ordered[idx])


def _robust_top_percentile(
    values: list[float],
    default: float,
    *,
    p90_value: float | None = None,
    p90_cap_ratio: float | None = None,
) -> float:
    """计算抗单一巨佬离群值拉偏的稳健头部锚点（小样本去极值 + p95 + 相对 p90 护栏）。"""
    if not values:
        return default
    ordered = sorted(values)
    p90 = float(p90_value) if p90_value is not None else _percentile(ordered, 0.90, default)
    if len(ordered) < 5:
        top_val = p90
    elif len(ordered) < _TOP_BENCHMARK_OUTLIER_SAMPLE_THRESHOLD:
        # 5~19 人中小样本时剔除最高 1 名孤立样本再取 p95，防止单个超级巨佬抬飞几十名高分位宿敌
        top_val = _percentile(ordered[:-1], _TOP_BENCHMARK_QUANTILE, default)
    else:
        top_val = _percentile(ordered, _TOP_BENCHMARK_QUANTILE, default)
    if p90_cap_ratio is not None and p90 > 0.0:
        top_val = min(top_val, p90 * p90_cap_ratio)
    return max(p90, top_val)


def _rarity_rank(rarity: str) -> int:
    return _RARITY_RANK.get(str(rarity or "").lower(), 0)


def sample_real_ladder_benchmarks(
    season: ArenaLadderSeason,
    *,
    rules: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> LadderRealBenchmark:
    """采样近 N 天活跃真人的等级、稀有度、单门客真实战力、装备与洗髓分位，闭环锚定排位宿敌。"""
    resolved = rules or load_arena_ladder_rules()
    current_time = now or timezone.now()
    sample_days = int(resolved["virtual_players"]["real_sample_days"])
    min_prestige = int(resolved["entry"]["min_prestige"])
    cutoff = current_time - timedelta(days=sample_days)

    real_manor_ids = list(
        ArenaLadderParticipant.objects.filter(
            season=season,
            is_virtual=False,
            matches_played__gt=0,
            updated_at__gte=cutoff,
        ).values_list("manor_id", flat=True)[:200]
    )
    if len(real_manor_ids) < 5:
        extra_ids = list_active_real_manor_ids_for_ladder(
            min_prestige=min_prestige,
            active_after=cutoff,
            exclude_manor_ids=[int(mid) for mid in real_manor_ids],
            limit=max(0, 50 - len(real_manor_ids)),
        )
        real_manor_ids.extend(extra_ids)

    guest_counts: list[float] = []
    avg_levels: list[float] = []
    high_rarity_ratios: list[float] = []
    avg_powers: list[float] = []
    avg_xisuidans: list[float] = []
    avg_gears: list[float] = []

    if real_manor_ids:
        guests_by_manor: dict[int, list[Guest]] = {}
        qs = (
            Guest.objects.filter(manor_id__in=real_manor_ids)
            .select_related("template")
            .prefetch_related("skills", "gear_items__template")
            .order_by("manor_id", "-level", "id")
        )
        for guest in qs:
            bucket = guests_by_manor.setdefault(int(guest.manor_id), [])
            if len(bucket) < 20:
                bucket.append(guest)

        for guests in guests_by_manor.values():
            if not guests:
                continue
            guest_counts.append(float(len(guests)))
            avg_levels.append(sum(int(g.level) for g in guests) / len(guests))
            high_cnt = sum(1 for g in guests if str(g.rarity) in {GuestRarity.PURPLE, GuestRarity.ORANGE})
            high_rarity_ratios.append(high_cnt / len(guests))
            avg_xisuidans.append(sum(int(g.xisuidan_used) for g in guests) / len(guests))
            avg_gears.append(sum(len(list(g.gear_items.all())) for g in guests) / len(guests))
            powers = [
                int(snapshot_power(build_entry_guest_snapshot(g, use_prefetched_skills=True), formula_version=2))
                for g in guests
            ]
            avg_powers.append(sum(powers) / len(powers))

    sample_count = len(guest_counts)
    # 只要有 3 名以上活跃真人就 100% 锚定全服真实阶段，避免冷启动默认值压爆新服或拖慢老服
    weight = min(1.0, sample_count / 3.0)

    def _blend(real_val: float, baseline: float) -> float:
        return real_val * weight + baseline * (1.0 - weight)

    raw_p90_lvl = _percentile(avg_levels, 0.90, 62.0)
    raw_top_lvl = _robust_top_percentile(avg_levels, 78.0, p90_value=raw_p90_lvl)
    p50_lvl = max(10, min(100, int(round(_blend(_percentile(avg_levels, 0.50, 35.0), 35.0)))))
    p90_lvl = max(p50_lvl, min(100, int(round(_blend(raw_p90_lvl, 62.0)))))
    # 字段沿用 p98_avg_level / p98_guest_power 以保持向后兼容，实际值为抗孤立巨佬拉偏的稳健 p95 头部锚点
    p98_lvl = max(p90_lvl, min(100, int(round(_blend(raw_top_lvl, 78.0)))))

    raw_p90_pwr = _percentile(avg_powers, 0.90, 2600.0)
    raw_top_pwr = _robust_top_percentile(
        avg_powers,
        3600.0,
        p90_value=raw_p90_pwr,
        p90_cap_ratio=_TOP_POWER_TO_P90_CAP_RATIO,
    )
    p50_pwr = max(300, int(round(_blend(_percentile(avg_powers, 0.50, 1400.0), 1400.0))))
    p90_pwr = max(p50_pwr, int(round(_blend(raw_p90_pwr, 2600.0))))
    p98_pwr = max(p90_pwr, int(round(_blend(raw_top_pwr, 3600.0))))

    # 冷启动与下限均贴合真实玩家门客规模，杜绝游戏初期专属宿敌门客人数虚高碾压真人
    p50_guests = max(2, min(20, int(round(_blend(_percentile(guest_counts, 0.50, 5.0), 5.0)))))
    p90_guests = max(p50_guests, min(20, int(round(_blend(_percentile(guest_counts, 0.90, 8.0), 8.0)))))

    return LadderRealBenchmark(
        sample_count=sample_count,
        p50_guest_count=p50_guests,
        p90_guest_count=p90_guests,
        p50_avg_level=p50_lvl,
        p90_avg_level=p90_lvl,
        p98_avg_level=p98_lvl,
        p50_high_rarity_ratio=max(0.10, min(0.85, _blend(_percentile(high_rarity_ratios, 0.50, 0.25), 0.25))),
        p90_high_rarity_ratio=max(0.25, min(0.95, _blend(_percentile(high_rarity_ratios, 0.90, 0.55), 0.55))),
        p50_guest_power=p50_pwr,
        p90_guest_power=p90_pwr,
        p98_guest_power=p98_pwr,
        p50_xisuidan=max(0.0, min(10.0, _blend(_percentile(avg_xisuidans, 0.50, 0.5), 0.5))),
        p90_xisuidan=max(0.0, min(10.0, _blend(_percentile(avg_xisuidans, 0.90, 3.0), 3.0))),
        p50_gear_count=max(2.0, min(11.0, _blend(_percentile(avg_gears, 0.50, 4.0), 4.0))),
        p90_gear_count=max(4.0, min(11.0, _blend(_percentile(avg_gears, 0.90, 7.0), 7.0))),
    )


def _split_guests_for_two_teams(
    guest_ids_by_power: list[int],
    *,
    archetype: str,
    max_per_team: int,
) -> tuple[list[int], list[int]]:
    """按虚拟人画像生成差异化双队车轮阵型（均衡 50/50、武馆 65/35、护院 40/60）。"""
    total = len(guest_ids_by_power)
    if total <= 1:
        return list(guest_ids_by_power), []

    cap_team = max(1, min(total - 1, int(max_per_team)))
    if archetype == "dojo":
        t1_size = max(1, min(cap_team, int(round(total * 0.65))))
        return guest_ids_by_power[:t1_size], guest_ids_by_power[t1_size : t1_size + cap_team]
    if archetype == "guard":
        t1_size = max(1, min(cap_team, int(round(total * 0.40))))
        t2_size = min(cap_team, total - t1_size)
        guard_t2 = guest_ids_by_power[:t2_size]
        guard_t1 = guest_ids_by_power[t2_size : t2_size + cap_team]
        return guard_t1, guard_t2

    t1: list[int] = []
    t2: list[int] = []
    for idx, gid in enumerate(guest_ids_by_power):
        prefer_t1 = (idx % 4) in {0, 3}
        if prefer_t1 and len(t1) < cap_team:
            t1.append(gid)
        elif len(t2) < cap_team:
            t2.append(gid)
        else:
            t1.append(gid)
    if not t2 and len(t1) >= 2:
        t2.append(t1.pop())
    return t1, t2


def _purge_disallowed_virtual_skills_for_manor(manor: Manor) -> int:
    """清理普通复用 Bot 门客身上历史残留的 BOSS/任务专属技能，防止同步进排位快照。"""
    links = list(GuestSkill.objects.filter(guest__manor=manor).select_related("skill"))
    removed = 0
    for link in links:
        if not is_virtual_player_skill_allowed(str(link.skill.key or "")):
            link.delete()
            removed += 1
    return removed


def sync_virtual_participant_lineup(
    manor: Manor,
    *,
    tier_key: str,
    archetype: str,
    rules: dict[str, Any] | None = None,
    mutate_live_guests: bool = True,
) -> bool:
    """为虚拟玩家按段位上限同步双队攻防快照；仅在允许时原地补点与清违规技能。"""
    resolved = rules or load_arena_ladder_rules()
    if mutate_live_guests:
        with transaction.atomic():
            locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
            _purge_disallowed_virtual_skills_for_manor(locked_manor)
            auto_allocate_bot_manor_guest_points_locked(locked_manor)

    del tier_key
    max_total, max_per_team = get_unified_lineup_caps(rules=resolved)

    guests = list(
        Guest.objects.filter(manor=manor)
        .select_related("template")
        .prefetch_related("skills", "gear_items__template")
        .order_by("-level", "id")
    )
    if not guests:
        return False

    scored: list[tuple[int, int]] = []
    for guest in guests:
        snap = build_entry_guest_snapshot(guest, use_prefetched_skills=True)
        scored.append((int(snapshot_power(snap, formula_version=2)), int(guest.pk)))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen_ids = [gid for _, gid in scored[:max_total]]

    t1, t2 = _split_guests_for_two_teams(chosen_ids, archetype=archetype, max_per_team=max_per_team)
    save_ladder_lineup(
        manor,
        side=ArenaLadderLineupSlot.Side.ATTACK,
        team1_guest_ids=t1,
        team2_guest_ids=t2,
        skip_prestige_check=True,
    )
    save_ladder_lineup(
        manor,
        side=ArenaLadderLineupSlot.Side.DEFENSE,
        team1_guest_ids=t1,
        team2_guest_ids=t2,
        skip_prestige_check=True,
    )
    return True


def _infer_ladder_prestige_band(prestige: int) -> str:
    from gameplay.services.virtual_player_core.config import load_virtual_player_v2_config

    value = max(0, int(prestige or 0))
    v2_config = load_virtual_player_v2_config()
    if v2_config is not None:
        return v2_config.band_for_prestige(value).name
    return "newbie"


def _pick_natural_manor_name(
    rng: random.Random,
    existing_names: set[str],
    *,
    existing_stems: set[str] | None = None,
    prestige_band: str | None = None,
    diversity_tracker: ManorNameDiversityTracker | None = None,
) -> str:
    if existing_stems is None:
        db_names = [
            str(name).strip()
            for name in Manor.objects.exclude(name="").values_list("name", flat=True)
            if name and str(name).strip()
        ]
        existing_names.update(db_names)
        resolved_stems = {stem for name in existing_names if (stem := extract_manor_name_stem(name))}
    else:
        resolved_stems = existing_stems

    existing_names_lower = {str(name).strip().lower() for name in existing_names if str(name).strip()}
    resolved_tracker = (
        diversity_tracker
        if diversity_tracker is not None
        else ManorNameDiversityTracker.from_names(existing_names_lower)
    )
    for _ in range(20):
        candidate = generate_unique_manor_name(
            rng,
            existing_names_lower=existing_names_lower,
            existing_stems=resolved_stems,
            prestige_band=prestige_band,
            validator=validate_manor_name,
            diversity_tracker=resolved_tracker,
        )
        if is_manor_name_available(candidate):
            existing_names.add(candidate)
            stem = extract_manor_name_stem(candidate)
            if stem:
                resolved_stems.add(stem)
            return candidate
        existing_names.add(candidate)
        existing_names_lower.add(candidate.lower())
        stem = extract_manor_name_stem(candidate)
        if stem:
            resolved_stems.add(stem)

    raise RuntimeError("Failed to generate a unique ladder rival manor name")


def _eligible_guest_templates_by_rarity() -> dict[str, list[GuestTemplate]]:
    """加载可用于排位宿敌的常规可招募门客模板（排除全服唯一、专属模板与副本 BOSS/NPC）。"""
    by_rarity: dict[str, list[GuestTemplate]] = {}
    qs = GuestTemplate.objects.filter(is_world_unique=False, recruitable=True).order_by("id")
    if not qs.exists():
        qs = GuestTemplate.objects.filter(is_world_unique=False).order_by("id")
    for tpl in qs:
        key = str(tpl.key or "")
        if key in CUSTOM_GUEST_TEMPLATE_KEYS or key.startswith("custom_"):
            continue
        by_rarity.setdefault(str(tpl.rarity), []).append(tpl)
    return by_rarity


def _eligible_gear_templates_by_slot() -> dict[str, list[GearTemplate]]:
    """按全部 7 个真实装备槽位加载模板（含鞋子 shoes、饰品 ornament、器械 device），按品质与需求等级降序。"""
    grouped: dict[str, list[GearTemplate]] = {}
    for tpl in GearTemplate.objects.filter(slot__in=_EQUIP_SLOTS_ALL).order_by("id"):
        grouped.setdefault(str(tpl.slot), []).append(tpl)
    for templates in grouped.values():
        templates.sort(key=lambda t: (-_rarity_rank(str(t.rarity)), -int(t.required_level), int(t.pk)))
    return grouped


def _load_book_skill_keys() -> set[str]:
    """加载全服真实技能书对应的技能 key 集合（与正常玩家可学范围严格一致）。"""
    payloads = ItemTemplate.objects.filter(effect_type=ItemTemplate.EffectType.SKILL_BOOK).values_list(
        "effect_payload", flat=True
    )
    keys: set[str] = set()
    for payload in payloads:
        skill_key = extract_skill_book_skill_key(payload)
        if skill_key and is_virtual_player_skill_allowed(skill_key):
            keys.add(skill_key)
    return keys


def _eligible_skills() -> list[Skill]:
    book_skill_keys = _load_book_skill_keys()
    skills = [
        skill
        for skill in Skill.objects.all().order_by("id")
        if is_virtual_player_skill_allowed(skill.key, book_skill_keys=book_skill_keys)
    ]
    skills.sort(key=lambda s: (-_rarity_rank(str(s.rarity)), -int(s.base_power), int(s.pk)))
    return skills


def _rookie_max_rarity_for_quantile(quantile: float) -> str:
    """游侠常驻新秀各分位允许保留的最高门客品阶（用于老服存量超标新秀自愈收敛）。"""
    q = float(quantile)
    if q < 0.14:
        return GuestRarity.GRAY
    if q < 0.30:
        return GuestRarity.GREEN
    if q < 0.43:
        return GuestRarity.BLUE
    return GuestRarity.PURPLE


def _choose_rarity_for_quantile(
    quantile: float,
    *,
    slot_idx: int,
    rng: random.Random,
    benchmark: LadderRealBenchmark,
) -> str:
    roll = rng.random()
    if _is_rookie_quantile(quantile):
        if quantile < 0.14:
            # 初入茅庐（3~4 名黑/灰门客，贴合刚满 500 声望尚未配齐装的萌新）
            return GuestRarity.BLACK if roll < 0.70 else GuestRarity.GRAY
        if quantile < 0.23:
            # 初出江湖（4~5 名黑/灰为主、少量绿将，贴合第 1~2 天商铺装新手）
            if roll < 0.30:
                return GuestRarity.BLACK
            return GuestRarity.GRAY if roll < 0.80 else GuestRarity.GREEN
        if quantile < 0.30:
            # 小试牛刀下段（灰/绿将过渡，错峰避开 q=0.32 装备/技能台阶）
            if roll < 0.10:
                return GuestRarity.BLACK
            return GuestRarity.GRAY if roll < 0.50 else GuestRarity.GREEN
        if quantile < 0.36:
            # 小试牛刀上段 / 江湖新锐衔接（绿将为主，少量灰/蓝将平滑过桥）
            if roll < 0.15:
                return GuestRarity.GRAY
            return GuestRarity.GREEN if roll < 0.75 else GuestRarity.BLUE
        if quantile < 0.43:
            # 江湖新锐（绿/蓝将平滑进阶，错峰避开 q=0.41 档位分界）
            return GuestRarity.GREEN if roll < 0.45 else GuestRarity.BLUE
        # 游侠劲敌（蓝将为主、少量绿/紫将，平滑衔接校尉段位）
        if roll < 0.20:
            return GuestRarity.GREEN
        return GuestRarity.BLUE if roll < 0.90 else GuestRarity.PURPLE

    high_ratio = benchmark.p50_high_rarity_ratio + (
        benchmark.p90_high_rarity_ratio - benchmark.p50_high_rarity_ratio
    ) * max(0.0, min(1.0, (quantile - 0.5) / 0.45))
    if quantile >= 0.85 and slot_idx < 6 and roll < min(0.35, high_ratio * 0.5):
        return GuestRarity.ORANGE
    if roll < high_ratio:
        return GuestRarity.PURPLE
    if roll < min(0.92, high_ratio + 0.42):
        return GuestRarity.BLUE
    return GuestRarity.GREEN


def _target_gear_rarity_for_guest(*, guest_level: int, quantile: float) -> str:
    """结合门客当前等级与目标分位确定合理穿装品质，避免低级门客穿神装或满级穿绿装。"""
    if _is_rookie_quantile(quantile):
        if quantile < 0.18:
            return GuestRarity.GRAY
        if quantile < 0.43 or guest_level < 31:
            return GuestRarity.GREEN
        return GuestRarity.BLUE
    if guest_level < 20:
        return GuestRarity.GREEN
    if guest_level < 40:
        return GuestRarity.BLUE if quantile >= 0.65 else GuestRarity.GREEN
    if guest_level < 65:
        return GuestRarity.PURPLE if quantile >= 0.72 else GuestRarity.BLUE
    if quantile >= 0.88:
        return GuestRarity.ORANGE
    if quantile >= 0.65:
        return GuestRarity.PURPLE
    return GuestRarity.BLUE


def _pick_compliant_gear_template(
    slot_templates: list[GearTemplate],
    *,
    guest_level: int,
    max_rarity_rank: int,
    preferred_set_key: str,
    exclude_template_ids: set[int],
    rng: random.Random,
) -> GearTemplate | None:
    """挑选严格满足 required_level <= guest_level 且不越界品质的装备（优先同套装）。"""
    eligible = [
        tpl
        for tpl in slot_templates
        if int(tpl.required_level) <= guest_level
        and _rarity_rank(str(tpl.rarity)) <= max_rarity_rank
        and int(tpl.pk) not in exclude_template_ids
    ]
    if not eligible:
        # 若该槽位无匹配品质，放宽至满足等级条件的最低可用装
        eligible = [
            tpl
            for tpl in slot_templates
            if int(tpl.required_level) <= guest_level and int(tpl.pk) not in exclude_template_ids
        ]
    if not eligible:
        return None

    best_rarity = max(_rarity_rank(str(t.rarity)) for t in eligible)
    top_tier = [t for t in eligible if _rarity_rank(str(t.rarity)) == best_rarity]

    if preferred_set_key:
        set_matches = [t for t in top_tier if str(t.set_key or "") == preferred_set_key]
        if set_matches:
            best_req = max(int(t.required_level) for t in set_matches)
            best_band = [t for t in set_matches if int(t.required_level) >= max(1, best_req - 10)]
            return rng.choice(best_band)

    best_req = max(int(t.required_level) for t in top_tier)
    best_band = [t for t in top_tier if int(t.required_level) >= max(1, best_req - 10)]
    set_candidates = [t for t in best_band if str(t.set_key or "")]
    if set_candidates and best_rarity >= _rarity_rank(GuestRarity.BLUE):
        return rng.choice(set_candidates)
    return rng.choice(best_band)


def _sync_guest_gears_compliant(
    *,
    manor: Manor,
    guest: Guest,
    existing_items: list[GearItem],
    gears_by_slot: dict[str, list[GearTemplate]],
    quantile: float,
    target_multi_ornaments: int,
    target_multi_devices: int,
    power_capped: bool,
    rng: random.Random,
) -> int:
    """严格按等级/槽位容量同步装备：清理越级旧装、缺槽补装、高品质套装平滑换代。"""
    guest_level = int(guest.level)
    desired_rarity = _target_gear_rarity_for_guest(guest_level=guest_level, quantile=quantile)
    max_rarity_rank = _rarity_rank(desired_rarity)

    items_by_slot: dict[str, list[GearItem]] = {}
    for item in existing_items:
        items_by_slot.setdefault(str(item.template.slot), []).append(item)

    updates: set[str] = set()
    changed = 0

    is_rookie = _is_rookie_quantile(quantile)
    if quantile < 0.08:
        active_single_slots: tuple[str, ...] = ()
    elif quantile < 0.14:
        active_single_slots = (GearSlot.WEAPON,)
    elif quantile < 0.22:
        active_single_slots = (GearSlot.WEAPON, GearSlot.ARMOR)
    elif quantile < 0.34:
        active_single_slots = (GearSlot.WEAPON, GearSlot.ARMOR, GearSlot.HELMET)
    elif quantile < 0.40:
        active_single_slots = (GearSlot.WEAPON, GearSlot.ARMOR, GearSlot.HELMET, GearSlot.SHOES)
    else:
        active_single_slots = _EQUIP_SLOTS_SINGLE
    slot_targets: list[tuple[str, int]] = [
        *((slot, 1) for slot in active_single_slots),
        (GearSlot.ORNAMENT, min(slot_capacity(GearSlot.ORNAMENT), target_multi_ornaments)),
        (GearSlot.DEVICE, min(slot_capacity(GearSlot.DEVICE), target_multi_devices)),
    ]
    slot_target_map: dict[str, int] = dict(slot_targets)

    # 1. 先检查并卸下任何违规越级装（required_level > guest_level）、超容量多余装，以及新秀超档位/超品质旧装
    for slot, slot_items in list(items_by_slot.items()):
        cap = slot_capacity(slot)
        if is_rookie:
            cap = min(cap, int(slot_target_map.get(slot, 0)))
        kept: list[GearItem] = []
        for idx, item in enumerate(slot_items):
            over_rookie_rarity = is_rookie and _rarity_rank(str(item.template.rarity)) > max_rarity_rank
            if int(item.template.required_level) > guest_level or idx >= cap or over_rookie_rarity:
                updates.update({"attack_bonus", "defense_bonus"})
                apply_template_stats_to_guest(guest, item.template, -1, updates)
                item.delete()
                changed += 1
            else:
                kept.append(item)
        items_by_slot[slot] = kept

    # 识别当前 4 件套倾向 set_key（让高分位宿敌自然凑齐 2/4 件套效果）
    preferred_set_key = ""
    for set_slot in _EQUIP_SLOTS_SET:
        for item in items_by_slot.get(set_slot, []):
            sk = str(item.template.set_key or "")
            if sk and _rarity_rank(str(item.template.rarity)) >= max_rarity_rank - 1:
                preferred_set_key = sk
                break
        if preferred_set_key:
            break

    # 2. 按槽位目标数量补装或换代升级（触顶战力护栏时：新秀暂停继续补装，中高段宿敌仅补空基础槽不换高品装）
    for slot, desired_count in slot_targets:
        if desired_count <= 0:
            continue
        pool = gears_by_slot.get(slot) or []
        if not pool:
            continue
        worn = items_by_slot.setdefault(slot, [])
        worn_tpl_ids = {int(item.template_id) for item in worn}
        use_set_key = preferred_set_key if slot in _EQUIP_SLOTS_SET else ""

        # 2a. 空位补装
        while len(worn) < desired_count:
            if power_capped and (is_rookie or slot in {GearSlot.ORNAMENT, GearSlot.DEVICE}):
                break
            picked = _pick_compliant_gear_template(
                pool,
                guest_level=guest_level,
                max_rarity_rank=max_rarity_rank,
                preferred_set_key=use_set_key,
                exclude_template_ids=worn_tpl_ids,
                rng=rng,
            )
            if picked is None:
                break
            new_item = GearItem.objects.create(manor=manor, guest=guest, template=picked)
            updates.update({"attack_bonus", "defense_bonus"})
            apply_template_stats_to_guest(guest, picked, 1, updates)
            worn.append(new_item)
            worn_tpl_ids.add(int(picked.pk))
            if not preferred_set_key and slot in _EQUIP_SLOTS_SET and picked.set_key:
                preferred_set_key = str(picked.set_key)
            changed += 1

        # 2b. 已穿旧装若品质或需求等级明显落后，平滑换代升级
        if not power_capped and worn:
            worst = min(worn, key=lambda it: (_rarity_rank(str(it.template.rarity)), int(it.template.required_level)))
            worst_rank = _rarity_rank(str(worst.template.rarity))
            worst_req = int(worst.template.required_level)
            if worst_rank < max_rarity_rank or (guest_level - worst_req >= 20):
                picked = _pick_compliant_gear_template(
                    pool,
                    guest_level=guest_level,
                    max_rarity_rank=max_rarity_rank,
                    preferred_set_key=use_set_key,
                    exclude_template_ids=worn_tpl_ids,
                    rng=rng,
                )
                if picked is not None and (
                    _rarity_rank(str(picked.rarity)) > worst_rank
                    or (_rarity_rank(str(picked.rarity)) == worst_rank and int(picked.required_level) >= worst_req + 15)
                ):
                    updates.update({"attack_bonus", "defense_bonus"})
                    apply_template_stats_to_guest(guest, worst.template, -1, updates)
                    worst.delete()
                    worn.remove(worst)
                    new_item = GearItem.objects.create(manor=manor, guest=guest, template=picked)
                    apply_template_stats_to_guest(guest, picked, 1, updates)
                    worn.append(new_item)
                    if not preferred_set_key and slot in _EQUIP_SLOTS_SET and picked.set_key:
                        preferred_set_key = str(picked.set_key)
                    changed += 1

    if updates:
        guest.save(update_fields=sorted(updates))
    if changed > 0:
        all_current_items = [item for slot_items in items_by_slot.values() for item in slot_items]
        apply_set_bonuses(guest, gear_items=all_current_items, persist=True)
        prefetched_cache = getattr(guest, "_prefetched_objects_cache", None)
        if isinstance(prefetched_cache, dict):
            prefetched_cache.pop("gear_items", None)
    return changed


def _skill_meets_guest_requirements(
    skill: Skill,
    guest: Guest,
    *,
    non_equipment_attributes: dict[str, int] | None = None,
    learned_skill_keys: set[str] | None = None,
) -> bool:
    try:
        assert_guest_meets_skill_requirements(
            guest,
            skill,
            non_equipment_attributes=non_equipment_attributes,
            learned_skill_keys=learned_skill_keys,
        )
    except GuestNotRequirementError:
        return False
    return True


def _classify_skill_affinity(skill: Skill) -> str:
    """基于技能伤害公式与门槛字段判定其定位倾向：military / civil / hybrid / defense_support / neutral。"""
    formula = skill.damage_formula if isinstance(skill.damage_formula, dict) else {}
    ally_min = formula.get("ally_min")
    if isinstance(ally_min, dict):
        stats = {str(x).lower() for x in (ally_min.get("stats") or [])}
        if "force" in stats and "intellect" in stats:
            return "hybrid"

    ally = formula.get("ally")
    if isinstance(ally, dict) and ally:
        force_coef = float(ally.get("force") or 0.0)
        intellect_coef = float(ally.get("intellect") or 0.0)
        if force_coef > 0.0 and force_coef >= intellect_coef * 1.5:
            return "military"
        if intellect_coef > 0.0 and intellect_coef >= force_coef * 1.5:
            return "civil"
        if force_coef > 0.0 and intellect_coef > 0.0:
            return "hybrid"

    req_force = int(getattr(skill, "required_force", 0) or 0)
    req_intellect = int(getattr(skill, "required_intellect", 0) or 0)
    req_defense = int(getattr(skill, "required_defense", 0) or 0)
    if req_force > req_intellect and req_force > 0:
        return "military"
    if req_intellect > req_force and req_intellect > 0:
        return "civil"
    passive_cfg = skill.passive_config if isinstance(skill.passive_config, dict) else {}
    if req_defense > 0 or passive_cfg.get("active") or passive_cfg.get("triggers"):
        return "defense_support"
    return "neutral"


def _is_skill_mismatched_for_guest(skill: Skill, guest: Guest) -> bool:
    archetype = str(guest.archetype or "").lower()
    affinity = _classify_skill_affinity(skill)
    if archetype == GuestArchetype.MILITARY and affinity == "civil":
        return True
    if archetype == GuestArchetype.CIVIL and affinity == "military":
        return True
    return False


def _skill_preference_weight(
    skill: Skill,
    guest: Guest,
    *,
    existing_skills: Sequence[Skill],
) -> float:
    """为高分位宿敌门客计算技能契合权重（文/武主属性匹配 + 主动/被动结构均衡 + 控制/辅助加成）。"""
    archetype = str(guest.archetype or "").lower()
    affinity = _classify_skill_affinity(skill)
    if (archetype == GuestArchetype.MILITARY and affinity == "military") or (
        archetype == GuestArchetype.CIVIL and affinity == "civil"
    ):
        weight = 4.0
    elif affinity == "hybrid":
        force_val = max(0, int(getattr(guest, "force", 0) or 0))
        intellect_val = max(0, int(getattr(guest, "intellect", 0) or 0))
        max_attr = max(1, force_val, intellect_val)
        weight = 3.5 if min(force_val, intellect_val) >= max_attr * 0.75 else 1.2
    elif affinity in {"defense_support", "neutral"}:
        weight = 1.8
    else:
        weight = 0.15

    kind = str(getattr(skill, "kind", SkillKind.ACTIVE) or SkillKind.ACTIVE).lower()
    is_passive = kind == SkillKind.PASSIVE
    passive_cfg = skill.passive_config if isinstance(skill.passive_config, dict) else {}
    is_support_active = (not is_passive) and bool(passive_cfg.get("active"))

    active_cnt = sum(
        1
        for sk in existing_skills
        if str(getattr(sk, "kind", SkillKind.ACTIVE) or SkillKind.ACTIVE).lower() != SkillKind.PASSIVE
    )
    passive_cnt = len(existing_skills) - active_cnt

    if active_cnt == 0 and not is_passive:
        weight *= 2.5
    elif active_cnt >= 2 and (is_passive or is_support_active):
        weight *= 1.8
    elif passive_cnt >= 2 and is_passive:
        weight *= 0.35

    if str(getattr(skill, "status_effect", "") or "").strip() or is_support_active:
        weight *= 1.15
    return max(0.05, weight)


def _weighted_pick_one(items: Sequence[Skill], weights: Sequence[float], rng: random.Random) -> Skill:
    total_weight = sum(max(0.0, float(w)) for w in weights)
    if total_weight <= 0.0:
        return rng.choice(items)
    roll = rng.random() * total_weight
    acc = 0.0
    for item, w in zip(items, weights):
        acc += max(0.0, float(w))
        if roll <= acc:
            return item
    return items[-1]


def _sync_guest_skills_compliant(
    *,
    guest: Guest,
    skill_pool: list[Skill],
    quantile: float,
    power_capped: bool,
    rng: random.Random,
) -> int:
    """清理违规非玩家技能，按门客等级/四维门槛学习技能，并在高分位时按职业定位偏好平滑优化技能结构。"""
    base_max_slots = int(GUEST.MAX_SKILL_SLOTS)
    is_rookie = _is_rookie_quantile(quantile)
    if quantile < 0.14:
        max_slots = 0
    elif quantile < 0.34:
        max_slots = min(base_max_slots, 1)
    elif quantile < 0.45:
        max_slots = min(base_max_slots, 2)
    else:
        max_slots = base_max_slots
    desired_rarity = _target_gear_rarity_for_guest(guest_level=int(guest.level), quantile=quantile)
    max_skill_rank = _rarity_rank(desired_rarity)
    use_role_preference = quantile >= _SKILL_PREFERENCE_QUANTILE_THRESHOLD

    current_links = list(GuestSkill.objects.filter(guest=guest).select_related("skill").order_by("id"))
    allowed_ids = {int(s.pk) for s in skill_pool}
    changed = 0

    # 0. 先清理任何任务/活动/BOSS专属技能、非技能书来源违规技能，以及携带「伐桂」门客的历史残留主动技
    forbids_active_skills = any(str(link.skill.key or "") in NO_ACTIVE_SKILL_PASSIVE_KEYS for link in current_links)
    kept_links: list[GuestSkill] = []
    for link in current_links:
        skill_key = str(link.skill.key or "")
        is_protected = link.source == GuestSkill.Source.TEMPLATE or is_unforgettable_skill(link.skill)
        is_disallowed = not is_protected and (
            not is_virtual_player_skill_allowed(skill_key)
            or (bool(allowed_ids) and int(link.skill_id) not in allowed_ids)
            or (forbids_active_skills and str(link.skill.kind or "active") == "active")
        )
        if is_disallowed:
            link.delete()
            changed += 1
        else:
            kept_links.append(link)
    current_links = kept_links

    # 常驻新秀若历史残留过多虚拟技能（或超过档位上限），优先裁剪多余虚拟技能自愈，保留模板自带与不可遗忘技能
    if is_rookie and len(current_links) > max_slots:
        virtual_links = [
            lk
            for lk in current_links
            if lk.source != GuestSkill.Source.TEMPLATE and not is_unforgettable_skill(lk.skill)
        ]
        virtual_links.sort(key=lambda lk: (-_rarity_rank(str(lk.skill.rarity)), -int(lk.skill.base_power), -int(lk.pk)))
        excess = len(current_links) - max_slots
        for link in virtual_links[:excess]:
            link.delete()
            current_links.remove(link)
            changed += 1

    def _finish_skill_sync() -> int:
        if changed > 0:
            prefetched_cache = getattr(guest, "_prefetched_objects_cache", None)
            if isinstance(prefetched_cache, dict):
                prefetched_cache.pop("skills", None)
        return changed

    if not skill_pool or max_slots <= 0:
        return _finish_skill_sync()

    owned_ids = {int(link.skill_id) for link in current_links}
    owned_keys = {str(link.skill.key or "") for link in current_links}
    non_equipment_attrs = collect_non_equipment_skill_attributes(guest)
    eligible = [
        s
        for s in skill_pool
        if int(s.pk) not in owned_ids
        and _rarity_rank(str(s.rarity)) <= max_skill_rank
        and _skill_meets_guest_requirements(
            s,
            guest,
            non_equipment_attributes=non_equipment_attrs,
            learned_skill_keys=owned_keys,
        )
    ]
    if not eligible:
        return _finish_skill_sync()

    # 1. 空技能位直接补齐（高分位启用文/武/辅助定位偏好加权抽样，逐槽感知主被动搭配；新秀触顶战力护栏则暂停补学）
    needed = max(0, max_slots - len(current_links))
    if needed > 0 and not (is_rookie and power_capped):
        top_rank = max(_rarity_rank(str(s.rarity)) for s in eligible)
        preferred = [s for s in eligible if _rarity_rank(str(s.rarity)) >= max(0, top_rank - 1)]
        if use_role_preference:
            picks: list[Skill] = []
            remaining = list(preferred)
            running_skills = [lk.skill for lk in current_links]
            for _ in range(min(needed, len(remaining))):
                weights = [_skill_preference_weight(s, guest, existing_skills=running_skills) for s in remaining]
                chosen = _weighted_pick_one(remaining, weights, rng)
                picks.append(chosen)
                running_skills.append(chosen)
                remaining.remove(chosen)
        else:
            picks = rng.sample(preferred, k=min(needed, len(preferred)))
        for skill in picks:
            GuestSkill.objects.get_or_create(
                guest=guest,
                skill=skill,
                defaults={"source": GuestSkill.Source.VIRTUAL},
            )
            owned_ids.add(int(skill.pk))
            changed += 1
        return _finish_skill_sync()

    # 2. 技能位已满且未触顶战力时：优先升阶低品旧技能（永不替换模板自带或不可遗忘专属技能）；高分位同时温和纠偏同品错配技能
    replaceable_links = [
        lk for lk in current_links if lk.source != GuestSkill.Source.TEMPLATE and not is_unforgettable_skill(lk.skill)
    ]
    if not power_capped and replaceable_links and len(current_links) <= max_slots:
        weakest_link = min(
            replaceable_links, key=lambda lk: (_rarity_rank(str(lk.skill.rarity)), int(lk.skill.base_power))
        )
        weakest_rank = _rarity_rank(str(weakest_link.skill.rarity))
        upgrades = [s for s in eligible if _rarity_rank(str(s.rarity)) > weakest_rank]
        if upgrades:
            top_rank = max(_rarity_rank(str(s.rarity)) for s in upgrades)
            top_pool = [s for s in upgrades if _rarity_rank(str(s.rarity)) == top_rank]
            if use_role_preference:
                other_skills = [lk.skill for lk in current_links if int(lk.pk) != int(weakest_link.pk)]
                weights = [_skill_preference_weight(s, guest, existing_skills=other_skills) for s in top_pool]
                chosen = _weighted_pick_one(top_pool, weights, rng)
            else:
                chosen = rng.choice(top_pool)
            weakest_link.delete()
            GuestSkill.objects.get_or_create(
                guest=guest,
                skill=chosen,
                defaults={"source": GuestSkill.Source.VIRTUAL},
            )
            changed += 1
        elif use_role_preference:
            mismatched_links = [lk for lk in replaceable_links if _is_skill_mismatched_for_guest(lk.skill, guest)]
            if mismatched_links:
                target_link = min(
                    mismatched_links,
                    key=lambda lk: (_rarity_rank(str(lk.skill.rarity)), int(lk.skill.base_power)),
                )
                target_rank = _rarity_rank(str(target_link.skill.rarity))
                fitting_pool = [
                    s
                    for s in eligible
                    if _rarity_rank(str(s.rarity)) >= target_rank and not _is_skill_mismatched_for_guest(s, guest)
                ]
                if fitting_pool:
                    best_fit_rank = max(_rarity_rank(str(s.rarity)) for s in fitting_pool)
                    best_pool = [s for s in fitting_pool if _rarity_rank(str(s.rarity)) == best_fit_rank]
                    other_skills = [lk.skill for lk in current_links if int(lk.pk) != int(target_link.pk)]
                    weights = [_skill_preference_weight(s, guest, existing_skills=other_skills) for s in best_pool]
                    chosen = _weighted_pick_one(best_pool, weights, rng)
                    target_link.delete()
                    GuestSkill.objects.get_or_create(
                        guest=guest,
                        skill=chosen,
                        defaults={"source": GuestSkill.Source.VIRTUAL},
                    )
                    changed += 1
    return _finish_skill_sync()


def _compute_target_for_quantile(norm_q: float, benchmark: LadderRealBenchmark) -> tuple[int, int, int, int, int, int]:
    """根据宿敌分位与真人基准计算 (目标门客数, 目标等级, 目标单门客均战力, 目标洗髓数, 目标饰品数, 目标器械数)。"""
    # 目标门客数紧跟全服真人 p50~p90 分位，且最多不超过头部真人 p90 + 2（上限 20）
    interpolated_guests = int(
        round(benchmark.p50_guest_count + (benchmark.p90_guest_count - benchmark.p50_guest_count) * norm_q)
    )
    ceiling_guests = min(20, max(2, benchmark.p90_guest_count + 2))
    target_guests = max(2, min(ceiling_guests, interpolated_guests))
    if norm_q <= 0.75:
        ratio = norm_q / 0.75
        target_level = int(round(benchmark.p50_avg_level + (benchmark.p90_avg_level - benchmark.p50_avg_level) * ratio))
        target_power = int(
            round(benchmark.p50_guest_power + (benchmark.p90_guest_power - benchmark.p50_guest_power) * ratio)
        )
    else:
        ratio = (norm_q - 0.75) / 0.25
        target_level = int(round(benchmark.p90_avg_level + (benchmark.p98_avg_level - benchmark.p90_avg_level) * ratio))
        target_power = int(
            round(benchmark.p90_guest_power + (benchmark.p98_guest_power - benchmark.p90_guest_power) * ratio)
        )
    target_level = max(10, min(100, target_level))
    target_power = max(300, target_power)

    target_xisuidan = max(
        0,
        min(
            _MAX_XISUIDAN_PER_GUEST,
            int(round(benchmark.p50_xisuidan + (benchmark.p90_xisuidan - benchmark.p50_xisuidan) * norm_q)),
        ),
    )
    target_gear_total = benchmark.p50_gear_count + (benchmark.p90_gear_count - benchmark.p50_gear_count) * norm_q
    extra_slots = max(0, int(round(target_gear_total - len(_EQUIP_SLOTS_SINGLE))))
    target_ornaments = min(3, max(1 if norm_q >= 0.25 else 0, (extra_slots + 1) // 2))
    target_devices = min(3, max(1 if norm_q >= 0.55 else 0, extra_slots - target_ornaments))
    return target_guests, target_level, target_power, target_xisuidan, target_ornaments, target_devices


def _compute_rookie_target_for_quantile(quantile: float) -> tuple[int, int, int, int, int, int]:
    """为游侠常驻新秀梯度（quantile < 0.50）计算固定成长目标，永不随老服时间膨胀。

    5 档无断层平滑递进（对应玩家刚满 500 声望至第 14 天冲校尉的全周期）：
    - 初入茅庐 [0.05, 0.14)：3~4 名黑/灰门客，4~8 级，单将战力 140~230（总战力约 500~950）
    - 初出江湖 [0.14, 0.23)：4~5 名黑/灰/少量绿门客，9~14 级，单将战力 240~380（总战力约 1,050~1,900）
    - 小试牛刀 [0.23, 0.32)：5~6 名灰/绿门客，15~22 级，单将战力 420~680（总战力约 2,100~4,000）
    - 江湖新锐 [0.32, 0.41)：6~7 名绿/蓝门客，23~31 级，单将战力 720~1,150（总战力约 4,300~8,000）
    - 游侠劲敌 [0.41, 0.50)：7~8 名蓝/少量绿紫门客，32~40 级，单将战力 1,250~2,100（总战力约 9,000~17,000）
    """
    q = max(0.05, min(0.49, float(quantile)))
    if q < 0.14:
        t = (q - 0.05) / 0.09
        target_guests = 3 if q < 0.10 else 4
        target_level = int(round(4 + 4 * t))
        target_power = int(round(140 + 90 * t))
        return target_guests, target_level, target_power, 0, 0, 0
    if q < 0.23:
        t = (q - 0.14) / 0.09
        target_guests = 4 if q < 0.18 else 5
        target_level = int(round(9 + 5 * t))
        target_power = int(round(240 + 140 * t))
        return target_guests, target_level, target_power, 0, 0, 0
    if q < 0.32:
        t = (q - 0.23) / 0.09
        target_guests = 5 if q < 0.28 else 6
        target_level = int(round(15 + 7 * t))
        target_power = int(round(420 + 260 * t))
        return target_guests, target_level, target_power, 0, 0, 0
    if q < 0.41:
        t = (q - 0.32) / 0.09
        target_guests = 6 if q < 0.37 else 7
        target_level = int(round(23 + 8 * t))
        target_power = int(round(720 + 500 * t))
        return target_guests, target_level, target_power, 0, 0, 0
    t = (q - 0.41) / 0.08
    target_guests = 7 if q < 0.45 else 8
    target_level = int(round(32 + 8 * t))
    target_power = int(round(1280 + 820 * t))
    target_ornaments = 1 if q >= 0.45 else 0
    return target_guests, target_level, target_power, 0, target_ornaments, 0


def _pick_guest_template(
    templates_by_rarity: dict[str, list[GuestTemplate]],
    *,
    desired_rarity: str,
    owned_template_ids: set[int],
    rng: random.Random,
) -> GuestTemplate | None:
    if desired_rarity == GuestRarity.BLACK:
        fallback_order: list[str] = [
            GuestRarity.BLACK,
            GuestRarity.GRAY,
            GuestRarity.GREEN,
            GuestRarity.BLUE,
        ]
    elif desired_rarity in {GuestRarity.GRAY, GuestRarity.GREEN}:
        fallback_order = [
            desired_rarity,
            GuestRarity.GREEN,
            GuestRarity.GRAY,
            GuestRarity.BLACK,
            GuestRarity.BLUE,
        ]
    else:
        fallback_order = [
            desired_rarity,
            GuestRarity.PURPLE,
            GuestRarity.BLUE,
            GuestRarity.GREEN,
            GuestRarity.GRAY,
            GuestRarity.BLACK,
        ]
    for rar in fallback_order:
        pool = [t for t in templates_by_rarity.get(rar, []) if int(t.pk) not in owned_template_ids]
        if not pool:
            pool = templates_by_rarity.get(rar, [])
        if pool:
            return rng.choice(pool)
    return None


def _ensure_ladder_guest_avatar(guest: Guest) -> None:
    """为无模板头像或按性别选图的基础门客补齐实例头像（独立确定性 RNG，不扰动成长随机流）。"""
    from guests.avatar import prepare_guest_avatar_asset, uses_instance_avatar_generation

    if guest.avatar_asset_key:
        return
    template = guest.template
    if template.avatar and not uses_instance_avatar_generation(template.key):
        return
    asset_key = prepare_guest_avatar_asset(
        archetype=guest.archetype,
        gender=guest.gender,
        rng=random.Random(f"ladder-guest-avatar:{guest.pk}"),
        template_key=template.key,
    )
    if asset_key:
        guest.avatar_asset_key = asset_key
        guest.save(update_fields=["avatar_asset_key"])


def _grow_single_dedicated_rival(
    *,
    manor_id: int,
    quantile: float,
    benchmark: LadderRealBenchmark,
    templates_by_rarity: dict[str, list[GuestTemplate]],
    gears_by_slot: dict[str, list[GearTemplate]],
    skill_pool: list[Skill],
    catchup_ratio: float,
    rng: random.Random,
) -> int:
    """按固定新秀梯度或真人实力分位闭环推进一名排位专属宿敌，严格合规且防太强或太弱。"""
    is_rookie = _is_rookie_quantile(quantile)
    norm_q = max(0.0, min(1.0, (quantile - 0.50) / 0.48))
    if is_rookie:
        (
            target_guests,
            target_level,
            target_guest_power,
            target_xisuidan,
            target_ornaments,
            target_devices,
        ) = _compute_rookie_target_for_quantile(quantile)
    else:
        (
            target_guests,
            target_level,
            target_guest_power,
            target_xisuidan,
            target_ornaments,
            target_devices,
        ) = _compute_target_for_quantile(norm_q, benchmark)

    actions = 0
    with transaction.atomic():
        manor = Manor.objects.select_for_update().get(pk=manor_id)
        existing_guests = list(
            Guest.objects.select_for_update(of=self_lock_targets())
            .filter(manor=manor)
            .select_related("template")
            .prefetch_related("skills", "gear_items__template")
            .order_by("id")
        )
        # 清理任何历史残留的自动修炼计划，并顺手为无自定义姓名的黑/灰门客补齐自然人名
        for guest in existing_guests:
            guest_fix_fields: list[str] = []
            if (
                guest.training_complete_at is not None
                or int(guest.training_target_level or 0) != 0
                or guest.training_remaining_seconds is not None
            ):
                guest.training_complete_at = None
                guest.training_target_level = 0
                guest.training_remaining_seconds = None
                guest_fix_fields.extend(["training_complete_at", "training_target_level", "training_remaining_seconds"])
            if not (guest.custom_name or "").strip():
                generated_name = build_recruitment_custom_name(guest.template, rng)
                if generated_name:
                    guest.custom_name = generated_name
                    guest_fix_fields.append("custom_name")
            if guest_fix_fields:
                guest.save(update_fields=guest_fix_fields)
        # 0. 游侠常驻新秀存量自愈：老服已有超编/超品阶/超等级新秀按当前目标档位安全收敛，保证老服新服体验一致
        if is_rookie and existing_guests:
            if len(existing_guests) > target_guests:
                existing_guests.sort(key=lambda g: (_rarity_rank(str(g.rarity)), int(g.level), int(g.pk)))
                extras = existing_guests[target_guests:]
                existing_guests = existing_guests[:target_guests]
                for extra in extras:
                    GearItem.objects.filter(guest=extra).delete()
                    extra.delete()
                    actions += 1

            max_rookie_rarity_rank = _rarity_rank(_rookie_max_rarity_for_quantile(quantile))
            has_compliant_rarity_templates = any(
                templates_by_rarity.get(r)
                for r in (
                    GuestRarity.BLACK,
                    GuestRarity.GRAY,
                    GuestRarity.GREEN,
                    GuestRarity.BLUE,
                    GuestRarity.PURPLE,
                )
                if _rarity_rank(r) <= max_rookie_rarity_rank
            )
            kept_rookie_guests: list[Guest] = []
            for guest in existing_guests:
                over_level = int(guest.level) > target_level + 2
                over_rarity = (
                    has_compliant_rarity_templates and _rarity_rank(str(guest.rarity)) > max_rookie_rarity_rank
                )
                if over_level or over_rarity:
                    GearItem.objects.filter(guest=guest).delete()
                    guest.delete()
                    actions += 1
                else:
                    kept_rookie_guests.append(guest)
            existing_guests = kept_rookie_guests

        owned_template_ids = {int(g.template_id) for g in existing_guests}

        # 1. 补齐门客数量至目标规模（常驻新秀一次性补足目标编制，避免自愈替换后残留空编）
        deficit = max(0, target_guests - len(existing_guests))
        to_add = (
            min(deficit, target_guests)
            if is_rookie
            else (min(deficit, 4) if existing_guests else min(target_guests, 12))
        )
        for offset in range(to_add):
            desired_rarity = _choose_rarity_for_quantile(
                quantile,
                slot_idx=len(existing_guests) + offset,
                rng=rng,
                benchmark=benchmark,
            )
            picked_tpl = _pick_guest_template(
                templates_by_rarity,
                desired_rarity=desired_rarity,
                owned_template_ids=owned_template_ids,
                rng=rng,
            )
            if picked_tpl is None:
                break
            new_guest = create_guest_from_template(
                manor=manor,
                template=picked_tpl,
                custom_name=build_recruitment_custom_name(picked_tpl, rng),
                rng=rng,
                grant_skills=True,
                save=True,
            )
            _ensure_ladder_guest_avatar(new_guest)
            owned_template_ids.add(int(picked_tpl.pk))
            existing_guests.append(new_guest)
            actions += 1

        # 计算当前单门客均战力，启动真人战力护栏（超过目标分位 1.05x 暂停继续升级/换高品装/洗髓）
        current_avg_power = 0.0
        if existing_guests:
            powers = [
                int(snapshot_power(build_entry_guest_snapshot(g, use_prefetched_skills=True), formula_version=2))
                for g in existing_guests
            ]
            current_avg_power = sum(powers) / len(powers)
        power_capped = bool(existing_guests) and current_avg_power >= target_guest_power * _POWER_CAP_MULTIPLIER

        # 2. 后期淘汰低品旧将换代（仅动态中高段宿敌执行；游侠常驻新秀严禁换成紫/橙将）
        if not is_rookie and not power_capped and existing_guests and len(existing_guests) >= target_guests:
            desired_high_ratio = (
                benchmark.p50_high_rarity_ratio
                + (benchmark.p90_high_rarity_ratio - benchmark.p50_high_rarity_ratio) * norm_q
            )
            cur_high_cnt = sum(1 for g in existing_guests if str(g.rarity) in {GuestRarity.PURPLE, GuestRarity.ORANGE})
            if cur_high_cnt / len(existing_guests) + 0.08 < desired_high_ratio:
                weakest = min(existing_guests, key=lambda g: (_rarity_rank(str(g.rarity)), int(g.level), int(g.pk)))
                if _rarity_rank(str(weakest.rarity)) < _rarity_rank(GuestRarity.PURPLE):
                    replacement_rarity = (
                        GuestRarity.ORANGE if (quantile >= 0.88 and rng.random() < 0.35) else GuestRarity.PURPLE
                    )
                    picked_tpl = _pick_guest_template(
                        templates_by_rarity,
                        desired_rarity=replacement_rarity,
                        owned_template_ids=owned_template_ids,
                        rng=rng,
                    )
                    if picked_tpl is not None:
                        old_level = int(weakest.level)
                        owned_template_ids.discard(int(weakest.template_id))
                        GearItem.objects.filter(guest=weakest).delete()
                        weakest.delete()
                        existing_guests.remove(weakest)
                        fresh = create_guest_from_template(
                            manor=manor,
                            template=picked_tpl,
                            custom_name=build_recruitment_custom_name(picked_tpl, rng),
                            rng=rng,
                            grant_skills=True,
                            save=True,
                        )
                        _ensure_ladder_guest_avatar(fresh)
                        if old_level > 1:
                            apply_training_completion(fresh, levels_gained=min(old_level - 1, max(1, target_level - 1)))
                            auto_allocate_guest_attribute_points(fresh)
                            fresh.status = GuestStatus.IDLE
                            fresh.save(
                                update_fields=[
                                    "level",
                                    "force",
                                    "intellect",
                                    "defense_stat",
                                    "agility",
                                    "allocated_force",
                                    "allocated_intellect",
                                    "allocated_defense",
                                    "allocated_agility",
                                    "attribute_points",
                                    "experience",
                                    "current_hp",
                                    "status",
                                ]
                            )
                        owned_template_ids.add(int(picked_tpl.pk))
                        existing_guests.append(fresh)
                        actions += 1

        # 统一按综合强弱排序，前 10 名为主力一梯队、第 11~20 名为副队二梯队（贴合真人主副队资源梯度）
        existing_guests.sort(key=lambda g: (-int(g.level), -_rarity_rank(str(g.rarity)), int(g.pk)))

        # 3. 升级与自动分配自由属性点
        level_step_drop = 2 if quantile >= 0.90 else 3
        for idx, guest in enumerate(existing_guests):
            if is_rookie:
                guest_target_lvl = max(3, min(target_level, target_level - (idx // 3)))
            else:
                guest_target_lvl = max(5, min(100, target_level - (idx // 5) * level_step_drop))
            level_gap = max(0, guest_target_lvl - int(guest.level))
            if not power_capped and level_gap > 0:
                step = level_gap if is_rookie else max(1, min(12, int(math.ceil(level_gap * catchup_ratio))))
                apply_training_completion(guest, levels_gained=step)
                auto_allocate_guest_attribute_points(guest)
                guest.status = GuestStatus.IDLE
                guest.save(
                    update_fields=[
                        "level",
                        "force",
                        "intellect",
                        "defense_stat",
                        "agility",
                        "allocated_force",
                        "allocated_intellect",
                        "allocated_defense",
                        "allocated_agility",
                        "attribute_points",
                        "experience",
                        "current_hp",
                        "status",
                    ]
                )
                actions += 1
            elif int(guest.attribute_points) > 0:
                if auto_allocate_guest_attribute_points(guest):
                    guest.save(
                        update_fields=[
                            "force",
                            "intellect",
                            "defense_stat",
                            "agility",
                            "allocated_force",
                            "allocated_intellect",
                            "allocated_defense",
                            "allocated_agility",
                            "attribute_points",
                            "current_hp",
                        ]
                    )
                    actions += 1

        # 升级完成后重算单门客均战力，防止首轮新建 1 级白板门客绕过战力护栏在同轮直接穿装学满超标
        if existing_guests:
            post_level_powers = [
                int(snapshot_power(build_entry_guest_snapshot(g, use_prefetched_skills=True), formula_version=2))
                for g in existing_guests
            ]
            current_avg_power = sum(post_level_powers) / len(post_level_powers)
            power_capped = current_avg_power >= target_guest_power * _POWER_CAP_MULTIPLIER

        # 4. 按真人洗髓进度对核心高等级门客执行合法洗髓（每轮最多 3 名，每次 1 次；副队洗髓目标按 0.75 梯次衰减）
        if not power_capped and target_xisuidan > 0:
            xisuidan_done = 0
            for idx, guest in enumerate(existing_guests):
                if xisuidan_done >= 3:
                    break
                guest_target_xisuidan = (
                    target_xisuidan
                    if (is_rookie or idx < _CORE_ROSTER_SIZE)
                    else int(target_xisuidan * _RESERVE_XISUIDAN_RATIO)
                )
                if int(guest.level) < 30 or int(guest.xisuidan_used) >= guest_target_xisuidan:
                    continue
                reroll_guest_growth(
                    guest,
                    rng=rng,
                    allocate_level_up_attributes_func=allocate_level_up_attributes,
                )
                xisuidan_done += 1
                actions += 1

        # 5. 全 7 槽合规穿装/换代/套装结算 + 合规技能学习与升阶（副队饰品/器械适度衰减以体现主副队梯次）
        gears_by_guest: dict[int, list[GearItem]] = {}
        for item in GearItem.objects.filter(guest__in=existing_guests).select_related("template").order_by("id"):
            if item.guest_id is not None:
                gears_by_guest.setdefault(int(item.guest_id), []).append(item)

        power_cap_threshold = target_guest_power * _POWER_CAP_MULTIPLIER
        for idx, guest in enumerate(existing_guests):
            is_reserve = (not is_rookie) and idx >= _CORE_ROSTER_SIZE
            guest_ornaments = int(target_ornaments * _RESERVE_EXTRA_GEAR_RATIO) if is_reserve else target_ornaments
            guest_devices = int(target_devices * _RESERVE_EXTRA_GEAR_RATIO) if is_reserve else target_devices
            guest_power_capped = power_capped or (
                is_rookie
                and int(
                    snapshot_power(build_entry_guest_snapshot(guest, use_prefetched_skills=True), formula_version=2)
                )
                >= power_cap_threshold
            )
            actions += _sync_guest_gears_compliant(
                manor=manor,
                guest=guest,
                existing_items=gears_by_guest.get(int(guest.pk), []),
                gears_by_slot=gears_by_slot,
                quantile=quantile,
                target_multi_ornaments=guest_ornaments,
                target_multi_devices=guest_devices,
                power_capped=guest_power_capped,
                rng=rng,
            )
            skill_power_capped = power_capped or (
                is_rookie
                and int(
                    snapshot_power(build_entry_guest_snapshot(guest, use_prefetched_skills=True), formula_version=2)
                )
                >= power_cap_threshold
            )
            actions += _sync_guest_skills_compliant(
                guest=guest,
                skill_pool=skill_pool,
                quantile=quantile,
                power_capped=skill_power_capped,
                rng=rng,
            )

    return actions


def _create_dedicated_ladder_rivals(
    *,
    needed_count: int,
    existing_dedicated_count: int,
    now: datetime,
    rng: random.Random,
    is_rookie: bool = False,
) -> int:
    """创建不落大地图坐标的排位专属虚拟宿敌或游侠常驻新秀（通过权威 profile_store 写入口创建）。"""
    if needed_count <= 0:
        return 0
    user_model = get_user_model()
    existing_names: set[str] = {
        str(name).strip()
        for name in Manor.objects.exclude(name="").values_list("name", flat=True)
        if name and str(name).strip()
    }
    existing_stems: set[str] = {stem for name in existing_names if (stem := extract_manor_name_stem(name))}
    diversity_tracker = ManorNameDiversityTracker.from_names(existing_names)
    created_count = 0

    for i in range(needed_count):
        seq = existing_dedicated_count + i + 1
        # 采用黄金比例低差异序列均匀铺满目标分位区间
        low_discrepancy = ((seq - 1) * 0.61803398875) % 1.0
        if is_rookie:
            quantile = round(0.05 + 0.44 * low_discrepancy, 4)
            prestige = int(550 + (quantile - 0.05) * 9000)
            username = f"ladder_rookie_{seq:04d}_{rng.randint(1000, 9999)}"
        else:
            quantile = round(0.50 + 0.49 * low_discrepancy, 4)
            prestige = int(12000 + (quantile - 0.50) * 320000)
            username = f"ladder_rival_{seq:04d}_{rng.randint(1000, 9999)}"
        archetype = _DEDICATED_ARCHETYPES[seq % len(_DEDICATED_ARCHETYPES)]
        manor_name = _pick_natural_manor_name(
            rng,
            existing_names,
            existing_stems=existing_stems,
            prestige_band=_infer_ladder_prestige_band(prestige),
            diversity_tracker=diversity_tracker,
        )

        try:
            with transaction.atomic():
                user = user_model.objects.create(
                    username=username,
                    email=f"{username}@virtual.local",
                    is_active=False,
                    is_staff=False,
                    is_superuser=False,
                )
                user.set_unusable_password()
                user.save(update_fields=["password"])

                manor = Manor.objects.filter(user=user).first()
                if manor is None:
                    manor = Manor.objects.create(
                        user=user,
                        name=manor_name,
                        prestige=prestige,
                        coordinate_x=0,
                        coordinate_y=0,
                    )
                else:
                    manor.name = manor_name
                    manor.prestige = prestige
                    manor.coordinate_x = 0
                    manor.coordinate_y = 0
                    manor.save(update_fields=["name", "prestige", "coordinate_x", "coordinate_y"])

                create_dedicated_ladder_bot_profile(
                    manor=manor,
                    archetype=archetype,
                    quantile=quantile,
                    growth_seed=rng.randint(1, 2**31 - 1),
                    now=now,
                )
                created_count += 1
        except IntegrityError:
            logger.warning("Skipped duplicate ladder rival creation seq=%s", seq, exc_info=True)
            continue
    return created_count


def simulate_virtual_ladder_circulation(
    season: ArenaLadderSeason,
    *,
    rules: dict[str, Any],
    now: datetime,
    pairs: int = 250,
    rng: random.Random | None = None,
) -> int:
    """轻量模拟虚拟玩家之间的排位升降流动（绝不主动攻击真人；攻守分明、复用日上限并单次 bulk_update 落库）。"""
    if pairs <= 0:
        return 0
    generator = rng or random.Random()
    today = timezone.localdate(now)
    vp_cfg = rules["virtual_players"]
    sc_cfg = rules["scoring"]
    wending_cap = int(vp_cfg["wending_virtual_cap"])
    wending_min_score = int(get_tier_by_key("wending", rules=rules).get("min_score") or 2500)
    virtual_soft_ceiling = wending_min_score + _VIRTUAL_SCORE_SOFT_CEILING_OFFSET
    min_score = int(rules["season"]["min_score"])
    daily_attack_limit = max(1, int(vp_cfg.get("daily_attack_limit", rules["entry"]["daily_free_challenges"])))
    daily_defense_limit = max(1, int(vp_cfg.get("daily_defense_limit", 6)))
    max_attacks_per_run = max(1, int(vp_cfg.get("max_attacks_per_run", 1)))
    max_defenses_per_run = max(1, int(vp_cfg.get("max_defenses_per_run", 1)))
    same_opp_limit = max(1, int(rules["entry"]["daily_same_opponent_limit"]))
    def_win_score_cap = int(sc_cfg["defender_daily_win_score_cap"])
    def_loss_cap = int(sc_cfg["defender_daily_loss_cap"])

    raw_virtual_rows = list(
        ArenaLadderParticipant.objects.filter(season=season, is_virtual=True).order_by("-score", "id")
    )
    if len(raw_virtual_rows) < 2:
        return 0
    raw_manor_ids = [int(p.manor_id) for p in raw_virtual_rows]
    meta_map = get_ladder_bot_meta_by_manor_ids(raw_manor_ids)
    active_ordinary_ids = list_active_ordinary_bot_manor_ids(raw_manor_ids)
    # 过滤掉已退役或已进入演武场储备池的失效普通虚拟玩家，仅保留专属宿敌与活跃普通复用池参与模拟流动
    virtual_rows = [
        p
        for p in raw_virtual_rows
        if meta_map.get(int(p.manor_id), (False, "", 0.0))[0] or int(p.manor_id) in active_ordinary_ids
    ]
    if len(virtual_rows) < 2:
        return 0

    manor_ids = [int(p.manor_id) for p in virtual_rows]
    # 按各虚拟玩家当前段位的出战总上限与单队上限截断防守战力，避免高冗余槽位扭曲低段位对决胜率
    tier_caps_by_manor: dict[int, tuple[int, int]] = {}
    for p in virtual_rows:
        ptier = get_tier_by_key(str(p.tier_key or "youxia"), rules=rules)
        cap_total = max(1, int(ptier["max_guests"]))
        cap_team = max(1, min(cap_total, int(ptier["max_per_team"])))
        tier_caps_by_manor[int(p.manor_id)] = (cap_total, cap_team)

    defense_slots_by_manor: dict[int, tuple[list[int], list[int]]] = {mid: ([], []) for mid in manor_ids}
    for mid, team_no, pwr in (
        ArenaLadderLineupSlot.objects.filter(
            manor_id__in=manor_ids,
            side=ArenaLadderLineupSlot.Side.DEFENSE,
            guest__isnull=False,
        )
        .order_by("manor_id", "team_no", "slot_order", "id")
        .values_list("manor_id", "team_no", "power")
    ):
        t1_list, t2_list = defense_slots_by_manor[int(mid)]
        if int(team_no) == 1:
            t1_list.append(int(pwr))
        else:
            t2_list.append(int(pwr))

    unified_caps = get_unified_lineup_caps(rules=rules)
    power_by_manor: dict[int, int] = {}
    for mid, (t1_list, t2_list) in defense_slots_by_manor.items():
        cap_total, cap_team = tier_caps_by_manor.get(mid, unified_caps)
        eff_t1 = t1_list[:cap_team]
        rem = max(0, cap_total - len(eff_t1))
        eff_t2 = t2_list[: min(rem, cap_team)]
        if not eff_t1 and eff_t2:
            eff_t1 = eff_t2[:cap_team]
            eff_t2 = []
        power_by_manor[mid] = sum(eff_t1) + sum(eff_t2)

    simulated = 0
    wending_virtual_count = sum(1 for p in virtual_rows if int(p.score) >= wending_min_score)
    total = len(virtual_rows)
    rookie_ceilings_by_manor = {
        mid: _rookie_score_ceiling_for_quantile(q, max_ceiling=virtual_soft_ceiling)
        for mid, (is_ded, _arch, q) in meta_map.items()
        if is_ded and _is_rookie_quantile(q)
    }

    # 内存推演区分攻防角色并按日上限限流，落库前按主键升序加行锁把增量叠加到最新库值，避免覆盖并发真人战果
    sim_scores: dict[int, int] = {}
    sim_tier_keys: dict[int, str] = {}
    sim_daily_attacks: dict[int, int] = {}
    sim_daily_defenses: dict[int, int] = {}
    sim_daily_def_loss: dict[int, int] = {}
    sim_daily_def_gain: dict[int, int] = {}
    for p in virtual_rows:
        pk = int(p.pk)
        is_today = p.daily_date == today
        sim_scores[pk] = int(p.score)
        sim_tier_keys[pk] = str(p.tier_key or "youxia")
        sim_daily_attacks[pk] = int(p.daily_challenges_used) if is_today else 0
        sim_daily_defenses[pk] = int(p.daily_defense_count) if is_today else 0
        sim_daily_def_loss[pk] = int(p.daily_defense_score_loss) if is_today else 0
        sim_daily_def_gain[pk] = int(p.daily_defense_score_gain) if is_today else 0

    run_attacks: dict[int, int] = {}
    run_defenses: dict[int, int] = {}
    run_pair_counts: dict[tuple[int, int], int] = {}
    run_pair_def_wins: dict[tuple[int, int], int] = {}

    atk_score_deltas: dict[int, int] = {}
    def_gain_deltas: dict[int, int] = {}
    def_loss_deltas: dict[int, int] = {}
    attack_count_deltas: dict[int, int] = {}
    defense_count_deltas: dict[int, int] = {}
    wins_deltas: dict[int, int] = {}
    losses_deltas: dict[int, int] = {}
    unmatchable_attackers: set[int] = set()

    def _can_attack(idx: int) -> bool:
        if idx in unmatchable_attackers:
            return False
        pk = int(virtual_rows[idx].pk)
        return run_attacks.get(pk, 0) < max_attacks_per_run and sim_daily_attacks[pk] < daily_attack_limit

    def _can_defend(atk_idx: int, def_idx: int) -> bool:
        if atk_idx == def_idx:
            return False
        atk_pk = int(virtual_rows[atk_idx].pk)
        def_pk = int(virtual_rows[def_idx].pk)
        if run_defenses.get(def_pk, 0) >= max_defenses_per_run:
            return False
        if sim_daily_defenses[def_pk] >= daily_defense_limit:
            return False
        return run_pair_counts.get((atk_pk, def_pk), 0) < same_opp_limit

    def _apply_score_update(manor_id: int, old_score: int, raw_delta: int) -> int:
        nonlocal wending_virtual_count
        ceiling = rookie_ceilings_by_manor.get(manor_id, virtual_soft_ceiling)
        if raw_delta >= 0:
            new_score = min(ceiling, old_score + raw_delta)
            if (
                new_score >= wending_min_score
                and old_score < wending_min_score
                and wending_virtual_count >= wending_cap
            ):
                new_score = max(old_score, wending_min_score - 1)
            elif new_score >= wending_min_score and old_score < wending_min_score:
                wending_virtual_count += 1
        else:
            new_score = max(min_score, old_score + raw_delta)
            if old_score >= wending_min_score and new_score < wending_min_score:
                wending_virtual_count = max(0, wending_virtual_count - 1)
        return new_score

    # 按当前虚拟池规模等比缩放本轮上限，同时每名虚拟玩家严格受每日攻/防次数上限约束
    effective_pairs = min(pairs, max(2, (total * 6) // 10))
    while simulated < effective_pairs:
        eligible_attackers = [i for i in range(total) if _can_attack(i)]
        if not eligible_attackers:
            break
        idx_a = eligible_attackers[generator.randrange(0, len(eligible_attackers))]

        offset = generator.randint(-18, 18)
        cand_b = max(0, min(total - 1, idx_a + offset))
        if cand_b == idx_a:
            cand_b = idx_a - 1 if idx_a >= total - 1 else idx_a + 1
        if _can_defend(idx_a, cand_b):
            idx_b = cand_b
        else:
            lo = max(0, idx_a - 18)
            hi = min(total - 1, idx_a + 18)
            window_defenders = [i for i in range(lo, hi + 1) if _can_defend(idx_a, i)]
            if not window_defenders:
                unmatchable_attackers.add(idx_a)
                continue
            idx_b = window_defenders[generator.randrange(0, len(window_defenders))]

        attacker = virtual_rows[idx_a]
        defender = virtual_rows[idx_b]
        atk_pk = int(attacker.pk)
        def_pk = int(defender.pk)
        pow_a = max(100, int(power_by_manor.get(int(attacker.manor_id), 500)))
        pow_b = max(100, int(power_by_manor.get(int(defender.manor_id), 500)))

        prob_a = pow_a / (pow_a + pow_b)
        attacker_won = generator.random() < prob_a

        old_atk_score = sim_scores[atk_pk]
        old_def_score = sim_scores[def_pk]
        atk_delta, def_delta, _def_coins = compute_ladder_score_deltas(
            attacker_won=attacker_won,
            attacker_score=old_atk_score,
            defender_score=old_def_score,
            attacker_rank=idx_a + 1,
            defender_rank=idx_b + 1,
            attacker_tier_key=sim_tier_keys[atk_pk],
            attacker_streak_after=1 if attacker_won else 0,
            is_revenge=False,
            defender_daily_loss_so_far=sim_daily_def_loss[def_pk],
            defender_daily_win_score_so_far=sim_daily_def_gain[def_pk],
            defender_daily_win_coins_so_far=0,
            defender_tier_key=sim_tier_keys[def_pk],
            same_attacker_defender_wins_today=run_pair_def_wins.get((atk_pk, def_pk), 0),
            rules=rules,
        )
        # 问鼎高段进攻增幅温和阻尼，避免虚拟头部长期内卷甩开真人梯队
        if attacker_won and old_atk_score >= wending_min_score and atk_delta > 0:
            atk_delta = min(atk_delta, 12)

        new_atk_score = _apply_score_update(int(attacker.manor_id), old_atk_score, atk_delta)
        new_def_score = _apply_score_update(int(defender.manor_id), old_def_score, def_delta)
        actual_atk_delta = new_atk_score - old_atk_score

        atk_score_deltas[atk_pk] = atk_score_deltas.get(atk_pk, 0) + actual_atk_delta
        if attacker_won:
            actual_def_loss = max(0, old_def_score - new_def_score)
            def_loss_deltas[def_pk] = def_loss_deltas.get(def_pk, 0) + actual_def_loss
            sim_daily_def_loss[def_pk] += actual_def_loss
            wins_deltas[atk_pk] = wins_deltas.get(atk_pk, 0) + 1
        else:
            actual_def_gain = max(0, new_def_score - old_def_score)
            def_gain_deltas[def_pk] = def_gain_deltas.get(def_pk, 0) + actual_def_gain
            sim_daily_def_gain[def_pk] += actual_def_gain
            if actual_def_gain > 0:
                run_pair_def_wins[(atk_pk, def_pk)] = run_pair_def_wins.get((atk_pk, def_pk), 0) + 1
            losses_deltas[atk_pk] = losses_deltas.get(atk_pk, 0) + 1

        sim_scores[atk_pk] = new_atk_score
        sim_scores[def_pk] = new_def_score
        for pk, new_s in ((atk_pk, new_atk_score), (def_pk, new_def_score)):
            if sim_tier_keys[pk] != "wending" or new_s < wending_min_score:
                sim_tier_keys[pk] = str(resolve_tier_for_score(new_s, rank=None, rules=rules)["key"])

        sim_daily_attacks[atk_pk] += 1
        sim_daily_defenses[def_pk] += 1
        run_attacks[atk_pk] = run_attacks.get(atk_pk, 0) + 1
        run_defenses[def_pk] = run_defenses.get(def_pk, 0) + 1
        run_pair_counts[(atk_pk, def_pk)] = run_pair_counts.get((atk_pk, def_pk), 0) + 1
        attack_count_deltas[atk_pk] = attack_count_deltas.get(atk_pk, 0) + 1
        defense_count_deltas[def_pk] = defense_count_deltas.get(def_pk, 0) + 1
        simulated += 1

    over_ceiling_rookie_pks = {
        int(p.pk)
        for p in virtual_rows
        if int(p.manor_id) in rookie_ceilings_by_manor and int(p.score) > rookie_ceilings_by_manor[int(p.manor_id)]
    }
    touched_pks = sorted(set(attack_count_deltas.keys()) | set(defense_count_deltas.keys()) | over_ceiling_rookie_pks)
    if touched_pks:
        touched_manor_ids: list[int] = []
        with transaction.atomic():
            locked_season = ArenaLadderSeason.objects.select_for_update().filter(pk=season.pk).first()
            if locked_season is None or locked_season.status != ArenaLadderSeason.Status.ACTIVE:
                return 0
            locked_rows = list(
                ArenaLadderParticipant.objects.select_for_update()
                .filter(season=locked_season, pk__in=touched_pks)
                .order_by("id")
            )
            for p in locked_rows:
                pk = int(p.pk)
                _reset_participant_daily_counters_if_needed(p, today=today)
                is_same_day = p.daily_date == today
                if is_same_day:
                    rem_def_gain = max(0, def_win_score_cap - int(p.daily_defense_score_gain))
                    applied_def_gain = min(def_gain_deltas.get(pk, 0), rem_def_gain)
                    rem_def_loss = max(0, def_loss_cap - int(p.daily_defense_score_loss))
                    applied_def_loss = min(def_loss_deltas.get(pk, 0), rem_def_loss)
                else:
                    # 跨午夜竞态下参与者已被新一天实战推进到 daily_date > today，不回退日期也不污染次日计数
                    applied_def_gain = min(def_gain_deltas.get(pk, 0), def_win_score_cap)
                    applied_def_loss = min(def_loss_deltas.get(pk, 0), def_loss_cap)
                delta_score = atk_score_deltas.get(pk, 0) + applied_def_gain - applied_def_loss

                p_ceiling = rookie_ceilings_by_manor.get(int(p.manor_id), virtual_soft_ceiling)
                new_score = max(min_score, min(p_ceiling, int(p.score) + delta_score))
                p.score = new_score
                if new_score > int(p.peak_score):
                    p.peak_score = new_score

                atk_cnt = attack_count_deltas.get(pk, 0)
                def_cnt = defense_count_deltas.get(pk, 0)
                atk_wins = wins_deltas.get(pk, 0)
                p.matches_played = int(p.matches_played) + atk_cnt
                p.wins = int(p.wins) + atk_wins
                p.losses = int(p.losses) + losses_deltas.get(pk, 0)
                if is_same_day:
                    p.daily_challenges_used = int(p.daily_challenges_used) + atk_cnt
                    p.daily_wins = int(p.daily_wins) + atk_wins
                    p.daily_defense_count = int(p.daily_defense_count) + def_cnt
                    p.daily_defense_score_gain = int(p.daily_defense_score_gain) + applied_def_gain
                    p.daily_defense_score_loss = int(p.daily_defense_score_loss) + applied_def_loss

                if str(p.tier_key) == "wending" and new_score >= wending_min_score:
                    new_tier_key = "wending"
                else:
                    tier = resolve_tier_for_score(new_score, rank=None, rules=rules)
                    new_tier_key = str(tier["key"])
                p.tier_key = new_tier_key
                if tier_order(new_tier_key, rules=rules) > tier_order(str(p.peak_tier_key or "youxia"), rules=rules):
                    p.peak_tier_key = new_tier_key
                p.updated_at = now
                touched_manor_ids.append(int(p.manor_id))
            ArenaLadderParticipant.objects.bulk_update(
                locked_rows,
                [
                    "score",
                    "peak_score",
                    "tier_key",
                    "peak_tier_key",
                    "matches_played",
                    "wins",
                    "losses",
                    "daily_date",
                    "daily_challenges_used",
                    "daily_wins",
                    "daily_extra_buys",
                    "daily_refreshes_used",
                    "daily_defense_count",
                    "daily_defense_score_loss",
                    "daily_defense_score_gain",
                    "daily_defense_coins",
                    "updated_at",
                ],
                batch_size=200,
            )
        for manor_id in touched_manor_ids:
            invalidate_manor_ladder_tier_cache(manor_id)
    return simulated


def _is_virtual_player_routing_paused() -> bool:
    """检查持久化 V2 路由是否处于显式熔断暂停态（无路由配置行时默认放行）。"""
    state = (
        BotRuntimeRoutingState.objects.filter(key=BotRuntimeRoutingState.GLOBAL_KEY)
        .values("maintenance_mode", "bootstrap_mode")
        .first()
    )
    if state is None:
        return False
    return (
        str(state["maintenance_mode"]) == MaintenanceMode.V2_PAUSED.value
        or str(state["bootstrap_mode"]) == BootstrapMode.V2_PAUSED.value
    )


def sync_arena_ladder_virtual_pool(
    *,
    now: datetime | None = None,
    creation_batch_limit: int | None = None,
    sync_batch_limit: int | None = None,
    simulation_pairs: int | None = None,
) -> dict[str, int]:
    """同步 500 名排位虚拟玩家池（300 复用普通 V2 Bot + 200 排位专属宿敌）并执行战力闭环成长与榜单流动。"""
    rules = load_arena_ladder_rules()
    vp_cfg = rules["virtual_players"]
    empty_summary = {
        "enrolled_ordinary": 0,
        "created_dedicated": 0,
        "grown_dedicated": 0,
        "synced_lineups": 0,
        "simulated_pairs": 0,
    }
    if not vp_cfg["enabled"] or _is_virtual_player_routing_paused():
        return empty_summary

    acquired, from_cache, lock_token = acquire_best_effort_lock(
        _LADDER_VIRTUAL_SYNC_LOCK_KEY,
        timeout_seconds=_LADDER_VIRTUAL_SYNC_LOCK_TIMEOUT,
        logger=logger,
        log_context="arena ladder virtual pool sync",
    )
    if not acquired:
        return empty_summary

    try:
        current_time = now or timezone.now()
        season = get_or_create_active_ladder_season(now=current_time)
        rng = random.Random(f"ladder-vp:{season.season_key}:{timezone.localtime(current_time).strftime('%Y-%m-%d-%H')}")

        reused_target = int(vp_cfg["reused_ordinary_target"])
        dedicated_rookie_target = int(vp_cfg.get("dedicated_newbie_target", 40))
        dedicated_high_target = int(vp_cfg["dedicated_high_tier_target"])
        dedicated_total_target = dedicated_rookie_target + dedicated_high_target
        batch_size = int(sync_batch_limit if sync_batch_limit is not None else vp_cfg["sync_batch_size"])
        create_cap = int(creation_batch_limit if creation_batch_limit is not None else batch_size)
        sim_pairs = int(simulation_pairs if simulation_pairs is not None else vp_cfg["simulation_pairs_per_run"])
        catchup_ratio = float(vp_cfg["daily_catchup_ratio"])

        # 1. 复用最多 300 名现网普通活跃 Bot 入榜（与真人一致从赛季初始分 0 分起步；绝不改写其 V2 活门客）
        enrolled_ordinary = 0
        initial_score = int(rules["season"]["initial_score"])
        existing_virtual_manor_ids = [
            int(mid)
            for mid in ArenaLadderParticipant.objects.filter(season=season, is_virtual=True).values_list(
                "manor_id", flat=True
            )
        ]
        active_ordinary_manor_ids = list_active_ordinary_bot_manor_ids(existing_virtual_manor_ids)
        existing_ordinary_count = len(active_ordinary_manor_ids)
        ordinary_deficit = max(0, reused_target - existing_ordinary_count)
        if ordinary_deficit > 0:
            already_in_season = {
                int(mid)
                for mid in ArenaLadderParticipant.objects.filter(season=season).values_list("manor_id", flat=True)
            }
            candidate_ordinary = list_active_ordinary_bot_manors_for_ladder(
                exclude_manor_ids=already_in_season,
                limit=min(ordinary_deficit, create_cap),
            )
            for manor, archetype in candidate_ordinary:
                with transaction.atomic():
                    p = get_or_create_participant_locked(
                        season,
                        manor,
                        now=current_time,
                        is_virtual=True,
                        initial_score=initial_score,
                        rules=rules,
                    )
                    sync_participant_tier_locked(season, p, allow_shield=False, rules=rules)
                sync_virtual_participant_lineup(
                    manor,
                    tier_key=str(p.tier_key),
                    archetype=archetype,
                    rules=rules,
                    mutate_live_guests=False,
                )
                enrolled_ordinary += 1

        # 2. 补充排位专属池：先幂等修复老服存量新秀的非法分段/窄分位，再补齐 40 名游侠常驻新秀与 160 名中高段宿敌
        normalize_dedicated_ladder_rookie_profiles(rookie_quantile_threshold=_ROOKIE_QUANTILE_THRESHOLD)
        existing_rookies, existing_high = count_dedicated_ladder_bot_profiles_by_tier(
            rookie_quantile_threshold=_ROOKIE_QUANTILE_THRESHOLD
        )
        rookie_deficit = max(0, dedicated_rookie_target - existing_rookies)
        rookie_to_create = min(rookie_deficit, create_cap)
        created_rookies = _create_dedicated_ladder_rivals(
            needed_count=rookie_to_create,
            existing_dedicated_count=existing_rookies,
            now=current_time,
            rng=rng,
            is_rookie=True,
        )
        remaining_create_cap = max(0, create_cap - created_rookies)
        high_deficit = max(0, dedicated_high_target - existing_high)
        created_high = _create_dedicated_ladder_rivals(
            needed_count=min(high_deficit, remaining_create_cap),
            existing_dedicated_count=existing_high,
            now=current_time,
            rng=rng,
            is_rookie=False,
        )
        created_dedicated = created_rookies + created_high

        dedicated_manors = list_dedicated_ladder_bot_manors(
            limit=dedicated_total_target,
            rookie_limit=dedicated_rookie_target,
            high_limit=dedicated_high_target,
            rookie_quantile_threshold=_ROOKIE_QUANTILE_THRESHOLD,
        )
        enrolled_dedicated_ids = {
            int(mid)
            for mid in ArenaLadderParticipant.objects.filter(
                season=season,
                manor_id__in=[m.pk for m, _, _ in dedicated_manors],
            ).values_list("manor_id", flat=True)
        }
        for manor, _archetype, _q in dedicated_manors:
            if int(manor.pk) in enrolled_dedicated_ids:
                continue
            with transaction.atomic():
                p = get_or_create_participant_locked(
                    season,
                    manor,
                    now=current_time,
                    is_virtual=True,
                    initial_score=initial_score,
                    rules=rules,
                )
                sync_participant_tier_locked(season, p, allow_shield=False, rules=rules)

        # 3. 按真人实力分位闭环推进一批排位专属宿敌同步成长 + 刷新双队快照
        benchmark = sample_real_ladder_benchmarks(season, rules=rules, now=current_time)
        templates_by_rarity = _eligible_guest_templates_by_rarity()
        gears_by_slot = _eligible_gear_templates_by_slot()
        skill_pool = _eligible_skills()

        all_virtual_participants = list(
            ArenaLadderParticipant.objects.filter(season=season, is_virtual=True)
            .select_related("manor")
            .order_by("updated_at", "id")
        )
        all_virtual_manor_ids = [int(p.manor_id) for p in all_virtual_participants]
        meta_map = get_ladder_bot_meta_by_manor_ids(all_virtual_manor_ids)
        active_ordinary_ids_now = list_active_ordinary_bot_manor_ids(all_virtual_manor_ids)

        lined_manor_ids = set(
            ArenaLadderLineupSlot.objects.filter(
                manor_id__in=all_virtual_manor_ids,
                side=ArenaLadderLineupSlot.Side.DEFENSE,
                guest__isnull=False,
                guest__manor_id=F("manor_id"),
            ).values_list("manor_id", flat=True)
        )
        dedicated_candidates = [
            p for p in all_virtual_participants if meta_map.get(int(p.manor_id), (False, "", 0.0))[0]
        ]
        # 优先推进尚未生成有效防守阵容的新建宿敌/新秀（且常驻新秀最优先），避免老宿敌挤占新秀入阵名额
        dedicated_candidates.sort(
            key=lambda p: (
                int(p.manor_id) in lined_manor_ids,
                not _is_rookie_quantile(meta_map[int(p.manor_id)][2]),
                p.updated_at,
                int(p.pk),
            )
        )
        dedicated_batch = dedicated_candidates[:batch_size]
        ordinary_batch = [
            p
            for p in all_virtual_participants
            if not meta_map.get(int(p.manor_id), (True, "", 0.0))[0] and int(p.manor_id) in active_ordinary_ids_now
        ][: max(10, batch_size // 2)]

        grown_dedicated = 0
        synced_lineups = 0
        rotated_participant_ids: list[int] = []
        for p in dedicated_batch:
            _is_ded, archetype, quantile = meta_map[int(p.manor_id)]
            actions = _grow_single_dedicated_rival(
                manor_id=int(p.manor_id),
                quantile=quantile,
                benchmark=benchmark,
                templates_by_rarity=templates_by_rarity,
                gears_by_slot=gears_by_slot,
                skill_pool=skill_pool,
                catchup_ratio=catchup_ratio,
                rng=rng,
            )
            if actions > 0:
                grown_dedicated += 1
            if sync_virtual_participant_lineup(
                p.manor,
                tier_key=str(p.tier_key),
                archetype=archetype,
                rules=rules,
                mutate_live_guests=True,
            ):
                synced_lineups += 1
            rotated_participant_ids.append(int(p.pk))

        for p in ordinary_batch:
            _is_ded, archetype, _q = meta_map[int(p.manor_id)]
            if sync_virtual_participant_lineup(
                p.manor,
                tier_key=str(p.tier_key),
                archetype=archetype,
                rules=rules,
                mutate_live_guests=False,
            ):
                synced_lineups += 1
            rotated_participant_ids.append(int(p.pk))

        if rotated_participant_ids:
            ArenaLadderParticipant.objects.filter(pk__in=rotated_participant_ids).update(updated_at=current_time)

        # 4. 轻量 Bot 间排位对决流动 + 校准问鼎前 50 边界
        simulated_pairs = simulate_virtual_ladder_circulation(
            season,
            rules=rules,
            now=current_time,
            pairs=sim_pairs,
            rng=rng,
        )
        if ArenaLadderSeason.objects.filter(pk=season.pk, status=ArenaLadderSeason.Status.ACTIVE).exists():
            reconcile_wending_tier_boundary(season, rules=rules)

        return {
            "enrolled_ordinary": enrolled_ordinary,
            "created_dedicated": created_dedicated,
            "grown_dedicated": grown_dedicated,
            "synced_lineups": synced_lineups,
            "simulated_pairs": simulated_pairs,
        }
    finally:
        release_best_effort_lock(
            _LADDER_VIRTUAL_SYNC_LOCK_KEY,
            from_cache=from_cache,
            lock_token=lock_token,
            logger=logger,
            log_context="arena ladder virtual pool sync",
        )
