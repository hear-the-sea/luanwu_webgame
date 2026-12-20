"""集市定向交易风险分析（单一事实源：精准区分老玩家友好赠予 mentor_gift 与小号喂养/对倒/环路 alt_feeding）。"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from gameplay.models import Manor
from gameplay.services.manor.prestige import PRESTIGE_SILVER_THRESHOLD
from trade.models import MarketTransaction
from trade.services.market_pricing import get_item_base_reference_price

logger = logging.getLogger(__name__)

CLASSIFICATION_NEUTRAL = "neutral"
CLASSIFICATION_MENTOR_GIFT = "mentor_gift"
CLASSIFICATION_ALT_FEEDING = "alt_feeding"
CLASSIFICATION_MUTUAL_SUSPICIOUS = "mutual_suspicious"
_USER_ID_CHUNK_SIZE = 500
_MAX_RISK_TX_ROWS = 50_000
_LOW_RATIO_FAN_IN_SURPLUS_CAP = 500_000


@dataclass(frozen=True)
class PairMarketRiskSummary:
    """一对归一化用户 (min(u, v), max(u, v)) 在统计窗口内的集市风险画像。"""

    total_trades: int = 0
    high_deviation_trades: int = 0
    net_surplus_to_first: int = 0
    suspicious_feeding_trades: int = 0
    mentor_gift_trades: int = 0
    has_round_trip_or_cycle: bool = False
    fan_in_sender_count: int = 0
    classification: str = CLASSIFICATION_NEUTRAL
    truncated: bool = False


@dataclass(frozen=True)
class _NormalizedUserProfile:
    prestige: int = 0
    account_age_days: float = 0.0


@dataclass(frozen=True)
class _DirectedEdgeEvent:
    giver_uid: int
    receiver_uid: int
    surplus: int
    ratio: float


def _normalize_pair(user_a: int, user_b: int) -> tuple[int, int]:
    a = int(user_a)
    b = int(user_b)
    return (a, b) if a <= b else (b, a)


def _extract_profile_value(raw: Any, key: str, default: Any = None) -> Any:
    if isinstance(raw, Mapping):
        return raw.get(key, default)
    return getattr(raw, key, default)


def _compute_account_age_days(date_joined: Any, *, now: datetime) -> float:
    if not isinstance(date_joined, datetime):
        return 0.0
    joined_dt = date_joined
    current_dt = now
    if timezone.is_naive(joined_dt) and timezone.is_aware(current_dt):
        joined_dt = timezone.make_aware(joined_dt, timezone.get_current_timezone())
    elif timezone.is_aware(joined_dt) and timezone.is_naive(current_dt):
        current_dt = timezone.make_aware(current_dt, timezone.get_current_timezone())
    return max(0.0, (current_dt - joined_dt).total_seconds() / 86400.0)


def _load_user_profiles(
    user_ids: set[int],
    user_profiles: Mapping[int, Any] | None,
    *,
    now: datetime,
) -> dict[int, _NormalizedUserProfile]:
    resolved: dict[int, _NormalizedUserProfile] = {}
    missing_ids: set[int] = set()
    provided = user_profiles or {}

    for uid in user_ids:
        raw = provided.get(uid)
        if raw is None:
            missing_ids.add(uid)
            continue
        raw_prestige = _extract_profile_value(raw, "prestige", 0)
        if isinstance(raw_prestige, bool):
            prestige = 0
        else:
            try:
                prestige = max(0, int(raw_prestige or 0))
            except (TypeError, ValueError):
                prestige = 0
        raw_age = _extract_profile_value(raw, "account_age_days", None)
        if raw_age is not None:
            if isinstance(raw_age, bool):
                age_days = 0.0
            else:
                try:
                    parsed_age = float(raw_age)
                    age_days = max(0.0, parsed_age) if math.isfinite(parsed_age) else 0.0
                except (TypeError, ValueError):
                    age_days = 0.0
        else:
            date_joined = _extract_profile_value(raw, "date_joined", None)
            if date_joined is None:
                user_obj = _extract_profile_value(raw, "user", None)
                date_joined = getattr(user_obj, "date_joined", None) if user_obj is not None else None
            age_days = _compute_account_age_days(date_joined, now=now)
        resolved[uid] = _NormalizedUserProfile(prestige=prestige, account_age_days=age_days)

    if missing_ids:
        missing_list = sorted(missing_ids)
        for start in range(0, len(missing_list), _USER_ID_CHUNK_SIZE):
            chunk = missing_list[start : start + _USER_ID_CHUNK_SIZE]
            rows = Manor.objects.filter(user_id__in=chunk).values_list(
                "user_id",
                "prestige",
                "prestige_silver_spent",
                "user__date_joined",
            )
            for uid, prestige, prestige_silver_spent, date_joined in rows:
                effective_prestige = max(
                    0,
                    int(prestige or 0),
                    max(0, int(prestige_silver_spent or 0)) // PRESTIGE_SILVER_THRESHOLD,
                )
                resolved[int(uid)] = _NormalizedUserProfile(
                    prestige=effective_prestige,
                    account_age_days=_compute_account_age_days(date_joined, now=now),
                )
        for uid in missing_ids:
            resolved.setdefault(uid, _NormalizedUserProfile())
    return resolved


def _is_mentor_senior(profile: _NormalizedUserProfile, rules: dict[str, Any]) -> bool:
    return profile.account_age_days >= float(rules["mentor_min_account_age_days"]) and profile.prestige >= int(
        rules["mentor_min_prestige"]
    )


def _is_mentor_pair_direction(
    giver: _NormalizedUserProfile,
    receiver: _NormalizedUserProfile,
    rules: dict[str, Any],
) -> bool:
    if not _is_mentor_senior(giver, rules):
        return False
    mentee_max_age = float(rules["mentee_max_account_age_days"])
    mentee_max_ratio = float(rules["mentee_max_prestige_ratio"])
    return receiver.account_age_days <= mentee_max_age or receiver.prestige <= giver.prestige * mentee_max_ratio


def _is_reverse_junior_to_senior(
    giver: _NormalizedUserProfile,
    receiver: _NormalizedUserProfile,
    rules: dict[str, Any],
) -> bool:
    return _is_mentor_pair_direction(receiver, giver, rules)


def _has_cycle_involving_pair(u: int, v: int, graph: Mapping[int, set[int]]) -> bool:
    """检查 u 与 v 是否构成 2-hop 往返 (u<->v) 或 3-hop 环路 (u->w->v->u 或 u->v->w->u)。"""
    u_out = graph.get(u, set())
    v_out = graph.get(v, set())
    if v in u_out and u in v_out:
        return True
    # u -> v -> w -> u
    if v in u_out:
        for w in v_out:
            if w != u and w != v and u in graph.get(w, ()):
                return True
    # v -> u -> w -> v
    if u in v_out:
        for w in u_out:
            if w != u and w != v and v in graph.get(w, ()):
                return True
    return False


def _fetch_market_risk_tx_rows(
    all_user_ids: set[int],
    since: datetime,
    current_time: datetime,
) -> tuple[list[tuple[int, int | None, int | None, int, int, int, str, int, str, str, str, Any]], set[int]]:
    """分拆买卖双侧并按用户块公平分配预算，避免高活跃卖家或低主键块饿死买家侧及后续用户。"""
    base_qs = MarketTransaction.objects.filter(
        transaction_at__gte=since,
        transaction_at__lte=current_time,
        quantity__gt=0,
    )
    fields = (
        "id",
        "listing__seller__user_id",
        "buyer__user_id",
        "quantity",
        "total_price",
        "listing__item_template_id",
        "listing__item_template__key",
        "listing__item_template__price",
        "listing__item_template__rarity",
        "listing__item_template__effect_type",
        "listing__item_template__subcategory",
        "listing__item_template__effect_payload",
    )
    ordered_user_ids = sorted(all_user_ids)
    chunks = [
        ordered_user_ids[start : start + _USER_ID_CHUNK_SIZE]
        for start in range(0, len(ordered_user_ids), _USER_ID_CHUNK_SIZE)
    ]
    per_side_budget = max(1, _MAX_RISK_TX_ROWS // max(1, len(chunks) * 2))
    seen_tx_ids: set[int] = set()
    rows: list[tuple[int, int | None, int | None, int, int, int, str, int, str, str, str, Any]] = []
    truncated_user_ids: set[int] = set()

    for chunk in chunks:
        for side_filter in ({"listing__seller__user_id__in": chunk}, {"buyer__user_id__in": chunk}):
            side_rows = list(
                base_qs.filter(**side_filter)
                .order_by("-transaction_at", "-id")
                .values_list(*fields)[: per_side_budget + 1]
            )
            if len(side_rows) > per_side_budget:
                side_rows = side_rows[:per_side_budget]
                truncated_user_ids.update(chunk)
            for row in side_rows:
                tx_id = int(row[0])
                if tx_id in seen_tx_ids:
                    continue
                seen_tx_ids.add(tx_id)
                rows.append(row)

    if truncated_user_ids:
        logger.warning(
            "analyze_pair_market_risk hit per-side cap=%d (global_cap=%d) for %d/%d users in window [%s, %s]",
            per_side_budget,
            _MAX_RISK_TX_ROWS,
            len(truncated_user_ids),
            len(all_user_ids),
            since,
            current_time,
        )
    return rows, truncated_user_ids


def analyze_pair_market_risk(
    candidate_pairs: Iterable[tuple[int, int]],
    since: datetime,
    user_profiles: Mapping[int, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[tuple[int, int], PairMarketRiskSummary]:
    """批量分析候选用户对在 ``[since, now]`` 内的集市交易风险并区分友好赠予与小号输血。

    返回字典键恒为归一化 ``(min(u, v), max(u, v))``；``net_surplus_to_first > 0`` 表示净价值流向 ``first``。
    """
    from trade.services.market_service import get_anti_directed_trade_rules, get_pricing_rules

    normalized_pairs: set[tuple[int, int]] = set()
    all_user_ids: set[int] = set()
    for raw_a, raw_b in candidate_pairs:
        if raw_a is None or raw_b is None:
            continue
        a, b = int(raw_a), int(raw_b)
        if a == b:
            continue
        pair = _normalize_pair(a, b)
        normalized_pairs.add(pair)
        all_user_ids.add(pair[0])
        all_user_ids.add(pair[1])

    if not normalized_pairs:
        return {}

    current_time = now or timezone.now()
    pricing_rules = get_pricing_rules()
    anti_rules = get_anti_directed_trade_rules()
    high_ratio = float(anti_rules["high_deviation_ratio"])
    low_ratio = float(anti_rules["low_deviation_ratio"])
    extreme_low_ratio = min(low_ratio, float(anti_rules.get("extreme_low_ratio", 0.7)))
    mentor_max_trades = int(anti_rules["mentor_max_trades_window"])
    mentor_max_surplus = int(anti_rules["mentor_max_net_surplus_silver"])
    mentor_max_distinct_senders = int(anti_rules.get("mentor_max_distinct_senders", 2))
    alt_min_trades = int(anti_rules["alt_feeding_min_trades"])
    fan_in_threshold = int(anti_rules["alt_feeding_fan_in_senders"])
    low_ratio_surplus_threshold = (
        max(1, min(mentor_max_surplus, _LOW_RATIO_FAN_IN_SURPLUS_CAP))
        if mentor_max_surplus > 0
        else _LOW_RATIO_FAN_IN_SURPLUS_CAP
    )
    min_fan_in_edge_surplus = max(1, low_ratio_surplus_threshold // 2)

    tx_rows, truncated_user_ids = _fetch_market_risk_tx_rows(all_user_ids, since, current_time)
    if not tx_rows:
        return {
            pair: PairMarketRiskSummary(truncated=(pair[0] in truncated_user_ids or pair[1] in truncated_user_ids))
            for pair in normalized_pairs
        }

    # 收集涉及的一跳邻居用户画像；2-hop 与 3-hop 环路所需的全部边均已包含在 tx_rows 中。
    involved_user_ids: set[int] = set(all_user_ids)
    for row in tx_rows:
        seller_uid = row[1]
        buyer_uid = row[2]
        if seller_uid is not None:
            involved_user_ids.add(int(seller_uid))
        if buyer_uid is not None:
            involved_user_ids.add(int(buyer_uid))

    profiles = _load_user_profiles(involved_user_ids, user_profiles, now=current_time)
    UserModel = get_user_model()
    exempt_fan_in_uids = set(
        UserModel.objects.filter(id__in=involved_user_ids)
        .filter(Q(is_staff=True) | Q(anti_alt_exempt=True))
        .values_list("id", flat=True)
    )
    base_ref_cache: dict[int, int] = {}

    pair_total_trades: dict[tuple[int, int], int] = defaultdict(int)
    pair_events: dict[tuple[int, int], list[_DirectedEdgeEvent]] = defaultdict(list)
    directed_graph: dict[int, set[int]] = defaultdict(set)
    all_directed_events_by_pair: dict[tuple[int, int], list[_DirectedEdgeEvent]] = defaultdict(list)

    for row in tx_rows:
        (
            _tx_id,
            seller_uid_raw,
            buyer_uid_raw,
            raw_qty,
            raw_total_price,
            raw_tpl_id,
            tpl_key,
            tpl_price,
            tpl_rarity,
            tpl_effect_type,
            tpl_subcategory,
            tpl_effect_payload,
        ) = row
        if seller_uid_raw is None or buyer_uid_raw is None:
            continue
        seller_uid = int(seller_uid_raw)
        buyer_uid = int(buyer_uid_raw)
        if seller_uid == buyer_uid:
            continue

        pair = _normalize_pair(seller_uid, buyer_uid)
        if pair in normalized_pairs:
            pair_total_trades[pair] += 1

        tpl_id = int(raw_tpl_id)
        base_ref = base_ref_cache.get(tpl_id)
        if base_ref is None:
            tpl_proxy = SimpleNamespace(
                pk=tpl_id,
                key=tpl_key,
                price=tpl_price,
                rarity=tpl_rarity,
                effect_type=tpl_effect_type,
                subcategory=tpl_subcategory,
                effect_payload=tpl_effect_payload,
            )
            base_ref = max(0, int(get_item_base_reference_price(tpl_proxy, pricing_rules=pricing_rules) or 0))
            base_ref_cache[tpl_id] = base_ref

        qty = int(raw_qty or 0)
        total_price = int(raw_total_price or 0)
        if qty <= 0 or total_price <= 0 or base_ref <= 0:
            continue

        unit_price = total_price / qty
        ratio = unit_price / base_ref
        if ratio >= high_ratio:
            giver_uid, receiver_uid = buyer_uid, seller_uid
            surplus = max(0, int(round((unit_price - base_ref) * qty)))
        elif ratio <= low_ratio:
            giver_uid, receiver_uid = seller_uid, buyer_uid
            surplus = max(0, int(round((base_ref - unit_price) * qty)))
        else:
            continue

        if giver_uid not in exempt_fan_in_uids and receiver_uid not in exempt_fan_in_uids:
            directed_graph[giver_uid].add(receiver_uid)
        event = _DirectedEdgeEvent(
            giver_uid=giver_uid,
            receiver_uid=receiver_uid,
            surplus=surplus,
            ratio=ratio,
        )
        if giver_uid not in exempt_fan_in_uids and receiver_uid not in exempt_fan_in_uids:
            all_directed_events_by_pair[pair].append(event)
        if pair in normalized_pairs:
            pair_events[pair].append(event)

    suspicious_fan_in_senders_by_receiver: dict[int, set[int]] = defaultdict(set)
    suspicious_surplus_by_receiver: dict[int, int] = defaultdict(int)
    mentor_senders_by_receiver: dict[int, set[int]] = defaultdict(set)
    low_ratio_senders_by_receiver: dict[int, set[int]] = defaultdict(set)
    low_ratio_surplus_by_receiver: dict[int, int] = defaultdict(int)
    low_ratio_surplus_by_receiver_sender: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    for pair_dir_events in all_directed_events_by_pair.values():
        pair_high_dev_count = len(pair_dir_events)
        dir_counts: dict[tuple[int, int], int] = defaultdict(int)
        dir_surplus: dict[tuple[int, int], int] = defaultdict(int)
        for event in pair_dir_events:
            dir_counts[(event.giver_uid, event.receiver_uid)] += 1
            dir_surplus[(event.giver_uid, event.receiver_uid)] += event.surplus

        for event in pair_dir_events:
            giver_profile = profiles.get(event.giver_uid, _NormalizedUserProfile())
            receiver_profile = profiles.get(event.receiver_uid, _NormalizedUserProfile())
            if _is_mentor_pair_direction(giver_profile, receiver_profile, anti_rules):
                mentor_senders_by_receiver[event.receiver_uid].add(event.giver_uid)
                within_mentor_caps = (
                    dir_counts[(event.giver_uid, event.receiver_uid)] <= mentor_max_trades
                    and dir_surplus[(event.giver_uid, event.receiver_uid)] <= mentor_max_surplus
                )
                if within_mentor_caps:
                    continue
                suspicious_fan_in_senders_by_receiver[event.receiver_uid].add(event.giver_uid)
                suspicious_surplus_by_receiver[event.receiver_uid] += event.surplus
                continue
            if pair_high_dev_count >= alt_min_trades or event.ratio >= high_ratio or event.ratio <= extreme_low_ratio:
                suspicious_fan_in_senders_by_receiver[event.receiver_uid].add(event.giver_uid)
                suspicious_surplus_by_receiver[event.receiver_uid] += event.surplus
            else:
                low_ratio_senders_by_receiver[event.receiver_uid].add(event.giver_uid)
                low_ratio_surplus_by_receiver[event.receiver_uid] += event.surplus
                low_ratio_surplus_by_receiver_sender[event.receiver_uid][event.giver_uid] += event.surplus

    # 借用高风险边溢价汇总判定时，要求低折价单腿自身非微小捡漏（>= 阈值 1/5），避免无关小额折价卖家被连坐。
    min_low_ratio_leg_surplus = max(1, low_ratio_surplus_threshold // 5)
    for receiver_uid, low_ratio_senders in low_ratio_senders_by_receiver.items():
        low_surplus = low_ratio_surplus_by_receiver[receiver_uid]
        susp_surplus = suspicious_surplus_by_receiver[receiver_uid]
        if low_surplus >= low_ratio_surplus_threshold:
            qualifying_low_senders = low_ratio_senders
        elif low_surplus + susp_surplus >= low_ratio_surplus_threshold:
            per_sender = low_ratio_surplus_by_receiver_sender[receiver_uid]
            qualifying_low_senders = {uid for uid in low_ratio_senders if per_sender[uid] >= min_low_ratio_leg_surplus}
        else:
            continue
        if not qualifying_low_senders:
            continue
        combined_senders = suspicious_fan_in_senders_by_receiver[receiver_uid] | qualifying_low_senders
        if len(combined_senders) >= fan_in_threshold:
            suspicious_fan_in_senders_by_receiver[receiver_uid].update(qualifying_low_senders)

    if mentor_max_distinct_senders > 0:
        for receiver_uid, mentor_senders in mentor_senders_by_receiver.items():
            if len(mentor_senders) > mentor_max_distinct_senders:
                suspicious_fan_in_senders_by_receiver[receiver_uid].update(mentor_senders)

    results: dict[tuple[int, int], PairMarketRiskSummary] = {}
    for pair in normalized_pairs:
        u, v = pair
        total_trades = pair_total_trades.get(pair, 0)
        events = pair_events.get(pair, [])
        pair_truncated = u in truncated_user_ids or v in truncated_user_ids
        if not events:
            results[pair] = PairMarketRiskSummary(total_trades=total_trades, truncated=pair_truncated)
            continue

        if u in exempt_fan_in_uids or v in exempt_fan_in_uids:
            results[pair] = PairMarketRiskSummary(total_trades=total_trades, truncated=pair_truncated)
            continue

        surplus_to_u = sum(e.surplus for e in events if e.receiver_uid == u)
        surplus_to_v = sum(e.surplus for e in events if e.receiver_uid == v)
        count_to_u = sum(1 for e in events if e.receiver_uid == u)
        count_to_v = sum(1 for e in events if e.receiver_uid == v)
        net_surplus_to_first = surplus_to_u - surplus_to_v
        has_cycle = _has_cycle_involving_pair(u, v, directed_graph)
        bidirectional = count_to_u > 0 and count_to_v > 0

        fan_in_candidates = [0]
        if count_to_u > 0:
            fan_in_candidates.append(len(suspicious_fan_in_senders_by_receiver.get(u, ())))
        if count_to_v > 0:
            fan_in_candidates.append(len(suspicious_fan_in_senders_by_receiver.get(v, ())))
        fan_in_sender_count = max(fan_in_candidates)

        high_dev_count = len(events)
        if has_cycle or bidirectional:
            classification = CLASSIFICATION_MUTUAL_SUSPICIOUS if bidirectional else CLASSIFICATION_ALT_FEEDING
            suspicious_count = high_dev_count
            mentor_count = 0
        else:
            giver_uid, receiver_uid = (v, u) if count_to_u > 0 else (u, v)
            total_surplus = surplus_to_u if count_to_u > 0 else surplus_to_v
            giver_profile = profiles.get(giver_uid, _NormalizedUserProfile())
            receiver_profile = profiles.get(receiver_uid, _NormalizedUserProfile())
            giver_fan_in_count = len(suspicious_fan_in_senders_by_receiver.get(giver_uid, ()))
            receiver_mentor_count = len(mentor_senders_by_receiver.get(receiver_uid, ()))

            # 独立老带新单向帮扶（M->N）绝不因萌新 N 从无关第三方低价购货而被翻转为 alt_feeding；
            # 仅当存在回流/环路（已在上方拦截）、赠予方 M 本身被多账号集中输血、
            # 或受赠方 N 同时接受超过上限的多名资深账号大额赠予时才取消 mentor 豁免。
            is_mentor = (
                _is_mentor_pair_direction(giver_profile, receiver_profile, anti_rules)
                and high_dev_count <= mentor_max_trades
                and total_surplus <= mentor_max_surplus
                and giver_fan_in_count < fan_in_threshold
                and (mentor_max_distinct_senders <= 0 or receiver_mentor_count <= mentor_max_distinct_senders)
            )
            has_severe_edge = any(e.ratio >= high_ratio or e.ratio <= extreme_low_ratio for e in events)
            fan_in_hit = fan_in_sender_count >= fan_in_threshold and (
                high_dev_count >= alt_min_trades or total_surplus >= min_fan_in_edge_surplus
            )
            if is_mentor:
                classification = CLASSIFICATION_MENTOR_GIFT
                suspicious_count = 0
                mentor_count = high_dev_count
            elif (
                fan_in_hit
                or high_dev_count >= alt_min_trades
                or (_is_reverse_junior_to_senior(giver_profile, receiver_profile, anti_rules) and has_severe_edge)
            ):
                classification = CLASSIFICATION_ALT_FEEDING
                suspicious_count = high_dev_count
                mentor_count = 0
            else:
                classification = CLASSIFICATION_NEUTRAL
                suspicious_count = 0
                mentor_count = 0

        results[pair] = PairMarketRiskSummary(
            total_trades=total_trades,
            high_deviation_trades=high_dev_count,
            net_surplus_to_first=net_surplus_to_first,
            suspicious_feeding_trades=suspicious_count,
            mentor_gift_trades=mentor_count,
            has_round_trip_or_cycle=has_cycle,
            fan_in_sender_count=fan_in_sender_count,
            classification=classification,
            truncated=pair_truncated,
        )
    return results
