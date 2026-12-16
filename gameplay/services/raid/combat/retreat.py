from __future__ import annotations

from typing import Any, Callable

from django.db import transaction
from django.utils import timezone

from core.exceptions import RaidRetreatStateError
from gameplay.services.pvp_runtime.lifecycle import TravelTimeline


def request_raid_retreat(
    run: Any,
    *,
    raid_run_model: Any,
    schedule_retreat_completion: Callable[[int, int], None],
) -> None:
    if run.status != raid_run_model.Status.MARCHING:
        raise RaidRetreatStateError("ended")

    if run.is_retreating:
        raise RaidRetreatStateError("retreating")

    now = timezone.now()
    with transaction.atomic():
        locked_run = raid_run_model.objects.select_for_update().filter(pk=run.pk).first()
        if not locked_run or locked_run.status != raid_run_model.Status.MARCHING:
            raise RaidRetreatStateError("ended")
        if locked_run.is_retreating:
            raise RaidRetreatStateError("retreating")
        if locked_run.battle_at is not None and locked_run.battle_at <= now:
            raise RaidRetreatStateError("ended")

        retreat_schedule = TravelTimeline.from_activity(locked_run).retreat_schedule(now=now)
        locked_run.is_retreating = True
        locked_run.status = raid_run_model.Status.RETREATED
        locked_run.return_at = retreat_schedule.return_at
        locked_run.save(update_fields=["is_retreating", "status", "return_at"])

    schedule_retreat_completion(run.id, retreat_schedule.elapsed_seconds)


def finalize_raid_retreat(
    run: Any,
    *,
    now: Any = None,
    normalize_positive_int_mapping: Callable[[Any], dict[str, int]],
    add_troops_batch: Callable[[Any, dict[str, int]], None],
    completed_status: Any,
) -> None:
    from guests.models import GuestStatus
    from guests.services.status import guests_available_after_raid, persist_guest_status_transitions

    now = now or timezone.now()

    guests = list(run.guests.select_for_update().order_by("id"))
    persist_guest_status_transitions(
        guests_available_after_raid(guests, run_id=run.pk),
        GuestStatus.IDLE,
        source="raid_retreat",
    )

    loadout = normalize_positive_int_mapping(getattr(run, "troop_loadout", {}))
    if loadout:
        add_troops_batch(run.attacker, loadout)

    run.status = completed_status
    run.completed_at = now
    run.save(update_fields=["status", "completed_at"])


def can_raid_retreat(run: Any, *, marching_status: Any, now: Any = None) -> bool:
    if run.status != marching_status:
        return False
    if run.is_retreating:
        return False
    battle_at = getattr(run, "battle_at", None)
    if battle_at is not None and battle_at <= (now or timezone.now()):
        return False
    return True
