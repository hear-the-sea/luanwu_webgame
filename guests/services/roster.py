from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from django.db import transaction

from core.exceptions import EquipmentError, GuestError, GuestNotFoundError, GuestNotIdleError, WorldUniqueGuestError
from core.utils.db_locks import self_lock_targets
from gameplay.models import Manor, QiannvProgress

from ..constants import QIANNV_GUEST_KEYS
from ..models import Guest, GuestStatus, WorldUniqueGuest
from . import equipment as equipment_service
from .custom_guest import is_custom_guest
from .status import collect_injury_recovery_occupied_guest_ids
from .world_unique import is_world_unique_guest, release_world_unique_guest_after_dismissal


@dataclass(frozen=True)
class DismissGuestResult:
    guest_name: str
    gear_summary: Counter[str]


def dismiss_guest(guest: Guest) -> DismissGuestResult:
    """按 Manor -> WorldUniqueGuest / QiannvProgress -> Guest 锁序辞退门客并返还装备。"""
    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().filter(pk=guest.manor_id).first()
        if locked_manor is None:
            raise GuestNotFoundError()

        lock_targets = self_lock_targets()
        meta = (
            Guest.objects.filter(pk=guest.pk, manor_id=locked_manor.pk)
            .values("template_id", "template__key", "template__is_world_unique")
            .first()
        )
        if meta is None:
            raise GuestNotFoundError()

        is_unique_candidate = bool(meta["template__is_world_unique"]) or (
            WorldUniqueGuest.objects.filter(owner_guest_id=guest.pk).exists()
        )
        if is_unique_candidate:
            WorldUniqueGuest.objects.select_for_update(of=lock_targets).filter(template_id=meta["template_id"]).first()

        # 提前在锁定 Guest 之前锁定本庄园 QiannvProgress，保证全站统一为
        # Manor -> QiannvProgress -> Guest 锁序，避免与监牢释放倩女持有标记形成 AB-BA 死锁。
        if meta["template__key"] in QIANNV_GUEST_KEYS:
            QiannvProgress.objects.select_for_update().filter(manor_id=locked_manor.pk).first()

        locked_guest = (
            Guest.objects.select_for_update(of=lock_targets)
            .select_related("template")
            .filter(pk=guest.pk, manor_id=locked_manor.pk)
            .first()
        )
        if not locked_guest:
            raise GuestNotFoundError()
        if is_custom_guest(locked_guest):
            raise GuestError("庄主专属门客不可辞退")
        if locked_guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED, GuestStatus.VACATION}:
            raise GuestNotIdleError(locked_guest)
        if collect_injury_recovery_occupied_guest_ids(locked_manor.pk, [locked_guest.pk]):
            raise GuestNotIdleError(locked_guest, message="该门客仍在出征、个人任务或资源点占领中，无法辞退")

        guest_name = locked_guest.display_name
        gear_items = list(locked_guest.gear_items.select_related("template"))
        gear_summary = Counter(gear.template.name for gear in gear_items)
        if any(gear.manor_id != locked_manor.pk for gear in gear_items):
            raise EquipmentError("无法卸下其他庄园的装备")

        if is_world_unique_guest(locked_guest) or is_unique_candidate:
            released = release_world_unique_guest_after_dismissal(
                locked_manor,
                guest_id=locked_guest.pk,
                template_key=locked_guest.template.key,
            )
            if released is None:
                raise WorldUniqueGuestError(message="该全服唯一门客归属状态异常，暂无法辞退，请刷新后重试或联系管理员")
        else:
            template_key = locked_guest.template.key
            equipment_service.return_guest_gear_to_inventory_locked(locked_manor, locked_guest)
            locked_guest.delete()
            if template_key in QIANNV_GUEST_KEYS:
                from gameplay.services.qiannv_rewards import release_dismissed_qiannv_guest_locked

                release_dismissed_qiannv_guest_locked(locked_manor, template_key)

    return DismissGuestResult(guest_name=guest_name, gear_summary=gear_summary)


def switch_guest_avatar(manor: Manor, guest_pk: int, appearance: str) -> bool:
    """在事务行锁内切换门客原形象/易容形象，返回切换后的 use_original_avatar 值。"""
    if appearance not in {"original", "disguise"}:
        raise GuestError("请选择有效的门客形象")
    with transaction.atomic():
        guest = manor.guests.select_for_update().filter(pk=guest_pk).first()
        if guest is None:
            raise GuestNotFoundError()
        if not guest.can_switch_avatar:
            raise GuestError("该门客尚未使用「门客易容卡」或「超级门客易容卡」")
        guest.use_original_avatar = appearance == "original"
        guest.save(update_fields=["use_original_avatar"])
        return bool(guest.use_original_avatar)
