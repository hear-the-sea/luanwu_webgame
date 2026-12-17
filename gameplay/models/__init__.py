"""
gameplay app models.

This module is a package to keep the codebase maintainable: the original monolithic
`gameplay/models.py` was split into multiple focused modules. We re-export the
public model classes/constants here to preserve the historical import style:

    from gameplay.models import Manor, InventoryItem, RaidRun, ...
"""

from .arena import ArenaEntry, ArenaEntryGuest, ArenaExchangeRecord, ArenaMatch, ArenaTournament
from .arena_coop import ArenaCoopContribution, ArenaCoopEntry, ArenaCoopEntryGuest, ArenaCoopEvent
from .arena_fill_service import ArenaFillServiceEpisode, ArenaFillServiceOutcome
from .arena_ladder import (
    ArenaLadderDailyRewardLog,
    ArenaLadderDailySettlement,
    ArenaLadderLineupSlot,
    ArenaLadderMatch,
    ArenaLadderParticipant,
    ArenaLadderSeason,
)
from .arena_ring import ArenaRing, ArenaRingAction, ArenaRingDaily, ArenaRingInspection, ArenaRingMatch, ArenaRingTenure
from .arena_runtime_budget import ArenaRuntimeBudget
from .arena_trial import ArenaTrialAttempt, ArenaTrialCycle, ArenaTrialProgress
from .arena_virtual import ArenaReserveTrainingAssignment, ArenaVirtualDemand, ArenaVirtualReserveMember
from .arena_wheel import ArenaWheelBout, ArenaWheelEntry, ArenaWheelEntryGuest, ArenaWheelEvent
from .bots import (
    BotArenaShortageBaseline,
    BotBackfillDemand,
    BotExternalStrengthReconciliation,
    BotInventoryDailyCounter,
    BotMaintenanceRecovery,
    BotPolicyRelease,
    BotPopulationControl,
    BotPopulationRecomputeDemand,
    BotProfile,
    BotRetaliationPlan,
    BotRuntimeRoutingState,
    BotSafetyMetricEvent,
    BotSafetyMetricWindow,
    BotVirtualPlayerHealth,
    VirtualPlayerGrowthControlPointer,
    VirtualPlayerGrowthControlRun,
    VirtualPlayerGrowthControlSnapshot,
)
from .chat import WorldChatSendAttempt
from .item_effects import ManorResourceProductionBuff, TargetItemEffectCooldown, TemporaryGuestOccupation
from .items import (
    GlobalMailCampaign,
    GlobalMailDelivery,
    InventoryItem,
    ItemTemplate,
    LuanwuShopDailyPurchase,
    Message,
    ResourceEvent,
    UpgradeSpeedupDailyUsage,
)
from .manor import (
    ACTION_POINTS_MAX,
    CITANG_BUILDING_TIME_REDUCTION_PER_LEVEL,
    CITANG_RECRUITMENT_SPEED_BONUS_PER_LEVEL,
    GUEST_CAPACITY_BASE,
    GUEST_CAPACITY_PER_LEVEL,
    PRODUCTION_SPEED_BONUS_PER_LEVEL,
    RETAINER_CAPACITY_BASE,
    RETAINER_CAPACITY_PER_LEVEL,
    SQUAD_SIZE_BASE,
    SQUAD_SIZE_MAX,
    SQUAD_SIZE_PER_LEVEL,
    TRAINING_SPEED_BONUS_PER_LEVEL,
    Building,
    BuildingCategory,
    BuildingType,
    Manor,
    ResourceType,
)
from .missions import (
    MissionExtraAttempt,
    MissionRun,
    MissionTemplate,
    QiannvEnergyLog,
    QiannvProgress,
    QixiMagpieProgress,
    QixiMagpieProgressLog,
)
from .progression import (
    EquipmentProduction,
    HorseProduction,
    LivestockProduction,
    PlayerTechnology,
    PlayerTroop,
    SmeltingProduction,
    TroopBankStorage,
    TroopRecruitment,
    WorkAssignment,
    WorkTemplate,
)
from .pvp import JailInteractionLog, JailPrisoner, OathBond, RaidRun, ScoutCooldown, ScoutRecord
from .resource_nodes import ManorResourceNodeState, MapResourceNode, ResourceNodeOccupation, ResourceNodeSpawnState
from .safety_audit import BotSafetyDecisionAudit
from .season import (
    Season,
    SeasonAction,
    SeasonClaim,
    SeasonExpedition,
    SeasonFaction,
    SeasonIntel,
    SeasonMember,
    SeasonRally,
    SeasonSite,
    SeasonWeek,
)
from .virtual_player_maintenance import (
    BotMaintenanceAttempt,
    BotMaintenanceCompletionEvent,
    BotMaintenanceCycle,
    BotMaintenanceExecution,
)

__all__ = [
    "Season",
    "SeasonMember",
    "SeasonAction",
    "SeasonClaim",
    "SeasonWeek",
    "SeasonFaction",
    "SeasonIntel",
    "SeasonSite",
    "SeasonExpedition",
    "SeasonRally",
    "ArenaRing",
    "ArenaRingTenure",
    "ArenaRingMatch",
    "ArenaRingDaily",
    "ArenaRingAction",
    "ArenaRingInspection",
    "ArenaTrialCycle",
    "ArenaTrialProgress",
    "ArenaTrialAttempt",
    "ArenaLadderSeason",
    "ArenaLadderParticipant",
    "ArenaLadderLineupSlot",
    "ArenaLadderMatch",
    "ArenaLadderDailySettlement",
    "ArenaLadderDailyRewardLog",
    # manor/buildings
    "ResourceType",
    "Manor",
    "BuildingCategory",
    "BuildingType",
    "Building",
    "GUEST_CAPACITY_BASE",
    "GUEST_CAPACITY_PER_LEVEL",
    "RETAINER_CAPACITY_BASE",
    "RETAINER_CAPACITY_PER_LEVEL",
    "SQUAD_SIZE_BASE",
    "SQUAD_SIZE_PER_LEVEL",
    "SQUAD_SIZE_MAX",
    "TRAINING_SPEED_BONUS_PER_LEVEL",
    "PRODUCTION_SPEED_BONUS_PER_LEVEL",
    "CITANG_BUILDING_TIME_REDUCTION_PER_LEVEL",
    "CITANG_RECRUITMENT_SPEED_BONUS_PER_LEVEL",
    "ACTION_POINTS_MAX",
    # items/messages/resources
    "ResourceEvent",
    "ItemTemplate",
    "InventoryItem",
    "TargetItemEffectCooldown",
    "TemporaryGuestOccupation",
    "ManorResourceProductionBuff",
    "Message",
    "GlobalMailCampaign",
    "GlobalMailDelivery",
    "LuanwuShopDailyPurchase",
    "UpgradeSpeedupDailyUsage",
    # arena
    "ArenaTournament",
    "ArenaEntry",
    "ArenaEntryGuest",
    "ArenaMatch",
    "ArenaExchangeRecord",
    "ArenaCoopEvent",
    "ArenaCoopEntry",
    "ArenaCoopEntryGuest",
    "ArenaCoopContribution",
    "ArenaWheelEvent",
    "ArenaWheelEntry",
    "ArenaWheelEntryGuest",
    "ArenaWheelBout",
    "ArenaVirtualDemand",
    "ArenaFillServiceEpisode",
    "ArenaFillServiceOutcome",
    "ArenaRuntimeBudget",
    "ArenaVirtualReserveMember",
    "ArenaReserveTrainingAssignment",
    # bots
    "BotArenaShortageBaseline",
    "BotBackfillDemand",
    "BotExternalStrengthReconciliation",
    "BotInventoryDailyCounter",
    "BotMaintenanceExecution",
    "BotMaintenanceAttempt",
    "BotMaintenanceCycle",
    "BotMaintenanceCompletionEvent",
    "BotMaintenanceRecovery",
    "VirtualPlayerGrowthControlSnapshot",
    "VirtualPlayerGrowthControlRun",
    "VirtualPlayerGrowthControlPointer",
    "BotPolicyRelease",
    "BotPopulationControl",
    "BotPopulationRecomputeDemand",
    "BotProfile",
    "BotRetaliationPlan",
    "BotRuntimeRoutingState",
    "BotSafetyMetricEvent",
    "BotSafetyMetricWindow",
    "BotSafetyDecisionAudit",
    "BotVirtualPlayerHealth",
    # chat
    "WorldChatSendAttempt",
    # missions
    "MissionTemplate",
    "MissionRun",
    "MissionExtraAttempt",
    "QiannvProgress",
    "QiannvEnergyLog",
    "QixiMagpieProgress",
    "QixiMagpieProgressLog",
    # progression/work/production
    "PlayerTechnology",
    "WorkTemplate",
    "WorkAssignment",
    "PlayerTroop",
    "TroopBankStorage",
    "HorseProduction",
    "LivestockProduction",
    "SmeltingProduction",
    "EquipmentProduction",
    "TroopRecruitment",
    # pvp/raid/jail/oath
    "ScoutRecord",
    "ScoutCooldown",
    "RaidRun",
    "OathBond",
    "JailPrisoner",
    "JailInteractionLog",
    # map resource nodes
    "ResourceNodeSpawnState",
    "MapResourceNode",
    "ResourceNodeOccupation",
    "ManorResourceNodeState",
]
