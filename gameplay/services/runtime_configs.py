"""Runtime YAML configuration hot-reload registry.

Virtual-player routing, policy rollout, and safety-decision state transitions live
in `gameplay.services.virtual_player_core.runtime_routing` and are re-exported
here for backward compatibility with existing management commands and tests.
"""

from __future__ import annotations

from typing import Any

from gameplay.services.virtual_player_core.config import BootstrapMode, MaintenanceMode  # noqa: F401
from gameplay.services.virtual_player_core.runtime_routing import (  # noqa: F401
    PLANNED_RESTART_PAUSE_REASON,
    CalibrationRoute,
    CalibrationRouteTarget,
    PolicyRolloutOperationSummary,
    PolicyRolloutSnapshot,
    PolicyRolloutTransitionResult,
    RuntimeRoutingConflict,
    RuntimeRoutingError,
    RuntimeRoutingGateBlocked,
    RuntimeRoutingOperationSummary,
    RuntimeRoutingSnapshot,
    RuntimeRoutingTransitionResult,
    RuntimeRoutingUnavailable,
    SafetyRoutingDecisionResult,
    _assert_expected_state,
    _is_recoverable_safety_pause_reason,
    _is_single_recoverable_safety_pause_reason,
    _lower_sha256,
    _missing_virtual_player_routing_snapshot,
    _normalize_safety_window_contract,
    _policy_rollout_snapshot,
    _preflight_new_calibration_routes,
    _rearm_arena_demands_for_active_routing,
    _route_sort_key,
    _snapshot,
    _strict_positive_int,
    _sync_arena_reserve_member_leases_for_routing_transition,
    _transition_virtual_player_policy_rollout,
    _transition_virtual_player_routing,
    apply_virtual_player_safety_decision,
    is_planned_restart_pause_reason,
    is_recoverable_safety_pause_reason,
    lock_virtual_player_policy_rollout,
    lock_virtual_player_routing,
    normalize_calibration_routes,
    normalize_policy_rollout,
    parse_calibration_routes,
    prepare_virtual_player_planned_restart_operation,
    read_virtual_player_policy_rollout,
    read_virtual_player_routing,
    runtime_routing_guard_expression,
    transition_virtual_player_policy_rollout,
    transition_virtual_player_policy_rollout_operation,
    transition_virtual_player_routing,
    transition_virtual_player_routing_operation,
)


def reload_runtime_configs() -> dict[str, int]:
    from battle.troops import invalidate_troop_templates_cache
    from core.game_data.equipment_value import clear_skill_catalog_cache
    from core.game_data.technology import clear_technology_cache as clear_core_technology_cache
    from gameplay.services.arena.coop_core import refresh_arena_coop_constants
    from gameplay.services.arena.coop_rules import clear_arena_coop_rules_cache, load_arena_coop_rules
    from gameplay.services.arena.core import refresh_arena_constants
    from gameplay.services.arena.rewards import clear_arena_reward_cache, load_arena_reward_catalog
    from gameplay.services.arena.ring_rules import clear_ring_rules_cache, load_ring_rules
    from gameplay.services.arena.rules import clear_arena_rules_cache, load_arena_rules
    from gameplay.services.buildings.base import clear_building_cache
    from gameplay.services.buildings.forge import (
        clear_forge_blueprint_cache,
        clear_forge_decompose_cache,
        clear_forge_equipment_cache,
        clear_forge_reforge_cache,
        clear_recruitment_equipment_keys_cache,
        load_forge_blueprint_config,
        load_forge_decompose_config,
        load_forge_equipment_config,
        load_forge_reforge_config,
    )
    from gameplay.services.buildings.ranch import clear_ranch_production_cache, load_ranch_production_config
    from gameplay.services.buildings.smithy import clear_smithy_production_cache, load_smithy_production_config
    from gameplay.services.buildings.stable import clear_stable_production_cache, load_stable_production_config
    from gameplay.services.jail_persuasion.profiles import (
        clear_jail_persuasion_profiles_cache,
        load_jail_persuasion_profiles,
    )
    from gameplay.services.luanwu_shop import clear_luanwu_shop_config_cache, load_luanwu_shop_config
    from gameplay.services.qiannv import clear_qiannv_rescue_cache
    from gameplay.services.recruitment.templates import clear_troop_cache
    from gameplay.services.resource_nodes.config import clear_resource_node_config_cache, get_resource_node_config
    from gameplay.services.technology_catalog import clear_technology_cache as clear_service_technology_cache
    from gameplay.services.virtual_player_core.config import (
        clear_virtual_player_config_cache,
        load_virtual_player_config,
    )
    from gameplay.services.virtual_player_raids.config import (
        clear_virtual_player_raid_config_cache,
        load_virtual_player_raid_config,
    )
    from guests.growth_rules import clear_guest_growth_rules_cache, load_guest_growth_rules
    from guests.utils.recruitment_utils import refresh_recruitment_rarity_constants
    from guilds.constants import clear_guild_rules_cache, load_guild_rules, refresh_guild_constants
    from guilds.services.warehouse_config import get_warehouse_production, reload_warehouse_production
    from trade.services.auction_config import load_auction_config, reload_auction_config
    from trade.services.market_service import clear_trade_market_rules_cache, load_trade_market_rules
    from trade.services.shop_config import load_shop_config, reload_shop_config

    clear_core_technology_cache()
    clear_service_technology_cache()
    clear_skill_catalog_cache()
    clear_building_cache()
    clear_troop_cache()
    clear_recruitment_equipment_keys_cache()
    clear_qiannv_rescue_cache()

    reload_shop_config()
    shop_items = load_shop_config()

    clear_luanwu_shop_config_cache()
    luanwu_shop = load_luanwu_shop_config()

    reload_auction_config()
    auction_config = load_auction_config()

    reload_warehouse_production()
    warehouse_cfg = get_warehouse_production()

    clear_forge_equipment_cache()
    forge_equipment_cfg = load_forge_equipment_config()

    clear_forge_blueprint_cache()
    blueprint_cfg = load_forge_blueprint_config()

    clear_forge_decompose_cache()
    decompose_cfg = load_forge_decompose_config()

    clear_forge_reforge_cache()
    reforge_cfg = load_forge_reforge_config()

    clear_stable_production_cache()
    stable_cfg = load_stable_production_config()

    clear_ranch_production_cache()
    ranch_cfg = load_ranch_production_config()

    clear_smithy_production_cache()
    smithy_cfg = load_smithy_production_config()

    clear_guest_growth_rules_cache()
    guest_growth_rules = load_guest_growth_rules()
    _recruitment_total_weight, recruitment_weights, _recruitment_distribution = refresh_recruitment_rarity_constants()

    clear_arena_reward_cache()
    arena_rewards = load_arena_reward_catalog()

    clear_arena_rules_cache()
    arena_rules = load_arena_rules()
    refresh_arena_constants()

    clear_arena_coop_rules_cache()
    arena_coop_rules = load_arena_coop_rules()
    refresh_arena_coop_constants()

    clear_ring_rules_cache()
    load_ring_rules()

    from .arena.ladder_rules import clear_arena_ladder_rules_cache, load_arena_ladder_rules
    from .arena.trial_rules import clear_arena_trial_rules_cache, load_arena_trial_rules

    clear_arena_ladder_rules_cache()
    arena_ladder_rules = load_arena_ladder_rules()

    clear_arena_trial_rules_cache()
    arena_trial_rules = load_arena_trial_rules()

    from guilds.services.weekly_boss_rules import clear_guild_weekly_boss_rules_cache, load_guild_weekly_boss_rules

    clear_guild_weekly_boss_rules_cache()
    guild_weekly_boss_rules = load_guild_weekly_boss_rules()

    clear_trade_market_rules_cache()
    trade_market_rules = load_trade_market_rules()

    clear_guild_rules_cache()
    guild_rules = load_guild_rules()
    refresh_guild_constants()

    clear_virtual_player_config_cache()
    virtual_players = load_virtual_player_config()

    clear_virtual_player_raid_config_cache()
    virtual_player_raids = load_virtual_player_raid_config()

    clear_jail_persuasion_profiles_cache()
    jail_persuasion = load_jail_persuasion_profiles()

    clear_resource_node_config_cache()
    resource_node_cfg = get_resource_node_config()

    # Invalidate external shared cache last so a transient Redis error cannot
    # leave in-process YAML caches partially refreshed.
    invalidate_troop_templates_cache()

    return {
        "shop_items": len(shop_items),
        "luanwu_shop_items": len(luanwu_shop.products),
        "auction_items": len(getattr(auction_config, "items", [])),
        "warehouse_techs": len(warehouse_cfg),
        "forge_equipment": len(forge_equipment_cfg),
        "forge_blueprints": len(blueprint_cfg.get("recipes", []) or []),
        "forge_decompose_rarities": len(decompose_cfg.get("supported_rarities", []) or []),
        "forge_reforge_rarities": len(reforge_cfg.get("supported_rarities", []) or []),
        "stable_entries": len(stable_cfg),
        "ranch_entries": len(ranch_cfg),
        "smithy_entries": len(smithy_cfg),
        "guest_growth_rarities": len((guest_growth_rules.get("rarity_attribute_growth_range") or {})),
        "recruitment_rarity_weights": len(recruitment_weights),
        "arena_rewards": len(arena_rewards),
        "arena_rank_rules": len((arena_rules.get("rewards") or {}).get("rank_bonus_coins", {})),
        "arena_coop_rank_rules": len((arena_coop_rules.get("rewards") or {}).get("rank_rewards", {})),
        "arena_ladder_tiers": len(arena_ladder_rules.get("tiers") or []),
        "arena_trial_floors": len(arena_trial_rules.get("floors") or []),
        "guild_weekly_bosses": len(guild_weekly_boss_rules.get("bosses") or []),
        "trade_listing_durations": len((trade_market_rules.get("listing_fees") or {})),
        "guild_tech_rules": len((guild_rules.get("technology") or {}).get("upgrade_costs", {})),
        "virtual_players": len((virtual_players.get("prestige_bands") or {})),
        "virtual_player_raid_tiers": len(virtual_player_raids.trigger_probabilities),
        "jail_persuasion_methods": len((jail_persuasion.get("methods") or {})),
        "map_resource_node_templates": len(resource_node_cfg.templates),
    }


def format_runtime_config_summary(summary: dict[str, Any]) -> str:
    ordered_keys = [
        "shop_items",
        "luanwu_shop_items",
        "auction_items",
        "warehouse_techs",
        "forge_equipment",
        "forge_blueprints",
        "forge_decompose_rarities",
        "forge_reforge_rarities",
        "stable_entries",
        "ranch_entries",
        "smithy_entries",
        "guest_growth_rarities",
        "recruitment_rarity_weights",
        "arena_rewards",
        "arena_rank_rules",
        "arena_coop_rank_rules",
        "arena_ladder_tiers",
        "arena_trial_floors",
        "guild_weekly_bosses",
        "trade_listing_durations",
        "guild_tech_rules",
        "virtual_players",
        "virtual_player_raid_tiers",
        "jail_persuasion_methods",
        "map_resource_node_templates",
    ]
    parts = [f"{key}={summary[key]}" for key in ordered_keys if key in summary]
    return ", ".join(parts)
