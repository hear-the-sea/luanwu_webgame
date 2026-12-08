from __future__ import annotations

import logging
from typing import Any, Callable

from celery import shared_task
from django.utils import timezone

from core.exceptions import InsufficientSpaceError
from core.utils.celery import safe_apply_async_with_dedup
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)

from ._scheduled import (
    DEFAULT_TASK_DEDUP_TIMEOUT,
    TaskRescheduleDispatchError,
    maybe_reschedule_for_future,
    scan_finalized_records,
)

logger = logging.getLogger(__name__)


class ProductionTaskRetryRequested(RuntimeError):
    """Explicit retry marker for infrastructure-driven production task failures."""


PRODUCTION_TASK_RETRY_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    ProductionTaskRetryRequested,
    InsufficientSpaceError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


def _complete_production_task(
    task_self: Any,
    task_func: Any,
    *,
    production_id: int,
    model_cls: Any,
    finalize_func: Callable[..., bool],
    dedup_prefix: str,
    label: str,
) -> str:
    try:
        production = model_cls.objects.select_related("manor", "manor__user").filter(pk=production_id).first()
        if not production:
            logger.warning("%s %d not found", model_cls.__name__, production_id)
            return "not_found"

        try:
            rescheduled, _now = maybe_reschedule_for_future(
                task_func=task_func,
                record_id=production_id,
                eta_value=production.complete_at,
                dedup_key=f"production:{dedup_prefix}:{production_id}",
                schedule_func=safe_apply_async_with_dedup,
                logger=logger,
                now_func=timezone.now,
                log_message=f"{label} reschedule failed: id={production_id}",
                failure_message=f"{label} reschedule dispatch failed: id={production_id}",
                dedup_timeout=DEFAULT_TASK_DEDUP_TIMEOUT,
            )
        except TaskRescheduleDispatchError as exc:
            raise ProductionTaskRetryRequested(str(exc)) from exc
        if rescheduled is not None:
            return rescheduled

        finalized = finalize_func(production, send_notification=True)
        return "completed" if finalized else "skipped"
    except PRODUCTION_TASK_RETRY_EXCEPTIONS as exc:
        logger.exception("Failed to complete %s %d: %s", label, production_id, exc)
        raise task_self.retry(exc=exc)


def _scan_overdue_productions(
    *,
    model_cls: Any,
    active_status: Any,
    finalize_func: Callable[..., bool],
    label: str,
    limit: int,
) -> int:
    now = timezone.now()
    qs = model_cls.objects.select_related("manor", "manor__user").filter(status=active_status, complete_at__lte=now)
    return scan_finalized_records(
        qs,
        limit=limit,
        finalize=lambda production: finalize_func(production, send_notification=True),
        logger=logger,
        error_message=f"Failed to finalize {label} %s: %s",
        expected_exceptions=PRODUCTION_TASK_RETRY_EXCEPTIONS,
    )


# ============ Horse Production ============


@shared_task(name="gameplay.complete_horse_production", bind=True, max_retries=2, default_retry_delay=30)
def complete_horse_production(self, production_id: int):
    """Complete horse production background task."""
    from gameplay.models import HorseProduction
    from gameplay.services.buildings.stable import finalize_horse_production

    return _complete_production_task(
        self,
        complete_horse_production,
        production_id=production_id,
        model_cls=HorseProduction,
        finalize_func=finalize_horse_production,
        dedup_prefix="horse",
        label="horse production",
    )


@shared_task(name="gameplay.scan_horse_productions")
def scan_horse_productions(limit: int = 200):
    """Scan and complete all overdue horse productions (for worker downtime recovery)."""
    from gameplay.models import HorseProduction
    from gameplay.services.buildings.stable import finalize_horse_production

    return _scan_overdue_productions(
        model_cls=HorseProduction,
        active_status=HorseProduction.Status.PRODUCING,
        finalize_func=finalize_horse_production,
        label="horse production",
        limit=limit,
    )


# ============ Livestock Production ============


@shared_task(name="gameplay.complete_livestock_production", bind=True, max_retries=2, default_retry_delay=30)
def complete_livestock_production(self, production_id: int):
    """Complete livestock production background task."""
    from gameplay.models import LivestockProduction
    from gameplay.services.buildings.ranch import finalize_livestock_production

    return _complete_production_task(
        self,
        complete_livestock_production,
        production_id=production_id,
        model_cls=LivestockProduction,
        finalize_func=finalize_livestock_production,
        dedup_prefix="livestock",
        label="livestock production",
    )


@shared_task(name="gameplay.scan_livestock_productions")
def scan_livestock_productions(limit: int = 200):
    """Scan and complete all overdue livestock productions (for worker downtime recovery)."""
    from gameplay.models import LivestockProduction
    from gameplay.services.buildings.ranch import finalize_livestock_production

    return _scan_overdue_productions(
        model_cls=LivestockProduction,
        active_status=LivestockProduction.Status.PRODUCING,
        finalize_func=finalize_livestock_production,
        label="livestock production",
        limit=limit,
    )


# ============ Smelting Production ============


@shared_task(name="gameplay.complete_smelting_production", bind=True, max_retries=2, default_retry_delay=30)
def complete_smelting_production(self, production_id: int):
    """Complete metal smelting background task."""
    from gameplay.models import SmeltingProduction
    from gameplay.services.buildings.smithy import finalize_smelting_production

    return _complete_production_task(
        self,
        complete_smelting_production,
        production_id=production_id,
        model_cls=SmeltingProduction,
        finalize_func=finalize_smelting_production,
        dedup_prefix="smelting",
        label="smelting production",
    )


@shared_task(name="gameplay.scan_smelting_productions")
def scan_smelting_productions(limit: int = 200):
    """Scan and complete all overdue metal smelting (for worker downtime recovery)."""
    from gameplay.models import SmeltingProduction
    from gameplay.services.buildings.smithy import finalize_smelting_production

    return _scan_overdue_productions(
        model_cls=SmeltingProduction,
        active_status=SmeltingProduction.Status.PRODUCING,
        finalize_func=finalize_smelting_production,
        label="smelting production",
        limit=limit,
    )


# ============ Equipment Forging ============


@shared_task(name="gameplay.complete_equipment_forging", bind=True, max_retries=2, default_retry_delay=30)
def complete_equipment_forging(self, production_id: int):
    """Complete equipment forging background task."""
    from gameplay.models import EquipmentProduction
    from gameplay.services.buildings.forge import finalize_equipment_forging

    return _complete_production_task(
        self,
        complete_equipment_forging,
        production_id=production_id,
        model_cls=EquipmentProduction,
        finalize_func=finalize_equipment_forging,
        dedup_prefix="equipment",
        label="equipment forging",
    )


@shared_task(name="gameplay.scan_equipment_forgings")
def scan_equipment_forgings(limit: int = 200):
    """Scan and complete all overdue equipment forging (for worker downtime recovery)."""
    from gameplay.models import EquipmentProduction
    from gameplay.services.buildings.forge import finalize_equipment_forging

    return _scan_overdue_productions(
        model_cls=EquipmentProduction,
        active_status=EquipmentProduction.Status.FORGING,
        finalize_func=finalize_equipment_forging,
        label="equipment forging",
        limit=limit,
    )


# ============ Work Assignments ============


@shared_task(name="gameplay.complete_work_assignments")
def complete_work_assignments_task():
    """
    Periodically complete expired work assignments.
    Runs every minute.
    """
    from gameplay.services.work import complete_work_assignments

    count = complete_work_assignments()
    return f"完成 {count} 个打工任务"
