"""Self-service ban appeals and relationship-scoped anti-alt exemption groups."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import (
    AccountBanAppeal,
    AccountSanction,
    AltDetectionCluster,
    AntiAltExemptGroup,
    AntiAltExemptGroupMember,
    User,
)

from .restrictions import revoke_restrictions_for_users

logger = logging.getLogger(__name__)

APPEAL_TOKEN_SALT = "accounts.anti_alt.appeal.v1"
APPEAL_TOKEN_DEFAULT_MAX_AGE_SECONDS = 7 * 86400
MAX_PLAYER_NOTE_LENGTH = 1000
MAX_RESOLUTION_NOTE_LENGTH = 500


def issue_appeal_token(user_id: int, sanction_id: int | None = None) -> str:
    """Sign a short-lived token allowing a banned player to submit an appeal without login."""
    uid = int(user_id)
    if uid <= 0:
        raise ValueError("user_id must be a positive integer")
    sid = int(sanction_id) if sanction_id is not None else None
    if sid is not None and sid <= 0:
        raise ValueError("sanction_id must be a positive integer or None")
    signer = TimestampSigner(salt=APPEAL_TOKEN_SALT)
    return signer.sign_object({"user_id": uid, "sanction_id": sid})


def verify_appeal_token(
    token: str,
    *,
    max_age: int = APPEAL_TOKEN_DEFAULT_MAX_AGE_SECONDS,
) -> dict[str, int | None] | None:
    """Verify and parse an appeal token. Returns {'user_id': int, 'sanction_id': int | None} or None."""
    if not isinstance(token, str) or not token.strip():
        return None
    signer = TimestampSigner(salt=APPEAL_TOKEN_SALT)
    try:
        payload: Any = signer.unsign_object(token.strip(), max_age=max(60, int(max_age)))
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    raw_user_id = payload.get("user_id")
    raw_sanction_id = payload.get("sanction_id")
    if isinstance(raw_user_id, bool) or not isinstance(raw_user_id, int) or raw_user_id <= 0:
        return None
    if raw_sanction_id is not None and (
        isinstance(raw_sanction_id, bool) or not isinstance(raw_sanction_id, int) or raw_sanction_id <= 0
    ):
        return None
    return {"user_id": raw_user_id, "sanction_id": raw_sanction_id}


def _normalize_user_ids(user_ids: Iterable[int]) -> list[int]:
    normalized: set[int] = set()
    for item in user_ids:
        try:
            uid = int(item)
        except (TypeError, ValueError):
            continue
        if uid > 0:
            normalized.add(uid)
    return sorted(normalized)


def _active_exempt_groups_qs(*, now: datetime):
    return AntiAltExemptGroup.objects.filter(is_active=True).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))


def load_exempt_group_member_sets(*, now: datetime | None = None) -> list[set[int]]:
    """Load member user_id sets for every currently active unexpired exemption group."""
    current = timezone.now() if now is None else now
    active_group_ids = list(_active_exempt_groups_qs(now=current).values_list("pk", flat=True))
    if not active_group_ids:
        return []
    members_by_group: dict[int, set[int]] = defaultdict(set)
    for group_id, user_id in AntiAltExemptGroupMember.objects.filter(group_id__in=active_group_ids).values_list(
        "group_id", "user_id"
    ):
        members_by_group[int(group_id)].add(int(user_id))
    return [mset for mset in members_by_group.values() if len(mset) >= 2]


def load_exempt_user_pairs(*, now: datetime | None = None) -> set[tuple[int, int]]:
    """Return normalized (min(u,v), max(u,v)) pairs exempted by active relationship groups."""
    pairs: set[tuple[int, int]] = set()
    for member_set in load_exempt_group_member_sets(now=now):
        ordered = sorted(member_set)
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                pairs.add((ordered[i], ordered[j]))
    return pairs


def is_users_covered_by_exempt_group(
    user_ids: Iterable[int],
    *,
    now: datetime | None = None,
    exempt_group_sets: list[set[int]] | None = None,
) -> bool:
    """Return True if all given user IDs are contained within a single active exempt group."""
    member_set = set(_normalize_user_ids(user_ids))
    if not member_set:
        return False
    groups = load_exempt_group_member_sets(now=now) if exempt_group_sets is None else exempt_group_sets
    return any(group_members and member_set.issubset(group_members) for group_members in groups)


def create_exempt_group_for_users(
    user_ids: Iterable[int],
    *,
    source_cluster_key: str = "",
    label: str = "",
    note: str = "",
    created_by: User | None = None,
    expires_at: datetime | None = None,
    upgrade_to_permanent: bool = False,
    now: datetime | None = None,
) -> AntiAltExemptGroup | None:
    """Idempotently create a pairwise exemption group covering only the specified known users."""
    normalized_ids = _normalize_user_ids(user_ids)
    if len(normalized_ids) < 2:
        return None
    target_set = set(normalized_ids)
    current = timezone.now() if now is None else now
    trimmed_key = str(source_cluster_key or "")[:64]
    trimmed_label = str(
        label or (f"团伙豁免 {trimmed_key[:10]}" if trimmed_key else f"关系豁免 ({len(normalized_ids)}人)")
    )[:128]
    trimmed_note = str(note or "")[:500]

    with transaction.atomic():
        # Serialize concurrent exempt-group creation in ascending User PK order.
        list(User.objects.select_for_update().filter(pk__in=normalized_ids).order_by("pk").only("pk"))
        candidate_group_ids = list(
            _active_exempt_groups_qs(now=current)
            .filter(members__user_id__in=normalized_ids)
            .values_list("pk", flat=True)
            .distinct()
        )
        if candidate_group_ids:
            members_by_group: dict[int, set[int]] = defaultdict(set)
            for gid, uid in AntiAltExemptGroupMember.objects.filter(group_id__in=candidate_group_ids).values_list(
                "group_id", "user_id"
            ):
                members_by_group[int(gid)].add(int(uid))
            for gid, member_set in members_by_group.items():
                if target_set == member_set:
                    existing = AntiAltExemptGroup.objects.select_for_update().get(pk=gid)
                    update_fields: list[str] = []
                    if trimmed_key and not existing.source_cluster_key:
                        existing.source_cluster_key = trimmed_key
                        update_fields.append("source_cluster_key")
                    if trimmed_note:
                        if not existing.note:
                            existing.note = trimmed_note
                            update_fields.append("note")
                        elif trimmed_note not in existing.note:
                            merged_note = f"{existing.note}；{trimmed_note}"[:500]
                            if merged_note != existing.note:
                                existing.note = merged_note
                                update_fields.append("note")
                    if upgrade_to_permanent and existing.expires_at is not None:
                        existing.expires_at = None
                        update_fields.append("expires_at")
                    elif expires_at is not None and (
                        existing.expires_at is not None and expires_at > existing.expires_at
                    ):
                        existing.expires_at = expires_at
                        update_fields.append("expires_at")
                    if update_fields:
                        update_fields.append("updated_at")
                        existing.save(update_fields=update_fields)
                    return existing

        group = AntiAltExemptGroup.objects.create(
            label=trimmed_label,
            source_cluster_key=trimmed_key,
            is_active=True,
            note=trimmed_note,
            created_by=created_by,
            expires_at=expires_at,
        )
        AntiAltExemptGroupMember.objects.bulk_create(
            [AntiAltExemptGroupMember(group=group, user_id=uid) for uid in normalized_ids],
            ignore_conflicts=True,
        )
        return group


def _resolve_latest_active_ban_sanction(user: User) -> AccountSanction | None:
    return (
        AccountSanction.objects.select_related("cluster")
        .filter(
            user_id=user.pk,
            status=AccountSanction.Status.ACTIVE,
            action_type__in=(
                AccountSanction.ActionType.ALT_BAN,
                AccountSanction.ActionType.MAIN_TEMP_BAN,
                AccountSanction.ActionType.MANUAL_BAN,
            ),
        )
        .order_by("-starts_at", "-id")
        .first()
    )


def submit_ban_appeal(
    user: User,
    reason_category: str,
    player_note: str,
    sanction: AccountSanction | None = None,
    *,
    now: datetime | None = None,
) -> tuple[AccountBanAppeal, bool]:
    """Create a pending ban appeal for a currently banned user (idempotent if PENDING exists)."""
    current = timezone.now() if now is None else now
    valid_categories = set(AccountBanAppeal.ReasonCategory.values)
    normalized_category = str(reason_category or "").strip()
    if normalized_category not in valid_categories:
        raise ValueError("无效的申诉原因分类")
    normalized_note = str(player_note or "").strip()[:MAX_PLAYER_NOTE_LENGTH]

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if not locked_user.is_currently_banned(now=current):
            raise ValueError("当前账号未处于封禁状态，无需提交申诉")

        existing = (
            AccountBanAppeal.objects.filter(
                user_id=locked_user.pk,
                status=AccountBanAppeal.Status.PENDING,
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if existing is not None:
            return existing, False

        resolved_sanction = sanction
        if resolved_sanction is not None and int(resolved_sanction.user_id) != int(locked_user.pk):
            raise ValueError("处罚记录与申诉账号不匹配")
        if resolved_sanction is None:
            resolved_sanction = _resolve_latest_active_ban_sanction(locked_user)

        cluster_key = ""
        if resolved_sanction is not None and resolved_sanction.cluster_id:
            cluster = resolved_sanction.cluster
            if cluster is not None:
                cluster_key = str(cluster.cluster_key or "")[:64]

        appeal = AccountBanAppeal.objects.create(
            user=locked_user,
            sanction=resolved_sanction,
            cluster_key=cluster_key,
            reason_category=normalized_category,
            player_note=normalized_note,
            status=AccountBanAppeal.Status.PENDING,
        )
        return appeal, True


def _collect_cluster_member_ids(cluster: AltDetectionCluster) -> set[int]:
    member_ids: set[int] = set()
    for raw_list in (cluster.member_user_ids, cluster.kept_user_ids, cluster.banned_alt_user_ids):
        if isinstance(raw_list, list):
            for item in raw_list:
                try:
                    uid = int(item)
                except (TypeError, ValueError):
                    continue
                if uid > 0:
                    member_ids.add(uid)
    if cluster.primary_user_id:
        member_ids.add(int(cluster.primary_user_id))
    return member_ids


def approve_ban_appeal_detailed(
    appeal: AccountBanAppeal,
    reviewer: User | None,
    resolution_note: str = "",
    *,
    now: datetime | None = None,
) -> tuple[bool, int, str]:
    """Approve a pending appeal with strict lock ordering and superseding-ban checks.

    Returns ``(approved, restored_count, outcome_code)``.
    """
    from .sanctions import restore_user_account

    current = timezone.now() if now is None else now
    note = (str(resolution_note or "").strip() or f"申诉 #{appeal.pk} 审核通过并建立关系豁免组")[
        :MAX_RESOLUTION_NOTE_LENGTH
    ]
    active_ban_types = (
        AccountSanction.ActionType.ALT_BAN,
        AccountSanction.ActionType.MAIN_TEMP_BAN,
        AccountSanction.ActionType.MANUAL_BAN,
    )

    with transaction.atomic():
        # Lock only the appeal row first to avoid outer-join lock-order deadlocks (and PG NotSupportedError).
        locked_appeal = AccountBanAppeal.objects.select_for_update().get(pk=appeal.pk)
        if locked_appeal.status != AccountBanAppeal.Status.PENDING:
            return False, 0, "not_pending"

        appealed_sanction: AccountSanction | None = None
        linked_cluster: AltDetectionCluster | None = None
        if locked_appeal.sanction_id:
            appealed_sanction = AccountSanction.objects.filter(pk=locked_appeal.sanction_id).first()
            if appealed_sanction is not None and appealed_sanction.cluster_id:
                linked_cluster = AltDetectionCluster.objects.filter(pk=appealed_sanction.cluster_id).first()
        if linked_cluster is None and locked_appeal.cluster_key:
            linked_cluster = (
                AltDetectionCluster.objects.filter(cluster_key=locked_appeal.cluster_key)
                .order_by("-enforced_at", "-detected_at", "-id")
                .first()
            )

        target_user_ids: set[int] = {int(locked_appeal.user_id)}
        cluster_key = str(locked_appeal.cluster_key or "")
        if linked_cluster is not None:
            target_user_ids.update(_collect_cluster_member_ids(linked_cluster))
            cluster_key = str(linked_cluster.cluster_key or cluster_key)

        # Lock every candidate User row in ascending PK order BEFORE reading active sanctions.
        locked_members = list(User.objects.select_for_update().filter(pk__in=sorted(target_user_ids)).order_by("pk"))
        locked_member_ids = {int(m.pk) for m in locked_members}

        active_bans = list(
            AccountSanction.objects.filter(
                user_id__in=locked_member_ids,
                action_type__in=active_ban_types,
                status=AccountSanction.Status.ACTIVE,
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=current))
            .values("id", "user_id", "action_type", "cluster_id")
        )
        manual_ban_user_ids = {
            int(row["user_id"]) for row in active_bans if row["action_type"] == AccountSanction.ActionType.MANUAL_BAN
        }
        skipped_manual_ban_ids = sorted(manual_ban_user_ids)
        if int(locked_appeal.user_id) in manual_ban_user_ids:
            logger.warning(
                "Refused to approve appeal %s because appellant holds active MANUAL_BAN: skipped=%s",
                locked_appeal.pk,
                skipped_manual_ban_ids,
            )
            return False, 0, "blocked_manual_ban"

        # Guard against approving a stale appeal whose appealed sanction was superseded by another cluster's ban.
        superseded_user_ids: set[int] = set()
        allowed_cluster_id = int(linked_cluster.pk) if linked_cluster is not None else None
        appealed_sanction_id = int(locked_appeal.sanction_id) if locked_appeal.sanction_id else None
        if appealed_sanction_id is not None:
            appellant_active_bans = [row for row in active_bans if int(row["user_id"]) == int(locked_appeal.user_id)]
            appealed_is_active = any(int(row["id"]) == appealed_sanction_id for row in appellant_active_bans)
            if not appealed_is_active and appellant_active_bans:
                logger.warning(
                    "Refused to approve stale appeal %s because sanction %s is inactive and superseded by %s",
                    locked_appeal.pk,
                    appealed_sanction_id,
                    [int(row["id"]) for row in appellant_active_bans],
                )
                return False, 0, "superseded_by_other_ban"
        if allowed_cluster_id is not None:
            for row in active_bans:
                row_uid = int(row["user_id"])
                row_cid = int(row["cluster_id"]) if row["cluster_id"] is not None else None
                if row_cid is not None and row_cid != allowed_cluster_id:
                    superseded_user_ids.add(row_uid)
        if int(locked_appeal.user_id) in superseded_user_ids:
            logger.warning(
                "Refused to approve appeal %s because appellant holds active ban from another cluster: user_id=%s",
                locked_appeal.pk,
                locked_appeal.user_id,
            )
            return False, 0, "superseded_by_other_ban"

        excluded_user_ids = manual_ban_user_ids | superseded_user_ids
        eligible_members = [m for m in locked_members if int(m.pk) not in excluded_user_ids]
        eligible_user_ids = {int(m.pk) for m in eligible_members}
        if not eligible_user_ids:
            logger.warning(
                "Refused to approve appeal %s because no eligible members remain: skipped_manual=%s skipped_other=%s",
                locked_appeal.pk,
                skipped_manual_ban_ids,
                sorted(superseded_user_ids),
            )
            return False, 0, "blocked_manual_ban" if skipped_manual_ban_ids else "superseded_by_other_ban"

        restored_count = 0
        for member in eligible_members:
            changed = restore_user_account(
                member,
                admin_user=reviewer,
                restore_note=note[:255],
                grant_exempt=False,
                clear_warnings=True,
                now=current,
            )
            if changed:
                restored_count += 1

        if skipped_manual_ban_ids:
            skip_suffix = f"（跳过活跃手动封禁账号：{','.join(str(uid) for uid in skipped_manual_ban_ids)}）"
            note = f"{note[: max(0, MAX_RESOLUTION_NOTE_LENGTH - len(skip_suffix))]}{skip_suffix}"
            logger.warning(
                "Skipped manual-banned users while approving appeal %s: user_ids=%s",
                locked_appeal.pk,
                skipped_manual_ban_ids,
            )
        skipped_other_ids = sorted(superseded_user_ids - manual_ban_user_ids)
        if skipped_other_ids:
            other_suffix = f"（跳过其他团伙活跃封禁账号：{','.join(str(uid) for uid in skipped_other_ids)}）"
            note = f"{note[: max(0, MAX_RESOLUTION_NOTE_LENGTH - len(other_suffix))]}{other_suffix}"

        if len(eligible_user_ids) >= 2:
            create_exempt_group_for_users(
                eligible_user_ids,
                source_cluster_key=cluster_key,
                label=f"申诉 #{locked_appeal.pk} 豁免组",
                note=note,
                created_by=reviewer,
                upgrade_to_permanent=True,
                now=current,
            )
        if eligible_user_ids:
            revoke_restrictions_for_users(eligible_user_ids, now=current)

        if linked_cluster is not None and not excluded_user_ids:
            locked_cluster = AltDetectionCluster.objects.select_for_update().filter(pk=linked_cluster.pk).first()
            if locked_cluster is not None:
                locked_cluster.status = AltDetectionCluster.Status.RESTORED_EXEMPT
                locked_cluster.save(update_fields=("status", "updated_at"))

        locked_appeal.status = AccountBanAppeal.Status.APPROVED
        locked_appeal.resolution_note = note
        locked_appeal.reviewed_by = reviewer
        locked_appeal.reviewed_at = current
        locked_appeal.save(update_fields=("status", "resolution_note", "reviewed_by", "reviewed_at", "updated_at"))

    appeal.status = AccountBanAppeal.Status.APPROVED
    appeal.resolution_note = note
    appeal.reviewed_by = reviewer
    appeal.reviewed_at = current
    return True, restored_count, "approved"


def approve_ban_appeal(
    appeal: AccountBanAppeal,
    reviewer: User | None,
    resolution_note: str = "",
    *,
    now: datetime | None = None,
) -> tuple[bool, int]:
    """Approve a pending appeal: unban user/cluster without global exempt and create exempt group."""
    ok, restored_count, _outcome = approve_ban_appeal_detailed(
        appeal,
        reviewer=reviewer,
        resolution_note=resolution_note,
        now=now,
    )
    return ok, restored_count


def reject_ban_appeal(
    appeal: AccountBanAppeal,
    reviewer: User | None,
    resolution_note: str = "",
    *,
    now: datetime | None = None,
) -> bool:
    """Reject a pending appeal with audit trail."""
    current = timezone.now() if now is None else now
    note = (str(resolution_note or "").strip() or "核实相关记录后，本次申诉未获通过")[:MAX_RESOLUTION_NOTE_LENGTH]

    with transaction.atomic():
        locked_appeal = AccountBanAppeal.objects.select_for_update().get(pk=appeal.pk)
        if locked_appeal.status != AccountBanAppeal.Status.PENDING:
            return False
        locked_appeal.status = AccountBanAppeal.Status.REJECTED
        locked_appeal.resolution_note = note
        locked_appeal.reviewed_by = reviewer
        locked_appeal.reviewed_at = current
        locked_appeal.save(update_fields=("status", "resolution_note", "reviewed_by", "reviewed_at", "updated_at"))

    appeal.status = AccountBanAppeal.Status.REJECTED
    appeal.resolution_note = note
    appeal.reviewed_by = reviewer
    appeal.reviewed_at = current
    return True
