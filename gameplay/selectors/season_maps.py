"""赛季地图节点、集结、驻防与特产兵种的视图数据构建。"""

from __future__ import annotations

import copy
import json
import math
from datetime import datetime
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db.models import Prefetch

from gameplay.models.season import SeasonExpedition
from gameplay.services.season.combat import snapshot_guest_strength
from gameplay.services.season.fortifications import needs_repair, tower_state
from gameplay.services.season.hitpoints import repair_ready_at
from gameplay.services.season.recovery import recovery_status
from gameplay.services.season.resource_rules import economic_population, normal_training_potential
from gameplay.services.season.rules import FACTION_NAMES
from gameplay.services.season.warfare import city_open

from .season_visuals import rally_slots

MODE_NAMES = {
    "pve": "资源收集",
    "explore": "探索情报",
    "npc_intercept": "讨伐NPC辎重",
    "transport": "运输战备",
    "intercept": "拦截敌方运输",
    "escort": "随队护送",
    "attack": "攻坚驻军",
    "garrison": "驻防增援",
    "siege": "破城与争夺控制",
    "repair": "维修城防",
}
RESOURCE_NAMES = {"grain": "粮草", "wood": "木材", "iron": "铁料"}
PVE_NODE_RESOURCE_KINDS = {
    "mountain:inn": "grain_run",
    "forest:granary": "grain_run",
    "forest:lodge": "wood_run",
    "mountain:ruins": "iron_run",
    "river:docks": "mixed_run",
}
COLLECTION_RARITY_NAMES = {"green": "绿", "blue": "蓝", "purple": "紫", "orange": "橙", "red": "红"}


def format_duration_label(seconds: int) -> str:
    return f"{seconds // 60} 分钟" if seconds % 60 == 0 else f"{seconds} 秒"


@lru_cache(maxsize=4)
def load_season_manifest_maps(manifest_path: str) -> list[dict[str, Any]]:
    """缓存静态赛季地图清单 JSON，避免每次 GET /season/ 同步读盘与解析。"""
    return list(json.loads(Path(manifest_path).read_text(encoding="utf-8"))["maps"])


def _pve_scaled_amount(
    amount: int,
    multiplier: Any,
    *,
    collection_enabled: bool,
    maximum_percent: int,
) -> int:
    if collection_enabled:
        return int(Fraction(amount) * Fraction(str(multiplier)) * Fraction(maximum_percent, 100))
    return int(amount * multiplier)


def build_garrison_context(runs: list[SeasonExpedition], player_guest_limit: int) -> dict[str, Any]:
    players = []
    for run in runs:
        defeated = set(run.result.get("defeated_ids", []))
        guests = sorted(
            (
                row
                for row in run.lineup.get("guests", [])
                if row.get("current_hp", 0) > 0 and row.get("guest_id") not in defeated
            ),
            key=lambda row: (-snapshot_guest_strength(row), row["guest_id"]),
        )[:player_guest_limit]
        if guests:
            players.append(
                {
                    "name": run.member.manor.display_name,
                    "guest_names": "、".join(row.get("display_name", "门客") for row in guests),
                    "guest_count": len(guests),
                    "troops": sum(run.troops.values()),
                    "fatigue_stacks": run.result.get("fatigue_stacks", 0),
                }
            )
    return {
        "member_count": len(players),
        "total_troops": sum(row["troops"] for row in players),
        "guest_count": sum(row["guest_count"] for row in players),
        "players": players,
    }


def build_active_rallies(
    *,
    season: Any,
    member: Any,
    assigned: bool,
    faction: str,
    coalition: dict[str, Any],
    can_dispatch: bool,
    attack_busy: bool,
    now: datetime,
) -> tuple[list[dict[str, Any]], dict[int, Any]]:
    rallies: list[dict[str, Any]] = []
    rally_models: dict[int, Any] = {}
    if not (season and member and assigned and coalition["enabled"]):
        return rallies, rally_models

    active_rallies = (
        season.rallies.filter(leader__faction=faction, status__in=["gathering", "marching"])
        .select_related("leader__manor", "leader__manor__user")
        .prefetch_related(
            Prefetch(
                "expeditions",
                queryset=SeasonExpedition.objects.filter(status__in=["gathering", "outbound", "stationed"])
                .select_related("member__manor", "member__manor__user")
                .order_by("launched_at", "pk"),
                to_attr="participating_runs",
            )
        )
        .order_by("gathers_until", "pk")
    )
    for rally_model in active_rallies:
        rally_models[rally_model.pk] = rally_model
        joined = any(run.member_id == member.pk for run in rally_model.participating_runs)
        member_count = len({run.member_id for run in rally_model.participating_runs})
        gathering = rally_model.status == "gathering" and rally_model.gathers_until > now
        deadline = rally_model.gathers_until if rally_model.status == "gathering" else rally_model.due_at
        rallies.append(
            {
                "id": rally_model.pk,
                "node_key": rally_model.node_key,
                "kind": rally_model.kind,
                "kind_label": (
                    "集结攻城"
                    if rally_model.result.get("unified_siege")
                    else "集结攻坚" if rally_model.kind == "attack" else "集结破城"
                ),
                "status_label": ("车轮战中" if rally_model.result.get("wave", 0) else rally_model.get_status_display()),
                "leader_name": rally_model.leader.manor.display_name,
                "member_count": member_count,
                "carried_troops": sum(
                    sum(run.troops.values()) for run in rally_model.participating_runs if run.status == "gathering"
                ),
                "target_members": rally_model.result.get("target_members", coalition["max_members"]),
                "joined": joined,
                "is_gathering": gathering,
                "can_join": bool(
                    gathering
                    and not joined
                    and can_dispatch
                    and not attack_busy
                    and member_count < coalition["max_members"]
                ),
                "can_cancel": bool(gathering and rally_model.leader_id == member.pk),
                "countdown_at": deadline,
                "remaining_seconds": max(0, math.ceil((deadline - now).total_seconds())) if deadline else 0,
                "wave": int(rally_model.result.get("wave", 0)),
                "message": rally_model.result.get("message", ""),
                "deadline_label": (
                    "距离集结出发"
                    if rally_model.status == "gathering"
                    else "距离下一波" if rally_model.result.get("wave", 0) else "距离抵达"
                ),
            }
        )
    return rallies, rally_models


def build_garrisons(
    *,
    season: Any,
    member: Any,
    sites: dict[str, Any],
    intels: list[dict[str, Any]],
    coalition: dict[str, Any],
    activity_rules: dict[str, Any],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    garrisons: dict[str, dict[str, Any]] = {}
    if not (season and coalition["enabled"]):
        return garrisons

    stationed = list(
        SeasonExpedition.objects.filter(
            member__season=season, kind="garrison", status="stationed", due_at__gt=now
        ).select_related("member__manor", "member__manor__user")
    )
    known_sites = {row["payload"].get("target_site_key") for row in intels}
    member_faction = member.faction if member else ""
    for key, held_site in sites.items():
        defending = [run for run in stationed if run.node_key == key and run.member.faction == held_site.owner]
        if (
            activity_rules["enabled"]
            and held_site.owner
            and held_site.owner != member_faction
            and key not in known_sites
        ):
            # 不能只隐藏名单：数量也会通过地图 JSON 和战局详情泄漏。
            garrisons[key] = {
                "member_count": None,
                "total_troops": None,
                "guest_count": None,
                "players": [],
                "hidden": True,
            }
        else:
            garrisons[key] = build_garrison_context(defending, coalition["commander_guest_limit"])
    return garrisons


def build_special_production_options(
    *,
    season: Any,
    sites: dict[str, Any],
    faction_states: dict[str, Any],
    state: dict[str, Any],
    node_rules: dict[str, Any],
    definitions: dict[str, Any],
    special_rules: dict[str, Any],
    resource_economy: dict[str, Any],
    troops: dict[str, int],
    now: datetime,
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    for troop_key, spec in special_rules.items():
        special_site = sites.get(spec["site_key"])
        owner = special_site.owner if special_site else ""
        owner_state = faction_states.get(owner)
        producing = bool(
            owner_state
            and state["combat_open"]
            and owner_state.produced_at <= now
            and special_site
            and special_site.protected_until
        )
        options.append(
            {
                "key": troop_key,
                "name": definitions.get(troop_key, {}).get("label", troop_key),
                "site_key": spec["site_key"],
                "site_name": node_rules.get(spec["site_key"], {}).get("name", spec["site_key"]),
                "owner": owner,
                "owner_label": FACTION_NAMES.get(owner, "尚无阵营占领"),
                "rate": spec["rate"] * (owner_state.levels.get("training", 1) if owner_state else 1),
                "daily_rate": (
                    round(
                        economic_population(season, owner)
                        * resource_economy["training"]["cavalry_daily_capacity_per_active"],
                        2,
                    )
                    if resource_economy["enabled"]
                    else None
                ),
                "producing": producing,
                "available": troops.get(troop_key, 0),
            }
        )
    return options


def _build_site_payload(
    *,
    key: str,
    site: Any,
    member: Any,
    campaign: dict[str, Any],
    occupation: dict[str, Any],
    population: dict[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    if not site:
        return None
    site_rule = campaign["sites"][key]
    hotspot_multiplier = population.get("hotspot_multiplier", 1) if population.get("hotspot") == key else 1
    return {
        "guards": site.guards,
        "durability": site.durability,
        "control": site.control,
        "max_durability": site.npc_profile.get("durability", site_rule["durability"]),
        "control_required": site_rule["control_required"],
        "tower": tower_state(site),
        "repair_ready_at": repair_ready_at(site),
        "recovery": recovery_status(site, now) if member and member.faction and site.owner == member.faction else {},
        "capture_points": site_rule["score_per_tick"] * occupation["capture_score_ticks"],
        "points_per_tick": site_rule["score_per_tick"] * hotspot_multiplier,
        "other_day_points_per_tick": (
            site_rule["weekday_score_per_tick"] * hotspot_multiplier if "weekday_score_per_tick" in site_rule else None
        ),
        "protected_until": site.protected_until if site.protected_until and site.protected_until > now else None,
    }


def _resolve_allowed_node_modes(
    *,
    key: str,
    rule: dict[str, Any],
    site: Any,
    member: Any,
    simplified: dict[str, Any],
    hitpoints: dict[str, Any],
    now: datetime,
) -> list[str]:
    allowed = list(rule.get("modes", []))
    if simplified["enabled"] and key == "river:docks":
        allowed = [mode for mode in allowed if mode != "transport"]
    if site and member and member.faction:
        if site.owner == member.faction:
            allowed = [mode for mode in allowed if mode not in {"attack", "siege"}]
            if simplified["enabled"] and not needs_repair(site):
                allowed = [mode for mode in allowed if mode != "repair"]
        else:
            allowed = [mode for mode in allowed if mode not in {"garrison", "repair"}]
            if site.guards and not simplified["enabled"]:
                allowed = [mode for mode in allowed if mode != "siege"]
            if site.protected_until and site.protected_until > now:
                allowed = [mode for mode in allowed if mode not in {"attack", "siege"}]
            if simplified["enabled"] and not needs_repair(site):
                allowed = [mode for mode in allowed if mode != "repair"]
    if member and not member.faction:
        allowed = [mode for mode in allowed if mode in {"pve", "explore", "npc_intercept"}]
    if site and hitpoints["enabled"]:
        ready = repair_ready_at(site)
        if ready and now < ready:
            allowed = [mode for mode in allowed if mode != "repair"]
    return allowed


def build_season_maps(
    *,
    season: Any,
    member: Any,
    assigned: bool,
    state: dict[str, Any],
    campaign: dict[str, Any],
    economy: dict[str, Any],
    expedition_rules: dict[str, Any],
    coalition: dict[str, Any],
    activity_rules: dict[str, Any],
    resource_economy: dict[str, Any],
    collection_config: dict[str, Any],
    collection_enabled: bool,
    collection_rules: dict[str, Any],
    simplified: dict[str, Any],
    hitpoints: dict[str, Any],
    occupation: dict[str, Any],
    population: dict[str, Any],
    sites: dict[str, Any],
    node_rules: dict[str, Any],
    intels: list[dict[str, Any]],
    exploration_remaining: int,
    transport_targets: list[dict[str, Any]],
    enemy_transports: list[Any],
    friendly_transports: list[Any],
    convoy_participants: dict[int, dict[str, int]],
    rallies: list[dict[str, Any]],
    garrisons: dict[str, dict[str, Any]],
    attack_busy: bool,
    garrison_busy: bool,
    material_summary: dict[str, Any],
    resources: dict[str, int],
    pve_storage_caps: dict[str, int],
    schedule_label: str,
    special_production_options: list[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    manifest_path = str(Path(settings.BASE_DIR) / "data/images/pvp/layers-v1/manifest.json")
    maps = copy.deepcopy(load_season_manifest_maps(manifest_path))
    known_sites = {row["payload"].get("target_site_key") for row in intels}
    multiplier = material_summary.get("next_multiplier", 1)
    max_percent = int(collection_rules.get("maximum_percent", 100)) if collection_enabled else 100
    npc = campaign.get("npc_encounters") or {}

    for region in maps:
        region["background"] = "season-assets/" + region["background"].removesuffix(".png") + ".webp"
        for node in region["nodes"]:
            key = region["key"] + ":" + node["id"]
            rule = node_rules[key]
            node.update(rule, key=key, unlocked=bool(season and state["day"] >= rule["unlock_day"]))
            node["image"] = "season-assets/" + node["image"].removesuffix(".png") + ".webp"
            site = sites.get(key)
            node["site"] = _build_site_payload(
                key=key,
                site=site,
                member=member,
                campaign=campaign,
                occupation=occupation,
                population=population,
                now=now,
            )
            node["owner_label"] = FACTION_NAMES.get(site.owner, "中立守军") if site else ""
            node["occupation_class"] = site.owner or "neutral" if site else ""
            node["occupation_label"] = (
                f"{FACTION_NAMES[site.owner]}占领" if site and site.owner else "中立 · 未占领" if site else ""
            )
            allowed = _resolve_allowed_node_modes(
                key=key,
                rule=rule,
                site=site,
                member=member,
                simplified=simplified,
                hitpoints=hitpoints,
                now=now,
            )
            node["transport_targets"] = transport_targets
            gateway = sites.get("river:docks" if key == "river:warehouse" else key)
            node["transport_route_blocked"] = bool(
                gateway and member and member.faction and gateway.owner not in {"", member.faction}
            )
            node["enemy_transports"] = [
                {
                    "id": run.pk,
                    "name": run.member.manor.display_name,
                    "count": sum(run.cargo.values()),
                    "remaining_seconds": max(0, int((run.due_at - now).total_seconds())),
                    "remaining_label": format_duration_label(max(0, int((run.due_at - now).total_seconds()))),
                    "encounter": run.result.get("activity", {}).get("encounter_version") == 1,
                    "attackers": convoy_participants.get(run.pk, {}).get("intercept", 0),
                    "escorts": 1 + convoy_participants.get(run.pk, {}).get("escort", 0),
                }
                for run in enemy_transports
                if run.node_key == key or (key == "river:docks" and run.node_key == "river:warehouse")
            ]
            node["friendly_transports"] = [
                {
                    "id": run.pk,
                    "name": run.member.manor.display_name,
                    "count": sum(run.cargo.values()),
                    "remaining_label": format_duration_label(max(0, int((run.due_at - now).total_seconds()))),
                    "attackers": convoy_participants.get(run.pk, {}).get("intercept", 0),
                    "escorts": 1 + convoy_participants.get(run.pk, {}).get("escort", 0),
                }
                for run in friendly_transports
                if member and run.member_id != member.pk and key == "river:docks"
            ]
            node["has_intel"] = any(row["node_key"] == key for row in intels)
            node["scout_targets"] = [
                {"key": site_key, "name": site_config["name"], "known": site_key in known_sites}
                for site_key, site_config in campaign["sites"].items()
            ]
            # 地图数据也会序列化到页面，库存须与己方据点的展示权限一致。
            node["site_supplies"] = (
                dict(site.supplies) if site and assigned and member and site.owner == member.faction else {}
            )
            node["modes"] = [
                {
                    "key": mode,
                    "name": MODE_NAMES[mode],
                    "travel_label": format_duration_label(
                        expedition_rules.get("mode_travel_seconds", {}).get(
                            mode, expedition_rules["travel_seconds"][key]
                        )
                    ),
                    "disabled": activity_rules["enabled"]
                    and (
                        (mode == "intercept" and not node["enemy_transports"])
                        or (mode == "escort" and not node["friendly_transports"])
                        or (
                            mode == "transport"
                            and resource_economy["enabled"]
                            and (not transport_targets or node["transport_route_blocked"])
                        )
                        or (
                            mode == "explore"
                            and (not exploration_remaining or all(row["known"] for row in node["scout_targets"]))
                        )
                    ),
                }
                for mode in allowed
            ]
            node["rally_modes"] = [
                {
                    "key": mode,
                    "name": "集结攻城" if simplified["enabled"] else "集结攻坚" if mode == "attack" else "集结破城",
                }
                for mode in allowed
                if coalition["enabled"] and not attack_busy and mode in {"attack", "siege"}
            ]
            node["personal_modes"] = [
                (
                    {**row, "name": "单人攻坚" if row["key"] == "attack" else "单人破城"}
                    if coalition["enabled"] and row["key"] in {"attack", "siege"}
                    else row
                )
                for row in node["modes"]
            ]
            if coalition["enabled"]:
                node["personal_modes"] = [
                    row
                    for row in node["personal_modes"]
                    if not (garrison_busy if row["key"] in {"garrison", "escort"} else attack_busy)
                ]
            node["rallies"] = [row for row in rallies if row["node_key"] == key]
            node["garrison"] = garrisons.get(key)
            if collection_enabled and npc.get("enabled"):
                spec = npc.get("collection", {})
                base = spec.get("base_levels", {}).get(key)
                if base is not None:
                    node["collection_enemies"] = [
                        {
                            "count": row["count"],
                            "rarity": COLLECTION_RARITY_NAMES.get(row["rarity"], row["rarity"]),
                            "level": base + row["level_bonus"],
                        }
                        for row in spec["waves"][: collection_config["max_waves"]]
                    ]
            pve_amounts = economy["pve"].get(key, {}).get("resources", {})
            if resource_economy["enabled"]:
                kind = PVE_NODE_RESOURCE_KINDS.get(key)
                pve_amounts = resource_economy["pve"].get(kind, {}) if kind else {}
            node["pve_reward_label"] = (
                "全额收益" if multiplier == 1 else "半额收益" if multiplier > 0 else "今日物资奖励已领完"
            )
            node["pve_reward_count"] = (
                material_summary.get("full_remaining", 0)
                if multiplier == 1
                else material_summary.get("half_remaining", 0)
            )
            node["pve_preview"] = [
                {
                    "key": resource,
                    "name": RESOURCE_NAMES[resource],
                    "amount": _pve_scaled_amount(
                        amount,
                        multiplier,
                        collection_enabled=collection_enabled,
                        maximum_percent=max_percent,
                    ),
                }
                for resource, amount in pve_amounts.items()
            ]
            intended = {
                resource: _pve_scaled_amount(
                    amount,
                    multiplier,
                    collection_enabled=collection_enabled,
                    maximum_percent=max_percent,
                )
                for resource, amount in pve_amounts.items()
                if int(amount * multiplier) > 0
            }
            free = {
                resource: max(0, pve_storage_caps.get(resource, 0) - resources.get(resource, 0))
                for resource in intended
            }
            node["pve_material_available"] = bool(intended)
            node["pve_storage_limited"] = bool(
                pve_storage_caps and any(amount > free[resource] for resource, amount in intended.items())
            )
            node["pve_storage_full"] = bool(pve_storage_caps and intended and not any(free.values()))
            node["pve_resources"] = [
                {"key": resource, "name": RESOURCE_NAMES[resource], "amount": amount}
                for resource, amount in pve_amounts.items()
            ]
            node["training_potential"] = (
                normal_training_potential(pve_amounts, resource_economy["training"]["normal_cost_per_10"])
                if resource_economy["enabled"]
                else 0
            )
            node["travel_label"] = format_duration_label(expedition_rules["travel_seconds"][key])
            node["schedule_closed"] = bool(season and key == "river:town" and not city_open(season, now))
            node["schedule_message"] = "古城仅在" + schedule_label + "，当前可查看战况。"
            node["special_production"] = [row for row in special_production_options if row["site_key"] == key]
    return maps


def finalize_rally_details(
    *,
    rallies: list[dict[str, Any]],
    rally_models: dict[int, Any],
    node_images: dict[str, str],
    portrait_guests: dict[int, Any],
    node_rules: dict[str, Any],
    sites: dict[str, Any],
    season: Any,
    state: dict[str, Any],
    faction: str,
    simplified: dict[str, Any],
    expedition_rules: dict[str, Any],
    now: datetime,
) -> None:
    for rally in rallies:
        model = rally_models[rally["id"]]
        rally["image"] = node_images.get(rally["node_key"], "")
        rally["slots"] = rally_slots(model, model.participating_runs, portrait_guests, rally["target_members"])
        rule = node_rules[rally["node_key"]]
        rally_site = sites.get(rally["node_key"])
        destination_open = bool(
            season is not None
            and state["day"] >= rule["unlock_day"]
            and (rally["node_key"] != "river:town" or city_open(season, now))
            and rally_site
            and rally_site.owner != faction
            and (not rally_site.protected_until or rally_site.protected_until <= now)
            and (rally["kind"] != "siege" or not rally_site.guards or simplified["enabled"])
        )
        rally["can_join"] = bool(rally["can_join"] and destination_open)
        rally["node_name"] = rule["name"]
        rally["node"] = {
            "key": rally["node_key"],
            "travel_label": format_duration_label(expedition_rules["travel_seconds"][rally["node_key"]]),
            "modes": [{"key": rally["kind"], "name": rally["kind_label"]}],
        }


def attach_map_reservations(
    *,
    maps: list[dict[str, Any]],
    reservation: dict[str, Any],
    playability: dict[str, Any],
    coalition: dict[str, Any],
    assigned: bool,
    combat_open: bool,
) -> list[dict[str, Any]]:
    reservation_targets = [
        {"key": node["key"], "name": node["name"]}
        for region in maps
        for node in region["nodes"]
        if node.get("rally_modes") and node["unlocked"] and not node.get("schedule_closed")
    ]
    for region in maps:
        for node in region["nodes"]:
            node["reservation_targets"] = [target for target in reservation_targets if target["key"] == node["key"]]
            node["reservation_available"] = bool(
                playability["enabled"]
                and coalition["enabled"]
                and assigned
                and combat_open
                and node["reservation_targets"]
                and not (reservation.get("status") == "pending" and reservation.get("node_key") != node["key"])
            )
            node["reservation"] = reservation if reservation.get("node_key") == node["key"] else {}
    return reservation_targets
