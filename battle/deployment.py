from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Callable
from typing import Any

from django.core.cache import cache
from django.db import transaction

from core.exceptions import BattlePreparationError
from core.utils.cache_lock import release_cache_key_if_owner
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.task_monitoring import increment_degraded_counter
from guests.models import Guest, GuestStatus
from guests.services.status import (
    GUEST_STATUS_UPDATE_FIELDS,
    prepare_guest_status_transition,
    schedule_resumed_guest_trainings,
)

logger = logging.getLogger(__name__)

BATTLE_ORPHANED_DEPLOYED_RECOVERY_COUNTER = "battle_orphaned_deployed_recovery"
# Must exceed the 180s battle task hard time limit so in-flight battles without a run table row are never stolen.
ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS = 300
_BATTLE_GUEST_DEPLOY_LEASE_KEY_PREFIX = "battle:guest_deploy_lease:"


def build_battle_guest_deploy_lease_key(guest_id: int) -> str:
    return f"{_BATTLE_GUEST_DEPLOY_LEASE_KEY_PREFIX}{int(guest_id)}"


def _make_battle_deploy_lease_token(*, now_ts: float | None = None) -> str:
    current_ts = time.time() if now_ts is None else float(now_ts)
    return f"{uuid.uuid4().hex}:{current_ts:.6f}"


def _is_battle_deploy_lease_active(raw_value: Any, *, now_ts: float, grace_seconds: float) -> bool:
    if raw_value is None or grace_seconds <= 0:
        return False
    if isinstance(raw_value, bytes):
        try:
            raw_value = raw_value.decode("utf-8")
        except UnicodeDecodeError:
            return True
    if not isinstance(raw_value, str) or ":" not in raw_value:
        return True
    _, raw_ts = raw_value.rsplit(":", 1)
    try:
        acquired_ts = float(raw_ts)
    except ValueError:
        return True
    if not math.isfinite(acquired_ts):
        return True
    return (now_ts - acquired_ts) < grace_seconds


def acquire_battle_deployment_leases(
    guest_ids: list[int],
    *,
    lease_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
    now_ts: float | None = None,
) -> dict[int, str]:
    """Record active cache-backed leases for guests entering ``lock_guests_for_battle``."""
    unique_ids = sorted({int(guest_id) for guest_id in guest_ids if guest_id})
    if not unique_ids:
        return {}

    timeout = max(1, int(lease_seconds))
    current_ts = time.time() if now_ts is None else float(now_ts)
    acquired: dict[int, str] = {}
    payload: dict[str, str] = {}
    for guest_id in unique_ids:
        token = _make_battle_deploy_lease_token(now_ts=current_ts)
        acquired[guest_id] = token
        payload[build_battle_guest_deploy_lease_key(guest_id)] = token
    try:
        cache.set_many(payload, timeout=timeout)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "Failed to record battle guest deployment lease (fail-closed): guest_ids=%s error=%s",
            unique_ids,
            exc,
            exc_info=True,
        )
        release_battle_deployment_leases(acquired)
        raise BattlePreparationError("战斗锁服务暂时不可用，请稍后再试") from exc
    return acquired


def release_battle_deployment_leases(leases: dict[int, str]) -> None:
    """Release only battle deployment leases still owned by their recorded tokens."""
    for guest_id, token in leases.items():
        release_cache_key_if_owner(
            build_battle_guest_deploy_lease_key(guest_id),
            lock_token=token,
            logger=logger,
            log_context="battle guest deploy lease release",
        )


def collect_active_battle_lease_guest_ids(
    candidate_ids: list[int],
    *,
    grace_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
    now_ts: float | None = None,
) -> set[int]:
    if not candidate_ids or grace_seconds <= 0:
        return set()

    key_to_id = {build_battle_guest_deploy_lease_key(int(guest_id)): int(guest_id) for guest_id in candidate_ids}
    try:
        entries = cache.get_many(list(key_to_id.keys()))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "Failed to inspect battle guest deployment leases; skipping orphan recovery (fail-closed): "
            "guest_ids=%s error=%s",
            sorted(key_to_id.values()),
            exc,
            exc_info=True,
        )
        return set(key_to_id.values())

    current_ts = time.time() if now_ts is None else float(now_ts)
    return {
        guest_id
        for key, guest_id in key_to_id.items()
        if _is_battle_deploy_lease_active(entries.get(key), now_ts=current_ts, grace_seconds=grace_seconds)
    }


def filter_releasable_battle_lease_guest_ids(leases: dict[int, str]) -> list[int]:
    """Return guest IDs still safe to release while holding DB row locks."""
    if not leases:
        return []

    ordered_ids = sorted(leases.keys())
    key_by_id = {guest_id: build_battle_guest_deploy_lease_key(guest_id) for guest_id in ordered_ids}
    try:
        entries = cache.get_many(list(key_by_id.values()))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "Failed to verify battle guest deployment lease ownership during release (fail-closed): "
            "guest_ids=%s error=%s",
            ordered_ids,
            exc,
            exc_info=True,
        )
        return []

    releasable: list[int] = []
    expired_ids: list[int] = []
    for guest_id in ordered_ids:
        current_token = entries.get(key_by_id[guest_id])
        if isinstance(current_token, bytes):
            try:
                current_token = current_token.decode("utf-8")
            except UnicodeDecodeError:
                current_token = None
        if current_token == leases[guest_id]:
            releasable.append(guest_id)
        elif current_token is None and entries.get(key_by_id[guest_id]) is None:
            expired_ids.append(guest_id)

    if expired_ids:
        active_db_ids = collect_active_deployment_guest_ids(expired_ids, grace_seconds=0)
        releasable.extend(guest_id for guest_id in expired_ids if guest_id not in active_db_ids)

    return sorted(releasable)


def collect_active_deployment_guest_ids(
    candidate_ids: list[int],
    *,
    exclude_raid_run_id: int | None = None,
    exclude_resource_node_occ_id: int | None = None,
    grace_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
) -> set[int]:
    if not candidate_ids:
        return set()

    from gameplay.models import (
        ArenaEntry,
        ArenaEntryGuest,
        ArenaTournament,
        MissionRun,
        RaidRun,
        ResourceNodeOccupation,
        SeasonExpedition,
    )

    active_ids = set(
        MissionRun.objects.filter(status=MissionRun.Status.ACTIVE, guests__id__in=candidate_ids).values_list(
            "guests__id", flat=True
        )
    )
    raids = RaidRun.objects.filter(
        status__in=[
            RaidRun.Status.MARCHING,
            RaidRun.Status.BATTLING,
            RaidRun.Status.RETURNING,
            RaidRun.Status.RETREATED,
        ],
        guests__id__in=candidate_ids,
    )
    if exclude_raid_run_id is not None:
        raids = raids.exclude(pk=exclude_raid_run_id)
    active_ids.update(raids.values_list("guests__id", flat=True))
    active_ids.update(
        ArenaEntryGuest.objects.filter(
            guest_id__in=candidate_ids,
            entry__status=ArenaEntry.Status.REGISTERED,
            entry__tournament__status__in=[
                ArenaTournament.Status.RECRUITING,
                ArenaTournament.Status.RUNNING,
            ],
        ).values_list("guest_id", flat=True)
    )
    # 赛季队伍的返程和异常待处理阶段仍占用真实门客，不能按孤儿恢复。
    active_ids.update(
        SeasonExpedition.objects.exclude(status="completed")
        .filter(guests__id__in=candidate_ids)
        .values_list("guests__id", flat=True)
    )
    # 野外资源点行军、占领驻守与返程阶段仍占用真实门客，不能按孤儿恢复。
    resource_occs = ResourceNodeOccupation.objects.filter(
        status__in=[
            ResourceNodeOccupation.Status.MARCHING,
            ResourceNodeOccupation.Status.OCCUPYING,
            ResourceNodeOccupation.Status.RETURNING,
            ResourceNodeOccupation.Status.RETREATED,
        ],
        guests__id__in=candidate_ids,
    )
    if exclude_resource_node_occ_id is not None:
        resource_occs = resource_occs.exclude(pk=exclude_resource_node_occ_id)
    active_ids.update(resource_occs.values_list("guests__id", flat=True))
    remaining_ids = [guest_id for guest_id in candidate_ids if guest_id not in active_ids]
    if remaining_ids:
        active_ids.update(collect_active_battle_lease_guest_ids(remaining_ids, grace_seconds=grace_seconds))
    return active_ids


def find_orphaned_deployed_guest_ids(
    candidate_ids: list[int],
    *,
    grace_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
) -> list[int]:
    if not candidate_ids:
        return []

    active_ids = collect_active_deployment_guest_ids(candidate_ids, grace_seconds=grace_seconds)
    return [guest_id for guest_id in candidate_ids if guest_id not in active_ids]


def _resolve_orphaned_deployed_guest_ids(
    candidate_ids: list[int],
    *,
    find_orphaned_deployed_guest_ids_fn: Callable[..., list[int]],
    grace_seconds: int,
) -> list[int]:
    if grace_seconds == ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS:
        return find_orphaned_deployed_guest_ids_fn(candidate_ids)
    return find_orphaned_deployed_guest_ids_fn(candidate_ids, grace_seconds=grace_seconds)


def record_orphaned_guest_recovery(
    orphaned_ids: list[int],
    recovered_count: int,
    *,
    logger_override=None,
    increment_counter_fn: Callable[[str], None] = increment_degraded_counter,
) -> None:
    if recovered_count <= 0:
        return

    increment_counter_fn(BATTLE_ORPHANED_DEPLOYED_RECOVERY_COUNTER)
    active_logger = logger_override or logger
    active_logger.warning(
        "Recovered orphaned deployed guests before battle reuse: guest_ids=%s count=%s counter=%s",
        orphaned_ids,
        recovered_count,
        BATTLE_ORPHANED_DEPLOYED_RECOVERY_COUNTER,
    )


def recover_orphaned_deployed_guests(
    *,
    guest_model: type[Guest] = Guest,
    deployed_status: str = GuestStatus.DEPLOYED,
    idle_status: str = GuestStatus.IDLE,
    guest_ids: list[int] | None = None,
    grace_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
    find_orphaned_deployed_guest_ids_fn: Callable[..., list[int]] = find_orphaned_deployed_guest_ids,
    record_orphaned_guest_recovery_fn: Callable[[list[int], int], None],
) -> int:
    with transaction.atomic():
        deployed_guests = guest_model.objects.filter(status=deployed_status)
        if guest_ids is not None:
            deployed_guests = deployed_guests.filter(id__in=guest_ids)

        locked_deployed_guests = list(deployed_guests.select_for_update().order_by("id"))
        candidate_ids = [guest.id for guest in locked_deployed_guests]
        if not candidate_ids:
            return 0

        orphaned_ids = _resolve_orphaned_deployed_guest_ids(
            candidate_ids,
            find_orphaned_deployed_guest_ids_fn=find_orphaned_deployed_guest_ids_fn,
            grace_seconds=grace_seconds,
        )
        if not orphaned_ids:
            return 0

        orphaned_id_set = set(orphaned_ids)
        guests_to_release = [
            guest for guest in locked_deployed_guests if guest.id in orphaned_id_set and guest.status == deployed_status
        ]
        resumed_guests = []
        for guest in guests_to_release:
            transition = prepare_guest_status_transition(guest, idle_status)
            if transition.resumed_training:
                resumed_guests.append(guest)
        if guests_to_release:
            guest_model.objects.bulk_update(guests_to_release, GUEST_STATUS_UPDATE_FIELDS)
        recovered_count = len(guests_to_release)
        schedule_resumed_guest_trainings(resumed_guests, source="battle_orphan_release")
    record_orphaned_guest_recovery_fn(orphaned_ids, recovered_count)
    return recovered_count


def recover_orphaned_locked_guest_statuses(
    locked_guests: list[Guest],
    *,
    guest_model: type[Guest] = Guest,
    deployed_status: str = GuestStatus.DEPLOYED,
    idle_status: str = GuestStatus.IDLE,
    grace_seconds: int = ORPHAN_DEPLOYED_GUEST_GRACE_SECONDS,
    find_orphaned_deployed_guest_ids_fn: Callable[..., list[int]] = find_orphaned_deployed_guest_ids,
    record_orphaned_guest_recovery_fn: Callable[[list[int], int], None],
) -> int:
    deployed_ids = [
        guest.id for guest in locked_guests if getattr(guest, "status", None) == deployed_status and guest.id
    ]
    orphaned_ids = set(
        _resolve_orphaned_deployed_guest_ids(
            deployed_ids,
            find_orphaned_deployed_guest_ids_fn=find_orphaned_deployed_guest_ids_fn,
            grace_seconds=grace_seconds,
        )
    )
    if not orphaned_ids:
        return 0

    guests_to_release = [
        guest
        for guest in locked_guests
        if guest.id in orphaned_ids and getattr(guest, "status", None) == deployed_status
    ]
    resumed_guests = []
    for guest in guests_to_release:
        transition = prepare_guest_status_transition(guest, idle_status)
        if transition.resumed_training:
            resumed_guests.append(guest)
    if guests_to_release:
        guest_model.objects.bulk_update(guests_to_release, GUEST_STATUS_UPDATE_FIELDS)
    recovered_count = len(guests_to_release)
    record_orphaned_guest_recovery_fn(sorted(orphaned_ids), recovered_count)
    schedule_resumed_guest_trainings(resumed_guests, source="battle_orphan_release")
    return recovered_count
