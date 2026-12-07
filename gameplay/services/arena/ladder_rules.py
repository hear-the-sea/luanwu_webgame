from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings

from core.utils.yaml_loader import load_yaml_data

logger = logging.getLogger(__name__)

ARENA_LADDER_RULES_PATH = Path(settings.BASE_DIR) / "data" / "arena_ladder.yaml"


def _int(value: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def _float(value: Any, default: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _normalize_items_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    normalized: dict[str, int] = {}
    for key, qty in raw.items():
        item_key = str(key or "").strip()
        amount = _int(qty, 0, minimum=0)
        if item_key and amount > 0:
            normalized[item_key] = amount
    return normalized


def _normalize_reward_bundle(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {
        "arena_coins": _int(data.get("arena_coins"), 0, minimum=0),
        "silver": _int(data.get("silver"), 0, minimum=0),
        "items": _normalize_items_map(data.get("items")),
    }


@lru_cache(maxsize=1)
def load_arena_ladder_rules() -> dict[str, Any]:
    raw = load_yaml_data(ARENA_LADDER_RULES_PATH, default={}, logger=logger, context="arena_ladder.yaml")
    data: dict[str, Any] = raw if isinstance(raw, dict) else {}

    season_raw: dict[str, Any] = data["season"] if isinstance(data.get("season"), dict) else {}
    entry_raw: dict[str, Any] = data["entry"] if isinstance(data.get("entry"), dict) else {}
    combat_raw: dict[str, Any] = data["combat"] if isinstance(data.get("combat"), dict) else {}
    scoring_raw: dict[str, Any] = data["scoring"] if isinstance(data.get("scoring"), dict) else {}
    tiers_raw: list[Any] = data["tiers"] if isinstance(data.get("tiers"), list) else []
    daily_raw: dict[str, Any] = data["daily_rewards"] if isinstance(data.get("daily_rewards"), dict) else {}
    season_rewards_raw: dict[str, Any] = data["season_rewards"] if isinstance(data.get("season_rewards"), dict) else {}
    vp_raw: dict[str, Any] = data["virtual_players"] if isinstance(data.get("virtual_players"), dict) else {}

    extra_costs_raw = entry_raw.get("extra_purchase_costs")
    extra_costs = [_int(c, 20, minimum=1) for c in extra_costs_raw] if isinstance(extra_costs_raw, list) else [20, 30]

    max_guests_total = _int(entry_raw.get("max_guests_total"), 20, minimum=1)
    max_guests_per_team = min(max_guests_total, _int(entry_raw.get("max_guests_per_team"), 14, minimum=1))

    tiers: list[dict[str, Any]] = []
    tiers_by_key: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(tiers_raw):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not key or not name:
            continue
        max_rank_raw = entry.get("max_rank")
        tier_max_guests = min(max_guests_total, _int(entry.get("max_guests"), max_guests_total, minimum=1))
        tier_max_per_team = min(tier_max_guests, _int(entry.get("max_per_team"), max_guests_per_team, minimum=1))
        tier = {
            "order": idx,
            "key": key,
            "name": name,
            "min_score": _int(entry.get("min_score"), 0, minimum=0),
            "max_rank": _int(max_rank_raw, 50, minimum=1) if max_rank_raw is not None else None,
            "max_guests": tier_max_guests,
            "max_per_team": tier_max_per_team,
            "hide_lineup": bool(entry.get("hide_lineup", False)),
            "loss_protected": bool(entry.get("loss_protected", False)),
            "badge_tone": str(entry.get("badge_tone") or "bronze").strip(),
        }
        tiers.append(tier)
        tiers_by_key[key] = tier

    daily_tiers_raw: dict[str, Any] = daily_raw["tiers"] if isinstance(daily_raw.get("tiers"), dict) else {}
    daily_tiers = {str(k).strip(): _normalize_reward_bundle(v) for k, v in daily_tiers_raw.items() if str(k).strip()}

    season_tier_raw: dict[str, Any] = (
        season_rewards_raw["tier_rewards"] if isinstance(season_rewards_raw.get("tier_rewards"), dict) else {}
    )
    season_tier_rewards = {
        str(k).strip(): _normalize_reward_bundle(v) for k, v in season_tier_raw.items() if str(k).strip()
    }

    season_rank_raw: list[Any] = (
        season_rewards_raw["rank_rewards"] if isinstance(season_rewards_raw.get("rank_rewards"), list) else []
    )
    season_rank_rewards: list[dict[str, Any]] = []
    for entry in season_rank_raw:
        if not isinstance(entry, dict):
            continue
        bundle = _normalize_reward_bundle(entry)
        season_rank_rewards.append(
            {
                "min_rank": _int(entry.get("min_rank"), 1, minimum=1),
                "max_rank": _int(entry.get("max_rank"), 1, minimum=1),
                **bundle,
            }
        )

    return {
        "season": {
            "anchor_date": str(season_raw.get("anchor_date") or "2026-12-06").strip(),
            "duration_days": _int(season_raw.get("duration_days"), 45, minimum=1),
            "initial_score": _int(season_raw.get("initial_score"), 0, minimum=0),
            "min_score": _int(season_raw.get("min_score"), 0, minimum=0),
            "soft_reset_base": _int(season_raw.get("soft_reset_base"), 0, minimum=0),
            "soft_reset_keep_ratio": _float(season_raw.get("soft_reset_keep_ratio"), 0.5, minimum=0.0, maximum=1.0),
        },
        "entry": {
            "min_prestige": _int(entry_raw.get("min_prestige"), 500, minimum=0),
            "default_title_below_prestige": str(entry_raw.get("default_title_below_prestige") or "平民").strip(),
            "max_guests_total": max_guests_total,
            "max_guests_per_team": max_guests_per_team,
            "daily_free_challenges": _int(entry_raw.get("daily_free_challenges"), 6, minimum=1),
            "action_point_cost": _int(entry_raw.get("action_point_cost"), 20, minimum=0),
            "extra_purchase_costs": extra_costs,
            "daily_same_opponent_limit": _int(entry_raw.get("daily_same_opponent_limit"), 2, minimum=1),
            "daily_free_refreshes": _int(entry_raw.get("daily_free_refreshes"), 5, minimum=0),
            "refresh_silver_cost": _int(entry_raw.get("refresh_silver_cost"), 5000, minimum=0),
            "candidate_count": _int(entry_raw.get("candidate_count"), 4, minimum=1),
            "revenge_window_hours": _int(entry_raw.get("revenge_window_hours"), 48, minimum=1),
            "revenge_bonus_percent": _int(entry_raw.get("revenge_bonus_percent"), 25, minimum=0),
        },
        "combat": {
            "battle_type": str(combat_raw.get("battle_type") or "arena_ladder").strip(),
            "max_rounds": _int(combat_raw.get("max_rounds"), 48, minimum=8),
            "fatigue_attack_penalty_percent": _int(combat_raw.get("fatigue_attack_penalty_percent"), 12, minimum=0),
            "fatigue_defense_penalty_percent": _int(combat_raw.get("fatigue_defense_penalty_percent"), 12, minimum=0),
            "fatigue_agility_penalty_percent": _int(combat_raw.get("fatigue_agility_penalty_percent"), 10, minimum=0),
        },
        "scoring": {
            "win_base": _int(scoring_raw.get("win_base"), 20, minimum=1),
            "win_diff_divisor": _int(scoring_raw.get("win_diff_divisor"), 25, minimum=1),
            "win_min": _int(scoring_raw.get("win_min"), 8, minimum=1),
            "win_max": _int(scoring_raw.get("win_max"), 48, minimum=1),
            "rank_gap_bonus_step": _int(scoring_raw.get("rank_gap_bonus_step"), 15, minimum=1),
            "rank_gap_bonus_max": _int(scoring_raw.get("rank_gap_bonus_max"), 10, minimum=0),
            "streak_3_bonus": _int(scoring_raw.get("streak_3_bonus"), 3, minimum=0),
            "streak_5_bonus": _int(scoring_raw.get("streak_5_bonus"), 5, minimum=0),
            "loss_base": _int(scoring_raw.get("loss_base"), 12, minimum=0),
            "loss_min": _int(scoring_raw.get("loss_min"), 6, minimum=0),
            "loss_max": _int(scoring_raw.get("loss_max"), 20, minimum=0),
            "defender_loss_ratio": _float(scoring_raw.get("defender_loss_ratio"), 0.45, minimum=0.0, maximum=1.0),
            "defender_loss_min": _int(scoring_raw.get("defender_loss_min"), 4, minimum=0),
            "defender_loss_max": _int(scoring_raw.get("defender_loss_max"), 15, minimum=0),
            "defender_daily_loss_cap": _int(scoring_raw.get("defender_daily_loss_cap"), 40, minimum=0),
            "defender_win_score": _int(scoring_raw.get("defender_win_score"), 5, minimum=0),
            "defender_daily_win_score_cap": _int(scoring_raw.get("defender_daily_win_score_cap"), 15, minimum=0),
            "defender_win_coins": _int(scoring_raw.get("defender_win_coins"), 0, minimum=0),
            "defender_daily_win_coins_cap": _int(scoring_raw.get("defender_daily_win_coins_cap"), 0, minimum=0),
            "defender_win_max_score_gap": _int(scoring_raw.get("defender_win_max_score_gap"), 400, minimum=0),
            "defender_win_same_attacker_daily_limit": _int(
                scoring_raw.get("defender_win_same_attacker_daily_limit"), 1, minimum=0
            ),
            "defender_defeat_cooldown_seconds": _int(
                scoring_raw.get("defender_defeat_cooldown_seconds"), 900, minimum=0
            ),
            "promotion_shield_matches": _int(scoring_raw.get("promotion_shield_matches"), 2, minimum=0),
        },
        "tiers": tiers,
        "tiers_by_key": tiers_by_key,
        "daily_rewards": {
            "min_daily_wins": _int(daily_raw.get("min_daily_wins"), 3, minimum=1),
            "tiers": daily_tiers,
        },
        "season_rewards": {
            "tier_rewards": season_tier_rewards,
            "rank_rewards": season_rank_rewards,
        },
        "virtual_players": {
            "enabled": bool(vp_raw.get("enabled", True)),
            "reused_ordinary_target": _int(vp_raw.get("reused_ordinary_target"), 300, minimum=0),
            "dedicated_newbie_target": _int(vp_raw.get("dedicated_newbie_target"), 40, minimum=0),
            "dedicated_high_tier_target": _int(vp_raw.get("dedicated_high_tier_target"), 160, minimum=0),
            "sync_batch_size": _int(vp_raw.get("sync_batch_size"), 40, minimum=1),
            "simulation_pairs_per_run": _int(vp_raw.get("simulation_pairs_per_run"), 250, minimum=0),
            "daily_attack_limit": _int(vp_raw.get("daily_attack_limit"), 6, minimum=1),
            "daily_defense_limit": _int(vp_raw.get("daily_defense_limit"), 6, minimum=1),
            "max_attacks_per_run": _int(vp_raw.get("max_attacks_per_run"), 1, minimum=1),
            "max_defenses_per_run": _int(vp_raw.get("max_defenses_per_run"), 1, minimum=1),
            "real_sample_days": _int(vp_raw.get("real_sample_days"), 14, minimum=1),
            "daily_catchup_ratio": _float(vp_raw.get("daily_catchup_ratio"), 0.30, minimum=0.05, maximum=1.0),
            "wending_virtual_cap": _int(vp_raw.get("wending_virtual_cap"), 30, minimum=0),
        },
    }


def clear_arena_ladder_rules_cache() -> None:
    load_arena_ladder_rules.cache_clear()


def resolve_tier_for_score(
    score: int,
    *,
    rank: int | None = None,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据当前积分与全服排名解析所属段位（支持最高段位积分+名次双门槛）。"""
    resolved = rules or load_arena_ladder_rules()
    tiers: list[dict[str, Any]] = resolved["tiers"]
    selected = tiers[0]
    for tier in tiers:
        if score < int(tier["min_score"]):
            continue
        max_rank = tier.get("max_rank")
        if max_rank is not None:
            if rank is None or rank > int(max_rank):
                continue
        selected = tier
    return selected


def tier_order(tier_key: str, *, rules: dict[str, Any] | None = None) -> int:
    resolved = rules or load_arena_ladder_rules()
    tier = resolved["tiers_by_key"].get(tier_key)
    return int(tier["order"]) if tier else 0


def get_tier_by_key(tier_key: str, *, rules: dict[str, Any] | None = None) -> dict[str, Any]:
    resolved = rules or load_arena_ladder_rules()
    tiers_by_key = resolved["tiers_by_key"]
    if tier_key in tiers_by_key:
        return tiers_by_key[tier_key]
    return resolved["tiers"][0]


def get_unified_lineup_caps(rules: dict[str, Any] | None = None) -> tuple[int, int]:
    """获取全段位统一的 (双队总人数上限, 单队人数上限)。"""
    resolved = rules or load_arena_ladder_rules()
    entry_cfg = resolved["entry"]
    max_total = max(1, int(entry_cfg["max_guests_total"]))
    max_per_team = max(1, min(max_total, int(entry_cfg["max_guests_per_team"])))
    return max_total, max_per_team


def resolve_match_caps(
    attacker_tier_key: str,
    defender_tier_key: str,
    *,
    rules: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """解析对局生效的 (总出战上限, 单队上限)；全段位统一编制时直接保持一致不截断。"""
    resolved = rules or load_arena_ladder_rules()
    atk_tier = get_tier_by_key(attacker_tier_key, rules=resolved)
    def_tier = get_tier_by_key(defender_tier_key, rules=resolved)
    lower = atk_tier if int(atk_tier["order"]) <= int(def_tier["order"]) else def_tier
    return int(lower["max_guests"]), int(lower["max_per_team"])


def compute_soft_reset_score(old_score: int, *, rules: dict[str, Any] | None = None) -> int:
    resolved = rules or load_arena_ladder_rules()
    season_cfg = resolved["season"]
    base = int(season_cfg["soft_reset_base"])
    ratio = float(season_cfg["soft_reset_keep_ratio"])
    min_score = int(season_cfg["min_score"])
    return max(min_score, int(round(base + (int(old_score) - base) * ratio)))
