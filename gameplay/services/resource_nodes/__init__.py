"""大地图野外资源点领域服务公开入口。"""

from .commands import (
    complete_resource_node_occupation,
    deploy_to_resource_node,
    finalize_resource_node_return,
    process_hermit_node_ticks,
    process_resource_node_arrival,
    recalculate_resource_node_occupation,
    recall_resource_node_occupation,
    refresh_resource_node_activities,
    retreat_resource_node_march,
)
from .config import clear_resource_node_config_cache, get_resource_node_config, load_resource_node_config
from .queries import get_manor_resource_node_summary, get_resource_node_deploy_context, list_resource_nodes
from .spawning import compute_target_tier_counts, count_active_human_manors, sync_map_resource_nodes
from .yield_math import (
    build_initial_pool_from_hourly_yield,
    calculate_gathering_multiplier_bp,
    compute_estimated_deplete_seconds,
    compute_resource_node_hold_seconds,
    compute_resource_node_travel_seconds,
    estimate_deplete_hours,
    settle_pool_extraction,
    split_robbery_yield,
)

__all__ = [
    "build_initial_pool_from_hourly_yield",
    "calculate_gathering_multiplier_bp",
    "clear_resource_node_config_cache",
    "complete_resource_node_occupation",
    "compute_estimated_deplete_seconds",
    "compute_resource_node_hold_seconds",
    "compute_resource_node_travel_seconds",
    "compute_target_tier_counts",
    "count_active_human_manors",
    "deploy_to_resource_node",
    "estimate_deplete_hours",
    "finalize_resource_node_return",
    "get_manor_resource_node_summary",
    "get_resource_node_config",
    "get_resource_node_deploy_context",
    "list_resource_nodes",
    "load_resource_node_config",
    "process_hermit_node_ticks",
    "process_resource_node_arrival",
    "recalculate_resource_node_occupation",
    "recall_resource_node_occupation",
    "refresh_resource_node_activities",
    "retreat_resource_node_march",
    "settle_pool_extraction",
    "split_robbery_yield",
    "sync_map_resource_nodes",
]
