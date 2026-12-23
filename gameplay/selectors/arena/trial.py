"""单人演武秘境页面选择器：汇总双周主题、35层进度、最佳回合、单层战报与非Bot排行榜。"""

from __future__ import annotations

from typing import Any

from django.db.models import F, Max, Q
from django.utils import timezone

from battle.models import TroopTemplate
from gameplay.models import ArenaTrialAttempt, ArenaTrialProgress, BotProfile, Manor
from gameplay.selectors.arena.common import build_common_context, build_summary_metrics
from gameplay.services.action_points import get_current_action_points
from gameplay.services.arena.trial_core import (
    ARENA_TRIAL_ACTION_POINT_COST,
    get_active_trial_cycle_for_read,
    resolve_trial_sweep_plan,
)
from gameplay.services.arena.trial_rules import (
    get_trial_floor_config,
    get_trial_ranking_min_floor,
    get_trial_ranking_rounds_min_floor,
    get_trial_theme_config,
    load_arena_trial_rules,
    merge_trial_combat_modifiers,
)
from gameplay.utils.template_loader import resolve_item_display_names_by_keys
from guests.models import Guest, GuestTemplate

ARENA_TRIAL_LEADERBOARD_DISPLAY_LIMIT = 50


def _safe_avatar_url(template: Any) -> str:
    avatar = getattr(template, "avatar", None)
    if not avatar:
        return ""
    try:
        return str(avatar.url)
    except (OSError, ValueError):
        return ""


def _normalize_report_ids(raw_ids: Any, primary_id: int | None) -> list[int]:
    normalized: list[int] = []
    if isinstance(raw_ids, list):
        for val in raw_ids:
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                normalized.append(parsed)
    if not normalized and primary_id and int(primary_id) > 0:
        normalized.append(int(primary_id))
    return normalized


def _format_reward_summary(
    reward_cfg: dict[str, Any] | None,
    item_names: dict[str, str],
) -> list[str]:
    if not isinstance(reward_cfg, dict) or not reward_cfg:
        return []
    parts: list[str] = []
    coins = int(reward_cfg.get("arena_coins") or 0)
    silver = int(reward_cfg.get("silver") or 0)
    if coins > 0:
        parts.append(f"角斗币×{coins}")
    if silver > 0:
        parts.append(f"银两×{silver:,}")
    for key, qty in (reward_cfg.get("bound_items") or {}).items():
        if int(qty or 0) > 0:
            parts.append(f"{item_names.get(key, '未知物品')}×{int(qty)}")
    return parts


def _build_wave_tactical_meta(
    theme_cfg: dict[str, Any],
    floor_cfg: dict[str, Any],
    wave_cfg: dict[str, Any],
) -> tuple[list[str], str, float]:
    """根据合并守军词缀计算定性战术标签、推荐我方门客类型与波次压力分（不暴露具体倍率百分比）。"""
    _atk_bonuses, def_scales, def_troops = merge_trial_combat_modifiers(theme_cfg, floor_cfg, wave_cfg)
    defense = float(def_scales.get("defense", 1.0))
    intellect = float(def_scales.get("intellect", 1.0))
    agility = float(def_scales.get("agility", 1.0))
    force = float(def_scales.get("force", 1.0))

    trait_tags: list[str] = []
    if defense >= 2.0:
        trait_tags.append("超高物防")
    elif defense >= 1.18:
        trait_tags.append("重甲防御")
    if intellect >= 2.0:
        trait_tags.append("超高法抗")
    elif intellect >= 1.18:
        trait_tags.append("高法抗")
    if agility >= 1.3:
        trait_tags.append("极速先手")
    elif agility >= 1.15:
        trait_tags.append("抢速先攻")
    if force >= 1.3:
        trait_tags.append("重击爆发")

    preferred_archetype = "any"
    if defense >= 2.0 and intellect < 1.5:
        preferred_archetype = "civil"
    elif intellect >= 2.0 and defense < 1.5:
        preferred_archetype = "military"

    enemy_level = max(1, int(wave_cfg.get("enemy_level") or 1))
    stat_scale = max(0.1, float(wave_cfg.get("stat_scale") or 1.0))
    wave_guests = wave_cfg.get("guests") or []
    guest_count = max(1, len(wave_guests))
    has_boss = any(isinstance(g, dict) and bool(g.get("is_boss")) for g in wave_guests)
    troop_weight = min(2.0, sum(def_troops.values()) / 40.0)
    capped_scale_weight = (min(1.4, defense) + min(1.4, intellect) + min(1.4, agility) + min(1.4, force)) / 4.0
    boss_mult = 1.25 if has_boss else 1.0
    difficulty_score = (
        enemy_level * stat_scale * (guest_count + troop_weight) * max(0.8, capped_scale_weight) * boss_mult
    )
    return trait_tags, preferred_archetype, round(difficulty_score, 2)


def get_arena_trial_page_context(
    manor: Manor,
    *,
    selected_floor: int | None = None,
    now=None,
) -> dict[str, Any]:
    current_now = now or timezone.now()
    cycle = get_active_trial_cycle_for_read(now=current_now)
    rules = cycle.rules_snapshot or load_arena_trial_rules()
    floors_cfg = list(rules.get("floors") or [])
    total_floors = len(floors_cfg)
    default_max_guests_per_team = max(1, int((rules.get("cycle") or {}).get("max_guests_per_team") or 5))
    trial_theme_cfg = get_trial_theme_config(cycle.theme_key, rules=rules)

    cycle_persisted = cycle.pk is not None
    progress = ArenaTrialProgress.objects.filter(cycle=cycle, manor=manor).first() if cycle_persisted else None
    highest_cleared = int(progress.highest_cleared_floor) if progress is not None else 0
    all_cleared = total_floors > 0 and highest_cleared >= total_floors
    max_unlocked = min(total_floors, highest_cleared + 1) if total_floors > 0 else 1

    default_target = total_floors if all_cleared else max_unlocked
    if selected_floor is not None and 1 <= int(selected_floor) <= max_unlocked:
        target_floor = int(selected_floor)
    else:
        target_floor = default_target

    target_floor_cfg = get_trial_floor_config(target_floor, rules=rules) or {}
    required_teams = max(1, int(target_floor_cfg.get("required_teams") or 1))
    best_rounds_map = dict(progress.floor_best_rounds or {}) if progress is not None else {}

    latest_attempt_ids = (
        list(
            ArenaTrialAttempt.objects.filter(cycle=cycle, manor=manor)
            .values("floor")
            .annotate(latest_id=Max("id"))
            .values_list("latest_id", flat=True)
        )
        if cycle_persisted
        else []
    )
    all_attempt_rows = (
        list(
            ArenaTrialAttempt.objects.filter(pk__in=latest_attempt_ids)
            .order_by("-created_at", "-id")
            .values(
                "id",
                "floor",
                "passed",
                "total_rounds",
                "battle_report_ids",
                "primary_battle_report_id",
                "reward_summary",
                "created_at",
            )
        )
        if latest_attempt_ids
        else []
    )
    latest_attempt_by_floor: dict[int, dict[str, Any]] = {}
    for att in all_attempt_rows:
        floor_num = int(att["floor"])
        if floor_num in latest_attempt_by_floor:
            continue
        report_ids = _normalize_report_ids(att.get("battle_report_ids"), att.get("primary_battle_report_id"))
        latest_attempt_by_floor[floor_num] = {
            "id": int(att["id"]),
            "floor": floor_num,
            "passed": bool(att["passed"]),
            "total_rounds": int(att["total_rounds"] or 0),
            "report_ids": report_ids,
            "primary_battle_report_id": report_ids[0] if report_ids else None,
            "reward_summary": att.get("reward_summary") or {},
            "created_at": att["created_at"],
        }

    all_item_keys: set[str] = set()
    target_enemy_keys: set[str] = set()
    target_troop_keys: set[str] = set()
    for f_cfg in floors_cfg:
        first_clear = f_cfg.get("first_clear_rewards") or {}
        all_item_keys.update((first_clear.get("bound_items") or {}).keys())
    for wave in target_floor_cfg.get("waves") or []:
        target_troop_keys.update((wave.get("defender_troops") or {}).keys())
        for entry in wave.get("guests") or []:
            if isinstance(entry, dict) and entry.get("key"):
                target_enemy_keys.add(str(entry["key"]))
    for tier in rules.get("ranking_rewards") or []:
        all_item_keys.update((tier.get("bound_items") or {}).keys())

    item_names = resolve_item_display_names_by_keys(all_item_keys)
    troop_names = (
        dict(TroopTemplate.objects.filter(key__in=target_troop_keys).values_list("key", "name"))
        if target_troop_keys
        else {}
    )
    guest_templates = (
        {tpl.key: tpl for tpl in GuestTemplate.objects.filter(key__in=target_enemy_keys).only("key", "name", "avatar")}
        if target_enemy_keys
        else {}
    )

    target_waves_display: list[dict[str, Any]] = []
    for wave_idx, wave in enumerate(target_floor_cfg.get("waves") or [], start=1):
        enemies: list[dict[str, str]] = []
        for entry in wave.get("guests") or []:
            if isinstance(entry, dict):
                key = str(entry.get("key") or "")
                tpl = guest_templates.get(key)
                label = str(entry.get("label") or (tpl.name if tpl else key))
                enemies.append({"name": label, "avatar": _safe_avatar_url(tpl)})
        defender_troops = [
            {"key": str(k), "name": troop_names.get(str(k), str(k)), "count": int(v)}
            for k, v in (wave.get("defender_troops") or {}).items()
            if int(v or 0) > 0
        ]
        trait_tags, preferred_archetype, difficulty_score = _build_wave_tactical_meta(
            trial_theme_cfg, target_floor_cfg, wave
        )
        target_waves_display.append(
            {
                "team_no": wave_idx,
                "name": str(wave.get("name") or "守关阵容"),
                "enemies": enemies,
                "defender_troops": defender_troops,
                "level": int(wave.get("enemy_level") or 1),
                "trait_tags": trait_tags,
                "preferred_archetype": preferred_archetype,
                "difficulty_score": difficulty_score,
            }
        )

    ranked_wave_indices = sorted(
        range(len(target_waves_display)),
        key=lambda idx: (-float(target_waves_display[idx]["difficulty_score"]), idx),
    )
    priority_by_idx = {idx: order for order, idx in enumerate(ranked_wave_indices, start=1)}
    team_slot_rows = []
    for team_no in range(1, required_teams + 1):
        wave_idx = team_no - 1
        wave_info = target_waves_display[wave_idx] if wave_idx < len(target_waves_display) else {}
        team_slot_rows.append(
            {
                "team_no": team_no,
                "wave_name": str(wave_info.get("name") or f"第 {team_no} 阵"),
                "preferred_archetype": str(wave_info.get("preferred_archetype") or "any"),
                "priority_order": int(priority_by_idx.get(wave_idx, team_no)),
            }
        )

    floor_rows: list[dict[str, Any]] = []
    for f_cfg in floors_cfg:
        floor_no = int(f_cfg["floor"])
        reward_parts = _format_reward_summary(f_cfg.get("first_clear_rewards"), item_names)
        raw_best = best_rounds_map.get(str(floor_no))
        best_rounds = int(raw_best) if raw_best is not None else None
        floor_max_guests = int(f_cfg.get("max_guests_per_team") or default_max_guests_per_team)
        raw_max_rounds = f_cfg.get("max_rounds")
        floor_max_rounds = int(raw_max_rounds) if raw_max_rounds is not None and int(raw_max_rounds) > 0 else None
        floor_rows.append(
            {
                "floor": floor_no,
                "title": str(f_cfg.get("title") or f"第{floor_no}层"),
                "feature_tag": str(f_cfg.get("feature_tag") or "").strip(),
                "mechanic_summary": str(f_cfg.get("mechanic_summary") or "").strip(),
                "counter_tip": str(f_cfg.get("counter_tip") or "").strip(),
                "max_guests_per_team": floor_max_guests,
                "max_rounds": floor_max_rounds,
                "is_boss_floor": bool(f_cfg.get("is_boss_floor")),
                "required_teams": int(f_cfg.get("required_teams") or 1),
                "cleared": floor_no <= highest_cleared,
                "unlocked": floor_no <= max_unlocked,
                "is_current_target": floor_no == target_floor,
                "is_selected": floor_no == target_floor,
                "best_rounds": best_rounds,
                "latest_attempt": latest_attempt_by_floor.get(floor_no),
                "waves": target_waves_display if floor_no == target_floor else [],
                "reward_parts": reward_parts,
            }
        )

    target_floor_row: dict[str, Any] = {}
    for row in floor_rows:
        if row["floor"] == target_floor:
            target_floor_row = row
            break

    target_max_guests = int(target_floor_row.get("max_guests_per_team") or default_max_guests_per_team)

    available_guests = list(Guest.objects.filter(manor=manor).select_related("template").order_by("-level", "id"))

    ranking_min_floor = get_trial_ranking_min_floor(rules=rules)
    ranking_rounds_min_floor = get_trial_ranking_rounds_min_floor(rules=rules)
    qualified_base_qs = (
        ArenaTrialProgress.objects.filter(
            cycle=cycle,
            highest_cleared_floor__gte=ranking_min_floor,
            manor__bot_profile__isnull=True,
        )
        if cycle_persisted
        else ArenaTrialProgress.objects.none()
    )
    leaderboard_qs = (
        qualified_base_qs.select_related("manor__user").order_by(
            "-highest_cleared_floor",
            "total_clear_rounds",
            F("best_cleared_at").asc(nulls_last=True),
            "manor_id",
        )[:ARENA_TRIAL_LEADERBOARD_DISPLAY_LIMIT]
        if cycle_persisted
        else []
    )
    leaderboard_rows: list[dict[str, Any]] = [
        {
            "rank": idx,
            "manor_name": row.manor.name,
            "display_name": row.manor.display_name,
            "highest_cleared_floor": int(row.highest_cleared_floor),
            "total_clear_rounds": int(row.total_clear_rounds),
            "is_me": row.manor_id == manor.pk,
        }
        for idx, row in enumerate(leaderboard_qs, start=1)
    ]

    my_rank: int | None = None
    my_rounds = int(progress.total_clear_rounds) if progress is not None else 0
    if progress is not None and highest_cleared >= ranking_min_floor:
        for row in leaderboard_rows:
            if row["is_me"]:
                my_rank = int(row["rank"])
                break
        if my_rank is None and cycle_persisted and not BotProfile.objects.filter(manor_id=manor.pk).exists():
            same_floor_same_rounds = Q(highest_cleared_floor=highest_cleared, total_clear_rounds=my_rounds)
            if progress.best_cleared_at is not None:
                tie_ahead_q = same_floor_same_rounds & (
                    Q(best_cleared_at__lt=progress.best_cleared_at)
                    | Q(best_cleared_at=progress.best_cleared_at, manor_id__lt=manor.pk)
                )
            else:
                tie_ahead_q = same_floor_same_rounds & (
                    Q(best_cleared_at__isnull=False) | Q(best_cleared_at__isnull=True, manor_id__lt=manor.pk)
                )
            ahead_count = qualified_base_qs.filter(
                Q(highest_cleared_floor__gt=highest_cleared)
                | Q(highest_cleared_floor=highest_cleared, total_clear_rounds__lt=my_rounds)
                | tie_ahead_q
            ).count()
            my_rank = ahead_count + 1

    ranking_tiers = []
    max_reward_rank = 0
    for tier in rules.get("ranking_rewards") or []:
        min_rank = int(tier.get("min_rank") or 1)
        max_rank = int(tier.get("max_rank") or min_rank)
        max_reward_rank = max(max_reward_rank, max_rank)
        label = f"第 {min_rank} 名" if min_rank == max_rank else f"第 {min_rank}-{max_rank} 名"
        ranking_tiers.append(
            {
                "label": label,
                "min_floor": max(ranking_min_floor, int(tier.get("min_floor") or ranking_min_floor)),
                "rewards": _format_reward_summary(tier, item_names),
            }
        )

    sweep_plan = resolve_trial_sweep_plan(
        manor,
        cycle=cycle,
        rules=rules,
        current_highest_cleared=highest_cleared,
    )
    my_ranking_summary = {
        "highest_cleared_floor": highest_cleared,
        "total_clear_rounds": my_rounds,
        "qualified": highest_cleared >= ranking_min_floor,
        "rank": my_rank,
        "in_reward_zone": my_rank is not None and max_reward_rank > 0 and my_rank <= max_reward_rank,
    }

    current_action_points = get_current_action_points(manor, now=current_now)
    context = build_common_context(manor)
    context.update(
        {
            "trial_cycle": cycle,
            "trial_theme_cfg": trial_theme_cfg,
            "trial_progress": progress,
            "highest_cleared": highest_cleared,
            "total_floors": total_floors,
            "all_cleared": all_cleared,
            "target_floor": target_floor,
            "target_floor_cfg": target_floor_cfg,
            "target_floor_row": target_floor_row,
            "target_latest_attempt": target_floor_row.get("latest_attempt"),
            "target_waves": target_waves_display,
            "required_teams": required_teams,
            "team_slots": list(range(1, required_teams + 1)),
            "team_slot_rows": team_slot_rows,
            "max_guests_per_team": target_max_guests,
            "default_max_guests_per_team": default_max_guests_per_team,
            "trial_action_point_cost": ARENA_TRIAL_ACTION_POINT_COST,
            "current_action_points": current_action_points,
            "floor_rows": floor_rows,
            "available_guests": available_guests,
            "leaderboard_rows": leaderboard_rows,
            "ranking_min_floor": ranking_min_floor,
            "ranking_rounds_min_floor": ranking_rounds_min_floor,
            "max_reward_rank": max_reward_rank or ARENA_TRIAL_LEADERBOARD_DISPLAY_LIMIT,
            "my_ranking_summary": my_ranking_summary,
            "sweep_plan": sweep_plan,
            "ranking_tiers": ranking_tiers,
            "trial_summary_metrics": build_summary_metrics(
                ("本期主题", cycle.theme_name),
                ("通关进度", f"{highest_cleared} / {total_floors} 层"),
                ("挑战消耗", f"每次 {ARENA_TRIAL_ACTION_POINT_COST} 行动力 · 零兵损零伤势"),
                ("结算周期", "双周结算角斗币与榜单"),
            ),
        }
    )
    return context
