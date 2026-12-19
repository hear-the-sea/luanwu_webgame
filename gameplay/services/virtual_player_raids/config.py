"""虚拟玩家主动反制踢馆配置加载器。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings

from core.utils.yaml_loader import load_yaml_data

from .personalities import DEFAULT_PERSONALITIES, PERSONALITY_KEYS, VirtualPlayerPersonalityConfig

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(settings.BASE_DIR) / "data" / "virtual_player_raids.yaml"
VALID_BEHAVIOR_MODES = ("scout_then_raid", "direct_raid", "scout_only")
VALID_ARCHETYPES = ("balanced", "rich", "dojo", "guard", "abandoned")


@dataclass(frozen=True, slots=True)
class VirtualPlayerRaidMatchmakingConfig:
    target_win_rate_min: float = 0.45
    target_win_rate_max: float = 0.65
    min_acceptable_win_rate: float = 0.35
    max_acceptable_win_rate: float = 0.75
    simulation_trials: int = 5
    max_candidates_to_simulate: int = 6
    troop_ratio_steps: tuple[float, ...] = (1.0, 0.85, 0.70, 0.55, 0.40, 0.25)
    empty_garrison_troop_ratio: float = 0.55
    empty_garrison_max_power_ratio: float = 1.35


@dataclass(frozen=True, slots=True)
class VirtualPlayerPrisonerExecutionConfig:
    hold_hours: int = 48
    jitter_minutes_min: int = 0
    jitter_minutes_max: int = 120
    batch_size: int = 50


@dataclass(frozen=True, slots=True)
class VirtualPlayerRaidConfig:
    enabled: bool = True
    provocation_window_hours: int = 48
    min_provocation_score: float = 3.0
    capture_score_bonus: float = 0.5
    trigger_probabilities: tuple[tuple[int, float], ...] = (
        (3, 0.15),
        (4, 0.30),
        (5, 0.50),
        (6, 0.70),
        (7, 0.85),
    )
    delay_minutes_min: int = 40
    delay_minutes_max: int = 480
    cooldown_hours_min: int = 30
    cooldown_hours_max: int = 60
    no_candidate_cooldown_hours: int = 6
    scout_only_cooldown_hours_min: int = 15
    scout_only_cooldown_hours_max: int = 30
    scout_behavior_weights: tuple[tuple[str, float], ...] = (
        ("scout_then_raid", 0.55),
        ("direct_raid", 0.30),
        ("scout_only", 0.15),
    )
    post_scout_delay_minutes_min: int = 10
    post_scout_delay_minutes_max: int = 40
    victim_retaliation_chance: float = 0.40
    preferred_archetypes: tuple[str, ...] = ("dojo", "balanced", "guard")
    matchmaking: VirtualPlayerRaidMatchmakingConfig = VirtualPlayerRaidMatchmakingConfig()
    prisoner_execution: VirtualPlayerPrisonerExecutionConfig = VirtualPlayerPrisonerExecutionConfig()
    personalities: tuple[VirtualPlayerPersonalityConfig, ...] = DEFAULT_PERSONALITIES
    execution_batch_size: int = 20

    def trigger_probability_for_score(self, score: float) -> float:
        if score < self.min_provocation_score or not self.trigger_probabilities:
            return 0.0
        matched = 0.0
        for threshold, probability in self.trigger_probabilities:
            if score >= threshold:
                matched = probability
            else:
                break
        return max(0.0, min(1.0, matched))


def _coerce_int(raw: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def _coerce_float(raw: Any, default: float, *, minimum: float = 0.0, maximum: float | None = None) -> float:
    if isinstance(raw, bool):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _parse_trigger_probabilities(raw: Any, default: tuple[tuple[int, float], ...]) -> tuple[tuple[int, float], ...]:
    if not isinstance(raw, dict) or not raw:
        return default
    parsed: list[tuple[int, float]] = []
    for key, value in raw.items():
        if isinstance(key, bool) or isinstance(value, bool):
            continue
        try:
            threshold = int(str(key).strip())
            prob = float(value)
        except (TypeError, ValueError):
            continue
        if threshold >= 1 and 0.0 <= prob <= 1.0:
            parsed.append((threshold, prob))
    if not parsed:
        return default
    parsed.sort(key=lambda item: item[0])
    return tuple(parsed)


def _parse_behavior_weights(raw: Any, default: tuple[tuple[str, float], ...]) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, dict) or not raw:
        return default
    parsed: list[tuple[str, float]] = []
    for mode in VALID_BEHAVIOR_MODES:
        if mode not in raw:
            continue
        weight = _coerce_float(raw[mode], 0.0, minimum=0.0)
        if weight > 0.0:
            parsed.append((mode, weight))
    return tuple(parsed) if parsed else default


def _parse_troop_ratio_steps(raw: Any, default: tuple[float, ...]) -> tuple[float, ...]:
    if not isinstance(raw, list) or not raw:
        return default
    parsed: list[float] = []
    for entry in raw:
        ratio = _coerce_float(entry, -1.0, minimum=-1.0, maximum=1.0)
        if 0.0 < ratio <= 1.0:
            parsed.append(ratio)
    return tuple(parsed) if parsed else default


def _parse_preferred_archetypes(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        return default
    parsed = tuple(str(item).strip() for item in raw if str(item).strip() in VALID_ARCHETYPES)
    return parsed or default


def _parse_behavior_multipliers(raw: Any, default: tuple[tuple[str, float], ...]) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, dict) or not raw:
        return default
    defaults_map = dict(default)
    parsed: list[tuple[str, float]] = []
    for mode in VALID_BEHAVIOR_MODES:
        raw_val = raw.get(mode, defaults_map.get(mode, 1.0))
        parsed.append((mode, _coerce_float(raw_val, defaults_map.get(mode, 1.0), minimum=0.0, maximum=5.0)))
    if sum(weight for _mode, weight in parsed) <= 0.0:
        return default
    return tuple(parsed)


def _parse_personalities(
    raw: Any,
    default: tuple[VirtualPlayerPersonalityConfig, ...],
) -> tuple[VirtualPlayerPersonalityConfig, ...]:
    if not isinstance(raw, dict) or not raw:
        return default
    defaults_by_key = {item.key: item for item in default}
    parsed: list[VirtualPlayerPersonalityConfig] = []
    for key in PERSONALITY_KEYS:
        entry = raw.get(key)
        base = defaults_by_key[key]
        if not isinstance(entry, dict):
            parsed.append(base)
            continue
        raw_label = entry.get("label")
        label = str(raw_label).strip() if isinstance(raw_label, str) and str(raw_label).strip() else base.label
        parsed.append(
            VirtualPlayerPersonalityConfig(
                key=key,
                label=label,
                weight=_coerce_float(entry.get("weight"), base.weight, minimum=0.0, maximum=100.0),
                trigger_probability_multiplier=_coerce_float(
                    entry.get("trigger_probability_multiplier"),
                    base.trigger_probability_multiplier,
                    minimum=0.0,
                    maximum=3.0,
                ),
                delay_multiplier=_coerce_float(
                    entry.get("delay_multiplier"), base.delay_multiplier, minimum=0.25, maximum=3.0
                ),
                cooldown_multiplier=_coerce_float(
                    entry.get("cooldown_multiplier"), base.cooldown_multiplier, minimum=0.5, maximum=3.0
                ),
                scout_behavior_multipliers=_parse_behavior_multipliers(
                    entry.get("scout_behavior_multipliers"), base.scout_behavior_multipliers
                ),
                target_power_ratio=_coerce_float(
                    entry.get("target_power_ratio"), base.target_power_ratio, minimum=0.5, maximum=2.5
                ),
                attack_willingness=_coerce_float(
                    entry.get("attack_willingness"), base.attack_willingness, minimum=0.1, maximum=3.0
                ),
                win_rate_target_bias=_coerce_float(
                    entry.get("win_rate_target_bias"), base.win_rate_target_bias, minimum=-0.25, maximum=0.25
                ),
                max_troop_ratio=_coerce_float(
                    entry.get("max_troop_ratio"), base.max_troop_ratio, minimum=0.05, maximum=1.0
                ),
                target_wealth_affinity=_coerce_float(
                    entry.get("target_wealth_affinity"), base.target_wealth_affinity, minimum=0.0, maximum=2.0
                ),
                min_resource_reserve_ratio=_coerce_float(
                    entry.get("min_resource_reserve_ratio"),
                    base.min_resource_reserve_ratio,
                    minimum=0.0,
                    maximum=1.0,
                ),
            )
        )
    if sum(item.weight for item in parsed) <= 0.0:
        return default
    return tuple(parsed)


def parse_virtual_player_raid_config(raw: Any) -> VirtualPlayerRaidConfig:
    defaults = VirtualPlayerRaidConfig()
    if not isinstance(raw, dict):
        return defaults

    raw_mm_value = raw.get("matchmaking")
    raw_mm: dict[str, Any] = raw_mm_value if isinstance(raw_mm_value, dict) else {}
    mm_defaults = defaults.matchmaking
    target_min = _coerce_float(
        raw_mm.get("target_win_rate_min"), mm_defaults.target_win_rate_min, minimum=0.0, maximum=1.0
    )
    target_max = max(
        target_min,
        _coerce_float(raw_mm.get("target_win_rate_max"), mm_defaults.target_win_rate_max, minimum=0.0, maximum=1.0),
    )
    accept_min = _coerce_float(
        raw_mm.get("min_acceptable_win_rate"), mm_defaults.min_acceptable_win_rate, minimum=0.0, maximum=target_min
    )
    accept_max = max(
        target_max,
        _coerce_float(
            raw_mm.get("max_acceptable_win_rate"), mm_defaults.max_acceptable_win_rate, minimum=0.0, maximum=1.0
        ),
    )
    matchmaking = VirtualPlayerRaidMatchmakingConfig(
        target_win_rate_min=target_min,
        target_win_rate_max=target_max,
        min_acceptable_win_rate=accept_min,
        max_acceptable_win_rate=accept_max,
        simulation_trials=_coerce_int(raw_mm.get("simulation_trials"), mm_defaults.simulation_trials, minimum=1),
        max_candidates_to_simulate=_coerce_int(
            raw_mm.get("max_candidates_to_simulate"), mm_defaults.max_candidates_to_simulate, minimum=1
        ),
        troop_ratio_steps=_parse_troop_ratio_steps(raw_mm.get("troop_ratio_steps"), mm_defaults.troop_ratio_steps),
        empty_garrison_troop_ratio=_coerce_float(
            raw_mm.get("empty_garrison_troop_ratio"),
            mm_defaults.empty_garrison_troop_ratio,
            minimum=0.05,
            maximum=1.0,
        ),
        empty_garrison_max_power_ratio=_coerce_float(
            raw_mm.get("empty_garrison_max_power_ratio"),
            mm_defaults.empty_garrison_max_power_ratio,
            minimum=0.5,
        ),
    )

    raw_exec_value = raw.get("prisoner_execution")
    raw_exec: dict[str, Any] = raw_exec_value if isinstance(raw_exec_value, dict) else {}
    exec_defaults = defaults.prisoner_execution
    jitter_min = _coerce_int(raw_exec.get("jitter_minutes_min"), exec_defaults.jitter_minutes_min, minimum=0)
    jitter_max = max(
        jitter_min, _coerce_int(raw_exec.get("jitter_minutes_max"), exec_defaults.jitter_minutes_max, minimum=0)
    )
    prisoner_execution = VirtualPlayerPrisonerExecutionConfig(
        hold_hours=_coerce_int(raw_exec.get("hold_hours"), exec_defaults.hold_hours, minimum=1),
        jitter_minutes_min=jitter_min,
        jitter_minutes_max=jitter_max,
        batch_size=_coerce_int(raw_exec.get("batch_size"), exec_defaults.batch_size, minimum=1),
    )

    delay_min = _coerce_int(raw.get("delay_minutes_min"), defaults.delay_minutes_min, minimum=0)
    delay_max = max(delay_min, _coerce_int(raw.get("delay_minutes_max"), defaults.delay_minutes_max, minimum=0))
    cooldown_min = _coerce_int(raw.get("cooldown_hours_min"), defaults.cooldown_hours_min, minimum=1)
    cooldown_max = max(cooldown_min, _coerce_int(raw.get("cooldown_hours_max"), defaults.cooldown_hours_max, minimum=1))
    scout_only_cd_min = _coerce_int(
        raw.get("scout_only_cooldown_hours_min"), defaults.scout_only_cooldown_hours_min, minimum=1
    )
    scout_only_cd_max = max(
        scout_only_cd_min,
        _coerce_int(raw.get("scout_only_cooldown_hours_max"), defaults.scout_only_cooldown_hours_max, minimum=1),
    )
    post_scout_min = _coerce_int(
        raw.get("post_scout_delay_minutes_min"), defaults.post_scout_delay_minutes_min, minimum=0
    )
    post_scout_max = max(
        post_scout_min,
        _coerce_int(raw.get("post_scout_delay_minutes_max"), defaults.post_scout_delay_minutes_max, minimum=0),
    )

    return VirtualPlayerRaidConfig(
        enabled=bool(raw.get("enabled", defaults.enabled)),
        provocation_window_hours=_coerce_int(
            raw.get("provocation_window_hours"), defaults.provocation_window_hours, minimum=1
        ),
        min_provocation_score=_coerce_float(
            raw.get("min_provocation_score"), defaults.min_provocation_score, minimum=1.0
        ),
        capture_score_bonus=_coerce_float(raw.get("capture_score_bonus"), defaults.capture_score_bonus, minimum=0.0),
        trigger_probabilities=_parse_trigger_probabilities(
            raw.get("trigger_probabilities"), defaults.trigger_probabilities
        ),
        delay_minutes_min=delay_min,
        delay_minutes_max=delay_max,
        cooldown_hours_min=cooldown_min,
        cooldown_hours_max=cooldown_max,
        no_candidate_cooldown_hours=_coerce_int(
            raw.get("no_candidate_cooldown_hours"), defaults.no_candidate_cooldown_hours, minimum=1
        ),
        scout_only_cooldown_hours_min=scout_only_cd_min,
        scout_only_cooldown_hours_max=scout_only_cd_max,
        scout_behavior_weights=_parse_behavior_weights(
            raw.get("scout_behavior_weights"), defaults.scout_behavior_weights
        ),
        post_scout_delay_minutes_min=post_scout_min,
        post_scout_delay_minutes_max=post_scout_max,
        victim_retaliation_chance=_coerce_float(
            raw.get("victim_retaliation_chance"), defaults.victim_retaliation_chance, minimum=0.0, maximum=1.0
        ),
        preferred_archetypes=_parse_preferred_archetypes(
            raw.get("preferred_archetypes"), defaults.preferred_archetypes
        ),
        matchmaking=matchmaking,
        prisoner_execution=prisoner_execution,
        personalities=_parse_personalities(raw.get("personalities"), defaults.personalities),
        execution_batch_size=_coerce_int(raw.get("execution_batch_size"), defaults.execution_batch_size, minimum=1),
    )


@lru_cache(maxsize=4)
def _load_cached_config(path_str: str) -> VirtualPlayerRaidConfig:
    raw = load_yaml_data(Path(path_str), logger=logger, context="virtual_player_raids", default=None)
    return parse_virtual_player_raid_config(raw)


def load_virtual_player_raid_config(path: Path | None = None) -> VirtualPlayerRaidConfig:
    resolved = path or DEFAULT_CONFIG_PATH
    return _load_cached_config(str(resolved))


def clear_virtual_player_raid_config_cache() -> None:
    _load_cached_config.cache_clear()
