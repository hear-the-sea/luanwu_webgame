from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.exceptions import ItemNotUsableError
from core.utils.db_locks import self_lock_targets
from gameplay.models import (
    InventoryItem,
    ItemTemplate,
    Manor,
    PlayerTroop,
    ResourceEvent,
    TargetItemEffectCooldown,
    TemporaryGuestOccupation,
    WorkAssignment,
)
from gameplay.services.inventory.core import (
    GRAIN_ITEM_KEY,
    _get_frozen_gold_bar_quantity,
    add_items_to_inventory_locked,
    consume_inventory_item_locked,
    get_warehouse_grain_bound_quantity_locked,
    set_warehouse_grain_quantity_locked,
)
from guests.models import Guest, GuestStatus
from guests.services.loyalty import start_injury_loyalty_decay
from guests.services.status import (
    GUEST_STATUS_UPDATE_FIELDS,
    persist_guest_status_transition,
    prepare_guest_status_transition,
)

TARGET_ITEM_ACTIONS = {
    "occupy_target_guest": ("slave", "奴隶卡"),
    "steal_target_item": ("theft", "抢夺卡"),
    "injure_target_guest": ("injury", "重伤卡"),
    "transfer_target_grain": ("grain_transfer", "均粮卡"),
    "transfer_target_silver": ("silver_transfer", "均贫卡"),
    "sheep_wrath_target": ("sheep_wrath", "羊的愤怒"),
}
TARGET_ITEM_COOLDOWN = timedelta(hours=1)
SHEEP_WRATH_COOLDOWN = timedelta(days=7)
TARGET_ITEM_COOLDOWN_OVERRIDES: dict[str, tuple[timedelta, str]] = {
    "sheep_wrath_target": (SHEEP_WRATH_COOLDOWN, "7天"),
}
TEMPORARY_GUEST_OCCUPATION = timedelta(hours=1)
STEALABLE_ITEM_RARITIES = ("blue", "purple", "orange")
SHEEP_WRATH_GOLD_BAR_COST = 1


def is_target_item_action(action: Any) -> bool:
    return isinstance(action, str) and action in TARGET_ITEM_ACTIONS


def validate_target_manor(attacker: Manor, target: Manor, *, now: datetime | None = None) -> None:
    """Apply the same attacker, newbie, peace-shield and prestige protections as raids."""
    from gameplay.services.raid.utils import can_attack_target

    can_attack, reason = can_attack_target(
        attacker,
        target,
        now=now,
        use_cached_recent_attacks=False,
    )
    if not can_attack:
        raise ItemNotUsableError(message=reason or "当前无法对该庄园使用目标卡")


def _resolve_target_cooldown(action: str) -> tuple[timedelta, str]:
    return TARGET_ITEM_COOLDOWN_OVERRIDES.get(action, (TARGET_ITEM_COOLDOWN, "1小时"))


def _format_cooldown_remaining(remaining_seconds: int) -> str:
    if remaining_seconds >= 86400:
        days, rem = divmod(remaining_seconds, 86400)
        hours = (rem + 3599) // 3600
        if hours == 24:
            days += 1
            hours = 0
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if remaining_seconds >= 3600:
        hours, rem = divmod(remaining_seconds, 3600)
        minutes = (rem + 59) // 60
        if minutes == 60:
            hours += 1
            minutes = 0
        if hours == 24:
            return "1天"
        return f"{hours}小时{minutes}分钟" if minutes else f"{hours}小时"
    return f"{max(1, (remaining_seconds + 59) // 60)}分钟"


def _get_locked_target(item: InventoryItem, *, action: str, target_manor: Manor | None = None) -> Manor:
    target = target_manor if target_manor is not None else getattr(item, "_use_target_manor", None)
    if not isinstance(target, Manor):
        raise ItemNotUsableError(item.template.name, message="请选择目标庄园")
    validate_target_manor(item.manor, target)
    effect_key, _label = TARGET_ITEM_ACTIONS[action]
    _cooldown_duration, cooldown_label = _resolve_target_cooldown(action)
    now = timezone.now()
    cooldown = (
        TargetItemEffectCooldown.objects.select_for_update()
        .filter(
            manor=target,
            effect_key=effect_key,
        )
        .first()
    )
    if cooldown and cooldown.expires_at > now:
        remaining_seconds = max(1, int((cooldown.expires_at - now).total_seconds()))
        remaining_text = _format_cooldown_remaining(remaining_seconds)
        raise ItemNotUsableError(
            item.template.name,
            message=f"该庄园近{cooldown_label}内已受到{_label}影响，请{remaining_text}后再试",
        )
    return target


def _record_target_cooldown(target: Manor, *, action: str, now: datetime) -> None:
    effect_key, _label = TARGET_ITEM_ACTIONS[action]
    cooldown_duration, _cooldown_label = _resolve_target_cooldown(action)
    cooldown, _created = TargetItemEffectCooldown.objects.select_for_update().get_or_create(
        manor=target,
        effect_key=effect_key,
        defaults={"expires_at": now + cooldown_duration},
    )
    if cooldown.expires_at <= now:
        cooldown.expires_at = now + cooldown_duration
        cooldown.save(update_fields=["expires_at", "updated_at"])


def release_expired_guest_occupations(*, now: datetime | None = None, limit: int = 500) -> int:
    """Restore expired slave-card guests while preserving other status changes."""
    current_time = now or timezone.now()
    with transaction.atomic():
        expired_manor_ids = list(
            TemporaryGuestOccupation.objects.filter(expires_at__lte=current_time)
            .order_by("manor_id")
            .values_list("manor_id", flat=True)
            .distinct()[: max(1, int(limit))]
        )
        if not expired_manor_ids:
            return 0
        list(Manor.objects.select_for_update().filter(pk__in=expired_manor_ids).order_by("pk"))
        occupations = list(
            TemporaryGuestOccupation.objects.select_for_update()
            .filter(expires_at__lte=current_time, manor_id__in=expired_manor_ids)
            .order_by("expires_at", "pk")[: max(1, int(limit))]
        )
        if not occupations:
            return 0

        guest_ids = [occupation.guest_id for occupation in occupations]
        guests = {
            guest.pk: guest for guest in Guest.objects.select_for_update().filter(pk__in=guest_ids).order_by("pk")
        }
        active_work_guest_ids = set(
            WorkAssignment.objects.filter(
                status=WorkAssignment.Status.WORKING,
                guest_id__in=guest_ids,
            ).values_list("guest_id", flat=True)
        )
        for occupation in occupations:
            guest = guests.get(occupation.guest_id)
            if (
                guest is not None
                and guest.manor_id == occupation.manor_id
                and guest.status == GuestStatus.WORKING
                and guest.pk not in active_work_guest_ids
            ):
                persist_guest_status_transition(
                    guest,
                    GuestStatus.IDLE,
                    now=current_time,
                    source="temporary_occupation_release",
                )
            occupation.delete()
        return len(occupations)


def release_expired_guest_occupations_for_manor(
    manor: Manor,
    *,
    now: datetime | None = None,
) -> int:
    """按 Manor -> TemporaryGuestOccupation -> Guest 锁序释放单个庄园的到期奴隶卡占用。"""
    current_time = now or timezone.now()
    if not TemporaryGuestOccupation.objects.filter(manor_id=manor.pk, expires_at__lte=current_time).exists():
        return 0
    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().filter(pk=manor.pk).first()
        if locked_manor is None:
            return 0
        return _release_expired_occupations_for_manor(locked_manor, now=current_time)


def _release_expired_occupations_for_manor(target: Manor, *, now: datetime) -> int:
    occupations = list(
        TemporaryGuestOccupation.objects.select_for_update()
        .filter(manor=target, expires_at__lte=now)
        .order_by("expires_at", "pk")
    )
    if not occupations:
        return 0
    guests = {
        guest.pk: guest
        for guest in Guest.objects.select_for_update()
        .filter(pk__in=[row.guest_id for row in occupations])
        .order_by("pk")
    }
    active_work_guest_ids = set(
        WorkAssignment.objects.filter(
            manor=target,
            status=WorkAssignment.Status.WORKING,
            guest_id__in=[row.guest_id for row in occupations],
        ).values_list("guest_id", flat=True)
    )
    for occupation in occupations:
        guest = guests.get(occupation.guest_id)
        if (
            guest is not None
            and guest.manor_id == target.pk
            and guest.status == GuestStatus.WORKING
            and guest.pk not in active_work_guest_ids
        ):
            persist_guest_status_transition(
                guest,
                GuestStatus.IDLE,
                now=now,
                source="temporary_occupation_release",
            )
        occupation.delete()
    return len(occupations)


def use_slave_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    action = "occupy_target_guest"
    target = _get_locked_target(item, action=action, target_manor=target_manor)
    now = timezone.now()
    _release_expired_occupations_for_manor(target, now=now)

    active_work_guest_ids = WorkAssignment.objects.filter(
        manor=target,
        status=WorkAssignment.Status.WORKING,
    ).values_list("guest_id", flat=True)
    idle_guests = list(
        Guest.objects.select_for_update()
        .filter(
            manor=target,
            status=GuestStatus.IDLE,
        )
        .exclude(pk__in=active_work_guest_ids)
        .exclude(temporary_occupation__isnull=False)
        .order_by("pk")
    )
    if not idle_guests:
        raise ItemNotUsableError(item.template.name, message="目标庄园没有可占用的空闲门客")

    from .random_source import inventory_random

    guest = inventory_random.choice(idle_guests)
    prepare_guest_status_transition(guest, GuestStatus.WORKING, now=now)
    guest.save(update_fields=GUEST_STATUS_UPDATE_FIELDS)
    TemporaryGuestOccupation.objects.create(
        manor=target,
        guest=guest,
        expires_at=now + TEMPORARY_GUEST_OCCUPATION,
    )
    _record_target_cooldown(target, action=action, now=now)
    return {
        "目标庄园": target.display_name,
        "受影响门客": guest.display_name,
        "占用时长": "1小时",
        "_message": f"{target.display_name}的门客{guest.display_name}已被占用1小时",
    }


def use_steal_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    action = "steal_target_item"
    target = _get_locked_target(item, action=action, target_manor=target_manor)
    from .random_source import inventory_random

    candidates = list(
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(
            manor=target,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__tradeable=True,
            template__rarity__in=STEALABLE_ITEM_RARITIES,
            quantity__gt=F("bound_quantity"),
        )
        .order_by("pk")
    )
    if any(row.template.key == "gold_bar" for row in candidates):
        frozen_gold_bars = _get_frozen_gold_bar_quantity(target)
        candidates = [
            row
            for row in candidates
            if row.template.key != "gold_bar" or (row.unbound_quantity - frozen_gold_bars) >= 1
        ]
    if not candidates:
        raise ItemNotUsableError(
            item.template.name, message="目标仓库没有可抢夺的物品（须为蓝色及以上、非绑定、可交易且未被拍卖冻结）"
        )

    stolen = inventory_random.choice(candidates)
    consume_inventory_item_locked(stolen, 1, allow_bound=False)
    add_items_to_inventory_locked(
        item.manor,
        {stolen.template.key: 1},
        templates={stolen.template.key: stolen.template},
        is_bound=False,
    )
    now = timezone.now()
    _record_target_cooldown(target, action=action, now=now)
    return {
        "目标庄园": target.display_name,
        "获得物品": stolen.template.name,
        "数量": 1,
        "_message": f"从{target.display_name}夺得【{stolen.template.name}】×1",
    }


def use_injury_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    action = "injure_target_guest"
    target = _get_locked_target(item, action=action, target_manor=target_manor)
    from .random_source import inventory_random

    candidates = list(Guest.objects.select_for_update().filter(manor=target, status=GuestStatus.IDLE).order_by("pk"))
    if not candidates:
        raise ItemNotUsableError(item.template.name, message="目标庄园没有可使其重伤的空闲门客")

    guest = inventory_random.choice(candidates)
    now = timezone.now()
    guest.current_hp = 1
    guest.last_hp_recovery_at = now
    prepare_guest_status_transition(guest, GuestStatus.INJURED, now=now)
    start_injury_loyalty_decay(guest, now=now)
    guest.save(
        update_fields=[
            *GUEST_STATUS_UPDATE_FIELDS,
            "current_hp",
            "last_hp_recovery_at",
            "injury_loyalty_processed_at",
        ]
    )
    _record_target_cooldown(target, action=action, now=now)
    return {
        "目标庄园": target.display_name,
        "受伤门客": guest.display_name,
        "生命": 1,
        "_message": f"{target.display_name}的门客{guest.display_name}已重伤，生命降至1",
    }


def use_silver_transfer_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    return _use_resource_equalization_card(
        item, resource="silver", label="银两", capacity_label="银库", target_manor=target_manor
    )


def use_grain_transfer_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    return _use_resource_equalization_card(
        item, resource="grain", label="粮食", capacity_label="粮仓", target_manor=target_manor
    )


def _use_resource_equalization_card(
    item: InventoryItem,
    *,
    resource: str,
    label: str,
    capacity_label: str,
    target_manor: Manor | None = None,
) -> dict[str, Any]:
    """Average settled balances, discarding the user's capacity overflow and fractional units."""
    action = f"transfer_target_{resource}"
    target = _get_locked_target(item, action=action, target_manor=target_manor)
    source = item.manor
    now = timezone.now()

    from gameplay.services.resources import log_resource_gain, settle_resource_production_locked

    settle_resource_production_locked(source, now=now, note=f"{item.template.name}使用前结算")
    settle_resource_production_locked(target, now=now, note=f"{item.template.name}受影响前结算")
    average = (int(getattr(source, resource)) + int(getattr(target, resource))) // 2
    source_balance = min(average, int(getattr(source, f"{resource}_capacity")))
    discarded = average - source_balance

    grain_template = (
        ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).only("id", "key").first() if resource == "grain" else None
    )
    # Process deductions before credits so deducted bound grain transfers to the receiver without laundering.
    balance_updates = sorted(
        (
            (manor, balance, balance - int(getattr(manor, resource)))
            for manor, balance in ((source, source_balance), (target, average))
        ),
        key=lambda entry: entry[2],
    )
    bound_grain_deducted = 0
    for manor, balance, delta in balance_updates:
        if delta == 0:
            continue
        if resource == "grain" and delta < 0:
            old_bound = get_warehouse_grain_bound_quantity_locked(
                manor,
                grain_template=grain_template,
                grain_template_resolved=True,
            )
            setattr(manor, resource, balance)
            manor.save(update_fields=[resource])
            set_warehouse_grain_quantity_locked(
                manor,
                balance,
                grain_template=grain_template,
                grain_template_resolved=True,
            )
            new_bound = (
                get_warehouse_grain_bound_quantity_locked(
                    manor,
                    grain_template=grain_template,
                    grain_template_resolved=True,
                )
                if balance > 0
                else 0
            )
            bound_grain_deducted += max(0, old_bound - new_bound)
        elif resource == "grain":
            bound_to_transfer = min(bound_grain_deducted, delta)
            bound_grain_deducted -= bound_to_transfer
            setattr(manor, resource, balance)
            manor.save(update_fields=[resource])
            set_warehouse_grain_quantity_locked(
                manor,
                balance,
                grain_template=grain_template,
                grain_template_resolved=True,
                added_bound_quantity=bound_to_transfer,
            )
        else:
            setattr(manor, resource, balance)
            manor.save(update_fields=[resource])
        log_resource_gain(
            manor,
            {resource: delta},
            ResourceEvent.Reason.ITEM_USE,
            note=f"{item.template.name}平分{label}",
        )
    _record_target_cooldown(target, action=action, now=now)

    return {
        "目标庄园": target.display_name,
        f"平均{label}": average,
        f"我方{label}": source_balance,
        f"对方{label}": average,
        "超限丢弃": discarded,
        "_message": (
            f"与{target.display_name}平分{label}（均分 {average:,}）：我方现有 {source_balance:,}，对方现有 {average:,}"
            + (f"（超出我方{capacity_label}上限的 {discarded:,} 已丢弃）" if discarded else "")
        ),
    }


def use_sheep_wrath_card(item: InventoryItem, *, target_manor: Manor | None = None) -> dict[str, Any]:
    """Consume gold bars and clear target manor silver, grain, and manor troops."""
    action = "sheep_wrath_target"
    target = _get_locked_target(item, action=action, target_manor=target_manor)
    source = item.manor
    now = timezone.now()

    from gameplay.services.resources import settle_resource_production_locked, spend_resources_locked
    from trade.services.auction.gold_bars import consume_available_gold_bars_locked

    consume_available_gold_bars_locked(source, SHEEP_WRATH_GOLD_BAR_COST)
    settle_resource_production_locked(target, now=now, note="遭受羊的愤怒前结算")

    cleared = {
        "silver": int(target.silver),
        "grain": int(target.grain),
    }
    resources_to_clear = {resource: amount for resource, amount in cleared.items() if amount > 0}
    if resources_to_clear:
        spend_resources_locked(
            target,
            resources_to_clear,
            note="羊的愤怒清空庄园资源",
            reason=ResourceEvent.Reason.ITEM_USE,
            sync_production=False,
        )

    troops = list(
        PlayerTroop.objects.select_for_update().filter(manor=target, count__gt=0).order_by("troop_template_id", "pk")
    )
    cleared_troops = 0
    if troops:
        for troop in troops:
            cleared_troops += int(troop.count)
            troop.count = 0
            troop.updated_at = now
        PlayerTroop.objects.bulk_update(troops, ["count", "updated_at"])

    _record_target_cooldown(target, action=action, now=now)
    return {
        "目标庄园": target.display_name,
        "清空银两": cleared["silver"],
        "清空粮食": cleared["grain"],
        "清空护院": cleared_troops,
        "消耗金条": SHEEP_WRATH_GOLD_BAR_COST,
        "_message": (
            f"羊的愤怒已生效：{target.display_name}的银两 {cleared['silver']:,}、"
            f"粮食 {cleared['grain']:,}、庄园护院 {cleared_troops:,} 名已清空；消耗金条 {SHEEP_WRATH_GOLD_BAR_COST} 根"
        ),
    }
