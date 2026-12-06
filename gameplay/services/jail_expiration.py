"""监牢俘虏有效期与过期释放工具。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

from django.db import transaction
from django.utils import timezone

from core.utils.db_locks import self_lock_targets
from gameplay.constants import PVPConstants
from gameplay.models import BotProfile, JailPrisoner, Manor
from guests.services.world_unique import release_world_unique_prisoners

JAIL_MAX_HOLD_DAYS = int(PVPConstants.JAIL_MAX_HOLD_DAYS)
JAIL_MAX_HOLD_DURATION = timedelta(days=JAIL_MAX_HOLD_DAYS)


def normalize_jail_time(value: datetime | None = None, *, field: str = "as_of") -> datetime:
    """Normalize a jail reference time to aware UTC."""
    resolved = timezone.now() if value is None else value
    if not isinstance(resolved, datetime) or timezone.is_naive(resolved):
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return resolved.astimezone(UTC)


def prisoner_expires_at(captured_at: datetime | None) -> datetime | None:
    """Return the exact expiry instant for a prisoner captured at ``captured_at``."""
    if captured_at is None or not isinstance(captured_at, datetime):
        return None
    return normalize_jail_time(captured_at, field="captured_at") + JAIL_MAX_HOLD_DURATION


def jail_expiration_cutoff(as_of: datetime | None = None) -> datetime:
    """Return the latest capture time that has reached the holding limit."""
    return normalize_jail_time(as_of) - JAIL_MAX_HOLD_DURATION


def is_prisoner_expired(prisoner: Any, *, as_of: datetime | None = None) -> bool:
    expires_at = prisoner_expires_at(getattr(prisoner, "captured_at", None))
    return expires_at is not None and expires_at <= normalize_jail_time(as_of)


def _is_virtual_captor(captor_id: int) -> bool:
    return BotProfile.objects.filter(manor_id=captor_id).exists()


@transaction.atomic
def release_expired_prisoner_if_needed(
    prisoner: JailPrisoner,
    *,
    as_of: datetime | None = None,
    locked_original_manor: Manor | None = None,
    skip_locked_original_manor: bool = True,
) -> bool:
    """Release one locked held prisoner if its 30-day holding period has ended.

    - 虚拟玩家监牢到期直接销毁（不归还原主，全服唯一门客回野）。
    - 真人监牢到期按原等级与技能归还原主（满员则转 24 小时邮件附件）。
    """
    if prisoner.status != JailPrisoner.Status.HELD or not is_prisoner_expired(prisoner, as_of=as_of):
        return False

    current_time = normalize_jail_time(as_of)
    if _is_virtual_captor(int(prisoner.captor_id)):
        prisoner.status = JailPrisoner.Status.RELEASED
        prisoner.save(update_fields=["status"])
        release_world_unique_prisoners([prisoner.pk])
        return True

    from gameplay.services.jail_return import deliver_prisoner_back_to_original_manor_locked

    deliver_prisoner_back_to_original_manor_locked(
        prisoner,
        reason="expired",
        now=current_time,
        locked_original_manor=locked_original_manor,
        skip_locked_original_manor=skip_locked_original_manor,
    )
    return True


@transaction.atomic
def release_expired_prisoners_for_captor(
    captor: Any,
    *,
    as_of: datetime | None = None,
    locked_manors_by_id: Mapping[int, Manor] | None = None,
    skip_locked_original_manor: bool = True,
) -> int:
    """Release all currently-held expired prisoners for one captor."""
    current_time = normalize_jail_time(as_of)
    cutoff = jail_expiration_cutoff(current_time)
    captor_id = int(getattr(captor, "pk", captor))
    prisoners = list(
        JailPrisoner.objects.select_for_update(of=self_lock_targets())
        .select_related("captor", "original_manor", "guest_template")
        .filter(
            captor_id=captor_id,
            status=JailPrisoner.Status.HELD,
            captured_at__lte=cutoff,
        )
        .order_by("captured_at", "pk")
    )
    if not prisoners:
        return 0

    if _is_virtual_captor(captor_id):
        prisoner_ids = [prisoner.pk for prisoner in prisoners]
        released = JailPrisoner.objects.filter(pk__in=prisoner_ids, status=JailPrisoner.Status.HELD).update(
            status=JailPrisoner.Status.RELEASED
        )
        release_world_unique_prisoners(prisoner_ids)
        return int(released)

    from gameplay.services.jail_return import deliver_prisoner_back_to_original_manor_locked

    known_locked = locked_manors_by_id or {}
    released_count = 0
    for prisoner in prisoners:
        if prisoner.status != JailPrisoner.Status.HELD:
            continue
        deliver_prisoner_back_to_original_manor_locked(
            prisoner,
            reason="expired",
            now=current_time,
            locked_original_manor=known_locked.get(int(prisoner.original_manor_id)),
            skip_locked_original_manor=skip_locked_original_manor,
        )
        released_count += 1
    return released_count
