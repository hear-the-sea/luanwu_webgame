from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from django.db import transaction
from django.utils import timezone

from core.utils.db_locks import self_lock_targets

from ...constants import PVPConstants
from ...models import Manor, ScoutCooldown, ScoutRecord
from ..scout_intel_rules import SCOUT_INTEL_SCHEMA_VERSION, normalize_scout_level
from .combat.travel import get_defender_protection_block_reason


def finalize_scout_command(
    record: Any,
    *,
    now: datetime | None = None,
    scout_record_model: Any = ScoutRecord,
    scout_cooldown_model: Any = ScoutCooldown,
    random_fn: Callable[[], float],
    gather_intel_fn: Callable[..., Any],
    schedule_followup_fn: Callable[..., None],
    schedule_return_completion_fn: Callable[[Any, int], None],
) -> None:
    current_time = now or timezone.now()

    with transaction.atomic():
        manor_ids = scout_record_model.objects.filter(pk=record.pk).values_list("attacker_id", "defender_id").first()
        if manor_ids is None:
            return
        ordered_manor_ids = sorted({int(manor_id) for manor_id in manor_ids if manor_id is not None})
        locked_manors = (
            {
                manor.pk: manor
                for manor in Manor.objects.select_for_update().filter(pk__in=ordered_manor_ids).order_by("pk")
            }
            if ordered_manor_ids
            else {}
        )
        locked_record = (
            scout_record_model.objects.select_for_update(of=self_lock_targets())
            .select_related("attacker", "defender")
            .filter(pk=record.pk)
            .first()
        )
        if not locked_record or locked_record.status != scout_record_model.Status.SCOUTING:
            return
        if locked_record.attacker_id in locked_manors:
            locked_record.attacker = locked_manors[locked_record.attacker_id]
        if locked_record.defender_id in locked_manors:
            locked_record.defender = locked_manors[locked_record.defender_id]

        defender = locked_record.defender
        blocked_reason = (
            get_defender_protection_block_reason(
                defender,
                now=current_time,
                peace_shield_reason="对方已开启免战牌保护",
            )
            or ""
        )

        if blocked_reason:
            dispatch_intel = dict(locked_record.intel_data) if isinstance(locked_record.intel_data, dict) else {}
            dispatch_intel["blocked_reason"] = blocked_reason
            dispatch_intel["scout_troops_restored"] = False
            locked_record.intel_data = dispatch_intel
            locked_record.is_success = None
            locked_record.was_retreated = True
            locked_record.status = scout_record_model.Status.RETURNING
            locked_record.return_at = current_time + timedelta(seconds=locked_record.travel_time)
            locked_record.save(update_fields=["status", "is_success", "was_retreated", "intel_data", "return_at"])
            schedule_return_completion_fn(locked_record, locked_record.travel_time)
            return

        followup_action: str | None = None
        is_success = random_fn() < locked_record.success_rate
        locked_record.is_success = is_success

        if is_success:
            dispatch_intel = locked_record.intel_data if isinstance(locked_record.intel_data, dict) else {}
            if dispatch_intel.get("intel_schema_version") == SCOUT_INTEL_SCHEMA_VERSION:
                locked_record.intel_data = gather_intel_fn(
                    locked_record.defender,
                    scout_level=normalize_scout_level(dispatch_intel.get("scout_level")),
                    now=current_time,
                )
            else:
                # 历史在途侦察没有出发等级，继续按原有基础情报结算。
                locked_record.intel_data = gather_intel_fn(locked_record.defender)
        else:
            followup_action = "detected_message"

        locked_record.status = scout_record_model.Status.RETURNING
        locked_record.return_at = current_time + timedelta(seconds=locked_record.travel_time)
        locked_record.save(update_fields=["status", "is_success", "intel_data", "return_at"])

        cooldown_until = current_time + timedelta(minutes=PVPConstants.SCOUT_COOLDOWN_MINUTES)
        scout_cooldown_model.objects.update_or_create(
            attacker=locked_record.attacker,
            defender=locked_record.defender,
            defaults={"cooldown_until": cooldown_until},
        )

        if followup_action is not None:
            schedule_followup_fn(
                followup_action,
                locked_record,
                record_id=locked_record.id,
                attacker_id=locked_record.attacker_id,
                defender_id=locked_record.defender_id,
            )

        schedule_return_completion_fn(locked_record, locked_record.travel_time)
