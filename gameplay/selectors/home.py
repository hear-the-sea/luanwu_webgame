from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.urls import reverse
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

from ..models import (
    EquipmentProduction,
    HorseProduction,
    LivestockProduction,
    Manor,
    MissionRun,
    ResourceType,
    SmeltingProduction,
    TroopRecruitment,
    WorkAssignment,
)
from ..services.expedition_limits import PersonalExpeditionUsage, get_personal_expedition_usage
from ..services.inventory.core import get_warehouse_grain_quantity
from ..services.march_order import get_home_march_order_event
from ..services.missions import can_retreat
from ..services.resource_nodes import get_manor_resource_node_summary
from ..services.resources import ResourceProductionBasis
from ..services.technology import get_technology_template
from ..services.utils.cache import CacheKeys
from ..services.utils.query_optimization import optimize_guest_queryset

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


def _format_home_iso_display(raw_iso: str | None) -> str:
    if not raw_iso:
        return ""
    try:
        parsed = datetime.fromisoformat(str(raw_iso))
    except ValueError:
        return ""
    if timezone.is_aware(parsed):
        parsed = timezone.localtime(parsed)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def get_home_resource_node_events(
    manor: Any,
    *,
    now: datetime | None = None,
    expedition_usage: PersonalExpeditionUsage | None = None,
) -> list[dict[str, Any]]:
    """纯只读构建首页野外资源点事件行（涵盖出征、增援、占领与返程/撤退）。"""
    if not isinstance(manor, Manor):
        return []
    summary = get_manor_resource_node_summary(manor, now=now, expedition_usage=expedition_usage)
    occupations = summary.get("occupations") or []
    detail_url = f"{reverse('gameplay:map')}?region=resource_nodes"
    events: list[dict[str, Any]] = []
    for occ in occupations:
        occ_id = int(occ["id"])
        status = str(occ.get("status") or "")
        is_reinforcement = bool(occ.get("is_reinforcement"))
        tier = int(occ.get("node_tier") or 1)
        node_name = str(occ.get("node_name") or "")
        if status == "marching":
            event_title = (
                f"资源点增援：{tier}级 {node_name}" if is_reinforcement else f"资源点出征：{tier}级 {node_name}"
            )
            deadline_label = "预计抵达"
        elif status == "occupying":
            event_title = f"资源点占领：{tier}级 {node_name}"
            deadline_label = "预计采空"
        else:
            event_title = (
                f"资源点增援返程：{tier}级 {node_name}" if is_reinforcement else f"资源点返程：{tier}级 {node_name}"
            )
            deadline_label = "预计归队"
        next_state_at = occ.get("next_state_at")
        events.append(
            {
                **occ,
                "event_title": event_title,
                "deadline_label": deadline_label,
                "next_state_at_display": _format_home_iso_display(next_state_at),
                "earliest_incoming_at_display": _format_home_iso_display(occ.get("earliest_incoming_at")),
                "detail_url": detail_url,
                "retreat_url": reverse("gameplay:retreat_resource_node_api", kwargs={"occupation_id": occ_id}),
                "recall_url": reverse("gameplay:recall_resource_node_api", kwargs={"occupation_id": occ_id}),
            }
        )
    return events


def _get_home_active_productions(manor: Manor) -> list[dict[str, Any]]:
    """纯只读汇聚四坊（马房/畜牧/冶炼/铁匠铺）进行中生产队列。"""
    productions: list[dict[str, Any]] = []
    specs = (
        (
            HorseProduction.objects.filter(manor=manor, status=HorseProduction.Status.PRODUCING),
            "horse",
            "马匹生产",
            "horse_name",
            "gameplay:stable",
            "gameplay:cancel_horse_production",
        ),
        (
            LivestockProduction.objects.filter(manor=manor, status=LivestockProduction.Status.PRODUCING),
            "livestock",
            "家畜养殖",
            "livestock_name",
            "gameplay:ranch",
            "gameplay:cancel_livestock_production",
        ),
        (
            SmeltingProduction.objects.filter(manor=manor, status=SmeltingProduction.Status.PRODUCING),
            "smelting",
            "金属冶炼",
            "metal_name",
            "gameplay:smithy",
            "gameplay:cancel_smelting_production",
        ),
        (
            EquipmentProduction.objects.filter(manor=manor, status=EquipmentProduction.Status.FORGING),
            "equipment",
            "装备锻造",
            "equipment_name",
            "gameplay:forge",
            "gameplay:cancel_equipment_forging",
        ),
    )
    for queryset, category, label, name_attr, detail_url_name, cancel_url_name in specs:
        detail_url = reverse(detail_url_name)
        for prod in queryset:
            productions.append(
                {
                    "id": prod.pk,
                    "category": category,
                    "label": label,
                    "item_name": str(getattr(prod, name_attr, "") or ""),
                    "quantity": max(1, int(getattr(prod, "quantity", 1) or 1)),
                    "complete_at": prod.complete_at,
                    "detail_url": detail_url,
                    "cancel_url": reverse(cancel_url_name, kwargs={"production_id": prod.pk}),
                }
            )
    productions.sort(key=lambda item: item["complete_at"])
    return productions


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

    expedition_usage = get_personal_expedition_usage(manor) if isinstance(manor, Manor) else None
    active_resource_nodes = get_home_resource_node_events(manor, now=now, expedition_usage=expedition_usage)

    active_work_assignments: list[WorkAssignment] = []
    active_troop_recruitments: list[TroopRecruitment] = []
    active_productions: list[dict[str, Any]] = []
    if isinstance(manor, Manor):
        active_work_assignments = list(
            WorkAssignment.objects.filter(manor=manor, status=WorkAssignment.Status.WORKING)
            .select_related("guest__template", "work_template")
            .order_by("complete_at")
        )
        active_troop_recruitments = list(
            TroopRecruitment.objects.filter(manor=manor, status=TroopRecruitment.Status.RECRUITING).order_by(
                "complete_at"
            )
        )
        active_productions = _get_home_active_productions(manor)

    return {
        "manor": manor,
        "warehouse_grain_quantity": warehouse_grain_quantity,
        "resources": resources,
        "resource_labels": resource_labels,
        "guests": guests,
        "guest_count": len(guests),
        "active_runs": runs,
        "active_march_order": get_home_march_order_event(manor, now=now),
        "active_resource_nodes": active_resource_nodes,
        "expedition_usage": expedition_usage,
        "active_expedition_count": expedition_usage.total if expedition_usage is not None else 0,
        "max_expeditions": expedition_usage.limit if expedition_usage is not None else 0,
        "upgrading_buildings": upgrading_buildings,
        "upgrading_technologies": upgrading_techs,
        "active_work_assignments": active_work_assignments,
        "active_troop_recruitments": active_troop_recruitments,
        "active_productions": active_productions,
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
