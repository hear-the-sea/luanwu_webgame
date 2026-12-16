"""虚拟玩家安全监控窗口解析、竞技场基线引导与判决评估模块。"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Final

from django.conf import settings
from django.utils import timezone

from gameplay.models import BotSafetyDecisionAudit, BotSafetyMetricEvent, BotSafetyMetricWindow
from gameplay.services import runtime_configs

from . import safety_baselines
from .config import MaintenanceMode
from .database_clock import database_utc_now as _database_utc_now
from .random_context import canonical_json_bytes
from .safety_metrics import REQUIRED_HEARTBEAT_STREAMS, SAFETY_HEARTBEAT_METRIC
from .safety_monitor_snapshot import (
    _DISTRIBUTION_BREACH_WINDOWS,
    _H01_DEGRADED_WINDOWS,
    _MAINTENANCE_FAILURE_WINDOWS,
    _PERFORMANCE_BREACH_WINDOWS,
    ARENA_SHORTAGE_INCREASE_THRESHOLD,
    H01_DEGRADED_RATE_THRESHOLD,
    HEARTBEAT_MAX_GAP,
    MAINTENANCE_FAILURE_RATE_THRESHOLD,
    SAFETY_MONITOR_LOGGER_NAME,
    SAFETY_SNAPSHOT_SCHEMA_VERSION_V1,
    SUPPORTED_SAFETY_SNAPSHOT_SCHEMA_VERSIONS,
    InvalidSafetySnapshotError,
    SafetyMonitorError,
    SafetyWindowDecision,
    _arena_scope_from_dimensions,
    _ArenaBaselineFacts,
    _ArenaRatioFacts,
    _ArenaScope,
    _aware_utc,
    _Scope,
    _scope_from_dimensions,
    _window_duration,
    _WindowFacts,
    resolve_safety_monitor_hook,
)
from .safety_policy import classify_reasons, safety_policy_mode
from .safety_provider import SAFETY_WINDOW_GRACE, safety_snapshot_digest_matches

logger = logging.getLogger(SAFETY_MONITOR_LOGGER_NAME)


def _snapshot_decimal(value: object, *, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise InvalidSafetySnapshotError(f"{field} must be numeric")
    try:
        normalized = Decimal(str(value))
    except InvalidOperation as exc:
        raise InvalidSafetySnapshotError(f"{field} must be numeric") from exc
    if not normalized.is_finite() or normalized < 0:
        raise InvalidSafetySnapshotError(f"{field} must be finite and non-negative")
    return normalized


def _snapshot_datetime(value: object, *, field: str) -> datetime:
    if not isinstance(value, str):
        raise InvalidSafetySnapshotError(f"{field} must be a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidSafetySnapshotError(f"{field} must be a UTC timestamp") from exc
    if timezone.is_naive(parsed):
        raise InvalidSafetySnapshotError(f"{field} must be a UTC timestamp")
    return parsed.astimezone(UTC)


def _parse_scope_list(value: object) -> frozenset[_Scope]:
    if not isinstance(value, list):
        raise InvalidSafetySnapshotError("scoped_distribution_breaches must be a list")
    scopes: set[_Scope] = set()
    for item in value:
        if not isinstance(item, Mapping):
            raise InvalidSafetySnapshotError("distribution scope must be a mapping")
        scope = _scope_from_dimensions(item)
        if scope is None:
            raise InvalidSafetySnapshotError("distribution scope is incomplete")
        count = _snapshot_decimal(item.get("breach_count"), field="distribution breach_count")
        if count > 0:
            scopes.add(scope)
    return frozenset(scopes)


def _parse_arena_ratios(
    value: object,
    *,
    schema_version: int,
) -> dict[_ArenaScope, _ArenaRatioFacts]:
    if not isinstance(value, list):
        raise InvalidSafetySnapshotError("scoped_arena_shortage_ratios must be a list")
    ratios: dict[_ArenaScope, _ArenaRatioFacts] = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise InvalidSafetySnapshotError("arena shortage scope must be a mapping")
        scope = _arena_scope_from_dimensions(item)
        if scope is None:
            raise InvalidSafetySnapshotError("arena shortage scope is incomplete")
        ratio = _snapshot_decimal(item.get("current_ratio_max"), field="arena current_ratio_max")
        if ratio > 1:
            raise InvalidSafetySnapshotError("arena current_ratio_max may not exceed 1")
        sample_count = item.get("sample_count")
        if sample_count is None:
            if schema_version != SAFETY_SNAPSHOT_SCHEMA_VERSION_V1:
                raise InvalidSafetySnapshotError("arena sample_count must be a positive integer")
            sample_count = 1
        elif isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count < 1:
            raise InvalidSafetySnapshotError("arena sample_count must be a positive integer")
        optional_counts: dict[str, int | None] = {}
        for field in (
            "real_entry_count_min",
            "reserve_ready_count_min",
            "reserve_training_count_max",
        ):
            raw_count = item.get(field)
            if raw_count is None:
                optional_counts[field] = None
                continue
            if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
                raise InvalidSafetySnapshotError(f"arena {field} must be a non-negative integer")
            optional_counts[field] = raw_count
        if scope in ratios:
            raise InvalidSafetySnapshotError("arena shortage scope is duplicated")
        ratios[scope] = _ArenaRatioFacts(
            ratio=ratio,
            sample_count=sample_count,
            real_entry_count_min=optional_counts["real_entry_count_min"],
            reserve_ready_count_min=optional_counts["reserve_ready_count_min"],
            reserve_training_count_max=optional_counts["reserve_training_count_max"],
        )
    return ratios


def _parse_arena_baselines(
    value: object,
    *,
    schema_version: int,
) -> dict[_ArenaScope, _ArenaBaselineFacts]:
    if not isinstance(value, list):
        raise InvalidSafetySnapshotError("arena_shortage_baselines must be a list")
    baselines: dict[_ArenaScope, _ArenaBaselineFacts] = {}
    provenance_fields = {
        "kind",
        "prestige_band",
        "baseline_ratio",
        "frozen_at",
        "evidence_id",
        "evidence_checksum",
        "payload_digest",
    }
    lifecycle_fields = {
        "source",
        "expires_at",
        "max_real_entry_count",
    }
    expected_fields = provenance_fields | (lifecycle_fields if schema_version >= 3 else set())
    for item in value:
        if not isinstance(item, Mapping):
            raise InvalidSafetySnapshotError("arena baseline must be a mapping")
        if set(item) != expected_fields:
            raise InvalidSafetySnapshotError("arena baseline must contain the canonical provenance fields")
        scope = _arena_scope_from_dimensions(item)
        if scope is None:
            raise InvalidSafetySnapshotError("arena baseline scope is incomplete")
        baseline = _snapshot_decimal(item.get("baseline_ratio"), field="arena baseline_ratio")
        if baseline > 1:
            raise InvalidSafetySnapshotError("arena baseline_ratio may not exceed 1")
        frozen_at = _snapshot_datetime(item.get("frozen_at"), field="arena frozen_at")
        try:
            request = safety_baselines.normalize_arena_shortage_baseline_request(
                mode=scope.kind,
                prestige_band=scope.prestige_band,
                baseline_ratio=baseline,
                evidence_id=item.get("evidence_id"),
                evidence_checksum=item.get("evidence_checksum"),
            )
        except safety_baselines.ArenaShortageBaselineError as exc:
            raise InvalidSafetySnapshotError("arena baseline provenance is invalid") from exc
        if item.get("payload_digest") != request.payload_digest:
            raise InvalidSafetySnapshotError("arena baseline payload digest differs")
        if scope in baselines:
            raise InvalidSafetySnapshotError("arena baseline scope is duplicated")
        source: str = safety_baselines.BASELINE_SOURCE_PRE_ACTIVATION
        expires_at: datetime | None = None
        max_real_entry_count: int | None = None
        if schema_version >= 3:
            raw_source = item.get("source")
            if not isinstance(raw_source, str) or raw_source not in {
                safety_baselines.BASELINE_SOURCE_PRE_ACTIVATION,
                safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP,
            }:
                raise InvalidSafetySnapshotError("arena baseline source is invalid")
            source = raw_source
            if source == safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP:
                expires_at = _snapshot_datetime(item.get("expires_at"), field="arena baseline expires_at")
                if expires_at <= frozen_at:
                    raise InvalidSafetySnapshotError("arena baseline expires_at must be after frozen_at")
                raw_max = item.get("max_real_entry_count")
                if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
                    raise InvalidSafetySnapshotError("arena baseline max_real_entry_count must be positive")
                max_real_entry_count = raw_max
            elif item.get("expires_at") is not None or item.get("max_real_entry_count") is not None:
                raise InvalidSafetySnapshotError("pre-activation baseline must not have lifecycle metadata")
        baselines[scope] = _ArenaBaselineFacts(
            ratio=baseline,
            source=source,
            expires_at=expires_at,
            max_real_entry_count=max_real_entry_count,
        )
    return baselines


def _parse_window_facts(window: BotSafetyMetricWindow) -> _WindowFacts:
    if window.finalized_at is None:
        raise InvalidSafetySnapshotError("safety monitor only accepts finalized windows")
    snapshot = window.snapshot
    if not isinstance(snapshot, Mapping):
        raise InvalidSafetySnapshotError("safety window snapshot must be a mapping")
    try:
        digest_matches = safety_snapshot_digest_matches(snapshot, window.snapshot_digest)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise InvalidSafetySnapshotError("safety window snapshot is not canonical JSON") from exc
    if not digest_matches:
        raise InvalidSafetySnapshotError("safety window snapshot digest differs")
    raw_schema_version = snapshot.get("schema_version")
    if (
        isinstance(raw_schema_version, bool)
        or not isinstance(raw_schema_version, int)
        or raw_schema_version not in SUPPORTED_SAFETY_SNAPSHOT_SCHEMA_VERSIONS
    ):
        raise InvalidSafetySnapshotError("unsupported safety snapshot schema version")
    schema_version = raw_schema_version
    if snapshot.get("window_kind") != window.kind:
        raise InvalidSafetySnapshotError("snapshot window_kind differs from window row")
    start_at = _snapshot_datetime(snapshot.get("window_start_at"), field="window_start_at")
    end_at = _snapshot_datetime(snapshot.get("window_end_at"), field="window_end_at")
    if start_at != window.window_start_at.astimezone(UTC):
        raise InvalidSafetySnapshotError("snapshot window_start_at differs from window row")
    if end_at != window.window_end_at.astimezone(UTC):
        raise InvalidSafetySnapshotError("snapshot window_end_at differs from window row")
    duration = _window_duration(window.kind)
    if end_at - start_at != duration:
        raise InvalidSafetySnapshotError("safety window has invalid fixed duration")
    expected_start = (
        start_at.replace(minute=0, second=0, microsecond=0)
        if window.kind == BotSafetyMetricWindow.Kind.HOURLY
        else start_at.replace(hour=0, minute=0, second=0, microsecond=0)
    )
    if start_at != expected_start:
        raise InvalidSafetySnapshotError("safety window is not UTC aligned")
    expected_window_id = f"{window.kind}:{start_at.strftime('%Y%m%dT%H%M%SZ')}"
    if window.window_id != expected_window_id:
        raise InvalidSafetySnapshotError("safety window_id differs from its boundary")

    raw_metrics = snapshot.get("metrics")
    if not isinstance(raw_metrics, Mapping):
        raise InvalidSafetySnapshotError("snapshot metrics must be a mapping")
    required_metrics = (
        "hard_constraint_violation_count",
        "economy_cap_breach_count",
        "duplicate_or_partial_commit_count",
        "maintenance_failure_count",
        "maintenance_eligible_attempt_count",
        "h01_post_commit_attempt_degraded_count",
        "h01_post_commit_attempt_count",
        "performance_breach_count",
    )
    metrics = {name: _snapshot_decimal(raw_metrics.get(name), field=f"metrics.{name}") for name in required_metrics}
    if metrics["maintenance_failure_count"] > metrics["maintenance_eligible_attempt_count"]:
        raise InvalidSafetySnapshotError("maintenance failures exceed eligible attempts")
    if metrics["h01_post_commit_attempt_degraded_count"] > metrics["h01_post_commit_attempt_count"]:
        raise InvalidSafetySnapshotError("H-01 degraded attempts exceed all attempts")

    raw_heartbeat = snapshot.get("heartbeat")
    if not isinstance(raw_heartbeat, Mapping):
        raise InvalidSafetySnapshotError("snapshot heartbeat must be a mapping")
    raw_streams = raw_heartbeat.get("streams")
    if not isinstance(raw_streams, Mapping):
        raise InvalidSafetySnapshotError("snapshot heartbeat streams must be a mapping")
    incomplete_streams = tuple(
        stream
        for stream in REQUIRED_HEARTBEAT_STREAMS
        if not isinstance(raw_streams.get(stream), Mapping) or raw_streams[stream].get("complete") is not True
    )
    if raw_heartbeat.get("complete") is not (not incomplete_streams):
        raise InvalidSafetySnapshotError("snapshot heartbeat completeness is inconsistent")

    raw_errors = snapshot.get("aggregation_errors")
    if not isinstance(raw_errors, list) or not all(isinstance(item, str) and item for item in raw_errors):
        raise InvalidSafetySnapshotError("aggregation_errors must be a string list")

    return _WindowFacts(
        window=window,
        metrics=metrics,
        incomplete_heartbeat_streams=incomplete_streams,
        aggregation_errors=tuple(sorted(set(raw_errors))),
        distribution_breaches=_parse_scope_list(snapshot.get("scoped_distribution_breaches")),
        arena_ratios=_parse_arena_ratios(
            snapshot.get("scoped_arena_shortage_ratios"),
            schema_version=schema_version,
        ),
        arena_baselines=_parse_arena_baselines(
            snapshot.get("arena_shortage_baselines"),
            schema_version=schema_version,
        ),
    )


def _rate_breached(
    facts: _WindowFacts,
    *,
    numerator: str,
    denominator: str,
    threshold: Decimal,
) -> bool:
    denominator_value = facts.metrics[denominator]
    if denominator_value == 0:
        return False
    return facts.metrics[numerator] / denominator_value > threshold


def _consecutive_facts(
    current: _WindowFacts,
    history: Mapping[datetime, _WindowFacts],
    *,
    count: int,
) -> tuple[_WindowFacts, ...] | None:
    duration = _window_duration(current.window.kind)
    facts = [current]
    expected_end = current.window.window_end_at.astimezone(UTC)
    for _index in range(count - 1):
        expected_end -= duration
        previous = history.get(expected_end)
        if previous is None:
            return None
        facts.append(previous)
    return tuple(facts)


def _parse_window_history(
    window: BotSafetyMetricWindow,
    history: Iterable[BotSafetyMetricWindow],
) -> tuple[_WindowFacts, dict[datetime, _WindowFacts]]:
    current = _parse_window_facts(window)
    history_facts: dict[datetime, _WindowFacts] = {}
    for previous_window in history:
        previous = _parse_window_facts(previous_window)
        if previous.window.kind != window.kind:
            continue
        previous_end = previous.window.window_end_at.astimezone(UTC)
        if previous_end >= window.window_end_at.astimezone(UTC):
            raise InvalidSafetySnapshotError("history must contain older windows only")
        if previous_end in history_facts:
            raise InvalidSafetySnapshotError("history contains a duplicate window end")
        history_facts[previous_end] = previous
    return current, history_facts


_BASELINE_BOOTSTRAP_HEALTH_METRICS: Final = (
    "hard_constraint_violation_count",
    "economy_cap_breach_count",
    "duplicate_or_partial_commit_count",
    "maintenance_failure_count",
    "h01_post_commit_attempt_degraded_count",
    "performance_breach_count",
)


def _bootstrap_window_is_healthy(facts: _WindowFacts) -> bool:
    return (
        not facts.incomplete_heartbeat_streams
        and not facts.aggregation_errors
        and all(facts.metrics[name] == 0 for name in _BASELINE_BOOTSTRAP_HEALTH_METRICS)
    )


def _arena_baseline_facts_from_snapshot(
    baseline: safety_baselines.ArenaShortageBaselineSnapshot,
) -> _ArenaBaselineFacts:
    return _ArenaBaselineFacts(
        ratio=baseline.baseline_ratio,
        source=baseline.source,
        expires_at=baseline.expires_at,
        max_real_entry_count=baseline.max_real_entry_count,
    )


def _arena_baseline_facts_active(
    baseline: _ArenaBaselineFacts,
    *,
    now: datetime,
) -> bool:
    if baseline.source != safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP:
        return True
    return baseline.expires_at is not None and baseline.expires_at > now


def _arena_baseline_facts_invalid_reason(
    baseline: _ArenaBaselineFacts,
    *,
    arena_facts: _ArenaRatioFacts,
    scope: _ArenaScope,
    now: datetime,
) -> str | None:
    if baseline.source != safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP:
        return None
    if baseline.expires_at is None:
        return f"arena_shortage_baseline_missing:{scope.label()}"
    if baseline.expires_at <= now:
        return f"arena_shortage_baseline_expired:{scope.label()}"
    if baseline.max_real_entry_count is None:
        return f"arena_shortage_baseline_missing:{scope.label()}"
    if arena_facts.real_entry_count_min is None or arena_facts.real_entry_count_min > baseline.max_real_entry_count:
        return f"arena_shortage_baseline_population_exceeded:{scope.label()}"
    return None


def _arena_baseline_bootstrap_ratio_cap(
    arena_observations: Sequence[_ArenaRatioFacts],
) -> Decimal:
    configured_cap = Decimal(str(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MAX_RATIO))
    if not arena_observations:
        return configured_cap
    early_game_limit = int(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_REAL_ENTRIES)
    if any(
        facts.real_entry_count_min is None
        or facts.real_entry_count_min < 1
        or facts.real_entry_count_min > early_game_limit
        for facts in arena_observations
    ):
        return configured_cap
    early_game_cap = Decimal(str(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_RATIO))
    return max(configured_cap, early_game_cap)


def _bootstrap_missing_arena_baselines(
    window: BotSafetyMetricWindow,
    *,
    history: Iterable[BotSafetyMetricWindow],
    now: datetime | None = None,
) -> dict[_ArenaScope, _ArenaBaselineFacts]:
    """Freeze only conservative, repeated observations and return temporary overrides."""
    try:
        current, history_facts = _parse_window_history(window, history)
    except InvalidSafetySnapshotError:
        return {}

    mature_windows = _consecutive_facts(
        current,
        history_facts,
        count=int(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MIN_MATURE_WINDOWS),
    )
    if mature_windows is None or not all(_bootstrap_window_is_healthy(facts) for facts in mature_windows):
        return {}

    reference_at = _aware_utc(
        resolve_safety_monitor_hook("_database_utc_now", _database_utc_now)() if now is None else now,
        field="now",
    )
    existing_scopes = {
        scope
        for facts in mature_windows
        for scope, baseline in facts.arena_baselines.items()
        if _arena_baseline_facts_active(baseline, now=reference_at)
    }
    configured_max_ratio = Decimal(str(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MAX_RATIO))
    overrides: dict[_ArenaScope, _ArenaBaselineFacts] = {}
    for scope in sorted(current.arena_ratios, key=lambda item: item.label()):
        if scope in existing_scopes:
            continue
        observations: list[tuple[_WindowFacts, _ArenaRatioFacts]] = []
        for facts in mature_windows:
            arena_facts = facts.arena_ratios.get(scope)
            if arena_facts is None or arena_facts.real_entry_count_min is None or arena_facts.real_entry_count_min < 1:
                break
            if (
                arena_facts.reserve_ready_count_min is None
                or arena_facts.reserve_training_count_max is None
                or arena_facts.reserve_ready_count_min + arena_facts.reserve_training_count_max <= 0
            ):
                break
            observations.append((facts, arena_facts))
        if len(observations) != len(mature_windows):
            continue

        ratios = [arena_facts.ratio for _facts, arena_facts in observations]
        candidate_ratio = max(ratios)
        effective_max_ratio = _arena_baseline_bootstrap_ratio_cap([arena_facts for _facts, arena_facts in observations])
        if candidate_ratio > effective_max_ratio or candidate_ratio - min(ratios) > ARENA_SHORTAGE_INCREASE_THRESHOLD:
            continue
        max_real_entry_count = max(int(arena_facts.real_entry_count_min or 0) for _facts, arena_facts in observations)

        evidence_payload = {
            "schema_version": 1,
            "scope": {"mode": scope.kind, "prestige_band": scope.prestige_band},
            "observations": [
                {
                    "window_id": facts.window.window_id,
                    "ratio": format(arena_facts.ratio, ".12f"),
                    "real_entry_count_min": arena_facts.real_entry_count_min,
                    "reserve_ready_count_min": arena_facts.reserve_ready_count_min,
                    "reserve_training_count_max": arena_facts.reserve_training_count_max,
                }
                for facts, arena_facts in observations
            ],
            "configured_max_ratio": format(configured_max_ratio, ".12f"),
            "effective_max_ratio": format(effective_max_ratio, ".12f"),
            "early_game_relaxation": effective_max_ratio > configured_max_ratio,
            "max_real_entry_count": max_real_entry_count,
            "max_spread": format(ARENA_SHORTAGE_INCREASE_THRESHOLD, ".12f"),
        }
        evidence_checksum = sha256(canonical_json_bytes(evidence_payload)).hexdigest()
        last_window_end = observations[0][0].window.window_end_at.astimezone(UTC)
        evidence_id = (
            f"auto-bootstrap/{scope.kind}/{scope.prestige_band}/" f"{last_window_end.strftime('%Y%m%dT%H%M%SZ')}"
        )
        try:
            result = safety_baselines.freeze_arena_shortage_baseline_runtime(
                mode=scope.kind,
                prestige_band=scope.prestige_band,
                baseline_ratio=candidate_ratio,
                evidence_id=evidence_id,
                evidence_checksum=evidence_checksum,
                max_real_entry_count=max_real_entry_count,
            )
        except (
            safety_baselines.ArenaShortageBaselineActivationBlocked,
            safety_baselines.ArenaShortageBaselineConflict,
            safety_baselines.ArenaShortageBaselineCorrupt,
        ):
            continue
        if result.created:
            logger.info(
                "arena shortage baseline bootstrapped from mature safety windows",
                extra={
                    "event": "arena_shortage_baseline_auto_bootstrapped",
                    "mode": scope.kind,
                    "prestige_band": scope.prestige_band,
                    "baseline_ratio": str(result.baseline.baseline_ratio),
                    "evidence_id": evidence_id,
                    "window_ids": [facts.window.window_id for facts, _arena_facts in observations],
                },
            )
        overrides[scope] = _arena_baseline_facts_from_snapshot(result.baseline)
    return overrides


def evaluate_finalized_safety_window(
    window: BotSafetyMetricWindow,
    *,
    history: Iterable[BotSafetyMetricWindow] = (),
    baseline_overrides: Mapping[_ArenaScope, _ArenaBaselineFacts] | None = None,
    now: datetime | None = None,
) -> SafetyWindowDecision:
    """Evaluate one immutable snapshot without applying routing state changes."""

    current, history_facts = _parse_window_history(window, history)
    reference_at = (
        resolve_safety_monitor_hook("_database_utc_now", _database_utc_now)()
        if now is None
        else _aware_utc(now, field="now")
    )

    reasons: list[str] = []
    reasons.extend(f"aggregation_error:{reason}" for reason in current.aggregation_errors)
    reasons.extend(f"heartbeat_incomplete:{stream}" for stream in current.incomplete_heartbeat_streams)
    if current.metrics["hard_constraint_violation_count"] >= 1:
        reasons.append("hard_constraint_violation")
    if current.metrics["economy_cap_breach_count"] >= 1:
        reasons.append("economy_cap_breach")
    if current.metrics["duplicate_or_partial_commit_count"] >= 1:
        reasons.append("duplicate_or_partial_commit")

    if window.kind == BotSafetyMetricWindow.Kind.HOURLY:
        maintenance_facts = _consecutive_facts(
            current,
            history_facts,
            count=_MAINTENANCE_FAILURE_WINDOWS,
        )
        if maintenance_facts is not None and all(
            _rate_breached(
                facts,
                numerator="maintenance_failure_count",
                denominator="maintenance_eligible_attempt_count",
                threshold=MAINTENANCE_FAILURE_RATE_THRESHOLD,
            )
            for facts in maintenance_facts
        ):
            reasons.append("maintenance_failure_rate")

        h01_facts = _consecutive_facts(
            current,
            history_facts,
            count=_H01_DEGRADED_WINDOWS,
        )
        if h01_facts is not None and all(
            _rate_breached(
                facts,
                numerator="h01_post_commit_attempt_degraded_count",
                denominator="h01_post_commit_attempt_count",
                threshold=H01_DEGRADED_RATE_THRESHOLD,
            )
            for facts in h01_facts
        ):
            reasons.append("h01_post_commit_attempt_degraded_rate")

        performance_facts = _consecutive_facts(
            current,
            history_facts,
            count=_PERFORMANCE_BREACH_WINDOWS,
        )
        if performance_facts is not None and all(
            facts.metrics["performance_breach_count"] >= 1 for facts in performance_facts
        ):
            reasons.append("performance_breach")

    if window.kind == BotSafetyMetricWindow.Kind.DAILY:
        distribution_facts = _consecutive_facts(
            current,
            history_facts,
            count=_DISTRIBUTION_BREACH_WINDOWS,
        )
        if distribution_facts is not None:
            repeated_scopes = set(distribution_facts[0].distribution_breaches)
            for facts in distribution_facts[1:]:
                repeated_scopes.intersection_update(facts.distribution_breaches)
            reasons.extend(
                f"distribution_breach:{scope.label()}"
                for scope in sorted(repeated_scopes, key=lambda item: item.label())
            )

    baseline_values: dict[_ArenaScope, set[_ArenaBaselineFacts]] = defaultdict(set)
    for facts in [current, *history_facts.values()]:
        for scope, baseline in facts.arena_baselines.items():
            baseline_values[scope].add(baseline)
    for scope, arena_facts in sorted(current.arena_ratios.items(), key=lambda item: item[0].label()):
        current_ratio = arena_facts.ratio
        candidates = set(baseline_values.get(scope, ()))
        if baseline_overrides is not None and scope in baseline_overrides:
            candidates = {baseline_overrides[scope]}
        invalid_reasons: list[str] = []
        active_baselines: set[_ArenaBaselineFacts] = set()
        for baseline in candidates:
            invalid_reason = _arena_baseline_facts_invalid_reason(
                baseline,
                arena_facts=arena_facts,
                scope=scope,
                now=reference_at,
            )
            if invalid_reason is not None:
                invalid_reasons.append(invalid_reason)
                continue
            active_baselines.add(baseline)
        if invalid_reasons:
            reasons.extend(sorted(set(invalid_reasons)))
            continue
        if not active_baselines:
            if arena_facts.is_cold_start:
                continue
            reasons.append(f"arena_shortage_baseline_missing:{scope.label()}")
            continue
        if len(active_baselines) > 1:
            reasons.append(f"arena_shortage_baseline_conflict:{scope.label()}")
            continue
        active_baseline = next(iter(active_baselines))
        if current_ratio - active_baseline.ratio > ARENA_SHORTAGE_INCREASE_THRESHOLD:
            reasons.append(f"arena_shortage_absolute_increase:{scope.label()}")

    unique_reasons = tuple(dict.fromkeys(reasons))
    blocking_reasons, warning_reasons = classify_reasons(unique_reasons)
    effective_reasons = blocking_reasons if safety_policy_mode() == "scoped" else unique_reasons
    return SafetyWindowDecision(
        window_id=window.window_id,
        window_kind=window.kind,
        window_start_at=window.window_start_at.astimezone(UTC),
        window_end_at=window.window_end_at.astimezone(UTC),
        should_pause=bool(effective_reasons),
        pause_reasons=effective_reasons,
        warning_reasons=warning_reasons,
    )


def _fail_closed_decision(
    window: BotSafetyMetricWindow,
    *,
    reason: str,
) -> SafetyWindowDecision:
    return SafetyWindowDecision(
        window_id=window.window_id,
        window_kind=window.kind,
        window_start_at=window.window_start_at.astimezone(UTC),
        window_end_at=window.window_end_at.astimezone(UTC),
        should_pause=True,
        pause_reasons=(reason,),
    )


def _missing_window_decision(
    *,
    window_kind: str,
    window_end_at: datetime,
) -> SafetyWindowDecision:
    end_at = window_end_at.astimezone(UTC)
    start_at = end_at - _window_duration(window_kind)
    return SafetyWindowDecision(
        window_id=f"{window_kind}:{start_at.strftime('%Y%m%dT%H%M%SZ')}",
        window_kind=window_kind,
        window_start_at=start_at,
        window_end_at=end_at,
        should_pause=True,
        pause_reasons=(f"missing_finalized_{window_kind}_window",),
    )


_DAILY_HOURLY_COVERED_EXACT_REASONS: Final = frozenset(
    {
        "duplicate_or_partial_commit",
        "hard_constraint_violation",
        "economy_cap_breach",
    }
)
_DAILY_HOURLY_COVERED_REASON_PREFIXES: Final = (
    "heartbeat_incomplete:",
    "aggregation_error:",
)


def _is_hourly_covered_incident_reason(reason: str) -> bool:
    return reason in _DAILY_HOURLY_COVERED_EXACT_REASONS or reason.startswith(_DAILY_HOURLY_COVERED_REASON_PREFIXES)


def _hourly_window_incident_reasons(window: BotSafetyMetricWindow) -> frozenset[str]:
    facts = _parse_window_facts(window)
    reasons: set[str] = set()
    reasons.update(f"aggregation_error:{reason}" for reason in facts.aggregation_errors)
    reasons.update(f"heartbeat_incomplete:{stream}" for stream in facts.incomplete_heartbeat_streams)
    if facts.metrics["hard_constraint_violation_count"] >= 1:
        reasons.add("hard_constraint_violation")
    if facts.metrics["economy_cap_breach_count"] >= 1:
        reasons.add("economy_cap_breach")
    if facts.metrics["duplicate_or_partial_commit_count"] >= 1:
        reasons.add("duplicate_or_partial_commit")
    return frozenset(reasons)


_PLANNED_RESTART_PRE_GRACE: Final = timedelta(seconds=60)
_PLANNED_RESTART_POST_GRACE: Final = timedelta(seconds=120)


def _heartbeat_timestamps_by_stream(
    *,
    window_start_at: datetime,
    window_end_at: datetime,
) -> dict[str, tuple[datetime, ...]]:
    rows = (
        BotSafetyMetricEvent.objects.filter(
            metric_name=SAFETY_HEARTBEAT_METRIC,
            occurred_at__gte=window_start_at,
            occurred_at__lt=window_end_at,
        )
        .order_by("occurred_at")
        .values_list("dimensions", "occurred_at")
    )
    grouped: dict[str, set[datetime]] = defaultdict(set)
    for dimensions, occurred_at in rows:
        if not isinstance(dimensions, Mapping):
            continue
        stream = dimensions.get("stream")
        if isinstance(stream, str) and stream in REQUIRED_HEARTBEAT_STREAMS:
            grouped[stream].add(_aware_utc(occurred_at, field="occurred_at"))
    return {stream: tuple(sorted(times)) for stream, times in grouped.items()}


def _snapshot_heartbeat_stream_count(
    window: BotSafetyMetricWindow | None,
    stream: str,
) -> int | None:
    if window is None or not isinstance(window.snapshot, Mapping):
        return None
    raw_heartbeat = window.snapshot.get("heartbeat")
    if not isinstance(raw_heartbeat, Mapping):
        return None
    raw_streams = raw_heartbeat.get("streams")
    if not isinstance(raw_streams, Mapping):
        return None
    stream_payload = raw_streams.get(stream)
    if not isinstance(stream_payload, Mapping):
        return None
    count = stream_payload.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    return count


def _gap_covered_by_fences(
    gap_start: datetime,
    gap_end: datetime,
    *,
    fences: Sequence[tuple[datetime, datetime]],
    max_gap: timedelta = HEARTBEAT_MAX_GAP,
) -> bool:
    if gap_end < gap_start:
        return False
    if gap_end - gap_start <= max_gap:
        return True
    overlapping = sorted(
        (max(gap_start, f_start), min(gap_end, f_end))
        for f_start, f_end in fences
        if f_end > f_start and f_end > gap_start and f_start < gap_end
    )
    if not overlapping:
        return False
    merged: list[tuple[datetime, datetime]] = []
    for f_start, f_end in overlapping:
        if merged and f_start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], f_end))
        else:
            merged.append((f_start, f_end))
    cursor = gap_start
    for f_start, f_end in merged:
        if f_start > cursor and f_start - cursor > max_gap:
            return False
        cursor = max(cursor, f_end)
    return gap_end - cursor <= max_gap


def _heartbeat_stream_gaps_covered(
    *,
    stream: str,
    window_start_at: datetime,
    window_end_at: datetime,
    fences: Sequence[tuple[datetime, datetime]],
    timestamps_by_stream: Mapping[str, Sequence[datetime]],
    expected_count: int | None,
) -> bool:
    timestamps = tuple(timestamps_by_stream.get(stream, ()))
    if not timestamps:
        if expected_count is None or expected_count > 0:
            return False
        return _gap_covered_by_fences(window_start_at, window_end_at, fences=fences)
    gaps = [
        (window_start_at, timestamps[0]),
        *((previous, current) for previous, current in zip(timestamps, timestamps[1:])),
        (timestamps[-1], window_end_at),
    ]
    return all(_gap_covered_by_fences(gap_start, gap_end, fences=fences) for gap_start, gap_end in gaps)


def _planned_restart_fence_bounds(
    routing: runtime_configs.RuntimeRoutingSnapshot,
) -> tuple[datetime, datetime] | None:
    started_at = routing.last_planned_restart_started_at
    ended_at = routing.last_planned_restart_ended_at
    if started_at is None or ended_at is None:
        return None
    started_utc = _aware_utc(started_at, field="last_planned_restart_started_at")
    ended_utc = _aware_utc(ended_at, field="last_planned_restart_ended_at")
    if ended_utc < started_utc:
        return None
    return (started_utc - _PLANNED_RESTART_PRE_GRACE, ended_utc + _PLANNED_RESTART_POST_GRACE)


def _deduplicate_daily_hourly_covered_reasons(
    decision: SafetyWindowDecision,
    *,
    window: BotSafetyMetricWindow,
    routing: runtime_configs.RuntimeRoutingSnapshot,
    batch_window_ids: frozenset[str],
) -> SafetyWindowDecision:
    """Suppress daily re-pauses for incident reasons already covered by hourly windows.

    Hourly windows evaluate every UTC hour in real time and handle immediate
    incidents. Without deduplication, the daily rollup at UTC 00:05 re-triggers
    already-handled or operator-reviewed hourly incidents and pins recovery to
    daily windows (72h+). When an hour window is missing (e.g. across a planned
    restart), only ``heartbeat_incomplete:*`` gaps proven to fall entirely within
    already-handled/audited hourly slots are deduplicated; hard incidents and
    uncovered gaps always remain fail-closed.
    """
    if (
        window.kind != BotSafetyMetricWindow.Kind.DAILY
        or not decision.should_pause
        or not any(_is_hourly_covered_incident_reason(reason) for reason in decision.pause_reasons)
    ):
        return decision

    day_start = window.window_start_at.astimezone(UTC)
    day_end = window.window_end_at.astimezone(UTC)
    hourly_windows = tuple(
        BotSafetyMetricWindow.objects.filter(
            kind=BotSafetyMetricWindow.Kind.HOURLY,
            finalized_at__isnull=False,
            window_start_at__gte=day_start,
            window_end_at__lte=day_end,
        ).order_by("window_start_at")
    )
    hourly_cursor = (
        routing.last_hourly_safety_window_end_at.astimezone(UTC)
        if routing.last_hourly_safety_window_end_at is not None
        else None
    )

    if len(hourly_windows) == 24:
        covered_reasons: set[str] = set()
        for index, hourly_window in enumerate(hourly_windows):
            expected_start = day_start + timedelta(hours=index)
            hourly_start = hourly_window.window_start_at.astimezone(UTC)
            hourly_end = hourly_window.window_end_at.astimezone(UTC)
            if hourly_start != expected_start or hourly_end != expected_start + timedelta(hours=1):
                return decision
            is_consumed_or_in_batch = hourly_window.window_id in batch_window_ids or (
                hourly_cursor is not None and hourly_end <= hourly_cursor
            )
            if not is_consumed_or_in_batch:
                return decision
            try:
                covered_reasons.update(_hourly_window_incident_reasons(hourly_window))
            except InvalidSafetySnapshotError:
                return decision

        remaining_reasons = tuple(
            reason
            for reason in decision.pause_reasons
            if not (_is_hourly_covered_incident_reason(reason) and reason in covered_reasons)
        )
    else:
        heartbeat_reasons = tuple(
            reason for reason in decision.pause_reasons if reason.startswith("heartbeat_incomplete:")
        )
        if not hourly_windows or not heartbeat_reasons:
            return decision
        hourly_by_start: dict[datetime, BotSafetyMetricWindow] = {}
        for hourly_window in hourly_windows:
            hourly_start = hourly_window.window_start_at.astimezone(UTC)
            hourly_end = hourly_window.window_end_at.astimezone(UTC)
            if hourly_end != hourly_start + timedelta(hours=1) or hourly_start in hourly_by_start:
                return decision
            hourly_by_start[hourly_start] = hourly_window

        hourly_heartbeat_fences: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
        missing_slots: list[tuple[str, datetime, datetime]] = []
        for index in range(24):
            expected_start = day_start + timedelta(hours=index)
            expected_end = expected_start + timedelta(hours=1)
            slot_window = hourly_by_start.get(expected_start)
            if slot_window is not None:
                is_consumed_or_in_batch = slot_window.window_id in batch_window_ids or (
                    hourly_cursor is not None and expected_end <= hourly_cursor
                )
                if not is_consumed_or_in_batch:
                    return decision
                try:
                    facts = _parse_window_facts(slot_window)
                except InvalidSafetySnapshotError:
                    return decision
                for stream in facts.incomplete_heartbeat_streams:
                    hourly_heartbeat_fences[stream].append((expected_start, expected_end))
            else:
                if hourly_cursor is None or expected_end > hourly_cursor:
                    return decision
                expected_window_id = f"hourly:{expected_start.strftime('%Y%m%dT%H%M%SZ')}"
                missing_slots.append((expected_window_id, expected_start, expected_end))

        audited_window_ids = set(
            BotSafetyDecisionAudit.objects.filter(
                window_id__in=[slot_id for slot_id, _s, _e in missing_slots],
            ).values_list("window_id", flat=True)
        )
        if any(slot_id not in audited_window_ids for slot_id, _s, _e in missing_slots):
            return decision

        missing_fences = tuple((slot_start, slot_end) for _id, slot_start, slot_end in missing_slots)
        daily_timestamps = _heartbeat_timestamps_by_stream(
            window_start_at=day_start,
            window_end_at=day_end,
        )
        covered_heartbeat_reasons: set[str] = set()
        for reason in heartbeat_reasons:
            stream = reason.partition(":")[2]
            stream_fences = (*hourly_heartbeat_fences.get(stream, ()), *missing_fences)
            if not stream_fences:
                continue
            if _heartbeat_stream_gaps_covered(
                stream=stream,
                window_start_at=day_start,
                window_end_at=day_end,
                fences=stream_fences,
                timestamps_by_stream=daily_timestamps,
                expected_count=_snapshot_heartbeat_stream_count(window, stream),
            ):
                covered_heartbeat_reasons.add(reason)

        remaining_reasons = tuple(
            reason for reason in decision.pause_reasons if reason not in covered_heartbeat_reasons
        )

    if remaining_reasons == decision.pause_reasons:
        return decision

    suppressed = tuple(reason for reason in decision.pause_reasons if reason not in remaining_reasons)
    logger.info(
        "daily safety window deduplicated hourly-covered reasons: window_id=%s suppressed=%s remaining=%s",
        decision.window_id,
        suppressed,
        remaining_reasons,
        extra={
            "event": "daily_safety_reasons_deduplicated_by_hourly_windows",
            "window_id": decision.window_id,
            "suppressed_reasons": suppressed,
            "remaining_reasons": remaining_reasons,
        },
    )
    return SafetyWindowDecision(
        window_id=decision.window_id,
        window_kind=decision.window_kind,
        window_start_at=decision.window_start_at,
        window_end_at=decision.window_end_at,
        should_pause=bool(remaining_reasons),
        pause_reasons=remaining_reasons,
        warning_reasons=decision.warning_reasons,
    )


def _allow_planned_restart_gap(
    decision: SafetyWindowDecision,
    *,
    routing: runtime_configs.RuntimeRoutingSnapshot,
    window: BotSafetyMetricWindow | None = None,
) -> SafetyWindowDecision:
    """Consume planned-restart evidence gaps while keeping writes fenced or bounded.

    While the explicit planned-restart fence is active, missing-window and
    heartbeat-gap reasons are recoverable. After an operator resumes ``v2_active``
    following a planned restart, hourly heartbeat gaps (or a missing hourly
    window) are only allowed when every over-threshold gap is proven to fall
    within the recorded planned-restart interval plus bounded grace. Hard
    constraints, malformed snapshots, and out-of-window outages remain fail-closed.
    """

    if not decision.should_pause or not decision.pause_reasons:
        return decision

    if (
        routing.maintenance_mode is MaintenanceMode.V2_PAUSED
        and runtime_configs.is_planned_restart_pause_reason(routing.pause_reason)
        and all(reason.startswith(("missing_finalized_", "heartbeat_incomplete:")) for reason in decision.pause_reasons)
    ):
        return SafetyWindowDecision(
            window_id=decision.window_id,
            window_kind=decision.window_kind,
            window_start_at=decision.window_start_at,
            window_end_at=decision.window_end_at,
            should_pause=False,
            pause_reasons=(),
            warning_reasons=decision.warning_reasons,
        )

    fence = _planned_restart_fence_bounds(routing)
    if fence is None or not all(
        reason == "missing_finalized_hourly_window" or reason.startswith("heartbeat_incomplete:")
        for reason in decision.pause_reasons
    ):
        return decision

    fence_start, fence_end = fence
    has_heartbeat_reason = any(reason.startswith("heartbeat_incomplete:") for reason in decision.pause_reasons)
    if has_heartbeat_reason and window is None:
        return decision
    timestamps_by_stream = (
        _heartbeat_timestamps_by_stream(
            window_start_at=decision.window_start_at,
            window_end_at=decision.window_end_at,
        )
        if has_heartbeat_reason
        else {}
    )

    for reason in decision.pause_reasons:
        if reason == "missing_finalized_hourly_window":
            if not (decision.window_start_at < fence_end and decision.window_end_at > fence_start):
                return decision
        else:
            stream = reason.partition(":")[2]
            if not _heartbeat_stream_gaps_covered(
                stream=stream,
                window_start_at=decision.window_start_at,
                window_end_at=decision.window_end_at,
                fences=(fence,),
                timestamps_by_stream=timestamps_by_stream,
                expected_count=_snapshot_heartbeat_stream_count(window, stream),
            ):
                return decision

    logger.info(
        "planned restart interval covered safety window gap: window_id=%s reasons=%s fence=%s..%s",
        decision.window_id,
        decision.pause_reasons,
        fence_start.isoformat(),
        fence_end.isoformat(),
        extra={
            "event": "planned_restart_interval_covered_gap",
            "window_id": decision.window_id,
            "suppressed_reasons": decision.pause_reasons,
        },
    )
    return SafetyWindowDecision(
        window_id=decision.window_id,
        window_kind=decision.window_kind,
        window_start_at=decision.window_start_at,
        window_end_at=decision.window_end_at,
        should_pause=False,
        pause_reasons=(),
        warning_reasons=decision.warning_reasons,
    )


def _latest_mature_window_end(now: datetime, *, window_kind: str) -> datetime:
    grace_cutoff = now.astimezone(UTC) - SAFETY_WINDOW_GRACE
    if window_kind == BotSafetyMetricWindow.Kind.HOURLY:
        return grace_cutoff.replace(minute=0, second=0, microsecond=0)
    if window_kind == BotSafetyMetricWindow.Kind.DAILY:
        return grace_cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
    raise SafetyMonitorError("window_kind must be hourly or daily")
