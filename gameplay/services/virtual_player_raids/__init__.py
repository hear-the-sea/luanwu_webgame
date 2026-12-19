"""虚拟玩家主动反制踢馆服务包。"""

from .config import (
    VirtualPlayerPrisonerExecutionConfig,
    VirtualPlayerRaidConfig,
    VirtualPlayerRaidMatchmakingConfig,
    clear_virtual_player_raid_config_cache,
    load_virtual_player_raid_config,
    parse_virtual_player_raid_config,
)
from .executor import process_due_virtual_player_raids, sync_completed_retaliation_plans
from .matchmaking import BotRaidMatch, select_bot_raid_match, simulate_matchup_win_rate
from .personalities import (
    DEFAULT_PERSONALITIES,
    PERSONALITY_KEYS,
    VirtualPlayerPersonalityConfig,
    resolve_bot_personality,
)
from .prisoners import compute_bot_prisoner_execute_at, execute_due_virtual_player_prisoners
from .provocation import (
    ACTIVE_PLAN_STATUSES,
    calculate_provocation_score,
    evaluate_virtual_player_retaliation_for_raid,
    schedule_retaliation_evaluation_after_commit,
)

__all__ = [
    "ACTIVE_PLAN_STATUSES",
    "BotRaidMatch",
    "DEFAULT_PERSONALITIES",
    "PERSONALITY_KEYS",
    "VirtualPlayerPersonalityConfig",
    "VirtualPlayerPrisonerExecutionConfig",
    "VirtualPlayerRaidConfig",
    "VirtualPlayerRaidMatchmakingConfig",
    "calculate_provocation_score",
    "clear_virtual_player_raid_config_cache",
    "compute_bot_prisoner_execute_at",
    "evaluate_virtual_player_retaliation_for_raid",
    "execute_due_virtual_player_prisoners",
    "load_virtual_player_raid_config",
    "parse_virtual_player_raid_config",
    "process_due_virtual_player_raids",
    "resolve_bot_personality",
    "schedule_retaliation_evaluation_after_commit",
    "select_bot_raid_match",
    "simulate_matchup_win_rate",
    "sync_completed_retaliation_plans",
]
