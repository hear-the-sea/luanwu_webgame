from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isfinite
from typing import TYPE_CHECKING, Any

from core.game_data.technology import troop_display_sort_key
from core.game_data.troop_device_bonus_display import format_aggregated_troop_device_bonus
from guests.models import GuestTemplate

from .report_access import _load_report_message_for_manor
from .report_compaction import hydrate_event_for_display
from .report_events import (
    group_action_recovery_events,
    group_inline_support_events,
    prepare_passive_display_events,
    report_event_side,
)

if TYPE_CHECKING:
    from .models import BattleReport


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


def load_avatar_map(template_keys: set[str]) -> dict[str, str]:
    avatar_map: dict[str, str] = {}
    if not template_keys:
        return avatar_map

    for template in GuestTemplate.objects.filter(key__in=template_keys).only("key", "avatar"):
        if template.avatar:
            avatar_map[template.key] = template.avatar.url
    return avatar_map


def _resolve_member_avatar_url(member: Mapping[str, Any], avatar_map: Mapping[str, str]) -> str:
    stored_avatar_url = member.get("avatar_url")
    if isinstance(stored_avatar_url, str) and stored_avatar_url.strip():
        return stored_avatar_url.strip()
    return avatar_map.get(str(member.get("template_key") or ""), "")


def with_avatar_urls(team: Iterable[Mapping[str, Any]], avatar_map: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return copied team member dicts with resolved avatar_url without mutating ORM JSON."""
    return [{**member, "avatar_url": _resolve_member_avatar_url(member, avatar_map)} for member in team]


def attach_avatar_urls(team: list[dict[str, Any]], avatar_map: dict[str, str]) -> None:
    for member in team:
        member["avatar_url"] = _resolve_member_avatar_url(member, avatar_map)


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


_CITY_DEFENSE_LABELS: dict[str, str] = {
    "arrow_tower": "箭塔",
    "wall": "城墙",
}


def _is_internal_ascii_key(text: str) -> bool:
    return bool(text) and text.isascii() and text == text.lower() and any(ch.isalpha() or ch == "_" for ch in text)


def _resolve_city_defense_name(row: Mapping[str, Any]) -> str:
    key = str(row.get("key") or "").strip()
    if key in _CITY_DEFENSE_LABELS:
        return _CITY_DEFENSE_LABELS[key]
    name = str(row.get("name") or "").strip()
    if name in _CITY_DEFENSE_LABELS:
        return _CITY_DEFENSE_LABELS[name]
    if name and not _is_internal_ascii_key(name):
        return name
    return "城防"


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

        raw_label = str(raw_entry.get("label") or raw_entry.get("name") or "").strip()
        raw_key = str(raw_entry.get("key") or "").strip()
        label = ""
        if raw_label:
            if raw_label in _CITY_DEFENSE_LABELS:
                label = _CITY_DEFENSE_LABELS[raw_label]
            elif not _is_internal_ascii_key(raw_label):
                label = raw_label
        lookup_key = raw_key or (raw_label if _is_internal_ascii_key(raw_label) else "")
        if not label and lookup_key:
            label = _CITY_DEFENSE_LABELS.get(lookup_key, "")
            if not label:
                from .troops import load_troop_templates_from_yaml

                label = str(load_troop_templates_from_yaml().get(lookup_key, {}).get("label") or "").strip()
        if not label:
            if raw_label or raw_key:
                label = "未知单位"
            else:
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
            return "完好的"
        if hp < max_hp / 2:
            return "残破的"
        return "受损的"

    def _display_name(name: str, level: int, hp: int, max_hp: int) -> str:
        return f"{_condition_prefix(hp, max_hp)}{_grade(level)}{name}"

    return [
        {
            "key": str(row.get("key") or ""),
            "name": _resolve_city_defense_name(row),
            "level": int(row.get("level") or 0),
            "hp": int(row.get("hp") or 0),
            "max_hp": int(row.get("max_hp") or 0),
            "attack": int(row.get("attack") or 0),
            "defense": int(row.get("defense") or 0),
            "display_name": _display_name(
                _resolve_city_defense_name(row),
                int(row.get("level") or 0),
                int(row.get("hp") or 0),
                int(row.get("max_hp") or 0),
            ),
        }
        for row in rows
        if isinstance(row, dict)
    ]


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
            guest["avatar_url"] = _resolve_member_avatar_url(raw_guest, avatar_map)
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
                    (
                        hydrate_event_for_display(event)
                        for event in (raw_round.get("events") or [])
                        if isinstance(event, dict) and not _is_dust_ruse_event(event)
                    ),
                    copy_events=False,
                ),
                copy_events=False,
            )
        )
        attacker_events: list[dict[str, Any]] = []
        defender_events: list[dict[str, Any]] = []
        unassigned_events: list[dict[str, Any]] = []
        for event in events:
            side = report_event_side(event)
            if side == "attacker":
                attacker_events.append(event)
            elif side == "defender":
                defender_events.append(event)
            else:
                unassigned_events.append(event)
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
                "unassigned_events": unassigned_events,
            }
        )
    return display_rounds


def resolve_perspective(
    report: "BattleReport",
    player_side: str,
    *,
    attacker_team: list[dict[str, Any]] | None = None,
    defender_team: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], dict[str, int], dict[str, Any], dict[str, Any]]:
    resolved_attacker_team = report.attacker_team or [] if attacker_team is None else attacker_team
    resolved_defender_team = report.defender_team or [] if defender_team is None else defender_team
    losses = report.losses or {}
    if player_side == "defender":
        return (
            resolved_defender_team,
            resolved_attacker_team,
            report.defender_troops or {},
            report.attacker_troops or {},
            losses.get("defender", {}),
            losses.get("attacker", {}),
        )
    return (
        resolved_attacker_team,
        resolved_defender_team,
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
            attacker_name = (getattr(report.manor, "display_name", "") or "").strip()
            return f"群雄逐鹿 · {attacker_name or '神秘对手'} 战报"
        base_name = (report.opponent_name or "").strip()
        if not base_name:
            return "群雄逐鹿战报"
        return f"群雄逐鹿 · {base_name} 战报"

    if player_side == "defender" and report.manor_id != viewer_manor_id:
        attacker_name = (getattr(report.manor, "display_name", "") or "").strip()
        return f"{attacker_name or '神秘对手'} 战报"
    if battle_type == "arena_trial":
        base_name = (report.opponent_name or "").strip()
        if not base_name:
            return "演武秘境战报"
        return base_name if base_name.endswith("战报") else f"{base_name} 战报"
    if battle_type == "guild_boss":
        base_name = (report.opponent_name or "").strip()
        if not base_name:
            return "帮会周常讨伐战报"
        return f"{base_name} 讨伐战报"
    base_name = (report.opponent_name or "").strip() or "未知对手"
    return f"{base_name} 战报"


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
                    else "本场结果：防守方胜利" if winner == "defender" else "本场结果：平局"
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
