"""全玩法通用的出征敏捷行军减免规则（供任务、个人踢馆与帮会对战复用）。"""

from __future__ import annotations

import math
from typing import Any, Iterable

from guests.constants import RUDOLPH_SLEIGH_EXPRESS_SKILL_KEY, RUDOLPH_TRAVEL_TIME_MULTIPLIER

AGILITY_TRAVEL_BASELINE = 0.0
AGILITY_TRAVEL_REDUCTION_CAP = 0.60  # 平均敏捷最多减免 60% 出征时间
AGILITY_TRAVEL_MAX_AGILITY = 600.0  # 满减免所需平均敏捷
AGILITY_TRAVEL_DIVISOR = AGILITY_TRAVEL_MAX_AGILITY / AGILITY_TRAVEL_REDUCTION_CAP  # 1000.0（每 10 点减 1%）
AGILITY_TRAVEL_FACTOR_MIN = 1.0 - AGILITY_TRAVEL_REDUCTION_CAP  # 0.40
AGILITY_TRAVEL_FACTOR_MAX = 1.0


def guest_has_skill_key(guest: Any, skill_key: str) -> bool:
    """判断门客（ORM 对象或快照字典/命名空间）是否携带指定技能 key。"""
    target_key = str(skill_key or "").strip()
    if not target_key or guest is None:
        return False
    raw_skills = guest.get("skills") if isinstance(guest, dict) else getattr(guest, "skills", None)
    if raw_skills is None:
        return False
    if hasattr(raw_skills, "all"):
        skill_items = raw_skills.all()
    else:
        skill_items = raw_skills
    for skill in skill_items or ():
        if isinstance(skill, str):
            if skill.strip() == target_key:
                return True
        elif isinstance(skill, dict):
            if str(skill.get("key") or "").strip() == target_key:
                return True
        else:
            if str(getattr(skill, "key", "") or "").strip() == target_key:
                return True
    return False


def squad_has_rudolph_sleigh_express(guests: Iterable[Any] | None) -> bool:
    """判断出征队伍中是否存在携带「雪夜特急」的门客（不叠加）。"""
    return any(guest_has_skill_key(guest, RUDOLPH_SLEIGH_EXPRESS_SKILL_KEY) for guest in guests or ())


def apply_rudolph_travel_time_discount(
    travel_seconds: int,
    guests: Iterable[Any] | None,
    *,
    minimum: int = 1,
) -> int:
    """鲁道夫「雪夜特急」：随队出征时将单程（及对应往返）行军时间缩短 15%，不叠加。"""
    resolved = int(travel_seconds)
    if resolved <= 0 or not squad_has_rudolph_sleigh_express(guests):
        return resolved
    return max(max(1, int(minimum)), int(resolved * RUDOLPH_TRAVEL_TIME_MULTIPLIER + 1e-9))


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
