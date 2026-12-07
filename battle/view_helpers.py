from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import TYPE_CHECKING, Any, Iterable

from django.apps import apps
from django.db.models import Q

from common.constants.resources import ResourceType
from core.game_data.technology import troop_display_sort_key
from core.game_data.troop_device_bonus_display import format_aggregated_troop_device_bonus
from gameplay.utils.template_loader import get_item_templates_by_keys
from guests.models import Guest, GuestTemplate, SkillBook

from .report_events import (
    group_action_recovery_events,
    group_inline_support_events,
    prepare_passive_display_events,
    report_event_side,
)

if TYPE_CHECKING:
    from .models import BattleReport

_RESOURCE_LABELS = {key: label for key, label in ResourceType.choices}
_RESOURCE_LABELS["guild_contribution"] = "帮会贡献"
_REWARD_RARITIES = frozenset({"default", "black", "gray", "green", "blue", "red", "purple", "orange"})


def _load_mission_run_for_report(report: "BattleReport"):
    MissionRun = apps.get_model("gameplay", "MissionRun")
    return MissionRun.objects.filter(battle_report=report).select_related("mission").first()


def _load_raid_run_for_report(report: "BattleReport"):
    RaidRun = apps.get_model("gameplay", "RaidRun")
    return RaidRun.objects.select_related("attacker", "defender").filter(battle_report=report).first()


def _load_arena_match_for_report(report: "BattleReport"):
    ArenaMatch = apps.get_model("gameplay", "ArenaMatch")
    return (
        ArenaMatch.objects.select_related(
            "attacker_entry__manor",
            "defender_entry__manor",
        )
        .filter(battle_report=report)
        .first()
    )


def _load_arena_coop_event_for_report(report: "BattleReport"):
    ArenaCoopEvent = apps.get_model("gameplay", "ArenaCoopEvent")
    return ArenaCoopEvent.objects.filter(battle_report=report).first()


def _load_arena_wheel_bout_for_report(report: "BattleReport"):
    report_id = getattr(report, "pk", None)
    if not report_id:
        return None
    ArenaWheelBout = apps.get_model("gameplay", "ArenaWheelBout")
    return (
        ArenaWheelBout.objects.select_related(
            "event",
            "team_a_entry__manor",
            "team_b_entry__manor",
        )
        .filter(battle_report_id=report_id)
        .first()
    )


def _load_arena_ring_match_for_report(report: "BattleReport"):
    if not getattr(report, "pk", None):
        return None
    ArenaRingMatch = apps.get_model("gameplay", "ArenaRingMatch")
    return ArenaRingMatch.objects.filter(battle_report=report).first()


def _load_arena_ladder_match_for_report(report: "BattleReport"):
    report_id = getattr(report, "pk", None)
    if not report_id:
        return None
    ArenaLadderMatch = apps.get_model("gameplay", "ArenaLadderMatch")
    return (
        ArenaLadderMatch.objects.filter(
            Q(bout_1_report_id=report_id) | Q(bout_2_report_id=report_id) | Q(bout_3_report_id=report_id)
        )
        .select_related("attacker_manor__user", "defender_manor__user")
        .first()
    )


def _load_guild_mission_run_for_report(report: "BattleReport"):
    GuildMissionRun = apps.get_model("guilds", "GuildMissionRun")
    return GuildMissionRun.objects.filter(battle_report=report).first()


def _load_guild_raid_run_for_report(report: "BattleReport"):
    GuildRaidRun = apps.get_model("guilds", "GuildRaidRun")
    return GuildRaidRun.objects.filter(battle_report=report).first()


def _load_guild_weekly_boss_attack_for_report(report: "BattleReport"):
    if not getattr(report, "pk", None):
        return None
    GuildWeeklyBossAttack = apps.get_model("guilds", "GuildWeeklyBossAttack")
    return GuildWeeklyBossAttack.objects.filter(battle_report=report).first()


def _load_report_message_for_manor(report: "BattleReport", *, manor_id: int):
    report_id = getattr(report, "pk", None)
    if not report_id:
        return None

    Message = apps.get_model("gameplay", "Message")
    messages = Message.objects.filter(battle_report_id=report_id, manor_id=manor_id).order_by("-created_at", "-id")
    auxiliary_titles = {"门客被俘通知", "唯一门客失去通知", "监牢俘虏被夺通知", "监牢俘虏夺取通知"}
    first_message = None
    for message in messages:
        if first_message is None:
            first_message = message
        if str(getattr(message, "title", "") or "").strip() not in auxiliary_titles:
            return message
    return first_message


def _resolve_guild_raid_player_side(guild_raid_run: Any, *, report: "BattleReport", manor_id: int) -> str | None:
    GuildMember = apps.get_model("guilds", "GuildMember")
    if GuildMember.objects.filter(
        guild_id=guild_raid_run.defender_guild_id,
        is_active=True,
        user__manor__id=manor_id,
    ).exists():
        return "defender"
    if GuildMember.objects.filter(
        guild_id=guild_raid_run.attacker_guild_id,
        is_active=True,
        user__manor__id=manor_id,
    ).exists():
        return "attacker"

    report_message = _load_report_message_for_manor(report, manor_id=manor_id)
    if report_message is None:
        return None

    title = str(getattr(report_message, "title", "") or "").strip()
    if "防守" in title:
        return "defender"
    if "进攻" in title:
        return "attacker"
    return None


def _extract_raid_resource_drops(raid_run: Any) -> dict[str, int]:
    drops = {
        str(key): int(amount)
        for key, amount in dict(getattr(raid_run, "loot_resources", {}) or {}).items()
        if int(amount)
    }
    loot_silver = int(getattr(raid_run, "loot_silver", 0) or 0)
    if loot_silver:
        drops["silver"] = drops.get("silver", 0) + loot_silver
    return drops


def _extract_raid_item_drops(raid_run: Any) -> dict[str, int]:
    return {
        str(key): int(amount) for key, amount in dict(getattr(raid_run, "loot_items", {}) or {}).items() if int(amount)
    }


def _build_arena_wheel_context(arena_wheel_bout: Any, *, manor_id: int) -> dict[str, Any]:
    team_a_entry = arena_wheel_bout.team_a_entry
    team_b_entry = arena_wheel_bout.team_b_entry
    attacker_entry = team_a_entry if arena_wheel_bout.team_a_is_attacker else team_b_entry
    defender_entry = team_b_entry if arena_wheel_bout.team_a_is_attacker else team_a_entry
    entries = list(
        arena_wheel_bout.event.entries.select_related("manor")
        .filter(team__in=["A", "B"])
        .exclude(status="cancelled")
        .order_by("team", "team_order", "id")
    )
    viewer_team = next((entry.team for entry in entries if entry.manor_id == manor_id), None)
    if viewer_team == attacker_entry.team:
        player_side = "attacker"
    elif viewer_team == defender_entry.team:
        player_side = "defender"
    else:
        player_side = "spectator"
    teams = []
    for team, active_entry, name in (("A", team_a_entry, "甲队"), ("B", team_b_entry, "乙队")):
        label = ("我方队伍" if team == viewer_team else "敌方队伍") if viewer_team else name
        teams.append(
            {
                "label": f"{label}（{name}）" if viewer_team else label,
                "members": "、".join(entry.manor.display_name for entry in entries if entry.team == team),
                "active_player": active_entry.manor.display_name,
            }
        )
    if viewer_team == "B":
        teams.reverse()
    return {
        "player_side": player_side,
        "raid_run": None,
        "arena_wheel_bout": arena_wheel_bout,
        "arena_wheel_teams": teams,
    }


def _resolve_guild_raid_context(guild_raid_run: Any, *, report: "BattleReport", manor_id: int) -> dict[str, Any]:
    guild_raid_player_side = _resolve_guild_raid_player_side(guild_raid_run, report=report, manor_id=manor_id)
    if guild_raid_player_side is None:
        guild_raid_player_side = infer_side_from_guest_ownership(report, manor_id)
    if guild_raid_player_side is None:
        if report.manor_id == manor_id:
            guild_raid_player_side = "attacker"
        elif report.messages.filter(manor_id=manor_id).exists():
            guild_raid_player_side = "defender"
        else:
            guild_raid_player_side = "attacker"
    return {"player_side": guild_raid_player_side, "raid_run": guild_raid_run}


def _resolve_arena_runtime_context(report: "BattleReport", *, manor_id: int) -> dict[str, Any] | None:
    arena_match = _load_arena_match_for_report(report)
    if arena_match:
        if arena_match.defender_entry_id and getattr(arena_match.defender_entry, "manor_id", None) == manor_id:
            return {"player_side": "defender", "raid_run": None, "arena_match": arena_match}
        if getattr(arena_match.attacker_entry, "manor_id", None) == manor_id:
            return {"player_side": "attacker", "raid_run": None, "arena_match": arena_match}
        return {"player_side": "spectator", "raid_run": None, "arena_match": arena_match}

    arena_wheel_bout = _load_arena_wheel_bout_for_report(report)
    if arena_wheel_bout:
        return _build_arena_wheel_context(arena_wheel_bout, manor_id=manor_id)

    # Preserve the recipient's team perspective after expired wheel events are cleaned up.
    if getattr(report, "battle_type", "") == "arena":
        report_message = _load_report_message_for_manor(report, manor_id=manor_id)
        attachments = getattr(report_message, "attachments", None)
        wheel_snapshot = attachments.get("arena_wheel") if isinstance(attachments, dict) else None
        if isinstance(wheel_snapshot, dict) and wheel_snapshot.get("player_side") in {"attacker", "defender"}:
            return {
                "player_side": wheel_snapshot["player_side"],
                "raid_run": None,
                "arena_wheel_teams": wheel_snapshot.get("teams", []),
            }

    ring_match = _load_arena_ring_match_for_report(report)
    if ring_match:
        side = (
            "defender"
            if ring_match.defender_id == manor_id
            else ("attacker" if ring_match.attacker_id == manor_id else "spectator")
        )
        return {"player_side": side, "raid_run": None}

    arena_coop_event = _load_arena_coop_event_for_report(report)
    if arena_coop_event:
        side = "attacker" if arena_coop_event.entries.filter(manor_id=manor_id).exists() else "spectator"
        return {"player_side": side, "raid_run": None}

    return None


def resolve_report_runtime_context(report: "BattleReport", *, manor_id: int) -> dict[str, Any]:
    battle_type = str(getattr(report, "battle_type", "") or "").strip()

    if battle_type == "season":
        # 赛季流水保留参战身份，门客叛逃、归队或队伍后续换战报不改变历史视角。
        if report.manor_id == manor_id:
            return {"player_side": "attacker", "raid_run": None}
        from gameplay.models import SeasonAction

        action_results = list(
            SeasonAction.objects.filter(report=report, member__manor_id=manor_id).values_list("result", flat=True)
        )
        for result in action_results:
            combat_side = result.get("combat_side") if isinstance(result, dict) else None
            if combat_side in ("attacker", "defender"):
                return {"player_side": combat_side, "raid_run": None}
        if action_results:
            return {"player_side": "defender", "raid_run": None}

    if battle_type in {"arena_trial", "guild_boss"}:
        return {"player_side": "attacker", "raid_run": None}

    if battle_type == "raid":
        raid_run = _load_raid_run_for_report(report)
        if raid_run:
            side = "defender" if raid_run.defender_id == manor_id else "attacker"
            return {"player_side": side, "raid_run": raid_run}
        if report.manor_id == manor_id:
            return {"player_side": "attacker", "raid_run": None}
        if report.messages.filter(manor_id=manor_id).exists():
            return {"player_side": "defender", "raid_run": None}
        return {"player_side": "attacker", "raid_run": None}

    checked_tables: set[str] = set()

    if battle_type == "arena_coop":
        checked_tables.add("arena_coop")
        arena_coop_event = _load_arena_coop_event_for_report(report)
        if arena_coop_event:
            side = "attacker" if arena_coop_event.entries.filter(manor_id=manor_id).exists() else "spectator"
            return {"player_side": side, "raid_run": None}

    if battle_type == "arena_ladder":
        ladder_match = _load_arena_ladder_match_for_report(report)
        if ladder_match:
            if ladder_match.defender_manor_id == manor_id:
                side = "defender"
            elif ladder_match.attacker_manor_id == manor_id:
                side = "attacker"
            else:
                side = "spectator"
            return {"player_side": side, "raid_run": None}
        return {"player_side": "attacker" if report.manor_id == manor_id else "defender", "raid_run": None}

    if battle_type == "arena":
        arena_ctx = _resolve_arena_runtime_context(report, manor_id=manor_id)
        if arena_ctx is not None:
            return arena_ctx
        if report.manor_id == manor_id:
            return {"player_side": "attacker", "raid_run": None}
        if report.messages.filter(manor_id=manor_id).exists():
            return {"player_side": "defender", "raid_run": None}
        return {"player_side": "attacker", "raid_run": None}

    if battle_type == "guild_raid":
        checked_tables.add("guild_raid")
        guild_raid_run = _load_guild_raid_run_for_report(report)
        if guild_raid_run:
            return _resolve_guild_raid_context(guild_raid_run, report=report, manor_id=manor_id)

    if battle_type == "guild_mission":
        checked_tables.add("guild_mission")
        if _load_guild_mission_run_for_report(report):
            return {"player_side": "attacker", "raid_run": None}

    mission_run = _load_mission_run_for_report(report)
    if mission_run:
        return {
            "player_side": "defender" if mission_run.mission.is_defense else "attacker",
            "raid_run": None,
        }

    # 兼容历史/自定义 battle_type 战报的兜底查找链（跳过上方已查过且未命中的表）。
    raid_run = _load_raid_run_for_report(report)
    if raid_run:
        side = "defender" if raid_run.defender_id == manor_id else "attacker"
        return {"player_side": side, "raid_run": raid_run}

    if "arena_coop" not in checked_tables:
        arena_ctx = _resolve_arena_runtime_context(report, manor_id=manor_id)
        if arena_ctx is not None:
            return arena_ctx

    if "guild_mission" not in checked_tables:
        guild_mission_run = _load_guild_mission_run_for_report(report)
        if guild_mission_run:
            return {"player_side": "attacker", "raid_run": None}

    if _load_guild_weekly_boss_attack_for_report(report):
        return {"player_side": "attacker", "raid_run": None}

    if "guild_raid" not in checked_tables:
        guild_raid_run = _load_guild_raid_run_for_report(report)
        if guild_raid_run:
            return _resolve_guild_raid_context(guild_raid_run, report=report, manor_id=manor_id)

    inferred_side = infer_side_from_guest_ownership(report, manor_id)
    if inferred_side:
        return {"player_side": inferred_side, "raid_run": None}

    if report.manor_id == manor_id:
        return {"player_side": "attacker", "raid_run": None}
    if report.messages.filter(manor_id=manor_id).exists():
        return {"player_side": "defender", "raid_run": None}
    return {"player_side": "attacker", "raid_run": None}


def collect_template_keys(
    attacker_team: list[dict[str, Any]],
    defender_team: list[dict[str, Any]],
    rounds: Iterable[dict[str, Any]] = (),
) -> set[str]:
    template_keys: set[str] = set()
    for member in attacker_team + defender_team:
        key = str(member.get("template_key") or "").strip()
        if key:
            template_keys.add(key)

    for round_data in rounds:
        lineups = round_data.get("lineups")
        if not isinstance(lineups, dict):
            continue
        for side in ("attacker", "defender"):
            side_lineup = lineups.get(side)
            if not isinstance(side_lineup, dict):
                continue
            guests = side_lineup.get("guests")
            if not isinstance(guests, list):
                continue
            for member in guests:
                if not isinstance(member, dict):
                    continue
                key = str(member.get("template_key") or "").strip()
                if key:
                    template_keys.add(key)
    return template_keys


def extract_valid_guest_ids(team: list[dict[str, Any]]) -> set[int]:
    ids: set[int] = set()
    for member in team:
        raw_id = member.get("guest_id")
        if raw_id is None:
            continue
        if not isinstance(raw_id, (int, str)):
            continue
        try:
            guest_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if guest_id > 0:
            ids.add(guest_id)
    return ids


def load_avatar_map(template_keys: set[str]) -> dict[str, str]:
    avatar_map: dict[str, str] = {}
    if not template_keys:
        return avatar_map

    for template in GuestTemplate.objects.filter(key__in=template_keys).only("key", "avatar"):
        if template.avatar:
            avatar_map[template.key] = template.avatar.url
    return avatar_map


def attach_avatar_urls(team: list[dict[str, Any]], avatar_map: dict[str, str]) -> None:
    for member in team:
        stored_avatar_url = member.get("avatar_url")
        if isinstance(stored_avatar_url, str) and stored_avatar_url.strip():
            member["avatar_url"] = stored_avatar_url.strip()
            continue
        member["avatar_url"] = avatar_map.get(str(member.get("template_key") or ""), "")


def serialize_equipment_bonus_rows(raw_rows: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    rows: list[dict[str, Any]] = []
    for raw_row in raw_rows:
        if not isinstance(raw_row, Mapping):
            continue
        effect_text = format_aggregated_troop_device_bonus(raw_row.get("bonuses"))
        if not effect_text:
            continue
        raw_effective_count = raw_row.get("effective_count")
        effective_count = (
            int(raw_effective_count)
            if isinstance(raw_effective_count, int)
            and not isinstance(raw_effective_count, bool)
            and raw_effective_count > 0
            else None
        )
        raw_equipped_count = raw_row.get("equipped_count")
        equipped_count = (
            int(raw_equipped_count)
            if isinstance(raw_equipped_count, int)
            and not isinstance(raw_equipped_count, bool)
            and raw_equipped_count > 0
            else effective_count
        )
        rows.append(
            {
                "template_key": str(raw_row.get("template_key") or ""),
                "name": str(raw_row.get("name") or "器械加成"),
                "effective_count": effective_count,
                "equipped_count": equipped_count,
                "capped": bool(raw_row.get("capped")) and effective_count is not None,
                "effect_text": effect_text,
            }
        )
    return rows


def serialize_casualty_rows(raw_loss: Any) -> list[dict[str, Any]]:
    """Serialize positive casualty entries for the battle settlement table."""
    if not isinstance(raw_loss, Mapping):
        return []

    raw_casualties = raw_loss.get("casualties")
    if not isinstance(raw_casualties, list):
        return []

    rows: list[dict[str, Any]] = []
    for raw_entry in raw_casualties:
        if not isinstance(raw_entry, Mapping):
            continue

        try:
            lost = int(raw_entry.get("lost", 0) or 0)
        except (TypeError, ValueError):
            continue
        if lost <= 0:
            continue

        label = str(raw_entry.get("label") or raw_entry.get("name") or raw_entry.get("key") or "").strip()
        if not label:
            continue
        rows.append({"label": label, "lost": lost})

    rows.sort(key=lambda row: troop_display_sort_key("", row["label"]))
    return rows


def resolve_equipment_bonus_perspective(
    report: "BattleReport",
    player_side: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    attacker = serialize_equipment_bonus_rows(report.attacker_equipment_bonuses)
    defender = serialize_equipment_bonus_rows(report.defender_equipment_bonuses)
    if player_side == "defender":
        return defender, attacker
    return attacker, defender


def _guest_agility_sort_key(guest: dict[str, Any]) -> tuple[int, float]:
    raw_agility = guest.get("agility")
    if isinstance(raw_agility, bool):
        return (0, 0.0)
    try:
        agility = float(str(raw_agility))
    except (TypeError, ValueError):
        return (0, 0.0)
    if not isfinite(agility):
        return (0, 0.0)
    return (1, agility)


def _normalize_round_lineup_side(raw_side: Any, avatar_map: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(raw_side, dict):
        return {"guests": [], "city_defenses": [], "troops": []}

    guests: list[dict[str, Any]] = []
    raw_guests = raw_side.get("guests")
    if isinstance(raw_guests, list):
        for raw_guest in raw_guests:
            if not isinstance(raw_guest, dict):
                continue
            guest = dict(raw_guest)
            guest["name"] = str(raw_guest.get("name") or "门客")
            stored_avatar_url = raw_guest.get("avatar_url")
            if isinstance(stored_avatar_url, str) and stored_avatar_url.strip():
                guest["avatar_url"] = stored_avatar_url.strip()
            else:
                guest["avatar_url"] = avatar_map.get(str(raw_guest.get("template_key") or ""), "")
            guests.append(guest)

        guests.sort(key=_guest_agility_sort_key, reverse=True)

    troops: list[dict[str, Any]] = []
    raw_troops = raw_side.get("troops")
    if isinstance(raw_troops, list):
        for raw_troop in raw_troops:
            if not isinstance(raw_troop, dict):
                continue
            try:
                count = max(0, int(raw_troop.get("count") or 0))
            except (TypeError, ValueError):
                continue
            if count <= 0:
                continue
            troops.append(
                {
                    **raw_troop,
                    "name": str(raw_troop.get("name") or raw_troop.get("label") or "护院"),
                    "count": count,
                }
            )

    raw_city_defenses = raw_side.get("city_defenses")
    city_defenses = serialize_city_defense_rows(
        [row for row in raw_city_defenses if isinstance(row, dict)] if isinstance(raw_city_defenses, list) else []
    )

    troops.sort(
        key=lambda row: troop_display_sort_key(str(row.get("template_key") or row.get("key") or ""), row["name"])
    )
    return {"guests": guests, "city_defenses": city_defenses, "troops": troops}


def _is_dust_ruse_event(event: dict[str, Any]) -> bool:
    return event.get("type") == "passive" and event.get("effect") == "疑兵扬尘"


def build_battle_prelude(rounds: Iterable[dict[str, Any]], template_keys: set[str]) -> str:
    """疑兵是战前说明；兼容已有战报中按回合记录的旧提示。"""
    has_bridge = "task_zhanlong_zhangfei_bridge" in template_keys
    has_old_notice = any(
        _is_dust_ruse_event(event)
        for row in rounds
        if isinstance(row, dict)
        for event in row.get("events", []) or []
        if isinstance(event, dict)
    )
    if has_bridge or has_old_notice:
        return "桥后烟尘散去，所谓百万大军只是骑兵往来扬尘的疑兵。"
    return ""


def build_rounds_display(
    rounds: Iterable[dict[str, Any]],
    avatar_map: dict[str, str],
    *,
    left_side: str = "attacker",
) -> list[dict[str, Any]]:
    resolved_left_side = "defender" if left_side == "defender" else "attacker"
    display_rounds: list[dict[str, Any]] = []
    for raw_round in rounds:
        if not isinstance(raw_round, dict):
            continue
        raw_lineups = raw_round.get("lineups")
        has_lineup_snapshot = isinstance(raw_lineups, dict) and "attacker" in raw_lineups and "defender" in raw_lineups
        lineups = raw_lineups if isinstance(raw_lineups, dict) else {}
        attacker_lineup = _normalize_round_lineup_side(lineups.get("attacker"), avatar_map)
        defender_lineup = _normalize_round_lineup_side(lineups.get("defender"), avatar_map)
        events = group_action_recovery_events(
            group_inline_support_events(
                prepare_passive_display_events(
                    event
                    for event in (raw_round.get("events") or [])
                    if isinstance(event, dict) and not _is_dust_ruse_event(event)
                )
            )
        )
        attacker_events = [event for event in events if report_event_side(event) == "attacker"]
        defender_events = [event for event in events if report_event_side(event) == "defender"]
        left_lineup, right_lineup = (
            (defender_lineup, attacker_lineup)
            if resolved_left_side == "defender"
            else (attacker_lineup, defender_lineup)
        )
        left_events, right_events = (
            (defender_events, attacker_events)
            if resolved_left_side == "defender"
            else (attacker_events, defender_events)
        )
        display_rounds.append(
            {
                **raw_round,
                "has_lineup_snapshot": has_lineup_snapshot,
                "lineups": {
                    "attacker": attacker_lineup,
                    "defender": defender_lineup,
                },
                "left_lineup": left_lineup,
                "right_lineup": right_lineup,
                "attacker_events": attacker_events,
                "defender_events": defender_events,
                "left_events": left_events,
                "right_events": right_events,
                "unassigned_events": [event for event in events if not report_event_side(event)],
            }
        )
    return display_rounds


def resolve_perspective(
    report: "BattleReport",
    player_side: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], dict[str, int], dict[str, Any], dict[str, Any]]:
    losses = report.losses or {}
    if player_side == "spectator":
        return (
            report.attacker_team or [],
            report.defender_team or [],
            report.attacker_troops or {},
            report.defender_troops or {},
            losses.get("attacker", {}),
            losses.get("defender", {}),
        )
    if player_side == "defender":
        return (
            report.defender_team or [],
            report.attacker_team or [],
            report.defender_troops or {},
            report.attacker_troops or {},
            losses.get("defender", {}),
            losses.get("attacker", {}),
        )
    return (
        report.attacker_team or [],
        report.defender_team or [],
        report.attacker_troops or {},
        report.defender_troops or {},
        losses.get("attacker", {}),
        losses.get("defender", {}),
    )


def resolve_city_defense_perspective(
    report: "BattleReport",
    player_side: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if player_side == "defender":
        return report.defender_city_defenses or [], report.attacker_city_defenses or []
    return report.attacker_city_defenses or [], report.defender_city_defenses or []


def serialize_troops(troops_raw: dict[str, int], troop_definitions: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "key": key,
            "label": troop_definitions.get(key, {}).get("label", "未知兵种"),
            "count": count,
            "avatar": troop_definitions.get(key, {}).get("avatar"),
        }
        for key, count in sorted(troops_raw.items(), key=lambda item: troop_display_sort_key(item[0]))
        if count
    ]


def serialize_city_defense_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _grade(level: int) -> str:
        if level >= 8:
            return "高级"
        if level >= 4:
            return "中级"
        return "初级"

    def _condition_prefix(hp: int, max_hp: int) -> str:
        if max_hp <= 0:
            return ""
        if hp >= max_hp:
            return "崭新的"
        if hp < max_hp / 2:
            return "破烂的"
        return "受损的"

    def _display_name(row: dict[str, Any], name: str, level: int, hp: int, max_hp: int) -> str:
        key = str(row.get("key") or "")
        if key == "arrow_tower":
            base_name = "箭塔"
        elif key == "wall":
            base_name = "城墙"
        else:
            base_name = name
        return f"{_condition_prefix(hp, max_hp)}{_grade(level)}{base_name}"

    return [
        {
            "key": str(row.get("key") or ""),
            "name": str(row.get("name") or row.get("key") or "城防"),
            "level": int(row.get("level") or 0),
            "hp": int(row.get("hp") or 0),
            "max_hp": int(row.get("max_hp") or 0),
            "attack": int(row.get("attack") or 0),
            "defense": int(row.get("defense") or 0),
            "display_name": _display_name(
                row,
                str(row.get("name") or row.get("key") or "城防"),
                int(row.get("level") or 0),
                int(row.get("hp") or 0),
                int(row.get("max_hp") or 0),
            ),
        }
        for row in rows
        if isinstance(row, dict)
    ]


def merge_nonzero_drops(target: dict[str, int], source: dict[str, Any]) -> None:
    for key, amount in source.items():
        if amount:
            target[key] = target.get(key, 0) + int(amount)


def _normalize_reward_rarity(value: Any) -> str:
    rarity = str(value or "default").strip().lower()
    return rarity if rarity in _REWARD_RARITIES else "default"


def load_reward_metadata_maps(
    drop_keys: Iterable[str],
    loss_keys: Iterable[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    all_keys = {str(key).strip() for key in tuple(drop_keys) + tuple(loss_keys) if str(key).strip()}
    if not all_keys:
        return {}, {}, {}

    item_templates = get_item_templates_by_keys(all_keys)
    item_labels = {key: template.name for key, template in item_templates.items()}
    item_rarities = {
        key: _normalize_reward_rarity(getattr(template, "rarity", None)) for key, template in item_templates.items()
    }
    skill_books = SkillBook.objects.filter(key__in=all_keys).select_related("skill")
    skill_book_labels = {book.key: book.name for book in skill_books}
    for book in skill_books:
        item_rarities.setdefault(book.key, _normalize_reward_rarity(getattr(book.skill, "rarity", None)))
    return item_labels, skill_book_labels, item_rarities


def load_reward_label_maps(drop_keys: Iterable[str], loss_keys: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
    item_labels, skill_book_labels, _item_rarities = load_reward_metadata_maps(drop_keys, loss_keys)
    return item_labels, skill_book_labels


def build_drop_items(
    drops: dict[str, int],
    *,
    item_template_names_by_key: dict[str, str],
    skill_book_names_by_key: dict[str, str],
    rarity_by_key: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    rarity_by_key = rarity_by_key or {}
    return [
        {
            "key": key,
            "label": _RESOURCE_LABELS.get(key)
            or item_template_names_by_key.get(key)
            or skill_book_names_by_key.get(key)
            or "未知奖励",
            "amount": amount,
            "rarity": _normalize_reward_rarity(rarity_by_key.get(key)),
        }
        for key, amount in drops.items()
    ]


def build_report_title(report: "BattleReport", *, player_side: str, viewer_manor_id: int) -> str:
    report_message = _load_report_message_for_manor(report, manor_id=viewer_manor_id)
    message_title = str(getattr(report_message, "title", "") or "").strip()
    if message_title:
        return message_title

    is_spectator = player_side == "spectator"
    if is_spectator:
        left_name = getattr(report.manor, "display_name", "") or "进攻方"
        right_name = (report.opponent_name or "").strip() or "防守方"
        return f"{left_name} 对阵 {right_name} 战报"
    battle_type = str(getattr(report, "battle_type", "") or "").strip()
    if battle_type == "arena_ladder":
        if player_side == "defender" and report.manor_id != viewer_manor_id:
            attacker_name = getattr(report.manor, "display_name", "") or (report.opponent_name or "").strip()
            return f"群雄逐鹿 · {attacker_name or '对手'} 战报"
        base_name = (report.opponent_name or "").strip() or "群雄逐鹿"
        return f"群雄逐鹿 · {base_name} 战报"

    if player_side == "defender" and report.manor_id != viewer_manor_id:
        attacker_name = getattr(report.manor, "display_name", "") or ""
        return f"{attacker_name or report.opponent_name} 战报"
    if battle_type == "arena_trial":
        return (report.opponent_name or "").strip() or "演武秘境战报"
    if battle_type == "guild_boss":
        base_name = (report.opponent_name or "").strip() or "帮会周常讨伐"
        return f"{base_name} 讨伐战报"
    return f"{report.opponent_name} 战报"


def build_arena_matchup_context(
    report: "BattleReport",
    *,
    arena_match: Any = None,
    arena_wheel_bout: Any = None,
) -> dict[str, str] | None:
    """Build the attacker/defender manor names shown on arena reports."""
    if arena_match is None and str(getattr(report, "battle_type", "") or "") not in {"arena", "arena_ladder"}:
        return None

    if arena_match is not None:
        attacker_entry = getattr(arena_match, "attacker_entry", None)
        defender_entry = getattr(arena_match, "defender_entry", None)
        attacker_manor = getattr(attacker_entry, "manor", None)
        defender_manor = getattr(defender_entry, "manor", None)
        attacker_name = str(getattr(attacker_manor, "display_name", "") or "").strip()
        defender_name = str(getattr(defender_manor, "display_name", "") or "").strip()
    elif arena_wheel_bout is not None:
        team_a_entry = getattr(arena_wheel_bout, "team_a_entry", None)
        team_b_entry = getattr(arena_wheel_bout, "team_b_entry", None)
        attacker_entry = team_a_entry if arena_wheel_bout.team_a_is_attacker else team_b_entry
        defender_entry = team_b_entry if arena_wheel_bout.team_a_is_attacker else team_a_entry
        attacker_manor = getattr(attacker_entry, "manor", None)
        defender_manor = getattr(defender_entry, "manor", None)
        attacker_name = str(getattr(attacker_manor, "display_name", "") or "").strip()
        defender_name = str(getattr(defender_manor, "display_name", "") or "").strip()
    else:
        attacker_name = str(getattr(getattr(report, "manor", None), "display_name", "") or "").strip()
        defender_name = str(getattr(report, "opponent_name", "") or "").strip()

    if not attacker_name and not defender_name:
        return None
    return {
        "attacker_name": attacker_name or "进攻方",
        "defender_name": defender_name or "防守方",
    }


def build_raid_matchup_context(report: "BattleReport", *, raid_run: Any = None) -> dict[str, str] | None:
    """Build the attacker/defender manor names shown on raid reports."""
    if str(getattr(report, "battle_type", "") or "") != "raid":
        return None

    if raid_run is not None:
        attacker_manor = getattr(raid_run, "attacker", None)
        defender_manor = getattr(raid_run, "defender", None)
        attacker_name = str(getattr(attacker_manor, "display_name", "") or "").strip()
        defender_name = str(getattr(defender_manor, "display_name", "") or "").strip()
    else:
        attacker_name = str(getattr(getattr(report, "manor", None), "display_name", "") or "").strip()
        defender_name = str(getattr(report, "opponent_name", "") or "").strip()

    if not attacker_name and not defender_name:
        return None
    return {
        "attacker_name": attacker_name or "进攻方",
        "defender_name": defender_name or "防守方",
    }


def build_matchup_display(
    matchup: Mapping[str, str] | None,
    *,
    player_side: str,
) -> dict[str, str] | None:
    """将对阵双方名称按观看者视角排布：非旁观者当事方始终位于左侧。"""
    if not matchup:
        return None
    attacker_name = str(matchup.get("attacker_name") or "").strip() or "进攻方"
    defender_name = str(matchup.get("defender_name") or "").strip() or "防守方"
    if player_side == "spectator":
        return {
            "left_label": "进攻方",
            "left_name": attacker_name,
            "right_label": "防守方",
            "right_name": defender_name,
        }
    if player_side == "defender":
        return {
            "left_label": "我方（防守方）",
            "left_name": defender_name,
            "right_label": "敌方（进攻方）",
            "right_name": attacker_name,
        }
    return {
        "left_label": "我方（进攻方）",
        "left_name": attacker_name,
        "right_label": "敌方（防守方）",
        "right_name": defender_name,
    }


def build_side_labels(*, player_side: str, winner: str | None) -> dict[str, Any]:
    is_spectator = player_side == "spectator"
    left_side = "defender" if player_side == "defender" else "attacker"
    right_side = "attacker" if left_side == "defender" else "defender"
    context: dict[str, Any] = {
        "player_side": player_side,
        "is_spectator": is_spectator,
        "player_won": (winner == player_side) if not is_spectator else False,
        "my_side": "attacker" if is_spectator else player_side,
        "left_side": left_side,
        "right_side": right_side,
        "is_attacker": player_side == "attacker",
        "is_defender": player_side == "defender",
    }
    context["enemy_side"] = "defender" if context["my_side"] == "attacker" else "attacker"
    if is_spectator:
        context.update(
            {
                "left_team_title": "进攻方",
                "right_team_title": "防守方",
                "equipment_left_title": "进攻方",
                "equipment_right_title": "防守方",
                "round_left_title": "进攻方",
                "round_right_title": "防守方",
                "left_loss_title": "进攻方损失",
                "right_loss_title": "防守方损失",
                "spectator_result": (
                    "本场结果：进攻方胜利"
                    if winner == "attacker"
                    else "本场结果：防守方胜利" if winner == "defender" else "本场结果：不分胜负"
                ),
            }
        )
        return context

    context.update(
        {
            "left_team_title": "我方",
            "right_team_title": "敌方",
            "equipment_left_title": "我方",
            "equipment_right_title": "敌方",
            "round_left_title": "我方（防守方）" if player_side == "defender" else "我方（进攻方）",
            "round_right_title": "敌方（进攻方）" if player_side == "defender" else "敌方（防守方）",
            "left_loss_title": "我方损失",
            "right_loss_title": "敌方损失",
        }
    )
    return context


def build_reward_context(
    *,
    drops: dict[str, int],
    loss_map: dict[str, int],
    capture_loss_label: str = "",
) -> dict[str, Any]:
    item_template_names, skill_book_names, item_rarities = load_reward_metadata_maps(drops.keys(), loss_map.keys())
    drop_items = build_drop_items(
        drops,
        item_template_names_by_key=item_template_names,
        skill_book_names_by_key=skill_book_names,
        rarity_by_key=item_rarities,
    )
    loss_items = build_drop_items(
        loss_map,
        item_template_names_by_key=item_template_names,
        skill_book_names_by_key=skill_book_names,
        rarity_by_key=item_rarities,
    )
    if capture_loss_label:
        loss_items.append({"key": "captured_guest", "label": capture_loss_label})
    return {
        "drop_items": drop_items,
        "has_drops": bool(drop_items),
        "loss_items": loss_items,
    }


def infer_side_from_guest_ownership(report: "BattleReport", manor_id: int) -> str | None:
    attacker_ids = extract_valid_guest_ids(report.attacker_team or [])
    defender_ids = extract_valid_guest_ids(report.defender_team or [])
    candidate_ids = attacker_ids | defender_ids
    if not candidate_ids:
        return None

    owned_ids = set(Guest.objects.filter(manor_id=manor_id, id__in=candidate_ids).values_list("id", flat=True))
    if not owned_ids:
        return None

    attacker_owned_count = len(attacker_ids & owned_ids)
    defender_owned_count = len(defender_ids & owned_ids)
    if attacker_owned_count > defender_owned_count:
        return "attacker"
    if defender_owned_count > attacker_owned_count:
        return "defender"
    return None


def resolve_report_raid_run(report: "BattleReport"):
    return _load_raid_run_for_report(report)


def resolve_display_drops(
    report: "BattleReport",
    *,
    player_won: bool,
    player_side: str,
    raid_run=None,
) -> dict[str, int]:
    battle_type = str(getattr(report, "battle_type", "") or "").strip()
    if raid_run is None and battle_type in {"", "raid"}:
        raid_run = resolve_report_raid_run(report)
    if not raid_run:
        return report.drops or {}

    drops: dict[str, int] = {}
    if not player_won:
        return drops

    if player_side == "attacker":
        merge_nonzero_drops(drops, _extract_raid_resource_drops(raid_run))
        merge_nonzero_drops(drops, _extract_raid_item_drops(raid_run))

    battle_rewards = raid_run.battle_rewards or {}
    exp_fruit = battle_rewards.get("exp_fruit", 0)
    if exp_fruit:
        drops["experience_fruit"] = drops.get("experience_fruit", 0) + int(exp_fruit)

    equipment = battle_rewards.get("equipment", {}) or {}
    merge_nonzero_drops(drops, equipment)
    return drops


def resolve_display_losses(*, player_won: bool, player_side: str, raid_run) -> dict[str, int]:
    if player_won or player_side == "spectator" or not raid_run:
        return {}

    losses: dict[str, int] = {}
    if player_side == "defender":
        merge_nonzero_drops(losses, _extract_raid_resource_drops(raid_run))
        merge_nonzero_drops(losses, _extract_raid_item_drops(raid_run))
    return losses


def resolve_capture_loss_label(*, player_side: str, raid_run) -> str:
    if not raid_run:
        return ""
    battle_rewards = raid_run.battle_rewards or {}
    capture_payload = battle_rewards.get("capture")
    if not isinstance(capture_payload, dict):
        return ""
    capture_from = str(capture_payload.get("from") or "").strip()
    if capture_from != player_side:
        return ""
    guest_name = str(capture_payload.get("guest_name") or "").strip()
    if not guest_name:
        return ""
    return f"门客被俘（{guest_name}）"


def determine_player_side(report: "BattleReport", *, manor_id: int) -> str:
    return str(resolve_report_runtime_context(report, manor_id=manor_id)["player_side"])
