"""单人演武秘境规则加载、主题词缀合并与配置校验。"""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from django.conf import settings

from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data

logger = logging.getLogger(__name__)
ARENA_TRIAL_RULES_PATH = settings.BASE_DIR / "data" / "arena_trial.yaml"

ALLOWED_BONUS_SCOPES = ("all", "civil", "military")
DEFAULT_ARENA_TRIAL_RANKING_MIN_FLOOR = 30
DEFAULT_ARENA_TRIAL_RANKING_ROUNDS_MIN_FLOOR = 26
DEFAULT_ARENA_TRIAL_SWEEP_MAX_FLOOR = 25
DEFAULT_ARENA_TRIAL_SWEEP_OFFSET_FLOORS = 5
DEFAULT_ARENA_TRIAL_SWEEP_AP_COST_PER_FLOOR = 5
MAX_MERGED_DEFENDER_ATTR_SCALE = 4.0


def clear_arena_trial_rules_cache() -> None:
    load_arena_trial_rules.cache_clear()


def _normalize_float_map(raw: Any, *, minimum: float = 0.1, maximum: float = 10.0) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, float] = {}
    for raw_key, raw_val in raw.items():
        key = str(raw_key or "").strip()
        if not key or raw_val is None or isinstance(raw_val, bool):
            continue
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        normalized[key] = max(minimum, min(maximum, val))
    return normalized


def _normalize_attacker_bonuses(raw: Any) -> dict[str, dict[str, float]]:
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, dict[str, float]] = {}
    for scope in ALLOWED_BONUS_SCOPES:
        scope_map = _normalize_float_map(raw.get(scope), minimum=0.1, maximum=5.0)
        if scope_map:
            normalized[scope] = scope_map
    return normalized


def _normalize_troop_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, int] = {}
    for raw_key, raw_val in raw.items():
        key = str(raw_key or "").strip()
        if not key or raw_val is None or isinstance(raw_val, bool):
            continue
        try:
            qty = int(raw_val)
        except (TypeError, ValueError):
            continue
        if qty > 0:
            normalized[key] = qty
    return normalized


@lru_cache(maxsize=1)
def load_arena_trial_rules() -> dict[str, Any]:
    raw = load_yaml_data(ARENA_TRIAL_RULES_PATH, logger=logger, context="arena trial rules", default={})
    root = ensure_mapping(raw, logger=logger, context="arena trial root")

    cycle = ensure_mapping(root.get("cycle"), logger=logger, context="arena trial.cycle")
    raw_themes = ensure_list(cycle.get("themes"), logger=logger, context="arena trial.cycle.themes")
    floors = ensure_list(root.get("floors"), logger=logger, context="arena trial.floors")
    ranking_rewards = ensure_list(root.get("ranking_rewards"), logger=logger, context="arena trial.ranking_rewards")

    normalized_themes: list[dict[str, Any]] = []
    for raw_theme in raw_themes:
        theme_cfg = ensure_mapping(raw_theme, logger=logger, context="arena trial.cycle.theme")
        theme_key = str(theme_cfg.get("key") or "").strip()
        if not theme_key:
            continue
        normalized_theme = copy.deepcopy(theme_cfg)
        normalized_theme["key"] = theme_key
        normalized_theme["name"] = str(theme_cfg.get("name") or theme_key).strip()
        normalized_theme["summary"] = str(theme_cfg.get("summary") or "").strip()
        normalized_theme["defender_attr_scales"] = _normalize_float_map(theme_cfg.get("defender_attr_scales"))
        normalized_theme["attacker_bonuses"] = _normalize_attacker_bonuses(theme_cfg.get("attacker_bonuses"))
        normalized_themes.append(normalized_theme)

    normalized_floors: list[dict[str, Any]] = []
    seen_floors: set[int] = set()
    for raw_floor in floors:
        floor_cfg = ensure_mapping(raw_floor, logger=logger, context="arena trial.floor")
        floor_no = int(floor_cfg.get("floor") or 0)
        if floor_no <= 0 or floor_no in seen_floors:
            raise ValueError(f"invalid arena trial floor number: {floor_no!r}")
        seen_floors.add(floor_no)
        required_teams = int(floor_cfg.get("required_teams") or 1)
        waves = ensure_list(floor_cfg.get("waves"), logger=logger, context=f"arena trial.floor.{floor_no}.waves")
        if len(waves) != required_teams:
            raise ValueError(f"arena trial floor {floor_no} wave count {len(waves)} != required_teams {required_teams}")

        cleaned_floor = copy.deepcopy(floor_cfg)
        cleaned_floor["feature_tag"] = str(floor_cfg.get("feature_tag") or "").strip()
        cleaned_floor["mechanic_summary"] = str(floor_cfg.get("mechanic_summary") or "").strip()
        cleaned_floor["counter_tip"] = str(floor_cfg.get("counter_tip") or "").strip()
        raw_max_guests = floor_cfg.get("max_guests_per_team")
        cleaned_floor["max_guests_per_team"] = (
            max(1, int(raw_max_guests)) if raw_max_guests is not None and int(raw_max_guests) > 0 else None
        )
        raw_max_rounds = floor_cfg.get("max_rounds")
        cleaned_floor["max_rounds"] = (
            max(1, int(raw_max_rounds)) if raw_max_rounds is not None and int(raw_max_rounds) > 0 else None
        )
        cleaned_floor["attacker_bonuses"] = _normalize_attacker_bonuses(floor_cfg.get("attacker_bonuses"))
        cleaned_floor["defender_attr_scales"] = _normalize_float_map(floor_cfg.get("defender_attr_scales"))

        normalized_waves: list[dict[str, Any]] = []
        for raw_wave in waves:
            wave_cfg = ensure_mapping(raw_wave, logger=logger, context=f"arena trial.floor.{floor_no}.wave")
            cleaned_wave = copy.deepcopy(wave_cfg)
            cleaned_wave["defender_troops"] = _normalize_troop_map(wave_cfg.get("defender_troops"))
            cleaned_wave["attacker_bonuses"] = _normalize_attacker_bonuses(wave_cfg.get("attacker_bonuses"))
            cleaned_wave["defender_attr_scales"] = _normalize_float_map(wave_cfg.get("defender_attr_scales"))
            normalized_waves.append(cleaned_wave)
        cleaned_floor["waves"] = normalized_waves
        normalized_floors.append(cleaned_floor)

    normalized_floors.sort(key=lambda item: int(item["floor"]))
    ranking_min_floor = max(1, int(cycle.get("ranking_min_floor") or DEFAULT_ARENA_TRIAL_RANKING_MIN_FLOOR))
    ranking_rounds_min_floor = max(
        1, int(cycle.get("ranking_rounds_min_floor") or DEFAULT_ARENA_TRIAL_RANKING_ROUNDS_MIN_FLOOR)
    )
    raw_sweep_max = cycle.get("sweep_max_floor")
    sweep_max_floor = max(0, int(raw_sweep_max)) if raw_sweep_max is not None else DEFAULT_ARENA_TRIAL_SWEEP_MAX_FLOOR
    if sweep_max_floor >= ranking_rounds_min_floor:
        raise ValueError(
            f"arena trial sweep_max_floor ({sweep_max_floor}) must be < ranking_rounds_min_floor ({ranking_rounds_min_floor})"
        )
    raw_sweep_offset = cycle.get("sweep_offset_floors")
    sweep_offset_floors = (
        max(0, int(raw_sweep_offset)) if raw_sweep_offset is not None else DEFAULT_ARENA_TRIAL_SWEEP_OFFSET_FLOORS
    )
    sweep_ap_cost_per_floor = max(
        1, int(cycle.get("sweep_ap_cost_per_floor") or DEFAULT_ARENA_TRIAL_SWEEP_AP_COST_PER_FLOOR)
    )
    normalized_ranking_rewards: list[dict[str, Any]] = []
    for raw_tier in ranking_rewards:
        tier = copy.deepcopy(ensure_mapping(raw_tier, logger=logger, context="arena trial.ranking_rewards"))
        if not tier:
            continue
        tier["min_floor"] = max(ranking_min_floor, int(tier.get("min_floor") or ranking_min_floor))
        normalized_ranking_rewards.append(tier)
    return {
        "cycle": {
            "anchor_date": str(cycle.get("anchor_date") or "2026-11-12"),
            "duration_days": max(1, int(cycle.get("duration_days") or 14)),
            "max_guests_per_team": max(1, int(cycle.get("max_guests_per_team") or 5)),
            "ranking_min_floor": ranking_min_floor,
            "ranking_rounds_min_floor": ranking_rounds_min_floor,
            "sweep_max_floor": sweep_max_floor,
            "sweep_offset_floors": sweep_offset_floors,
            "sweep_ap_cost_per_floor": sweep_ap_cost_per_floor,
            "themes": normalized_themes,
        },
        "floors": normalized_floors,
        "ranking_rewards": normalized_ranking_rewards,
    }


def get_trial_ranking_min_floor(*, rules: dict[str, Any] | None = None) -> int:
    """返回演武秘境计入双周竞速榜与周期排名结算的最低通关层数。"""
    resolved = rules or load_arena_trial_rules()
    cycle_cfg = resolved.get("cycle") if isinstance(resolved, Mapping) else None
    raw_min_floor = cycle_cfg.get("ranking_min_floor") if isinstance(cycle_cfg, Mapping) else None
    if raw_min_floor is None:
        return DEFAULT_ARENA_TRIAL_RANKING_MIN_FLOOR
    try:
        parsed = int(raw_min_floor)
    except (TypeError, ValueError):
        return DEFAULT_ARENA_TRIAL_RANKING_MIN_FLOOR
    return max(1, parsed)


def get_trial_ranking_rounds_min_floor(*, rules: dict[str, Any] | None = None) -> int:
    """返回演武秘境双周竞速榜累计回合数的起始层数（默认第 26 层起的三军接力核心层）。"""
    resolved = rules or load_arena_trial_rules()
    cycle_cfg = resolved.get("cycle") if isinstance(resolved, Mapping) else None
    raw_min_floor = cycle_cfg.get("ranking_rounds_min_floor") if isinstance(cycle_cfg, Mapping) else None
    if raw_min_floor is None:
        return DEFAULT_ARENA_TRIAL_RANKING_ROUNDS_MIN_FLOOR
    try:
        parsed = int(raw_min_floor)
    except (TypeError, ValueError):
        return DEFAULT_ARENA_TRIAL_RANKING_ROUNDS_MIN_FLOOR
    return max(1, parsed)


def get_trial_sweep_config(*, rules: dict[str, Any] | None = None) -> tuple[int, int, int]:
    """返回一键扫荡配置：(最大可扫荡层数, 上期回退层数, 每层行动力消耗)。"""
    resolved = rules or load_arena_trial_rules()
    cycle_cfg = resolved.get("cycle") if isinstance(resolved, Mapping) else {}
    if not isinstance(cycle_cfg, Mapping):
        cycle_cfg = {}

    def _parse_int(key: str, default: int, *, minimum: int) -> int:
        raw = cycle_cfg.get(key)
        if raw is None or isinstance(raw, bool):
            return default
        try:
            return max(minimum, int(raw))
        except (TypeError, ValueError):
            return default

    ranking_rounds_min_floor = get_trial_ranking_rounds_min_floor(rules=resolved)
    sweep_max_floor = _parse_int("sweep_max_floor", DEFAULT_ARENA_TRIAL_SWEEP_MAX_FLOOR, minimum=0)
    sweep_max_floor = min(sweep_max_floor, max(0, ranking_rounds_min_floor - 1))
    return (
        sweep_max_floor,
        _parse_int("sweep_offset_floors", DEFAULT_ARENA_TRIAL_SWEEP_OFFSET_FLOORS, minimum=0),
        _parse_int("sweep_ap_cost_per_floor", DEFAULT_ARENA_TRIAL_SWEEP_AP_COST_PER_FLOOR, minimum=1),
    )


def compute_trial_ranking_rounds(
    floor_best_rounds: Mapping[Any, Any] | None,
    *,
    rules: dict[str, Any] | None = None,
) -> int:
    """按配置口径汇总计入竞速榜的核心高层最佳回合总和。"""
    if not isinstance(floor_best_rounds, Mapping) or not floor_best_rounds:
        return 0
    min_floor = get_trial_ranking_rounds_min_floor(rules=rules)
    total = 0
    for raw_floor, raw_rounds in floor_best_rounds.items():
        try:
            floor_no = int(raw_floor)
            rounds = int(raw_rounds)
        except (TypeError, ValueError):
            continue
        if floor_no >= min_floor and rounds > 0:
            total += rounds
    return total


def get_trial_floor_config(floor: int, *, rules: dict[str, Any] | None = None) -> dict[str, Any] | None:
    resolved = rules or load_arena_trial_rules()
    for row in resolved.get("floors") or []:
        if int(row.get("floor") or 0) == int(floor):
            return row
    return None


def get_trial_theme_config(theme_key: str, *, rules: dict[str, Any] | None = None) -> dict[str, Any]:
    resolved = rules or load_arena_trial_rules()
    normalized_key = str(theme_key or "").strip()
    for theme in (resolved.get("cycle") or {}).get("themes") or []:
        if str(theme.get("key") or "").strip() == normalized_key:
            return theme
    return {}


def _multiply_float_maps(
    target: dict[str, float], source: Any, *, maximum: float = MAX_MERGED_DEFENDER_ATTR_SCALE
) -> None:
    for key, val in _normalize_float_map(source).items():
        if val != 1.0:
            merged = round(target.get(key, 1.0) * val, 6)
            target[key] = max(0.1, min(maximum, merged))


def merge_trial_combat_modifiers(
    theme_cfg: Mapping[str, Any] | None,
    floor_cfg: Mapping[str, Any] | None,
    wave_cfg: Mapping[str, Any] | None = None,
) -> tuple[dict[str, dict[str, float]], dict[str, float], dict[str, int]]:
    """合并周期主题、关卡词缀与波次词缀（倍率相乘累加）。"""
    attacker_bonuses: dict[str, dict[str, float]] = {}
    defender_attr_scales: dict[str, float] = {}

    for layer in (theme_cfg, floor_cfg, wave_cfg):
        if not isinstance(layer, Mapping):
            continue
        _multiply_float_maps(defender_attr_scales, layer.get("defender_attr_scales"))
        raw_atk = layer.get("attacker_bonuses")
        if isinstance(raw_atk, Mapping):
            for scope in ALLOWED_BONUS_SCOPES:
                scope_raw = raw_atk.get(scope)
                if not isinstance(scope_raw, Mapping) or not scope_raw:
                    continue
                target_scope = attacker_bonuses.setdefault(scope, {})
                for stat_key, stat_mult in _normalize_float_map(scope_raw, minimum=0.1, maximum=5.0).items():
                    if stat_mult != 1.0:
                        target_scope[stat_key] = round(target_scope.get(stat_key, 1.0) * stat_mult, 6)

    defender_troops = _normalize_troop_map((wave_cfg or {}).get("defender_troops") if wave_cfg else None)
    if not defender_troops and floor_cfg:
        defender_troops = _normalize_troop_map(floor_cfg.get("defender_troops"))

    return attacker_bonuses, defender_attr_scales, defender_troops
