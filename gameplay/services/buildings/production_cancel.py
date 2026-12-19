from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from core.exceptions import ItemNotFoundError, ProductionCancelError

logger = logging.getLogger(__name__)


def _floor_80_percent(amount: Any) -> int:
    try:
        normalized = int(amount or 0)
    except (TypeError, ValueError):
        return 0
    return (max(0, normalized) * 8) // 10


def _refund_cancelled_production_costs_locked(locked_manor: Any, production: Any) -> None:
    """按 80%（向下取整）退还生产取消已扣资源或原料；保留绑定状态防止洗绑。"""
    from ...models import ResourceEvent
    from ..inventory.core import add_item_to_inventory_locked
    from ..resources import grant_resources_locked

    resource_refunds: dict[str, int] = {}
    item_refunds: list[tuple[str, int, bool]] = []

    if hasattr(production, "grain_cost"):
        refund_grain = _floor_80_percent(production.grain_cost)
        if refund_grain > 0:
            resource_refunds["grain"] = resource_refunds.get("grain", 0) + refund_grain
    elif hasattr(production, "cost_type") and hasattr(production, "cost_amount"):
        cost_type = str(production.cost_type or "").strip()
        refund_amount = _floor_80_percent(production.cost_amount)
        if cost_type and refund_amount > 0:
            if cost_type in {"silver", "grain"}:
                resource_refunds[cost_type] = resource_refunds.get(cost_type, 0) + refund_amount
            else:
                item_refunds.append((cost_type, refund_amount, bool(getattr(production, "output_is_bound", False))))
    elif hasattr(production, "material_costs") and isinstance(production.material_costs, dict):
        refund_bound = bool(
            getattr(production, "output_is_bound", False)
            or int(getattr(production, "output_bound_quantity", 0) or 0) > 0
        )
        for raw_key, raw_amount in production.material_costs.items():
            item_key = str(raw_key or "").strip()
            refund_amount = _floor_80_percent(raw_amount)
            if not item_key or refund_amount <= 0:
                continue
            if item_key in {"silver", "grain"}:
                resource_refunds[item_key] = resource_refunds.get(item_key, 0) + refund_amount
            else:
                item_refunds.append((item_key, refund_amount, refund_bound))

    if resource_refunds:
        grant_resources_locked(
            locked_manor,
            resource_refunds,
            note="取消生产退还80%",
            reason=ResourceEvent.Reason.UPGRADE_COST,
            sync_production=True,
        )

    for item_key, refund_amount, is_bound in item_refunds:
        try:
            add_item_to_inventory_locked(locked_manor, item_key, refund_amount, is_bound=is_bound)
        except ItemNotFoundError:
            logger.warning(
                "Skipped missing material template during production cancel refund: "
                "manor_id=%s production_id=%s item_key=%s amount=%s",
                locked_manor.pk,
                getattr(production, "pk", None),
                item_key,
                refund_amount,
            )


def cancel_active_production(
    *,
    production_model: Any,
    manor: Any,
    production_id: int,
    active_status: str,
    cancelled_status: str,
) -> Any:
    """取消未到期的生产记录，并按 80%（向下取整）退还已扣资源或原料。"""
    from ...models import Manor

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        production = (
            production_model.objects.select_for_update().filter(pk=production_id, manor_id=locked_manor.pk).first()
        )
        if production is None:
            raise ProductionCancelError("未找到该生产任务")
        if production.status != active_status:
            raise ProductionCancelError("该生产任务已结束，无法取消")

        cancelled_at = timezone.now()
        if production.complete_at <= cancelled_at:
            raise ProductionCancelError("该生产任务已到期，无法取消")

        production.status = cancelled_status
        production.finished_at = cancelled_at
        production.save(update_fields=["status", "finished_at"])
        _refund_cancelled_production_costs_locked(locked_manor, production)

    return production
