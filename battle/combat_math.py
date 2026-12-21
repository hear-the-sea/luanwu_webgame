from __future__ import annotations

import math
from typing import Any

from core.exceptions import GameError
from core.utils import require_positive_int

from .random_context import (
    CURRENT_BATTLE_ENGINE_VERSION,
    GUEST_TROOP_BALANCE_ENGINE_VERSIONS,
    STAT_BALANCE_V11_ENGINE_VERSIONS,
)

# ============ 战斗数值常量 ============

# 门客对小兵的屠戮倍率
# 设计理由：让门客对小兵有压倒性优势，配合单兵防御系统保持合理战斗节奏
SLAUGHTER_MULTIPLIER = 20
V11_SLAUGHTER_MULTIPLIER = 15
LEGACY_SLAUGHTER_MULTIPLIER = 15

# 小兵对门客的攻击除数
# 公式：effective_attack = unit_attack * (strength / divisor)
# 设为1.0表示直接乘以当前兵力，不再额外削弱护院对门客的攻击
TROOP_VS_GUEST_ATTACK_DIVISOR = 1.0

# 小兵对城防的攻击除数
# 保留城防目标原有的1.5除数，避免本次调整扩大到攻城伤害
TROOP_VS_CITY_DEFENSE_ATTACK_DIVISOR = 1.5

# 小兵对小兵的攻击除数
# 设为1.0表示直接乘以兵力数，大幅提高小兵互殴伤害
# 目的：压制拳系五气朝元恢复(25人/回合)，让战斗快速结束
TROOP_VS_TROOP_ATTACK_DIVISOR = 1.0

# 小兵防御平方根缩放除数
# 公式：defense_multiplier = sqrt(strength) / divisor
# 使用平方根缩放避免线性增长导致大规模部队防御过高
# 示例：1000兵力→倍率15.8，2000兵力→倍率22.4
TROOP_DEFENSE_SQRT_DIVISOR = 2.0


def _unit_strength(unit: Any) -> int:
    strength = getattr(unit, "initial_troop_strength", None)
    if strength is None:
        strength = getattr(unit, "troop_strength", None)
    return require_positive_int(strength, contract_name="battle troop strength")


def _current_strength(unit: Any) -> int:
    """
    使用当前兵力进行战斗相关的倍率计算；仅在缺失时退回初始值。
    保留 _unit_strength 供单位属性(单兵攻防/生命)计算使用。

    修复bug: 之前攻防倍率始终使用initial_troop_strength，导致只剩371血的
    1000弓箭手仍然按1000兵力计算伤害，造成"371血秒杀1000人"的bug。
    """
    strength = getattr(unit, "troop_strength", None)
    if strength is None:
        strength = getattr(unit, "initial_troop_strength", 0)
        return require_positive_int(strength, contract_name="battle current troop strength")
    if isinstance(strength, bool):
        raise GameError("战斗数据异常，请稍后重试", invalid_strength=strength)
    try:
        parsed_strength = int(strength)
    except (TypeError, ValueError):
        raise GameError("战斗数据异常，请稍后重试", invalid_strength=strength)
    if parsed_strength > 0:
        return parsed_strength
    return require_positive_int(
        getattr(unit, "initial_troop_strength", 0), contract_name="battle current troop strength"
    )


def _require_positive_number(value: Any, *, contract_name: str) -> float:
    if value is None or isinstance(value, bool):
        raise GameError("战斗数据异常，请稍后重试", contract_name=contract_name, invalid_value=value)
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise GameError("战斗数据异常，请稍后重试", contract_name=contract_name, invalid_value=value) from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise GameError("战斗数据异常，请稍后重试", contract_name=contract_name, invalid_value=value)
    return parsed


def _unit_attack_value(unit: Any) -> float:
    unit_attack = getattr(unit, "unit_attack", None)
    if unit_attack is not None:
        return _require_positive_number(unit_attack, contract_name="battle unit_attack")
    strength = max(1, _unit_strength(unit))
    attack = _require_positive_number(getattr(unit, "attack", None), contract_name="battle attack")
    return max(1.0, attack / strength)


def _unit_defense_value(unit: Any) -> float:
    unit_defense = getattr(unit, "unit_defense", None)
    if unit_defense is not None:
        return _require_positive_number(unit_defense, contract_name="battle unit_defense")
    strength = max(1, _unit_strength(unit))
    defense = _require_positive_number(getattr(unit, "defense", None), contract_name="battle defense")
    return max(1.0, defense / strength)


def troop_unit_hp(unit: Any) -> float:
    unit_hp = getattr(unit, "unit_hp", None)
    # 忽略无效/未初始化的 unit_hp（0 或负数），回退到平均血量计算
    if unit_hp is not None:
        if isinstance(unit_hp, bool):
            raise AssertionError(f"invalid battle unit_hp: {unit_hp!r}")
        try:
            parsed_unit_hp = float(unit_hp)
        except (OverflowError, TypeError, ValueError) as exc:
            raise AssertionError(f"invalid battle unit_hp: {unit_hp!r}") from exc
        if not math.isfinite(parsed_unit_hp):
            raise AssertionError(f"invalid battle unit_hp: {unit_hp!r}")
        if parsed_unit_hp > 0:
            return parsed_unit_hp
    strength = max(1, _unit_strength(unit))
    max_hp = _require_positive_number(getattr(unit, "max_hp", strength), contract_name="battle max_hp")
    return max(1.0, max_hp / strength)


def calculate_slaughter_multiplier(
    attacker: Any,
    target: Any,
    *,
    battle_engine_version: str = CURRENT_BATTLE_ENGINE_VERSION,
) -> float:
    """门客对护院的基础伤害倍率；版本 5 为 20，历史版本保留 15。"""
    # 只对门客攻击小兵生效
    if getattr(attacker, "kind", "") != "guest":
        return 1.0
    if getattr(target, "kind", "") != "troop":
        return 1.0

    # 固定倍率，配合单兵防御系统提供合理的击杀速度
    if battle_engine_version in STAT_BALANCE_V11_ENGINE_VERSIONS:
        return V11_SLAUGHTER_MULTIPLIER
    if battle_engine_version in GUEST_TROOP_BALANCE_ENGINE_VERSIONS:
        return SLAUGHTER_MULTIPLIER
    return LEGACY_SLAUGHTER_MULTIPLIER


def effective_attack_value(actor: Any, target: Any | None = None, *, troop_attack_strength: int | None = None) -> float:
    """
    计算有效攻击值，小兵攻击时根据当前兵力数量和目标类型使用不同的倍率。

    小兵攻击倍率设计：
    - 对门客：兵力/1.0（直接按当前兵力计算）
    - 对城防：兵力/1.5（保留原有攻城倍率）
    - 对小兵：兵力/1.0（极限倍率，大幅提高小兵互殴伤害）

    倍率差异原因：
    - 门客血量高（~15,000-20,000），但小兵数量优势应该能形成威胁
    - 小兵互殴需要极高伤害压制拳系五气朝元恢复（25人/回合）
    - 目标：让战斗快速结束，同时小兵配置有战术意义

    """
    if getattr(actor, "kind", "") != "troop":
        return float(getattr(actor, "attack", 0) or 0)
    strength = (
        _current_strength(actor)
        if troop_attack_strength is None
        else require_positive_int(troop_attack_strength, contract_name="battle troop attack strength")
    )
    unit_attack = _unit_attack_value(actor)
    target_kind = getattr(target, "kind", "") if target is not None else "troop"
    if target_kind == "guest":
        # 小兵打门客：直接按当前兵力计算攻击
        multiplier = max(1.0, strength / TROOP_VS_GUEST_ATTACK_DIVISOR)
    elif target_kind == "city_defense":
        # 小兵打城防：保留原有攻城攻击倍率
        multiplier = max(1.0, strength / TROOP_VS_CITY_DEFENSE_ATTACK_DIVISOR)
    else:
        # 小兵打小兵：极限倍率（直接×兵力）
        multiplier = max(1.0, strength / TROOP_VS_TROOP_ATTACK_DIVISOR)
    return max(1.0, unit_attack * multiplier)


def effective_defense_value(target: Any, attacker: Any | None = None) -> float:
    """
    小兵防御按当前兵力缩放，与攻击系统对齐，提升防御性价比。
    门客防御直接使用属性值。

    **BUG修复**: 使用_current_strength()替代_unit_strength()，让防御力随减员同步降低
    **平衡性修复**: 使用平方根缩放防御，避免大规模部队防御过高导致伤害为0

    防御倍率公式：sqrt(strength) / TROOP_DEFENSE_SQRT_DIVISOR
    - 1000兵力 → 倍率 15.8 （防御3 → 47）
    - 2000兵力 → 倍率 22.4 （防御6 → 134）
    - 10000兵力 → 倍率 50.0 （防御10 → 500）
    """
    if getattr(target, "kind", "") != "troop":
        return float(getattr(target, "defense", 0) or 0)
    unit_defense = _unit_defense_value(target)
    strength = _current_strength(target)  # 使用当前兵力而非初始兵力
    # 使用平方根缩放，避免线性增长导致的防御过高问题
    multiplier = max(1.0, math.sqrt(strength) / TROOP_DEFENSE_SQRT_DIVISOR)
    return max(1.0, unit_defense * multiplier)
