"""Pairwise temporary economic soft-isolation restrictions for anti-alt Tier 2 enforcement."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import AntiAltSoftRestriction, User
from core.config import ANTI_ALT


def normalize_user_pair(user_id_1: int, user_id_2: int) -> tuple[int, int]:
    uid_1 = int(user_id_1)
    uid_2 = int(user_id_2)
    if uid_1 <= 0 or uid_2 <= 0:
        raise ValueError("user IDs must be positive integers")
    if uid_1 == uid_2:
        raise ValueError("user IDs must be distinct")
    return (uid_1, uid_2) if uid_1 < uid_2 else (uid_2, uid_1)


def create_or_renew_soft_restriction(
    *,
    user_id_1: int,
    user_id_2: int,
    restriction_type: str,
    duration_days: int | None = None,
    cluster_key: str = "",
    rule_version: str = "",
    reason: str = "",
    now: datetime | None = None,
) -> tuple[AntiAltSoftRestriction, bool]:
    """Create or re-activate a pairwise soft restriction without sliding unexpired ACTIVE rows.

    Returns ``(restriction, newly_activated)`` so callers only send player notices when
    a restriction is newly created or re-activated after expiry/revocation.
    """
    user_a_id, user_b_id = normalize_user_pair(user_id_1, user_id_2)
    current = timezone.now() if now is None else now
    effective_days = (
        max(1, int(duration_days))
        if duration_days is not None
        else max(1, int(getattr(settings, "ANTI_ALT_SOFT_ISOLATE_DAYS", ANTI_ALT.SOFT_ISOLATE_DAYS)))
    )
    new_expires_at = current + timedelta(days=effective_days)
    trimmed_cluster_key = str(cluster_key or "")[:64]
    trimmed_rule_version = str(rule_version or "")[:32]
    trimmed_reason = str(reason or "")[:255]

    with transaction.atomic():
        # Serialize pair creation on the lower-PK User row so concurrent calls cannot insert
        # duplicate ACTIVE rows (MySQL 8 lacks partial unique constraints on status='active').
        User.objects.select_for_update().filter(pk__in=(user_a_id, user_b_id)).order_by("pk").only("pk").first()
        existing = (
            AntiAltSoftRestriction.objects.select_for_update()
            .filter(
                user_a_id=user_a_id,
                user_b_id=user_b_id,
                restriction_type=restriction_type,
                status=AntiAltSoftRestriction.Status.ACTIVE,
            )
            .order_by("-expires_at", "-id")
            .first()
        )
        if existing is not None:
            if existing.expires_at > current:
                # Keep the original expiry window so 30-min scans never slide soft locks forever.
                return existing, False
            existing.expires_at = new_expires_at
            if trimmed_cluster_key:
                existing.cluster_key = trimmed_cluster_key
            if trimmed_rule_version:
                existing.rule_version = trimmed_rule_version
            if trimmed_reason:
                existing.reason = trimmed_reason
            existing.save(update_fields=("expires_at", "cluster_key", "rule_version", "reason", "updated_at"))
            return existing, True

        created = AntiAltSoftRestriction.objects.create(
            user_a_id=user_a_id,
            user_b_id=user_b_id,
            restriction_type=restriction_type,
            cluster_key=trimmed_cluster_key,
            rule_version=trimmed_rule_version,
            reason=trimmed_reason,
            status=AntiAltSoftRestriction.Status.ACTIVE,
            expires_at=new_expires_at,
        )
        return created, True


def has_active_soft_restriction(
    user_id_1: int,
    user_id_2: int,
    restriction_type: str | None = None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if an unexpired active soft restriction currently applies to the user pair."""
    if not user_id_1 or not user_id_2 or int(user_id_1) == int(user_id_2):
        return False
    user_a_id, user_b_id = normalize_user_pair(user_id_1, user_id_2)
    current = timezone.now() if now is None else now
    qs = AntiAltSoftRestriction.objects.filter(
        user_a_id=user_a_id,
        user_b_id=user_b_id,
        status=AntiAltSoftRestriction.Status.ACTIVE,
        expires_at__gt=current,
    )
    if restriction_type:
        qs = qs.filter(restriction_type=restriction_type)
    return qs.exists()


def expire_due_soft_restrictions(*, now: datetime | None = None, batch_size: int = 500, max_batches: int = 20) -> int:
    """Mark all overdue active soft restrictions as expired."""
    current = timezone.now() if now is None else now
    normalized_batch_size = max(1, int(batch_size))
    total_expired = 0
    for _ in range(max(1, int(max_batches))):
        due_ids = list(
            AntiAltSoftRestriction.objects.filter(
                status=AntiAltSoftRestriction.Status.ACTIVE,
                expires_at__lte=current,
            )
            .order_by("pk")
            .values_list("pk", flat=True)[:normalized_batch_size]
        )
        if not due_ids:
            break
        updated = AntiAltSoftRestriction.objects.filter(
            pk__in=due_ids,
            status=AntiAltSoftRestriction.Status.ACTIVE,
            expires_at__lte=current,
        ).update(status=AntiAltSoftRestriction.Status.EXPIRED, updated_at=current)
        total_expired += int(updated)
        if len(due_ids) < normalized_batch_size:
            break
    return total_expired


def revoke_restrictions_for_users(
    user_ids: Iterable[int],
    *,
    restriction_type: str | None = None,
    include_external: bool = False,
    now: datetime | None = None,
) -> int:
    """Revoke active soft restrictions strictly within ``user_ids`` (unless ``include_external=True``)."""
    normalized_set: set[int] = set()
    for uid in user_ids:
        try:
            parsed = int(uid)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            normalized_set.add(parsed)
    normalized_ids = sorted(normalized_set)
    if not normalized_ids:
        return 0
    if not include_external and len(normalized_ids) < 2:
        return 0
    current = timezone.now() if now is None else now
    pair_filter = (
        (Q(user_a_id__in=normalized_ids) | Q(user_b_id__in=normalized_ids))
        if include_external
        else (Q(user_a_id__in=normalized_ids) & Q(user_b_id__in=normalized_ids))
    )
    qs = AntiAltSoftRestriction.objects.filter(
        pair_filter,
        status=AntiAltSoftRestriction.Status.ACTIVE,
    )
    if restriction_type:
        qs = qs.filter(restriction_type=restriction_type)
    return int(qs.update(status=AntiAltSoftRestriction.Status.REVOKED, updated_at=current))
