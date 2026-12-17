"""踢馆连续受攻时的防守血量恢复。"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from common.constants.time import TimeConstants
from core.utils.db_locks import self_lock_targets
from core.utils.time_scale import scale_value
from gameplay.constants import PVPConstants
from gameplay.models import Building, Manor, RaidRun
from gameplay.services.city_defense_rules import CITY_DEFENSE_MAX_HP, project_city_defense_hp
from guests.guest_health_rules import INJURED_RECOVERY_RATE_FACTOR, compute_recovered_hp
from guests.models import Guest, GuestStatus


def has_recent_defensive_battle(
    run: RaidRun,
    *,
    now: datetime,
    enforce_upper_bound: bool = True,
) -> bool:
    """只统计已生成战报的实际战斗，当前这一场是窗口内的第二场时返回真。"""
    window_start = now - timedelta(seconds=PVPConstants.RAID_REPEAT_DEFENSE_WINDOW_SECONDS)
    filters: dict[str, object] = {
        "defender_id": run.defender_id,
        "battle_report__created_at__gte": window_start,
    }
    if enforce_upper_bound:
        filters["battle_report__created_at__lte"] = now
    return RaidRun.objects.filter(**filters).exclude(pk=run.pk).exists()


def _project_guest_current_hp(guest: Guest, *, now: datetime, hp_multiplier: float) -> int:
    max_hp = int(guest.max_hp)
    persisted_hp = int(guest.current_hp or 0)
    if persisted_hp >= max_hp:
        return max_hp
    last = guest.last_hp_recovery_at or guest.created_at or now
    elapsed = max(0.0, (now - last).total_seconds())
    if elapsed < TimeConstants.HP_RECOVERY_INTERVAL:
        return persisted_hp
    per_second = max(1, (max_hp - 1) / TimeConstants.HP_FULL_RECOVERY_TIME)
    projected_hp, _ = compute_recovered_hp(
        current_hp=persisted_hp,
        max_hp=max_hp,
        elapsed_seconds=elapsed,
        recovery_interval_seconds=TimeConstants.HP_RECOVERY_INTERVAL,
        scaled_recovery_per_second=scale_value(per_second),
        hp_multiplier=hp_multiplier,
        is_injured=guest.status == GuestStatus.INJURED,
        injured_recovery_rate_factor=INJURED_RECOVERY_RATE_FACTOR,
    )
    return projected_hp


def restore_defender_battle_hp(manor: Manor, defender_guests: list[Guest], *, now: datetime | None = None) -> bool:
    """在战斗事务中回满参战门客和城防，供随后的战斗读取；返回是否实际恢复了任意血量或耐久。"""
    now = now or timezone.now()
    restored = False
    hp_multiplier = float(getattr(manor, "hp_recovery_multiplier", 1.0) or 1.0)

    guests_to_update: list[Guest] = []
    for guest in defender_guests:
        max_hp = int(guest.max_hp)
        persisted_hp = int(guest.current_hp or 0)
        if persisted_hp < max_hp:
            projected_hp = _project_guest_current_hp(guest, now=now, hp_multiplier=hp_multiplier)
            if projected_hp < max_hp:
                restored = True
            guest.current_hp = max_hp
            guest.last_hp_recovery_at = now
            guests_to_update.append(guest)
    if guests_to_update:
        Guest.objects.bulk_update(guests_to_update, ["current_hp", "last_hp_recovery_at"])

    buildings = list(
        Building.objects.select_for_update(of=self_lock_targets())
        .select_related("building_type")
        .filter(manor_id=manor.pk, building_type__key__in=CITY_DEFENSE_MAX_HP, level__gt=0)
        .order_by("pk")
    )
    buildings_to_update: list[Building] = []
    for building in buildings:
        projected = project_city_defense_hp(
            building.building_type.key,
            building.level,
            building.current_hp,
            building.hp_updated_at,
            now=now,
        )
        if projected.max_hp <= 0:
            continue
        if projected.current_hp < projected.max_hp:
            restored = True
            building.current_hp = projected.max_hp
            building.hp_updated_at = now
            buildings_to_update.append(building)
        elif int(building.current_hp or 0) > 0 and int(building.current_hp or 0) < projected.max_hp:
            # 自然回血已经补满，顺带落库同步当前值但不计入“连续受攻回满”触发标记。
            building.current_hp = projected.max_hp
            building.hp_updated_at = now
            buildings_to_update.append(building)
    if buildings_to_update:
        Building.objects.bulk_update(buildings_to_update, ["current_hp", "hp_updated_at"])

    return restored
