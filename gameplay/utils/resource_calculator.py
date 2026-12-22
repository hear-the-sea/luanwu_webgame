"""
资源计算工具模块

提供资源检查、产量计算等工具函数。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, DefaultDict, Dict

from core.exceptions import TroopLoadoutError
from core.utils import safe_int
from core.utils.time_scale import scale_duration

from .travel import (
    AGILITY_TRAVEL_MAX_AGILITY,
    AGILITY_TRAVEL_REDUCTION_CAP,
    apply_rudolph_travel_time_discount,
    calculate_agility_travel_factor,
    calculate_average_agility,
)

if TYPE_CHECKING:
    from ..models import Manor

from ..constants import BuildingKeys
from ..models import ResourceType

# 资源字段列表
RESOURCE_FIELDS = [
    ResourceType.GRAIN,
    ResourceType.SILVER,
]

# 人员耗粮规则（每小时）
RETAINER_GRAIN_COST_PER_HOUR = 1
TROOP_GRAIN_COST_PER_HOUR = 1
GUEST_GRAIN_COST_PER_HOUR = 100

# 钱庄护院银两保管费规则（每天）
BANK_TROOP_SILVER_COST_PER_DAY = 10
SECONDS_PER_DAY = 86400
BANK_TROOP_SILVER_COST_PER_HOUR = BANK_TROOP_SILVER_COST_PER_DAY / 24.0

# 资源持续欠费逐批裁减护院规则
UPKEEP_ATTRITION_INTERVAL_SECONDS = 6 * 3600
UPKEEP_ATTRITION_BATCH_RATIO = 0.25


def calculate_bank_troop_silver_cost_per_day(bank_troop_count: int) -> int:
    """计算钱庄护院每日需消耗的银两保管费。"""
    return max(0, int(bank_troop_count)) * BANK_TROOP_SILVER_COST_PER_DAY


def calculate_bank_troop_silver_cost_per_hour(bank_troop_count: int) -> float:
    """计算钱庄护院每小时折合消耗的银两保管费。"""
    return max(0, int(bank_troop_count)) * BANK_TROOP_SILVER_COST_PER_HOUR


def get_bank_troop_count(manor: "Manor") -> int:
    """获取庄园钱庄当前存放的护院总数。"""
    storage_manager = getattr(manor, "troop_bank_storages", None)
    if storage_manager is None:
        return 0
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    return (
        safe_int(
            storage_manager.aggregate(total=Coalesce(Sum("count"), 0)).get("total"),
            default=0,
            min_val=0,
        )
        or 0
    )


def get_bank_troop_silver_cost_per_day(
    manor: "Manor",
    *,
    bank_troop_count: int | None = None,
) -> int:
    """计算庄园钱庄护院每日需支付的银两保管费（10 银两/名/天）。"""
    resolved_count = get_bank_troop_count(manor) if bank_troop_count is None else bank_troop_count
    return calculate_bank_troop_silver_cost_per_day(resolved_count)


def get_bank_troop_silver_cost_per_hour(
    manor: "Manor",
    *,
    bank_troop_count: int | None = None,
) -> float:
    """计算庄园钱庄护院每小时折合银两保管费（10/24 银两/名/小时）。"""
    resolved_count = get_bank_troop_count(manor) if bank_troop_count is None else bank_troop_count
    return calculate_bank_troop_silver_cost_per_hour(resolved_count)


def calculate_personnel_grain_cost_per_hour(
    *,
    retainer_count: int,
    guest_count: int,
    troop_count: int,
    bank_troop_count: int,
) -> int:
    total_troops = max(0, int(troop_count)) + max(0, int(bank_troop_count))
    return int(
        max(0, int(retainer_count)) * RETAINER_GRAIN_COST_PER_HOUR
        + total_troops * TROOP_GRAIN_COST_PER_HOUR
        + max(0, int(guest_count)) * GUEST_GRAIN_COST_PER_HOUR
    )


def get_personnel_grain_cost_per_hour(
    manor: "Manor",
    *,
    guest_count: int | None = None,
    troop_count: int | None = None,
    bank_troop_count: int | None = None,
) -> int:
    """
    计算人员每小时耗粮。

    规则：
    - 每位家丁：1 粮食/小时
    - 每位护院：1 粮食/小时（含庄园与钱庄中的护院）
    - 每名门客：100 粮食/小时
    """
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    retainer_count = safe_int(getattr(manor, "retainer_count", 0), default=0, min_val=0) or 0
    if guest_count is None:
        guest_count = safe_int(manor.guests.count(), default=0, min_val=0) or 0
    else:
        guest_count = safe_int(guest_count, default=0, min_val=0) or 0
    if troop_count is None:
        troop_count = (
            safe_int(
                manor.troops.aggregate(total=Coalesce(Sum("count"), 0)).get("total"),
                default=0,
                min_val=0,
            )
            or 0
        )
    else:
        troop_count = safe_int(troop_count, default=0, min_val=0) or 0
    if bank_troop_count is None:
        bank_troop_count = (
            safe_int(
                manor.troop_bank_storages.aggregate(total=Coalesce(Sum("count"), 0)).get("total"),
                default=0,
                min_val=0,
            )
            or 0
        )
    else:
        bank_troop_count = safe_int(bank_troop_count, default=0, min_val=0) or 0

    return calculate_personnel_grain_cost_per_hour(
        retainer_count=retainer_count,
        guest_count=guest_count,
        troop_count=troop_count,
        bank_troop_count=bank_troop_count,
    )


def has_resources(manor: "Manor", cost: Dict[str, int]) -> bool:
    """
    检查庄园是否有足够的资源。

    Args:
        manor: 庄园实例
        cost: 资源成本字典 {"grain": 50, "silver": 100, ...}

    Returns:
        如果所有资源都足够返回 True，否则返回 False

    Examples:
        >>> # 假设庄园有 grain=200, silver=100
        >>> has_resources(manor, {"grain": 150, "silver": 50})
        True
        >>> has_resources(manor, {"silver": 250})
        False
    """
    grain_quantity = None
    for resource, amount in cost.items():
        if resource == ResourceType.GRAIN:
            if grain_quantity is None:
                from ..services.inventory.core import get_warehouse_grain_quantity

                grain_quantity = get_warehouse_grain_quantity(manor)
            available = grain_quantity
        else:
            available = getattr(manor, resource)
        if available < amount:
            return False
    return True


def calculate_hourly_rates(
    buildings: Iterable[Any],
    technology_levels: Mapping[str, int],
    *,
    guild_bonuses: Mapping[str, float] | None = None,
) -> Dict[str, float]:
    from ..services.technology import get_resource_production_bonus_from_levels

    rates: DefaultDict[str, float] = defaultdict(float)
    for building in buildings:
        base_rate = building.hourly_rate()
        resource_type = building.building_type.resource_type
        bonus = get_resource_production_bonus_from_levels(
            dict(technology_levels),
            resource_type,
            building_key=building.building_type.key,
        )
        rate = base_rate * (1.0 + bonus)
        rates[resource_type] += rate
        if building.building_type.key == BuildingKeys.LATRINE:
            rates[ResourceType.SILVER] += rate
    for resource_type, bonus in (guild_bonuses or {}).items():
        if resource_type in rates:
            rates[resource_type] *= 1.0 + bonus
    return dict(rates)


def get_hourly_rates(manor: "Manor") -> Dict[str, float]:
    """
    计算庄园每小时的资源产量。

    遍历所有建筑，累加各资源类型的产量。
    技术加成按建筑级别应用（如农耕术只增加农田产量）。
    茅厕除了产粮食外，还额外产出等量银两。

    Args:
        manor: 庄园实例

    Returns:
        资源产量字典 {"grain": 120.0, "silver": 95.0, ...}
    """
    from guilds.services.technology import get_guild_resource_bonuses_for_users

    from ..services.technology import get_player_resource_production_technologies

    tech_levels = get_player_resource_production_technologies(manor)
    guild_bonuses = get_guild_resource_bonuses_for_users((manor.user_id,)).get(manor.user_id, {})
    return calculate_hourly_rates(
        manor.buildings.select_related("building_type"),
        tech_levels,
        guild_bonuses=guild_bonuses,
    )


def normalize_mission_loadout(raw: Dict[str, int] | None, troop_templates: Dict[str, Dict]) -> Dict[str, int]:
    """
    标准化兵力配置，过滤无效数据并填充默认值。

    Args:
        raw: 原始兵力配置
        troop_templates: 兵种模板字典

    Returns:
        标准化后的兵力配置

    Raises:
        TroopLoadoutError: 如果 raw 包含不存在的护院类型（安全检查）

    Examples:
        >>> normalize_mission_loadout({"infantry": "100", "invalid": -5}, templates)
        {"infantry": 100, "cavalry": 0, "archer": 0}
    """
    if not troop_templates:
        return {}

    if raw is None:
        raw = {}
    elif not isinstance(raw, dict):
        raise AssertionError(f"invalid mission troop loadout payload: {raw!r}")

    # 安全检查：检测并拒绝不存在的护院类型
    invalid_keys = set(raw.keys()) - set(troop_templates.keys())
    if invalid_keys:
        # 过滤掉数量为0的key（可能是前端传递的空值）
        invalid_nonzero = {
            k: v for k, v in raw.items() if k in invalid_keys and (safe_int(v, default=0, min_val=0) or 0) > 0
        }
        if invalid_nonzero:
            raise TroopLoadoutError(
                "护院配置包含无效类型",
                invalid_troop_keys=sorted(invalid_nonzero),
            )

    loadout: Dict[str, int] = {}
    for key in troop_templates.keys():
        value = raw.get(key, 0)
        loadout[key] = _resolve_mission_loadout_quantity(value, field_name=f"troop loadout quantity: {key}")

    return loadout


# 旅行时间计算常量（与全玩法统一敏捷减免口径保持一致）
MISSION_AGILITY_REDUCTION_CAP = AGILITY_TRAVEL_REDUCTION_CAP  # 门客平均敏捷最多减少60%行军时间
MISSION_MAX_AGILITY_FOR_REDUCTION = AGILITY_TRAVEL_MAX_AGILITY  # 满缩减所需平均敏捷
MIN_TRAVEL_TIME = 10  # 最小旅行时间（秒）


def _resolve_mission_loadout_quantity(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool):
        raise AssertionError(f"invalid mission {field_name}: {raw!r}")
    try:
        quantity = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid mission {field_name}: {raw!r}") from exc
    if quantity < 0:
        raise AssertionError(f"invalid mission {field_name}: {raw!r}")
    return quantity


def calculate_travel_time(
    base_time: int,
    guests,
    troop_loadout: Dict[str, int],
    troop_templates: Dict,
    *,
    march_speed_bonus: float = 0.0,
    march_time_multiplier: float = 1.0,
) -> int:
    """
    计算任务旅行时间，考虑门客平均敏捷加成、行军术速度加成与行军令加速倍率。

    计算规则：
    - 平均敏捷在 0 至 720 区间内按每 12 点减免 1% 比例缩减时间（与 PVP 统一口径）
    - 敏捷最多减少 60% 时间（720 敏捷封顶，0 敏捷无惩罚）
    - 行军术按 实际时间 / (1 + 行军术速度加成) 进一步缩减
    - 行军令按 实际时间 × march_time_multiplier（生效期 0.80）进一步缩减
    - 兵种配置仅参与载荷校验，不影响任务时长
    - 最少旅行时间为10秒

    Args:
        base_time: 基础旅行时间（秒）
        guests: 门客列表
        troop_loadout: 兵力配置
        troop_templates: 兵种模板
        march_speed_bonus: 行军术速度加成（每级 +5%，满级 0.50）
        march_time_multiplier: 行军令等出征时长倍率（默认 1.0，生效期 0.80）

    Returns:
        实际旅行时间（秒）
    """
    if not isinstance(troop_loadout, dict):
        raise AssertionError(f"invalid mission troop loadout payload: {troop_loadout!r}")
    normalized_loadout: Dict[str, int] = {}
    for key, raw_count in troop_loadout.items():
        if not isinstance(key, str) or not key.strip():
            raise AssertionError(f"invalid mission troop loadout key: {key!r}")
        count = _resolve_mission_loadout_quantity(raw_count, field_name=f"troop loadout quantity: {key}")
        if count > 0 and key not in troop_templates:
            raise AssertionError(f"invalid mission troop loadout key: {key!r}")
        normalized_loadout[key] = count

    final_time = int(base_time)
    guest_list = list(guests or ())
    if guest_list:
        avg_agility = calculate_average_agility(guest_list)
        agility_factor = calculate_agility_travel_factor(avg_agility)
        final_time = int(base_time * agility_factor + 1e-9)
    resolved_march_bonus = max(0.0, float(march_speed_bonus or 0.0))
    if resolved_march_bonus > 0:
        final_time = int(final_time / (1.0 + resolved_march_bonus))
    resolved_time_mult = max(0.0, float(1.0 if march_time_multiplier is None else march_time_multiplier))
    if 0.0 < resolved_time_mult < 1.0:
        final_time = int(final_time * resolved_time_mult)
    final_time = apply_rudolph_travel_time_discount(final_time, guest_list, minimum=MIN_TRAVEL_TIME)
    final_time = max(MIN_TRAVEL_TIME, final_time)

    # 应用全局时间流速倍率
    return scale_duration(final_time, minimum=MIN_TRAVEL_TIME)
