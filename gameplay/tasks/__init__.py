"""
Gameplay tasks package.

This package contains all Celery tasks for the gameplay module, organized by domain:
- missions: Mission completion tasks
- buildings: Building upgrade tasks
- technology: Technology upgrade tasks
- production: All production tasks (horse, livestock, smelting, equipment, work)
- recruitment: Troop recruitment tasks
- pvp: Raid and scout tasks
- maintenance: Data cleanup, prisoner loyalty decay, and jail expiration tasks
- global_mail: Global mail backfill tasks
"""

from __future__ import annotations

# Arena
from gameplay.tasks.arena import (
    collect_arena_fill_service_outcomes,
    grow_arena_virtual_reserves,
    reconcile_arena_virtual_reserve,
    retry_arena_shortage_metric,
    scan_arena_coop_events,
    scan_arena_rings,
    scan_arena_tournaments,
    scan_arena_virtual_reserves,
    settle_arena_ladder_daily_task,
    settle_arena_ladder_seasons_task,
    settle_arena_trial_cycles_task,
    sync_arena_ladder_virtual_players_task,
    wake_active_arena_demands_for_population_region_task,
)

# Buildings
from gameplay.tasks.buildings import complete_building_upgrade, scan_building_upgrades

# Global mail
from gameplay.tasks.global_mail import backfill_global_mail_campaign_task, enqueue_global_mail_backfill

# Maintenance
from gameplay.tasks.maintenance import (
    cleanup_expired_jail_prisoners_task,
    cleanup_old_data_task,
    decay_prisoner_loyalty_task,
)

# Missions
from gameplay.tasks.missions import complete_mission_task, scan_due_missions

# Production (horse, livestock, smelting, equipment, work)
from gameplay.tasks.production import (
    complete_equipment_forging,
    complete_horse_production,
    complete_livestock_production,
    complete_smelting_production,
    complete_work_assignments_task,
    scan_equipment_forgings,
    scan_horse_productions,
    scan_livestock_productions,
    scan_smelting_productions,
)

# PvP (raid, scout)
from gameplay.tasks.pvp import (
    complete_raid_task,
    complete_scout_return_task,
    complete_scout_task,
    process_raid_battle_task,
    scan_raid_runs,
    scan_scout_records,
)

# Recruitment
from gameplay.tasks.recruitment import complete_troop_recruitment, scan_troop_recruitments

# Map resource nodes
from gameplay.tasks.resource_nodes import (
    complete_resource_node_occupation_task,
    finalize_resource_node_return_task,
    process_resource_node_arrival_task,
    recalculate_resource_node_occupation_task,
    scan_resource_node_activities_task,
    sync_map_resource_nodes_task,
)

# Resources
from gameplay.tasks.resources import sync_resource_production_task
from gameplay.tasks.season import advance_season_expedition_task, settle_seasons_task

# Technology
from gameplay.tasks.technology import complete_technology_upgrade, scan_technology_upgrades

# Virtual players
from gameplay.tasks.virtual_players import (
    aggregate_virtual_player_safety_task,
    cleanup_virtual_player_jail_task,
    cleanup_virtual_player_safety_metrics_task,
    execute_due_virtual_player_prisoners_task,
    heartbeat_virtual_player_arena_shortage_emitter_task,
    heartbeat_virtual_player_h01_callback_attempt_emitter_task,
    heartbeat_virtual_player_maintenance_attempt_emitter_task,
    monitor_virtual_player_safety_task,
    plan_virtual_players_task,
    probe_virtual_player_quarantines_task,
    process_virtual_player_raids_task,
    reconcile_external_strength_reconciliation_task,
    reconcile_virtual_player_maintenance_completion_task,
    reconcile_virtual_player_population_cell_task,
    roll_virtual_players_task,
    scan_external_strength_reconciliations_task,
    scan_virtual_player_growth_control_task,
    scan_virtual_player_maintenance_task,
    scan_virtual_player_population_demands_task,
)

# World chat
from gameplay.tasks.world_chat import (
    publish_world_chat_attempt_task,
    refund_world_chat_attempt_task,
    scan_world_chat_attempts_task,
)

__all__ = [
    "settle_seasons_task",
    "advance_season_expedition_task",
    # Missions
    "complete_mission_task",
    "scan_due_missions",
    # Buildings
    "complete_building_upgrade",
    "scan_building_upgrades",
    # Arena
    "scan_arena_coop_events",
    "scan_arena_rings",
    "scan_arena_tournaments",
    "settle_arena_ladder_daily_task",
    "settle_arena_ladder_seasons_task",
    "settle_arena_trial_cycles_task",
    "sync_arena_ladder_virtual_players_task",
    "reconcile_arena_virtual_reserve",
    "wake_active_arena_demands_for_population_region_task",
    "retry_arena_shortage_metric",
    "scan_arena_virtual_reserves",
    "grow_arena_virtual_reserves",
    "collect_arena_fill_service_outcomes",
    # Global mail
    "backfill_global_mail_campaign_task",
    "enqueue_global_mail_backfill",
    # Technology
    "complete_technology_upgrade",
    "scan_technology_upgrades",
    # Production
    "complete_horse_production",
    "scan_horse_productions",
    "complete_livestock_production",
    "scan_livestock_productions",
    "complete_smelting_production",
    "scan_smelting_productions",
    "complete_equipment_forging",
    "scan_equipment_forgings",
    "complete_work_assignments_task",
    # Resources
    "sync_resource_production_task",
    # Recruitment
    "complete_troop_recruitment",
    "scan_troop_recruitments",
    # PvP
    "complete_scout_task",
    "complete_scout_return_task",
    "scan_scout_records",
    "process_raid_battle_task",
    "complete_raid_task",
    "scan_raid_runs",
    # Map resource nodes
    "process_resource_node_arrival_task",
    "complete_resource_node_occupation_task",
    "recalculate_resource_node_occupation_task",
    "finalize_resource_node_return_task",
    "scan_resource_node_activities_task",
    "sync_map_resource_nodes_task",
    # Maintenance
    "cleanup_old_data_task",
    "decay_prisoner_loyalty_task",
    "cleanup_expired_jail_prisoners_task",
    # Virtual players
    "plan_virtual_players_task",
    "aggregate_virtual_player_safety_task",
    "cleanup_virtual_player_jail_task",
    "cleanup_virtual_player_safety_metrics_task",
    "execute_due_virtual_player_prisoners_task",
    "heartbeat_virtual_player_arena_shortage_emitter_task",
    "heartbeat_virtual_player_h01_callback_attempt_emitter_task",
    "heartbeat_virtual_player_maintenance_attempt_emitter_task",
    "monitor_virtual_player_safety_task",
    "probe_virtual_player_quarantines_task",
    "process_virtual_player_raids_task",
    "reconcile_external_strength_reconciliation_task",
    "reconcile_virtual_player_maintenance_completion_task",
    "reconcile_virtual_player_population_cell_task",
    "roll_virtual_players_task",
    "scan_external_strength_reconciliations_task",
    "scan_virtual_player_maintenance_task",
    "scan_virtual_player_growth_control_task",
    "scan_virtual_player_population_demands_task",
    # World chat
    "publish_world_chat_attempt_task",
    "refund_world_chat_attempt_task",
    "scan_world_chat_attempts_task",
]
