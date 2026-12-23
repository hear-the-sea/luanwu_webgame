"""Validators for arena trial and guild weekly boss YAML configs."""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from .base import ValidationResult, _check_positive_int, _check_required_fields, _check_type, _check_unique_keys


def _check_item_quantity_map(
    mapping: Any,
    *,
    item_keys: set[str] | None,
    result: ValidationResult,
    file: str,
    path: str,
) -> None:
    if not isinstance(mapping, dict):
        result.add(file, path, "expected a mapping")
        return
    for item_key, qty in mapping.items():
        if not isinstance(item_key, str) or not item_key.strip():
            result.add(file, path, f"invalid item key: {item_key!r}")
            continue
        if item_keys is not None and item_key not in item_keys:
            result.add(file, f"{path}.{item_key}", f"unknown item_key '{item_key}'")
        _check_positive_int(qty, result=result, file=file, path=path, field_name=item_key, allow_zero=False)


def _check_troop_quantity_map(
    mapping: Any,
    *,
    troop_keys: set[str] | None,
    result: ValidationResult,
    file: str,
    path: str,
) -> None:
    if not isinstance(mapping, dict):
        result.add(file, path, "expected a mapping")
        return
    for troop_key, count in mapping.items():
        if not isinstance(troop_key, str) or not troop_key.strip():
            result.add(file, path, f"invalid troop key: {troop_key!r}")
            continue
        if troop_keys is not None and troop_key not in troop_keys:
            result.add(file, f"{path}.{troop_key}", f"unknown troop_key '{troop_key}'")
        _check_positive_int(count, result=result, file=file, path=path, field_name=troop_key, allow_zero=False)


def _check_rank_tier(
    entry: Any,
    *,
    result: ValidationResult,
    file: str,
    path: str,
) -> bool:
    if not isinstance(entry, dict):
        result.add(file, path, "expected a mapping")
        return False
    if not _check_required_fields(entry, ["min_rank", "max_rank"], result=result, file=file, path=path):
        return False
    min_ok = _check_positive_int(entry["min_rank"], result=result, file=file, path=path, field_name="min_rank")
    max_ok = _check_positive_int(entry["max_rank"], result=result, file=file, path=path, field_name="max_rank")
    if min_ok and max_ok and entry["min_rank"] > entry["max_rank"]:
        result.add(file, path, f"min_rank ({entry['min_rank']}) must be <= max_rank ({entry['max_rank']})")
        return False
    return min_ok and max_ok


# ---------------------------------------------------------------------------
# Schema: arena_trial.yaml
# ---------------------------------------------------------------------------


def validate_arena_trial(
    data: Any,
    *,
    item_keys: set[str] | None = None,
    troop_keys: set[str] | None = None,
    file: str = "arena_trial.yaml",
) -> ValidationResult:
    result = ValidationResult()
    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    _check_required_fields(data, ["cycle", "ranking_rewards", "floors"], result=result, file=file, path="<root>")

    cycle = data.get("cycle")
    if cycle is not None:
        if not isinstance(cycle, dict):
            result.add(file, "cycle", "expected a mapping")
        else:
            _check_required_fields(
                cycle,
                ["anchor_date", "duration_days", "max_guests_per_team", "themes"],
                result=result,
                file=file,
                path="cycle",
            )
            anchor_date = cycle.get("anchor_date")
            if anchor_date is not None:
                if not isinstance(anchor_date, str) or not anchor_date.strip():
                    result.add(file, "cycle", "field 'anchor_date' must be a non-empty ISO date string")
                else:
                    try:
                        date.fromisoformat(anchor_date)
                    except ValueError:
                        result.add(file, "cycle", f"invalid ISO date in 'anchor_date': {anchor_date!r}")
            for int_field in (
                "duration_days",
                "max_guests_per_team",
                "ranking_min_floor",
                "ranking_rounds_min_floor",
                "sweep_max_floor",
                "sweep_offset_floors",
                "sweep_ap_cost_per_floor",
            ):
                if int_field in cycle and cycle[int_field] is not None:
                    _check_positive_int(
                        cycle[int_field],
                        result=result,
                        file=file,
                        path="cycle",
                        field_name=int_field,
                        allow_zero=int_field in {"sweep_max_floor", "sweep_offset_floors"},
                    )
            raw_sweep_max = cycle.get("sweep_max_floor")
            raw_rounds_min = cycle.get("ranking_rounds_min_floor")
            resolved_sweep_max = (
                raw_sweep_max if isinstance(raw_sweep_max, int) and not isinstance(raw_sweep_max, bool) else None
            )
            resolved_rounds_min = (
                raw_rounds_min if isinstance(raw_rounds_min, int) and not isinstance(raw_rounds_min, bool) else 26
            )
            if resolved_sweep_max is not None and resolved_sweep_max >= resolved_rounds_min:
                result.add(
                    file,
                    "cycle.sweep_max_floor",
                    f"sweep_max_floor ({resolved_sweep_max}) must be < ranking_rounds_min_floor ({resolved_rounds_min})",
                )
            themes = cycle.get("themes")
            if themes is not None:
                if not isinstance(themes, list) or not themes:
                    result.add(file, "cycle.themes", "expected a non-empty list")
                else:
                    _check_unique_keys(themes, "key", result=result, file=file, context="cycle.themes")
                    for idx, theme in enumerate(themes):
                        tpath = f"cycle.themes[{idx}]"
                        if not isinstance(theme, dict):
                            result.add(file, tpath, "expected a mapping")
                            continue
                        _check_required_fields(theme, ["key", "name"], result=result, file=file, path=tpath)

    ranking_rewards = data.get("ranking_rewards")
    if ranking_rewards is not None:
        if not isinstance(ranking_rewards, list):
            result.add(file, "ranking_rewards", "expected a list")
        else:
            for idx, tier in enumerate(ranking_rewards):
                rpath = f"ranking_rewards[{idx}]"
                if not _check_rank_tier(tier, result=result, file=file, path=rpath):
                    continue
                for int_field in ("arena_coins", "silver"):
                    if int_field in tier and tier[int_field] is not None:
                        _check_positive_int(
                            tier[int_field],
                            result=result,
                            file=file,
                            path=rpath,
                            field_name=int_field,
                            allow_zero=True,
                        )
                if "bound_items" in tier and tier["bound_items"] is not None:
                    _check_item_quantity_map(
                        tier["bound_items"],
                        item_keys=item_keys,
                        result=result,
                        file=file,
                        path=f"{rpath}.bound_items",
                    )

    floors = data.get("floors")
    if floors is not None:
        if not isinstance(floors, list) or not floors:
            result.add(file, "floors", "expected a non-empty list")
        else:
            _check_unique_keys(floors, "floor", result=result, file=file, context="floors")
            for idx, floor_cfg in enumerate(floors):
                fpath = f"floors[{idx}]"
                if not isinstance(floor_cfg, dict):
                    result.add(file, fpath, "expected a mapping")
                    continue
                _check_required_fields(
                    floor_cfg,
                    ["floor", "title", "required_teams", "waves"],
                    result=result,
                    file=file,
                    path=fpath,
                )
                if "floor" in floor_cfg and floor_cfg["floor"] is not None:
                    _check_positive_int(floor_cfg["floor"], result=result, file=file, path=fpath, field_name="floor")
                req_teams = floor_cfg.get("required_teams")
                req_teams_ok = req_teams is not None and _check_positive_int(
                    req_teams, result=result, file=file, path=fpath, field_name="required_teams"
                )
                waves = floor_cfg.get("waves")
                if waves is not None:
                    if not isinstance(waves, list) or not waves:
                        result.add(file, f"{fpath}.waves", "expected a non-empty list")
                    else:
                        if req_teams_ok and len(waves) != req_teams:
                            result.add(
                                file,
                                f"{fpath}.waves",
                                f"wave count ({len(waves)}) must match required_teams ({req_teams})",
                            )
                        for widx, wave in enumerate(waves):
                            wpath = f"{fpath}.waves[{widx}]"
                            if not isinstance(wave, dict):
                                result.add(file, wpath, "expected a mapping")
                                continue
                            _check_required_fields(
                                wave, ["name", "enemy_level", "guests"], result=result, file=file, path=wpath
                            )
                            if "enemy_level" in wave and wave["enemy_level"] is not None:
                                _check_positive_int(
                                    wave["enemy_level"],
                                    result=result,
                                    file=file,
                                    path=wpath,
                                    field_name="enemy_level",
                                )
                            guests = wave.get("guests")
                            if guests is not None:
                                if not isinstance(guests, list) or not guests:
                                    result.add(file, f"{wpath}.guests", "expected a non-empty list")
                                else:
                                    for gidx, guest in enumerate(guests):
                                        gpath = f"{wpath}.guests[{gidx}]"
                                        if not isinstance(guest, dict):
                                            result.add(file, gpath, "expected a mapping")
                                            continue
                                        _check_required_fields(guest, ["key"], result=result, file=file, path=gpath)
                                        if "target_hp" in guest and guest["target_hp"] is not None:
                                            _check_positive_int(
                                                guest["target_hp"],
                                                result=result,
                                                file=file,
                                                path=gpath,
                                                field_name="target_hp",
                                            )
                            if "defender_troops" in wave and wave["defender_troops"] is not None:
                                _check_troop_quantity_map(
                                    wave["defender_troops"],
                                    troop_keys=troop_keys,
                                    result=result,
                                    file=file,
                                    path=f"{wpath}.defender_troops",
                                )
                first_clear = floor_cfg.get("first_clear_rewards")
                if first_clear is not None:
                    if not isinstance(first_clear, dict):
                        result.add(file, f"{fpath}.first_clear_rewards", "expected a mapping")
                    elif "bound_items" in first_clear and first_clear["bound_items"] is not None:
                        _check_item_quantity_map(
                            first_clear["bound_items"],
                            item_keys=item_keys,
                            result=result,
                            file=file,
                            path=f"{fpath}.first_clear_rewards.bound_items",
                        )

    return result


# ---------------------------------------------------------------------------
# Schema: guild_weekly_boss.yaml
# ---------------------------------------------------------------------------


def validate_guild_weekly_boss(
    data: Any,
    *,
    item_keys: set[str] | None = None,
    troop_keys: set[str] | None = None,
    file: str = "guild_weekly_boss.yaml",
) -> ValidationResult:
    result = ValidationResult()
    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    _check_required_fields(
        data,
        [
            "daily_attempts_per_member",
            "max_guests_per_attack",
            "attack_rewards",
            "stage_clear_rewards",
            "weekly_race_rewards",
            "member_dividend_pools",
            "bosses",
        ],
        result=result,
        file=file,
        path="<root>",
    )

    for int_field in ("daily_attempts_per_member", "max_guests_per_attack"):
        if int_field in data and data[int_field] is not None:
            _check_positive_int(data[int_field], result=result, file=file, path="<root>", field_name=int_field)

    for dict_section in ("attack_rewards", "stage_clear_rewards", "member_dividend_pools"):
        if dict_section in data and data[dict_section] is not None:
            _check_type(data[dict_section], dict, result=result, file=file, path="<root>", field_name=dict_section)

    race_rewards = data.get("weekly_race_rewards")
    if race_rewards is not None:
        if not isinstance(race_rewards, list):
            result.add(file, "weekly_race_rewards", "expected a list")
        else:
            for idx, tier in enumerate(race_rewards):
                rpath = f"weekly_race_rewards[{idx}]"
                if not _check_rank_tier(tier, result=result, file=file, path=rpath):
                    continue
                warehouse_items = tier.get("warehouse_items")
                if warehouse_items is not None:
                    if not isinstance(warehouse_items, dict):
                        result.add(file, f"{rpath}.warehouse_items", "expected a mapping")
                    else:
                        for item_key, cfg in warehouse_items.items():
                            ipath = f"{rpath}.warehouse_items.{item_key}"
                            if item_keys is not None and item_key not in item_keys:
                                result.add(file, ipath, f"unknown item_key '{item_key}'")
                            if not isinstance(cfg, dict):
                                result.add(file, ipath, "expected a mapping")
                                continue
                            _check_required_fields(
                                cfg, ["quantity", "contribution_cost"], result=result, file=file, path=ipath
                            )
                            if "quantity" in cfg and cfg["quantity"] is not None:
                                _check_positive_int(
                                    cfg["quantity"], result=result, file=file, path=ipath, field_name="quantity"
                                )
                            if "contribution_cost" in cfg and cfg["contribution_cost"] is not None:
                                _check_positive_int(
                                    cfg["contribution_cost"],
                                    result=result,
                                    file=file,
                                    path=ipath,
                                    field_name="contribution_cost",
                                    allow_zero=True,
                                )

    dividends = data.get("member_dividend_pools")
    if isinstance(dividends, dict):
        min_ratio = dividends.get("min_effective_damage_ratio")
        if min_ratio is not None:
            if (
                isinstance(min_ratio, bool)
                or not isinstance(min_ratio, (int, float))
                or not math.isfinite(float(min_ratio))
                or not (0.0 <= float(min_ratio) <= 1.0)
            ):
                result.add(
                    file,
                    "member_dividend_pools.min_effective_damage_ratio",
                    f"expected a finite ratio in [0, 1], got {min_ratio!r}",
                )
        consolation_items = dividends.get("participation_consolation_bound_items")
        if consolation_items is not None:
            _check_item_quantity_map(
                consolation_items,
                item_keys=item_keys,
                result=result,
                file=file,
                path="member_dividend_pools.participation_consolation_bound_items",
            )
        top_bonus = dividends.get("top_member_bonus_items")
        if top_bonus is not None:
            if not isinstance(top_bonus, dict):
                result.add(file, "member_dividend_pools.top_member_bonus_items", "expected a mapping")
            else:
                for rank_key, item_map in top_bonus.items():
                    _check_item_quantity_map(
                        item_map,
                        item_keys=item_keys,
                        result=result,
                        file=file,
                        path=f"member_dividend_pools.top_member_bonus_items.{rank_key}",
                    )

    bosses = data.get("bosses")
    if bosses is not None:
        if not isinstance(bosses, list) or not bosses:
            result.add(file, "bosses", "expected a non-empty list")
        else:
            _check_unique_keys(bosses, "key", result=result, file=file, context="bosses")
            for idx, boss in enumerate(bosses):
                bpath = f"bosses[{idx}]"
                if not isinstance(boss, dict):
                    result.add(file, bpath, "expected a mapping")
                    continue
                _check_required_fields(boss, ["key", "name", "stages"], result=result, file=file, path=bpath)
                stages = boss.get("stages")
                if stages is None:
                    continue
                if not isinstance(stages, list) or len(stages) != 3:
                    result.add(file, f"{bpath}.stages", "expected a list with exactly 3 stages")
                    continue
                stage_numbers: set[int] = set()
                for sidx, stage in enumerate(stages):
                    spath = f"{bpath}.stages[{sidx}]"
                    if not isinstance(stage, dict):
                        result.add(file, spath, "expected a mapping")
                        continue
                    _check_required_fields(
                        stage,
                        ["stage", "name", "stage_max_hp", "enemy_level", "guests"],
                        result=result,
                        file=file,
                        path=spath,
                    )
                    if "stage" in stage and stage["stage"] is not None:
                        if _check_positive_int(
                            stage["stage"], result=result, file=file, path=spath, field_name="stage"
                        ):
                            stage_numbers.add(int(stage["stage"]))
                    for int_field in ("stage_max_hp", "enemy_level"):
                        if int_field in stage and stage[int_field] is not None:
                            _check_positive_int(
                                stage[int_field], result=result, file=file, path=spath, field_name=int_field
                            )
                    guests = stage.get("guests")
                    if guests is not None:
                        if not isinstance(guests, list) or not guests:
                            result.add(file, f"{spath}.guests", "expected a non-empty list")
                        else:
                            for gidx, guest in enumerate(guests):
                                gpath = f"{spath}.guests[{gidx}]"
                                if not isinstance(guest, dict):
                                    result.add(file, gpath, "expected a mapping")
                                    continue
                                _check_required_fields(guest, ["key"], result=result, file=file, path=gpath)
                                if "target_hp" in guest and guest["target_hp"] is not None:
                                    _check_positive_int(
                                        guest["target_hp"],
                                        result=result,
                                        file=file,
                                        path=gpath,
                                        field_name="target_hp",
                                    )
                    if "troops" in stage and stage["troops"] is not None:
                        _check_troop_quantity_map(
                            stage["troops"],
                            troop_keys=troop_keys,
                            result=result,
                            file=file,
                            path=f"{spath}.troops",
                        )
                if stage_numbers != {1, 2, 3}:
                    result.add(
                        file, f"{bpath}.stages", f"stage numbers must be {{1, 2, 3}}, got {sorted(stage_numbers)}"
                    )

    return result


# ---------------------------------------------------------------------------
# Schema: arena_ladder.yaml
# ---------------------------------------------------------------------------


def validate_arena_ladder(
    data: Any,
    *,
    item_keys: set[str] | None = None,
    file: str = "arena_ladder.yaml",
) -> ValidationResult:
    result = ValidationResult()
    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    _check_required_fields(
        data,
        ["season", "entry", "combat", "scoring", "tiers", "daily_rewards", "season_rewards", "virtual_players"],
        result=result,
        file=file,
        path="<root>",
    )

    tiers = data.get("tiers")
    tier_keys: set[str] = set()
    if isinstance(tiers, list) and tiers:
        _check_unique_keys(tiers, "key", result=result, file=file, context="tiers")
        for idx, tier in enumerate(tiers):
            tpath = f"tiers[{idx}]"
            if not isinstance(tier, dict):
                result.add(file, tpath, "expected a mapping")
                continue
            _check_required_fields(
                tier,
                ["key", "name", "min_score", "max_guests", "max_per_team"],
                result=result,
                file=file,
                path=tpath,
            )
            key = str(tier.get("key") or "").strip()
            if key:
                tier_keys.add(key)
            for int_field in ("max_guests", "max_per_team"):
                if int_field in tier and tier[int_field] is not None:
                    _check_positive_int(tier[int_field], result=result, file=file, path=tpath, field_name=int_field)
    else:
        result.add(file, "tiers", "expected a non-empty list")

    def _validate_reward_bundle(bundle: Any, *, path: str) -> None:
        if not isinstance(bundle, dict):
            result.add(file, path, "expected a mapping")
            return
        for int_field in ("arena_coins", "silver"):
            if int_field in bundle and bundle[int_field] is not None:
                _check_positive_int(
                    bundle[int_field],
                    result=result,
                    file=file,
                    path=path,
                    field_name=int_field,
                    allow_zero=True,
                )
        items_map = bundle.get("items")
        if items_map is not None:
            _check_item_quantity_map(items_map, item_keys=item_keys, result=result, file=file, path=f"{path}.items")

    daily_rewards = data.get("daily_rewards")
    if isinstance(daily_rewards, dict):
        daily_tiers = daily_rewards.get("tiers")
        if isinstance(daily_tiers, dict):
            for tkey, bundle in daily_tiers.items():
                if tier_keys and str(tkey) not in tier_keys:
                    result.add(file, f"daily_rewards.tiers.{tkey}", f"unknown tier key {tkey!r}")
                _validate_reward_bundle(bundle, path=f"daily_rewards.tiers.{tkey}")
        else:
            result.add(file, "daily_rewards.tiers", "expected a mapping")

    season_rewards = data.get("season_rewards")
    if isinstance(season_rewards, dict):
        tier_rewards = season_rewards.get("tier_rewards")
        if isinstance(tier_rewards, dict):
            for tkey, bundle in tier_rewards.items():
                if tier_keys and str(tkey) not in tier_keys:
                    result.add(file, f"season_rewards.tier_rewards.{tkey}", f"unknown tier key {tkey!r}")
                _validate_reward_bundle(bundle, path=f"season_rewards.tier_rewards.{tkey}")
        rank_rewards = season_rewards.get("rank_rewards")
        if isinstance(rank_rewards, list):
            for idx, entry in enumerate(rank_rewards):
                rpath = f"season_rewards.rank_rewards[{idx}]"
                if _check_rank_tier(entry, result=result, file=file, path=rpath):
                    _validate_reward_bundle(entry, path=rpath)

    scoring = data.get("scoring")
    if isinstance(scoring, dict):
        for int_field in (
            "defender_daily_loss_cap",
            "defender_win_score",
            "defender_daily_win_score_cap",
            "defender_win_coins",
            "defender_daily_win_coins_cap",
            "defender_win_max_score_gap",
            "defender_win_same_attacker_daily_limit",
        ):
            if int_field in scoring and scoring[int_field] is not None:
                _check_positive_int(
                    scoring[int_field],
                    result=result,
                    file=file,
                    path="scoring",
                    field_name=int_field,
                    allow_zero=True,
                )

    virtual_players = data.get("virtual_players")
    if isinstance(virtual_players, dict):
        for int_field in (
            "daily_attack_limit",
            "daily_defense_limit",
            "max_attacks_per_run",
            "max_defenses_per_run",
        ):
            if int_field in virtual_players and virtual_players[int_field] is not None:
                _check_positive_int(
                    virtual_players[int_field],
                    result=result,
                    file=file,
                    path="virtual_players",
                    field_name=int_field,
                    allow_zero=False,
                )

    return result


# ---------------------------------------------------------------------------
# Schema: daily_checklist.yaml
# ---------------------------------------------------------------------------

VALID_DAILY_CHECKLIST_TASK_KEYS = frozenset(
    {
        "guest_recruitment",
        "arena_ladder",
        "personal_mission",
        "work",
        "technology_upgrade",
        "resource_node",
    }
)


def validate_daily_checklist(
    data: Any,
    *,
    item_keys: set[str] | None = None,
    file: str = "daily_checklist.yaml",
) -> ValidationResult:
    result = ValidationResult()
    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    _check_required_fields(data, ["tasks", "milestones"], result=result, file=file, path="<root>")

    tasks = data.get("tasks")
    max_total_points = 0
    if not isinstance(tasks, list) or not tasks:
        result.add(file, "tasks", "expected a non-empty list")
    else:
        _check_unique_keys(tasks, "key", result=result, file=file, context="tasks")
        for idx, entry in enumerate(tasks):
            tpath = f"tasks[{idx}]"
            if not isinstance(entry, dict):
                result.add(file, tpath, "expected a mapping")
                continue
            _check_required_fields(
                entry,
                ["key", "title", "summary", "action_label", "target_count", "points_per_unit"],
                result=result,
                file=file,
                path=tpath,
            )
            task_key = entry.get("key")
            if not isinstance(task_key, str) or task_key.strip() not in VALID_DAILY_CHECKLIST_TASK_KEYS:
                result.add(
                    file,
                    f"{tpath}.key",
                    f"unknown daily checklist task key {task_key!r}",
                )
            for str_field in ("title", "summary", "action_label"):
                raw_text = entry.get(str_field)
                if not isinstance(raw_text, str) or not raw_text.strip():
                    result.add(file, f"{tpath}.{str_field}", "expected a non-empty string")
            target_ok = _check_positive_int(
                entry.get("target_count"),
                result=result,
                file=file,
                path=tpath,
                field_name="target_count",
                allow_zero=False,
            )
            points_ok = _check_positive_int(
                entry.get("points_per_unit"),
                result=result,
                file=file,
                path=tpath,
                field_name="points_per_unit",
                allow_zero=False,
            )
            if target_ok and points_ok:
                max_total_points += int(entry["target_count"]) * int(entry["points_per_unit"])

    milestones = data.get("milestones")
    if not isinstance(milestones, list) or not milestones:
        result.add(file, "milestones", "expected a non-empty list")
    else:
        _check_unique_keys(milestones, "key", result=result, file=file, context="milestones")
        prev_points = 0
        for idx, entry in enumerate(milestones):
            mpath = f"milestones[{idx}]"
            if not isinstance(entry, dict):
                result.add(file, mpath, "expected a mapping")
                continue
            _check_required_fields(
                entry,
                ["key", "points", "label", "items"],
                result=result,
                file=file,
                path=mpath,
            )
            raw_label = entry.get("label")
            if not isinstance(raw_label, str) or not raw_label.strip():
                result.add(file, f"{mpath}.label", "expected a non-empty string")
            points_ok = _check_positive_int(
                entry.get("points"),
                result=result,
                file=file,
                path=mpath,
                field_name="points",
                allow_zero=False,
            )
            if points_ok:
                points = int(entry["points"])
                if points <= prev_points:
                    result.add(file, f"{mpath}.points", f"milestone points ({points}) must be strictly increasing")
                if max_total_points > 0 and points > max_total_points:
                    result.add(
                        file,
                        f"{mpath}.points",
                        f"milestone points ({points}) exceeds total achievable points ({max_total_points})",
                    )
                prev_points = points

            items_map = entry.get("items")
            if not isinstance(items_map, dict) or not items_map:
                result.add(file, f"{mpath}.items", "expected a non-empty mapping of item_key -> quantity")
            else:
                _check_item_quantity_map(
                    items_map,
                    item_keys=item_keys,
                    result=result,
                    file=file,
                    path=f"{mpath}.items",
                )

    return result
