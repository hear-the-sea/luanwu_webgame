from __future__ import annotations

from core.exceptions import BattlePreparationError
from guests.models import Guest, GuestStatus
from guests.services.status import persist_guest_status_transitions


def _coerce_positive_id(raw_id, *, contract_name: str) -> int:
    try:
        parsed_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"broken {contract_name} contract") from exc
    if parsed_id <= 0:
        raise AssertionError(f"broken {contract_name} contract")
    return parsed_id


def collect_guest_ids(guests: list[Guest]) -> list[int]:
    return [
        _coerce_positive_id(getattr(guest, "id", None), contract_name="battle guest id") for guest in guests if guest.pk
    ]


def collect_manor_ids(manor, *guest_groups: list[Guest] | None) -> list[int]:
    manor_ids: set[int] = set()
    if getattr(manor, "pk", None):
        manor_ids.add(_coerce_positive_id(getattr(manor, "pk", None), contract_name="battle manor id"))

    for guests in guest_groups:
        for guest in guests or []:
            guest_manor_id = getattr(guest, "manor_id", None)
            if guest_manor_id is None:
                guest_manor = getattr(guest, "manor", None)
                guest_manor_id = getattr(guest_manor, "pk", None)
            if guest_manor_id is None:
                continue
            manor_ids.add(_coerce_positive_id(guest_manor_id, contract_name="battle guest manor id"))
    return sorted(manor_ids)


def lock_manor_rows(manor_ids: list[int]) -> None:
    if not manor_ids:
        return

    from gameplay.models import Manor

    locked_ids = set(
        Manor.objects.select_for_update().filter(pk__in=manor_ids).order_by("id").values_list("id", flat=True)
    )
    missing_ids = [manor_id for manor_id in manor_ids if manor_id not in locked_ids]
    if missing_ids:
        raise BattlePreparationError("目标或出战庄园信息已失效，请刷新后重试")


def lock_guest_rows(guest_ids: list[int]) -> list[Guest]:
    return list(Guest.objects.select_for_update().filter(id__in=guest_ids).order_by("id"))


def validate_locked_guest_statuses(locked_guests: list[Guest]) -> None:
    for guest in locked_guests:
        if guest.status == GuestStatus.DEPLOYED:
            raise BattlePreparationError(f"门客「{guest.display_name}」正在战事中，请稍后再试")
        if guest.status == GuestStatus.ARENA:
            raise BattlePreparationError(f"门客「{guest.display_name}」正在演武竞技中，无法出战")
        if guest.status == GuestStatus.WORKING:
            raise BattlePreparationError(f"门客「{guest.display_name}」正在打工，无法出战")
        if guest.status == GuestStatus.INJURED:
            raise BattlePreparationError(f"门客「{guest.display_name}」处于重伤状态，请先治疗后再出战")


def load_locked_battle_participants(
    guest_ids: list[int],
    *,
    primary_guest_ids: list[int],
    secondary_guest_ids: list[int],
    lock_guest_rows_fn=lock_guest_rows,
) -> tuple[list[Guest], list[Guest], list[Guest]]:
    locked_guests = lock_guest_rows_fn(guest_ids)
    locked_guest_map = {guest.id: guest for guest in locked_guests}
    missing_guest_ids = [guest_id for guest_id in guest_ids if guest_id not in locked_guest_map]
    if missing_guest_ids:
        raise BattlePreparationError("部分门客已离开庄园或不存在，请重新选择阵容")

    locked_primary = [locked_guest_map[guest_id] for guest_id in primary_guest_ids]
    locked_secondary = [locked_guest_map[guest_id] for guest_id in secondary_guest_ids]
    locked_participants = list({guest.id: guest for guest in locked_primary + locked_secondary}.values())
    return locked_primary, locked_secondary, locked_participants


def mark_locked_guests_deployed(locked_guests: list[Guest]) -> None:
    persist_guest_status_transitions(
        locked_guests,
        GuestStatus.DEPLOYED,
        source="battle_deploy",
    )


_REFRESH_SCALAR_FIELDS = (
    "status",
    "current_hp",
    "last_hp_recovery_at",
    "injury_loyalty_processed_at",
    "training_complete_at",
    "training_remaining_seconds",
    "training_target_level",
)


def sync_guest_instances_from_locked(guests: list[Guest], locked_participants: list[Guest]) -> None:
    """用刚刚锁定并落库的门客实例同步内存标量字段，避免事务提交后再回查一次 guests 表。"""
    locked_by_id = {int(guest.pk): guest for guest in locked_participants if guest.pk}
    if not locked_by_id:
        return
    for guest in guests:
        if not guest.pk:
            continue
        source = locked_by_id.get(int(guest.pk))
        if source is None:
            continue
        for field in _REFRESH_SCALAR_FIELDS:
            setattr(guest, field, getattr(source, field))


def refresh_guest_instances(guests: list[Guest]) -> None:
    """刷新已锁门客状态标量字段，保留已预加载的 template/skills/gear_items 缓存。"""
    guest_ids = [int(guest.pk) for guest in guests if guest.pk]
    if not guest_ids:
        return
    rows_by_id = {
        int(row["id"]): row for row in Guest.objects.filter(id__in=guest_ids).values("id", *_REFRESH_SCALAR_FIELDS)
    }
    for guest in guests:
        if not guest.pk:
            continue
        row = rows_by_id.get(int(guest.pk))
        if row is None:
            continue
        for field in _REFRESH_SCALAR_FIELDS:
            setattr(guest, field, row[field])


def release_deployed_guests(guest_ids: list[int], *, locked_guests: list[Guest] | None = None) -> None:
    if locked_guests is not None:
        id_set = set(guest_ids)
        target_guests = [
            guest for guest in locked_guests if guest.pk in id_set and guest.status == GuestStatus.DEPLOYED
        ]
    else:
        target_guests = list(
            Guest.objects.select_for_update().filter(id__in=guest_ids, status=GuestStatus.DEPLOYED).order_by("id")
        )
    if not target_guests:
        return
    persist_guest_status_transitions(
        target_guests,
        GuestStatus.IDLE,
        source="battle_release",
    )
