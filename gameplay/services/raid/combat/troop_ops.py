"""Troop management helpers for raid combat (deduct / add / return)."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Dict

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from core.exceptions import RaidStartError, TroopLoadoutError

from ....models import Manor, PlayerTroop, RaidRun
from ...manor.troop_capacity import ensure_manor_troop_capacity_locked
from ...manor.troop_dispatch import deduct_dispatch_troops_locked

# Normalization / calculation helpers from the troops sub-module.
from .troops import (
    _calculate_surviving_raid_troops,
    _collect_troop_upserts,
    _extract_raid_troops_lost,
    _normalize_positive_int_mapping,
    _normalize_troops_for_addition,
    trim_troop_loadout_to_capacity,
)

logger = logging.getLogger(__name__)


def _deduct_troops(manor: Manor, loadout: Dict[str, int]) -> None:
    """出征时先扣庄园护院，不足部分自动扣除钱庄库存。"""
    loadout = _normalize_positive_int_mapping(loadout)
    try:
        deduct_dispatch_troops_locked(manor, loadout)
    except TroopLoadoutError as exc:
        if "troop_key" in exc.context:
            raise RaidStartError("没有该类型的护院") from exc
        raise RaidStartError(str(exc)) from exc


def _bulk_create_troops_with_fallback(to_create: list[PlayerTroop], now: datetime) -> None:
    if not to_create:
        return
    for pt in to_create:
        updated = PlayerTroop.objects.filter(manor=pt.manor, troop_template=pt.troop_template).update(
            count=F("count") + pt.count,
            updated_at=now,
        )
        if updated:
            continue
        try:
            use_savepoint = (
                getattr(PlayerTroop, "_meta", None) is not None and transaction.get_connection().in_atomic_block
            )
            with transaction.atomic() if use_savepoint else nullcontext():
                PlayerTroop.objects.create(
                    manor=pt.manor,
                    troop_template=pt.troop_template,
                    count=pt.count,
                )
        except IntegrityError:
            PlayerTroop.objects.filter(manor=pt.manor, troop_template=pt.troop_template).update(
                count=F("count") + pt.count,
                updated_at=now,
            )


def _add_troops(manor: Manor, troop_key: str, count: int) -> None:
    """给庄园添加护院（单个兵种）"""
    if count <= 0:
        return
    _add_troops_batch(manor, {troop_key: count})


def _add_troops_batch(
    manor: Manor,
    troops_to_add: Dict[str, int],
    *,
    enforce_capacity: bool = True,
) -> None:
    """批量给庄园添加护院"""
    from battle.models import TroopTemplate

    if not troops_to_add:
        return

    troops_to_add = _normalize_troops_for_addition(troops_to_add)
    if not troops_to_add:
        return

    if enforce_capacity:
        ensure_manor_troop_capacity_locked(manor, sum(troops_to_add.values()))

    from core.utils.template_loader import load_templates_by_key

    templates = load_templates_by_key(TroopTemplate, keys=troops_to_add.keys())

    if not templates:
        return

    from core.utils.db_locks import self_lock_targets

    existing = {
        pt.troop_template.key: pt
        for pt in PlayerTroop.objects.select_for_update(of=self_lock_targets())
        .filter(manor=manor, troop_template__key__in=troops_to_add.keys())
        .select_related("troop_template")
        .order_by("id")
    }

    now = timezone.now()
    to_update, to_create = _collect_troop_upserts(manor, troops_to_add, templates, existing, now)

    if to_update:
        PlayerTroop.objects.bulk_update(to_update, ["count", "updated_at"])
    _bulk_create_troops_with_fallback(to_create, now)


def _return_surviving_troops(run: RaidRun) -> None:
    """批量归还存活的护院"""
    loadout = _normalize_positive_int_mapping(getattr(run, "troop_loadout", {}))
    if not loadout:
        return

    if not run.battle_report:
        _return_troops_to_storage(run.attacker, loadout)
        return

    troops_lost = _extract_raid_troops_lost(loadout, run.battle_report)
    surviving_troops = _calculate_surviving_raid_troops(loadout, troops_lost)

    if surviving_troops:
        _return_troops_to_storage(run.attacker, surviving_troops)


def _return_troops_to_storage(manor: Manor, troop_loadout: dict[str, int]) -> None:
    from ...manor.troop_bank import return_troops_to_manor_or_bank_locked

    return_troops_to_manor_or_bank_locked(
        manor,
        troop_loadout,
        add_to_manor=lambda current_manor, troops: _add_troops_batch(
            current_manor,
            troops,
            enforce_capacity=False,
        ),
    )


def _compute_remaining_snapshot_troop_capacity(
    remaining_snapshots: list[Any],
    *,
    run: RaidRun,
    excluded_guest_id: int,
) -> int:
    from guests.guest_combat_stats import resolve_guest_combat_stats

    total_capacity = 0
    missing_guest_ids: list[int] = []
    for snapshot in remaining_snapshots:
        if not isinstance(snapshot, dict):
            continue
        raw_capacity = snapshot.get("troop_capacity")
        if raw_capacity is not None and not isinstance(raw_capacity, bool):
            try:
                total_capacity += max(0, int(raw_capacity))
                continue
            except (TypeError, ValueError):
                pass
        raw_guest_id = snapshot.get("guest_id")
        if raw_guest_id is not None and not isinstance(raw_guest_id, bool):
            try:
                guest_id = int(str(raw_guest_id).strip())
            except (TypeError, ValueError):
                continue
            if guest_id > 0 and guest_id != int(excluded_guest_id):
                missing_guest_ids.append(guest_id)

    if missing_guest_ids:
        live_guests = list(
            run.guests.filter(pk__in=missing_guest_ids).exclude(pk=excluded_guest_id).select_related("template")
        )
        total_capacity += sum(resolve_guest_combat_stats(live_guest).troop_capacity for live_guest in live_guests)

    return total_capacity


def reconcile_raid_troop_loadout_to_capacity(
    run: RaidRun,
    *,
    attacker: Manor,
    max_capacity: int,
    save: bool = True,
) -> dict[str, int]:
    """若行军编队超过当前门客带兵上限，则原子裁减并将超限护院返还庄园或钱庄。"""
    kept, excess = trim_troop_loadout_to_capacity(getattr(run, "troop_loadout", {}), max_capacity)
    if not excess:
        return {}

    with transaction.atomic():
        _return_troops_to_storage(attacker, excess)
        run.troop_loadout = kept
        if save and hasattr(run, "save"):
            run.save(update_fields=["troop_loadout"])
    return excess


def reconcile_marching_raid_after_guest_removal(
    run: RaidRun,
    *,
    attacker: Manor,
    removed_guest_id: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """行军中移除门客后同步快照与带兵上限；若无剩余门客则直接撤回并全额返还护院。

    调用方需处于 ``transaction.atomic()`` 并已按锁序锁定 ``attacker`` 与 ``run``。
    """
    snapshots = run.guest_snapshots
    if not isinstance(snapshots, list):
        return {"changed": False, "recalled": False, "returned_troops": {}}

    removed_id_str = str(removed_guest_id)
    remaining = [
        snapshot
        for snapshot in snapshots
        if not (isinstance(snapshot, dict) and str(snapshot.get("guest_id")) == removed_id_str)
    ]
    if len(remaining) == len(snapshots):
        return {"changed": False, "recalled": False, "returned_troops": {}}

    if not remaining:
        from core.utils.db_locks import self_lock_targets
        from guests.models import GuestStatus
        from guests.services.status import guests_available_after_raid, persist_guest_status_transitions

        current_time = now or timezone.now()
        stray_guests = list(
            run.guests.select_for_update(of=self_lock_targets()).exclude(pk=removed_guest_id).order_by("id")
        )
        if stray_guests:
            persist_guest_status_transitions(
                guests_available_after_raid(stray_guests, run_id=run.pk),
                GuestStatus.IDLE,
                now=current_time,
                source="raid_unique_guest_recall",
            )

        refunded_troops = _normalize_positive_int_mapping(run.troop_loadout)
        if refunded_troops:
            _return_troops_to_storage(attacker, refunded_troops)

        run.guest_snapshots = []
        run.troop_loadout = {}
        run.is_retreating = True
        run.status = RaidRun.Status.COMPLETED
        run.return_at = current_time
        run.completed_at = current_time
        run.save(
            update_fields=[
                "guest_snapshots",
                "troop_loadout",
                "is_retreating",
                "status",
                "return_at",
                "completed_at",
            ]
        )
        logger.info(
            "marching_raid_recalled_after_guest_removal: run_id=%s attacker_id=%s removed_guest_id=%s returned_troops=%s",
            run.pk,
            attacker.pk,
            removed_guest_id,
            refunded_troops,
            extra={
                "component": "raid_unique_guest_sync",
                "run_id": run.pk,
                "attacker_id": attacker.pk,
                "removed_guest_id": removed_guest_id,
                "returned_troops": refunded_troops,
            },
        )
        return {"changed": True, "recalled": True, "returned_troops": refunded_troops}

    loadout = _normalize_positive_int_mapping(run.troop_loadout)
    returned_troops: dict[str, int] = {}
    update_fields = ["guest_snapshots"]
    run.guest_snapshots = remaining
    if loadout:
        remaining_capacity = _compute_remaining_snapshot_troop_capacity(
            remaining,
            run=run,
            excluded_guest_id=removed_guest_id,
        )
        kept, excess = trim_troop_loadout_to_capacity(loadout, remaining_capacity)
        if excess:
            _return_troops_to_storage(attacker, excess)
            run.troop_loadout = kept
            returned_troops = excess
            update_fields.append("troop_loadout")
            logger.info(
                "marching_raid_troops_trimmed_after_guest_removal: run_id=%s attacker_id=%s "
                "removed_guest_id=%s remaining_capacity=%s returned_troops=%s kept_troops=%s",
                run.pk,
                attacker.pk,
                removed_guest_id,
                remaining_capacity,
                excess,
                kept,
                extra={
                    "component": "raid_unique_guest_sync",
                    "run_id": run.pk,
                    "attacker_id": attacker.pk,
                    "removed_guest_id": removed_guest_id,
                    "remaining_capacity": remaining_capacity,
                    "returned_troops": excess,
                },
            )

    run.save(update_fields=update_fields)
    return {"changed": True, "recalled": False, "returned_troops": returned_troops}
