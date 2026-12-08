"""Battle report view helper facade re-exporting access, presentation, and reward helpers."""

from __future__ import annotations

from .report_access import (  # noqa: F401
    _build_arena_wheel_context,
    _load_arena_coop_event_for_report,
    _load_arena_ladder_match_for_report,
    _load_arena_match_for_report,
    _load_arena_ring_match_for_report,
    _load_arena_wheel_bout_for_report,
    _load_guild_mission_run_for_report,
    _load_guild_raid_run_for_report,
    _load_guild_weekly_boss_attack_for_report,
    _load_mission_run_for_report,
    _load_raid_run_for_report,
    _load_report_message_for_manor,
    _resolve_arena_runtime_context,
    _resolve_guild_raid_context,
    _resolve_guild_raid_player_side,
    extract_valid_guest_ids,
    infer_side_from_guest_ownership,
    resolve_report_raid_run,
    resolve_report_runtime_context,
)
from .report_presentation import (  # noqa: F401
    attach_avatar_urls,
    build_arena_matchup_context,
    build_battle_prelude,
    build_matchup_display,
    build_raid_matchup_context,
    build_report_title,
    build_rounds_display,
    build_side_labels,
    collect_template_keys,
    load_avatar_map,
    resolve_city_defense_perspective,
    resolve_equipment_bonus_perspective,
    resolve_perspective,
    serialize_casualty_rows,
    serialize_city_defense_rows,
    serialize_equipment_bonus_rows,
    serialize_troops,
    with_avatar_urls,
)
from .report_rewards import (  # noqa: F401
    build_drop_items,
    build_reward_context,
    load_reward_metadata_maps,
    merge_nonzero_drops,
    resolve_capture_loss_label,
    resolve_display_drops,
    resolve_display_losses,
)
