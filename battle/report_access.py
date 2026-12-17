from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from django.apps import apps

from guests.models import Guest

if TYPE_CHECKING:
    from .models import BattleReport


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
    base_qs = ArenaLadderMatch.objects.select_related("attacker_manor__user", "defender_manor__user")
    for col in ("bout_1_report_id", "bout_2_report_id", "bout_3_report_id"):
        matched = base_qs.filter(**{col: report_id}).first()
        if matched is not None:
            return matched
    return None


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


def _load_report_message_for_manor(
    report: "BattleReport",
    *,
    manor_id: int,
    preloaded: Mapping[str, Any] | None = None,
):
    report_id = getattr(report, "pk", None)
    if not report_id:
        return None

    if preloaded and "report_messages" in preloaded:
        messages = preloaded["report_messages"]
    else:
        Message = apps.get_model("gameplay", "Message")
        messages = list(
            Message.objects.filter(battle_report_id=report_id, manor_id=manor_id)
            .only("id", "title", "attachments")
            .order_by("-created_at", "-id")[:5]
        )
    auxiliary_titles = {"门客被俘通知", "唯一门客失去通知", "监牢俘虏被夺通知", "监牢俘虏夺取通知"}
    first_message = None
    for message in messages:
        if first_message is None:
            first_message = message
        if str(getattr(message, "title", "") or "").strip() not in auxiliary_titles:
            return message
    return first_message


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


def _resolve_guild_raid_player_side(
    guild_raid_run: Any,
    *,
    report: "BattleReport",
    manor_id: int,
    preloaded: Mapping[str, Any] | None = None,
) -> str | None:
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

    report_message = _load_report_message_for_manor(report, manor_id=manor_id, preloaded=preloaded)
    if report_message is None:
        return None

    title = str(getattr(report_message, "title", "") or "").strip()
    if "防守" in title:
        return "defender"
    if "进攻" in title:
        return "attacker"
    return None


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


def _resolve_guild_raid_context(
    guild_raid_run: Any,
    *,
    report: "BattleReport",
    manor_id: int,
    preloaded: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    guild_raid_player_side = _resolve_guild_raid_player_side(
        guild_raid_run,
        report=report,
        manor_id=manor_id,
        preloaded=preloaded,
    )
    if guild_raid_player_side is None:
        guild_raid_player_side = infer_side_from_guest_ownership(report, manor_id)
    if guild_raid_player_side is None:
        if report.manor_id == manor_id:
            guild_raid_player_side = "attacker"
        elif (preloaded and preloaded.get("report_messages")) or report.messages.filter(manor_id=manor_id).exists():
            guild_raid_player_side = "defender"
        else:
            guild_raid_player_side = "attacker"
    return {"player_side": guild_raid_player_side, "raid_run": guild_raid_run}


def _resolve_arena_runtime_context(
    report: "BattleReport",
    *,
    manor_id: int,
    preloaded: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    cache_map = preloaded or {}
    arena_match = cache_map["arena_match"] if "arena_match" in cache_map else _load_arena_match_for_report(report)
    if arena_match:
        if arena_match.defender_entry_id and getattr(arena_match.defender_entry, "manor_id", None) == manor_id:
            return {"player_side": "defender", "raid_run": None, "arena_match": arena_match}
        if getattr(arena_match.attacker_entry, "manor_id", None) == manor_id:
            return {"player_side": "attacker", "raid_run": None, "arena_match": arena_match}
        return {"player_side": "spectator", "raid_run": None, "arena_match": arena_match}

    arena_wheel_bout = (
        cache_map["arena_wheel_bout"] if "arena_wheel_bout" in cache_map else _load_arena_wheel_bout_for_report(report)
    )
    if arena_wheel_bout:
        return _build_arena_wheel_context(arena_wheel_bout, manor_id=manor_id)

    # Preserve the recipient's team perspective after expired wheel events are cleaned up.
    if getattr(report, "battle_type", "") == "arena":
        report_message = _load_report_message_for_manor(report, manor_id=manor_id, preloaded=cache_map)
        attachments = getattr(report_message, "attachments", None)
        wheel_snapshot = attachments.get("arena_wheel") if isinstance(attachments, dict) else None
        if isinstance(wheel_snapshot, dict) and wheel_snapshot.get("player_side") in {"attacker", "defender"}:
            return {
                "player_side": wheel_snapshot["player_side"],
                "raid_run": None,
                "arena_wheel_teams": wheel_snapshot.get("teams", []),
            }

    ring_match = (
        cache_map["arena_ring_match"] if "arena_ring_match" in cache_map else _load_arena_ring_match_for_report(report)
    )
    if ring_match:
        side = (
            "defender"
            if ring_match.defender_id == manor_id
            else ("attacker" if ring_match.attacker_id == manor_id else "spectator")
        )
        return {"player_side": side, "raid_run": None}

    arena_coop_event = (
        cache_map["arena_coop_event"] if "arena_coop_event" in cache_map else _load_arena_coop_event_for_report(report)
    )
    if arena_coop_event:
        side = "attacker" if arena_coop_event.entries.filter(manor_id=manor_id).exists() else "spectator"
        return {"player_side": side, "raid_run": None}

    return None


def resolve_report_runtime_context(
    report: "BattleReport",
    *,
    manor_id: int,
    preloaded: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cache_map = preloaded or {}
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

    if battle_type == "wild_resource":
        if report.manor_id == manor_id:
            return {"player_side": "attacker", "raid_run": None}
        if cache_map.get("report_messages") or report.messages.filter(manor_id=manor_id).exists():
            return {"player_side": "defender", "raid_run": None}
        inferred = infer_side_from_guest_ownership(report, manor_id)
        return {"player_side": inferred or "attacker", "raid_run": None}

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
        arena_coop_event = (
            cache_map["arena_coop_event"]
            if "arena_coop_event" in cache_map
            else _load_arena_coop_event_for_report(report)
        )
        if arena_coop_event:
            side = "attacker" if arena_coop_event.entries.filter(manor_id=manor_id).exists() else "spectator"
            return {"player_side": side, "raid_run": None}

    if battle_type == "arena_ladder":
        ladder_match = (
            cache_map["arena_ladder_match"]
            if "arena_ladder_match" in cache_map
            else _load_arena_ladder_match_for_report(report)
        )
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
        arena_ctx = _resolve_arena_runtime_context(report, manor_id=manor_id, preloaded=cache_map)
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
            return _resolve_guild_raid_context(guild_raid_run, report=report, manor_id=manor_id, preloaded=cache_map)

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
    # 任务/常规遭遇战报过期清理 MissionRun 后不会归属到竞技/掠夺/帮会表，直接短路避免 10 表探测。
    if battle_type in {"task", "task1", "skirmish"}:
        if report.manor_id == manor_id:
            # 出征记录清理后，防守任务仍可通过守方门客识别玩家视角。
            if battle_type in {"task", "task1"} and extract_valid_guest_ids(report.defender_team or []):
                if infer_side_from_guest_ownership(report, manor_id) == "defender":
                    return {"player_side": "defender", "raid_run": None}
            return {"player_side": "attacker", "raid_run": None}
        if cache_map.get("report_messages") or report.messages.filter(manor_id=manor_id).exists():
            return {"player_side": "defender", "raid_run": None}
        return {"player_side": "attacker", "raid_run": None}

    # 兼容历史/自定义 battle_type 战报的兜底查找链（跳过上方已查过且未命中的表）。
    raid_run = _load_raid_run_for_report(report)
    if raid_run:
        side = "defender" if raid_run.defender_id == manor_id else "attacker"
        return {"player_side": side, "raid_run": raid_run}

    if "arena_coop" not in checked_tables:
        arena_ctx = _resolve_arena_runtime_context(report, manor_id=manor_id, preloaded=cache_map)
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
