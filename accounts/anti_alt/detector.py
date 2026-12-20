"""High-precision multi-signal anti-alt graph clustering and scoring engine."""

from __future__ import annotations

import hashlib
import logging
import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from accounts.models import AccountSanction, AltDetectionCluster, User, UserAccessEvent, UserAccessSignal
from core.config import ANTI_ALT

from .email_policy import extract_custom_email_domain, extract_email_prefix_stem

logger = logging.getLogger(__name__)

_SERIAL_SWITCH_MAX_GAP_SECONDS = 900  # 15 minutes
_CONCURRENT_OVERLAP_SECONDS = 10  # ±10 seconds on distinct hardware = 2 simultaneous players
_ACTIVE_SLICE_CONCURRENT_SECONDS = 120  # ±2 minutes interleaved active_slice on distinct hardware
_IP_CO_MOVEMENT_MAX_GAP_SECONDS = 86400  # Same dynamic IP used by both accounts within 24h
_PRESTIGE_SILVER_THRESHOLD = 1000  # Matches gameplay.services.manor.prestige.PRESTIGE_SILVER_THRESHOLD
_COMMON_FP_MIN_DISTINCT_PREFIXES = 4  # Require >= 4 /24 networks to classify a fingerprint as globally common
_RULE_VERSION = "v3.0-dual-axis"
_PUBLIC_IP_CONCURRENT_MIN_PAIRS = 2
_PUBLIC_IP_CONCURRENT_MIN_USERS = 4
_PUBLIC_IP_CONCURRENT_MIN_BUCKETS = 3
_CLUSTER_TRIO_MIN_EDGE_DENSITY = 1.0
_CLUSTER_MULTI_MIN_EDGE_DENSITY = 0.67
_CLUSTER_MIN_NODE_DEGREE = 2
_CROSS_IP_HANDOFF_MAX_SECONDS = 180
_CROSS_IP_HANDOFF_MIN_COUNT = 3
_SYNC_RHYTHM_MIN_BUCKETS = 3
_MAX_CROSS_IP_WINDOW_USERS = 64
_MAX_SYNC_BUCKET_USERS = 48
_MAX_CROSS_IP_PARTNERS_PER_USER = 6
_MAX_BUCKET_PAIR_USERS = 100
_CUSTOM_DOMAIN_CLUSTER_MIN_USERS = 4
_CROSS_IP_EVENT_TYPES = frozenset(
    {
        UserAccessEvent.EventType.LOGIN,
        UserAccessEvent.EventType.FOCUS_SWITCH,
        UserAccessEvent.EventType.ACTIVE_SLICE,
    }
)
_DECAY_FRESH_DAYS = 7.0
_DECAY_HALF_LIFE_DAYS = 14.0
_DECAY_FLOOR = 0.35

TIER_0_WATCH = "TIER_0_WATCH"
TIER_2_SOFT_ISOLATE = "TIER_2_SOFT_ISOLATE"
TIER_3_TEMP_FREEZE = "TIER_3_TEMP_FREEZE"
TIER_4_BAN = "TIER_4_BAN"


@dataclass(frozen=True)
class PairEvidence:
    user_a: int
    user_b: int
    score: int
    is_l1_hard: bool
    reasons: tuple[str, ...]
    metrics: dict[str, Any]
    identity_score: int = 0
    behavior_score: int = 0
    mentor_gift_filtered: bool = False
    has_unshielded_s0: bool = False
    family_guarded: bool = False


@dataclass
class DetectedClusterCandidate:
    cluster_key: str
    member_user_ids: list[int]
    confidence_score: int
    evidence_level: str
    auto_enforceable: bool
    pair_evidences: list[PairEvidence] = field(default_factory=list)
    evidence_summary: dict[str, Any] = field(default_factory=dict)
    identity_score: int = 0
    behavior_score: int = 0
    recommended_tier: str = TIER_0_WATCH
    mentor_gift_filtered: bool = False
    tier: str = TIER_0_WATCH
    has_unshielded_s0: bool = False


@dataclass
class _UserSnapshot:
    user_id: int
    username: str
    email: str
    canonical_email: str
    date_joined: datetime
    anti_alt_exempt: bool
    anti_alt_warning_count: int
    anti_alt_last_warned_at: datetime | None
    prestige_silver_spent: int = 0
    prestige: int = 0
    asset_estimate: int = 0
    manor_id: int | None = None


@dataclass
class _EventRow:
    user_id: int
    event_type: str
    ip_address: str
    ip_prefix: str
    device_token_hash: str
    local_token_hash: str
    exact_fp_hash: str
    stable_fp_hash: str
    is_mobile: bool
    has_device_cookie: bool
    created_at: datetime


def _connected_components(nodes: set[int], edges: list[tuple[int, int]]) -> list[list[int]]:
    adjacency: dict[int, set[int]] = {node: set() for node in nodes}
    for u, v in edges:
        if u in adjacency and v in adjacency:
            adjacency[u].add(v)
            adjacency[v].add(u)

    visited: set[int] = set()
    components: list[list[int]] = []
    for node in sorted(nodes):
        if node in visited:
            continue
        stack = [node]
        comp: list[int] = []
        visited.add(node)
        while stack:
            curr = stack.pop()
            comp.append(curr)
            for nxt in adjacency[curr]:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        comp.sort()
        components.append(comp)
    return components


def _load_exempt_user_pairs(now: datetime) -> set[tuple[int, int]]:
    """Load active relationship-level exempt user pairs (normalized u < v) without global immunity."""
    try:
        from .appeals import load_exempt_user_pairs

        raw_pairs: Any = load_exempt_user_pairs(now=now)
    except Exception:
        logger.exception("Failed to load AntiAltExemptGroup pairs; aborting anti-alt scan (fail-closed)")
        raise

    normalized: set[tuple[int, int]] = set()
    for pair in raw_pairs or ():
        if len(pair) != 2:
            continue
        u, v = int(pair[0]), int(pair[1])
        if u != v:
            normalized.add((u, v) if u < v else (v, u))
    return normalized


def _load_bot_user_ids() -> set[int]:
    try:
        from gameplay.models import BotProfile

        return set(BotProfile.objects.values_list("manor__user_id", flat=True))
    except Exception:
        logger.exception("Failed to load BotProfile user IDs; aborting anti-alt scan (fail-closed)")
        raise


def _load_latest_restored_at(user_ids: set[int], *, now: datetime | None = None) -> dict[int, datetime]:
    """Return each user's cutoff timestamp so pardoned or expired-alt-freeze pre-cutoff signals are ignored.

    Only ``RESTORED`` sanctions (all action types) and ``EXPIRED`` ``ALT_BAN`` temporary freezes advance
    the cutoff; ``MAIN_TEMP_BAN`` expirations intentionally keep the main account's history intact.
    """
    if not user_ids:
        return {}
    cutoffs: dict[int, datetime] = {}
    restored_rows = (
        AccountSanction.objects.filter(
            user_id__in=user_ids,
            status=AccountSanction.Status.RESTORED,
            restored_at__isnull=False,
        )
        .values("user_id")
        .annotate(latest_restored=Max("restored_at"))
    )
    for row in restored_rows:
        ts = row["latest_restored"]
        if ts is not None:
            cutoffs[int(row["user_id"])] = ts

    expired_alt_qs = AccountSanction.objects.filter(
        user_id__in=user_ids,
        status=AccountSanction.Status.EXPIRED,
        action_type=AccountSanction.ActionType.ALT_BAN,
        expires_at__isnull=False,
    )
    if now is not None:
        expired_alt_qs = expired_alt_qs.filter(expires_at__lte=now)
    expired_rows = expired_alt_qs.values("user_id").annotate(latest_expired=Max("expires_at"))
    for row in expired_rows:
        ts = row["latest_expired"]
        if ts is None:
            continue
        uid = int(row["user_id"])
        prev = cutoffs.get(uid)
        if prev is None or ts > prev:
            cutoffs[uid] = ts
    return cutoffs


def _load_active_human_snapshots(cutoff: datetime) -> dict[int, _UserSnapshot]:
    signal_user_ids = set(
        UserAccessSignal.objects.filter(last_seen_at__gte=cutoff).values_list("user_id", flat=True).distinct()
    )
    event_user_ids = set(
        UserAccessEvent.objects.filter(created_at__gte=cutoff).values_list("user_id", flat=True).distinct()
    )
    active_ids = signal_user_ids | event_user_ids
    if not active_ids:
        return {}

    bot_user_ids = _load_bot_user_ids()
    eligible_ids = active_ids - bot_user_ids
    if not eligible_ids:
        return {}

    users = User.objects.filter(
        pk__in=eligible_ids,
        is_active=True,
        is_staff=False,
        is_superuser=False,
        email_verified=True,
        anti_alt_exempt=False,
        ban_status=User.BanStatus.NONE,
    ).only(
        "id",
        "username",
        "email",
        "canonical_email",
        "date_joined",
        "anti_alt_exempt",
        "anti_alt_warning_count",
        "anti_alt_last_warned_at",
    )

    snapshots: dict[int, _UserSnapshot] = {}
    for user in users:
        snapshots[int(user.pk)] = _UserSnapshot(
            user_id=int(user.pk),
            username=user.username,
            email=user.email or "",
            canonical_email=user.canonical_email or "",
            date_joined=user.date_joined,
            anti_alt_exempt=bool(user.anti_alt_exempt),
            anti_alt_warning_count=int(user.anti_alt_warning_count or 0),
            anti_alt_last_warned_at=user.anti_alt_last_warned_at,
        )

    if not snapshots:
        return {}

    try:
        from gameplay.models import Manor

        for row in Manor.objects.filter(user_id__in=snapshots.keys()).values(
            "id", "user_id", "prestige_silver_spent", "prestige", "silver", "grain"
        ):
            snap = snapshots.get(int(row["user_id"]))
            if snap is not None:
                snap.manor_id = int(row["id"])
                snap.prestige_silver_spent = int(row["prestige_silver_spent"] or 0)
                snap.prestige = int(row["prestige"] or 0)
                snap.asset_estimate = int(row["silver"] or 0) + int(row["grain"] or 0)
    except Exception as exc:
        logger.warning(
            "Failed to enrich anti-alt user snapshots with Manor metrics (%s)",
            type(exc).__name__,
            exc_info=True,
        )

    return snapshots


def _time_decay_weight(latest_ts: datetime | None, *, current: datetime) -> float:
    """Apply 14-day half-life exponential decay after a 7-day fresh plateau (floored at 0.35) to non-S0 signals."""
    if latest_ts is None:
        return 1.0
    age_days = max(0.0, (current - latest_ts).total_seconds() / 86400.0)
    if age_days <= _DECAY_FRESH_DAYS:
        return 1.0
    return max(_DECAY_FLOOR, 0.5 ** ((age_days - _DECAY_FRESH_DAYS) / _DECAY_HALF_LIFE_DAYS))


def _prune_noisy_cross_ip_pairs(
    counts: dict[tuple[int, int], int],
    *,
    min_count: int,
    max_partners_per_user: int = _MAX_CROSS_IP_PARTNERS_PER_USER,
    strong_keep_min_count: int | None = None,
) -> dict[tuple[int, int], int]:
    """Drop low-count coincidental cross-IP timing pairs for noisy hubs while keeping strong repeated edges."""
    partners_by_user: dict[int, set[int]] = defaultdict(set)
    for (u, v), cnt in counts.items():
        if cnt >= min_count:
            partners_by_user[u].add(v)
            partners_by_user[v].add(u)
    noisy_users = {uid for uid, partners in partners_by_user.items() if len(partners) > max_partners_per_user}
    if not noisy_users:
        return counts
    strong_min = strong_keep_min_count if strong_keep_min_count is not None else max(min_count + 2, min_count * 2)
    return {
        pair: cnt
        for pair, cnt in counts.items()
        if (pair[0] not in noisy_users and pair[1] not in noisy_users) or cnt >= strong_min
    }


def _analyze_cross_ip_behavioral_patterns(
    all_events: list[_EventRow],
    *,
    already_filtered: bool = False,
) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], int]]:
    """Detect cross-IP FOCUS_SWITCH/login handoffs (<=180s) and synchronized 5-min active rhythm.

    Input events are sorted by ``created_at`` if not already ordered.
    """
    handoff_buckets: dict[tuple[int, int], set[int]] = defaultdict(set)
    sync_buckets: dict[tuple[int, int], set[int]] = defaultdict(set)
    events_by_bucket: dict[int, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))

    filtered_events = (
        all_events
        if already_filtered
        else [evt for evt in all_events if evt.ip_address and evt.event_type in _CROSS_IP_EVENT_TYPES]
    )
    if len(filtered_events) > 1 and any(
        filtered_events[i].created_at > filtered_events[i + 1].created_at for i in range(len(filtered_events) - 1)
    ):
        filtered_events = sorted(filtered_events, key=lambda item: item.created_at)
    n_events = len(filtered_events)
    handoff_source_types = {
        UserAccessEvent.EventType.FOCUS_SWITCH,
        UserAccessEvent.EventType.LOGIN,
    }
    handoff_target_types = _CROSS_IP_EVENT_TYPES
    for idx in range(n_events):
        curr = filtered_events[idx]
        bucket = int(curr.created_at.timestamp() // 300)
        events_by_bucket[bucket][curr.user_id].add(curr.ip_address)
        if curr.event_type not in handoff_source_types:
            continue
        window_users: set[int] = {curr.user_id}
        lookahead = idx + 1
        while lookahead < n_events:
            other = filtered_events[lookahead]
            gap = (other.created_at - curr.created_at).total_seconds()
            if gap > _CROSS_IP_HANDOFF_MAX_SECONDS:
                break
            window_users.add(other.user_id)
            if len(window_users) > _MAX_CROSS_IP_WINDOW_USERS:
                break
            if (
                other.user_id != curr.user_id
                and curr.ip_address
                and other.ip_address
                and other.ip_address != curr.ip_address
                and other.event_type in handoff_target_types
            ):
                pair = (curr.user_id, other.user_id) if curr.user_id < other.user_id else (other.user_id, curr.user_id)
                handoff_buckets[pair].add(bucket)
            lookahead += 1

    for bucket, user_ips in events_by_bucket.items():
        if len(user_ips) < 2 or len(user_ips) > _MAX_SYNC_BUCKET_USERS:
            continue
        ordered = sorted(user_ips.keys())
        for i in range(len(ordered)):
            u = ordered[i]
            ips_u = user_ips[u]
            for j in range(i + 1, len(ordered)):
                v = ordered[j]
                ips_v = user_ips[v]
                if ips_u and ips_v and ips_u.isdisjoint(ips_v):
                    sync_buckets[(u, v)].add(bucket)

    handoff_counts = _prune_noisy_cross_ip_pairs(
        {pair: len(buckets) for pair, buckets in handoff_buckets.items()},
        min_count=_CROSS_IP_HANDOFF_MIN_COUNT,
    )
    sync_counts = _prune_noisy_cross_ip_pairs(
        {pair: len(buckets) for pair, buckets in sync_buckets.items()},
        min_count=_SYNC_RHYTHM_MIN_BUCKETS,
    )
    return handoff_counts, sync_counts


def _load_market_candidate_pairs(
    active_user_ids: set[int],
    cutoff: datetime,
    *,
    now: datetime | None = None,
) -> set[tuple[int, int]]:
    """Discover cross-IP pairs sharing direct market transactions so alt_feeding enters evaluation."""
    pairs: set[tuple[int, int]] = set()
    if len(active_user_ids) < 2:
        return pairs
    try:
        from trade.models import MarketTransaction

        filters: dict[str, Any] = {
            "transaction_at__gte": cutoff,
            "quantity__gt": 0,
            "buyer__user_id__in": active_user_ids,
            "listing__seller__user_id__in": active_user_ids,
        }
        if now is not None:
            filters["transaction_at__lte"] = now
        rows = (
            MarketTransaction.objects.filter(**filters)
            .values_list("buyer__user_id", "listing__seller__user_id")
            .distinct()
        )
        for buyer_uid, seller_uid in rows:
            if buyer_uid is None or seller_uid is None or buyer_uid == seller_uid:
                continue
            u, v = int(buyer_uid), int(seller_uid)
            pairs.add((u, v) if u < v else (v, u))
    except Exception as exc:
        logger.warning(
            "Market candidate pair discovery failed (%s)",
            type(exc).__name__,
            exc_info=True,
        )
    return pairs


def _load_behavioral_signals(
    candidate_pairs: set[tuple[int, int]],
    snapshots: dict[int, _UserSnapshot],
    cutoff: datetime,
    *,
    now: datetime | None = None,
    restored_after_by_user: dict[int, datetime] | None = None,
) -> dict[tuple[int, int], dict[str, Any]]:
    """Collect read-only in-game interaction evidence strictly scoped to candidate pairs."""
    result: dict[tuple[int, int], dict[str, Any]] = defaultdict(
        lambda: {
            "market_trades": 0,
            "market_classification": "neutral",
            "high_deviation_trades": 0,
            "suspicious_feeding_trades": 0,
            "mentor_gift_trades": 0,
            "has_round_trip_or_cycle": False,
            "fan_in_sender_count": 0,
            "net_surplus_to_first": 0,
            "raid_battles": 0,
            "raid_battles_mutual": False,
            "same_guild": 0,
        }
    )
    if not candidate_pairs:
        return result

    current = timezone.now() if now is None else now
    involved_users = {uid for pair in candidate_pairs for uid in pair}
    manor_to_user = {
        snap.manor_id: uid for uid, snap in snapshots.items() if uid in involved_users and snap.manor_id is not None
    }
    manor_ids = set(manor_to_user.keys())

    if manor_ids:
        try:
            from trade.services.market_risk import analyze_pair_market_risk

            user_profiles = {
                uid: {
                    "prestige": max(snap.prestige_silver_spent // _PRESTIGE_SILVER_THRESHOLD, snap.prestige),
                    "date_joined": snap.date_joined,
                }
                for uid, snap in snapshots.items()
                if uid in involved_users
            }
            market_risk_by_pair = analyze_pair_market_risk(
                candidate_pairs,
                cutoff,
                user_profiles=user_profiles,
                now=current,
            )
            for pair, risk in market_risk_by_pair.items():
                entry = result[pair]
                entry["market_trades"] = int(risk.total_trades)
                entry["market_classification"] = str(risk.classification)
                entry["high_deviation_trades"] = int(risk.high_deviation_trades)
                entry["suspicious_feeding_trades"] = int(risk.suspicious_feeding_trades)
                entry["mentor_gift_trades"] = int(risk.mentor_gift_trades)
                entry["has_round_trip_or_cycle"] = bool(risk.has_round_trip_or_cycle)
                entry["fan_in_sender_count"] = int(risk.fan_in_sender_count)
                entry["net_surplus_to_first"] = int(risk.net_surplus_to_first)
        except Exception as exc:
            logger.warning(
                "Market behavioral signal enrichment failed (%s)",
                type(exc).__name__,
                exc_info=True,
            )

        try:
            from gameplay.models import RaidRun

            raid_rows = RaidRun.objects.filter(
                started_at__gte=cutoff,
                started_at__lte=current,
                attacker_id__in=manor_ids,
                defender_id__in=manor_ids,
            ).values_list("attacker_id", "defender_id", "started_at")
            raid_dirs: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0])
            for atk_manor_id, def_manor_id, started_at in raid_rows:
                u = manor_to_user.get(int(atk_manor_id))
                v = manor_to_user.get(int(def_manor_id))
                if u is None or v is None or u == v:
                    continue
                if restored_after_by_user:
                    restored_u = restored_after_by_user.get(u)
                    restored_v = restored_after_by_user.get(v)
                    if (restored_u is not None and started_at <= restored_u) or (
                        restored_v is not None and started_at <= restored_v
                    ):
                        continue
                pair = (u, v) if u < v else (v, u)
                if pair in candidate_pairs:
                    result[pair]["raid_battles"] += 1
                    raid_dirs[pair][0 if u < v else 1] += 1
            for pair, (ab_cnt, ba_cnt) in raid_dirs.items():
                if ab_cnt >= 1 and ba_cnt >= 1:
                    result[pair]["raid_battles_mutual"] = True
        except Exception as exc:
            logger.warning(
                "Raid behavioral signal enrichment failed (%s)",
                type(exc).__name__,
                exc_info=True,
            )

    try:
        from guilds.models import GuildMember

        guild_by_user: dict[int, int] = {}
        for user_id, guild_id in GuildMember.objects.filter(
            user_id__in=involved_users,
            is_active=True,
        ).values_list("user_id", "guild_id"):
            guild_by_user[int(user_id)] = int(guild_id)
        for u, v in candidate_pairs:
            g_u = guild_by_user.get(u)
            if g_u is not None and g_u == guild_by_user.get(v):
                result[(u, v)]["same_guild"] = 1
    except Exception as exc:
        logger.warning(
            "Guild behavioral signal enrichment failed (%s)",
            type(exc).__name__,
            exc_info=True,
        )

    return result


def _analyze_ip_temporal_patterns(
    events_by_ip: dict[str, list[_EventRow]],
    *,
    public_ip_min_buckets: int = _PUBLIC_IP_CONCURRENT_MIN_BUCKETS,
) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], int], dict[str, int], dict[str, set[int]]]:
    """Compute serial-switch counts and distinct-hardware concurrent overlaps across IP timelines."""
    serial_switches: dict[tuple[int, int], int] = defaultdict(int)
    concurrent_overlaps_by_pair: dict[tuple[int, int], set[int]] = defaultdict(set)
    concurrent_buckets_by_ip_pair: dict[tuple[str, tuple[int, int]], set[int]] = defaultdict(set)

    for ip, rows in events_by_ip.items():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda item: item.created_at)
        n_rows = len(rows)
        for idx in range(n_rows - 1):
            curr = rows[idx]
            # Sliding lookahead captures all pairwise overlaps within the concurrency window (not just adjacent rows).
            lookahead = idx + 1
            while lookahead < n_rows:
                other = rows[lookahead]
                gap_seconds = (other.created_at - curr.created_at).total_seconds()
                if gap_seconds > _ACTIVE_SLICE_CONCURRENT_SECONDS:
                    break
                if curr.user_id != other.user_id:
                    distinct_hardware = bool(
                        curr.stable_fp_hash and other.stable_fp_hash and curr.stable_fp_hash != other.stable_fp_hash
                    )
                    if distinct_hardware:
                        is_tight_overlap = gap_seconds <= _CONCURRENT_OVERLAP_SECONDS
                        is_slice_interleave = (
                            curr.event_type == UserAccessEvent.EventType.ACTIVE_SLICE
                            and other.event_type == UserAccessEvent.EventType.ACTIVE_SLICE
                        )
                        if is_tight_overlap or is_slice_interleave:
                            pair = (
                                (curr.user_id, other.user_id)
                                if curr.user_id < other.user_id
                                else (other.user_id, curr.user_id)
                            )
                            # Bucket into 5-minute windows matching active-slice cadence.
                            window_bucket = int(curr.created_at.timestamp() // 300)
                            concurrent_overlaps_by_pair[pair].add(window_bucket)
                            concurrent_buckets_by_ip_pair[(ip, pair)].add(window_bucket)
                lookahead += 1

            nxt = rows[idx + 1]
            if curr.user_id == nxt.user_id:
                continue
            adj_gap = (nxt.created_at - curr.created_at).total_seconds()
            if _CONCURRENT_OVERLAP_SECONDS < adj_gap <= _SERIAL_SWITCH_MAX_GAP_SECONDS:
                same_hardware = bool(
                    (curr.stable_fp_hash and curr.stable_fp_hash == nxt.stable_fp_hash)
                    or (curr.exact_fp_hash and curr.exact_fp_hash == nxt.exact_fp_hash)
                )
                is_auth_switch = curr.event_type in {
                    UserAccessEvent.EventType.LOGIN,
                    UserAccessEvent.EventType.REGISTER,
                    UserAccessEvent.EventType.FP_REPORT,
                } or nxt.event_type in {
                    UserAccessEvent.EventType.LOGIN,
                    UserAccessEvent.EventType.REGISTER,
                    UserAccessEvent.EventType.FP_REPORT,
                }
                # Only count distinct-hardware switches if at least one side is an explicit auth/report event
                # (avoid counting interleaved 5-minute active_slice heartbeats from two simultaneous family members).
                if same_hardware or is_auth_switch:
                    pair = (curr.user_id, nxt.user_id) if curr.user_id < nxt.user_id else (nxt.user_id, curr.user_id)
                    serial_switches[pair] += 1

    concurrent_pairs_by_ip: dict[str, set[tuple[int, int]]] = defaultdict(set)
    concurrent_users_by_ip: dict[str, set[int]] = defaultdict(set)
    min_buckets = max(1, int(public_ip_min_buckets))
    for (ip, pair), buckets in concurrent_buckets_by_ip_pair.items():
        if len(buckets) >= min_buckets:
            concurrent_pairs_by_ip[ip].add(pair)
            concurrent_users_by_ip[ip].update(pair)

    concurrent_counts = {pair: len(buckets) for pair, buckets in concurrent_overlaps_by_pair.items()}
    ip_concurrent_pair_counts = {ip: len(pairs) for ip, pairs in concurrent_pairs_by_ip.items()}
    return serial_switches, concurrent_counts, ip_concurrent_pair_counts, concurrent_users_by_ip


def _cluster_graph_metrics(
    member_ids: list[int],
    evidences: list[PairEvidence],
    *,
    exempt_pairs: set[tuple[int, int]] | None = None,
) -> tuple[float, int]:
    """Return undirected edge density and minimum vertex degree, excluding suppressed exempt intra-group pairs."""
    ordered_members = sorted(set(member_ids))
    n_nodes = len(ordered_members)
    max_edges = n_nodes * (n_nodes - 1) // 2
    degree: dict[int, int] = {uid: 0 for uid in ordered_members}
    exempt_in_cluster = 0
    if exempt_pairs:
        for i in range(n_nodes):
            u = ordered_members[i]
            for j in range(i + 1, n_nodes):
                v = ordered_members[j]
                if (u, v) in exempt_pairs:
                    exempt_in_cluster += 1
                    # Keep exempt neighbors counted in node degree so exempted households don't downgrade new alts,
                    # while non-exempt chains like D-A-[exempt]-B-E still fail on degree(D)=degree(E)=1.
                    degree[u] += 1
                    degree[v] += 1
    unique_edges: set[tuple[int, int]] = set()
    for ev in evidences:
        u, v = (ev.user_a, ev.user_b) if ev.user_a < ev.user_b else (ev.user_b, ev.user_a)
        if u in degree and v in degree and u != v and (u, v) not in unique_edges:
            unique_edges.add((u, v))
            degree[u] += 1
            degree[v] += 1
    effective_max_edges = max_edges - exempt_in_cluster
    if effective_max_edges <= 0:
        return 0.0, 0
    density = len(unique_edges) / effective_max_edges
    min_degree = min(degree.values()) if degree else 0
    return density, min_degree


def _is_dense_auto_enforceable_core(
    member_ids: list[int],
    evidences: list[PairEvidence],
    *,
    trio_min_density: float,
    multi_min_density: float,
    min_node_degree: int,
    exempt_pairs: set[tuple[int, int]] | None = None,
) -> tuple[bool, float, int]:
    """Require dense direct edges so transitive A-B-C chains never trigger auto-enforcement."""
    density, min_degree = _cluster_graph_metrics(member_ids, evidences, exempt_pairs=exempt_pairs)
    n_nodes = len(member_ids)
    if n_nodes <= 2:
        return False, density, min_degree
    if n_nodes == 3:
        return density >= trio_min_density, density, min_degree
    return (density >= multi_min_density and min_degree >= min_node_degree), density, min_degree


def _count_ip_comovement(
    user_a: int,
    user_b: int,
    non_public_ips: set[str],
    user_ip_timestamps: dict[tuple[int, str], list[datetime]],
) -> int:
    """Count distinct rotating non-public IPs where both users appeared within 24 hours of each other."""
    comoved = 0
    for ip in non_public_ips:
        ts_a = user_ip_timestamps.get((user_a, ip))
        ts_b = user_ip_timestamps.get((user_b, ip))
        if not ts_a or not ts_b:
            continue
        # Two-pointer check for any pair of timestamps within 24h.
        i = 0
        j = 0
        matched = False
        while i < len(ts_a) and j < len(ts_b):
            diff = (ts_a[i] - ts_b[j]).total_seconds()
            if abs(diff) <= _IP_CO_MOVEMENT_MAX_GAP_SECONDS:
                matched = True
                break
            if diff < 0:
                i += 1
            else:
                j += 1
        if matched:
            comoved += 1
    return comoved


def _parse_bounded_density(raw_value: Any, *, default: float, setting_name: str) -> float:
    """Validate runtime density overrides as finite floats within (0, 1]."""
    if isinstance(raw_value, bool):
        logger.warning("Invalid bool %s=%r; falling back to default %.2f", setting_name, raw_value, default)
        return default
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; falling back to default %.2f", setting_name, raw_value, default)
        return default
    if not math.isfinite(parsed) or not (0.0 < parsed <= 1.0):
        logger.warning(
            "Out-of-range %s=%r (must be finite and in (0, 1]); falling back to default %.2f",
            setting_name,
            raw_value,
            default,
        )
        return default
    return parsed


def detect_alt_clusters(*, now: datetime | None = None) -> list[DetectedClusterCandidate]:
    """Scan active real accounts and return high-precision multi-account cluster candidates."""
    current = timezone.now() if now is None else now
    window_days = max(1, int(getattr(settings, "ANTI_ALT_ACTIVE_WINDOW_DAYS", ANTI_ALT.ACTIVE_WINDOW_DAYS)))
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    shared_ip_max_devices = int(
        getattr(settings, "ANTI_ALT_SHARED_IP_MAX_DISTINCT_DEVICES", ANTI_ALT.SHARED_IP_MAX_DISTINCT_DEVICES)
    )
    shared_ip_max_users = int(
        getattr(settings, "ANTI_ALT_SHARED_IP_MAX_DISTINCT_USERS", ANTI_ALT.SHARED_IP_MAX_DISTINCT_USERS)
    )
    common_fp_max_users = int(
        getattr(settings, "ANTI_ALT_COMMON_FINGERPRINT_MAX_USERS", ANTI_ALT.COMMON_FINGERPRINT_MAX_USERS)
    )
    edge_min_score = int(getattr(settings, "ANTI_ALT_CLUSTER_EDGE_MIN_SCORE", ANTI_ALT.CLUSTER_EDGE_MIN_SCORE))
    auto_min_confidence = int(
        getattr(settings, "ANTI_ALT_AUTO_ENFORCE_MIN_CONFIDENCE", ANTI_ALT.AUTO_ENFORCE_MIN_CONFIDENCE)
    )
    public_ip_concurrent_min_pairs = max(
        1, int(getattr(settings, "ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_PAIRS", _PUBLIC_IP_CONCURRENT_MIN_PAIRS))
    )
    public_ip_concurrent_min_users = max(
        2, int(getattr(settings, "ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_USERS", _PUBLIC_IP_CONCURRENT_MIN_USERS))
    )
    public_ip_concurrent_min_buckets = max(
        1, int(getattr(settings, "ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_BUCKETS", _PUBLIC_IP_CONCURRENT_MIN_BUCKETS))
    )
    trio_min_edge_density = _parse_bounded_density(
        getattr(settings, "ANTI_ALT_CLUSTER_TRIO_MIN_EDGE_DENSITY", _CLUSTER_TRIO_MIN_EDGE_DENSITY),
        default=_CLUSTER_TRIO_MIN_EDGE_DENSITY,
        setting_name="ANTI_ALT_CLUSTER_TRIO_MIN_EDGE_DENSITY",
    )
    multi_min_edge_density = _parse_bounded_density(
        getattr(settings, "ANTI_ALT_CLUSTER_MULTI_MIN_EDGE_DENSITY", _CLUSTER_MULTI_MIN_EDGE_DENSITY),
        default=_CLUSTER_MULTI_MIN_EDGE_DENSITY,
        setting_name="ANTI_ALT_CLUSTER_MULTI_MIN_EDGE_DENSITY",
    )
    cluster_min_node_degree = max(
        1, int(getattr(settings, "ANTI_ALT_CLUSTER_MIN_NODE_DEGREE", _CLUSTER_MIN_NODE_DEGREE))
    )
    threshold_snapshot = {
        "active_window_days": window_days,
        "max_allowed_accounts": max_allowed,
        "shared_ip_max_distinct_devices": shared_ip_max_devices,
        "shared_ip_max_distinct_users": shared_ip_max_users,
        "common_fingerprint_max_users": common_fp_max_users,
        "cluster_edge_min_score": edge_min_score,
        "auto_enforce_min_confidence": auto_min_confidence,
        "public_ip_concurrent_min_pairs": public_ip_concurrent_min_pairs,
        "public_ip_concurrent_min_users": public_ip_concurrent_min_users,
        "public_ip_concurrent_min_buckets": public_ip_concurrent_min_buckets,
        "trio_min_edge_density": trio_min_edge_density,
        "multi_min_edge_density": multi_min_edge_density,
        "min_node_degree": cluster_min_node_degree,
    }

    cutoff = current - timedelta(days=window_days)
    snapshots = _load_active_human_snapshots(cutoff)
    if len(snapshots) <= max_allowed:
        return []

    active_user_ids = set(snapshots.keys())
    exempt_pairs = _load_exempt_user_pairs(current)
    restored_after_by_user = _load_latest_restored_at(active_user_ids, now=current)

    # Inverted indexes built from signals + events.
    users_by_device: dict[str, set[int]] = defaultdict(set)
    users_by_local: dict[str, set[int]] = defaultdict(set)
    users_by_exact_fp: dict[str, set[int]] = defaultdict(set)
    users_by_stable_fp: dict[str, set[int]] = defaultdict(set)
    prefixes_by_exact_fp: dict[str, set[str]] = defaultdict(set)
    prefixes_by_stable_fp: dict[str, set[str]] = defaultdict(set)
    users_by_ip: dict[str, set[int]] = defaultdict(set)
    users_by_canonical_email: dict[str, set[int]] = defaultdict(set)

    devices_by_user: dict[int, set[str]] = defaultdict(set)
    locals_by_user: dict[int, set[str]] = defaultdict(set)
    exact_fps_by_user: dict[int, set[str]] = defaultdict(set)
    stable_fps_by_user: dict[int, set[str]] = defaultdict(set)
    ips_by_user: dict[int, set[str]] = defaultdict(set)
    ip_to_prefix: dict[str, str] = {}
    has_mobile_signal_by_user: dict[int, bool] = defaultdict(bool)
    has_desktop_signal_by_user: dict[int, bool] = defaultdict(bool)
    devices_by_user_exact_fp: dict[tuple[int, str], set[str]] = defaultdict(set)
    cookieless_on_ip_exact_fp: dict[tuple[str, str], set[int]] = defaultdict(set)
    cookied_on_ip_exact_fp: dict[tuple[str, str], set[int]] = defaultdict(set)

    stable_fps_by_ip: dict[str, set[str]] = defaultdict(set)
    ips_by_device: dict[str, set[str]] = defaultdict(set)
    ips_by_local: dict[str, set[str]] = defaultdict(set)
    users_by_prefix: dict[str, set[int]] = defaultdict(set)
    stable_fps_by_prefix: dict[str, set[str]] = defaultdict(set)

    for uid, snap in snapshots.items():
        if snap.canonical_email:
            users_by_canonical_email[snap.canonical_email].add(uid)

    events_by_ip: dict[str, list[_EventRow]] = defaultdict(list)
    all_events: list[_EventRow] = []
    user_ip_timestamps: dict[tuple[int, str], list[datetime]] = defaultdict(list)
    latest_ts_by_user_device: dict[tuple[int, str], datetime] = {}
    latest_ts_by_user_local: dict[tuple[int, str], datetime] = {}
    latest_ts_by_user_ip: dict[tuple[int, str], datetime] = {}
    latest_ts_by_user_ip_efp: dict[tuple[int, str, str], datetime] = {}
    latest_ts_by_user_prefix_efp: dict[tuple[int, str, str], datetime] = {}
    latest_ts_by_user_ip_sfp: dict[tuple[int, str, str], datetime] = {}

    def _bump_latest(store: dict[Any, datetime], key: Any, ts: datetime) -> None:
        prev = store.get(key)
        if prev is None or ts > prev:
            store[key] = ts

    signal_rows = UserAccessSignal.objects.filter(
        user_id__in=active_user_ids,
        first_seen_at__lte=current,
        last_seen_at__gte=cutoff,
    ).values(
        "user_id",
        "ip_address",
        "ip_prefix",
        "device_token_hash",
        "local_token_hash",
        "exact_fp_hash",
        "stable_fp_hash",
        "is_mobile",
        "user_agent_family",
        "last_seen_at",
    )
    for row in signal_rows:
        uid = int(row["user_id"])
        restored_at = restored_after_by_user.get(uid)
        if restored_at is not None and row["last_seen_at"] <= restored_at:
            continue
        ip = row["ip_address"] or ""
        ip_prefix = row["ip_prefix"] or ""
        dev = row["device_token_hash"] or ""
        loc = row["local_token_hash"] or ""
        efp = row["exact_fp_hash"] or ""
        sfp = row["stable_fp_hash"] or ""
        ua_family = row["user_agent_family"] or ""
        if row["is_mobile"]:
            has_mobile_signal_by_user[uid] = True
        elif ua_family or efp or sfp:
            has_desktop_signal_by_user[uid] = True
        seen_at = row["last_seen_at"]
        if dev:
            users_by_device[dev].add(uid)
            devices_by_user[uid].add(dev)
            _bump_latest(latest_ts_by_user_device, (uid, dev), seen_at)
            if ip:
                ips_by_device[dev].add(ip)
        if loc:
            users_by_local[loc].add(uid)
            locals_by_user[uid].add(loc)
            _bump_latest(latest_ts_by_user_local, (uid, loc), seen_at)
            if ip:
                ips_by_local[loc].add(ip)
        if efp:
            users_by_exact_fp[efp].add(uid)
            exact_fps_by_user[uid].add(efp)
            if ip:
                _bump_latest(latest_ts_by_user_ip_efp, (uid, ip, efp), seen_at)
            if ip_prefix:
                prefixes_by_exact_fp[efp].add(ip_prefix)
                _bump_latest(latest_ts_by_user_prefix_efp, (uid, ip_prefix, efp), seen_at)
            if dev:
                devices_by_user_exact_fp[(uid, efp)].add(dev)
        if sfp:
            users_by_stable_fp[sfp].add(uid)
            stable_fps_by_user[uid].add(sfp)
            if ip_prefix:
                prefixes_by_stable_fp[sfp].add(ip_prefix)
                stable_fps_by_prefix[ip_prefix].add(sfp)
            if ip:
                stable_fps_by_ip[ip].add(sfp)
                _bump_latest(latest_ts_by_user_ip_sfp, (uid, ip, sfp), seen_at)
        if ip:
            users_by_ip[ip].add(uid)
            ips_by_user[uid].add(ip)
            _bump_latest(latest_ts_by_user_ip, (uid, ip), seen_at)
            if ip_prefix:
                ip_to_prefix[ip] = ip_prefix
        if ip_prefix:
            users_by_prefix[ip_prefix].add(uid)

    event_qs = (
        UserAccessEvent.objects.filter(user_id__in=active_user_ids, created_at__gte=cutoff, created_at__lte=current)
        .order_by("created_at")
        .values_list(
            "user_id",
            "event_type",
            "ip_address",
            "ip_prefix",
            "device_token_hash",
            "local_token_hash",
            "exact_fp_hash",
            "stable_fp_hash",
            "is_mobile",
            "has_device_cookie",
            "created_at",
            "user_agent",
        )
    )
    for raw in event_qs.iterator(chunk_size=2000):
        evt_uid = int(raw[0])
        evt_created_at = raw[10]
        restored_at = restored_after_by_user.get(evt_uid)
        if restored_at is not None and evt_created_at <= restored_at:
            continue
        evt = _EventRow(
            user_id=evt_uid,
            event_type=str(raw[1]),
            ip_address=str(raw[2] or ""),
            ip_prefix=str(raw[3] or ""),
            device_token_hash=str(raw[4] or ""),
            local_token_hash=str(raw[5] or ""),
            exact_fp_hash=str(raw[6] or ""),
            stable_fp_hash=str(raw[7] or ""),
            is_mobile=bool(raw[8]),
            has_device_cookie=bool(raw[9]),
            created_at=evt_created_at,
        )
        evt_ua = str(raw[11] or "")
        if evt.is_mobile:
            has_mobile_signal_by_user[evt.user_id] = True
        elif evt_ua or evt.exact_fp_hash or evt.stable_fp_hash:
            has_desktop_signal_by_user[evt.user_id] = True
        if evt.device_token_hash:
            users_by_device[evt.device_token_hash].add(evt.user_id)
            devices_by_user[evt.user_id].add(evt.device_token_hash)
            _bump_latest(latest_ts_by_user_device, (evt.user_id, evt.device_token_hash), evt_created_at)
            if evt.ip_address:
                ips_by_device[evt.device_token_hash].add(evt.ip_address)
        if evt.local_token_hash:
            users_by_local[evt.local_token_hash].add(evt.user_id)
            locals_by_user[evt.user_id].add(evt.local_token_hash)
            _bump_latest(latest_ts_by_user_local, (evt.user_id, evt.local_token_hash), evt_created_at)
            if evt.ip_address:
                ips_by_local[evt.local_token_hash].add(evt.ip_address)
        if evt.exact_fp_hash:
            users_by_exact_fp[evt.exact_fp_hash].add(evt.user_id)
            exact_fps_by_user[evt.user_id].add(evt.exact_fp_hash)
            if evt.ip_address:
                _bump_latest(latest_ts_by_user_ip_efp, (evt.user_id, evt.ip_address, evt.exact_fp_hash), evt_created_at)
            if evt.ip_prefix:
                prefixes_by_exact_fp[evt.exact_fp_hash].add(evt.ip_prefix)
                _bump_latest(
                    latest_ts_by_user_prefix_efp,
                    (evt.user_id, evt.ip_prefix, evt.exact_fp_hash),
                    evt_created_at,
                )
            if evt.device_token_hash:
                devices_by_user_exact_fp[(evt.user_id, evt.exact_fp_hash)].add(evt.device_token_hash)
            if evt.ip_address and evt.event_type in {
                UserAccessEvent.EventType.LOGIN,
                UserAccessEvent.EventType.FP_REPORT,
                UserAccessEvent.EventType.ACTIVE_SLICE,
                UserAccessEvent.EventType.FOCUS_SWITCH,
            }:
                if evt.has_device_cookie:
                    cookied_on_ip_exact_fp[(evt.ip_address, evt.exact_fp_hash)].add(evt.user_id)
                else:
                    cookieless_on_ip_exact_fp[(evt.ip_address, evt.exact_fp_hash)].add(evt.user_id)
        if evt.stable_fp_hash:
            users_by_stable_fp[evt.stable_fp_hash].add(evt.user_id)
            stable_fps_by_user[evt.user_id].add(evt.stable_fp_hash)
            if evt.ip_prefix:
                prefixes_by_stable_fp[evt.stable_fp_hash].add(evt.ip_prefix)
                stable_fps_by_prefix[evt.ip_prefix].add(evt.stable_fp_hash)
            if evt.ip_address:
                stable_fps_by_ip[evt.ip_address].add(evt.stable_fp_hash)
                _bump_latest(
                    latest_ts_by_user_ip_sfp,
                    (evt.user_id, evt.ip_address, evt.stable_fp_hash),
                    evt_created_at,
                )
        if evt.ip_address:
            users_by_ip[evt.ip_address].add(evt.user_id)
            ips_by_user[evt.user_id].add(evt.ip_address)
            events_by_ip[evt.ip_address].append(evt)
            user_ip_timestamps[(evt.user_id, evt.ip_address)].append(evt.created_at)
            _bump_latest(latest_ts_by_user_ip, (evt.user_id, evt.ip_address), evt_created_at)
            if evt.ip_prefix:
                ip_to_prefix[evt.ip_address] = evt.ip_prefix
        if evt.ip_address and evt.event_type in _CROSS_IP_EVENT_TYPES:
            all_events.append(evt)
        if evt.ip_prefix:
            users_by_prefix[evt.ip_prefix].add(evt.user_id)

    # Global anti-false-positive shields: detect shared public IPs & high-collision fingerprints
    # while preventing a single-PC studio farm (>= 8 alts on 1 PC) from poisoning its own IP/FP as "shared".
    serial_switches, concurrent_overlaps, ip_concurrent_pairs, ip_concurrent_users = _analyze_ip_temporal_patterns(
        events_by_ip,
        public_ip_min_buckets=public_ip_concurrent_min_buckets,
    )
    cross_ip_handoffs, sync_rhythm_buckets = _analyze_cross_ip_behavioral_patterns(
        all_events,
        already_filtered=True,
    )

    shared_public_ips: set[str] = set()
    for ip, uids in users_by_ip.items():
        distinct_fp_count = len(stable_fps_by_ip.get(ip, set()))
        is_multi_hardware_public = distinct_fp_count >= shared_ip_max_devices
        is_crowded_public = len(uids) >= shared_ip_max_users and distinct_fp_count >= 4
        # Require >= 4 distinct concurrent users and >= 4 distinct stable fingerprints per IP
        # so 3 colluding accounts or zero-JS cookieless bots cannot poison their own IP as "shared".
        is_concurrent_public = (
            ip_concurrent_pairs.get(ip, 0) >= public_ip_concurrent_min_pairs
            and len(ip_concurrent_users.get(ip, set())) >= public_ip_concurrent_min_users
            and distinct_fp_count >= public_ip_concurrent_min_users
        )
        if is_multi_hardware_public or is_crowded_public or is_concurrent_public:
            shared_public_ips.add(ip)

    shared_public_prefixes: set[str] = {
        prefix
        for prefix, uids in users_by_prefix.items()
        if len(stable_fps_by_prefix.get(prefix, set())) >= shared_ip_max_devices
        or (len(uids) >= shared_ip_max_users and len(stable_fps_by_prefix.get(prefix, set())) >= 4)
    }
    non_public_prefixes_by_user: dict[int, set[str]] = defaultdict(set)
    for uid, user_ips in ips_by_user.items():
        for ip in user_ips:
            if ip in shared_public_ips:
                continue
            prefix = ip_to_prefix.get(ip, "")
            if prefix and prefix not in shared_public_prefixes:
                non_public_prefixes_by_user[uid].add(prefix)

    # Only treat a fingerprint as "globally common" (e.g. iPhone Safari) when seen across multiple networks.
    common_exact_fps = {
        fp
        for fp, uids in users_by_exact_fp.items()
        if len(uids) >= common_fp_max_users
        and len(prefixes_by_exact_fp.get(fp, set())) >= _COMMON_FP_MIN_DISTINCT_PREFIXES
    }
    common_stable_fps = {
        fp
        for fp, uids in users_by_stable_fp.items()
        if len(uids) >= common_fp_max_users
        and len(prefixes_by_stable_fp.get(fp, set())) >= _COMMON_FP_MIN_DISTINCT_PREFIXES
    }

    # Build bounded candidate pairs via inverted indexes (skipping public IPs and common FPs).
    candidate_pairs: set[tuple[int, int]] = set()
    capped_hard_identity_buckets: list[frozenset[int]] = []

    def _add_bucket_pairs(bucket_users: set[int], *, hard_identity: bool = False) -> None:
        if len(bucket_users) < 2:
            return
        ordered = sorted(bucket_users)
        n_users = len(ordered)
        if n_users > _MAX_BUCKET_PAIR_USERS:
            logger.warning(
                "Anti-alt bucket size %d exceeds %d; emitting sparse anchor+ring edges to avoid O(N^2) blowup",
                n_users,
                _MAX_BUCKET_PAIR_USERS,
            )
            if hard_identity:
                capped_hard_identity_buckets.append(frozenset(ordered))
            anchors = ordered[:2]
            for idx, uid in enumerate(ordered):
                for anchor in anchors:
                    if anchor != uid:
                        pair = (anchor, uid) if anchor < uid else (uid, anchor)
                        candidate_pairs.add(pair)
                nxt = ordered[(idx + 1) % n_users]
                if nxt != uid:
                    pair = (uid, nxt) if uid < nxt else (nxt, uid)
                    candidate_pairs.add(pair)
            return
        for i in range(n_users):
            u = ordered[i]
            for j in range(i + 1, n_users):
                candidate_pairs.add((u, ordered[j]))

    for uids in users_by_canonical_email.values():
        _add_bucket_pairs(uids, hard_identity=True)
    for dev, uids in users_by_device.items():
        is_cafe_dev = bool(ips_by_device.get(dev, set()) & shared_public_ips)
        if len(uids) < 12 or not is_cafe_dev:
            _add_bucket_pairs(uids, hard_identity=not is_cafe_dev)
    for loc, uids in users_by_local.items():
        is_cafe_loc = bool(ips_by_local.get(loc, set()) & shared_public_ips)
        if len(uids) < 12 or not is_cafe_loc:
            _add_bucket_pairs(uids, hard_identity=not is_cafe_loc)
    for efp, uids in users_by_exact_fp.items():
        if efp not in common_exact_fps:
            _add_bucket_pairs(uids)
    for sfp, uids in users_by_stable_fp.items():
        if sfp not in common_stable_fps:
            _add_bucket_pairs(uids)
    for ip, uids in users_by_ip.items():
        if ip not in shared_public_ips:
            _add_bucket_pairs(uids)
    for pair, handoff_cnt in cross_ip_handoffs.items():
        if handoff_cnt >= _CROSS_IP_HANDOFF_MIN_COUNT:
            candidate_pairs.add(pair)
    for pair, sync_cnt in sync_rhythm_buckets.items():
        if sync_cnt >= _SYNC_RHYTHM_MIN_BUCKETS:
            candidate_pairs.add(pair)
    candidate_pairs.update(_load_market_candidate_pairs(active_user_ids, cutoff, now=current))
    if exempt_pairs:
        candidate_pairs = {
            pair
            for pair in candidate_pairs
            if ((pair[0], pair[1]) if pair[0] < pair[1] else (pair[1], pair[0])) not in exempt_pairs
        }

    if not candidate_pairs:
        return []

    behavioral_by_pair = _load_behavioral_signals(
        candidate_pairs,
        snapshots,
        cutoff,
        now=current,
        restored_after_by_user=restored_after_by_user,
    )
    users_by_custom_domain: dict[str, set[int]] = defaultdict(set)
    for uid, snap in snapshots.items():
        custom_dom = extract_custom_email_domain(snap.email)
        if custom_dom:
            users_by_custom_domain[custom_dom].add(uid)

    def _shared_latest_overlap(
        u_id: int,
        v_id: int,
        keys: set[str],
        store: dict[tuple[int, str], datetime],
    ) -> datetime | None:
        best: datetime | None = None
        for key in keys:
            ts_u = store.get((u_id, key))
            ts_v = store.get((v_id, key))
            if ts_u is None or ts_v is None:
                continue
            overlap_ts = min(ts_u, ts_v)
            if best is None or overlap_ts > best:
                best = overlap_ts
        return best

    def _shared_latest_cooccurrence(
        u_id: int,
        v_id: int,
        net_keys: set[str],
        fp_keys: set[str],
        store: dict[tuple[int, str, str], datetime],
    ) -> datetime | None:
        best: datetime | None = None
        for net_key in net_keys:
            for fp_key in fp_keys:
                ts_u = store.get((u_id, net_key, fp_key))
                ts_v = store.get((v_id, net_key, fp_key))
                if ts_u is None or ts_v is None:
                    continue
                overlap_ts = min(ts_u, ts_v)
                if best is None or overlap_ts > best:
                    best = overlap_ts
        return best

    # Evaluate dual-axis pairwise evidence (Identity Axis I x Behavior Axis B).
    evidences_by_pair: dict[tuple[int, int], PairEvidence] = {}
    for u, v in sorted(candidate_pairs):
        norm_pair = (u, v) if u < v else (v, u)
        if norm_pair in exempt_pairs:
            continue
        snap_u = snapshots[u]
        snap_v = snapshots[v]
        reasons: list[str] = []
        is_l1_hard = False

        shared_devices = devices_by_user[u] & devices_by_user[v]
        shared_locals = locals_by_user[u] & locals_by_user[v]
        shared_exact_fps = (exact_fps_by_user[u] & exact_fps_by_user[v]) - common_exact_fps
        shared_stable_fps = (stable_fps_by_user[u] & stable_fps_by_user[v]) - common_stable_fps
        shared_non_public_ips = (ips_by_user[u] & ips_by_user[v]) - shared_public_ips
        shared_non_public_prefixes = non_public_prefixes_by_user[u] & non_public_prefixes_by_user[v]

        u_is_mobile_only = has_mobile_signal_by_user[u] and not has_desktop_signal_by_user[u]
        v_is_mobile_only = has_mobile_signal_by_user[v] and not has_desktop_signal_by_user[v]
        both_mobile = u_is_mobile_only and v_is_mobile_only
        serial_count = serial_switches.get((u, v), 0)
        concurrent_count = concurrent_overlaps.get((u, v), 0)
        handoff_count = cross_ip_handoffs.get((u, v), 0)
        sync_count = sync_rhythm_buckets.get((u, v), 0)
        ip_comovement = _count_ip_comovement(u, v, shared_non_public_ips, user_ip_timestamps)

        def _max_ts(ts_a: datetime | None, ts_b: datetime | None) -> datetime | None:
            if ts_a is not None and ts_b is not None:
                return max(ts_a, ts_b)
            return ts_a if ts_a is not None else ts_b

        # Evaluate each identity signal with its own independent 7d-plateau + 14d half-life decay
        # so a fresh weak signal (e.g. S4_WEAK) never masks an older stale S1 cookie.
        has_s0_email = False
        s0_decayed = 0
        if snap_u.canonical_email and snap_u.canonical_email == snap_v.canonical_email:
            s0_decayed = 100
            has_s0_email = True
            reasons.append("S0:同源归一化邮箱")

        s1_raw = 0
        s1_is_l1_raw = False
        s1_ts: datetime | None = None
        if shared_devices or shared_locals:
            non_cafe_devs = {
                dev
                for dev in shared_devices
                if not (len(users_by_device[dev]) >= 10 and bool(ips_by_device[dev] & shared_public_ips))
            }
            non_cafe_locs = {
                loc
                for loc in shared_locals
                if not (len(users_by_local[loc]) >= 10 and bool(ips_by_local[loc] & shared_public_ips))
            }
            dev_cafe_suspect = bool(shared_devices) and not non_cafe_devs
            loc_cafe_suspect = bool(shared_locals) and not non_cafe_locs
            if non_cafe_devs or non_cafe_locs:
                s1_raw = 95
                s1_is_l1_raw = True
                s1_ts = _max_ts(
                    _shared_latest_overlap(u, v, non_cafe_devs, latest_ts_by_user_device),
                    _shared_latest_overlap(u, v, non_cafe_locs, latest_ts_by_user_local),
                )
                if non_cafe_devs:
                    reasons.append("S1:同持久设备Cookie")
                if non_cafe_locs:
                    reasons.append("S1:同本地设备标记")
            else:
                s1_raw = 50
                s1_ts = _max_ts(
                    _shared_latest_overlap(u, v, shared_devices, latest_ts_by_user_device),
                    _shared_latest_overlap(u, v, shared_locals, latest_ts_by_user_local),
                )
                if dev_cafe_suspect:
                    reasons.append("S1:公共高共享环境设备号(已降权)")
                if loc_cafe_suspect:
                    reasons.append("S1:公共高共享环境本地设备标记(已降权)")
        s1_weight = _time_decay_weight(s1_ts, current=current) if s1_raw > 0 else 1.0
        s1_decayed = int(round(s1_raw * s1_weight)) if s1_raw > 0 else 0
        s1_is_l1 = s1_is_l1_raw and s1_decayed >= 90

        # S2: Exact browser fingerprint match (Primary Chrome/Edge Incognito detector)
        incognito_evasion = False
        if shared_exact_fps and shared_non_public_ips and not shared_devices:
            for efp in shared_exact_fps:
                if (
                    len(devices_by_user_exact_fp.get((u, efp), set())) >= 2
                    or len(devices_by_user_exact_fp.get((v, efp), set())) >= 2
                ):
                    incognito_evasion = True
                    break
                for ip in shared_non_public_ips:
                    cookied_set = cookied_on_ip_exact_fp.get((ip, efp), set())
                    cookieless_set = cookieless_on_ip_exact_fp.get((ip, efp), set())
                    if (
                        (u in cookied_set and v in cookieless_set)
                        or (v in cookied_set and u in cookieless_set)
                        or (u in cookieless_set and v in cookieless_set)
                    ):
                        incognito_evasion = True
                        break
                if incognito_evasion:
                    break

        s2_raw = 0
        s2_is_l1_raw = False
        s2_ts: datetime | None = None
        s3_raw = 0
        s3_ts: datetime | None = None
        if shared_exact_fps and (shared_non_public_ips or shared_non_public_prefixes):
            if shared_non_public_ips:
                s2_ts = _shared_latest_cooccurrence(
                    u, v, shared_non_public_ips, shared_exact_fps, latest_ts_by_user_ip_efp
                )
            else:
                s2_ts = _shared_latest_cooccurrence(
                    u, v, shared_non_public_prefixes, shared_exact_fps, latest_ts_by_user_prefix_efp
                )
            if both_mobile:
                s2_raw = 45 if shared_non_public_ips else 25
            else:
                s2_raw = 75 if shared_non_public_ips else 60
            if serial_count >= 1 and concurrent_count == 0:
                s2_raw += 20
                reasons.append(f"S2b:同IP严格串行切号({serial_count}次)")
            if incognito_evasion and shared_non_public_ips:
                s2_raw += 15
                reasons.append("S2c:无痕/清Cookie规避切号特征")
            if s2_raw >= 95 and not both_mobile:
                s2_is_l1_raw = True
            reasons.append("S2:精确浏览器指纹+同网络命中")
        # S3: Cross-browser stable hardware fingerprint (Chrome + Edge / Firefox on same PC)
        elif shared_stable_fps and shared_non_public_ips and not both_mobile:
            s3_ts = _shared_latest_cooccurrence(
                u, v, shared_non_public_ips, shared_stable_fps, latest_ts_by_user_ip_sfp
            )
            s3_raw = 55
            reasons.append("S3:跨浏览器硬件稳定指纹+同非公共IP")
            if serial_count >= 2 and concurrent_count == 0:
                s3_raw += 25
                reasons.append(f"S3b:严格串行切号({serial_count}次)")
            elif serial_count == 1 and concurrent_count == 0:
                s3_raw += 15
                reasons.append("S3b:串行切号(1次)")
        s2_weight = _time_decay_weight(s2_ts, current=current) if s2_raw > 0 else 1.0
        s2_decayed = int(round(s2_raw * s2_weight)) if s2_raw > 0 else 0
        s2_is_l1 = s2_is_l1_raw and s2_decayed >= 90
        s3_weight = _time_decay_weight(s3_ts, current=current) if s3_raw > 0 else 1.0
        s3_decayed = int(round(s3_raw * s3_weight)) if s3_raw > 0 else 0

        # S4: Residential dynamic IP co-movement (PC + Phone / Multi-phone on same home Wi-Fi)
        s4_raw = 0
        s4_ts: datetime | None = None
        s4_is_comovement = False
        if ip_comovement >= 2:
            s4_is_comovement = True
            s4_ts = _shared_latest_overlap(u, v, shared_non_public_ips, latest_ts_by_user_ip)
            s4_raw = 65 if ip_comovement >= 3 else 50
            reasons.append(f"S4:动态家宽IP漂移共现({ip_comovement}个IP)")
            if serial_count >= 2 and concurrent_count == 0:
                s4_raw += 15
                reasons.append(f"S4b:家宽串行切号({serial_count}次)")
        elif shared_non_public_ips and max(s0_decayed, s1_decayed, s2_decayed, s3_decayed) == 0:
            s4_ts = _shared_latest_overlap(u, v, shared_non_public_ips, latest_ts_by_user_ip)
            s4_raw = 20
            reasons.append("S4_WEAK:单非公共IP重合")
        s4_weight = _time_decay_weight(s4_ts, current=current) if s4_raw > 0 else 1.0
        s4_decayed = int(round(s4_raw * s4_weight)) if s4_raw > 0 else 0

        decayed_candidates = (
            ("S0", s0_decayed, 1.0),
            ("S1", s1_decayed, s1_weight),
            ("S2", s2_decayed, s2_weight),
            ("S3", s3_decayed, s3_weight),
            ("S4", s4_decayed, s4_weight),
        )
        winner_label, decayed_base_score, decay_weight = max(decayed_candidates, key=lambda item: item[1])
        s4_only_distinct_hardware = (
            winner_label == "S4"
            and s4_is_comovement
            and not (shared_devices or shared_locals or shared_exact_fps or shared_stable_fps)
        )
        is_l1_hard = has_s0_email or s1_is_l1 or s2_is_l1
        if not has_s0_email and decay_weight < 0.99 and decayed_base_score > 0:
            reasons.append(f"DECAY:历史信号半衰期权重({winner_label}:{decay_weight:.2f})")

        # Behavior Axis B (with mentor_gift vs alt_feeding separation and cross-IP signals).
        beh = behavioral_by_pair[(u, v)]
        market_cls = beh["market_classification"]
        mentor_gift_filtered = False
        has_suspicious_market_feeding = False
        raw_behavior_score = 0

        if market_cls == "mentor_gift":
            mentor_gift_filtered = True
            reasons.append(f"S5_MENTOR_GIFT:老带新友好赠予已豁免({beh['mentor_gift_trades']}笔)")
        elif market_cls in {"alt_feeding", "mutual_suspicious"}:
            has_suspicious_market_feeding = True
            market_pts = 25
            if beh["has_round_trip_or_cycle"] or market_cls == "mutual_suspicious":
                market_pts += 10
            if beh["fan_in_sender_count"] >= 2:
                market_pts += 10
            if beh["suspicious_feeding_trades"] >= 3:
                market_pts += 10
            market_pts = min(45, market_pts)
            raw_behavior_score += market_pts
            reasons.append(f"S5:集市异常输血/对倒({market_cls},偏离{beh['high_deviation_trades']}笔,+{market_pts})")

        custom_domain_u = extract_custom_email_domain(snap_u.email)
        custom_domain_v = extract_custom_email_domain(snap_v.email)
        shared_custom_domain = ""
        custom_domain_cluster_size = 0
        if (
            custom_domain_u
            and custom_domain_u == custom_domain_v
            and len(users_by_custom_domain[custom_domain_u]) >= _CUSTOM_DOMAIN_CLUSTER_MIN_USERS
        ):
            shared_custom_domain = custom_domain_u
            custom_domain_cluster_size = len(users_by_custom_domain[custom_domain_u])
            reasons.append(
                f"S_CUSTOM_DOMAIN:同小众自定义邮箱域名({shared_custom_domain},{custom_domain_cluster_size}号,仅观察)"
            )

        raid_is_alt_signal = beh["raid_battles"] >= 3 and (
            bool(beh.get("raid_battles_mutual")) or has_suspicious_market_feeding
        )
        if raid_is_alt_signal:
            raw_behavior_score += 20
            raid_mode = "双向互刷" if beh.get("raid_battles_mutual") else "单向高频+集市输血"
            reasons.append(f"S5:踢馆高频交手({beh['raid_battles']}场,{raid_mode})")
        elif beh["raid_battles"] >= 3:
            reasons.append(f"S5_RAID_ONEWAY:单向高频踢馆({beh['raid_battles']}场,仅观察)")

        prestige_u = max(snap_u.prestige_silver_spent // _PRESTIGE_SILVER_THRESHOLD, snap_u.prestige)
        prestige_v = max(snap_v.prestige_silver_spent // _PRESTIGE_SILVER_THRESHOLD, snap_v.prestige)
        higher_prestige = max(prestige_u, prestige_v)
        lower_prestige = min(prestige_u, prestige_v)
        strong_asymmetry = higher_prestige >= 2000 and (lower_prestige == 0 or higher_prestige >= lower_prestige * 3)

        if beh["same_guild"] and strong_asymmetry:
            raw_behavior_score += 15
            reasons.append("S5:同帮会且1强1弱发育不对称")

        reg_gap_hours = abs((snap_u.date_joined - snap_v.date_joined).total_seconds()) / 3600.0
        stem_u = extract_email_prefix_stem(snap_u.email)
        stem_v = extract_email_prefix_stem(snap_v.email)
        matching_email_stem = bool(stem_u[0] and stem_u == stem_v)
        if matching_email_stem:
            raw_behavior_score += 20
            reasons.append("S5:序列化相似邮箱前缀")
        elif reg_gap_hours <= 24.0 and (shared_non_public_ips or shared_stable_fps or shared_exact_fps):
            raw_behavior_score += 20
            reasons.append("S5:24小时内同环境连续注册")
        elif strong_asymmetry and (shared_exact_fps or shared_stable_fps or ip_comovement >= 2):
            raw_behavior_score += 15
            reasons.append("S5:主弱发育显著不对称")

        non_timing_behavior_score = max(0, min(100, raw_behavior_score))
        if handoff_count >= _CROSS_IP_HANDOFF_MIN_COUNT:
            raw_behavior_score += 20
            reasons.append(f"B_HANDOFF:跨IP接力切号({handoff_count}次)")
        if sync_count >= _SYNC_RHYTHM_MIN_BUCKETS:
            raw_behavior_score += 15
            reasons.append(f"B_SYNC:跨IP同步活跃节律({sync_count}个5分钟桶)")

        behavior_score = max(0, min(100, raw_behavior_score))
        s5_bonus = min(35, behavior_score)
        identity_score = max(0, min(100, decayed_base_score))
        total_score = decayed_base_score + s5_bonus

        # Protect families sharing dynamic home Wi-Fi across separate physical devices:
        # mentor_gift and neutral trades never bypass S6_FAMILY_GUARD.
        has_hard_feeding_or_batch = bool(
            has_suspicious_market_feeding
            or raid_is_alt_signal
            or matching_email_stem
            or (reg_gap_hours <= 24.0 and bool(shared_non_public_ips))
        )
        family_guarded = bool(s4_only_distinct_hardware and not has_hard_feeding_or_batch)
        if family_guarded and total_score >= auto_min_confidence:
            total_score = auto_min_confidence - 5
            reasons.append("S6_FAMILY_GUARD:异设备家宽无强输血实锤(仅观察不自动封)")

        has_unshielded_s0 = has_s0_email
        # S6: Anti-false-positive shield for genuinely concurrent separate devices (mentor_gift never disables shield).
        if (
            concurrent_count >= 2
            and not (shared_devices or shared_locals)
            and not has_suspicious_market_feeding
            and not raid_is_alt_signal
        ):
            identity_score = max(0, identity_score - 45)
            total_score = max(0, total_score - 45)
            is_l1_hard = False
            has_unshielded_s0 = False
            reasons.append(f"S6_SHIELD:独立设备并发活跃降权(-45,重合{concurrent_count}个5分钟时间桶)")

        final_score = max(0, min(100, max(total_score, behavior_score if has_suspicious_market_feeding else 0)))
        if final_score >= edge_min_score or (has_suspicious_market_feeding and behavior_score >= 30):
            evidences_by_pair[(u, v)] = PairEvidence(
                user_a=u,
                user_b=v,
                score=final_score,
                is_l1_hard=is_l1_hard,
                reasons=tuple(dict.fromkeys(reasons)),
                metrics={
                    "shared_devices": len(shared_devices),
                    "shared_locals": len(shared_locals),
                    "shared_exact_fps": len(shared_exact_fps),
                    "shared_stable_fps": len(shared_stable_fps),
                    "shared_non_public_ips": len(shared_non_public_ips),
                    "ip_comovement": ip_comovement,
                    "serial_switches": serial_count,
                    "concurrent_overlaps": concurrent_count,
                    "cross_ip_handoffs": handoff_count,
                    "sync_rhythm_buckets": sync_count,
                    "non_timing_behavior_score": non_timing_behavior_score,
                    "decay_weight": round(decay_weight, 4),
                    "market_trades": beh["market_trades"],
                    "market_classification": market_cls,
                    "suspicious_feeding_trades": beh["suspicious_feeding_trades"],
                    "mentor_gift_trades": beh["mentor_gift_trades"],
                    "has_round_trip_or_cycle": beh["has_round_trip_or_cycle"],
                    "fan_in_sender_count": beh["fan_in_sender_count"],
                    "raid_battles": beh["raid_battles"],
                    "raid_battles_mutual": bool(beh.get("raid_battles_mutual")),
                    "custom_domain": shared_custom_domain,
                    "custom_domain_cluster_size": custom_domain_cluster_size,
                    "same_guild": beh["same_guild"],
                    "both_mobile": both_mobile,
                },
                identity_score=identity_score,
                behavior_score=behavior_score,
                mentor_gift_filtered=mentor_gift_filtered,
                has_unshielded_s0=has_unshielded_s0,
                family_guarded=family_guarded,
            )

    if not evidences_by_pair:
        return []

    def _classify_cluster(
        member_ids: list[int],
        evidences: list[PairEvidence],
    ) -> tuple[int, int, int, int, int, float, int, bool, bool, bool, bool, str, str, str, bool]:
        has_s0 = any(ev.has_unshielded_s0 for ev in evidences)
        has_l1 = any(ev.is_l1_hard for ev in evidences)
        any_family_guarded = any(ev.family_guarded for ev in evidences)
        min_edge_score = min(ev.score for ev in evidences)
        avg_edge_score = int(round(sum(ev.score for ev in evidences) / len(evidences)))
        avg_identity = int(round(sum(ev.identity_score for ev in evidences) / len(evidences)))
        max_behavior = max(ev.behavior_score for ev in evidences)
        max_non_timing_behavior = max(
            int(ev.metrics.get("non_timing_behavior_score", ev.behavior_score)) for ev in evidences
        )
        is_dense_core, edge_density, min_node_degree = _is_dense_auto_enforceable_core(
            member_ids,
            evidences,
            trio_min_density=trio_min_edge_density,
            multi_min_density=multi_min_edge_density,
            min_node_degree=cluster_min_node_degree,
            exempt_pairs=exempt_pairs,
        )
        sparse_cap_hard_bucket = False
        if not is_dense_core and len(member_ids) > 2 and (has_s0 or has_l1) and capped_hard_identity_buckets:
            member_set = set(member_ids)
            if any(member_set.issubset(bucket) for bucket in capped_hard_identity_buckets):
                is_dense_core = True
                sparse_cap_hard_bucket = True
        both_mobile_only = (not has_l1) and all(bool(ev.metrics.get("both_mobile")) for ev in evidences)
        mentor_filtered = any(ev.mentor_gift_filtered for ev in evidences)
        has_cluster_alt_feeding = any(
            (not ev.mentor_gift_filtered)
            and ev.metrics.get("market_classification") in {"alt_feeding", "mutual_suspicious"}
            for ev in evidences
        )
        downgraded_reason = ""
        if (has_s0 or has_l1) and is_dense_core and (not both_mobile_only) and max_non_timing_behavior >= 25:
            tier = TIER_4_BAN
            level = AltDetectionCluster.EvidenceLevel.L1_HARD
            auto_enforceable = True
        elif (has_s0 or has_l1) and is_dense_core and (not both_mobile_only):
            tier = TIER_3_TEMP_FREEZE
            level = AltDetectionCluster.EvidenceLevel.L1_HARD
            auto_enforceable = True
        elif (not has_s0 and not has_l1) and any_family_guarded and not has_cluster_alt_feeding:
            tier = TIER_0_WATCH
            level = AltDetectionCluster.EvidenceLevel.L3_WATCH
            auto_enforceable = False
            downgraded_reason = "family_guard_watch_only"
        elif (
            avg_identity >= 75
            and max_behavior >= 25
            and avg_edge_score >= auto_min_confidence
            and is_dense_core
            and (not both_mobile_only)
        ):
            tier = TIER_3_TEMP_FREEZE
            level = AltDetectionCluster.EvidenceLevel.L2_HIGH
            auto_enforceable = True
        elif avg_identity >= 70 or (max_behavior >= 35 and has_cluster_alt_feeding):
            tier = TIER_2_SOFT_ISOLATE
            level = AltDetectionCluster.EvidenceLevel.L3_WATCH
            auto_enforceable = False
            if len(member_ids) == 2 and max_behavior >= 35 and has_cluster_alt_feeding:
                downgraded_reason = "pair_alt_feeding_soft_isolate"
            elif not is_dense_core and any(ev.score >= auto_min_confidence for ev in evidences):
                downgraded_reason = "low_edge_density_chain"
            elif both_mobile_only and any(ev.score >= auto_min_confidence for ev in evidences):
                downgraded_reason = "both_mobile_only"
        else:
            tier = TIER_0_WATCH
            level = AltDetectionCluster.EvidenceLevel.L3_WATCH
            auto_enforceable = False
            if not is_dense_core and any(ev.score >= auto_min_confidence for ev in evidences):
                downgraded_reason = "low_edge_density_chain"
            elif both_mobile_only and any(ev.score >= auto_min_confidence for ev in evidences):
                downgraded_reason = "both_mobile_only"

        return (
            min(100, avg_edge_score),
            min(100, avg_identity),
            min(100, max_behavior),
            min_edge_score,
            avg_edge_score,
            edge_density,
            min_node_degree,
            both_mobile_only,
            mentor_filtered,
            has_s0,
            sparse_cap_hard_bucket,
            downgraded_reason,
            level,
            tier,
            auto_enforceable,
        )

    # Build watch-level clusters and extract strong cores (>= auto_min_confidence) in O(E).
    all_nodes = {uid for pair in evidences_by_pair for uid in pair}
    watch_components = _connected_components(all_nodes, list(evidences_by_pair.keys()))
    user_to_comp_idx: dict[int, int] = {}
    for comp_idx, comp in enumerate(watch_components):
        for uid in comp:
            user_to_comp_idx[uid] = comp_idx
    comp_evidences_by_idx: dict[int, list[PairEvidence]] = defaultdict(list)
    for (u, _v), ev in evidences_by_pair.items():
        owner_idx = user_to_comp_idx.get(u)
        if owner_idx is not None:
            comp_evidences_by_idx[owner_idx].append(ev)

    def _is_standalone_alt_feeding_edge(ev: PairEvidence) -> bool:
        return (
            ev.behavior_score >= 35
            and not ev.mentor_gift_filtered
            and ev.metrics.get("market_classification") in {"alt_feeding", "mutual_suspicious"}
        )

    clusters: list[DetectedClusterCandidate] = []
    for comp_idx, comp in enumerate(watch_components):
        comp_evidences = comp_evidences_by_idx.get(comp_idx, [])
        if not comp_evidences:
            continue
        if len(comp) <= max_allowed:
            if len(comp) == 2 and len(comp_evidences) == 1 and _is_standalone_alt_feeding_edge(comp_evidences[0]):
                pass
            else:
                continue
        # Iteratively peel pendant degree-1 alt_feeding leaves (even if score >= auto_min_confidence)
        # so a peripheral feeding edge never downgrades an attached dense core to low_edge_density_chain.
        strong_ev_by_pair: dict[tuple[int, int], PairEvidence] = {}
        strong_adj: dict[int, set[tuple[int, int]]] = defaultdict(set)
        for ev in comp_evidences:
            if ev.score >= auto_min_confidence:
                pair_key = (ev.user_a, ev.user_b) if ev.user_a < ev.user_b else (ev.user_b, ev.user_a)
                if pair_key not in strong_ev_by_pair:
                    strong_ev_by_pair[pair_key] = ev
                    strong_adj[pair_key[0]].add(pair_key)
                    strong_adj[pair_key[1]].add(pair_key)

        leaf_queue = deque(uid for uid, incident in strong_adj.items() if len(incident) == 1)
        while leaf_queue:
            leaf_uid = leaf_queue.popleft()
            incident = strong_adj.get(leaf_uid)
            if not incident or len(incident) != 1:
                continue
            pair_key = next(iter(incident))
            leaf_ev = strong_ev_by_pair.get(pair_key)
            if leaf_ev is None or not _is_standalone_alt_feeding_edge(leaf_ev):
                continue
            del strong_ev_by_pair[pair_key]
            u, v = pair_key
            other_uid = v if u == leaf_uid else u
            strong_adj[leaf_uid].discard(pair_key)
            strong_adj[other_uid].discard(pair_key)
            if len(strong_adj[other_uid]) == 1:
                leaf_queue.append(other_uid)

        strong_edges = list(strong_ev_by_pair.keys())
        strong_nodes = {uid for pair in strong_edges for uid in pair}
        strong_components = [sc for sc in _connected_components(strong_nodes, strong_edges) if len(sc) > max_allowed]

        groups: list[tuple[list[int], list[PairEvidence]]] = []
        if strong_components:
            core_sets: list[set[int]] = []
            for sc in strong_components:
                sc_set = set(sc)
                core_sets.append(sc_set)
                sc_evidences = [
                    ev
                    for ev in comp_evidences
                    if ev.user_a in sc_set and ev.user_b in sc_set and ev.score >= auto_min_confidence
                ]
                groups.append((sc, sc_evidences))
            # Retain non-core alt_feeding edges attached to a strong core as TIER_2_SOFT_ISOLATE pairs.
            for ev in comp_evidences:
                if _is_standalone_alt_feeding_edge(ev) and not any(
                    ev.user_a in core_set and ev.user_b in core_set for core_set in core_sets
                ):
                    pair_members = [ev.user_a, ev.user_b] if ev.user_a < ev.user_b else [ev.user_b, ev.user_a]
                    groups.append((pair_members, [ev]))
        else:
            groups.append((comp, comp_evidences))

        for member_ids, grp_evidences in groups:
            (
                confidence,
                cluster_identity,
                cluster_behavior,
                min_edge_score,
                avg_edge_score,
                edge_density,
                min_node_degree,
                both_mobile_only,
                mentor_filtered,
                has_unshielded_s0,
                sparse_cap_hard_bucket,
                downgraded_reason,
                level,
                tier,
                auto_enforceable,
            ) = _classify_cluster(member_ids, grp_evidences)
            clusters.append(
                _build_cluster_candidate(
                    member_ids=member_ids,
                    confidence=confidence,
                    evidence_level=level,
                    auto_enforceable=auto_enforceable,
                    evidences=grp_evidences,
                    snapshots=snapshots,
                    min_edge_score=min_edge_score,
                    avg_edge_score=avg_edge_score,
                    edge_density=edge_density,
                    min_node_degree=min_node_degree,
                    both_mobile_only=both_mobile_only,
                    downgraded_reason=downgraded_reason,
                    threshold_snapshot=threshold_snapshot,
                    identity_score=cluster_identity,
                    behavior_score=cluster_behavior,
                    recommended_tier=tier,
                    mentor_gift_filtered=mentor_filtered,
                    has_unshielded_s0=has_unshielded_s0,
                    sparse_cap_hard_bucket=sparse_cap_hard_bucket,
                )
            )

    clusters.sort(key=lambda item: (-item.confidence_score, -len(item.member_user_ids), item.cluster_key))
    return clusters


def _build_cluster_candidate(
    *,
    member_ids: list[int],
    confidence: int,
    evidence_level: str,
    auto_enforceable: bool,
    evidences: list[PairEvidence],
    snapshots: dict[int, _UserSnapshot],
    min_edge_score: int,
    avg_edge_score: int,
    edge_density: float,
    min_node_degree: int,
    both_mobile_only: bool,
    downgraded_reason: str,
    threshold_snapshot: dict[str, Any],
    identity_score: int = 0,
    behavior_score: int = 0,
    recommended_tier: str = TIER_0_WATCH,
    mentor_gift_filtered: bool = False,
    has_unshielded_s0: bool = False,
    sparse_cap_hard_bucket: bool = False,
) -> DetectedClusterCandidate:
    ordered_ids = sorted(member_ids)
    key_raw = ",".join(str(uid) for uid in ordered_ids)
    cluster_key = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:32]

    members_detail = []
    for uid in ordered_ids:
        snap = snapshots[uid]
        members_detail.append(
            {
                "user_id": uid,
                "username": snap.username,
                "date_joined": snap.date_joined.isoformat(),
                "prestige_silver_spent": snap.prestige_silver_spent,
                "prestige": snap.prestige,
                "asset_estimate": snap.asset_estimate,
                "exempt": snap.anti_alt_exempt,
                "warning_count": snap.anti_alt_warning_count,
            }
        )

    edges_detail = [
        {
            "pair": [ev.user_a, ev.user_b],
            "usernames": [snapshots[ev.user_a].username, snapshots[ev.user_b].username],
            "score": ev.score,
            "identity_score": ev.identity_score,
            "behavior_score": ev.behavior_score,
            "mentor_gift_filtered": ev.mentor_gift_filtered,
            "has_unshielded_s0": ev.has_unshielded_s0,
            "family_guarded": ev.family_guarded,
            "is_l1_hard": ev.is_l1_hard,
            "reasons": list(ev.reasons),
            "metrics": ev.metrics,
        }
        for ev in sorted(evidences, key=lambda item: (-item.score, item.user_a, item.user_b))
    ]

    return DetectedClusterCandidate(
        cluster_key=cluster_key,
        member_user_ids=ordered_ids,
        confidence_score=confidence,
        evidence_level=evidence_level,
        auto_enforceable=auto_enforceable,
        pair_evidences=evidences,
        identity_score=identity_score,
        behavior_score=behavior_score,
        recommended_tier=recommended_tier,
        mentor_gift_filtered=mentor_gift_filtered,
        tier=recommended_tier,
        has_unshielded_s0=has_unshielded_s0,
        evidence_summary={
            "rule_version": _RULE_VERSION,
            "member_count": len(ordered_ids),
            "evidence_level": evidence_level,
            "confidence_score": confidence,
            "identity_score": identity_score,
            "behavior_score": behavior_score,
            "recommended_tier": recommended_tier,
            "tier": recommended_tier,
            "mentor_gift_filtered": mentor_gift_filtered,
            "has_unshielded_s0": has_unshielded_s0,
            "min_edge_score": min_edge_score,
            "avg_edge_score": avg_edge_score,
            "edge_density": round(edge_density, 4),
            "min_node_degree": min_node_degree,
            "both_mobile_only": both_mobile_only,
            "sparse_cap_hard_bucket": sparse_cap_hard_bucket,
            "downgraded_reason": downgraded_reason,
            "thresholds": dict(threshold_snapshot),
            "members": members_detail,
            "edges": edges_detail,
        },
    )
