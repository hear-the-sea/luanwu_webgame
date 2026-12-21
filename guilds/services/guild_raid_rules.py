from __future__ import annotations

from datetime import timedelta
from typing import Any, TypedDict

from django.db.models import Q
from django.utils import timezone

from gameplay.services.pvp_runtime.travel import calculate_pvp_travel_time

from .. import constants as guild_constants
from .technology import get_tech_bonus
from .warehouse_config import get_warehouse_production_item_keys

GUILD_RAID_MARCH_FACTOR_MIN = 0.75


class GuildRaidRules(TypedDict):
    base_travel_time_seconds: int
    silver_floor: int
    silver_loot_percent: int
    warehouse_loot_percent: int
    warehouse_loot_whitelist: list[str]


class GuildRaidAntiAltRules(TypedDict):
    pair_window_seconds: int
    pair_max_battles: int
    shared_member_lookback_days: int
    shared_member_overlap_ratio: float
    shared_member_loot_multiplier: float


class GuildRaidAntiFarmPolicy(TypedDict):
    pair_count: int
    pair_max_battles: int
    pair_limit_reached: bool
    shared_member_ratio: float
    shared_member_blocked: bool
    loot_multiplier: float
    allow_salvage_reward: bool
    allow_story_progress: bool
    block_reason: str


def get_guild_pvp_anti_alt_rules() -> GuildRaidAntiAltRules:
    """从 guilds.constants 单一事实源读取帮战反小号阈值（随 clear_guild_rules_cache/reload_runtime_configs 刷新）。"""
    return {
        "pair_window_seconds": int(guild_constants.GUILD_PVP_PAIR_WINDOW_SECONDS),
        "pair_max_battles": int(guild_constants.GUILD_PVP_PAIR_MAX_BATTLES),
        "shared_member_lookback_days": int(guild_constants.GUILD_PVP_SHARED_MEMBER_LOOKBACK_DAYS),
        "shared_member_overlap_ratio": float(guild_constants.GUILD_PVP_SHARED_MEMBER_OVERLAP_RATIO),
        "shared_member_loot_multiplier": float(guild_constants.GUILD_PVP_SHARED_MEMBER_LOOT_MULTIPLIER),
    }


def _format_pair_window_label(window_seconds: int) -> str:
    seconds = max(60, int(window_seconds))
    if seconds % 3600 == 0:
        return f"近{seconds // 3600}小时内"
    minutes = max(1, (seconds + 59) // 60)
    return f"近{minutes}分钟内"


def _collect_overlapping_interval_users(
    source_intervals: list[tuple[int, Any, Any]],
    other_intervals: list[tuple[int, Any, Any]],
) -> set[int]:
    """扫描线求 source 中与 other 任一时间段相交的用户 ID（O(N log N)）。"""
    if not source_intervals or not other_intervals:
        return set()
    matched: set[int] = set()
    sorted_source = sorted(source_intervals, key=lambda item: item[2])
    sorted_other = sorted(other_intervals, key=lambda item: item[1])
    other_idx = 0
    max_other_end: Any = None
    other_len = len(sorted_other)
    for src_uid, src_start, src_end in sorted_source:
        while other_idx < other_len and sorted_other[other_idx][1] <= src_end:
            cand_end = sorted_other[other_idx][2]
            if max_other_end is None or cand_end > max_other_end:
                max_other_end = cand_end
            other_idx += 1
        if max_other_end is not None and max_other_end >= src_start:
            matched.add(src_uid)
    return matched


def count_recent_guild_pair_battles(
    guild_a_id: int,
    guild_b_id: int,
    *,
    window_seconds: int,
    exclude_run_id: int | None = None,
    now=None,
) -> int:
    """按无序帮派 ID 对统计滚动窗口内的有效互战次数（排除已撤退与出征失败）。"""
    from ..models import GuildRaidRun

    if not guild_a_id or not guild_b_id or guild_a_id == guild_b_id:
        return 0
    current_time = now or timezone.now()
    window_start = current_time - timedelta(seconds=max(60, int(window_seconds)))
    counted_statuses = (
        GuildRaidRun.Status.MARCHING,
        GuildRaidRun.Status.BATTLING,
        GuildRaidRun.Status.RETURNING,
        GuildRaidRun.Status.COMPLETED,
    )

    # started_at 为非空字段，显式 status IN 便于命中 (attacker_guild, status, -started_at) / (defender_guild, status, -started_at) 索引。
    forward_qs = GuildRaidRun.objects.filter(
        attacker_guild_id=guild_a_id,
        defender_guild_id=guild_b_id,
        status__in=counted_statuses,
        started_at__gte=window_start,
        started_at__lte=current_time,
    )
    reverse_qs = GuildRaidRun.objects.filter(
        attacker_guild_id=guild_b_id,
        defender_guild_id=guild_a_id,
        status__in=counted_statuses,
        started_at__gte=window_start,
        started_at__lte=current_time,
    )
    if exclude_run_id is not None:
        forward_qs = forward_qs.exclude(pk=exclude_run_id)
        reverse_qs = reverse_qs.exclude(pk=exclude_run_id)
    return forward_qs.count() + reverse_qs.count()


def calculate_guild_recent_member_overlap_ratio(
    attacker_guild_id: int,
    defender_guild_id: int,
    *,
    lookback_days: int,
    now=None,
) -> float:
    """计算两帮活跃成员近 N 天内的同源重合比例（取双方各自重合占比的较小值以降低单人正常转会误伤）。"""
    from ..models import GuildMember, GuildMembershipHistory

    if lookback_days <= 0 or not attacker_guild_id or not defender_guild_id or attacker_guild_id == defender_guild_id:
        return 0.0

    attacker_rows = list(
        GuildMember.objects.filter(guild_id=attacker_guild_id, is_active=True).values_list("user_id", "joined_at")
    )
    defender_rows = list(
        GuildMember.objects.filter(guild_id=defender_guild_id, is_active=True).values_list("user_id", "joined_at")
    )
    attacker_user_ids = {int(uid) for uid, _joined_at in attacker_rows}
    defender_user_ids = {int(uid) for uid, _joined_at in defender_rows}
    if not attacker_user_ids or not defender_user_ids:
        return 0.0

    current_time = now or timezone.now()
    cutoff = current_time - timedelta(days=int(lookback_days))
    all_user_ids = attacker_user_ids | defender_user_ids

    matched_attacker: set[int] = set(attacker_user_ids & defender_user_ids)
    matched_defender: set[int] = set(attacker_user_ids & defender_user_ids)

    intervals_by_guild_attacker: dict[int, list[tuple[int, Any, Any]]] = {}
    intervals_by_guild_defender: dict[int, list[tuple[int, Any, Any]]] = {}
    seen_current_guild_history: set[tuple[int, int]] = set()
    rows = (
        GuildMembershipHistory.objects.filter(
            user_id__in=all_user_ids,
            joined_at__lte=current_time,
        )
        .filter(Q(left_at__isnull=True) | Q(left_at__gte=cutoff))
        .values_list("user_id", "guild_id", "joined_at", "left_at")
    )
    for user_id, guild_id, joined_at, left_at in rows:
        uid = int(user_id)
        gid = int(guild_id)
        seen_current_guild_history.add((uid, gid))
        eff_start = max(joined_at, cutoff) if joined_at is not None else cutoff
        eff_end = min(left_at, current_time) if left_at is not None else current_time
        if eff_end < eff_start:
            continue
        if uid in attacker_user_ids:
            if gid == int(defender_guild_id):
                matched_attacker.add(uid)
            intervals_by_guild_attacker.setdefault(gid, []).append((uid, eff_start, eff_end))
        if uid in defender_user_ids:
            if gid == int(attacker_guild_id):
                matched_defender.add(uid)
            intervals_by_guild_defender.setdefault(gid, []).append((uid, eff_start, eff_end))

    # 兼容迁移前无历史流水行的存量活跃成员。
    for uid_raw, joined_at in attacker_rows:
        uid = int(uid_raw)
        if (uid, int(attacker_guild_id)) in seen_current_guild_history:
            continue
        eff_start = max(joined_at, cutoff) if joined_at is not None else cutoff
        if current_time >= eff_start:
            intervals_by_guild_attacker.setdefault(int(attacker_guild_id), []).append((uid, eff_start, current_time))
    for uid_raw, joined_at in defender_rows:
        uid = int(uid_raw)
        if (uid, int(defender_guild_id)) in seen_current_guild_history:
            continue
        eff_start = max(joined_at, cutoff) if joined_at is not None else cutoff
        if current_time >= eff_start:
            intervals_by_guild_defender.setdefault(int(defender_guild_id), []).append((uid, eff_start, current_time))

    shared_guild_ids = set(intervals_by_guild_attacker) & set(intervals_by_guild_defender)
    for gid in shared_guild_ids:
        a_list = intervals_by_guild_attacker[gid]
        d_list = intervals_by_guild_defender[gid]
        matched_attacker.update(_collect_overlapping_interval_users(a_list, d_list))
        matched_defender.update(_collect_overlapping_interval_users(d_list, a_list))

    ratio_attacker = len(matched_attacker) / len(attacker_user_ids)
    ratio_defender = len(matched_defender) / len(defender_user_ids)
    return min(ratio_attacker, ratio_defender)


def evaluate_guild_raid_anti_farm_policy(
    *,
    attacker_guild,
    defender_guild,
    exclude_run_id: int | None = None,
    now=None,
) -> GuildRaidAntiFarmPolicy:
    """评估单场帮战结算时的反互刷策略（双帮配对上限 + 近期同源成员重合度）。"""
    current_time = now or timezone.now()
    rules = get_guild_pvp_anti_alt_rules()
    pair_max = int(rules["pair_max_battles"])
    pair_count = count_recent_guild_pair_battles(
        int(attacker_guild.pk),
        int(defender_guild.pk),
        window_seconds=int(rules["pair_window_seconds"]),
        exclude_run_id=exclude_run_id,
        now=current_time,
    )
    pair_limit_reached = pair_max > 0 and pair_count >= pair_max

    overlap_ratio = calculate_guild_recent_member_overlap_ratio(
        int(attacker_guild.pk),
        int(defender_guild.pk),
        lookback_days=int(rules["shared_member_lookback_days"]),
        now=current_time,
    )
    overlap_threshold = float(rules["shared_member_overlap_ratio"])
    shared_member_blocked = overlap_threshold > 0 and overlap_ratio >= overlap_threshold

    if pair_limit_reached:
        return {
            "pair_count": pair_count,
            "pair_max_battles": pair_max,
            "pair_limit_reached": True,
            "shared_member_ratio": overlap_ratio,
            "shared_member_blocked": shared_member_blocked,
            "loot_multiplier": float(rules["shared_member_loot_multiplier"]),
            "allow_salvage_reward": False,
            "allow_story_progress": False,
            "block_reason": "双帮防互刷：互战次数超限",
        }
    if shared_member_blocked:
        lookback_days = int(rules["shared_member_lookback_days"])
        return {
            "pair_count": pair_count,
            "pair_max_battles": pair_max,
            "pair_limit_reached": False,
            "shared_member_ratio": overlap_ratio,
            "shared_member_blocked": True,
            "loot_multiplier": float(rules["shared_member_loot_multiplier"]),
            "allow_salvage_reward": False,
            "allow_story_progress": False,
            "block_reason": (
                f"双帮防互刷：近{lookback_days}日成员重合度过高（含大帮解散分家过渡期），"
                "暂不计战利品、回收与奇遇进度"
            ),
        }
    return {
        "pair_count": pair_count,
        "pair_max_battles": pair_max,
        "pair_limit_reached": False,
        "shared_member_ratio": overlap_ratio,
        "shared_member_blocked": False,
        "loot_multiplier": 1.0,
        "allow_salvage_reward": True,
        "allow_story_progress": True,
        "block_reason": "",
    }


def get_effective_pvp_counter_state(guild, *, today=None) -> dict[str, int]:
    today = today or timezone.localdate()
    attack_count = int(guild.pvp_attack_count_today or 0) if guild.pvp_attack_count_reset_at == today else 0
    defense_count = int(guild.pvp_defense_count_today or 0) if guild.pvp_defense_count_reset_at == today else 0
    return {
        "attack_count": attack_count,
        "defense_count": defense_count,
    }


def reset_guild_pvp_counters_if_needed(guild, *, today=None) -> None:
    today = today or timezone.localdate()
    update_fields: list[str] = []

    if guild.pvp_attack_count_reset_at != today:
        guild.pvp_attack_count_today = 0
        guild.pvp_attack_count_reset_at = today
        update_fields.extend(["pvp_attack_count_today", "pvp_attack_count_reset_at"])

    if guild.pvp_defense_count_reset_at != today:
        guild.pvp_defense_count_today = 0
        guild.pvp_defense_count_reset_at = today
        update_fields.extend(["pvp_defense_count_today", "pvp_defense_count_reset_at"])

    if update_fields:
        guild.save(update_fields=update_fields)


def get_guild_battle_block_reason(*, defender_guild, now=None) -> str:
    now = now or timezone.now()
    if defender_guild.newbie_protection_until and defender_guild.newbie_protection_until > now:
        return "对方处于新帮保护期"
    if defender_guild.defeat_protection_until and defender_guild.defeat_protection_until > now:
        return "对方处于战败保护期"
    return ""


def get_guild_raid_prelaunch_warning(*, attacker_guild, defender_guild, now=None) -> str:
    """战前非阻断提示：若当前成员已高度同源重合，提醒双方结算可能触发防互刷限制。"""
    if not getattr(attacker_guild, "pk", None) or not getattr(defender_guild, "pk", None):
        return ""
    if int(attacker_guild.pk) == int(defender_guild.pk):
        return ""
    anti_alt_rules = get_guild_pvp_anti_alt_rules()
    lookback_days = int(anti_alt_rules["shared_member_lookback_days"])
    overlap_threshold = float(anti_alt_rules["shared_member_overlap_ratio"])
    if lookback_days <= 0 or overlap_threshold <= 0:
        return ""
    overlap_ratio = calculate_guild_recent_member_overlap_ratio(
        int(attacker_guild.pk),
        int(defender_guild.pk),
        lookback_days=lookback_days,
        now=now,
    )
    if overlap_ratio >= overlap_threshold:
        return f"近{lookback_days}日双方成员重合度较高，若结算时仍超阈值将不计战利品、回收与奇遇进度"
    return ""


def can_attack_guild(*, attacker_guild, defender_guild, now=None) -> tuple[bool, str]:
    now = now or timezone.now()
    today = timezone.localdate(now)
    if not getattr(attacker_guild, "is_active", False):
        return False, "当前帮会不可发起攻击"
    if not getattr(defender_guild, "is_active", False):
        return False, "目标帮会不可被攻击"
    if attacker_guild.pk == defender_guild.pk:
        return False, "不能攻击自己帮会"
    if abs(int(attacker_guild.level) - int(defender_guild.level)) > guild_constants.GUILD_PVP_MAX_TARGET_LEVEL_GAP:
        return False, f"目标帮会等级差超过允许范围（最多相差 {guild_constants.GUILD_PVP_MAX_TARGET_LEVEL_GAP} 级）"
    if attacker_guild.newbie_protection_until and attacker_guild.newbie_protection_until > now:
        return False, "新帮保护期内无法发起攻击"

    defender_block_reason = get_guild_battle_block_reason(defender_guild=defender_guild, now=now)
    if defender_block_reason:
        return False, defender_block_reason

    attacker_counter_state = get_effective_pvp_counter_state(attacker_guild, today=today)
    defender_counter_state = get_effective_pvp_counter_state(defender_guild, today=today)
    if attacker_counter_state["attack_count"] >= guild_constants.GUILD_PVP_MAX_DAILY_ATTACK_COUNT:
        return False, "今日主动进攻次数已达上限"
    if defender_counter_state["defense_count"] >= guild_constants.GUILD_PVP_MAX_DAILY_DEFENSE_COUNT:
        return False, "对方今日被攻击次数已达上限"
    anti_alt_rules = get_guild_pvp_anti_alt_rules()
    pair_max = int(anti_alt_rules["pair_max_battles"])
    if pair_max > 0:
        pair_window = int(anti_alt_rules["pair_window_seconds"])
        pair_count = count_recent_guild_pair_battles(
            int(attacker_guild.pk),
            int(defender_guild.pk),
            window_seconds=pair_window,
            now=now,
        )
        if pair_count >= pair_max:
            window_label = _format_pair_window_label(pair_window)
            return False, f"{window_label}双方互战已达上限（{pair_max}次），请稍后再试"
    if int(attacker_guild.silver or 0) < guild_constants.GUILD_PVP_FIXED_ATTACK_COST_SILVER:
        return False, f"帮会银两不足，需要 {guild_constants.GUILD_PVP_FIXED_ATTACK_COST_SILVER:,} 银两"
    return True, ""


def get_guild_raid_rules() -> GuildRaidRules:
    configured_item_keys = list(
        dict.fromkeys(
            str(item_key).strip()
            for item_key in (guild_constants.GUILD_PVP_WAREHOUSE_LOOT_WHITELIST or [])
            if str(item_key).strip()
        )
    )
    production_item_keys = get_warehouse_production_item_keys()
    warehouse_loot_item_keys = [
        *configured_item_keys,
        *sorted(production_item_keys.difference(configured_item_keys)),
    ]
    return {
        "base_travel_time_seconds": int(guild_constants.GUILD_PVP_BASE_TRAVEL_TIME_SECONDS),
        "silver_floor": int(guild_constants.GUILD_PVP_SILVER_FLOOR or 0),
        "silver_loot_percent": int(guild_constants.GUILD_PVP_SILVER_LOOT_PERCENT or 0),
        "warehouse_loot_percent": int(guild_constants.GUILD_PVP_WAREHOUSE_LOOT_PERCENT or 0),
        "warehouse_loot_whitelist": warehouse_loot_item_keys,
    }


def get_guild_raid_march_factor(guild) -> float:
    return max(GUILD_RAID_MARCH_FACTOR_MIN, 1.0 - get_tech_bonus(guild, "march_speed"))


def calculate_guild_raid_travel_time(
    guild,
    guests,
    troop_loadout: dict[str, int],
    *,
    march_factor: float | None = None,
) -> int:
    resolved_march_factor = get_guild_raid_march_factor(guild) if march_factor is None else float(march_factor)
    estimate = calculate_pvp_travel_time(
        route_seconds=guild_constants.GUILD_PVP_BASE_TRAVEL_TIME_SECONDS,
        guests=guests,
        troop_loadout=troop_loadout or {},
        external_factor=resolved_march_factor,
    )
    return estimate.scaled_seconds
