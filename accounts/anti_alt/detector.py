"""High-precision multi-signal anti-alt graph clustering and scoring engine."""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from accounts.models import AccountSanction, AltDetectionCluster, User, UserAccessEvent, UserAccessSignal
from core.config import ANTI_ALT

from .email_policy import extract_email_prefix_stem

logger = logging.getLogger(__name__)

_SERIAL_SWITCH_MAX_GAP_SECONDS = 900  # 15 minutes
_CONCURRENT_OVERLAP_SECONDS = 10  # ±10 seconds on distinct hardware = 2 simultaneous players
_ACTIVE_SLICE_CONCURRENT_SECONDS = 120  # ±2 minutes interleaved active_slice on distinct hardware
_IP_CO_MOVEMENT_MAX_GAP_SECONDS = 86400  # Same dynamic IP used by both accounts within 24h
_PRESTIGE_SILVER_THRESHOLD = 1000  # Matches gameplay.services.manor.prestige.PRESTIGE_SILVER_THRESHOLD
_COMMON_FP_MIN_DISTINCT_PREFIXES = 4  # Require >= 4 /24 networks to classify a fingerprint as globally common


@dataclass(frozen=True)
class PairEvidence:
    user_a: int
    user_b: int
    score: int
    is_l1_hard: bool
    reasons: tuple[str, ...]
    metrics: dict[str, Any]


@dataclass
class DetectedClusterCandidate:
    cluster_key: str
    member_user_ids: list[int]
    confidence_score: int
    evidence_level: str
    auto_enforceable: bool
    pair_evidences: list[PairEvidence] = field(default_factory=list)
    evidence_summary: dict[str, Any] = field(default_factory=dict)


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


def _load_bot_user_ids() -> set[int]:
    try:
        from gameplay.models import BotProfile

        return set(BotProfile.objects.values_list("manor__user_id", flat=True))
    except Exception:
        logger.warning("Failed to load BotProfile user IDs for anti-alt exclusion", exc_info=True)
        return set()


def _load_latest_restored_at(user_ids: set[int]) -> dict[int, datetime]:
    """Return each user's most recent admin restoration timestamp so pardoned pre-restore signals are ignored."""
    if not user_ids:
        return {}
    rows = (
        AccountSanction.objects.filter(
            user_id__in=user_ids,
            status=AccountSanction.Status.RESTORED,
            restored_at__isnull=False,
        )
        .values("user_id")
        .annotate(latest_restored=Max("restored_at"))
    )
    return {int(row["user_id"]): row["latest_restored"] for row in rows if row["latest_restored"] is not None}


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

    users = (
        User.objects.filter(
            pk__in=eligible_ids,
            is_staff=False,
            is_superuser=False,
            email_verified=True,
        )
        .exclude(ban_status=User.BanStatus.PERMANENT)
        .only(
            "id",
            "username",
            "email",
            "canonical_email",
            "date_joined",
            "anti_alt_exempt",
            "anti_alt_warning_count",
            "anti_alt_last_warned_at",
        )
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
    except Exception:
        logger.warning("Failed to enrich anti-alt user snapshots with Manor metrics", exc_info=True)

    return snapshots


def _load_behavioral_signals(
    candidate_pairs: set[tuple[int, int]],
    snapshots: dict[int, _UserSnapshot],
    cutoff: datetime,
) -> dict[tuple[int, int], dict[str, int]]:
    """Collect read-only in-game interaction evidence strictly scoped to candidate pairs."""
    result: dict[tuple[int, int], dict[str, int]] = defaultdict(
        lambda: {"market_trades": 0, "raid_battles": 0, "same_guild": 0}
    )
    if not candidate_pairs:
        return result

    involved_users = {uid for pair in candidate_pairs for uid in pair}
    manor_to_user = {
        snap.manor_id: uid for uid, snap in snapshots.items() if uid in involved_users and snap.manor_id is not None
    }
    manor_ids = set(manor_to_user.keys())

    if manor_ids:
        try:
            from trade.models import MarketTransaction

            tx_rows = MarketTransaction.objects.filter(
                transaction_at__gte=cutoff,
                buyer_id__in=manor_ids,
                listing__seller_id__in=manor_ids,
            ).values_list("buyer_id", "listing__seller_id")
            for buyer_manor_id, seller_manor_id in tx_rows:
                u = manor_to_user.get(int(buyer_manor_id))
                v = manor_to_user.get(int(seller_manor_id))
                if u is None or v is None or u == v:
                    continue
                pair = (u, v) if u < v else (v, u)
                if pair in candidate_pairs:
                    result[pair]["market_trades"] += 1
        except Exception:
            logger.debug("Skipping market behavioral signal enrichment", exc_info=True)

        try:
            from gameplay.models import RaidRun

            raid_rows = RaidRun.objects.filter(
                started_at__gte=cutoff,
                attacker_id__in=manor_ids,
                defender_id__in=manor_ids,
            ).values_list("attacker_id", "defender_id")
            for atk_manor_id, def_manor_id in raid_rows:
                u = manor_to_user.get(int(atk_manor_id))
                v = manor_to_user.get(int(def_manor_id))
                if u is None or v is None or u == v:
                    continue
                pair = (u, v) if u < v else (v, u)
                if pair in candidate_pairs:
                    result[pair]["raid_battles"] += 1
        except Exception:
            logger.debug("Skipping raid behavioral signal enrichment", exc_info=True)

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
    except Exception:
        logger.debug("Skipping guild behavioral signal enrichment", exc_info=True)

    return result


def _analyze_ip_temporal_patterns(
    events_by_ip: dict[str, list[_EventRow]],
) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], int], dict[str, int]]:
    """Compute serial-switch counts and distinct-hardware concurrent overlaps across IP timelines."""
    serial_switches: dict[tuple[int, int], int] = defaultdict(int)
    concurrent_overlaps_by_pair: dict[tuple[int, int], set[int]] = defaultdict(set)
    concurrent_pairs_by_ip: dict[str, set[tuple[int, int]]] = defaultdict(set)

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
                            if len(concurrent_overlaps_by_pair[pair]) >= 2:
                                concurrent_pairs_by_ip[ip].add(pair)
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

    concurrent_counts = {pair: len(buckets) for pair, buckets in concurrent_overlaps_by_pair.items()}
    ip_concurrent_pair_counts = {ip: len(pairs) for ip, pairs in concurrent_pairs_by_ip.items()}
    return serial_switches, concurrent_counts, ip_concurrent_pair_counts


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

    cutoff = current - timedelta(days=window_days)
    snapshots = _load_active_human_snapshots(cutoff)
    if len(snapshots) <= max_allowed:
        return []

    active_user_ids = set(snapshots.keys())
    restored_after_by_user = _load_latest_restored_at(active_user_ids)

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
    devices_by_ip: dict[str, set[str]] = defaultdict(set)
    ips_by_device: dict[str, set[str]] = defaultdict(set)
    users_by_prefix: dict[str, set[int]] = defaultdict(set)
    stable_fps_by_prefix: dict[str, set[str]] = defaultdict(set)

    for uid, snap in snapshots.items():
        if snap.canonical_email:
            users_by_canonical_email[snap.canonical_email].add(uid)

    signal_rows = UserAccessSignal.objects.filter(
        user_id__in=active_user_ids,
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
        if dev:
            users_by_device[dev].add(uid)
            devices_by_user[uid].add(dev)
            if ip:
                devices_by_ip[ip].add(dev)
                ips_by_device[dev].add(ip)
        if loc:
            users_by_local[loc].add(uid)
            locals_by_user[uid].add(loc)
        if efp:
            users_by_exact_fp[efp].add(uid)
            exact_fps_by_user[uid].add(efp)
            if ip_prefix:
                prefixes_by_exact_fp[efp].add(ip_prefix)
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
        if ip:
            users_by_ip[ip].add(uid)
            ips_by_user[uid].add(ip)
            if ip_prefix:
                ip_to_prefix[ip] = ip_prefix
        if ip_prefix:
            users_by_prefix[ip_prefix].add(uid)

    events_by_ip: dict[str, list[_EventRow]] = defaultdict(list)
    user_ip_timestamps: dict[tuple[int, str], list[datetime]] = defaultdict(list)
    event_qs = (
        UserAccessEvent.objects.filter(user_id__in=active_user_ids, created_at__gte=cutoff)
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
            if evt.ip_address:
                devices_by_ip[evt.ip_address].add(evt.device_token_hash)
                ips_by_device[evt.device_token_hash].add(evt.ip_address)
        if evt.local_token_hash:
            users_by_local[evt.local_token_hash].add(evt.user_id)
            locals_by_user[evt.user_id].add(evt.local_token_hash)
        if evt.exact_fp_hash:
            users_by_exact_fp[evt.exact_fp_hash].add(evt.user_id)
            exact_fps_by_user[evt.user_id].add(evt.exact_fp_hash)
            if evt.ip_prefix:
                prefixes_by_exact_fp[evt.exact_fp_hash].add(evt.ip_prefix)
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
        if evt.ip_address:
            users_by_ip[evt.ip_address].add(evt.user_id)
            ips_by_user[evt.user_id].add(evt.ip_address)
            events_by_ip[evt.ip_address].append(evt)
            user_ip_timestamps[(evt.user_id, evt.ip_address)].append(evt.created_at)
            if evt.ip_prefix:
                ip_to_prefix[evt.ip_address] = evt.ip_prefix
        if evt.ip_prefix:
            users_by_prefix[evt.ip_prefix].add(evt.user_id)

    # Global anti-false-positive shields: detect shared public IPs & high-collision fingerprints
    # while preventing a single-PC studio farm (>= 8 alts on 1 PC) from poisoning its own IP/FP as "shared".
    serial_switches, concurrent_overlaps, ip_concurrent_pairs = _analyze_ip_temporal_patterns(events_by_ip)

    shared_public_ips: set[str] = set()
    for ip, uids in users_by_ip.items():
        distinct_fp_count = len(stable_fps_by_ip.get(ip, set()))
        distinct_dev_count = len(devices_by_ip.get(ip, set()))
        is_multi_hardware_public = distinct_fp_count >= shared_ip_max_devices or (
            distinct_fp_count == 0 and distinct_dev_count >= shared_ip_max_devices
        )
        is_crowded_public = len(uids) >= shared_ip_max_users and (
            distinct_fp_count >= 4 or (distinct_fp_count == 0 and distinct_dev_count >= shared_ip_max_devices)
        )
        if is_multi_hardware_public or is_crowded_public or ip_concurrent_pairs.get(ip, 0) >= 2:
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

    def _add_bucket_pairs(bucket_users: set[int]) -> None:
        if len(bucket_users) < 2:
            return
        ordered = sorted(bucket_users)
        for i in range(len(ordered)):
            u = ordered[i]
            for j in range(i + 1, len(ordered)):
                candidate_pairs.add((u, ordered[j]))

    for uids in users_by_canonical_email.values():
        _add_bucket_pairs(uids)
    for dev, uids in users_by_device.items():
        if len(uids) < 12 or not (ips_by_device.get(dev, set()) & shared_public_ips):
            _add_bucket_pairs(uids)
    for uids in users_by_local.values():
        if len(uids) < 12:
            _add_bucket_pairs(uids)
    for efp, uids in users_by_exact_fp.items():
        if efp not in common_exact_fps:
            _add_bucket_pairs(uids)
    for sfp, uids in users_by_stable_fp.items():
        if sfp not in common_stable_fps:
            _add_bucket_pairs(uids)
    for ip, uids in users_by_ip.items():
        if ip not in shared_public_ips:
            _add_bucket_pairs(uids)

    if not candidate_pairs:
        return []

    behavioral_by_pair = _load_behavioral_signals(candidate_pairs, snapshots, cutoff)

    # Evaluate pairwise evidence scores.
    evidences_by_pair: dict[tuple[int, int], PairEvidence] = {}
    for u, v in sorted(candidate_pairs):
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
        ip_comovement = _count_ip_comovement(u, v, shared_non_public_ips, user_ip_timestamps)

        # S0: Identical canonical email (e.g., Gmail dot/+ alias)
        base_score = 0
        if snap_u.canonical_email and snap_u.canonical_email == snap_v.canonical_email:
            base_score = 100
            is_l1_hard = True
            reasons.append("S0:同源归一化邮箱")

        # S1: Persistent server-signed device cookie or persistent localStorage ID
        if shared_devices or shared_locals:
            internet_cafe_suspect = any(
                len(users_by_device[dev]) >= 10 and bool(ips_by_device[dev] & shared_public_ips)
                for dev in shared_devices
            )
            if internet_cafe_suspect and not shared_locals:
                base_score = max(base_score, 50)
                reasons.append("S1:公共高共享环境设备号(已降权)")
            else:
                base_score = max(base_score, 95)
                is_l1_hard = True
                if shared_devices:
                    reasons.append("S1:同持久设备Cookie")
                if shared_locals:
                    reasons.append("S1:同本地设备标记")

        # S2: Exact browser fingerprint match (Primary Chrome/Edge Incognito detector)
        incognito_evasion = False
        if shared_exact_fps and shared_non_public_ips and not shared_devices:
            for efp in shared_exact_fps:
                # Reopening incognito windows across sessions produces >= 2 ephemeral cookies on the same exact_fp.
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

        s4_only_distinct_hardware = False
        if shared_exact_fps and (shared_non_public_ips or shared_non_public_prefixes):
            s2_score = 0
            if both_mobile:
                # Mobile browsers have much higher fingerprint homogeneity (especially iOS Safari).
                s2_score = 45 if shared_non_public_ips else 25
            else:
                s2_score = 75 if shared_non_public_ips else 60
            if serial_count >= 1 and concurrent_count == 0:
                s2_score += 20
                reasons.append(f"S2b:同IP严格串行切号({serial_count}次)")
            if incognito_evasion and shared_non_public_ips:
                s2_score += 15
                reasons.append("S2c:无痕/清Cookie规避切号特征")
            if s2_score >= 95 and not both_mobile:
                is_l1_hard = True
            if s2_score > base_score:
                base_score = s2_score
            reasons.append("S2:精确浏览器指纹+同网络命中")

        # S3: Cross-browser stable hardware fingerprint (Chrome + Edge / Firefox on same PC)
        elif shared_stable_fps and shared_non_public_ips and not both_mobile:
            s3_score = 55
            reasons.append("S3:跨浏览器硬件稳定指纹+同非公共IP")
            if serial_count >= 2 and concurrent_count == 0:
                s3_score += 25
                reasons.append(f"S3b:严格串行切号({serial_count}次)")
            elif serial_count == 1 and concurrent_count == 0:
                s3_score += 15
                reasons.append("S3b:串行切号(1次)")
            if s3_score > base_score:
                base_score = s3_score

        # S4: Residential dynamic IP co-movement (PC + Phone / Multi-phone on same home Wi-Fi)
        if ip_comovement >= 2:
            s4_score = 65 if ip_comovement >= 3 else 50
            reasons.append(f"S4:动态家宽IP漂移共现({ip_comovement}个IP)")
            if serial_count >= 2 and concurrent_count == 0:
                s4_score += 15
                reasons.append(f"S4b:家宽串行切号({serial_count}次)")
            if s4_score > base_score:
                base_score = s4_score
                s4_only_distinct_hardware = not (
                    shared_devices or shared_locals or shared_exact_fps or shared_stable_fps
                )
        elif shared_non_public_ips and base_score == 0:
            # Single non-public IP alone NEVER triggers auto-enforcement.
            base_score = 20
            reasons.append("S4_WEAK:单非公共IP重合")

        # S5: In-game behavioral & registration correlation (capped at +35)
        beh = behavioral_by_pair.get((u, v), {"market_trades": 0, "raid_battles": 0, "same_guild": 0})
        behavioral_bonus = 0
        if beh["market_trades"] >= 2:
            behavioral_bonus += 25
            reasons.append(f"S5:集市定向交易({beh['market_trades']}笔)")
        if beh["raid_battles"] >= 3:
            behavioral_bonus += 20
            reasons.append(f"S5:踢馆高频交手({beh['raid_battles']}场)")

        prestige_u = max(snap_u.prestige_silver_spent // _PRESTIGE_SILVER_THRESHOLD, snap_u.prestige)
        prestige_v = max(snap_v.prestige_silver_spent // _PRESTIGE_SILVER_THRESHOLD, snap_v.prestige)
        higher_prestige = max(prestige_u, prestige_v)
        lower_prestige = min(prestige_u, prestige_v)
        strong_asymmetry = higher_prestige >= 2000 and (lower_prestige == 0 or higher_prestige >= lower_prestige * 3)

        if beh["same_guild"] and strong_asymmetry:
            behavioral_bonus += 15
            reasons.append("S5:同帮会且1强1弱发育不对称")

        reg_gap_hours = abs((snap_u.date_joined - snap_v.date_joined).total_seconds()) / 3600.0
        stem_u = extract_email_prefix_stem(snap_u.email)
        stem_v = extract_email_prefix_stem(snap_v.email)
        matching_email_stem = bool(stem_u[0] and stem_u == stem_v)
        if matching_email_stem:
            behavioral_bonus += 20
            reasons.append("S5:序列化相似邮箱前缀")
        elif reg_gap_hours <= 24.0 and (shared_non_public_ips or shared_stable_fps or shared_exact_fps):
            behavioral_bonus += 20
            reasons.append("S5:24小时内同环境连续注册")
        elif strong_asymmetry and (shared_exact_fps or shared_stable_fps or ip_comovement >= 2):
            behavioral_bonus += 15
            reasons.append("S5:主弱发育显著不对称")

        behavioral_bonus = min(35, behavioral_bonus)
        total_score = base_score + behavioral_bonus

        # Protect families sharing dynamic home Wi-Fi across separate physical devices:
        # without hard feeding/sequential-email/rapid-reg proof, keep distinct-hardware IP co-movement at watch level.
        has_hard_feeding_or_batch = bool(
            beh["market_trades"] >= 2
            or beh["raid_battles"] >= 3
            or matching_email_stem
            or (reg_gap_hours <= 24.0 and bool(shared_non_public_ips))
        )
        if s4_only_distinct_hardware and not has_hard_feeding_or_batch and total_score >= auto_min_confidence:
            total_score = auto_min_confidence - 5
            reasons.append("S6_FAMILY_GUARD:异设备家宽无强输血实锤(仅观察不自动封)")

        # S6: Anti-false-positive shield for genuinely concurrent separate devices (dorm/family)
        if (
            concurrent_count >= 2
            and not (shared_devices or shared_locals)
            and beh["market_trades"] < 2
            and beh["raid_battles"] < 3
        ):
            total_score = max(0, total_score - 45)
            is_l1_hard = False
            reasons.append(f"S6_SHIELD:独立设备并发活跃降权(-45,重合{concurrent_count}分钟)")

        final_score = max(0, min(100, total_score))
        if final_score >= edge_min_score:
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
                    "market_trades": beh["market_trades"],
                    "raid_battles": beh["raid_battles"],
                    "same_guild": beh["same_guild"],
                    "both_mobile": both_mobile,
                },
            )

    if not evidences_by_pair:
        return []

    # Build watch-level clusters (>= edge_min_score) and extract auto-enforceable strong cores (>= auto_min_confidence).
    all_nodes = {uid for pair in evidences_by_pair for uid in pair}
    watch_components = _connected_components(all_nodes, list(evidences_by_pair.keys()))

    clusters: list[DetectedClusterCandidate] = []
    for comp in watch_components:
        if len(comp) <= max_allowed:
            continue
        comp_set = set(comp)
        comp_evidences = [ev for (u, v), ev in evidences_by_pair.items() if u in comp_set and v in comp_set]
        strong_edges = [(ev.user_a, ev.user_b) for ev in comp_evidences if ev.score >= auto_min_confidence]
        strong_nodes = {uid for pair in strong_edges for uid in pair}
        strong_components = [sc for sc in _connected_components(strong_nodes, strong_edges) if len(sc) > max_allowed]

        if strong_components:
            for sc in strong_components:
                sc_set = set(sc)
                sc_evidences = [
                    ev
                    for ev in comp_evidences
                    if ev.user_a in sc_set and ev.user_b in sc_set and ev.score >= auto_min_confidence
                ]
                has_l1 = any(ev.is_l1_hard for ev in sc_evidences)
                min_edge_score = min(ev.score for ev in sc_evidences)
                avg_edge_score = int(round(sum(ev.score for ev in sc_evidences) / len(sc_evidences)))
                confidence = min(100, max(min_edge_score, avg_edge_score))
                level = (
                    AltDetectionCluster.EvidenceLevel.L1_HARD if has_l1 else AltDetectionCluster.EvidenceLevel.L2_HIGH
                )
                clusters.append(
                    _build_cluster_candidate(
                        member_ids=sc,
                        confidence=confidence,
                        evidence_level=level,
                        auto_enforceable=True,
                        evidences=sc_evidences,
                        snapshots=snapshots,
                    )
                )
        else:
            avg_score = int(round(sum(ev.score for ev in comp_evidences) / len(comp_evidences)))
            clusters.append(
                _build_cluster_candidate(
                    member_ids=comp,
                    confidence=avg_score,
                    evidence_level=AltDetectionCluster.EvidenceLevel.L3_WATCH,
                    auto_enforceable=False,
                    evidences=comp_evidences,
                    snapshots=snapshots,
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
        evidence_summary={
            "member_count": len(ordered_ids),
            "evidence_level": evidence_level,
            "confidence_score": confidence,
            "members": members_detail,
            "edges": edges_detail,
        },
    )
