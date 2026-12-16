"""虚拟玩家 V2 强制资源结算、退役与重新激活生命周期操作。"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from django.db import transaction
from django.utils import timezone

from gameplay.models import (
    BotMaintenanceCycle,
    BotProfile,
    BotRetaliationPlan,
    ItemTemplate,
    JailPrisoner,
    Manor,
    RaidRun,
    ResourceEvent,
    ResourceType,
    ScoutRecord,
)
from gameplay.services.arena.virtual_protection import is_virtual_profile_arena_protected
from gameplay.services.expedition_limits import ACTIVE_RAID_STATUSES
from gameplay.services.resources import (
    ResourceProductionBasis,
    grant_resources_locked,
    preview_resource_production,
    settle_resource_production_locked,
)

from . import profile_store
from .bootstrap import lifecycle_dates
from .config import load_virtual_player_config
from .economy import ForcedSettlementDecision, parse_forced_settlement_budget, plan_forced_settlement
from .maintenance_cycle import close_durable_cycle_locked
from .maintenance_models import MAINTENANCE_LOGGER_NAME, resolve_maintenance_hook
from .selectors import profile_target_prestige_band

logger = logging.getLogger(MAINTENANCE_LOGGER_NAME)


def apply_forced_resource_settlement_locked(
    profile: BotProfile,
    manor: Manor,
    *,
    now,
    requested_silver: int,
    requested_grain: int,
) -> ForcedSettlementDecision:
    """在已锁 Profile -> Manor 的事务内执行有界资源结算。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("apply_forced_resource_settlement_locked must be called inside transaction.atomic()")
    if profile.engine_version != 2:
        raise profile_store.ProfileStateConflict(f"profile {profile.id} is not V2")
    if profile.manor_id != manor.id:
        raise profile_store.ProfileStateConflict(f"profile {profile.id} does not own manor {manor.id}")

    budget_before = parse_forced_settlement_budget(profile.forced_settlement_daily_budget)
    planned = plan_forced_settlement(
        budget_before,
        now=now,
        silver_capacity=int(manor.silver_capacity or 0),
        grain_capacity=int(manor.grain_capacity or 0),
        requested_silver=requested_silver,
        requested_grain=requested_grain,
    )
    if planned.combined_units == 0:
        profile_store.record_forced_settlement_budget(profile, decision=planned)
        return planned

    credited, _overflow = grant_resources_locked(
        manor,
        {
            ResourceType.SILVER: planned.silver_units,
            ResourceType.GRAIN: planned.grain_units,
        },
        note="虚拟玩家强制资源结算",
        reason=ResourceEvent.Reason.PRODUCE,
        sync_production=False,
    )
    applied = plan_forced_settlement(
        budget_before,
        now=now,
        silver_capacity=int(manor.silver_capacity or 0),
        grain_capacity=int(manor.grain_capacity or 0),
        requested_silver=int(credited.get(ResourceType.SILVER, 0) or 0),
        requested_grain=int(credited.get(ResourceType.GRAIN, 0) or 0),
    )
    profile_store.record_forced_settlement_budget(profile, decision=applied)
    return applied


def _apply_due_resource_production_settlement_locked(
    profile: BotProfile,
    manor: Manor,
    *,
    now: datetime,
    expected_production_deltas: tuple[tuple[str, int], ...],
    expected_decision: ForcedSettlementDecision,
    production_basis: ResourceProductionBasis,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> ForcedSettlementDecision:
    """按冻结产出和预算在 Profile -> Manor 锁内完成到期结算。"""
    current_production_deltas = tuple(
        sorted(
            (str(resource), int(delta))
            for resource, delta in preview_resource_production(
                manor,
                now=now,
                production_basis=production_basis,
            ).items()
            if int(delta) != 0
        )
    )
    if current_production_deltas != expected_production_deltas:
        raise profile_store.ProfileStateConflict(f"profile {profile.id} resource production changed while planned")

    production_delta_by_resource = dict(current_production_deltas)
    budget_before = parse_forced_settlement_budget(profile.forced_settlement_daily_budget)
    replanned = plan_forced_settlement(
        budget_before,
        now=now,
        silver_capacity=int(manor.silver_capacity or 0),
        grain_capacity=int(manor.grain_capacity or 0),
        requested_silver=max(
            0,
            production_delta_by_resource.get(ResourceType.SILVER, 0),
        ),
        requested_grain=max(
            0,
            production_delta_by_resource.get(ResourceType.GRAIN, 0),
        ),
    )
    if replanned != expected_decision:
        raise profile_store.ProfileStateConflict(f"profile {profile.id} forced settlement changed while planned")

    settled = settle_resource_production_locked(
        manor,
        now=now,
        positive_limits={
            ResourceType.SILVER: replanned.silver_units,
            ResourceType.GRAIN: replanned.grain_units,
        },
        note="虚拟玩家强制资源结算",
        production_basis=production_basis,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )
    applied_positive = (
        max(0, int(settled.get(ResourceType.SILVER, 0))),
        max(0, int(settled.get(ResourceType.GRAIN, 0))),
    )
    if applied_positive != (replanned.silver_units, replanned.grain_units):
        raise profile_store.ProfileStateConflict(
            f"profile {profile.id} forced settlement applied a stale resource delta"
        )
    profile_store.record_forced_settlement_budget(
        profile,
        decision=replanned,
    )
    return replanned


def is_virtual_profile_raid_or_jail_protected(*, manor_id: int) -> bool:
    """在途踢馆/侦察、活跃反制计划或监牢关押着囚徒的虚拟玩家暂缓退役，确保玩家可正常交战与救人。"""
    if JailPrisoner.objects.filter(captor_id=manor_id, status=JailPrisoner.Status.HELD).exists():
        return True
    if RaidRun.objects.filter(attacker_id=manor_id, status__in=ACTIVE_RAID_STATUSES).exists():
        return True
    if ScoutRecord.objects.filter(
        attacker_id=manor_id,
        status__in=(ScoutRecord.Status.SCOUTING, ScoutRecord.Status.RETURNING),
    ).exists():
        return True
    return BotRetaliationPlan.objects.filter(
        attacker_manor_id=manor_id,
        status__in=(
            BotRetaliationPlan.Status.SCHEDULED,
            BotRetaliationPlan.Status.SCOUTING,
            BotRetaliationPlan.Status.MARCHING,
        ),
    ).exists()


def raid_or_jail_protected_bot_manor_ids() -> set[int]:
    """批量返回当前因关押囚徒、在途踢馆/侦察或活跃反制计划而受退役保护的庄园 ID 集合。"""
    protected: set[int] = set(
        JailPrisoner.objects.filter(status=JailPrisoner.Status.HELD).values_list("captor_id", flat=True)
    )
    protected.update(RaidRun.objects.filter(status__in=ACTIVE_RAID_STATUSES).values_list("attacker_id", flat=True))
    protected.update(
        ScoutRecord.objects.filter(status__in=(ScoutRecord.Status.SCOUTING, ScoutRecord.Status.RETURNING)).values_list(
            "attacker_id", flat=True
        )
    )
    protected.update(
        BotRetaliationPlan.objects.filter(
            attacker_manor_id__isnull=False,
            status__in=(
                BotRetaliationPlan.Status.SCHEDULED,
                BotRetaliationPlan.Status.SCOUTING,
                BotRetaliationPlan.Status.MARCHING,
            ),
        ).values_list("attacker_manor_id", flat=True)
    )
    return {int(manor_id) for manor_id in protected if manor_id is not None}


def retire_locked_virtual_player_if_unprotected(profile: BotProfile, *, now: Any) -> bool:
    if resolve_maintenance_hook("is_virtual_profile_arena_protected", is_virtual_profile_arena_protected)(
        profile_id=profile.id, manor_id=profile.manor_id
    ) or is_virtual_profile_raid_or_jail_protected(manor_id=profile.manor_id):
        profile_store.defer_profile_retirement(profile, now=now, retry_after=timedelta(hours=1))
        return False
    profile_store.mark_profile_retired(profile, now=now)
    # Retirement makes every future scheduled slot ineligible.  Close any
    # already-open cycle as part of the same transaction so the scheduler
    # cannot keep selecting a dead profile because its stale slot is due.
    open_cycles = BotMaintenanceCycle.objects.select_for_update().filter(
        profile_id=profile.id,
        status=BotMaintenanceCycle.Status.OPEN,
    )
    for cycle in open_cycles:
        close_durable_cycle_locked(
            cycle,
            reason="profile_retired",
            action_state=BotMaintenanceCycle.ActionState.NO_ACTION,
            completion_source="profile_retired",
            completed_at=now,
        )
    return True


@transaction.atomic
def retire_virtual_player_if_unprotected(profile_id: int, *, now: Any = None) -> bool:
    current_time = now or timezone.now()
    profile = profile_store.lock_maintained_profile(profile_id)
    if profile is None:
        return False
    return retire_locked_virtual_player_if_unprotected(profile, now=current_time)


def _should_reactivate_retired_player(
    *,
    now,
    region: str,
    prestige_band: str,
    profile_id: int,
    chance: float,
) -> bool:
    normalized_chance = max(0.0, min(1.0, float(chance)))
    if normalized_chance <= 0:
        return False
    if normalized_chance >= 1:
        return True
    local_date = timezone.localtime(now).date() if timezone.is_aware(now) else now.date()
    payload = f"{local_date.isoformat()}:{region}:{prestige_band}:{int(profile_id)}".encode()
    value = int.from_bytes(sha256(payload).digest()[:8], "big") / 2**64
    return value < normalized_chance


def reactivate_locked_virtual_player_profile(profile: BotProfile, *, now) -> BotProfile:
    current_time = now
    local_date = timezone.localtime(current_time).date() if timezone.is_aware(current_time) else current_time.date()
    config = load_virtual_player_config()
    lifecycle_rng = random.Random(f"reactivate:{local_date.isoformat()}:{profile.id}")
    _next_growth_at, abandon_at, retire_at = lifecycle_dates(current_time, lifecycle_rng, config)
    profile_store.reactivate_profile(
        profile,
        now=current_time,
        next_growth_at=_next_growth_at,
        abandon_at=abandon_at,
        retire_at=retire_at,
    )
    allocated_guests = 0
    if not profile.is_ladder_dedicated:
        from guests.services.training import auto_allocate_bot_manor_guest_points_locked

        locked_manor = Manor.objects.select_for_update().only("id").get(pk=profile.manor_id)
        allocated_guests = auto_allocate_bot_manor_guest_points_locked(locked_manor)
    logger.info(
        "Virtual player reactivated: profile_id=%s manor_id=%s region=%s prestige_band=%s allocated_guests=%s",
        profile.id,
        profile.manor_id,
        profile.manor.region,
        profile_target_prestige_band(profile),
        allocated_guests,
        extra={
            "event": "virtual_player_reactivated",
            "profile_id": profile.id,
            "manor_id": profile.manor_id,
            "region": profile.manor.region,
            "current_prestige_band": profile.current_prestige_band,
            "target_prestige_band": profile_target_prestige_band(profile),
            "allocated_guests": allocated_guests,
        },
    )
    return profile
