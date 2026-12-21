"""
庄园迁移服务

提供庄园迁移、冷却状态查询、迁城令消耗与坐标生成等功能。
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from typing import Any, Optional, Tuple

from django.db import IntegrityError, transaction
from django.utils import timezone

from core.exceptions import GameError, RelocationError
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)

from ...constants import REGION_CHOICES, REGION_DICT, PVPConstants
from ...models import InventoryItem, ItemTemplate, Manor, Message
from ..manor.coordinates import is_occupied_manor_location_conflict
from .combat.travel import get_active_raid_count, get_incoming_raids

logger = logging.getLogger(__name__)

RELOCATION_ORDER_ITEM_KEY = "relocation_order"
RELOCATION_ORDER_COST = 1
RELOCATION_COOLDOWN_DAYS = PVPConstants.RELOCATION_COOLDOWN_DAYS
RELOCATION_COORDINATE_RETRY_LIMIT = 5
_RELOCATION_MESSAGE_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    GameError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


class _RelocationCoordinateConflict(Exception):
    """坐标唯一约束冲突；外层事务回滚后可重新选点。"""


def get_relocation_cost(manor: Manor) -> int:
    """获取庄园迁移所需的迁城令数量（固定 1 个）。"""
    del manor
    return RELOCATION_ORDER_COST


def get_relocation_order_count(manor: Manor) -> int:
    """获取庄园仓库内持有的迁城令数量。"""
    manor_id = getattr(manor, "pk", None)
    if not manor_id:
        return 0
    item = (
        InventoryItem.objects.filter(
            manor_id=manor_id,
            template__key=RELOCATION_ORDER_ITEM_KEY,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .only("quantity")
        .first()
    )
    return int(item.quantity) if item else 0


def get_relocation_cooldown_ends_at(manor: Manor, *, now: datetime | None = None) -> datetime | None:
    """返回迁城冷却结束时间；未在冷却中时返回 None。"""
    if not manor.last_relocation_at:
        return None
    current_time = now or timezone.now()
    cooldown_end = manor.last_relocation_at + timedelta(days=PVPConstants.RELOCATION_COOLDOWN_DAYS)
    if cooldown_end > current_time:
        return cooldown_end
    return None


def get_relocation_block_reason(manor: Manor, *, now: datetime | None = None) -> str | None:
    """返回当前阻止迁城的首个原因；可迁城时返回 None。"""
    current_time = now or timezone.now()
    if manor.newbie_protection_until and manor.newbie_protection_until > current_time:
        return "新手保护期内无法迁移"
    cooldown_end = get_relocation_cooldown_ends_at(manor, now=current_time)
    if cooldown_end is not None:
        return "迁移冷却中，请稍后再试"

    if get_active_raid_count(manor) > 0:
        return "有出征中的队伍，无法迁移"

    from ...models import ScoutRecord
    from ..expedition_limits import ACTIVE_SCOUT_STATUSES

    if ScoutRecord.objects.filter(attacker=manor, status__in=ACTIVE_SCOUT_STATUSES).exists():
        return "有探子正在侦察中，无法迁移"

    if get_incoming_raids(manor):
        return "有敌军来袭，无法迁移"

    return None


def get_relocation_status(manor: Manor, *, now: datetime | None = None) -> dict[str, Any]:
    """构建设置页面所需的庄园迁城状态上下文。"""
    current_time = now or timezone.now()
    order_count = get_relocation_order_count(manor)
    cooldown_ends_at = get_relocation_cooldown_ends_at(manor, now=current_time)
    block_reason = get_relocation_block_reason(manor, now=current_time)
    return {
        "relocation_order_count": order_count,
        "relocation_cost": RELOCATION_ORDER_COST,
        "relocation_cooldown_days": PVPConstants.RELOCATION_COOLDOWN_DAYS,
        "relocation_cooldown_ends_at": cooldown_ends_at,
        "relocation_block_reason": block_reason,
        "can_relocate_now": order_count >= RELOCATION_ORDER_COST and block_reason is None,
        "relocation_regions": REGION_CHOICES,
    }


def _validate_relocation_state(manor: Manor, *, now: datetime | None = None) -> None:
    reason = get_relocation_block_reason(manor, now=now)
    if reason:
        raise RelocationError(reason)


def _consume_relocation_order_locked(locked_manor: Manor) -> None:
    relocation_order = ItemTemplate.objects.filter(key=RELOCATION_ORDER_ITEM_KEY).first()
    if relocation_order is None:
        logger.error("Relocation order item template missing: key=%s", RELOCATION_ORDER_ITEM_KEY)
        raise RelocationError("迁城令暂不可用，请稍后重试或联系客服")

    inventory_item = (
        InventoryItem.objects.select_for_update()
        .filter(
            manor=locked_manor,
            template=relocation_order,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity__gt=0,
        )
        .first()
    )
    if inventory_item is None or inventory_item.quantity < RELOCATION_ORDER_COST:
        raise RelocationError("你没有迁城令，请前往乱舞商城购买")

    from gameplay.services.inventory.core import consume_inventory_item_locked

    consume_inventory_item_locked(inventory_item, RELOCATION_ORDER_COST)


def relocate_manor(manor: Manor, new_region: str, *, consume_item: bool = True) -> Tuple[int, int]:
    """
    消耗 1 个迁城令将庄园迁移到新地区，迁移后进入 7 天冷却。

    Args:
        manor: 庄园
        new_region: 新地区编码
        consume_item: 是否消耗仓库中的迁城令（默认 True）

    Returns:
        (新X坐标, 新Y坐标)

    Raises:
        RelocationError: 无法迁移时
    """
    normalized_region = str(new_region or "").strip()
    if normalized_region not in REGION_DICT:
        raise RelocationError("无效的地区")

    # 锁外预检快速拒绝明显不合法的请求；权威校验在行锁内二次执行以防 TOCTOU
    _validate_relocation_state(manor)

    last_coordinate_conflict: IntegrityError | None = None
    for _attempt in range(RELOCATION_COORDINATE_RETRY_LIMIT):
        try:
            with transaction.atomic():
                # 严格遵守全仓库统一锁序：Manor -> InventoryItem
                locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
                current_time = timezone.now()
                _validate_relocation_state(locked_manor, now=current_time)
                if consume_item:
                    _consume_relocation_order_locked(locked_manor)

                old_region = locked_manor.region
                old_x = locked_manor.coordinate_x
                old_y = locked_manor.coordinate_y
                excluded_coordinates = {(old_x, old_y)} if normalized_region == old_region else None
                new_x, new_y = _generate_unique_coordinate(
                    normalized_region,
                    exclude_manor_id=locked_manor.pk,
                    excluded_coordinates=excluded_coordinates,
                )
                locked_manor.region = normalized_region
                locked_manor.coordinate_x = new_x
                locked_manor.coordinate_y = new_y
                locked_manor.last_relocation_at = current_time
                try:
                    locked_manor.save(update_fields=["region", "coordinate_x", "coordinate_y", "last_relocation_at"])
                except IntegrityError as exc:
                    if not is_occupied_manor_location_conflict(exc):
                        raise
                    last_coordinate_conflict = exc
                    raise _RelocationCoordinateConflict from exc

                manor_id = int(locked_manor.pk)
                old_region_name = REGION_DICT.get(old_region, old_region)
                new_region_name = REGION_DICT.get(normalized_region, normalized_region)

                def _send_relocation_message() -> None:
                    from gameplay.services.utils.messages import create_message

                    try:
                        target_manor = Manor.objects.filter(pk=manor_id).first()
                        if target_manor is None:
                            return
                        create_message(
                            manor=target_manor,
                            kind=Message.Kind.SYSTEM,
                            title="庄园迁移成功",
                            body=(
                                f"你的庄园已从「{old_region_name}（{old_x}, {old_y}）」"
                                f"迁移至「{new_region_name}（{new_x}, {new_y}）」，"
                                f"迁移冷却时间为 {PVPConstants.RELOCATION_COOLDOWN_DAYS} 天。"
                            ),
                        )
                    except _RELOCATION_MESSAGE_EXCEPTIONS as exc:
                        logger.warning(
                            "manor relocation message failed: manor_id=%s region=%s error=%s",
                            manor_id,
                            normalized_region,
                            exc,
                            exc_info=True,
                        )

                transaction.on_commit(_send_relocation_message)
        except _RelocationCoordinateConflict:
            continue

        manor.region = locked_manor.region
        manor.coordinate_x = locked_manor.coordinate_x
        manor.coordinate_y = locked_manor.coordinate_y
        manor.last_relocation_at = locked_manor.last_relocation_at
        return new_x, new_y

    raise RelocationError("迁移坐标发生冲突，请稍后重试") from last_coordinate_conflict


def _generate_unique_coordinate(
    region: str,
    exclude_manor_id: Optional[int] = None,
    *,
    excluded_coordinates: Optional[set[Tuple[int, int]]] = None,
) -> Tuple[int, int]:
    """在指定地区生成唯一坐标"""
    max_attempts = 100

    for _ in range(max_attempts):
        x = random.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
        y = random.randint(PVPConstants.COORDINATE_MIN, PVPConstants.COORDINATE_MAX)
        if excluded_coordinates and (x, y) in excluded_coordinates:
            continue

        # 检查是否已被占用
        query = Manor.objects.filter(region=region, coordinate_x=x, coordinate_y=y)
        if exclude_manor_id:
            query = query.exclude(id=exclude_manor_id)

        if not query.exists():
            return x, y

    raise RelocationError("目标地区当前过于拥挤，暂无空余位置，请稍后重试或选择其他地区")
