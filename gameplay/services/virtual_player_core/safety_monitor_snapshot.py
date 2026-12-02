"""虚拟玩家安全监控窗口快照构造与到期定稿模块。"""

from __future__ import annotations

import logging
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, TypeVar

from django.conf import settings
from django.utils import timezone

from gameplay.models import BotSafetyMetricEvent, BotSafetyMetricWindow
from gameplay.services import runtime_configs

from . import safety_baselines
from .database_clock import database_utc_now as _database_utc_now
from .safety_metrics import (
    ARENA_SHORTAGE_METRIC,
    DISTRIBUTION_BREACH_METRIC,
    DUPLICATE_OR_PARTIAL_COMMIT_METRIC,
    ECONOMY_CAP_BREACH_METRIC,
    H01_CALLBACK_ATTEMPT_METRIC,
    HARD_CONSTRAINT_METRIC,
    MAINTENANCE_ATTEMPT_METRIC,
    PERFORMANCE_BREACH_METRIC,
    REQUIRED_HEARTBEAT_STREAMS,
    SAFETY_HEARTBEAT_METRIC,
    MaintenanceAttemptResult,
)
from .safety_provider import (
    HARD_VIOLATION_METRIC_NAME,
    SAFETY_WINDOW_GRACE,
    SafetyMetricEventRecord,
    SafetyMetricWindowAggregationInput,
    SafetyMetricWindowFinalizeResult,
    aggregate_and_finalize_safety_metric_window,
)

SAFETY_MONITOR_LOGGER_NAME = "gameplay.services.virtual_player_core.safety_monitor"
logger = logging.getLogger(SAFETY_MONITOR_LOGGER_NAME)
_SafetyHookValue = TypeVar("_SafetyHookValue")


def resolve_safety_monitor_hook(name: str, default: _SafetyHookValue) -> _SafetyHookValue:
    """Resolve optional test monkeypatch overrides registered on the safety_monitor facade."""
    facade = sys.modules.get("gameplay.services.virtual_player_core.safety_monitor")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


SAFETY_SNAPSHOT_SCHEMA_VERSION_V1: Final = 1
SAFETY_SNAPSHOT_SCHEMA_VERSION_V2: Final = 2
SAFETY_SNAPSHOT_SCHEMA_VERSION: Final = 3
SUPPORTED_SAFETY_SNAPSHOT_SCHEMA_VERSIONS: Final = (
    SAFETY_SNAPSHOT_SCHEMA_VERSION_V1,
    SAFETY_SNAPSHOT_SCHEMA_VERSION_V2,
    SAFETY_SNAPSHOT_SCHEMA_VERSION,
)
HEARTBEAT_MAX_GAP: Final = timedelta(seconds=300)
MAINTENANCE_FAILURE_RATE_THRESHOLD: Final = Decimal("0.01")
H01_DEGRADED_RATE_THRESHOLD: Final = Decimal("0.001")
ARENA_SHORTAGE_INCREASE_THRESHOLD: Final = Decimal("0.02")
DEFAULT_WINDOW_LIMIT: Final = 100
DEFAULT_MAX_CAS_ATTEMPTS: Final = 3

_MAINTENANCE_FAILURE_WINDOWS = 2
_H01_DEGRADED_WINDOWS = 1
_PERFORMANCE_BREACH_WINDOWS = 3
_DISTRIBUTION_BREACH_WINDOWS = 2
_MAX_HISTORY_WINDOWS = (
    max(
        _MAINTENANCE_FAILURE_WINDOWS,
        _H01_DEGRADED_WINDOWS,
        _PERFORMANCE_BREACH_WINDOWS,
        _DISTRIBUTION_BREACH_WINDOWS,
    )
    - 1
)


class SafetyMonitorError(RuntimeError):
    pass


class InvalidSafetySnapshotError(SafetyMonitorError):
    pass


class SafetyDecisionConflictExhausted(SafetyMonitorError):
    pass


@dataclass(frozen=True, slots=True)
class SafetyWindowDecision:
    window_id: str
    window_kind: str
    window_start_at: datetime
    window_end_at: datetime
    should_pause: bool
    pause_reasons: tuple[str, ...]
    warning_reasons: tuple[str, ...] = ()

    @property
    def pause_reason(self) -> str:
        return ",".join(self.pause_reasons)


@dataclass(frozen=True, slots=True)
class SafetyMonitorRunResult:
    decisions: tuple[SafetyWindowDecision, ...]
    routing_results: tuple[runtime_configs.SafetyRoutingDecisionResult, ...]
    cas_conflicts: int

    @property
    def consumed_count(self) -> int:
        return sum(result.consumed for result in self.routing_results)

    @property
    def paused(self) -> bool:
        return any(result.paused for result in self.routing_results)


@dataclass(frozen=True, slots=True)
class SafetyMonitorCycleResult:
    finalized_windows: tuple[SafetyMetricWindowFinalizeResult, ...]
    monitor: SafetyMonitorRunResult


@dataclass(frozen=True, slots=True)
class _Scope:
    policy_version: str
    reference_snapshot_version: str
    prestige_band: str

    def label(self) -> str:
        return f"{self.policy_version}:" f"{self.reference_snapshot_version}:" f"{self.prestige_band}"


@dataclass(frozen=True, slots=True)
class _ArenaScope:
    kind: str
    prestige_band: str

    def label(self) -> str:
        return f"{self.kind}:{self.prestige_band}"


@dataclass(frozen=True, slots=True)
class _ArenaRatioFacts:
    ratio: Decimal
    sample_count: int
    real_entry_count_min: int | None = None
    reserve_ready_count_min: int | None = None
    reserve_training_count_max: int | None = None

    @property
    def is_cold_start(self) -> bool:
        return self.real_entry_count_min is not None and self.real_entry_count_min <= int(
            settings.ARENA_SHORTAGE_COLD_START_MAX_REAL_ENTRIES
        )


@dataclass(frozen=True, slots=True)
class _ArenaBaselineFacts:
    ratio: Decimal
    source: str
    expires_at: datetime | None = None
    max_real_entry_count: int | None = None


@dataclass(frozen=True, slots=True)
class _WindowFacts:
    window: BotSafetyMetricWindow
    metrics: Mapping[str, Decimal]
    incomplete_heartbeat_streams: tuple[str, ...]
    aggregation_errors: tuple[str, ...]
    distribution_breaches: frozenset[_Scope]
    arena_ratios: Mapping[_ArenaScope, _ArenaRatioFacts]
    arena_baselines: Mapping[_ArenaScope, _ArenaBaselineFacts]


def _aware_utc(value: datetime, *, field: str) -> datetime:
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise SafetyMonitorError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _window_duration(window_kind: str) -> timedelta:
    if window_kind == BotSafetyMetricWindow.Kind.HOURLY:
        return timedelta(hours=1)
    if window_kind == BotSafetyMetricWindow.Kind.DAILY:
        return timedelta(days=1)
    raise SafetyMonitorError("window_kind must be hourly or daily")


def _validate_limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
        raise SafetyMonitorError("limit must be an integer between 1 and 1000")
    return value


def _snapshot_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _canonical_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _event_base_id(event_id: str, suffix: str) -> str:
    marker = f":{suffix}"
    return event_id[: -len(marker)] if event_id.endswith(marker) else event_id


def _scope_from_dimensions(
    dimensions: Mapping[str, Any],
) -> _Scope | None:
    policy_version = dimensions.get("policy_version")
    reference_snapshot_version = dimensions.get("reference_snapshot_version")
    prestige_band = dimensions.get("prestige_band")
    if not isinstance(policy_version, str) or not policy_version:
        return None
    if not isinstance(reference_snapshot_version, str) or not reference_snapshot_version:
        return None
    if not isinstance(prestige_band, str) or not prestige_band:
        return None
    return _Scope(
        policy_version=policy_version,
        reference_snapshot_version=reference_snapshot_version,
        prestige_band=prestige_band,
    )


def _arena_scope_from_dimensions(
    dimensions: Mapping[str, Any],
) -> _ArenaScope | None:
    kind = dimensions.get("kind")
    prestige_band = dimensions.get("prestige_band")
    if not isinstance(kind, str) or not kind:
        return None
    if not isinstance(prestige_band, str) or not prestige_band:
        return None
    return _ArenaScope(kind=kind, prestige_band=prestige_band)


def _heartbeat_snapshot(
    timestamps_by_stream: Mapping[str, Sequence[datetime]],
    *,
    window_start_at: datetime,
    window_end_at: datetime,
) -> dict[str, Any]:
    streams: dict[str, dict[str, Any]] = {}
    incomplete: list[str] = []
    max_gap_seconds = int(HEARTBEAT_MAX_GAP.total_seconds())
    for stream in REQUIRED_HEARTBEAT_STREAMS:
        timestamps = sorted(set(timestamps_by_stream.get(stream, ())))
        if not timestamps:
            streams[stream] = {
                "complete": False,
                "count": 0,
                "first_at": None,
                "last_at": None,
                "max_gap_seconds": None,
                "reason": "missing",
            }
            incomplete.append(stream)
            continue

        boundary_and_internal_gaps = [
            timestamps[0] - window_start_at,
            window_end_at - timestamps[-1],
            *(current - previous for previous, current in zip(timestamps, timestamps[1:])),
        ]
        observed_max_gap = max(boundary_and_internal_gaps)
        complete = (
            timestamps[0] >= window_start_at
            and timestamps[-1] < window_end_at
            and all(gap >= timedelta(0) for gap in boundary_and_internal_gaps)
            and observed_max_gap <= HEARTBEAT_MAX_GAP
        )
        reason = "" if complete else "gap_exceeded"
        streams[stream] = {
            "complete": complete,
            "count": len(timestamps),
            "first_at": _canonical_timestamp(timestamps[0]),
            "last_at": _canonical_timestamp(timestamps[-1]),
            "max_gap_seconds": int(observed_max_gap.total_seconds()),
            "reason": reason,
        }
        if not complete:
            incomplete.append(stream)

    return {
        "complete": not incomplete,
        "expected_interval_seconds": 60,
        "max_allowed_gap_seconds": max_gap_seconds,
        "incomplete_streams": incomplete,
        "streams": streams,
    }


def _load_events(
    *,
    window_start_at: datetime,
    window_end_at: datetime,
) -> tuple[SafetyMetricEventRecord, ...]:
    rows = BotSafetyMetricEvent.objects.filter(
        occurred_at__gte=window_start_at,
        occurred_at__lt=window_end_at,
    ).order_by("occurred_at", "event_id")
    return tuple(
        SafetyMetricEventRecord(
            event_id=row.event_id,
            metric_name=row.metric_name,
            occurred_at=row.occurred_at.astimezone(UTC),
            dimensions=row.dimensions if isinstance(row.dimensions, Mapping) else {},
            value=Decimal(row.value),
        )
        for row in rows
    )


def build_safety_window_snapshot(
    *,
    window_kind: str,
    window_start_at: datetime,
    _events: Sequence[SafetyMetricEventRecord] | None = None,
    _arena_baselines: Sequence[safety_baselines.ArenaShortageBaselineSnapshot] = (),
) -> dict[str, Any]:
    """Aggregate one fixed UTC window without mutating provider state."""

    duration = _window_duration(window_kind)
    start_at = _aware_utc(window_start_at, field="window_start_at")
    if window_kind == BotSafetyMetricWindow.Kind.HOURLY:
        aligned = start_at.replace(minute=0, second=0, microsecond=0)
    else:
        aligned = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
    if aligned != start_at:
        raise SafetyMonitorError("window_start_at must align to its fixed UTC boundary")
    end_at = start_at + duration
    events = _load_events(window_start_at=start_at, window_end_at=end_at) if _events is None else tuple(_events)

    metrics: defaultdict[str, Decimal] = defaultdict(Decimal)
    heartbeat_timestamps: dict[str, list[datetime]] = defaultdict(list)
    maintenance_started: dict[str, Decimal] = defaultdict(Decimal)
    maintenance_terminal: dict[str, Decimal] = defaultdict(Decimal)
    distribution_breaches: dict[_Scope, Decimal] = defaultdict(Decimal)
    arena_ratios: dict[_ArenaScope, list[tuple[Decimal, dict[str, int]]]] = defaultdict(list)
    aggregation_errors: set[str] = set()

    for event in events:
        if event.value < 0:
            aggregation_errors.add(f"negative_metric:{event.metric_name}")
            continue
        dimensions = event.dimensions
        if event.metric_name == SAFETY_HEARTBEAT_METRIC:
            stream = dimensions.get("stream")
            if not isinstance(stream, str) or stream not in REQUIRED_HEARTBEAT_STREAMS:
                aggregation_errors.add("invalid_heartbeat_stream")
                continue
            heartbeat_timestamps[stream].append(event.occurred_at)
        elif event.metric_name in {
            HARD_CONSTRAINT_METRIC,
            HARD_VIOLATION_METRIC_NAME,
        }:
            if event.metric_name == HARD_VIOLATION_METRIC_NAME:
                reason = dimensions.get("reason")
                normalized_reason = reason if isinstance(reason, str) and reason else "unknown"
                aggregation_errors.add(f"safety_provider_violation:{normalized_reason}")
            elif dimensions.get("reason") == "safety_metric_write_failed":
                aggregation_errors.add("safety_metric_write_failed")
            else:
                metrics["hard_constraint_violation_count"] += event.value
        elif event.metric_name == ECONOMY_CAP_BREACH_METRIC:
            metrics["economy_cap_breach_count"] += event.value
        elif event.metric_name == DUPLICATE_OR_PARTIAL_COMMIT_METRIC:
            metrics["duplicate_or_partial_commit_count"] += event.value
        elif event.metric_name == PERFORMANCE_BREACH_METRIC:
            metrics["performance_breach_count"] += event.value
        elif event.metric_name == DISTRIBUTION_BREACH_METRIC:
            distribution_scope = _scope_from_dimensions(dimensions)
            if distribution_scope is None:
                aggregation_errors.add("invalid_distribution_scope")
            else:
                distribution_breaches[distribution_scope] += event.value
        elif event.metric_name == ARENA_SHORTAGE_METRIC:
            arena_scope = _arena_scope_from_dimensions(dimensions)
            if arena_scope is None or event.value > 1:
                aggregation_errors.add("invalid_arena_shortage_ratio")
            else:
                context: dict[str, int] = {}
                invalid_context = False
                for field in (
                    "real_entry_count",
                    "virtual_entry_count",
                    "reserve_ready_count",
                    "reserve_training_count",
                ):
                    value = dimensions.get(field)
                    if value is None:
                        continue
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        invalid_context = True
                        break
                    context[field] = value
                if invalid_context:
                    aggregation_errors.add("invalid_arena_population_context")
                else:
                    arena_ratios[arena_scope].append((event.value, context))
        elif event.metric_name == MAINTENANCE_ATTEMPT_METRIC:
            result = dimensions.get("result")
            if result == MaintenanceAttemptResult.STARTED:
                maintenance_started[_event_base_id(event.event_id, "started")] += event.value
            elif result in {
                MaintenanceAttemptResult.APPLIED,
                MaintenanceAttemptResult.NO_ACTION,
                MaintenanceAttemptResult.FAILED,
                MaintenanceAttemptResult.BUSY,
                MaintenanceAttemptResult.PAUSED,
                MaintenanceAttemptResult.INELIGIBLE,
                MaintenanceAttemptResult.COMMIT_UNCERTAIN,
            }:
                base_id = _event_base_id(event.event_id, "terminal")
                maintenance_terminal[base_id] += event.value
                if result in {
                    MaintenanceAttemptResult.APPLIED,
                    MaintenanceAttemptResult.NO_ACTION,
                    MaintenanceAttemptResult.FAILED,
                }:
                    metrics["maintenance_eligible_attempt_count"] += event.value
                if result == MaintenanceAttemptResult.FAILED:
                    metrics["maintenance_failure_count"] += event.value
                if result == MaintenanceAttemptResult.COMMIT_UNCERTAIN:
                    metrics["duplicate_or_partial_commit_count"] += event.value
            else:
                aggregation_errors.add("invalid_maintenance_attempt_result")
        elif event.metric_name == H01_CALLBACK_ATTEMPT_METRIC:
            result = dimensions.get("result")
            if result == "all":
                metrics["h01_post_commit_attempt_count"] += event.value
            elif result == "degraded":
                metrics["h01_post_commit_attempt_degraded_count"] += event.value
            else:
                aggregation_errors.add("invalid_h01_callback_result")

    for base_id, started_count in maintenance_started.items():
        terminal_count = maintenance_terminal.get(base_id, Decimal(0))
        if terminal_count < started_count:
            metrics["duplicate_or_partial_commit_count"] += started_count - terminal_count
    for base_id, terminal_count in maintenance_terminal.items():
        if base_id not in maintenance_started:
            metrics["duplicate_or_partial_commit_count"] += terminal_count

    metric_names = (
        "hard_constraint_violation_count",
        "economy_cap_breach_count",
        "duplicate_or_partial_commit_count",
        "maintenance_failure_count",
        "maintenance_eligible_attempt_count",
        "h01_post_commit_attempt_degraded_count",
        "h01_post_commit_attempt_count",
        "performance_breach_count",
    )
    metric_snapshot: dict[str, int | float | None] = {name: _snapshot_number(metrics[name]) for name in metric_names}
    maintenance_denominator = metrics["maintenance_eligible_attempt_count"]
    h01_denominator = metrics["h01_post_commit_attempt_count"]
    metric_snapshot["maintenance_failure_rate"] = (
        None if maintenance_denominator == 0 else float(metrics["maintenance_failure_count"] / maintenance_denominator)
    )
    metric_snapshot["h01_post_commit_attempt_degraded_rate"] = (
        None if h01_denominator == 0 else float(metrics["h01_post_commit_attempt_degraded_count"] / h01_denominator)
    )

    scoped_distribution = [
        {
            "policy_version": scope.policy_version,
            "reference_snapshot_version": scope.reference_snapshot_version,
            "prestige_band": scope.prestige_band,
            "breach_count": _snapshot_number(count),
        }
        for scope, count in sorted(distribution_breaches.items(), key=lambda item: item[0].label())
    ]
    sorted_arena = sorted(arena_ratios.items(), key=lambda item: item[0].label())
    scoped_arena = [
        {
            "kind": scope.kind,
            "prestige_band": scope.prestige_band,
            "sample_count": len(observations),
            "current_ratio_max": _snapshot_number(max(ratio for ratio, _context in observations)),
        }
        for scope, observations in sorted_arena
    ]
    for item, (_scope, observations) in zip(scoped_arena, sorted_arena):
        context_values = [context for _ratio, context in observations]
        if context_values and all("real_entry_count" in context for context in context_values):
            item["real_entry_count_min"] = min(context["real_entry_count"] for context in context_values)
        if context_values and all("reserve_ready_count" in context for context in context_values):
            item["reserve_ready_count_min"] = min(context["reserve_ready_count"] for context in context_values)
        if context_values and all("reserve_training_count" in context for context in context_values):
            item["reserve_training_count_max"] = max(context["reserve_training_count"] for context in context_values)
    frozen_arena_baselines = [
        {
            "kind": baseline.mode,
            "prestige_band": baseline.prestige_band,
            "baseline_ratio": _snapshot_number(baseline.baseline_ratio),
            "frozen_at": _canonical_timestamp(baseline.frozen_at),
            "evidence_id": baseline.evidence_id,
            "evidence_checksum": baseline.evidence_checksum,
            "payload_digest": baseline.payload_digest,
            "source": baseline.source,
            "expires_at": (_canonical_timestamp(baseline.expires_at) if baseline.expires_at is not None else None),
            "max_real_entry_count": baseline.max_real_entry_count,
        }
        for baseline in sorted(
            _arena_baselines,
            key=lambda item: (item.mode, item.prestige_band),
        )
    ]
    return {
        "schema_version": SAFETY_SNAPSHOT_SCHEMA_VERSION,
        "window_kind": window_kind,
        "window_start_at": _canonical_timestamp(start_at),
        "window_end_at": _canonical_timestamp(end_at),
        "event_count": len(events),
        "metrics": metric_snapshot,
        "heartbeat": _heartbeat_snapshot(
            heartbeat_timestamps,
            window_start_at=start_at,
            window_end_at=end_at,
        ),
        "aggregation_errors": sorted(aggregation_errors),
        "scoped_distribution_breaches": scoped_distribution,
        "scoped_arena_shortage_ratios": scoped_arena,
        "arena_shortage_baselines": frozen_arena_baselines,
    }


def _build_provider_snapshot(
    aggregation: SafetyMetricWindowAggregationInput,
) -> Mapping[str, Any]:
    baselines = safety_baselines.lock_frozen_arena_shortage_baselines()
    return build_safety_window_snapshot(
        window_kind=aggregation.window_kind,
        window_start_at=aggregation.window_start_at,
        _events=aggregation.events,
        _arena_baselines=baselines,
    )


def finalize_due_safety_windows(
    *,
    now: datetime | None = None,
    limit: int = DEFAULT_WINDOW_LIMIT,
) -> tuple[SafetyMetricWindowFinalizeResult, ...]:
    """Aggregate and freeze open windows whose provider grace has elapsed."""

    resolved_limit = _validate_limit(limit)
    resolved_now = _aware_utc(
        resolve_safety_monitor_hook("_database_utc_now", _database_utc_now)() if now is None else now,
        field="now",
    )
    due_before = resolved_now - SAFETY_WINDOW_GRACE
    windows = tuple(
        BotSafetyMetricWindow.objects.filter(
            finalized_at__isnull=True,
            window_end_at__lte=due_before,
        ).order_by(
            "window_end_at", "kind", "window_id"
        )[:resolved_limit]
    )
    snapshot_builder = resolve_safety_monitor_hook("_build_provider_snapshot", _build_provider_snapshot)
    results: list[SafetyMetricWindowFinalizeResult] = []
    for window in windows:
        results.append(
            aggregate_and_finalize_safety_metric_window(
                window_kind=window.kind,
                window_start_at=window.window_start_at,
                snapshot_builder=snapshot_builder,
                finalized_at=resolved_now,
            )
        )
    return tuple(results)
