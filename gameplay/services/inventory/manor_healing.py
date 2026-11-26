from __future__ import annotations

from typing import Any

from django.utils import timezone

from core.exceptions import ItemNotConfiguredError, ItemNotUsableError
from core.utils.db_locks import self_lock_targets
from gameplay.models import InventoryItem
from guests import guest_health_rules
from guests.models import Guest, GuestStatus
from guests.query_utils import guest_max_hp_expression
from guests.services import health as guest_health
from guests.services.status import collect_injury_recovery_occupied_guest_ids


def heal_manor_guests_locked(item: InventoryItem, heal_amount: Any) -> dict[str, Any]:
    """在仓库使用事务已锁庄园和库存后，为全体受伤门客批量治疗一次。

    库存统一由调用方扣减；忙碌门客只更新持久血量，不改变状态或战斗快照。
    """
    if isinstance(heal_amount, bool) or not isinstance(heal_amount, int) or heal_amount <= 0:
        raise ItemNotConfiguredError("hp 配置异常")
    guests = list(
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(manor_id=item.manor_id, current_hp__lt=guest_max_hp_expression())
        .order_by("id")
    )
    if not guests:
        raise ItemNotUsableError(item.template.name, message="没有需要恢复生命值的门客")

    now = timezone.now()
    cured_candidate_ids = [
        int(guest.pk)
        for guest in guests
        if guest.status == GuestStatus.INJURED
        and guest_health_rules.should_clear_injured_status(
            current_hp=min(int(guest.max_hp), int(guest.current_hp) + heal_amount),
            max_hp=int(guest.max_hp),
        )
    ]
    occupied_ids = (
        collect_injury_recovery_occupied_guest_ids(int(item.manor_id), cured_candidate_ids)
        if cured_candidate_ids
        else set()
    )

    healed_count = healed_hp = injury_cured_count = 0
    updated_guests: list[Guest] = []
    resumed_guests: list[Guest] = []
    bulk_fields: list[str] = []
    seen_fields: set[str] = set()

    for guest in guests:
        if guest.current_hp >= guest.max_hp:
            continue
        if guest.status in {GuestStatus.IDLE, GuestStatus.INJURED}:
            recovery_status = (
                (GuestStatus.DEPLOYED if int(guest.pk) in occupied_ids else GuestStatus.IDLE)
                if guest.status == GuestStatus.INJURED
                else None
            )
            prepared = guest_health.prepare_guest_heal_in_memory(
                guest,
                heal_amount,
                now=now,
                recovery_status=recovery_status,
            )
            healed_hp += prepared.healed
            injury_cured_count += int(prepared.injury_cured)
            if prepared.resumed_training:
                resumed_guests.append(guest)
            fields_for_guest = prepared.update_fields
        else:
            previous_hp = guest.current_hp
            guest.current_hp = min(guest.max_hp, previous_hp + heal_amount)
            guest.last_hp_recovery_at = now
            healed_hp += guest.current_hp - previous_hp
            fields_for_guest = ("current_hp", "last_hp_recovery_at")

        updated_guests.append(guest)
        for field in fields_for_guest:
            if field not in seen_fields:
                seen_fields.add(field)
                bulk_fields.append(field)
        healed_count += 1

    if not healed_count:
        raise ItemNotUsableError(item.template.name, message="没有需要恢复生命值的门客")

    Guest.objects.bulk_update(updated_guests, bulk_fields, batch_size=100)
    for resumed_guest in resumed_guests:
        guest_health.schedule_resumed_guest_training(resumed_guest, source="injury_heal")

    return {
        "healed_count": healed_count,
        "healed_hp": healed_hp,
        "injury_cured_count": injury_cured_count,
        "_message": f"已为 {healed_count} 位门客各恢复至多 {heal_amount} 点生命值，共恢复 {healed_hp} 点",
    }
