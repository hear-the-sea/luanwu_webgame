from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from django.db import transaction
from django.utils import timezone

from core.exceptions import ScoutRetreatStateError
from core.utils.db_locks import self_lock_targets

from ...models import Manor, ScoutRecord
from ..pvp_runtime.lifecycle import TravelTimeline


def _lock_scout_manors(scout_record_model: Any, record_pk: Any) -> dict[int, Manor] | None:
    manor_ids = scout_record_model.objects.filter(pk=record_pk).values_list("attacker_id", "defender_id").first()
    if manor_ids is None:
        return None
    ordered_manor_ids = sorted({int(manor_id) for manor_id in manor_ids if manor_id is not None})
    if not ordered_manor_ids:
        return {}
    return {
        manor.pk: manor for manor in Manor.objects.select_for_update().filter(pk__in=ordered_manor_ids).order_by("pk")
    }


def finalize_scout_return_command(
    record: Any,
    *,
    now: datetime | None = None,
    scout_record_model: Any = ScoutRecord,
    restore_scout_troops_fn: Callable[..., None],
    schedule_followup_fn: Callable[..., None],
) -> None:
    current_time = now or timezone.now()

    with transaction.atomic():
        locked_manors = _lock_scout_manors(scout_record_model, record.pk)
        if locked_manors is None:
            return
        locked_record = (
            scout_record_model.objects.select_for_update(of=self_lock_targets())
            .select_related("attacker", "defender")
            .filter(pk=record.pk)
            .first()
        )

        if not locked_record or locked_record.status != scout_record_model.Status.RETURNING:
            return
        if locked_record.attacker_id in locked_manors:
            locked_record.attacker = locked_manors[locked_record.attacker_id]
        if locked_record.defender_id in locked_manors:
            locked_record.defender = locked_manors[locked_record.defender_id]

        update_fields = ["status", "completed_at"]
        if locked_record.was_retreated:
            locked_record.status = scout_record_model.Status.FAILED
            intel = dict(locked_record.intel_data) if isinstance(locked_record.intel_data, dict) else {}
            # 仅对新逻辑撤退/被保护阻断且尚未归还探子的记录在返程完成时归还；
            # 历史已于撤退瞬间归还的存量记录不带 scout_troops_restored=False，避免双倍返还。
            if intel.get("scout_troops_restored") is False:
                restore_scout_troops_fn(locked_record.attacker, locked_record.scout_cost, now=current_time)
                intel["scout_troops_restored"] = True
                locked_record.intel_data = intel
                update_fields.append("intel_data")
            followup_action = "retreat_result_message"
        elif locked_record.is_success:
            locked_record.status = scout_record_model.Status.SUCCESS
            restore_scout_troops_fn(locked_record.attacker, locked_record.scout_cost, now=current_time)
            followup_action = "success_result_message"
        else:
            locked_record.status = scout_record_model.Status.FAILED
            followup_action = "failure_result_message"

        locked_record.completed_at = current_time
        locked_record.save(update_fields=update_fields)
        schedule_followup_fn(
            followup_action,
            locked_record,
            record_id=locked_record.id,
            attacker_id=locked_record.attacker_id,
            defender_id=locked_record.defender_id,
        )


def request_scout_retreat_command(
    record: Any,
    *,
    now_fn: Callable[[], datetime] = timezone.now,
    scout_record_model: Any = ScoutRecord,
    restore_scout_troops_fn: Callable[..., None],
    schedule_return_completion_fn: Callable[[Any, int], None] | None = None,
) -> tuple[Any, int]:
    del restore_scout_troops_fn
    if record.status != scout_record_model.Status.SCOUTING:
        raise ScoutRetreatStateError()

    current_time = now_fn()

    with transaction.atomic():
        locked_manors = _lock_scout_manors(scout_record_model, record.pk)
        if locked_manors is None:
            raise ScoutRetreatStateError()
        locked_record = (
            scout_record_model.objects.select_for_update(of=self_lock_targets())
            .select_related("attacker")
            .filter(pk=record.pk)
            .first()
        )

        if not locked_record or locked_record.status != scout_record_model.Status.SCOUTING:
            raise ScoutRetreatStateError()
        if locked_record.complete_at is not None and locked_record.complete_at <= current_time:
            raise ScoutRetreatStateError()
        if locked_record.attacker_id in locked_manors:
            locked_record.attacker = locked_manors[locked_record.attacker_id]

        retreat_schedule = TravelTimeline.from_activity(locked_record).retreat_schedule(now=current_time)
        intel = dict(locked_record.intel_data) if isinstance(locked_record.intel_data, dict) else {}
        intel["scout_troops_restored"] = False
        locked_record.status = scout_record_model.Status.RETURNING
        locked_record.is_success = None
        locked_record.was_retreated = True
        locked_record.return_at = retreat_schedule.return_at
        locked_record.intel_data = intel
        locked_record.save(update_fields=["status", "is_success", "was_retreated", "return_at", "intel_data"])

        if schedule_return_completion_fn is not None:
            schedule_return_completion_fn(locked_record, retreat_schedule.elapsed_seconds)

    return locked_record, retreat_schedule.elapsed_seconds
