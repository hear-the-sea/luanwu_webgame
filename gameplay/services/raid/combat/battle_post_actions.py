from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, Callable

from django.utils import timezone

from guests.models import GuestStatus
from guests.services.status import guests_available_after_raid, persist_guest_status_transitions

from ....models import Manor


def fail_raid_run_due_missing_manor(
    locked_run: Any,
    *,
    now: datetime | None,
    normalize_positive_int_mapping: Callable[[Any], dict[str, int]],
    add_troops_batch: Callable[..., Any],
) -> None:
    now = now or timezone.now()

    # 遵循全仓库 Manor -> Guest 锁序，并按 id 稳定加锁门客
    attacker_locked = Manor.objects.select_for_update().filter(pk=locked_run.attacker_id).first()
    guests = list(locked_run.guests.select_for_update().order_by("id"))
    persist_guest_status_transitions(
        guests_available_after_raid(guests, run_id=locked_run.pk),
        GuestStatus.IDLE,
        source="raid_battle_release",
    )

    if attacker_locked is not None:
        loadout = normalize_positive_int_mapping(getattr(locked_run, "troop_loadout", {}))
        if loadout:
            add_troops_batch(attacker_locked, loadout)
        locked_run.attacker = attacker_locked

    locked_run.status = locked_run.Status.COMPLETED
    locked_run.is_attacker_victory = False
    locked_run.return_at = now
    locked_run.completed_at = now
    locked_run.save(update_fields=["status", "is_attacker_victory", "return_at", "completed_at"])


def dispatch_complete_raid_task(
    run: Any,
    *,
    now: datetime | None,
    logger: logging.Logger,
    safe_apply_async_fn: Callable[..., bool],
    complete_raid_task: Any | None,
    finalize_raid_fn: Callable[..., Any],
) -> None:
    current_time = now or timezone.now()

    def _fallback_sync_when_due(remaining_seconds: int) -> None:
        if remaining_seconds > 0:
            return
        logger.warning("complete_raid_task dispatch failed for due raid; finalizing synchronously: run_id=%s", run.id)
        finalize_raid_fn(run, now=current_time)

    if complete_raid_task is None:
        remaining = 0 if not run.return_at else max(0, math.ceil((run.return_at - current_time).total_seconds()))
        _fallback_sync_when_due(remaining)
        return

    if run.return_at:
        remaining = max(0, math.ceil((run.return_at - current_time).total_seconds()))
    else:
        remaining = max(0, int(run.travel_time or 0))
    dispatched = safe_apply_async_fn(
        complete_raid_task,
        args=[run.id],
        countdown=remaining,
        defer_long_eta=True,
        logger=logger,
        log_message="complete_raid_task dispatch failed",
    )
    if not dispatched:
        _fallback_sync_when_due(remaining)
