"""Pure data types, constants, and stateless helpers for arena virtual reserve pool."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from uuid import UUID

from gameplay.models.arena_virtual import ARENA_RESERVE_MEMBER_LEASE_AGE
from gameplay.services.virtual_player_core.contracts import ArenaGrowthObjective
from gameplay.services.virtual_player_core.maintenance import V2MaintenanceError
from gameplay.services.virtual_player_core.maintenance_arena_projection import ArenaSelectedPowerProjectionError
from gameplay.services.virtual_player_core.projection import PRESTIGE_BANDS
from guests.models import GuestRarity

from .virtual_lineups import BotLineupEvaluation, InvalidVirtualLineupSnapshot
from .virtual_reserve_growth_budget import ArenaGrowthBudgetError

ARENA_SLOTS_PER_ROUND = 8
MAX_RESERVE_MEMBER_LEASE_AGE = ARENA_RESERVE_MEMBER_LEASE_AGE
EXHAUSTED_LEASE_GRACE = timedelta(minutes=30)
# Arena replenishment training may advance a guest by up to ten levels in one
# direct, subsidized action.  The formal training quote still clamps the
# actual increment at the guest max level and the candidate event cap.
ARENA_MAX_GUEST_LEVEL_STEP = 10
PRE_FILL_GROWTH_INTERVAL = timedelta(hours=1)
POST_FILL_GROWTH_INTERVAL = timedelta(minutes=15)
PRE_FILL_APPROACHING_MIN_INTERVAL = timedelta(minutes=5)
GROWTH_CLAIM_LEASE = timedelta(minutes=5)
GROWTH_RETRY_MAX_DELAY = timedelta(hours=1)
ARENA_REARM_JITTER_MAX = timedelta(seconds=45)
ARENA_GROWTH_MAX_MEMBERS_PER_DEMAND = 8
RESERVE_LEASE_RESUME_GRACE = GROWTH_RETRY_MAX_DELAY
BUSY_RETRY_INITIAL_DELAY = timedelta(minutes=5)
DEMAND_RETRY_INITIAL = timedelta(minutes=5)
DEMAND_RETRY_MAX = timedelta(hours=1)
_GUEST_RARITY_RANK = {rarity.value: index for index, rarity in enumerate(GuestRarity)}
TRAINING_SUBSIDY_MAX_BAND_DISTANCE = 1
_PRESTIGE_BAND_INDEX = {band: index for index, band in enumerate(PRESTIGE_BANDS)}
_ADMISSION_STALL_EXPLICIT_REASONS = frozenset(
    {
        "arena_cross_band_training_disallowed",
        "arena_strength_envelope_mismatch",
        "arena_strength_segment_mismatch",
        "arena_training_policy_unavailable",
        "global_training_capacity",
        "domain_constraint",
        "insufficient_resource",
        "salary_runway_protected",
        "target_unreachable_by_cap",
        "replacement_budget_exhausted",
    }
)
_GROWTH_BUSINESS_ERROR_REASON = "growth_business_error"
_GROWTH_BUSINESS_ERROR_LEASE_REASON = "growth_business_error_lease_deadline"
_ARENA_GROWTH_MEMBER_BUSINESS_ERRORS = (
    ArenaGrowthBudgetError,
    ArenaSelectedPowerProjectionError,
    InvalidVirtualLineupSnapshot,
    V2MaintenanceError,
)


@dataclass(frozen=True)
class ReserveReplenishmentResult:
    ready_count: int
    training_count: int
    recovered_abandoned: int
    recovered_retired: int
    creation_needed: int
    warm_target_count: int = 0


@dataclass(frozen=True)
class ArenaVirtualGrowthTarget:
    critical_guest_count: int
    preferred_guest_count: int
    minimum_guest_level: int
    recruitment_rarity_cap: str | None
    selected_power_lower_bound: int
    selected_power_upper_bound: int

    @property
    def minimum_guest_count(self) -> int:
        return self.critical_guest_count

    @property
    def guest_rarity_cap(self) -> str | None:
        return self.recruitment_rarity_cap

    def objective(
        self,
        *,
        selected_power_before: int,
        max_guest_level_step: int,
        target_team_power: int,
        lineup_mode: str,
        lineup_event_id: int,
        lineup_max_size: int,
    ) -> ArenaGrowthObjective:
        return ArenaGrowthObjective(
            critical_guest_count=self.critical_guest_count,
            preferred_guest_count=self.preferred_guest_count,
            selected_power_lower_bound=self.selected_power_lower_bound,
            selected_power_upper_bound=self.selected_power_upper_bound,
            selected_power_before=selected_power_before,
            target_team_power=target_team_power,
            lineup_mode=lineup_mode,
            lineup_event_id=lineup_event_id,
            lineup_max_size=lineup_max_size,
            minimum_guest_level=self.minimum_guest_level,
            recruitment_rarity_cap=self.recruitment_rarity_cap,
            max_guest_level_step=max_guest_level_step,
        )


@dataclass(frozen=True, slots=True)
class ArenaVirtualGrowthClaim:
    member_id: int
    demand_id: int
    profile_id: int
    claim_token: UUID
    claimed_at: datetime
    claim_expires_at: datetime
    operation_id: str
    attempt_ordinal: int
    request_digest_schema: int
    control_snapshot_digest: str
    policy_checksum: str
    requested_at: datetime
    demand_version: int
    member_version: int
    power_before: int
    eligible_guest_count_before: int
    target_team_power: int
    lineup_mode: str
    lineup_event_id: int
    lineup_max_size: int
    round_ordinal: int
    action_ordinal_in_round: int
    target: ArenaVirtualGrowthTarget
    slot_attempt_ordinal: int = 1


@dataclass(frozen=True, slots=True)
class _ArenaReachabilityAssessment:
    reachable: bool
    max_selected_power: int | None = None
    reason: str = ""


class ArenaReserveCandidateDisposition(StrEnum):
    """The single candidate classification shared by planning and leasing."""

    READY = "ready"
    TRAINING = "training"
    EXHAUSTED = "exhausted"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class ArenaReserveCandidateAssessment:
    disposition: ArenaReserveCandidateDisposition
    evaluation: BotLineupEvaluation
    roster_target_count: int
    reachability_reason: str = ""
    max_selected_power: int | None = None


class _CandidateLeaseRejected(RuntimeError):
    pass


def _demand_retry_delay(failure_count: int) -> timedelta:
    exponent = min(max(0, int(failure_count) - 1), 6)
    return min(DEMAND_RETRY_MAX, DEMAND_RETRY_INITIAL * (2**exponent))


def _demand_lineup_mode(demand: object) -> str | None:
    if getattr(demand, "tournament_id", None) is not None:
        return "tournament"
    if getattr(demand, "coop_event_id", None) is not None:
        return "coop"
    return None


def _arena_rearm_jitter(*, member_id: int, round_ordinal: int, action_ordinal: int) -> timedelta:
    """Return a stable, bounded positive delay for the next arena round."""

    digest = sha256(f"arena-rearm:{int(member_id)}:{int(round_ordinal)}:{int(action_ordinal)}".encode("utf-8")).digest()
    seconds = int.from_bytes(digest[:4], "big") % (int(ARENA_REARM_JITTER_MAX.total_seconds()) + 1)
    return timedelta(seconds=seconds)


def _admission_stall_reason_is_explicit(reason: str) -> bool:
    normalized = str(reason).strip()
    return bool(
        normalized in _ADMISSION_STALL_EXPLICIT_REASONS
        or normalized.endswith("_cap")
        or normalized.endswith("_cap_reached")
        or normalized.endswith("_cap_retry_limit")
        or normalized.endswith("_round_limit")
    )
