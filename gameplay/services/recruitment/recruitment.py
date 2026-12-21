"""
护院募兵服务模块

提供护院招募相关功能：
- 加载兵种募兵配置
- 检查募兵条件（科技等级、装备、家丁）
- 开始募兵（消耗装备和家丁）
- 完成募兵（生成护院）
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from core.exceptions import TroopCapacityFullError, TroopRecruitmentAlreadyInProgressError, TroopRecruitmentError
from core.utils import safe_non_negative_int, safe_positive_int
from core.utils.time_scale import scale_duration

from ...constants import BuildingKeys
from ...models import Manor, TroopRecruitment
from ..manor.troop_capacity import (
    MANOR_TROOP_CAPACITY,
    ensure_manor_troop_capacity_locked,
    get_manor_troop_remaining_space,
)
from ..technology import get_player_technology_level, get_technology_template
from .lifecycle import apply_troop_recruitment_result_locked, finalize_troop_recruitment
from .lifecycle import schedule_recruitment_completion as _schedule_recruitment_completion
from .queries import get_active_recruitments, get_player_troops, refresh_troop_recruitments
from .templates import (
    DEFAULT_TROOP_RECRUITMENT_BASE_DURATION,
    clear_troop_cache,
    get_recruit_config,
    get_troop_template,
    load_troop_templates,
)

logger = logging.getLogger(__name__)
TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY = 10
GUILD_ONLY_RECRUITMENT_ERROR = "该护院由帮会统一训练，请在帮会仓库使用贡献度兑换"
__all__ = [
    "calculate_recruitment_duration",
    "check_recruitment_requirements",
    "clear_troop_cache",
    "finalize_troop_recruitment",
    "get_active_recruitments",
    "get_player_troops",
    "get_recruit_config",
    "get_recruitment_options",
    "get_troop_template",
    "has_active_recruitment",
    "load_troop_templates",
    "quote_troop_recruitment",
    "recruit_troops_locked",
    "refresh_troop_recruitments",
    "start_troop_recruitment",
    "TroopRecruitmentQuote",
]


@dataclass(frozen=True, slots=True)
class TroopRecruitmentQuote:
    manor_id: int
    troop_key: str
    troop_name: str
    quantity: int
    equipment_costs: tuple[tuple[str, int], ...]
    equipment_stock: tuple[tuple[str, int], ...]
    retainer_cost: int
    retainer_count: int
    tech_key: str | None
    tech_level_required: int
    tech_level: int
    max_quantity: int
    training_ground_level: int
    ancestral_hall_level: int
    base_duration: int
    actual_duration: int
    source: str = "recruitment"
    virtual_silver_cost: int = 0
    virtual_grain_cost: int = 0

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "manor_id": self.manor_id,
            "troop_key": self.troop_key,
            "troop_name": self.troop_name,
            "quantity": self.quantity,
            "equipment_costs": dict(self.equipment_costs),
            "equipment_stock": dict(self.equipment_stock),
            "retainer_cost": self.retainer_cost,
            "retainer_count": self.retainer_count,
            "tech_key": self.tech_key,
            "tech_level_required": self.tech_level_required,
            "tech_level": self.tech_level,
            "max_quantity": self.max_quantity,
            "training_ground_level": self.training_ground_level,
            "ancestral_hall_level": self.ancestral_hall_level,
            "base_duration": self.base_duration,
            "actual_duration": self.actual_duration,
        }
        if self.source != "recruitment":
            payload.update(
                {
                    "source": self.source,
                    "virtual_grain_cost": self.virtual_grain_cost,
                    "virtual_silver_cost": self.virtual_silver_cost,
                }
            )
        return payload


def calculate_recruitment_duration(base_duration: int, manor: Manor) -> int:
    """
    计算实际募兵时间。

    应用两种加成：
    1. 练功场加成：速度倍率（2级起每级约+5.56%，10级满级提升50%）
    2. 祠堂加成：速度倍率（5级满级提升120%，每级30%）

    计算公式：实际时间 = 基础时间 / (练功场倍率 × 祠堂倍率)

    Args:
        base_duration: 基础时间（秒）
        manor: 庄园实例

    Returns:
        实际募兵时间（秒）
    """
    # 练功场加成（速度倍率）
    training_multiplier = manor.guard_training_speed_multiplier

    # 祠堂加成（速度倍率）
    citang_multiplier = manor.citang_recruitment_speed_multiplier

    # 综合速度倍率
    total_multiplier = training_multiplier * citang_multiplier

    duration = max(1, int(base_duration / total_multiplier))
    return scale_duration(duration, minimum=1)


def has_active_recruitment(manor: Manor) -> bool:
    """
    检查是否有正在进行的募兵。

    Args:
        manor: 庄园实例

    Returns:
        是否有募兵中的任务
    """
    return manor.troop_recruitments.filter(status=TroopRecruitment.Status.RECRUITING).exists()


def get_max_recruit_quantity(
    manor: Manor,
    troop_key: str,
    recruit_config: Optional[Dict[str, Any]] = None,
    tech_level: Optional[int] = None,
) -> int:
    """
    获取单次最大募兵数量。

    规则：
    - 帮会专属兵种：按帮会科技等级乘以配置的单级招募上限；
    - 有造兵术科技时：按 `tech_level * effect_per_level` 计算；
    - 无科技要求（如探子）或配置缺失时：使用默认上限。
    """
    config = recruit_config if isinstance(recruit_config, dict) else get_recruit_config(troop_key)
    if not config:
        return TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY

    guild_tech_key = str(config.get("guild_tech_key") or "").strip()
    if guild_tech_key:
        resolved_tech_level = (
            safe_non_negative_int(tech_level)
            if tech_level is not None
            else _get_guild_technology_level(manor, guild_tech_key)
        )
        if resolved_tech_level <= 0:
            return TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY
        quantity_per_level = safe_positive_int(
            config.get("max_quantity_per_level"), TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY
        )
        return max(1, resolved_tech_level * quantity_per_level)

    tech_key = str(config.get("tech_key") or "").strip()
    if not tech_key:
        return TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY

    resolved_tech_level = (
        safe_non_negative_int(tech_level)
        if tech_level is not None
        else max(0, get_player_technology_level(manor, tech_key))
    )
    if resolved_tech_level <= 0:
        return TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY

    tech_template = get_technology_template(tech_key) or {}
    effect_per_level = safe_positive_int(
        tech_template.get("effect_per_level"),
        TROOP_RECRUITMENT_DEFAULT_MAX_QUANTITY,
    )
    return max(1, resolved_tech_level * effect_per_level)


def check_recruitment_requirements(
    manor: Manor,
    troop_key: str,
    quantity: int = 1,
) -> Dict[str, Any]:
    """
    检查募兵条件是否满足。

    Args:
        manor: 庄园实例
        troop_key: 兵种标识
        quantity: 募兵数量

    Returns:
        {
            "can_recruit": bool,
            "errors": list[str],
            "tech_satisfied": bool,
            "equipment_satisfied": bool,
            "retainer_satisfied": bool,
            "equipment_status": dict,  # {item_key: {"required": int, "have": int, "satisfied": bool}}
        }
    """
    result: Dict[str, Any] = {
        "can_recruit": False,
        "errors": [],
        "tech_satisfied": False,
        "equipment_satisfied": False,
        "retainer_satisfied": False,
        "capacity_satisfied": False,
        "equipment_status": {},
    }

    troop = get_troop_template(troop_key)
    if not troop:
        result["errors"].append("无效的兵种类型")
        return result

    recruit_config = troop.get("recruit")
    if not recruit_config:
        result["errors"].append("该兵种不可募兵")
        return result
    if recruit_config.get("guild_only"):
        result["errors"].append(GUILD_ONLY_RECRUITMENT_ERROR)
        return result

    # 检查科技等级
    tech_key = str(recruit_config.get("tech_key") or "").strip()
    guild_tech_key = str(recruit_config.get("guild_tech_key") or "").strip()
    required_tech_key = guild_tech_key or tech_key
    tech_level_required = recruit_config.get("tech_level", 0)

    if required_tech_key:
        required_tech_level = (
            _get_guild_technology_level(manor, guild_tech_key)
            if guild_tech_key
            else get_player_technology_level(manor, tech_key)
        )
        if required_tech_level >= tech_level_required:
            result["tech_satisfied"] = True
        else:
            tech_prefix = "帮会科技" if guild_tech_key else "个人科技"
            result["errors"].append(
                f"需要{tech_prefix}「{_get_tech_name(required_tech_key)}」达到 {tech_level_required} 级"
            )
    else:
        result["tech_satisfied"] = True

    # 检查装备 - 优化：批量预加载 ItemTemplate，避免 N+1 查询
    equipment_list = recruit_config.get("equipment", [])
    all_equipment_satisfied = True

    # 批量加载所有需要的 ItemTemplate
    from ...models import ItemTemplate

    item_templates = {t.key: t for t in ItemTemplate.objects.filter(key__in=equipment_list)}

    equipment_quantities = _batch_get_item_quantities(manor, set(equipment_list))
    for item_key in equipment_list:
        required = quantity
        have = equipment_quantities.get(item_key, 0)
        satisfied = have >= required

        result["equipment_status"][item_key] = {
            "required": required,
            "have": have,
            "satisfied": satisfied,
        }

        if not satisfied:
            all_equipment_satisfied = False
            item = item_templates.get(item_key)
            if item:
                result["errors"].append(
                    f"{item.name}不足（需非绑定 {required} 件，当前可用 {have} 件；绑定装备不可用于募兵）"
                )
            else:
                result["errors"].append("所需装备不足")

    result["equipment_satisfied"] = all_equipment_satisfied

    # 检查家丁
    retainer_cost = recruit_config.get("retainer_cost", 1) * quantity
    if manor.retainer_count >= retainer_cost:
        result["retainer_satisfied"] = True
    else:
        result["errors"].append(f"家丁不足（需要{retainer_cost}，拥有{manor.retainer_count}）")

    remaining_space = get_manor_troop_remaining_space(manor)
    if remaining_space >= quantity:
        result["capacity_satisfied"] = True
    else:
        result["errors"].append(
            f"庄园内护院容量不足（剩余{remaining_space}，需要{quantity}，上限{MANOR_TROOP_CAPACITY}）"
        )

    # 综合判断
    result["can_recruit"] = (
        result["tech_satisfied"]
        and result["equipment_satisfied"]
        and result["retainer_satisfied"]
        and result["capacity_satisfied"]
    )

    return result


def _get_tech_name(tech_key: str) -> str:
    """获取科技名称。"""
    from guilds.technology_tree import TECHNOLOGY_NODE_BY_KEY

    guild_node = TECHNOLOGY_NODE_BY_KEY.get(tech_key)
    if guild_node:
        return str(guild_node.get("name") or "未知科技")

    from ..technology import get_technology_template

    template = get_technology_template(tech_key)
    return template["name"] if template else "未知科技"


def get_recruitment_options(manor: Manor) -> List[Dict[str, Any]]:
    """
    获取募兵选项列表。

    Args:
        manor: 庄园实例

    Returns:
        募兵选项列表

    优化说明：
    - 批量预加载所有 ItemTemplate，避免 N+1 查询
    - 批量预加载玩家科技等级，减少重复查询
    - 批量预加载玩家物品数量，减少重复查询
    """
    from ...models import ItemTemplate

    data = load_troop_templates()
    troops = [troop for troop in data.get("troops", []) if not (troop.get("recruit") or {}).get("guild_only")]
    is_recruiting = has_active_recruitment(manor)

    # 收集所有需要的 item_key 和 tech_key，用于批量查询
    all_item_keys: set[str] = set()
    all_tech_keys: set[str] = set()
    all_guild_tech_keys: set[str] = set()
    for troop in troops:
        recruit_config = troop.get("recruit")
        if not recruit_config:
            continue
        all_item_keys.update(recruit_config.get("equipment", []))
        tech_key = recruit_config.get("tech_key")
        if tech_key:
            all_tech_keys.add(tech_key)
        guild_tech_key = recruit_config.get("guild_tech_key")
        if guild_tech_key:
            all_guild_tech_keys.add(guild_tech_key)

    # 批量加载 ItemTemplate
    item_templates = {t.key: t for t in ItemTemplate.objects.filter(key__in=all_item_keys)}

    # 批量加载玩家物品数量
    item_quantities = _batch_get_item_quantities(manor, all_item_keys)

    # 批量加载玩家科技等级
    tech_levels = _batch_get_tech_levels(manor, all_tech_keys)
    guild_tech_levels = _batch_get_guild_tech_levels(manor, all_guild_tech_keys)
    capacity_remaining = get_manor_troop_remaining_space(manor)

    options = []
    for troop in troops:
        recruit_config = troop.get("recruit")
        if not recruit_config:
            continue

        troop_key = troop["key"]
        personal_tech_key = recruit_config.get("tech_key")
        guild_tech_key = recruit_config.get("guild_tech_key")
        tech_key = guild_tech_key or personal_tech_key
        tech_level_required = recruit_config.get("tech_level", 0)

        # 获取科技等级（从缓存的批量查询结果）
        if tech_key:
            player_tech_level = guild_tech_levels.get(tech_key, 0) if guild_tech_key else tech_levels.get(tech_key, 0)
            is_unlocked = player_tech_level >= tech_level_required
        else:
            player_tech_level = 0
            is_unlocked = True

        max_quantity = get_max_recruit_quantity(
            manor,
            troop_key,
            recruit_config,
            tech_level=player_tech_level if tech_key else None,
        )
        max_quantity = min(max_quantity, capacity_remaining)

        # 计算时间
        base_duration = recruit_config.get("base_duration", DEFAULT_TROOP_RECRUITMENT_BASE_DURATION)
        actual_duration = calculate_recruitment_duration(base_duration, manor)

        # 检查装备状态（从缓存的批量查询结果）
        equipment_list = recruit_config.get("equipment", [])
        equipment_status = []
        equipment_satisfied = True

        for item_key in equipment_list:
            have = item_quantities.get(item_key, 0)
            item = item_templates.get(item_key)
            item_name = item.name if item else "未知装备"

            equipment_status.append(
                {
                    "key": item_key,
                    "name": item_name,
                    "required": 1,
                    "have": have,
                    "satisfied": have >= 1,
                }
            )
            if have < 1:
                equipment_satisfied = False

        # 检查家丁
        retainer_cost = recruit_config.get("retainer_cost", 1)
        retainer_satisfied = manor.retainer_count >= retainer_cost
        capacity_satisfied = capacity_remaining >= 1
        resources_satisfied = equipment_satisfied and retainer_satisfied

        options.append(
            {
                "key": troop_key,
                "name": troop["name"],
                "description": troop.get("description", ""),
                "base_attack": troop.get("base_attack", 0),
                "base_defense": troop.get("base_defense", 0),
                "base_hp": troop.get("base_hp", 0),
                "speed_bonus": troop.get("speed_bonus", 0),
                "avatar": troop.get("avatar", ""),
                "tech_key": tech_key,
                "tech_name": _get_tech_name(tech_key) if tech_key else None,
                "tech_level_required": tech_level_required,
                "player_tech_level": player_tech_level,
                "is_unlocked": is_unlocked,
                "equipment": equipment_status,
                "retainer_cost": retainer_cost,
                "retainer_satisfied": retainer_satisfied,
                "capacity_satisfied": capacity_satisfied,
                "capacity_remaining": capacity_remaining,
                "base_duration": base_duration,
                "actual_duration": actual_duration,
                "max_quantity": max_quantity,
                "can_afford": resources_satisfied and capacity_satisfied,
                "is_recruiting": is_recruiting,
            }
        )

    return options


def _batch_get_item_quantities(manor: Manor, item_keys: set[str]) -> Dict[str, int]:
    """
    批量获取可用于募兵的非绑定装备数量。

    Args:
        manor: 庄园实例
        item_keys: 物品 key 集合

    Returns:
        {item_key: quantity} 字典
    """
    if not item_keys:
        return {}

    from ...models import InventoryItem

    items = InventoryItem.objects.filter(
        manor=manor,
        template__key__in=item_keys,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    ).select_related("template")

    result: Dict[str, int] = {}
    for item in items:
        key = item.template.key
        result[key] = result.get(key, 0) + item.unbound_quantity

    return result


def _batch_get_tech_levels(manor: Manor, tech_keys: set[str]) -> Dict[str, int]:
    """
    批量获取玩家科技等级。

    Args:
        manor: 庄园实例
        tech_keys: 科技 key 集合

    Returns:
        {tech_key: level} 字典
    """
    if not tech_keys:
        return {}

    from ...models import PlayerTechnology

    techs = PlayerTechnology.objects.filter(
        manor=manor,
        tech_key__in=tech_keys,
    )

    return {t.tech_key: t.level for t in techs}


def _get_guild_technology_level(manor: Manor, tech_key: str) -> int:
    levels = _batch_get_guild_tech_levels(manor, {tech_key})
    return levels.get(tech_key, 0)


def _batch_get_guild_tech_levels(manor: Manor, tech_keys: set[str]) -> Dict[str, int]:
    if not tech_keys or not getattr(manor, "user_id", None):
        return {}

    from guilds.models import GuildMember, GuildTechnology

    guild_id = (
        GuildMember.objects.filter(
            user_id=manor.user_id,
            is_active=True,
            guild__is_active=True,
        )
        .values_list("guild_id", flat=True)
        .first()
    )
    if guild_id is None:
        return {}
    return {
        key: int(level)
        for key, level in GuildTechnology.objects.filter(guild_id=guild_id, tech_key__in=tech_keys).values_list(
            "tech_key", "level"
        )
    }


def _validate_start_recruitment_inputs(manor: Manor, troop_key: str, quantity: int) -> dict:
    if quantity < 1:
        raise TroopRecruitmentError("募兵数量至少为1")
    if has_active_recruitment(manor):
        raise TroopRecruitmentAlreadyInProgressError()
    if manor.get_building_level(BuildingKeys.LIANGGONG_CHANG) < 1:
        raise TroopRecruitmentError("练功场等级不足，需要1级以上")

    troop = get_troop_template(troop_key)
    if not troop:
        raise TroopRecruitmentError("无效的兵种类型")
    recruit_config = troop.get("recruit")
    if not recruit_config:
        raise TroopRecruitmentError("该兵种不可募兵")
    if recruit_config.get("guild_only"):
        raise TroopRecruitmentError(GUILD_ONLY_RECRUITMENT_ERROR)

    max_quantity = get_max_recruit_quantity(manor, troop_key, recruit_config)
    if quantity > max_quantity:
        raise TroopRecruitmentError(f"造兵术等级限制，单次最多招募{max_quantity}人")

    check_result = check_recruitment_requirements(manor, troop_key, quantity)
    if not check_result["can_recruit"]:
        raise TroopRecruitmentError("、".join(check_result["errors"]))
    return troop


def _equipment_costs(equipment_list: list[str], quantity: int) -> tuple[tuple[str, int], ...]:
    costs: dict[str, int] = {}
    for item_key in equipment_list:
        costs[item_key] = costs.get(item_key, 0) + quantity
    return tuple(sorted(costs.items()))


def quote_troop_recruitment(
    manor: Manor,
    troop_key: str,
    quantity: int = 1,
) -> TroopRecruitmentQuote:
    """按当前正式规则生成募兵报价，不写入数据库。"""
    if not getattr(manor, "pk", None):
        raise AssertionError("quote_troop_recruitment requires a persisted manor")

    troop = _validate_start_recruitment_inputs(manor, troop_key, quantity)
    recruit_config = troop.get("recruit") or {}
    equipment_costs = _equipment_costs(recruit_config.get("equipment", []), quantity)
    equipment_stock = _batch_get_item_quantities(
        manor,
        {item_key for item_key, _cost in equipment_costs},
    )
    personal_tech_key = str(recruit_config.get("tech_key") or "").strip()
    guild_tech_key = str(recruit_config.get("guild_tech_key") or "").strip()
    tech_key = guild_tech_key or personal_tech_key or None
    if guild_tech_key:
        tech_level = _get_guild_technology_level(manor, guild_tech_key)
    elif personal_tech_key:
        tech_level = get_player_technology_level(manor, personal_tech_key)
    else:
        tech_level = 0
    base_duration = safe_positive_int(
        recruit_config.get("base_duration"),
        DEFAULT_TROOP_RECRUITMENT_BASE_DURATION,
    )
    actual_duration = calculate_recruitment_duration(base_duration, manor) * quantity
    retainer_cost = safe_positive_int(recruit_config.get("retainer_cost"), 1) * quantity

    from ...models import ItemTemplate

    equipment_template_names = (
        dict(ItemTemplate.objects.filter(key__in=[k for k, _ in equipment_costs]).values_list("key", "name"))
        if equipment_costs
        else {}
    )
    for item_key, required in equipment_costs:
        avail = safe_non_negative_int(equipment_stock.get(item_key, 0))
        if avail < required:
            item_name = equipment_template_names.get(item_key, "所需装备")
            raise TroopRecruitmentError(
                f"{item_name}不足（需非绑定 {required} 件，当前可用 {avail} 件；绑定装备不可用于募兵）",
                item_key=item_key,
            )
    if safe_non_negative_int(manor.retainer_count) < retainer_cost:
        raise TroopRecruitmentError(f"家丁不足，需要{retainer_cost}")

    return TroopRecruitmentQuote(
        manor_id=int(manor.pk),
        troop_key=troop_key,
        troop_name=str(troop["name"]),
        quantity=quantity,
        equipment_costs=equipment_costs,
        equipment_stock=tuple(
            (item_key, safe_non_negative_int(equipment_stock.get(item_key, 0))) for item_key, _cost in equipment_costs
        ),
        retainer_cost=retainer_cost,
        retainer_count=safe_non_negative_int(manor.retainer_count),
        tech_key=tech_key,
        tech_level_required=safe_non_negative_int(recruit_config.get("tech_level"), 0),
        tech_level=tech_level,
        max_quantity=get_max_recruit_quantity(
            manor,
            troop_key,
            recruit_config,
            tech_level=tech_level if tech_key else None,
        ),
        training_ground_level=manor.get_building_level(BuildingKeys.LIANGGONG_CHANG),
        ancestral_hall_level=manor.get_building_level(BuildingKeys.CITANG),
        base_duration=base_duration,
        actual_duration=actual_duration,
    )


def _consume_equipment_costs_for_recruitment(
    manor: Manor,
    equipment_costs: dict[str, int],
) -> Dict[str, int]:
    from ...models import InventoryItem

    if not equipment_costs:
        return {}

    from core.utils.db_locks import self_lock_targets

    locked_items = {
        item.template.key: item
        for item in InventoryItem.objects.select_for_update(of=self_lock_targets())
        .filter(
            manor=manor,
            template__key__in=equipment_costs,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .select_related("template")
        .order_by("id")
    }

    to_update: list[InventoryItem] = []
    delete_ids: list[int] = []

    for item_key, required in equipment_costs.items():
        item = locked_items.get(item_key)
        avail = item.unbound_quantity if item else 0
        if not item or avail < required:
            item_name = item.template.name if item else "所需装备"
            raise TroopRecruitmentError(
                f"{item_name}不足（需非绑定 {required} 件，当前可用 {avail} 件；绑定装备不可用于募兵）",
                item_key=item_key,
            )
        item.quantity -= required
        if item.quantity <= 0:
            delete_ids.append(item.id)
        else:
            to_update.append(item)

    if delete_ids:
        InventoryItem.objects.filter(id__in=delete_ids).delete()
    if to_update:
        InventoryItem.objects.bulk_update(to_update, ["quantity"])

    from ..inventory.core import schedule_warehouse_gear_options_cache_clear

    schedule_warehouse_gear_options_cache_clear(
        manor.pk,
        (item.template.effect_type for item in locked_items.values()),
    )

    return equipment_costs


def _consume_equipment_for_recruitment(
    manor: Manor,
    equipment_list: list[str],
    quantity: int,
) -> Dict[str, int]:
    return _consume_equipment_costs_for_recruitment(
        manor,
        dict(_equipment_costs(equipment_list, quantity)),
    )


def _consume_retainers_for_recruitment(manor: Manor, retainer_cost: int) -> None:
    available_retainers = safe_non_negative_int(getattr(manor, "retainer_count", 0))
    if available_retainers < retainer_cost:
        raise TroopRecruitmentError(f"家丁不足，需要{retainer_cost}")

    updated = Manor.objects.filter(pk=manor.pk, retainer_count__gte=retainer_cost).update(
        retainer_count=F("retainer_count") - retainer_cost
    )
    if updated != 1:
        raise TroopRecruitmentError(f"家丁不足，需要{retainer_cost}")

    manor.refresh_from_db(fields=["retainer_count"])


def _lock_manor_for_recruitment(manor: Manor) -> Manor:
    return Manor.objects.select_for_update().get(pk=manor.pk)


def _ensure_no_active_recruitment_locked(manor: Manor) -> None:
    if TroopRecruitment.objects.filter(manor=manor, status=TroopRecruitment.Status.RECRUITING).exists():
        raise TroopRecruitmentAlreadyInProgressError()


def _create_troop_recruitment_record(
    manor: Manor,
    troop: Dict[str, Any],
    troop_key: str,
    quantity: int,
    equipment_costs: Dict[str, int],
    retainer_cost: int,
    base_duration: int,
    *,
    now: datetime | None = None,
    complete_at: datetime | None = None,
) -> tuple[TroopRecruitment, int]:
    current_time = now or timezone.now()
    actual_duration = calculate_recruitment_duration(base_duration, manor) * quantity
    recruitment = TroopRecruitment.objects.create(
        manor=manor,
        troop_key=troop_key,
        troop_name=troop["name"],
        quantity=quantity,
        equipment_costs=equipment_costs,
        retainer_cost=retainer_cost,
        base_duration=base_duration,
        actual_duration=actual_duration,
        complete_at=complete_at or current_time + timedelta(seconds=actual_duration),
    )
    return recruitment, actual_duration


def _assert_current_recruitment_quote(
    manor: Manor,
    expected_quote: TroopRecruitmentQuote,
) -> TroopRecruitmentQuote:
    if not isinstance(expected_quote, TroopRecruitmentQuote):
        raise TypeError("expected_quote must be TroopRecruitmentQuote")
    if expected_quote.manor_id != manor.pk:
        raise TroopRecruitmentError("募兵报价不属于该庄园")
    _ensure_no_active_recruitment_locked(manor)
    current_quote = quote_troop_recruitment(
        manor,
        expected_quote.troop_key,
        expected_quote.quantity,
    )
    try:
        ensure_manor_troop_capacity_locked(manor, current_quote.quantity)
    except TroopCapacityFullError as exc:
        raise TroopRecruitmentError(str(exc)) from exc
    if current_quote != expected_quote:
        raise TroopRecruitmentError("募兵报价已失效，请重试")
    return current_quote


def _consume_recruitment_quote_locked(
    manor: Manor,
    quote: TroopRecruitmentQuote,
) -> Dict[str, int]:
    equipment_costs = _consume_equipment_costs_for_recruitment(
        manor,
        dict(quote.equipment_costs),
    )
    if tuple(sorted(equipment_costs.items())) != quote.equipment_costs:
        raise TroopRecruitmentError("募兵报价已失效，请重试")
    _consume_retainers_for_recruitment(manor, quote.retainer_cost)
    return equipment_costs


def recruit_troops_locked(
    manor: Manor,
    expected_quote: TroopRecruitmentQuote,
    *,
    now: datetime | None = None,
) -> TroopRecruitment:
    """在调用方已锁 Manor 的事务内同步完成募兵并保留审计记录。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("recruit_troops_locked must be called inside transaction.atomic()")

    quote = _assert_current_recruitment_quote(manor, expected_quote)
    equipment_costs = _consume_recruitment_quote_locked(manor, quote)
    current_time = now or timezone.now()
    try:
        recruitment, _actual_duration = _create_troop_recruitment_record(
            manor,
            {"name": quote.troop_name},
            quote.troop_key,
            quote.quantity,
            equipment_costs,
            quote.retainer_cost,
            quote.base_duration,
            now=current_time,
            complete_at=current_time,
        )
    except IntegrityError:
        raise TroopRecruitmentAlreadyInProgressError()
    apply_troop_recruitment_result_locked(
        recruitment,
        now=current_time,
        require_due=True,
    )
    return recruitment


def start_troop_recruitment(
    manor: Manor,
    troop_key: str,
    quantity: int = 1,
) -> TroopRecruitment:
    """
    开始募兵。

    Args:
        manor: 庄园实例
        troop_key: 兵种标识
        quantity: 募兵数量

    Returns:
        TroopRecruitment 实例

    Raises:
        TroopRecruitmentError: 参数错误、条件不满足或已有募兵进行中
    """
    expected_quote = quote_troop_recruitment(manor, troop_key, quantity)

    with transaction.atomic():
        locked_manor = _lock_manor_for_recruitment(manor)
        quote = _assert_current_recruitment_quote(locked_manor, expected_quote)
        equipment_costs = _consume_recruitment_quote_locked(locked_manor, quote)
        try:
            recruitment, actual_duration = _create_troop_recruitment_record(
                locked_manor,
                {"name": quote.troop_name},
                quote.troop_key,
                quote.quantity,
                equipment_costs,
                quote.retainer_cost,
                quote.base_duration,
            )
        except IntegrityError:
            raise TroopRecruitmentAlreadyInProgressError()
        _schedule_recruitment_completion(recruitment, actual_duration)

    return recruitment
