from __future__ import annotations

import logging
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from core.utils import safe_int
from core.utils.cache_resilience import best_effort_cache_get, best_effort_cache_set
from guests.guest_upkeep_rules import get_guest_salary_for_rarity
from guests.models import GuestStatus
from guilds.services.guild_pvp_display import (
    GuildPvpRunDisplay,
    project_active_guild_pvp_run,
    project_incoming_guild_pvp_run,
)

from ..models import MissionRun, ResourceType
from ..services.inventory.core import get_warehouse_grain_quantity
from ..services.march_order import get_home_march_order_event
from ..services.missions import can_retreat
from ..services.resources import ResourceProductionBasis
from ..services.season.availability import season_gameplay_enabled
from ..services.technology import get_technology_template
from ..services.upgrade_speedup import get_default_upgrade_speedup_state, get_upgrade_speedup_state
from ..services.utils.cache import CacheKeys
from ..services.utils.query_optimization import optimize_guest_queryset
from .home_season import get_home_season_events

logger = logging.getLogger(__name__)


def _normalize_hourly_rates(hourly_rates) -> dict[str, int]:
    if not isinstance(hourly_rates, dict):
        return {}

    normalized: dict[str, int] = {}
    for key, value in hourly_rates.items():
        if not isinstance(key, str) or not key:
            continue
        normalized[key] = safe_int(value, default=0, min_val=0) or 0
    return normalized


def _safe_cache_get(key: str):
    return best_effort_cache_get(cache, key, logger=logger, component="home_selector")


def _safe_cache_set(key: str, value, timeout: int) -> None:
    best_effort_cache_set(cache, key, value, timeout, logger=logger, component="home_selector")


def get_home_context(manor, *, production_basis: ResourceProductionBasis | None = None) -> dict:
    warehouse_grain_quantity = get_warehouse_grain_quantity(manor)
    resources = [
        ("grain", "粮食", warehouse_grain_quantity),
        ("silver", "银两", manor.silver),
        ("retainer", "家丁", f"{manor.retainer_count} / {manor.retainer_capacity}"),
    ]

    all_guests = list(optimize_guest_queryset(manor.guests.all()).order_by("template__name"))
    guests = [guest for guest in all_guests if guest.status != GuestStatus.VACATION]
    guest_status_display = dict(GuestStatus.choices)
    for guest in guests:
        guest.status_display = guest_status_display.get(guest.status, guest.status)

    runs = list(
        manor.mission_runs.select_related("mission")
        .prefetch_related("guests__template")
        .filter(status=MissionRun.Status.ACTIVE, return_at__isnull=False)
    )
    now = timezone.now()
    for run in runs:
        run.can_retreat = can_retreat(run, now=now)

    upgrading_buildings = list(
        manor.buildings.select_related("building_type")
        .filter(is_upgrading=True, upgrade_complete_at__isnull=False)
        .order_by("upgrade_complete_at")
    )

    upgrading_techs = list(
        manor.technologies.filter(is_upgrading=True, upgrade_complete_at__isnull=False).order_by("upgrade_complete_at")
    )
    for tech in upgrading_techs:
        tpl = get_technology_template(tech.tech_key) or {}
        tech.display_name = tpl.get("name", tech.tech_key)

    total_guest_salary = sum(get_guest_salary_for_rarity(g.rarity) for g in all_guests)

    from ..utils.resource_calculator import (
        get_bank_troop_silver_cost_per_day,
        get_hourly_rates,
        get_personnel_grain_cost_per_hour,
    )

    cache_key = CacheKeys.home_hourly_rates(manor.pk)
    hourly_rates = _safe_cache_get(cache_key)
    reused_read_basis: ResourceProductionBasis | None = production_basis
    if hourly_rates is None:
        if production_basis is not None:
            hourly_rates = dict(production_basis.hourly_rates)
        else:
            hourly_rates = get_hourly_rates(manor)
        _safe_cache_set(cache_key, hourly_rates, timeout=settings.HOME_STATS_CACHE_TTL_SECONDS)
    hourly_rates = _normalize_hourly_rates(hourly_rates)
    resource_labels = dict(ResourceType.choices)
    building_income = []
    for res_type, rate in hourly_rates.items():
        if rate > 0:
            label = resource_labels.get(res_type, "未知资源")
            building_income.append({"resource": res_type, "label": label, "rate": rate})

    player_troops = list(
        manor.troops.select_related("troop_template").filter(count__gt=0).order_by("troop_template__priority")
    )
    from core.game_data.technology import troop_display_sort_key

    player_troops.sort(key=lambda troop: troop_display_sort_key(troop.troop_template.key))

    from ..services.raid import get_active_raids, get_active_scouts, get_incoming_raids

    active_guild_mission = None
    active_guild_pvp_run: GuildPvpRunDisplay | None = None
    incoming_guild_pvp_runs: list[GuildPvpRunDisplay] = []
    user = getattr(manor, "user", None)
    guild_membership = getattr(user, "guild_membership", None)
    if guild_membership is not None and getattr(guild_membership, "is_active", False):
        from guilds.models import GuildMissionRun, GuildRaidRun
        from guilds.services.guild_missions import can_retreat as can_retreat_guild_mission

        guild = getattr(guild_membership, "guild", None)
        active_guild_mission = (
            GuildMissionRun.objects.select_related("template")
            .filter(
                guild=guild,
                status=GuildMissionRun.Status.ACTIVE,
            )
            .filter(Q(return_at__isnull=True) | Q(return_at__gt=now))
            .order_by("-started_at")
            .first()
        )
        if active_guild_mission is not None:
            can_manage_guild_mission = bool(getattr(guild_membership, "can_manage", False))
            active_guild_mission_view = cast(Any, active_guild_mission)
            active_guild_mission_view.can_manage = can_manage_guild_mission
            active_guild_mission_view.can_retreat_from_home = can_manage_guild_mission and can_retreat_guild_mission(
                active_guild_mission,
                now=now,
            )

        active_guild_pvp_run_row = (
            GuildRaidRun.objects.select_related("defender_guild")
            .filter(
                attacker_guild=guild,
                status__in=[
                    GuildRaidRun.Status.MARCHING,
                    GuildRaidRun.Status.BATTLING,
                    GuildRaidRun.Status.RETURNING,
                    GuildRaidRun.Status.RETREATED,
                ],
            )
            .filter(Q(return_at__isnull=True) | Q(return_at__gt=now))
            .order_by("-started_at", "-id")
            .first()
        )
        if active_guild_pvp_run_row is not None:
            active_guild_pvp_run = project_active_guild_pvp_run(
                active_guild_pvp_run_row,
                now=now,
                can_manage=bool(getattr(guild_membership, "can_manage", False)),
            )

        incoming_guild_pvp_run_rows = list(
            GuildRaidRun.objects.select_related("attacker_guild")
            .filter(
                defender_guild=guild,
            )
            .filter(
                Q(status=GuildRaidRun.Status.MARCHING)
                | Q(status=GuildRaidRun.Status.BATTLING, return_at__isnull=True)
                | Q(status=GuildRaidRun.Status.BATTLING, return_at__gt=now)
            )
            .order_by("battle_at", "return_at", "id")
        )
        incoming_guild_pvp_runs = [project_incoming_guild_pvp_run(run, now=now) for run in incoming_guild_pvp_run_rows]

    if reused_read_basis is not None:
        personnel_grain_cost = reused_read_basis.personnel_grain_cost_per_hour
        bank_troop_silver_cost_per_day = reused_read_basis.bank_troop_silver_cost_per_day
    else:
        personnel_grain_cost = get_personnel_grain_cost_per_hour(
            manor,
            guest_count=len(all_guests),
            troop_count=sum(int(getattr(troop, "count", 0) or 0) for troop in player_troops),
        )
        bank_troop_silver_cost_per_day = get_bank_troop_silver_cost_per_day(manor)

    show_season_events = season_gameplay_enabled() or bool(getattr(getattr(manor, "user", None), "is_staff", False))

    return {
        "manor": manor,
        "warehouse_grain_quantity": warehouse_grain_quantity,
        "resources": resources,
        "resource_labels": resource_labels,
        "guests": guests,
        "guest_count": len(guests),
        "active_runs": runs,
        "active_march_order": get_home_march_order_event(manor, now=now),
        "active_season_events": get_home_season_events(manor, now=now) if show_season_events else [],
        "upgrading_buildings": upgrading_buildings,
        "upgrading_technologies": upgrading_techs,
        "upgrade_speedup": (
            get_upgrade_speedup_state(manor, now=now)
            if (upgrading_buildings or upgrading_techs)
            else get_default_upgrade_speedup_state()
        ),
        "total_guest_salary": total_guest_salary,
        "bank_troop_silver_cost_per_day": bank_troop_silver_cost_per_day,
        "building_income": building_income,
        "grain_production": hourly_rates.get("grain", 0),
        "personnel_grain_cost": personnel_grain_cost,
        "player_troops": player_troops,
        "active_scouts": get_active_scouts(manor),
        "active_raids": get_active_raids(manor),
        "incoming_raids": get_incoming_raids(manor),
        "active_guild_mission": active_guild_mission,
        "active_guild_pvp_run": active_guild_pvp_run,
        "incoming_guild_pvp_runs": incoming_guild_pvp_runs,
    }
