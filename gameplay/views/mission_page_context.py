from __future__ import annotations

import logging
from typing import Any

from django.http import HttpRequest

from core.utils.time_scale import get_time_scale
from gameplay.models import MissionTemplate, ResourceType
from gameplay.services.action_points import ACTION_POINT_MISSION_COST
from gameplay.services.expedition_limits import get_personal_expedition_usage
from gameplay.services.inventory.core import get_item_quantity
from gameplay.services.manor.core import project_manor_activity_for_read
from gameplay.services.march_order import get_march_order_time_multiplier
from gameplay.services.mission_difficulty import load_mission_difficulty_ratings
from gameplay.services.missions_impl.attempts import (
    MISSION_CARD_DAILY_LIMIT_PER_MISSION,
    bulk_get_mission_extra_attempts,
    bulk_mission_attempts_today,
    get_mission_card_daily_limit,
)
from gameplay.services.qiannv_rewards import QIANNV_BONUS_CHANCES, QIANNV_CHEST_KEY
from gameplay.services.recruitment.recruitment import get_player_troops
from gameplay.services.technology import get_march_speed_bonus
from gameplay.utils.template_loader import get_item_templates_by_keys, get_troop_templates_by_keys
from gameplay.views.read_helpers import get_prepared_manor_for_read
from guests.models import GuestStatus, GuestTemplate, SkillBook
from guests.services.world_unique import get_world_unique_guest_status
from guilds.services.personal_missions import get_personal_guild_mission_status, is_personal_guild_mission

from . import mission_helpers

logger = logging.getLogger(__name__)

VALID_MISSION_TABS = {
    MissionTemplate.Difficulty.JUNIOR,
    MissionTemplate.Difficulty.INTERMEDIATE,
    MissionTemplate.Difficulty.ADVANCED,
    "series",
    "guild",
}
BAIMENLOU_MISSION_KEY = "baimenlou_mingyun_jueze"
SERIES_MISSION_KEYS = frozenset(
    {
        "sishui_huaxiong_chengwei",
        "hulao_qunying_zhan_lvbu",
        BAIMENLOU_MISSION_KEY,
        "biyou_candeng",
        "shier_xianyin",
        "fengbang_tianmen",
        "zhanlong_yanshan_shizi",
        "zhanlong_changban_tuwei",
        "zhanlong_changban_duanqiao",
        "zhanlong_wuhu_shizhen",
    }
)


def build_troop_config() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    return mission_helpers.build_troop_config()


def build_task_board_context(request: HttpRequest) -> dict[str, Any]:
    manor = get_prepared_manor_for_read(
        request,
        project_fn=project_manor_activity_for_read,
        logger=logger,
        source="task_board_view",
    )
    difficulty_ratings = load_mission_difficulty_ratings()
    missions = mission_helpers.filter_available_missions(
        list(
            MissionTemplate.objects.all()
            .defer(
                "description",
                "enemy_guests",
                "enemy_troops",
                "enemy_troops_display",
                "enemy_technology",
                "entry_cost",
                "drop_table",
                "probability_drop_table",
            )
            .order_by("display_order", "id")
        )
    )
    missions = mission_helpers.order_missions_for_task_board(
        missions,
        difficulty_scores={
            mission.key: difficulty_ratings[mission.key]["value"]
            for mission in missions
            if mission.key in difficulty_ratings
            and mission.key not in SERIES_MISSION_KEYS
            and not is_personal_guild_mission(mission)
        },
    )
    missions_by_key = {mission.key: mission for mission in missions}
    guild_personal_missions = [mission for mission in missions if is_personal_guild_mission(mission)]
    regular_missions = [mission for mission in missions if not is_personal_guild_mission(mission)]
    attempts = bulk_mission_attempts_today(manor, missions)
    extra_attempts = bulk_get_mission_extra_attempts(manor, missions)

    mission_data = mission_helpers.build_mission_data(regular_missions, attempts, extra_attempts)
    guild_personal_status = get_personal_guild_mission_status(request.user)
    from guilds.services.membership_history import format_wait_duration

    guild_membership_wait_seconds = int(guild_personal_status.get("membership_wait_seconds") or 0)
    guild_membership_wait_text = (
        format_wait_duration(guild_membership_wait_seconds) if guild_membership_wait_seconds > 0 else ""
    )
    raw_guild_remaining = guild_personal_status.get("guild_remaining")
    guild_weekly_remaining: int | None = int(raw_guild_remaining) if raw_guild_remaining is not None else None
    guild_personal_mission_data = [
        {
            "mission": mission,
            "used": guild_personal_status["used"],
            "remaining": guild_personal_status["remaining"],
            "weekly_limit": guild_personal_status["limit"],
            "guild_used": guild_personal_status.get("guild_used", 0),
            "guild_limit": guild_personal_status.get("guild_limit", 0),
            "guild_remaining": guild_weekly_remaining,
            "membership_wait_seconds": guild_membership_wait_seconds,
            "has_guild": guild_personal_status["has_guild"],
        }
        for mission in guild_personal_missions
    ]
    for item in mission_data + guild_personal_mission_data:
        item["difficulty_rating"] = difficulty_ratings.get(item["mission"].key)
    selected_key = request.GET.get("mission")
    selected_mission, selected_attempts, selected_daily_limit, selected_remaining = (
        mission_helpers.build_selection_summary(selected_key, missions_by_key, attempts, extra_attempts)
    )
    requested_tab = (request.GET.get("tab") or "").strip()
    selected_is_guild_mission = bool(selected_mission and is_personal_guild_mission(selected_mission))
    active_tab: str = MissionTemplate.Difficulty.JUNIOR
    if selected_is_guild_mission:
        active_tab = "guild"
    elif selected_mission:
        active_tab = "series" if selected_mission.key in SERIES_MISSION_KEYS else selected_mission.difficulty
    if not selected_mission and requested_tab in VALID_MISSION_TABS:
        active_tab = requested_tab

    junior_mission_data: list[dict[str, Any]] = []
    intermediate_mission_data: list[dict[str, Any]] = []
    advanced_mission_data: list[dict[str, Any]] = []
    series_mission_data: list[dict[str, Any]] = []
    for item in mission_data:
        mission = item["mission"]
        if mission.key in SERIES_MISSION_KEYS:
            series_mission_data.append(item)
        elif mission.difficulty == MissionTemplate.Difficulty.JUNIOR:
            junior_mission_data.append(item)
        elif mission.difficulty == MissionTemplate.Difficulty.INTERMEDIATE:
            intermediate_mission_data.append(item)
        elif mission.difficulty == MissionTemplate.Difficulty.ADVANCED:
            advanced_mission_data.append(item)

    # 列表页（未选中具体任务）不渲染出征/详情弹窗，延迟加载所有详情态资产与部队查询；
    # 即使选中任务，也仅加载当前这 1 个任务所需的敌将/兵种/掉落模板（避免全量加载 179 个任务的数百条大 JSON）。
    guest_templates: dict[str, GuestTemplate] = {}
    guest_labels: dict[str, str] = {}
    troop_templates_objs: dict[str, Any] = {}
    item_templates: dict[str, Any] = {}
    book_labels: dict[str, str] = {}
    loot_labels: dict[str, str] = {}
    loot_rarities: dict[str, str] = {}
    troop_labels: dict[str, str] = {}
    config_items: list[dict[str, Any]] = []
    mission_card_count = 0
    selected_mission_card_uses = 0
    mission_card_daily_limit = MISSION_CARD_DAILY_LIMIT_PER_MISSION
    expedition_usage: Any = None
    active_expedition_count = 0
    max_expeditions = 0
    expedition_limit_reached = False
    player_troops: list[Any] = []
    available_guests: Any = []
    mission_base_travel_time = 0
    mission_march_speed_bonus = 0.0
    mission_march_time_multiplier = 1.0
    mission_time_scale = float(get_time_scale().multiplier)

    max_squad = 5
    selected_scaling_preview: dict[str, Any] | None = None
    selected_enemy_guests: list[Any] = []
    if selected_mission is not None:
        selected_mission = MissionTemplate.objects.filter(pk=selected_mission.pk).first() or selected_mission
        max_squad = getattr(manor, "max_squad_size", 5)
        from gameplay.services.missions_impl.prestige_scaling import build_mission_scaling_preview

        selected_scaling_preview = build_mission_scaling_preview(selected_mission, manor)
        if selected_scaling_preview is not None:
            current_tier = selected_scaling_preview["current"]
            selected_enemy_guests = list(current_tier.get("enemy_guests") or [])
        else:
            selected_enemy_guests = list(selected_mission.enemy_guests or [])
        enemy_keys, troop_keys, drop_keys = mission_helpers.collect_mission_asset_keys([selected_mission])
        if selected_scaling_preview is not None:
            for entry in selected_enemy_guests:
                if isinstance(entry, dict) and entry.get("key"):
                    enemy_keys.add(str(entry["key"]))
                elif isinstance(entry, str) and entry:
                    enemy_keys.add(entry)
            for drop_key in selected_scaling_preview["current"].get("drop_table") or {}:
                drop_keys.add(str(drop_key))
            for tier_row in (selected_mission.prestige_scaling or {}).get("tiers") or []:
                for drop_key in tier_row.get("drop_table") or {}:
                    drop_keys.add(str(drop_key))
        if enemy_keys:
            guest_templates = {
                tpl.key: tpl
                for tpl in GuestTemplate.objects.filter(key__in=enemy_keys).only("key", "name", "avatar", "rarity")
            }
            guest_labels = {key: tpl.name for key, tpl in guest_templates.items()}
        if troop_keys:
            troop_templates_objs = get_troop_templates_by_keys(troop_keys)
        if drop_keys:
            item_templates = get_item_templates_by_keys(drop_keys)
            loot_labels = {key: tpl.name for key, tpl in item_templates.items()}
            loot_rarities = {key: (tpl.rarity or "default") for key, tpl in item_templates.items()}
            book_labels = {book.key: book.name for book in SkillBook.objects.filter(key__in=drop_keys)}
            loot_labels.update(book_labels)

        available_guests = list(
            manor.guests.filter(status=GuestStatus.IDLE)
            .select_related("template")
            .prefetch_related("skills")
            .only(
                "id",
                "manor_id",
                "level",
                "current_hp",
                "status",
                "custom_name",
                "avatar_override_key",
                "avatar_asset_key",
                "original_avatar_asset_key",
                "use_original_avatar",
                "hp_bonus",
                "defense_stat",
                "agility",
                "troop_capacity_bonus",
                "template__id",
                "template__key",
                "template__name",
                "template__avatar",
                "template__rarity",
                "template__archetype",
                "template__base_hp",
            )
        )
        from gameplay.utils.travel import squad_has_rudolph_sleigh_express

        for guest in available_guests:
            guest.has_rudolph_sleigh_express = squad_has_rudolph_sleigh_express((guest,))
        mission_card_count = get_item_quantity(manor, mission_helpers.MISSION_CARD_KEY)
        selected_mission_card_uses = extra_attempts.get(selected_mission.key, 0)
        mission_card_daily_limit = get_mission_card_daily_limit(selected_mission)
        troop_templates, config_items = build_troop_config()
        troop_labels = {key: data.get("label", "未知兵种") for key, data in troop_templates.items()}
        expedition_usage = get_personal_expedition_usage(manor)
        active_expedition_count = expedition_usage.total
        max_expeditions = expedition_usage.limit
        expedition_limit_reached = expedition_usage.is_full
        if not selected_mission.is_defense and not selected_mission.guest_only:
            player_troops = get_player_troops(manor, include_bank=True)
        mission_base_travel_time = int(getattr(selected_mission, "base_travel_time", 0) or 0)
        mission_march_speed_bonus = float(get_march_speed_bonus(manor) or 0.0)
        mission_march_time_multiplier = float(get_march_order_time_multiplier(manor) or 1.0)

    context: dict[str, Any] = {
        "manor": manor,
        "expedition_usage": expedition_usage,
        "active_expedition_count": active_expedition_count,
        "max_expeditions": max_expeditions,
        "expedition_limit_reached": expedition_limit_reached,
        "missions": missions,
        "attempts_today": attempts,
        "mission_data": mission_data,
        "junior_mission_data": junior_mission_data,
        "intermediate_mission_data": intermediate_mission_data,
        "advanced_mission_data": advanced_mission_data,
        "series_mission_data": series_mission_data,
        "guild_personal_mission_data": guild_personal_mission_data,
        "guild_personal_mission_status": guild_personal_status,
        "selected_mission": selected_mission,
        "selected_scaling_preview": selected_scaling_preview,
        "selected_enemy_guests": selected_enemy_guests,
        "selected_enemy_troop_rows": (
            mission_helpers.build_enemy_troop_display_rows(selected_mission) if selected_mission is not None else []
        ),
        "selected_is_guild_mission": selected_is_guild_mission,
        "selected_guild_weekly_remaining": guild_personal_status["remaining"],
        "selected_guild_pool_remaining": guild_weekly_remaining,
        "selected_guild_membership_wait_seconds": guild_membership_wait_seconds,
        "selected_guild_membership_wait_text": guild_membership_wait_text,
        "selected_guild_has_membership": guild_personal_status["has_guild"],
        "selected_attempts": selected_attempts,
        "selected_remaining": selected_remaining,
        "selected_daily_limit": selected_daily_limit,
        "active_tab": active_tab,
        "task_board_close_url": f"{request.path}?tab={active_tab}",
        "mission_card_count": mission_card_count,
        "selected_mission_card_uses": selected_mission_card_uses,
        "mission_card_daily_limit": mission_card_daily_limit,
        "mission_action_point_cost": ACTION_POINT_MISSION_COST,
        "mission_base_travel_time": mission_base_travel_time,
        "mission_march_speed_bonus": mission_march_speed_bonus,
        "mission_march_time_multiplier": mission_march_time_multiplier,
        "mission_time_scale": mission_time_scale,
        "selected_drop_items": [],
        "selected_probability_drop_items": [],
        "selected_chest_preview": None,
        "selected_entry_cost_items": [],
        "can_afford_entry_cost": True,
        "world_unique_guest_status": None,
        "chiyou_unique_guest_statuses": [],
        "available_guests": available_guests,
        "troop_config": config_items,
        "player_troops": player_troops,
        "guest_labels": guest_labels,
        "guest_templates": guest_templates,
        "troop_templates_objs": troop_templates_objs,
        "troop_labels": troop_labels,
        "max_squad": max_squad,
    }

    drop_labels = dict(ResourceType.choices)
    drop_labels["guild_contribution"] = "帮会贡献"
    drop_labels.update(loot_labels)
    context["resource_labels"] = drop_labels

    if selected_mission:
        if selected_mission.key == BAIMENLOU_MISSION_KEY:
            context["world_unique_guest_status"] = get_world_unique_guest_status()
        elif selected_mission.key == "zhuolu_zhongyuan":
            for template_key, guest_name in (
                ("hero_yang_zheng_purple", "杨铮"),
                ("hero_di_qinglin", "狄青麟"),
            ):
                status = get_world_unique_guest_status(template_key=template_key)
                context["chiyou_unique_guest_statuses"].append({**status, "guest_name": guest_name})
        effective_mission_for_drops = selected_mission
        if selected_scaling_preview is not None and selected_scaling_preview["current"].get("drop_table"):
            from copy import copy as _shallow_copy

            effective_mission_for_drops = _shallow_copy(selected_mission)
            effective_mission_for_drops.drop_table = dict(selected_scaling_preview["current"]["drop_table"])
        guaranteed_drops, probability_drops = mission_helpers.build_drop_lists(
            effective_mission_for_drops,
            drop_labels,
            item_templates,
            book_labels,
            loot_rarities,
        )
        context["selected_drop_items"] = guaranteed_drops
        context["selected_probability_drop_items"] = probability_drops
        for drop in guaranteed_drops:
            box = item_templates.get(drop["key"])
            payload = getattr(box, "effect_payload", {}) or {}
            if payload.get("mission_reward_version") != 1:
                continue
            reward_keys = {reward["item_key"] for reward in payload.get("item_rewards", [])}
            reward_keys.update(
                choice["item_key"] for group in payload.get("random_item_groups", []) for choice in group["choices"]
            )
            if drop["key"] == QIANNV_CHEST_KEY:
                reward_keys.update(QIANNV_BONUS_CHANCES)
            reward_templates = get_item_templates_by_keys(reward_keys)
            context["selected_chest_preview"] = mission_helpers.build_chest_reward_preview(box, reward_templates)
            break
        entry_cost_items, can_afford_entry_cost = mission_helpers.build_entry_cost_list(
            selected_mission,
            item_templates,
            manor,
            get_item_quantity_func=get_item_quantity,
        )
        context["selected_entry_cost_items"] = entry_cost_items
        context["can_afford_entry_cost"] = can_afford_entry_cost
        if selected_mission.key == "qiannv_youhun":
            from gameplay.services.qiannv import panel
            from guests.constants import NING_KEY

            qiannv_progress = panel(manor)
            context["qiannv"] = qiannv_progress
            context["qiannv_has_ning"] = bool(
                qiannv_progress.ning_obtained or manor.guests.filter(template__key=NING_KEY).exists()
            )

    return context
