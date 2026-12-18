"""全玩法通用的出征敏捷行军减免规则（供任务、赛季、个人踢馆与帮会对战复用）。"""

from __future__ import annotations

import math
from typing import Any, Iterable

AGILITY_TRAVEL_BASELINE = 0.0
AGILITY_TRAVEL_REDUCTION_CAP = 0.60  # 平均敏捷最多减免 60% 出征时间
AGILITY_TRAVEL_MAX_AGILITY = 600.0  # 满减免所需平均敏捷
AGILITY_TRAVEL_DIVISOR = AGILITY_TRAVEL_MAX_AGILITY / AGILITY_TRAVEL_REDUCTION_CAP  # 1000.0（每 10 点减 1%）
AGILITY_TRAVEL_FACTOR_MIN = 1.0 - AGILITY_TRAVEL_REDUCTION_CAP  # 0.40
AGILITY_TRAVEL_FACTOR_MAX = 1.0


def calculate_average_agility(guests: Iterable[Any] | None) -> float:
    """计算门客列表的平均有效敏捷；无有效门客时返回 0.0（无减免基准）。"""
    values: list[float] = []
    for guest in guests or ():
        try:
            raw = getattr(guest, "agility")
        except AttributeError:
            continue
        if isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            values.append(value)
    return sum(values) / len(values) if values else AGILITY_TRAVEL_BASELINE


def calculate_agility_travel_reduction(average_agility: float) -> float:
    """返回平均敏捷对应的行军时间减免比例（0.0 ~ 0.60，每 10 点减 1%，600 封顶）。"""
    if isinstance(average_agility, bool):
        return 0.0
    try:
        resolved = float(average_agility)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(resolved) or resolved <= AGILITY_TRAVEL_BASELINE:
        return 0.0
    return min(AGILITY_TRAVEL_REDUCTION_CAP, resolved / AGILITY_TRAVEL_DIVISOR)


def calculate_agility_travel_factor(average_agility: float) -> float:
    """返回平均敏捷对应的行军时间倍率（0.40 ~ 1.00，0 敏为 1.00，600 敏封顶 0.40）。"""
    factor = 1.0 - calculate_agility_travel_reduction(average_agility)
    return min(AGILITY_TRAVEL_FACTOR_MAX, max(AGILITY_TRAVEL_FACTOR_MIN, factor))
