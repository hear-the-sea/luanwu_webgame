"""真人踢馆反互刷声望、反刷回收/奇遇及反小号门客过户策略。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

from gameplay.constants import PVPConstants
from gameplay.models import JailPrisoner, Manor, RaidRun
from gameplay.services.raid.combat.loot_protection import RepeatLootPolicy
from gameplay.services.virtual_player_core.selectors import is_bot_manor_id
from guilds.services.membership_history import have_recent_shared_guild

_REPEAT_LOOT_BLOCK_MODES = frozenset({"cooldown", "daily_limit"})


@dataclass(frozen=True)
class RaidAntiFarmPolicy:
    """单场踢馆结算的反互刷与反门客过户判定结果。"""

    is_human_pair: bool = False
    recent_pair_battle_count_24h: int = 0
    pair_daily_limit_reached: bool = False
    repeat_loot_blocked: bool = False
    allow_loot: bool = True
    allow_winner_prestige_gain: bool = True
    allow_salvage_reward: bool = True
    allow_story_progress: bool = True
    allow_victory_loyalty: bool = True
    allow_new_guest_capture: bool = True
    allow_third_party_capture: bool = True
    prestige_block_reason: str = ""
    reward_block_reason: str = ""
    capture_block_reason: str = ""

    def to_reward_metadata(self) -> dict[str, Any]:
        """仅在存在任意限制时输出紧凑审计元数据，避免污染正常战报。"""
        if (
            self.allow_loot
            and self.allow_winner_prestige_gain
            and self.allow_salvage_reward
            and self.allow_story_progress
            and self.allow_victory_loyalty
            and self.allow_new_guest_capture
            and self.allow_third_party_capture
        ):
            return {}
        payload: dict[str, Any] = {
            "recent_pair_battle_count_24h": self.recent_pair_battle_count_24h,
            "allow_loot": self.allow_loot,
            "allow_winner_prestige_gain": self.allow_winner_prestige_gain,
            "allow_salvage_reward": self.allow_salvage_reward,
            "allow_story_progress": self.allow_story_progress,
            "allow_victory_loyalty": self.allow_victory_loyalty,
            "allow_new_guest_capture": self.allow_new_guest_capture,
            "allow_third_party_capture": self.allow_third_party_capture,
        }
        if self.prestige_block_reason:
            payload["prestige_block_reason"] = self.prestige_block_reason
        if self.reward_block_reason:
            payload["reward_block_reason"] = self.reward_block_reason
        if self.capture_block_reason:
            payload["capture_block_reason"] = self.capture_block_reason
        return payload


def _count_recent_pair_battles_breakdown(
    attacker_id: int,
    defender_id: int,
    *,
    exclude_run_id: int | None,
    window_start: datetime,
    now: datetime,
    enforce_upper_bound: bool = True,
) -> tuple[int, int, int]:
    """分别统计 24h 内双向总场次、正向场次(attacker->defender)与反向攻方胜场(defender赢attacker)。

    拆为两条单向索引查询，避免跨列 OR 在 MySQL 下回表全扫。
    """
    base_filters: dict[str, Any] = {
        "battle_report__isnull": False,
        "battle_report__created_at__gte": window_start,
    }
    if enforce_upper_bound:
        base_filters["battle_report__created_at__lte"] = now

    forward_qs = RaidRun.objects.filter(attacker_id=attacker_id, defender_id=defender_id, **base_filters)
    reverse_qs = RaidRun.objects.filter(attacker_id=defender_id, defender_id=attacker_id, **base_filters)
    if exclude_run_id is not None:
        forward_qs = forward_qs.exclude(pk=exclude_run_id)
        reverse_qs = reverse_qs.exclude(pk=exclude_run_id)

    forward_count = forward_qs.count()
    reverse_total = reverse_qs.count()
    reverse_wins = reverse_qs.filter(Q(is_attacker_victory=True) | Q(battle_report__winner="attacker")).count()
    total_count = forward_count + reverse_total
    return total_count, forward_count, reverse_wins


def _count_recent_pair_battles_split(
    attacker_id: int,
    defender_id: int,
    *,
    exclude_run_id: int | None,
    window_start: datetime,
    now: datetime,
    enforce_upper_bound: bool = True,
) -> tuple[int, int]:
    """分别统计 24h 内双向总场次与排除「当前守方单向送死局」后的有效对局数。"""
    total_count, forward_count, reverse_wins = _count_recent_pair_battles_breakdown(
        attacker_id,
        defender_id,
        exclude_run_id=exclude_run_id,
        window_start=window_start,
        now=now,
        enforce_upper_bound=enforce_upper_bound,
    )
    non_defender_suicide_count = forward_count + reverse_wins
    return total_count, non_defender_suicide_count


def _count_recent_pair_battles(
    attacker_id: int,
    defender_id: int,
    *,
    exclude_run_id: int | None,
    window_start: datetime,
    now: datetime,
    enforce_upper_bound: bool = True,
) -> int:
    total_count, _ = _count_recent_pair_battles_split(
        attacker_id,
        defender_id,
        exclude_run_id=exclude_run_id,
        window_start=window_start,
        now=now,
        enforce_upper_bound=enforce_upper_bound,
    )
    return total_count


def _parse_int_id(raw_id: Any) -> int | None:
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return None


def _normalize_aware_datetime(value: datetime) -> datetime:
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_current_timezone())
    return value


def _parse_snapshot_timestamp(raw_ts: Any) -> datetime | None:
    if not raw_ts:
        return None
    try:
        parsed_ts = datetime.fromisoformat(str(raw_ts))
    except ValueError:
        return None
    return _normalize_aware_datetime(parsed_ts)


def append_prior_captor_to_snapshot(
    prisoner: JailPrisoner,
    *,
    now: datetime,
    next_captor_id: int | None = None,
) -> bool:
    """在 prisoner.captor 被覆写（第三方夺俘或邮件归还）前，将原关押方持久化进 guest_snapshot['prior_captors']。"""
    prev_captor_id = getattr(prisoner, "captor_id", None)
    original_manor_id = getattr(prisoner, "original_manor_id", None)
    if prev_captor_id is None or prev_captor_id == original_manor_id:
        return False

    now_ts = _normalize_aware_datetime(now)
    snapshot = dict(prisoner.guest_snapshot) if isinstance(prisoner.guest_snapshot, dict) else {}
    raw_prior = snapshot.get("prior_captors")
    same_origin_days = max(1, int(PVPConstants.RAID_CAPTURE_SAME_ORIGIN_COOLDOWN_DAYS))
    cutoff = now_ts - timedelta(days=same_origin_days)

    latest_by_edge: dict[tuple[int, int | None], tuple[datetime, datetime | None]] = {}

    def _merge_edge(
        edge_key: tuple[int, int | None],
        captured_ts: datetime,
        transferred_ts: datetime | None,
    ) -> None:
        existing = latest_by_edge.get(edge_key)
        if existing is None:
            latest_by_edge[edge_key] = (captured_ts, transferred_ts)
            return
        prev_cap, prev_tr = existing
        merged_cap = max(prev_cap, captured_ts)
        if prev_tr is None:
            merged_tr = transferred_ts
        elif transferred_ts is None:
            merged_tr = prev_tr
        else:
            merged_tr = max(prev_tr, transferred_ts)
        latest_by_edge[edge_key] = (merged_cap, merged_tr)

    if isinstance(raw_prior, list):
        for entry in raw_prior:
            if not isinstance(entry, dict):
                continue
            cid = _parse_int_id(entry.get("captor_id"))
            if cid is None:
                continue
            to_id = _parse_int_id(entry.get("transferred_to_id"))
            captured_ts = _parse_snapshot_timestamp(entry.get("captured_at")) or now_ts
            transferred_ts = _parse_snapshot_timestamp(entry.get("transferred_at"))
            latest_ts = max(captured_ts, transferred_ts) if transferred_ts is not None else captured_ts
            if latest_ts < cutoff:
                continue
            _merge_edge((cid, to_id), captured_ts, transferred_ts)

    prev_captured_at = _normalize_aware_datetime(getattr(prisoner, "captured_at", None) or now_ts)
    normalized_next_id = (
        int(next_captor_id) if next_captor_id is not None and not isinstance(next_captor_id, bool) else None
    )
    _merge_edge((int(prev_captor_id), normalized_next_id), prev_captured_at, now_ts)

    ordered = sorted(
        latest_by_edge.items(),
        key=lambda item: max(item[1][0], item[1][1]) if item[1][1] is not None else item[1][0],
    )[-64:]
    serialized: list[dict[str, Any]] = []
    for (cid, to_id), (captured_ts, transferred_ts) in ordered:
        item: dict[str, Any] = {
            "captor_id": cid,
            "captured_at": captured_ts.isoformat(),
        }
        if transferred_ts is not None:
            item["transferred_at"] = transferred_ts.isoformat()
        if to_id is not None:
            item["transferred_to_id"] = to_id
        serialized.append(item)
    snapshot["prior_captors"] = serialized
    prisoner.guest_snapshot = snapshot
    return True


def has_recent_capture_from_origin(
    captor_id: int,
    original_manor_id: int,
    *,
    now: datetime,
    exclude_raid_run_id: int | None = None,
) -> bool:
    """检查 captor 在近 30 天内是否曾俘虏或夺取过 original_manor 的门客（含已转手历史记录）。"""
    same_origin_days = max(1, int(PVPConstants.RAID_CAPTURE_SAME_ORIGIN_COOLDOWN_DAYS))
    origin_cutoff = now - timedelta(days=same_origin_days)
    direct_qs = JailPrisoner.objects.filter(
        captor_id=captor_id,
        original_manor_id=original_manor_id,
        captured_at__gte=origin_cutoff,
    )
    if exclude_raid_run_id is not None:
        direct_qs = direct_qs.exclude(raid_run_id=exclude_raid_run_id)
    if direct_qs.exists():
        return True

    # 第三方夺俘会覆写 captor/captured_at，历史关押方保留在 guest_snapshot["prior_captors"] 中；
    # 因易手只会推进 captured_at，captured_at >= origin_cutoff 必覆盖 30 天内的全部前任记录。
    snapshot_qs = JailPrisoner.objects.filter(
        original_manor_id=original_manor_id,
        captured_at__gte=origin_cutoff,
    )
    if exclude_raid_run_id is not None:
        snapshot_qs = snapshot_qs.exclude(raid_run_id=exclude_raid_run_id)
    snapshots = snapshot_qs.values_list("guest_snapshot", flat=True)
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        prior_captors = snapshot.get("prior_captors")
        if not isinstance(prior_captors, list):
            continue
        for entry in prior_captors:
            if not isinstance(entry, dict):
                continue
            if entry.get("captor_id") != captor_id:
                continue
            raw_ts = entry.get("captured_at")
            if not raw_ts:
                return True
            try:
                parsed_ts = datetime.fromisoformat(str(raw_ts))
            except ValueError:
                return True
            if timezone.is_naive(parsed_ts):
                parsed_ts = timezone.make_aware(parsed_ts, timezone.get_current_timezone())
            if parsed_ts >= origin_cutoff:
                return True
    return False


def _snapshot_has_legacy_subsequent_captor(
    prior_captors: list[Any],
    winner_id: int,
    *,
    cutoff: datetime,
    min_ts: datetime | None,
) -> bool:
    for entry in prior_captors:
        if not isinstance(entry, dict) or _parse_int_id(entry.get("captor_id")) != winner_id:
            continue
        raw_ts = entry.get("captured_at") or entry.get("transferred_at")
        if not raw_ts:
            return True
        winner_ts = _parse_snapshot_timestamp(raw_ts)
        if winner_ts is None:
            return True
        if winner_ts < cutoff:
            continue
        if min_ts is None or winner_ts >= min_ts:
            return True
    return False


def _snapshot_has_recent_transfer_from_captor(
    snapshot: object,
    *,
    winner_id: int,
    previous_captor_id: int,
    cutoff: datetime,
    is_direct: bool,
) -> bool:
    if not isinstance(snapshot, dict):
        return False
    prior_captors = snapshot.get("prior_captors")
    if not isinstance(prior_captors, list):
        return False
    for entry in prior_captors:
        if not isinstance(entry, dict) or _parse_int_id(entry.get("captor_id")) != previous_captor_id:
            continue
        raw_ts = entry.get("transferred_at") or entry.get("captured_at")
        entry_ts = _parse_snapshot_timestamp(raw_ts) if raw_ts else None
        if entry_ts is not None and entry_ts < cutoff:
            continue

        raw_to_id = entry.get("transferred_to_id")
        if raw_to_id is not None:
            to_id = _parse_int_id(raw_to_id)
            if to_id is not None and to_id == winner_id:
                return True
            continue

        if is_direct:
            return True
        if _snapshot_has_legacy_subsequent_captor(
            prior_captors,
            winner_id,
            cutoff=cutoff,
            min_ts=entry_ts,
        ):
            return True
    return False


def has_recent_transfer_from_captor(
    winner_id: int,
    previous_captor_id: int,
    *,
    now: datetime,
) -> bool:
    """检查 winner 近 30 天内是否曾从真人关押方 previous_captor 监牢夺取过任意俘虏（含 Bot 出身门客）。"""
    normalized_winner_id = int(winner_id)
    normalized_prev_id = int(previous_captor_id)
    if normalized_winner_id == normalized_prev_id:
        return False

    now_ts = _normalize_aware_datetime(now)
    same_origin_days = max(1, int(PVPConstants.RAID_CAPTURE_SAME_ORIGIN_COOLDOWN_DAYS))
    origin_cutoff = now_ts - timedelta(days=same_origin_days)

    direct_snapshots = (
        JailPrisoner.objects.filter(
            captor_id=normalized_winner_id,
            captured_at__gte=origin_cutoff,
        )
        .exclude(original_manor_id=normalized_winner_id)
        .values_list("guest_snapshot", flat=True)
    )
    for snapshot in direct_snapshots:
        if _snapshot_has_recent_transfer_from_captor(
            snapshot,
            winner_id=normalized_winner_id,
            previous_captor_id=normalized_prev_id,
            cutoff=origin_cutoff,
            is_direct=True,
        ):
            return True

    # 若俘虏随后又被转手或归还，双方均会留在 guest_snapshot['prior_captors'] 中。
    transferred_snapshots = (
        JailPrisoner.objects.filter(
            captured_at__gte=origin_cutoff,
            guest_snapshot__has_key="prior_captors",
        )
        .exclude(captor_id=normalized_winner_id)
        .values_list("guest_snapshot", flat=True)
    )
    for snapshot in transferred_snapshots:
        if _snapshot_has_recent_transfer_from_captor(
            snapshot,
            winner_id=normalized_winner_id,
            previous_captor_id=normalized_prev_id,
            cutoff=origin_cutoff,
            is_direct=False,
        ):
            return True
    return False


def can_steal_prisoner_from_captor(
    winner: Manor,
    current_captor: Manor | None,
    *,
    now: datetime | None = None,
    exclude_raid_run_id: int | None = None,
) -> bool:
    """校验获胜方是否允许从指定当前关押方监牢夺取第三方俘虏（与单个候选俘虏原主无关，可按场次一次性评估）。"""
    if winner is None or not getattr(winner, "pk", None) or is_bot_manor_id(winner.pk):
        return True
    if (
        current_captor is None
        or not getattr(current_captor, "pk", None)
        or current_captor.pk == winner.pk
        or is_bot_manor_id(current_captor.pk)
    ):
        return True

    current_time = now or timezone.now()
    shared_guild_days = max(1, int(PVPConstants.RAID_CAPTURE_SHARED_GUILD_COOLDOWN_DAYS))
    if have_recent_shared_guild(
        getattr(winner, "user_id", None),
        getattr(current_captor, "user_id", None),
        within_days=shared_guild_days,
        now=current_time,
    ):
        return False
    if has_recent_capture_from_origin(
        int(winner.pk),
        int(current_captor.pk),
        now=current_time,
        exclude_raid_run_id=exclude_raid_run_id,
    ):
        return False
    if has_recent_transfer_from_captor(int(winner.pk), int(current_captor.pk), now=current_time):
        return False
    return True


def can_capture_prisoner_from_origin(
    winner: Manor,
    original_manor: Manor | None,
    *,
    current_captor: Manor | None = None,
    now: datetime | None = None,
    exclude_raid_run_id: int | None = None,
) -> bool:
    """校验获胜方是否允许从第三方（含 Bot 监牢）夺取指定原主庄园的俘虏。"""
    if (
        winner is None
        or original_manor is None
        or not getattr(winner, "pk", None)
        or not getattr(original_manor, "pk", None)
        or winner.pk == original_manor.pk
    ):
        return False
    if is_bot_manor_id(winner.pk):
        return True

    current_time = now or timezone.now()
    shared_guild_days = max(1, int(PVPConstants.RAID_CAPTURE_SHARED_GUILD_COOLDOWN_DAYS))

    # 从真人监牢夺俘时，即便俘虏原主是 Bot，也须受与当前关押方之间的 7 天同帮与 30 天单次过户冷却约束，
    # 防止小号无限刷 Bot 监牢向大号洗白过户高阶/唯一门客。
    if current_captor is not None and not can_steal_prisoner_from_captor(
        winner,
        current_captor,
        now=current_time,
        exclude_raid_run_id=exclude_raid_run_id,
    ):
        return False

    if is_bot_manor_id(original_manor.pk):
        return True

    if have_recent_shared_guild(
        getattr(winner, "user_id", None),
        getattr(original_manor, "user_id", None),
        within_days=shared_guild_days,
        now=current_time,
    ):
        return False
    if has_recent_capture_from_origin(
        int(winner.pk),
        int(original_manor.pk),
        now=current_time,
        exclude_raid_run_id=exclude_raid_run_id,
    ):
        return False
    return True


def evaluate_raid_anti_farm_policy(
    attacker: Manor,
    defender: Manor,
    *,
    is_attacker_victory: bool,
    repeat_policy: RepeatLootPolicy,
    exclude_run_id: int | None = None,
    now: datetime | None = None,
    enforce_upper_bound: bool = True,
) -> RaidAntiFarmPolicy:
    """评估真人对真人踢馆的声望、掠夺、战斗回收、奇遇进度与门客俘虏防互刷规则。

    - 任一方为虚拟玩家（Bot）时全额豁免，维持既有 Bot 经济与玩法体验。
    - 真人对真人：
      1) 24 小时内同一对庄园（双向合计）已结算场次 >= 2，或防守方处于连掠冷却/日上限：
         胜方不加声望、不发战斗回收、不推进七夕/倩女奇遇进度、不加胜利忠诚度；
         除对手先送单向自杀局引发的反击场景外，达 24h 双人上限时同步封禁掠夺、新增俘虏与第三方夺俘
         （既防自杀局撑满上限后零风险满额掠夺，又防对手送死白嫖 24h 免掠夺/免抓将护盾）。
      2) 当前同帮或 7 天内曾在同一帮会共事过的真人玩家之间：禁止新增俘虏与第三方夺俘。
      3) 同一原主庄园的门客 30 天内最多被同一真人玩家俘虏 1 次（不影响自家门客解救）。
    """
    if (
        attacker is None
        or defender is None
        or not getattr(attacker, "pk", None)
        or not getattr(defender, "pk", None)
        or attacker.pk == defender.pk
    ):
        return RaidAntiFarmPolicy()

    if is_bot_manor_id(attacker.pk) or is_bot_manor_id(defender.pk):
        return RaidAntiFarmPolicy(is_human_pair=False)

    current_time = now or timezone.now()
    window_seconds = max(60, int(PVPConstants.RAID_PAIR_REWARD_WINDOW_SECONDS))
    window_start = current_time - timedelta(seconds=window_seconds)
    pair_limit = max(1, int(PVPConstants.RAID_PAIR_DAILY_REWARD_LIMIT))

    recent_pair_count, forward_count, reverse_wins = _count_recent_pair_battles_breakdown(
        int(attacker.pk),
        int(defender.pk),
        exclude_run_id=exclude_run_id,
        window_start=window_start,
        now=current_time,
        enforce_upper_bound=enforce_upper_bound,
    )
    pair_daily_limit_reached = recent_pair_count >= pair_limit
    repeat_loot_blocked = str(getattr(repeat_policy, "mode", "") or "") in _REPEAT_LOOT_BLOCK_MODES

    winner = attacker if is_attacker_victory else defender
    loser = defender if is_attacker_victory else attacker

    attacker_uid = getattr(attacker, "user_id", None)
    defender_uid = getattr(defender, "user_id", None)
    raid_loot_soft_locked = False
    if attacker_uid and defender_uid and int(attacker_uid) != int(defender_uid):
        from accounts.anti_alt.restrictions import has_active_soft_restriction

        raid_loot_soft_locked = has_active_soft_restriction(
            int(attacker_uid),
            int(defender_uid),
            restriction_type="RAID_LOOT_LOCK",
            now=current_time,
        )

    # 仅在「当前攻方 24h 内尚未主动进攻过守方、且守方反向胜场未达上限」的受害者反击胜局中豁免一次掠夺与抓将/夺俘：
    # 既防止「连送 2 场自杀局换取 24h 免反击」，也堵死「小号先自杀 1 局→大号连踢 2 局（第 3 局仍拿 50% 掠夺与抓将）」。
    allow_counter_after_defender_suicide = is_attacker_victory and forward_count == 0 and reverse_wins < pair_limit
    pair_blocks_loot = pair_daily_limit_reached and not allow_counter_after_defender_suicide
    allow_loot = not pair_blocks_loot and not repeat_loot_blocked and not raid_loot_soft_locked
    allow_winner_prestige_gain = True
    prestige_block_reason = ""
    if pair_daily_limit_reached:
        allow_winner_prestige_gain = False
        prestige_block_reason = "pair_daily_limit"
    elif repeat_loot_blocked:
        allow_winner_prestige_gain = False
        prestige_block_reason = f"repeat_loot_{repeat_policy.mode}"
    elif raid_loot_soft_locked:
        allow_winner_prestige_gain = False
        prestige_block_reason = "soft_restriction_raid_loot_lock"

    allow_salvage_reward = True
    allow_story_progress = True
    allow_victory_loyalty = True
    reward_block_reason = ""
    if pair_daily_limit_reached:
        allow_salvage_reward = False
        allow_story_progress = False
        allow_victory_loyalty = False
        reward_block_reason = "pair_daily_limit"
    elif repeat_loot_blocked:
        allow_salvage_reward = False
        allow_story_progress = False
        allow_victory_loyalty = False
        reward_block_reason = f"repeat_loot_{repeat_policy.mode}"
    elif raid_loot_soft_locked:
        allow_salvage_reward = False
        allow_story_progress = False
        allow_victory_loyalty = False
        reward_block_reason = "soft_restriction_raid_loot_lock"

    allow_new_guest_capture = True
    allow_third_party_capture = True
    capture_block_reason = ""
    pair_blocks_capture = pair_daily_limit_reached and not allow_counter_after_defender_suicide
    if pair_blocks_capture:
        allow_new_guest_capture = False
        allow_third_party_capture = False
        capture_block_reason = "pair_daily_limit"
    elif raid_loot_soft_locked:
        allow_new_guest_capture = False
        allow_third_party_capture = False
        capture_block_reason = "soft_restriction_raid_loot_lock"
    else:
        shared_guild_days = max(1, int(PVPConstants.RAID_CAPTURE_SHARED_GUILD_COOLDOWN_DAYS))
        if have_recent_shared_guild(
            getattr(winner, "user_id", None),
            getattr(loser, "user_id", None),
            within_days=shared_guild_days,
            now=current_time,
        ):
            allow_new_guest_capture = False
            allow_third_party_capture = False
            capture_block_reason = "shared_guild_cooldown"
        elif repeat_loot_blocked and not repeat_policy.allow_new_guest_capture:
            allow_new_guest_capture = False
            capture_block_reason = f"repeat_loot_{repeat_policy.mode}"
        elif has_recent_capture_from_origin(int(winner.pk), int(loser.pk), now=current_time):
            allow_new_guest_capture = False
            capture_block_reason = "same_origin_cooldown"

    return RaidAntiFarmPolicy(
        is_human_pair=True,
        recent_pair_battle_count_24h=recent_pair_count,
        pair_daily_limit_reached=pair_daily_limit_reached,
        repeat_loot_blocked=repeat_loot_blocked,
        allow_loot=allow_loot,
        allow_winner_prestige_gain=allow_winner_prestige_gain,
        allow_salvage_reward=allow_salvage_reward,
        allow_story_progress=allow_story_progress,
        allow_victory_loyalty=allow_victory_loyalty,
        allow_new_guest_capture=allow_new_guest_capture,
        allow_third_party_capture=allow_third_party_capture,
        prestige_block_reason=prestige_block_reason,
        reward_block_reason=reward_block_reason,
        capture_block_reason=capture_block_reason,
    )
