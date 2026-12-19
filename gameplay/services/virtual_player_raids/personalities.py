"""虚拟玩家踢馆人格化分化规则（纯 Python、确定性哈希、无数据库依赖）。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

PERSONALITY_KEYS = ("dojo", "rich", "guard")
_HASH_NAMESPACE = "virtual_player_raid_personality_v1"
_HASH_BUCKET_SCALE = 1 << 64


@dataclass(frozen=True, slots=True)
class VirtualPlayerPersonalityConfig:
    """单个虚拟玩家人格的踢馆行为参数。"""

    key: str
    label: str
    weight: float = 1.0
    trigger_probability_multiplier: float = 1.0
    delay_multiplier: float = 1.0
    cooldown_multiplier: float = 1.0
    scout_behavior_multipliers: tuple[tuple[str, float], ...] = (
        ("scout_then_raid", 1.0),
        ("direct_raid", 1.0),
        ("scout_only", 1.0),
    )
    target_power_ratio: float = 1.15
    attack_willingness: float = 1.0
    win_rate_target_bias: float = 0.0
    max_troop_ratio: float = 1.0
    target_wealth_affinity: float = 0.0
    min_resource_reserve_ratio: float = 0.0

    def behavior_multiplier(self, mode: str) -> float:
        for entry_mode, multiplier in self.scout_behavior_multipliers:
            if entry_mode == mode:
                return max(0.0, float(multiplier))
        return 1.0


NEUTRAL_PERSONALITY = VirtualPlayerPersonalityConfig(
    key="default",
    label="默认均衡",
)

DEFAULT_PERSONALITIES: tuple[VirtualPlayerPersonalityConfig, ...] = (
    VirtualPlayerPersonalityConfig(
        key="dojo",
        label="好战踢馆派",
        weight=1.0,
        trigger_probability_multiplier=1.25,
        delay_multiplier=0.65,
        cooldown_multiplier=0.70,
        scout_behavior_multipliers=(
            ("scout_then_raid", 1.0),
            ("direct_raid", 1.8),
            ("scout_only", 0.3),
        ),
        target_power_ratio=0.95,
        attack_willingness=1.30,
        win_rate_target_bias=-0.07,
        max_troop_ratio=1.0,
        target_wealth_affinity=0.0,
        min_resource_reserve_ratio=0.10,
    ),
    VirtualPlayerPersonalityConfig(
        key="rich",
        label="富豪种田派",
        weight=1.0,
        trigger_probability_multiplier=0.60,
        delay_multiplier=1.50,
        cooldown_multiplier=1.45,
        scout_behavior_multipliers=(
            ("scout_then_raid", 0.9),
            ("direct_raid", 0.3),
            ("scout_only", 2.0),
        ),
        target_power_ratio=1.15,
        attack_willingness=0.60,
        win_rate_target_bias=0.02,
        max_troop_ratio=0.75,
        target_wealth_affinity=0.80,
        min_resource_reserve_ratio=0.45,
    ),
    VirtualPlayerPersonalityConfig(
        key="guard",
        label="稳守铁壁派",
        weight=1.0,
        trigger_probability_multiplier=0.85,
        delay_multiplier=1.15,
        cooldown_multiplier=1.15,
        scout_behavior_multipliers=(
            ("scout_then_raid", 1.4),
            ("direct_raid", 0.3),
            ("scout_only", 1.3),
        ),
        target_power_ratio=1.30,
        attack_willingness=0.90,
        win_rate_target_bias=0.08,
        max_troop_ratio=0.80,
        target_wealth_affinity=0.15,
        min_resource_reserve_ratio=0.30,
    ),
)

_DEFAULT_WEALTH_PIVOT = 0.40
_WILLINGNESS_PENALTY_SCALE = 0.35
_RESERVE_PENALTY_SCALE = 0.90


def resolve_bot_personality(
    manor_id: int | None,
    personalities: tuple[VirtualPlayerPersonalityConfig, ...] = DEFAULT_PERSONALITIES,
) -> VirtualPlayerPersonalityConfig:
    """按 manor_id 进行稳定哈希分桶，确保同一虚拟玩家人格跨进程长期固定且分布均衡。"""
    if manor_id is None:
        return NEUTRAL_PERSONALITY
    candidates = [item for item in personalities if item.weight > 0.0]
    if not candidates:
        return NEUTRAL_PERSONALITY
    total_weight = sum(item.weight for item in candidates)
    digest = hashlib.blake2b(f"{_HASH_NAMESPACE}:{int(manor_id)}".encode("utf-8"), digest_size=8).digest()
    bucket = (int.from_bytes(digest, "big") / _HASH_BUCKET_SCALE) * total_weight
    cumulative = 0.0
    for item in candidates:
        cumulative += item.weight
        if bucket < cumulative:
            return item
    return candidates[-1]


def effective_trigger_probability(base_probability: float, personality: VirtualPlayerPersonalityConfig) -> float:
    """按人格缩放反制触发概率；基础概率为 0 时绝不突破门槛。"""
    if base_probability <= 0.0:
        return 0.0
    return max(0.0, min(1.0, float(base_probability) * personality.trigger_probability_multiplier))


def effective_behavior_weights(
    base_weights: tuple[tuple[str, float], ...],
    personality: VirtualPlayerPersonalityConfig,
) -> tuple[tuple[str, float], ...]:
    """按人格缩放三态自然行为权重；若全被缩放为 0 则回退基础权重。"""
    scaled = tuple(
        (mode, max(0.0, float(weight)) * personality.behavior_multiplier(mode))
        for mode, weight in base_weights
        if weight > 0.0
    )
    if sum(weight for _mode, weight in scaled) <= 0.0:
        return base_weights
    return scaled


def scaled_delay_bounds(
    min_minutes: int,
    max_minutes: int,
    personality: VirtualPlayerPersonalityConfig,
) -> tuple[int, int]:
    """在全局配置上下限安全边界内按人格偏移反应/侦察后延迟区间。"""
    base_lo = max(0, int(min_minutes))
    base_hi = max(base_lo, int(max_minutes))
    if base_lo == base_hi:
        return (base_lo, base_hi)
    multiplier = float(personality.delay_multiplier)
    if multiplier <= 1.0:
        scaled_hi = max(base_lo, min(base_hi, round(base_hi * multiplier)))
        return (base_lo, scaled_hi)
    span = base_hi - base_lo
    shift_ratio = min(0.8, (multiplier - 1.0) * 0.5)
    scaled_lo = min(base_hi, max(base_lo, round(base_lo + span * shift_ratio)))
    return (scaled_lo, base_hi)


def scaled_cooldown_bounds(
    min_hours: int,
    max_hours: int,
    personality: VirtualPlayerPersonalityConfig,
) -> tuple[int, int]:
    """按人格缩放战后/试探冷却小时区间（至少保留 1 小时冷却）。"""
    base_lo = max(1, int(min_hours))
    base_hi = max(base_lo, int(max_hours))
    multiplier = float(personality.cooldown_multiplier)
    scaled_lo = max(1, round(base_lo * multiplier))
    scaled_hi = max(scaled_lo, round(base_hi * multiplier))
    return (scaled_lo, scaled_hi)


def effective_target_win_rate(
    target_min: float,
    target_max: float,
    personality: VirtualPlayerPersonalityConfig,
) -> float:
    """在全局甜点胜率区间（默认 45%~65%）内计算人格偏好的目标胜率。"""
    lo = float(target_min)
    hi = max(lo, float(target_max))
    midpoint = (lo + hi) / 2.0
    return max(lo, min(hi, midpoint + float(personality.win_rate_target_bias)))


def effective_troop_ratio_steps(
    base_steps: tuple[float, ...],
    max_troop_ratio: float,
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """拆分受人格留守上限约束的主试算兵力档位与超上限兜底档位。"""
    cap = max(0.05, min(1.0, float(max_troop_ratio)))
    primary = [float(ratio) for ratio in base_steps if float(ratio) <= cap]
    if not primary or abs(primary[0] - cap) > 1e-9:
        primary.insert(0, cap)
    fallback = [float(ratio) for ratio in base_steps if float(ratio) > cap]
    return (tuple(primary), tuple(fallback))


def compute_manor_resource_fill_ratio(manor: Any) -> float:
    """计算庄园银粮总存量相对仓库容量的填充比，落在 [0.0, 1.0]。"""
    silver = max(0, int(getattr(manor, "silver", 0) or 0))
    grain = max(0, int(getattr(manor, "grain", 0) or 0))
    silver_cap = max(0, int(getattr(manor, "silver_capacity", 0) or 0))
    grain_cap = max(0, int(getattr(manor, "grain_capacity", 0) or 0))
    total_cap = silver_cap + grain_cap
    if total_cap <= 0:
        return 0.0
    return max(0.0, min(1.0, (silver + grain) / total_cap))


def personality_matchmaking_distance_adjustment(
    personality: VirtualPlayerPersonalityConfig,
    *,
    target_fill_ratio: float,
    bot_fill_ratio: float,
) -> float:
    """计算人格对候选匹配距离的偏移：负值更优先，正值更保守退后。"""
    willingness_penalty = max(0.0, 1.0 - float(personality.attack_willingness)) * _WILLINGNESS_PENALTY_SCALE
    wealth_adjustment = (_DEFAULT_WEALTH_PIVOT - float(target_fill_ratio)) * float(personality.target_wealth_affinity)
    reserve_deficit = max(0.0, float(personality.min_resource_reserve_ratio) - float(bot_fill_ratio))
    reserve_penalty = reserve_deficit * _RESERVE_PENALTY_SCALE
    return willingness_penalty + wealth_adjustment + reserve_penalty


__all__ = [
    "DEFAULT_PERSONALITIES",
    "NEUTRAL_PERSONALITY",
    "PERSONALITY_KEYS",
    "VirtualPlayerPersonalityConfig",
    "compute_manor_resource_fill_ratio",
    "effective_behavior_weights",
    "effective_target_win_rate",
    "effective_trigger_probability",
    "effective_troop_ratio_steps",
    "personality_matchmaking_distance_adjustment",
    "resolve_bot_personality",
    "scaled_cooldown_bounds",
    "scaled_delay_bounds",
]
