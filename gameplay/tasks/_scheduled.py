from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from logging import Logger
from typing import Any, TypeVar

from django.db.models import Q

from core.utils.celery import persistent_eta_max_seconds, should_defer_long_eta
from core.utils.infrastructure import InfrastructureExceptions

RecordT = TypeVar("RecordT")

DEFAULT_TASK_DEDUP_TIMEOUT = 5


class TaskRescheduleDispatchError(RuntimeError):
    """Raised when a timer task fails to enqueue its future reschedule."""


def maybe_reschedule_for_future(
    *,
    task_func,
    record_id: int,
    eta_value,
    dedup_key: str,
    schedule_func: Callable[..., bool],
    logger: Logger,
    now_func: Callable[[], Any],
    log_message: str,
    failure_message: str,
    dedup_timeout: int = DEFAULT_TASK_DEDUP_TIMEOUT,
) -> tuple[str | None, Any]:
    now = now_func()
    if eta_value and eta_value > now:
        remaining = math.ceil((eta_value - now).total_seconds())
        if remaining > 0:
            if should_defer_long_eta(remaining):
                logger.info(
                    "persistent timer reschedule deferred to database scanner",
                    extra={
                        "component": "celery_eta_policy",
                        "record_id": int(record_id),
                        "countdown": int(remaining),
                        "eta_limit_seconds": persistent_eta_max_seconds(),
                    },
                )
                return "deferred_to_scan", now
            effective_dedup_timeout = max(int(remaining) + 60, dedup_timeout, 60)
            dispatched = schedule_func(
                task_func,
                dedup_key=dedup_key,
                dedup_timeout=effective_dedup_timeout,
                args=[record_id],
                countdown=remaining,
                logger=logger,
                log_message=log_message,
            )
            if not dispatched:
                raise TaskRescheduleDispatchError(failure_message)
            return "rescheduled", now
    return None, now


def count_finalized_records(
    records: Iterable[RecordT],
    *,
    finalize: Callable[[RecordT], bool],
    logger: Logger,
    error_message: str,
    expected_exceptions: InfrastructureExceptions,
) -> int:
    count = 0
    for record in records:
        try:
            if finalize(record):
                count += 1
        except expected_exceptions as exc:
            logger.exception(error_message, getattr(record, "id", None), exc)
    return count


def scan_finalized_records(
    queryset: Any,
    *,
    limit: int,
    finalize: Callable[[Any], bool],
    logger: Logger,
    error_message: str,
    expected_exceptions: InfrastructureExceptions,
    ordering_field: str = "complete_at",
    max_scanned_multiplier: int = 10,
) -> int:
    """使用 (ordering_field, id) 游标分页扫描到期记录，防止头部阻塞记录饿死后续玩家结算。"""
    target_limit = int(limit)
    if target_limit <= 0:
        return 0
    max_batches = max(1, int(max_scanned_multiplier))
    max_scanned = max(target_limit * max_batches, target_limit)
    ordered_qs = queryset.order_by(ordering_field, "id")

    finalized_total = 0
    scanned_total = 0
    batches_scanned = 0
    cursor: tuple[Any, int] | None = None

    while finalized_total < target_limit and scanned_total < max_scanned and batches_scanned < max_batches:
        page_qs = ordered_qs
        if cursor is not None:
            last_dt, last_id = cursor
            if last_dt is None:
                page_qs = page_qs.filter(
                    Q(**{f"{ordering_field}__isnull": True, "id__gt": last_id})
                    | Q(**{f"{ordering_field}__isnull": False})
                )
            else:
                page_qs = page_qs.filter(
                    Q(**{f"{ordering_field}__gt": last_dt}) | Q(**{ordering_field: last_dt, "id__gt": last_id})
                )
        remaining_target = target_limit - finalized_total
        remaining_scan_budget = max_scanned - scanned_total
        slice_size = min(remaining_target, remaining_scan_budget)
        batch = list(page_qs[:slice_size])
        if not batch:
            break

        batches_scanned += 1
        scanned_total += len(batch)

        # 必须在 finalize 执行前捕获尾记录游标，避免 finalize 原地清空/修改 ordering_field 破坏分页。
        last_record = batch[-1]
        next_dt = getattr(last_record, ordering_field, None)
        next_id = getattr(last_record, "id", None)

        finalized_total += count_finalized_records(
            batch,
            finalize=finalize,
            logger=logger,
            error_message=error_message,
            expected_exceptions=expected_exceptions,
        )

        # 未满一页说明已扫完队列尾部（同时保证单测 Chain mock 仅执行一轮即退出）。
        if len(batch) < slice_size:
            break

        if next_id is None:
            break
        next_cursor = (next_dt, int(next_id))
        if cursor is not None:
            prev_dt, prev_id = cursor
            if prev_dt is None and next_dt is None and int(next_id) <= prev_id:
                break
            if prev_dt is not None and (next_dt is None or next_cursor <= cursor):
                break
        cursor = next_cursor

    return finalized_total
