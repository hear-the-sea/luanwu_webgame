"""纯数学预算分配曲线工具（供建筑与科技模型/规则复用）。"""

from __future__ import annotations

import math


def allocate_upgrade_budget(
    total_budget: int,
    floor_amount: int,
    curve_growth: float,
    step_count: int,
) -> list[int]:
    """
    将全等级预算平滑分配到每一次升级。

    预算决定累计消耗，curve_growth 决定各级之间的倾斜程度；保留基础消耗
    作为每级底线，并把整数舍入误差放到最后一级，确保累计值精确等于预算。
    """
    if step_count <= 0:
        return []

    floor_amount = max(0, int(floor_amount))
    total_budget = max(int(total_budget), floor_amount * step_count)
    curve_growth = max(1.0, float(curve_growth))
    if step_count == 1:
        return [total_budget]

    weights = [curve_growth**index for index in range(step_count)]
    remaining_budget = total_budget - floor_amount * step_count
    weight_total = sum(weights)
    allocations = [math.floor(remaining_budget * weight / weight_total) for weight in weights]
    allocations[-1] += remaining_budget - sum(allocations)
    return [floor_amount + allocation for allocation in allocations]
