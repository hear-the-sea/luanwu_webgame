from __future__ import annotations

import logging
from typing import Any, Callable

from django.db import transaction
from django.utils import timezone

from core.utils.db_locks import self_lock_targets
from guests import guest_health_rules
from guests.models import Guest, GuestStatus
from guests.services.loyalty import start_injury_loyalty_decay
from guests.services.status import (
    GUEST_STATUS_UPDATE_FIELDS,
    guests_available_after_raid,
    persist_guest_status_transitions,
    prepare_guest_status_transition,
)

from .battle_guest_damage import extract_side_guest_state

logger = logging.getLogger(__name__)


def finalize_raid(
    run: Any,
    *,
    now: Any = None,
    load_locked_raid_run: Callable[[Any], Any],
    normalize_positive_int_mapping: Callable[[Any], dict[str, int]],
    return_surviving_troops: Callable[[Any], None],
    load_locked_attacker: Callable[[int], Any],
    grant_resources_locked: Callable[..., Any],
    grant_loot_items: Callable[[Any, dict[str, int]], None],
    battle_reward_reason: Any,
) -> bool:
    now = now or timezone.now()

    with transaction.atomic():
        locked_run = load_locked_raid_run(run.pk)
        if not locked_run or locked_run.status not in {
            locked_run.Status.RETURNING,
            locked_run.Status.RETREATED,
        }:
            return True
        if locked_run.return_at is not None and locked_run.return_at > now:
            return False

        guests = list(
            locked_run.guests.select_for_update(of=self_lock_targets()).select_related("template").order_by("id")
        )
        available_guests = guests_available_after_raid(guests, run_id=locked_run.pk)
        _, defeated_attacker_ids = (
            extract_side_guest_state(locked_run.battle_report, "attacker")
            if locked_run.status == locked_run.Status.RETURNING and locked_run.battle_report
            else ({}, set())
        )
        idle_guests = []
        injured_guests = []
        for guest in available_guests:
            if guest.id in defeated_attacker_ids and not guest_health_rules.should_clear_injured_status(
                current_hp=int(guest.current_hp),
                max_hp=int(guest.max_hp),
            ):
                injured_guests.append(guest)
            else:
                idle_guests.append(guest)

        if idle_guests:
            persist_guest_status_transitions(
                idle_guests,
                GuestStatus.IDLE,
                now=now,
                source="raid_finalize",
            )
        if injured_guests:
            for guest in injured_guests:
                prepare_guest_status_transition(guest, GuestStatus.INJURED, now=now)
                start_injury_loyalty_decay(guest, now=now)
            Guest.objects.bulk_update(
                injured_guests,
                list(dict.fromkeys([*GUEST_STATUS_UPDATE_FIELDS, "injury_loyalty_processed_at"])),
            )

        return_surviving_troops(locked_run)

        if locked_run.is_attacker_victory:
            attacker_locked = load_locked_attacker(locked_run.attacker_id)
            loot_resources = normalize_positive_int_mapping(locked_run.loot_resources)
            loot_items = normalize_positive_int_mapping(locked_run.loot_items)

            # 新记录的粮食来自物品池；旧记录可能在两个字段中都有粮食，统一合并后入资源账本。
            grain_loot = loot_resources.pop("grain", 0) + loot_items.pop("grain", 0)
            if grain_loot > 0:
                loot_resources["grain"] = grain_loot
            if loot_resources:
                # 返程时按当前仓储余量入账，放不下的战利品直接丢弃，不阻断归队。
                _, overflow = grant_resources_locked(
                    attacker_locked,
                    loot_resources,
                    note="踢馆掠夺",
                    reason=battle_reward_reason,
                    sync_production=False,
                )
                if overflow:
                    logger.info(
                        "Raid return discarded resource overflow: run_id=%s attacker_id=%s overflow=%s",
                        locked_run.pk,
                        attacker_locked.pk,
                        overflow,
                    )
            if loot_items:
                grant_loot_items(attacker_locked, loot_items)

        locked_run.status = locked_run.Status.COMPLETED
        locked_run.completed_at = now
        locked_run.save(update_fields=["status", "completed_at"])
        return True
