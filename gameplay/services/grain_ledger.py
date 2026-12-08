"""Warehouse grain ledger operations shared by resource and inventory services.

Keeping the grain ledger in its own leaf module breaks the bidirectional
dependency between `gameplay.services.resources` and `gameplay.services.inventory`.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models.functions import Now

from core.exceptions import InsufficientStockError
from gameplay.models import InventoryItem, ItemTemplate, Manor

# 粮食物品模板 key
GRAIN_ITEM_KEY = "grain"
_TRANSIENT_GRAIN_PROJECTION_UNSET = object()


def _require_atomic_block(name: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"{name} must be called inside transaction.atomic()")


def _resolve_grain_template(
    grain_template: ItemTemplate | None,
    *,
    grain_template_resolved: bool,
) -> ItemTemplate | None:
    if grain_template is not None:
        if not grain_template.pk or grain_template.key != GRAIN_ITEM_KEY:
            raise AssertionError("grain_template must be the persisted grain template")
        return grain_template
    if grain_template_resolved:
        # 调用方已经完成模板解析且结果为空时，明确表示当前环境没有粮食模板。
        # 不能再次查库，否则会破坏批量规划路径的查询预算。
        return None
    return ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).only("id", "key").first()


def get_warehouse_grain_quantity(manor: Manor) -> int:
    """读取仓库粮食账本；旧庄园尚未建行时临时回退到兼容字段。"""
    if not isinstance(manor, Manor):
        return max(
            0,
            int(
                getattr(
                    manor,
                    "warehouse_grain_quantity",
                    getattr(manor, "grain", 0),
                )
                or 0
            ),
        )
    projected_quantity = getattr(manor, "warehouse_grain_quantity", _TRANSIENT_GRAIN_PROJECTION_UNSET)
    if projected_quantity is not _TRANSIENT_GRAIN_PROJECTION_UNSET:
        if isinstance(projected_quantity, bool) or not isinstance(projected_quantity, int):
            raise TypeError("warehouse grain projection must be an integer")
        return max(0, projected_quantity)
    quantity = (
        InventoryItem.objects.filter(
            manor=manor,
            template__key=GRAIN_ITEM_KEY,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .values_list("quantity", flat=True)
        .first()
    )
    if quantity is None:
        return max(0, int(getattr(manor, "grain", 0) or 0))
    return max(0, int(quantity or 0))


def clear_warehouse_grain_projection(manor: Manor) -> None:
    """Remove the in-memory read projection before the object is reused."""
    manor.__dict__.pop("warehouse_grain_quantity", None)


def get_warehouse_grain_quantity_locked(
    manor: Manor,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> int:
    """在已锁定 Manor 的事务中读取并修复仓库粮食账本。"""
    _require_atomic_block("get_warehouse_grain_quantity_locked")
    quantity, _grain_item, _template = _load_warehouse_grain_ledger_locked(
        manor,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    return quantity


def _load_warehouse_grain_ledger_locked(
    manor: Manor,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> tuple[int, InventoryItem | None, ItemTemplate | None]:
    """在当前 Manor 锁内读取粮账，并返回仅供同一调用栈复用的库存行。"""
    _require_atomic_block("_load_warehouse_grain_ledger_locked")
    template = _resolve_grain_template(
        grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    grain_item = None
    if template is not None:
        grain_item = (
            InventoryItem.objects.select_for_update()
            .filter(
                manor=manor,
                template=template,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
            .first()
        )

    if grain_item is not None:
        quantity = max(0, int(grain_item.quantity or 0))
    else:
        # 仅用于一次性兼容旧数据；写路径会立即建立仓库账本行。
        legacy_quantity = (
            Manor.objects.filter(pk=manor.pk).values_list("grain", flat=True).first()
            if manor.pk
            else getattr(manor, "grain", 0)
        )
        quantity = max(0, int(legacy_quantity or 0))
        if template is not None and quantity > 0:
            grain_item, _created = InventoryItem.objects.get_or_create(
                manor=manor,
                template=template,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                defaults={"quantity": quantity},
            )
            grain_item = InventoryItem.objects.select_for_update().get(pk=grain_item.pk)
            quantity = max(0, int(grain_item.quantity or 0))

    _set_manor_grain_compatibility(manor, quantity)
    return quantity, grain_item, template


def _set_manor_grain_compatibility(manor: Manor, quantity: int) -> None:
    """在同一事务中更新旧字段，禁止它再成为独立业务账本。"""
    normalized_quantity = max(0, int(quantity))
    if int(getattr(manor, "grain", 0) or 0) != normalized_quantity:
        Manor.objects.filter(pk=manor.pk).update(grain=normalized_quantity)
    manor.grain = normalized_quantity
    setattr(manor, "warehouse_grain_quantity", normalized_quantity)


def get_warehouse_grain_bound_quantity_locked(
    manor: Manor,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> int:
    """在已锁定 Manor 的事务中读取仓库粮食的绑定数量。"""
    _require_atomic_block("get_warehouse_grain_bound_quantity_locked")
    _quantity, grain_item, _template = _load_warehouse_grain_ledger_locked(
        manor,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    return max(0, int(grain_item.bound_quantity or 0)) if grain_item is not None else 0


def set_warehouse_grain_quantity_locked(
    manor: Manor,
    quantity: int,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    added_bound_quantity: int = 0,
) -> int:
    """在 Manor 锁内设置仓库粮食数量，并原子维护旧兼容字段。"""
    _require_atomic_block("set_warehouse_grain_quantity_locked")
    if isinstance(added_bound_quantity, bool) or not isinstance(added_bound_quantity, int) or added_bound_quantity < 0:
        raise AssertionError("added_bound_quantity must be a non-negative integer")
    normalized_quantity = max(0, int(quantity))
    normalized_added_bound = min(normalized_quantity, added_bound_quantity)
    template = _resolve_grain_template(
        grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    if template is None:
        _set_manor_grain_compatibility(manor, normalized_quantity)
        return normalized_quantity

    created = False
    if normalized_quantity <= 0:
        grain_item = (
            InventoryItem.objects.select_for_update()
            .filter(
                manor=manor,
                template=template,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
            .first()
        )
    else:
        grain_item, created = InventoryItem.objects.select_for_update().get_or_create(
            manor=manor,
            template=template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            defaults={"quantity": normalized_quantity, "bound_quantity": normalized_added_bound},
        )

    if grain_item is not None:
        return _set_warehouse_grain_quantity_on_locked_item(
            manor,
            normalized_quantity,
            grain_item,
            grain_template=template,
            added_bound_quantity=0 if created else normalized_added_bound,
        )

    _set_manor_grain_compatibility(manor, normalized_quantity)
    return normalized_quantity


def _set_warehouse_grain_quantity_on_locked_item(
    manor: Manor,
    quantity: int,
    grain_item: InventoryItem,
    *,
    grain_template: ItemTemplate,
    added_bound_quantity: int = 0,
) -> int:
    """复用当前事务已锁定的粮食行，保留删除与兼容字段更新规则。"""
    _require_atomic_block("_set_warehouse_grain_quantity_on_locked_item")
    if (
        not grain_item.pk
        or grain_item.manor_id != manor.pk
        or grain_item.template_id != grain_template.pk
        or grain_item.storage_location != InventoryItem.StorageLocation.WAREHOUSE
    ):
        raise AssertionError("locked grain item must belong to the manor warehouse")
    normalized_quantity = max(0, int(quantity))
    normalized_added_bound = max(0, int(added_bound_quantity))
    if normalized_quantity <= 0:
        grain_item.delete()
    elif int(grain_item.quantity or 0) != normalized_quantity or normalized_added_bound > 0:
        base_bound = max(0, int(grain_item.bound_quantity) - max(0, int(grain_item.quantity) - normalized_quantity))
        bound = min(normalized_quantity, base_bound + normalized_added_bound)
        InventoryItem.objects.filter(pk=grain_item.pk).update(
            quantity=normalized_quantity, bound_quantity=bound, updated_at=Now()
        )
        grain_item.bound_quantity = bound
        grain_item.quantity = normalized_quantity
    _set_manor_grain_compatibility(manor, normalized_quantity)
    return normalized_quantity


def adjust_warehouse_grain_quantity_locked(
    manor: Manor,
    delta: int,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> int:
    """在同一锁内增减仓库粮食，禁止出现负数。"""
    _require_atomic_block("adjust_warehouse_grain_quantity_locked")
    current_quantity = get_warehouse_grain_quantity_locked(
        manor,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    target_quantity = current_quantity + int(delta)
    if target_quantity < 0:
        raise InsufficientStockError("粮食", abs(int(delta)), current_quantity)
    return set_warehouse_grain_quantity_locked(
        manor,
        target_quantity,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )
