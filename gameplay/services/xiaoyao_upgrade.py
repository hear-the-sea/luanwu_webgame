"""逍遥山庄满级突破（逍遥卡）升级服务。

规则：
- 逍遥山庄常规升级上限仍为 10 级；
- 当逍遥山庄已达 10 级（且当前未处于常规升级队列中）时，可使用仓库内的「逍遥卡」立即提升 1 级；
- 每次使用逍遥卡提升 1 级后，下一次升级所需的逍遥卡数量 +1：
  10→11 级需 1 张，11→12 级需 2 张，12→13 级需 3 张，依此类推（无等级上限）；
- 升级即时生效，每升 1 级增加 1 处归闲居所，优先消耗仓库中的绑定逍遥卡。
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from core.exceptions import GameError
from core.utils.db_locks import self_lock_targets
from gameplay.constants import BUILDING_MAX_LEVELS, BuildingKeys
from gameplay.models import Building, Manor
from gameplay.services.inventory.core import consume_inventory_item_for_manor_locked, get_item_quantity
from gameplay.services.manor.core import _schedule_building_cache_invalidation

XIAOYAO_CARD_ITEM_KEY = "xiaoyao_card"
XIAOYAO_CARD_MIN_BUILDING_LEVEL = int(BUILDING_MAX_LEVELS[BuildingKeys.XIAOYAO_SHANZHUANG])


def calculate_xiaoyao_card_upgrade_cost(current_level: int) -> int:
    """根据当前逍遥山庄等级计算升至下一级所需的逍遥卡张数。"""
    if isinstance(current_level, bool) or not isinstance(current_level, int):
        raise GameError("逍遥山庄等级参数无效")
    if current_level < XIAOYAO_CARD_MIN_BUILDING_LEVEL:
        raise GameError(f"逍遥山庄需先升至满级 {XIAOYAO_CARD_MIN_BUILDING_LEVEL} 级后，方可使用逍遥卡继续升级")
    return current_level - XIAOYAO_CARD_MIN_BUILDING_LEVEL + 1


def get_xiaoyao_card_upgrade_state(
    manor: Manor,
    *,
    building: Building | None = None,
) -> dict[str, Any]:
    """返回建筑页与逍遥山庄页通用的逍遥卡突破升级状态。"""
    if not getattr(manor, "pk", None):
        return {
            "item_key": XIAOYAO_CARD_ITEM_KEY,
            "building_id": None,
            "current_level": 0,
            "next_level": 1,
            "min_level": XIAOYAO_CARD_MIN_BUILDING_LEVEL,
            "is_upgrading": False,
            "is_unlocked": False,
            "is_beyond_base_max": False,
            "required_cards": 1,
            "next_required_cards": 2,
            "owned_cards": 0,
            "missing_cards": 1,
            "can_upgrade": False,
        }

    xiaoyao_building = building
    if xiaoyao_building is None:
        xiaoyao_building = (
            manor.buildings.select_related("building_type")
            .filter(building_type__key=BuildingKeys.XIAOYAO_SHANZHUANG)
            .first()
        )

    current_level = int(xiaoyao_building.level) if xiaoyao_building is not None else 0
    is_upgrading = bool(xiaoyao_building.is_upgrading) if xiaoyao_building is not None else False
    is_unlocked = current_level >= XIAOYAO_CARD_MIN_BUILDING_LEVEL
    required_cards = calculate_xiaoyao_card_upgrade_cost(current_level) if is_unlocked else 1
    next_required_cards = calculate_xiaoyao_card_upgrade_cost(current_level + 1) if is_unlocked else 2
    owned_cards = max(0, int(get_item_quantity(manor, XIAOYAO_CARD_ITEM_KEY)))
    missing_cards = max(0, required_cards - owned_cards)

    return {
        "item_key": XIAOYAO_CARD_ITEM_KEY,
        "building_id": getattr(xiaoyao_building, "pk", None),
        "current_level": current_level,
        "next_level": current_level + 1,
        "min_level": XIAOYAO_CARD_MIN_BUILDING_LEVEL,
        "is_upgrading": is_upgrading,
        "is_unlocked": is_unlocked,
        "is_beyond_base_max": current_level > XIAOYAO_CARD_MIN_BUILDING_LEVEL,
        "required_cards": required_cards,
        "next_required_cards": next_required_cards,
        "owned_cards": owned_cards,
        "missing_cards": missing_cards,
        "can_upgrade": is_unlocked and not is_upgrading and owned_cards >= required_cards,
    }


@transaction.atomic
def upgrade_xiaoyao_with_cards(manor: Manor) -> dict[str, Any]:
    """消耗仓库中的逍遥卡，立即将满 10 级的逍遥山庄提升 1 级。

    锁顺序：Manor -> Building -> InventoryItem，与建筑升级加速保持一致，避免并发死锁。
    """
    if not getattr(manor, "pk", None):
        raise GameError("庄园不存在")

    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    locked_building = (
        Building.objects.select_for_update(of=self_lock_targets())
        .select_related("building_type")
        .filter(manor=locked_manor, building_type__key=BuildingKeys.XIAOYAO_SHANZHUANG)
        .first()
    )
    if locked_building is None:
        raise GameError("未找到逍遥山庄建筑")
    if locked_building.is_upgrading:
        raise GameError("逍遥山庄正在常规升级中，请等待升级完成后再使用逍遥卡")

    previous_level = int(locked_building.level)
    required_cards = calculate_xiaoyao_card_upgrade_cost(previous_level)

    # 优先消耗仓库中的绑定逍遥卡，库存不足自动抛出 InsufficientStockError 并回滚事务。
    consume_inventory_item_for_manor_locked(
        locked_manor,
        XIAOYAO_CARD_ITEM_KEY,
        required_cards,
        allow_bound=True,
    )

    new_level = previous_level + 1
    locked_building.level = new_level
    locked_building.save(update_fields=["level"])

    _schedule_building_cache_invalidation(locked_manor)
    manor.invalidate_building_cache()

    next_required_cards = calculate_xiaoyao_card_upgrade_cost(new_level)
    return {
        "previous_level": previous_level,
        "new_level": new_level,
        "cards_consumed": required_cards,
        "next_required_cards": next_required_cards,
        "capacity": new_level,
        "message": (
            f"已消耗 {required_cards} 张逍遥卡，逍遥山庄升至 {new_level} 级"
            f"（归闲居所增至 {new_level} 处，下次升级需 {next_required_cards} 张逍遥卡）"
        ),
    }
