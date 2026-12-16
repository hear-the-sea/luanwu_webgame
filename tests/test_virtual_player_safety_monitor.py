from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from django.test import override_settings
from django.utils import timezone

from gameplay.models import (
    BotArenaShortageBaseline,
    BotRuntimeRoutingState,
    BotSafetyMetricEvent,
    BotSafetyMetricWindow,
)
from gameplay.services import runtime_configs
from gameplay.services.virtual_player_core import safety_baselines, safety_monitor, safety_provider
from gameplay.services.virtual_player_core.safety_metrics import (
    ECONOMY_CAP_BREACH_METRIC,
    H01_CALLBACK_ATTEMPT_METRIC,
    HARD_CONSTRAINT_METRIC,
    REQUIRED_HEARTBEAT_STREAMS,
    SAFETY_HEARTBEAT_METRIC,
)
from gameplay.services.virtual_player_core.safety_monitor import (
    SafetyDecisionConflictExhausted,
    build_safety_window_snapshot,
    evaluate_finalized_safety_window,
    finalize_due_safety_windows,
    monitor_finalized_safety_windows,
)
from gameplay.tasks import virtual_players as virtual_player_tasks
from tests.helpers.model_dml_audit import find_model_dml

HOURLY_START = datetime(2026, 7, 27, 1, 0, tzinfo=UTC)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _snapshot(
    *,
    kind: str,
    start_at: datetime,
    metrics: dict[str, int | float] | None = None,
    incomplete_streams: tuple[str, ...] = (),
    distribution: list[dict] | None = None,
    arena: list[dict] | None = None,
    baselines: list[dict] | None = None,
    aggregation_errors: list[str] | None = None,
    schema_version: int = safety_monitor.SAFETY_SNAPSHOT_SCHEMA_VERSION,
) -> dict:
    end_at = start_at + (timedelta(hours=1) if kind == "hourly" else timedelta(days=1))
    metric_values: dict[str, int | float | None] = {
        "hard_constraint_violation_count": 0,
        "economy_cap_breach_count": 0,
        "duplicate_or_partial_commit_count": 0,
        "maintenance_failure_count": 0,
        "maintenance_eligible_attempt_count": 0,
        "maintenance_failure_rate": None,
        "h01_post_commit_attempt_degraded_count": 0,
        "h01_post_commit_attempt_count": 0,
        "h01_post_commit_attempt_degraded_rate": None,
        "performance_breach_count": 0,
    }
    metric_values.update(metrics or {})
    streams = {
        stream: {
            "complete": stream not in incomplete_streams,
            "count": 30,
            "first_at": _timestamp(start_at),
            "last_at": _timestamp(end_at - timedelta(minutes=2)),
            "max_gap_seconds": 120,
            "reason": "gap_exceeded" if stream in incomplete_streams else "",
        }
        for stream in REQUIRED_HEARTBEAT_STREAMS
    }
    return {
        "schema_version": schema_version,
        "window_kind": kind,
        "window_start_at": _timestamp(start_at),
        "window_end_at": _timestamp(end_at),
        "event_count": 0,
        "metrics": metric_values,
        "heartbeat": {
            "complete": not incomplete_streams,
            "expected_interval_seconds": 60,
            "max_allowed_gap_seconds": 120,
            "incomplete_streams": list(incomplete_streams),
            "streams": streams,
        },
        "aggregation_errors": aggregation_errors or [],
        "scoped_distribution_breaches": distribution or [],
        "scoped_arena_shortage_ratios": arena or [],
        "arena_shortage_baselines": baselines or [],
    }


def _snapshot_digest(snapshot: dict) -> str:
    encoded = json.dumps(
        snapshot,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    return sha256(encoded).hexdigest()


def _arena_baseline(
    *,
    kind: str = "coop",
    prestige_band: str = "junior",
    baseline_ratio: str = "0.1",
    source: str = safety_baselines.BASELINE_SOURCE_PRE_ACTIVATION,
    expires_at: datetime | None = None,
    max_real_entry_count: int | None = None,
    schema_version: int = safety_monitor.SAFETY_SNAPSHOT_SCHEMA_VERSION,
) -> dict:
    request = safety_baselines.normalize_arena_shortage_baseline_request(
        mode=kind,
        prestige_band=prestige_band,
        baseline_ratio=baseline_ratio,
        evidence_id="arena-shortage-evidence-20260728",
        evidence_checksum="a" * 64,
    )
    baseline = {
        "kind": request.mode,
        "prestige_band": request.prestige_band,
        "baseline_ratio": float(request.baseline_ratio),
        "frozen_at": _timestamp(HOURLY_START - timedelta(days=1)),
        "evidence_id": request.evidence_id,
        "evidence_checksum": request.evidence_checksum,
        "payload_digest": request.payload_digest,
    }
    if schema_version >= 3:
        baseline.update(
            {
                "source": source,
                "expires_at": _timestamp(expires_at) if expires_at is not None else None,
                "max_real_entry_count": max_real_entry_count,
            }
        )
    return baseline


def _window(
    *,
    kind: str = "hourly",
    start_at: datetime = HOURLY_START,
    finalized: bool = True,
    **snapshot_overrides,
) -> BotSafetyMetricWindow:
    duration = timedelta(hours=1) if kind == "hourly" else timedelta(days=1)
    end_at = start_at + duration
    snapshot = _snapshot(kind=kind, start_at=start_at, **snapshot_overrides)
    return BotSafetyMetricWindow.objects.create(
        window_id=f"{kind}:{start_at.strftime('%Y%m%dT%H%M%SZ')}",
        kind=kind,
        window_start_at=start_at,
        window_end_at=end_at,
        snapshot=snapshot if finalized else {},
        snapshot_digest=_snapshot_digest(snapshot) if finalized else "",
        finalized_at=end_at + timedelta(minutes=5) if finalized else None,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("digest_kind", ["legacy", "current"])
def test_monitor_accepts_valid_float_digest_and_rejects_changed_evidence(digest_kind) -> None:
    window = _window(
        metrics={
            "maintenance_failure_count": 2,
            "maintenance_eligible_attempt_count": 170,
            "maintenance_failure_rate": 2 / 170,
        }
    )
    legacy_digest = window.snapshot_digest
    current_digest = safety_provider.canonical_safety_snapshot_digest(window.snapshot)
    assert legacy_digest != current_digest
    if digest_kind == "current":
        window.snapshot_digest = current_digest
    assert not evaluate_finalized_safety_window(window).should_pause

    window.snapshot["metrics"]["hard_constraint_violation_count"] = 1
    with pytest.raises(safety_monitor.InvalidSafetySnapshotError, match="snapshot digest differs"):
        evaluate_finalized_safety_window(window)


@pytest.mark.django_db
def test_monitor_does_not_repair_unverifiable_legacy_float_digest() -> None:
    window = _window(metrics={"maintenance_failure_rate": 2 / 170})
    window.snapshot["metrics"]["maintenance_failure_rate"] = float("0.01176470588235294")

    with pytest.raises(safety_monitor.InvalidSafetySnapshotError, match="snapshot digest differs"):
        evaluate_finalized_safety_window(window)


def _routing_state(
    *,
    revision: int = 4,
    hourly_cursor: datetime | None = None,
    daily_cursor: datetime | None = HOURLY_START.replace(hour=0),
) -> BotRuntimeRoutingState:
    return BotRuntimeRoutingState.objects.create(
        bootstrap_mode=BotRuntimeRoutingState.BootstrapMode.V2_ACTIVE,
        maintenance_mode=BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE,
        calibration_routes=[],
        revision=revision,
        last_hourly_safety_window_end_at=hourly_cursor,
        last_daily_safety_window_end_at=daily_cursor,
    )


def _event(
    event_id: str,
    *,
    metric_name: str,
    occurred_at: datetime,
    dimensions: dict[str, str] | None = None,
    value: int | float | Decimal = 1,
) -> BotSafetyMetricEvent:
    return BotSafetyMetricEvent(
        event_id=event_id,
        metric_name=metric_name,
        occurred_at=occurred_at,
        dimensions=dimensions or {},
        value=Decimal(str(value)),
        payload_digest=sha256(event_id.encode("ascii")).hexdigest(),
    )


def _heartbeat_events(
    *,
    gap_stream: str | None = None,
    skip_offsets: tuple[int, ...] = (120,),
) -> list[BotSafetyMetricEvent]:
    events: list[BotSafetyMetricEvent] = []
    for stream in REQUIRED_HEARTBEAT_STREAMS:
        for offset in range(0, 3600, 120):
            if stream == gap_stream and offset in skip_offsets:
                continue
            occurred_at = HOURLY_START + timedelta(seconds=offset)
            events.append(
                _event(
                    f"heartbeat:{stream}:{offset}",
                    metric_name=SAFETY_HEARTBEAT_METRIC,
                    occurred_at=occurred_at,
                    dimensions={"stream": stream},
                )
            )
    return events


@pytest.mark.django_db
def test_aggregator_uses_half_open_window_and_h01_all_as_denominator() -> None:
    events = _heartbeat_events()
    events.extend(
        [
            _event(
                "hard-at-start",
                metric_name=HARD_CONSTRAINT_METRIC,
                occurred_at=HOURLY_START,
            ),
            _event(
                "economy-at-end",
                metric_name=ECONOMY_CAP_BREACH_METRIC,
                occurred_at=HOURLY_START + timedelta(hours=1),
            ),
            _event(
                "h01:all",
                metric_name=H01_CALLBACK_ATTEMPT_METRIC,
                occurred_at=HOURLY_START + timedelta(minutes=10),
                dimensions={"result": "all"},
            ),
            _event(
                "h01:degraded",
                metric_name=H01_CALLBACK_ATTEMPT_METRIC,
                occurred_at=HOURLY_START + timedelta(minutes=10),
                dimensions={"result": "degraded"},
            ),
        ]
    )
    BotSafetyMetricEvent.objects.bulk_create(events)

    snapshot = build_safety_window_snapshot(
        window_kind="hourly",
        window_start_at=HOURLY_START,
    )

    assert snapshot["event_count"] == 153
    assert snapshot["metrics"]["hard_constraint_violation_count"] == 1
    assert snapshot["metrics"]["economy_cap_breach_count"] == 0
    assert snapshot["metrics"]["h01_post_commit_attempt_count"] == 1
    assert snapshot["metrics"]["h01_post_commit_attempt_degraded_count"] == 1
    assert snapshot["metrics"]["h01_post_commit_attempt_degraded_rate"] == 1.0
    assert snapshot["heartbeat"]["complete"] is True


@pytest.mark.django_db
def test_aggregator_separates_safety_provider_failures_from_gameplay_hard_constraints() -> None:
    events = _heartbeat_events()
    events.extend(
        [
            _event(
                "metric-write-failure",
                metric_name=HARD_CONSTRAINT_METRIC,
                occurred_at=HOURLY_START + timedelta(minutes=5),
                dimensions={"reason": "safety_metric_write_failed"},
            ),
            _event(
                "provider-hard-failure",
                metric_name="virtual_player_safety_hard_violation",
                occurred_at=HOURLY_START + timedelta(minutes=6),
                dimensions={"reason": "event_id_payload_conflict"},
            ),
        ]
    )

    snapshot = build_safety_window_snapshot(
        window_kind="hourly",
        window_start_at=HOURLY_START,
        _events=events,
    )

    assert snapshot["metrics"]["hard_constraint_violation_count"] == 0
    assert snapshot["aggregation_errors"] == [
        "safety_metric_write_failed",
        "safety_provider_violation:event_id_payload_conflict",
    ]
    decision = evaluate_finalized_safety_window(_window(aggregation_errors=snapshot["aggregation_errors"]))
    assert decision.should_pause is True
    assert decision.pause_reasons == (
        "aggregation_error:safety_metric_write_failed",
        "aggregation_error:safety_provider_violation:event_id_payload_conflict",
    )


@pytest.mark.django_db
def test_aggregator_tolerates_240s_gap_and_marks_gap_over_300_seconds_incomplete() -> None:
    tolerated_snapshot = build_safety_window_snapshot(
        window_kind="hourly",
        window_start_at=HOURLY_START,
        _events=_heartbeat_events(gap_stream="safety_monitor", skip_offsets=(120,)),
    )
    assert tolerated_snapshot["heartbeat"]["complete"] is True
    assert tolerated_snapshot["heartbeat"]["max_allowed_gap_seconds"] == 300
    assert tolerated_snapshot["heartbeat"]["streams"]["safety_monitor"]["max_gap_seconds"] == 240

    BotSafetyMetricEvent.objects.bulk_create(_heartbeat_events(gap_stream="safety_monitor", skip_offsets=(120, 240)))

    snapshot = build_safety_window_snapshot(
        window_kind="hourly",
        window_start_at=HOURLY_START,
    )

    assert snapshot["heartbeat"]["complete"] is False
    assert snapshot["heartbeat"]["incomplete_streams"] == ["safety_monitor"]
    assert snapshot["heartbeat"]["streams"]["safety_monitor"]["max_gap_seconds"] == 360


@pytest.mark.django_db
@pytest.mark.parametrize("app_offset_seconds", [-120, 0.5, 120])
@pytest.mark.parametrize(
    "task",
    [
        virtual_player_tasks.aggregate_virtual_player_safety_task,
        virtual_player_tasks.monitor_virtual_player_safety_task,
    ],
)
def test_safety_tasks_finalize_with_database_clock_despite_application_clock_skew(
    monkeypatch, task, app_offset_seconds
) -> None:
    window = _window(finalized=False)
    _routing_state(hourly_cursor=HOURLY_START)
    BotSafetyMetricEvent.objects.bulk_create(_heartbeat_events())
    database_now = window.window_end_at + timedelta(minutes=5)
    monkeypatch.setattr(timezone, "now", lambda: database_now + timedelta(seconds=app_offset_seconds))
    monkeypatch.setattr(safety_provider, "_database_utc_now", lambda: database_now)
    monkeypatch.setattr(safety_monitor, "_database_utc_now", lambda: database_now)

    result = task.run()

    assert result["finalized_count"] == 1
    window.refresh_from_db()
    assert window.finalized_at == database_now
    assert window.snapshot["heartbeat"]["complete"] is True
    assert result["heartbeat"]["created"] is True


@pytest.mark.django_db
@pytest.mark.parametrize("run_cycle", [False, True])
def test_monitor_does_not_advance_cursors_before_database_grace(monkeypatch, run_cycle) -> None:
    window = _window(finalized=False)
    state = _routing_state(hourly_cursor=HOURLY_START)
    database_now = window.window_end_at + timedelta(minutes=5) - timedelta(microseconds=1)
    monkeypatch.setattr(timezone, "now", lambda: database_now + timedelta(seconds=1))
    monkeypatch.setattr(safety_provider, "_database_utc_now", lambda: database_now)
    monkeypatch.setattr(safety_monitor, "_database_utc_now", lambda: database_now)

    if run_cycle:
        cycle = safety_monitor.run_safety_monitor()
        assert cycle.finalized_windows == ()
        result = cycle.monitor
    else:
        result = monitor_finalized_safety_windows()

    assert result.decisions == ()
    state.refresh_from_db()
    window.refresh_from_db()
    assert state.last_hourly_safety_window_end_at == HOURLY_START
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    assert window.finalized_at is None


@pytest.mark.django_db
def test_due_finalizer_waits_until_exact_end_plus_five_minutes() -> None:
    window = _window(finalized=False)
    end_at = window.window_end_at

    early = finalize_due_safety_windows(now=end_at + timedelta(minutes=5) - timedelta(microseconds=1))
    exact = finalize_due_safety_windows(now=end_at + timedelta(minutes=5))

    assert early == ()
    assert len(exact) == 1
    assert exact[0].window_id == window.window_id
    window.refresh_from_db()
    assert window.finalized_at == end_at + timedelta(minutes=5)
    assert window.snapshot["window_start_at"] == _timestamp(HOURLY_START)
    assert window.snapshot["window_end_at"] == _timestamp(end_at)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("metric", "reason"),
    [
        ("hard_constraint_violation_count", "hard_constraint_violation"),
        ("economy_cap_breach_count", "economy_cap_breach"),
        ("duplicate_or_partial_commit_count", "duplicate_or_partial_commit"),
    ],
)
def test_immediate_count_thresholds_pause(metric: str, reason: str) -> None:
    window = _window(metrics={metric: 1})

    decision = evaluate_finalized_safety_window(window)

    assert decision.should_pause is True
    assert reason in decision.pause_reasons


@pytest.mark.django_db
def test_maintenance_requires_two_consecutive_hourly_rates_strictly_over_one_percent() -> None:
    first = _window(
        start_at=HOURLY_START,
        metrics={
            "maintenance_failure_count": 2,
            "maintenance_eligible_attempt_count": 100,
        },
    )
    second = _window(
        start_at=HOURLY_START + timedelta(hours=1),
        metrics={
            "maintenance_failure_count": 2,
            "maintenance_eligible_attempt_count": 100,
        },
    )
    exact = _window(
        start_at=HOURLY_START + timedelta(hours=2),
        metrics={
            "maintenance_failure_count": 1,
            "maintenance_eligible_attempt_count": 100,
        },
    )

    first_decision = evaluate_finalized_safety_window(first)
    second_decision = evaluate_finalized_safety_window(second, history=(first,))
    exact_decision = evaluate_finalized_safety_window(exact, history=(second,))

    assert "maintenance_failure_rate" not in first_decision.pause_reasons
    assert "maintenance_failure_rate" in second_decision.pause_reasons
    assert "maintenance_failure_rate" not in exact_decision.pause_reasons


@pytest.mark.django_db
def test_h01_degraded_rate_pauses_in_one_hour_and_is_strictly_greater() -> None:
    breached = _window(
        metrics={
            "h01_post_commit_attempt_degraded_count": 2,
            "h01_post_commit_attempt_count": 1000,
        }
    )
    exact = _window(
        start_at=HOURLY_START + timedelta(hours=1),
        metrics={
            "h01_post_commit_attempt_degraded_count": 1,
            "h01_post_commit_attempt_count": 1000,
        },
    )

    assert "h01_post_commit_attempt_degraded_rate" in (evaluate_finalized_safety_window(breached).pause_reasons)
    assert "h01_post_commit_attempt_degraded_rate" not in (evaluate_finalized_safety_window(exact).pause_reasons)


@pytest.mark.django_db
def test_performance_requires_three_contiguous_hourly_windows() -> None:
    windows = [
        _window(
            start_at=HOURLY_START + timedelta(hours=index),
            metrics={"performance_breach_count": 1},
        )
        for index in range(3)
    ]

    decision = evaluate_finalized_safety_window(windows[-1], history=reversed(windows[:-1]))

    assert "performance_breach" in decision.pause_reasons


@pytest.mark.django_db
def test_distribution_requires_same_scope_across_two_daily_windows() -> None:
    daily_start = HOURLY_START.replace(hour=0)
    shared_scope = {
        "policy_version": "1",
        "reference_snapshot_version": "3",
        "prestige_band": "middle",
        "breach_count": 1,
    }
    different_scope = {**shared_scope, "prestige_band": "senior"}
    previous = _window(kind="daily", start_at=daily_start, distribution=[shared_scope])
    repeated = _window(
        kind="daily",
        start_at=daily_start + timedelta(days=1),
        distribution=[shared_scope],
    )
    different = _window(
        kind="daily",
        start_at=daily_start + timedelta(days=2),
        distribution=[different_scope],
    )

    repeated_decision = evaluate_finalized_safety_window(repeated, history=(previous,))
    different_decision = evaluate_finalized_safety_window(different, history=(repeated,))

    assert any(reason.startswith("distribution_breach:1:3:middle") for reason in repeated_decision.pause_reasons)
    assert not any(reason.startswith("distribution_breach:") for reason in different_decision.pause_reasons)


@pytest.mark.django_db
@override_settings(VIRTUAL_PLAYER_ARENA_SAFETY_POLICY="legacy")
def test_arena_shortage_requires_persisted_baseline_and_strict_increase() -> None:
    baseline = [_arena_baseline()]
    equal = _window(
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.12,
            }
        ],
        baselines=baseline,
    )
    breached = _window(
        start_at=HOURLY_START + timedelta(hours=1),
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.120001,
            }
        ],
        baselines=baseline,
    )
    missing = _window(
        start_at=HOURLY_START + timedelta(hours=2),
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.01,
            }
        ],
    )
    cold_start_missing = _window(
        start_at=HOURLY_START + timedelta(hours=3),
        arena=[
            {
                "kind": "tournament",
                "prestige_band": "newbie",
                "sample_count": 1,
                "current_ratio_max": 0.9,
                "real_entry_count_min": 1,
            }
        ],
    )

    assert not any(
        reason.startswith("arena_shortage_absolute_increase")
        for reason in evaluate_finalized_safety_window(equal).pause_reasons
    )
    assert any(
        reason.startswith("arena_shortage_absolute_increase")
        for reason in evaluate_finalized_safety_window(breached).pause_reasons
    )
    assert any(
        reason.startswith("arena_shortage_baseline_missing")
        for reason in evaluate_finalized_safety_window(missing).pause_reasons
    )
    assert not any(
        reason.startswith("arena_shortage_baseline_missing")
        for reason in evaluate_finalized_safety_window(cold_start_missing).pause_reasons
    )


@pytest.mark.django_db
@pytest.mark.parametrize("expired", [False, True])
@override_settings(VIRTUAL_PLAYER_ARENA_SAFETY_POLICY="legacy")
def test_runtime_baseline_expiry_uses_database_clock(monkeypatch, expired) -> None:
    expires_at = HOURLY_START + timedelta(hours=2)
    database_now = expires_at if expired else expires_at - timedelta(microseconds=1)
    monkeypatch.setattr(timezone, "now", lambda: expires_at + timedelta(seconds=30))
    monkeypatch.setattr(safety_monitor, "_database_utc_now", lambda: database_now)
    window = _window(
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.01,
                "real_entry_count_min": 3,
            }
        ],
        baselines=[
            _arena_baseline(
                source=safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP,
                expires_at=expires_at,
                max_real_entry_count=3,
            )
        ],
    )

    decision = evaluate_finalized_safety_window(window)

    assert ("arena_shortage_baseline_expired:coop:junior" in decision.pause_reasons) is expired
    assert decision.should_pause is expired


@pytest.mark.django_db
@override_settings(VIRTUAL_PLAYER_ARENA_SAFETY_POLICY="legacy")
def test_expired_runtime_baseline_is_fail_closed() -> None:
    expires_at = HOURLY_START - timedelta(hours=1)
    window = _window(
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.01,
                "real_entry_count_min": 3,
            }
        ],
        baselines=[
            _arena_baseline(
                source=safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP,
                expires_at=expires_at,
                max_real_entry_count=3,
            )
        ],
    )

    decision = evaluate_finalized_safety_window(
        window,
        now=HOURLY_START + timedelta(minutes=5),
    )

    assert any(reason == "arena_shortage_baseline_expired:coop:junior" for reason in decision.pause_reasons)


@pytest.mark.django_db
@override_settings(VIRTUAL_PLAYER_ARENA_SAFETY_POLICY="legacy")
def test_runtime_baseline_population_exceeded_is_fail_closed() -> None:
    expires_at = HOURLY_START + timedelta(days=30)
    window = _window(
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 1,
                "current_ratio_max": 0.01,
                "real_entry_count_min": 5,
            }
        ],
        baselines=[
            _arena_baseline(
                source=safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP,
                expires_at=expires_at,
                max_real_entry_count=3,
            )
        ],
    )

    decision = evaluate_finalized_safety_window(
        window,
        now=HOURLY_START + timedelta(hours=1),
    )

    assert any(reason == "arena_shortage_baseline_population_exceeded:coop:junior" for reason in decision.pause_reasons)


@pytest.mark.django_db
def test_runtime_baseline_bootstrap_requires_repeated_mature_reserve_observations() -> None:
    _routing_state()
    arena = [
        {
            "kind": "tournament",
            "prestige_band": "newbie",
            "sample_count": 1,
            "current_ratio_max": 0.1,
            "real_entry_count_min": 3,
            "reserve_ready_count_min": 1,
            "reserve_training_count_max": 1,
        }
    ]
    windows = [_window(start_at=HOURLY_START + timedelta(hours=index), arena=arena) for index in range(3)]

    overrides = safety_monitor._bootstrap_missing_arena_baselines(
        windows[-1],
        history=windows[:-1],
    )

    scope = safety_monitor._ArenaScope("tournament", "newbie")
    assert overrides[scope].ratio == Decimal("0.1")
    baseline = BotArenaShortageBaseline.objects.get(mode="tournament", prestige_band="newbie")
    assert baseline.baseline_ratio == Decimal("0.100000000000")
    assert baseline.evidence_id.startswith("auto-bootstrap/tournament/newbie/")
    assert baseline.source == safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP
    assert baseline.expires_at is not None
    assert baseline.max_real_entry_count == 3

    decision = evaluate_finalized_safety_window(
        windows[-1],
        history=windows[:-1],
        baseline_overrides=overrides,
    )
    assert not any(reason.startswith("arena_shortage_baseline_missing") for reason in decision.pause_reasons)


@pytest.mark.django_db
def test_runtime_baseline_bootstrap_replaces_expired_persisted_baseline() -> None:
    _routing_state()
    safety_baselines.freeze_arena_shortage_baseline_runtime(
        mode="tournament",
        prestige_band="newbie",
        baseline_ratio="0.09",
        evidence_id="auto-bootstrap/tournament/newbie/20260701T000000Z",
        evidence_checksum="a" * 64,
        max_real_entry_count=2,
    )
    now = timezone.now()
    stored = BotArenaShortageBaseline.objects.get(mode="tournament", prestige_band="newbie")
    stored.frozen_at = now - timedelta(hours=2)
    stored.expires_at = now - timedelta(hours=1)
    stored.save(update_fields=["frozen_at", "expires_at"])

    arena = [
        {
            "kind": "tournament",
            "prestige_band": "newbie",
            "sample_count": 1,
            "current_ratio_max": 0.1,
            "real_entry_count_min": 3,
            "reserve_ready_count_min": 1,
            "reserve_training_count_max": 1,
        }
    ]
    windows = [_window(start_at=HOURLY_START + timedelta(hours=index), arena=arena) for index in range(3)]

    overrides = safety_monitor._bootstrap_missing_arena_baselines(
        windows[-1],
        history=windows[:-1],
    )

    scope = safety_monitor._ArenaScope("tournament", "newbie")
    assert overrides[scope].ratio == Decimal("0.1")
    baselines = list(BotArenaShortageBaseline.objects.all())
    assert len(baselines) == 1
    baseline = baselines[0]
    assert baseline.source == safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP
    assert baseline.baseline_ratio == Decimal("0.100000000000")
    assert baseline.evidence_id.startswith("auto-bootstrap/tournament/newbie/")
    assert baseline.evidence_id != "auto-bootstrap/tournament/newbie/20260701T000000Z"
    assert baseline.max_real_entry_count == 3
    assert baseline.expires_at > baseline.frozen_at


@pytest.mark.django_db
def test_runtime_baseline_bootstrap_allows_stable_early_game_shortage_ratio() -> None:
    _routing_state()
    arena = [
        {
            "kind": "tournament",
            "prestige_band": "newbie",
            "sample_count": 1,
            "current_ratio_max": 0.7,
            "real_entry_count_min": 3,
            "reserve_ready_count_min": 1,
            "reserve_training_count_max": 1,
        }
    ]
    windows = [_window(start_at=HOURLY_START + timedelta(hours=index), arena=arena) for index in range(3)]

    overrides = safety_monitor._bootstrap_missing_arena_baselines(
        windows[-1],
        history=windows[:-1],
    )

    scope = safety_monitor._ArenaScope("tournament", "newbie")
    assert overrides[scope].ratio == Decimal("0.7")
    baseline = BotArenaShortageBaseline.objects.get(mode="tournament", prestige_band="newbie")
    assert baseline.baseline_ratio == Decimal("0.700000000000")
    assert baseline.source == safety_baselines.BASELINE_SOURCE_RUNTIME_BOOTSTRAP
    assert baseline.expires_at is not None
    assert baseline.max_real_entry_count == 3


@pytest.mark.django_db
def test_runtime_baseline_bootstrap_allows_stable_cold_start_shortage_ratio() -> None:
    _routing_state()
    arena = [
        {
            "kind": "tournament",
            "prestige_band": "newbie",
            "sample_count": 1,
            "current_ratio_max": 0.9,
            "real_entry_count_min": 1,
            "reserve_ready_count_min": 3,
            "reserve_training_count_max": 24,
        }
    ]
    windows = [_window(start_at=HOURLY_START + timedelta(hours=index), arena=arena) for index in range(3)]

    overrides = safety_monitor._bootstrap_missing_arena_baselines(
        windows[-1],
        history=windows[:-1],
    )

    scope = safety_monitor._ArenaScope("tournament", "newbie")
    assert overrides[scope].ratio == Decimal("0.9")
    baseline = BotArenaShortageBaseline.objects.get(mode="tournament", prestige_band="newbie")
    assert baseline.baseline_ratio == Decimal("0.900000000000")
    assert baseline.max_real_entry_count == 1


@pytest.mark.django_db
def test_runtime_baseline_bootstrap_does_not_relax_for_mixed_population_history() -> None:
    _routing_state()
    early_game = {
        "kind": "tournament",
        "prestige_band": "newbie",
        "sample_count": 1,
        "current_ratio_max": 0.7,
        "real_entry_count_min": 3,
        "reserve_ready_count_min": 1,
        "reserve_training_count_max": 1,
    }
    mature_population = {**early_game, "real_entry_count_min": 11}
    windows = [
        _window(start_at=HOURLY_START, arena=early_game),
        _window(start_at=HOURLY_START + timedelta(hours=1), arena=mature_population),
        _window(start_at=HOURLY_START + timedelta(hours=2), arena=early_game),
    ]

    overrides = safety_monitor._bootstrap_missing_arena_baselines(
        windows[-1],
        history=windows[:-1],
    )

    assert overrides == {}
    assert not BotArenaShortageBaseline.objects.exists()


@pytest.mark.django_db
def test_arena_shortage_rejects_invalid_baseline_provenance() -> None:
    baseline = _arena_baseline()
    baseline["payload_digest"] = "b" * 64
    window = _window(baselines=[baseline])

    with pytest.raises(
        safety_monitor.InvalidSafetySnapshotError,
        match="arena baseline payload digest differs",
    ):
        evaluate_finalized_safety_window(window)


def test_builder_writes_v3_safety_window_snapshot() -> None:
    snapshot = build_safety_window_snapshot(
        window_kind="hourly",
        window_start_at=HOURLY_START,
        _events=[],
    )

    assert snapshot["schema_version"] == safety_monitor.SAFETY_SNAPSHOT_SCHEMA_VERSION == 3


@pytest.mark.django_db
def test_v1_legacy_arena_snapshot_without_sample_count_parses() -> None:
    window = _window(
        schema_version=1,
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "current_ratio_max": 0.1,
            }
        ],
        baselines=[_arena_baseline(schema_version=1)],
    )

    facts = safety_monitor._parse_window_facts(window)
    scope = safety_monitor._ArenaScope("coop", "junior")
    assert facts.arena_ratios[scope].sample_count == 1

    decision = evaluate_finalized_safety_window(window)
    assert not any(reason.startswith("arena_shortage") for reason in decision.pause_reasons)


@pytest.mark.django_db
def test_v1_legacy_arena_snapshot_still_rejects_invalid_sample_count() -> None:
    window = _window(
        schema_version=1,
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "sample_count": 0,
                "current_ratio_max": 0.1,
            }
        ],
    )

    with pytest.raises(
        safety_monitor.InvalidSafetySnapshotError,
        match="arena sample_count must be a positive integer",
    ):
        evaluate_finalized_safety_window(window)


@pytest.mark.django_db
def test_v2_arena_snapshot_without_sample_count_is_rejected() -> None:
    window = _window(
        schema_version=2,
        arena=[
            {
                "kind": "coop",
                "prestige_band": "junior",
                "current_ratio_max": 0.1,
            }
        ],
    )

    with pytest.raises(
        safety_monitor.InvalidSafetySnapshotError,
        match="arena sample_count must be a positive integer",
    ):
        evaluate_finalized_safety_window(window)


@pytest.mark.django_db
def test_zero_denominators_need_complete_heartbeat() -> None:
    complete = _window()
    incomplete = _window(
        start_at=HOURLY_START + timedelta(hours=1),
        incomplete_streams=("maintenance_attempt_emitter",),
    )

    complete_decision = evaluate_finalized_safety_window(complete)
    incomplete_decision = evaluate_finalized_safety_window(incomplete)

    assert complete_decision.should_pause is False
    assert incomplete_decision.pause_reasons == ("heartbeat_incomplete:maintenance_attempt_emitter",)


@pytest.mark.django_db
def test_monitor_reads_only_finalized_windows() -> None:
    _routing_state()
    finalized = _window(start_at=HOURLY_START)
    open_window = _window(start_at=HOURLY_START + timedelta(hours=1), finalized=False)

    result = monitor_finalized_safety_windows(now=finalized.window_end_at + timedelta(minutes=5))

    assert [decision.window_id for decision in result.decisions] == [finalized.window_id]
    assert result.consumed_count == 1
    open_window.refresh_from_db()
    assert open_window.finalized_at is None


@pytest.mark.django_db
def test_monitor_fails_closed_when_no_finalized_window_exists() -> None:
    state = _routing_state()
    now = HOURLY_START + timedelta(hours=1, minutes=5)

    result = monitor_finalized_safety_windows(now=now)

    assert result.paused is True
    assert result.decisions[0].window_id == "hourly:20260727T010000Z"
    assert result.decisions[0].pause_reasons == ("missing_finalized_hourly_window",)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_planned_restart_consumes_missing_hourly_window_without_repausing() -> None:
    state = _routing_state()
    state.maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED
    state.pause_reason = runtime_configs.PLANNED_RESTART_PAUSE_REASON
    state.paused_from_maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    state.save(update_fields=["maintenance_mode", "pause_reason", "paused_from_maintenance_mode", "updated_at"])

    result = monitor_finalized_safety_windows(
        now=HOURLY_START + timedelta(hours=1, minutes=5),
        limit=1,
    )

    assert result.paused is False
    assert result.decisions[0].should_pause is False
    assert result.decisions[0].pause_reasons == ()
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED
    assert state.pause_reason == runtime_configs.PLANNED_RESTART_PAUSE_REASON
    assert state.safety_clean_window_kind == "hourly"
    assert state.safety_clean_window_streak == 1


@pytest.mark.django_db
def test_planned_restart_does_not_mask_hard_safety_violation() -> None:
    state = _routing_state()
    state.maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED
    state.pause_reason = runtime_configs.PLANNED_RESTART_PAUSE_REASON
    state.paused_from_maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    state.save(update_fields=["maintenance_mode", "pause_reason", "paused_from_maintenance_mode", "updated_at"])
    window = _window(metrics={"hard_constraint_violation_count": 1})

    result = monitor_finalized_safety_windows(
        now=window.window_end_at + timedelta(minutes=5),
        limit=1,
    )

    assert result.paused is True
    assert result.decisions[0].pause_reasons == ("hard_constraint_violation",)
    state.refresh_from_db()
    assert state.pause_reason == "hard_constraint_violation"


@pytest.mark.django_db
def test_monitor_checks_missing_daily_window_independently() -> None:
    latest_hourly_end = HOURLY_START + timedelta(hours=1)
    _routing_state(
        hourly_cursor=latest_hourly_end,
        daily_cursor=None,
    )

    result = monitor_finalized_safety_windows(now=latest_hourly_end + timedelta(minutes=5))

    assert result.decisions[0].window_kind == "daily"
    assert result.decisions[0].pause_reasons == ("missing_finalized_daily_window",)
    assert result.paused is True


@pytest.mark.django_db
def test_monitor_fails_closed_on_intermediate_window_gap() -> None:
    cursor = HOURLY_START + timedelta(hours=1)
    _routing_state(hourly_cursor=cursor)
    after_gap = _window(start_at=HOURLY_START + timedelta(hours=2))

    result = monitor_finalized_safety_windows(now=after_gap.window_end_at + timedelta(minutes=5))

    assert result.decisions[0].pause_reasons == ("missing_finalized_hourly_window",)
    assert result.paused is True


@pytest.mark.django_db
def test_monitor_reloads_routing_after_first_cas_conflict(monkeypatch) -> None:
    _routing_state()
    window = _window()
    original_apply = runtime_configs.apply_virtual_player_safety_decision
    calls = 0

    def conflict_once(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise runtime_configs.RuntimeRoutingConflict("revision changed")
        return original_apply(**kwargs)

    monkeypatch.setattr(
        runtime_configs,
        "apply_virtual_player_safety_decision",
        conflict_once,
    )

    result = monitor_finalized_safety_windows(
        now=window.window_end_at + timedelta(minutes=5),
        max_cas_retries=3,
    )

    assert calls == 2
    assert result.cas_conflicts == 1
    assert result.consumed_count == 1


@pytest.mark.django_db
def test_monitor_stops_after_bounded_cas_conflicts(monkeypatch) -> None:
    _routing_state()
    window = _window()
    calls = 0

    def always_conflict(**_kwargs):
        nonlocal calls
        calls += 1
        raise runtime_configs.RuntimeRoutingConflict("revision changed")

    monkeypatch.setattr(
        runtime_configs,
        "apply_virtual_player_safety_decision",
        always_conflict,
    )

    with pytest.raises(SafetyDecisionConflictExhausted, match="3 times"):
        monitor_finalized_safety_windows(
            now=window.window_end_at + timedelta(minutes=5),
            max_cas_retries=3,
        )

    assert calls == 3


def test_monitor_has_no_direct_safety_model_dml() -> None:
    core_dir = Path(__file__).resolve().parents[1] / "gameplay/services/virtual_player_core"
    for filename in ("safety_monitor.py", "safety_monitor_snapshot.py", "safety_monitor_evaluation.py"):
        source_path = core_dir / filename
        source = source_path.read_text(encoding="utf-8")

        assert (
            find_model_dml(
                source,
                model_name="BotSafetyMetricEvent",
                filename=str(source_path),
            )
            == ()
        )
        assert (
            find_model_dml(
                source,
                model_name="BotSafetyMetricWindow",
                filename=str(source_path),
            )
            == ()
        )


@pytest.mark.django_db
def test_non_recoverable_pause_notifies_superusers_with_cooldown(django_user_model) -> None:
    from django.core.cache import cache

    from gameplay.models import Manor, Message
    from gameplay.services.virtual_player_core.safety_monitor import _notify_admins_on_non_recoverable_pause

    cache.clear()
    admin = django_user_model.objects.create_user(
        username="vp_alert_admin",
        password="pass",
        is_superuser=True,
        is_staff=True,
    )
    admin_manor = Manor.objects.get(user=admin)

    state = _routing_state()
    state.maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED
    state.pause_reason = "duplicate_or_partial_commit"
    state.paused_from_maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    state.save(update_fields=["maintenance_mode", "pause_reason", "paused_from_maintenance_mode", "updated_at"])

    routing = runtime_configs.read_virtual_player_routing()
    # 首次进入不可自动恢复暂停，应向超管庄园发送 1 条系统告警
    assert _notify_admins_on_non_recoverable_pause(routing, window_id="hourly:20261125T140000Z") is True
    assert (
        Message.objects.filter(manor=admin_manor, kind=Message.Kind.SYSTEM, title__contains="虚拟玩家维护").count() == 1
    )

    # 6 小时冷却期内重复触发不再刷屏
    assert _notify_admins_on_non_recoverable_pause(routing, window_id="hourly:20261125T150000Z") is False
    assert (
        Message.objects.filter(manor=admin_manor, kind=Message.Kind.SYSTEM, title__contains="虚拟玩家维护").count() == 1
    )

    # 可自动恢复原因（planned_restart）不触发不可恢复告警
    state.pause_reason = runtime_configs.PLANNED_RESTART_PAUSE_REASON
    state.save(update_fields=["pause_reason", "updated_at"])
    recoverable_routing = runtime_configs.read_virtual_player_routing()
    assert _notify_admins_on_non_recoverable_pause(recoverable_routing, window_id="hourly:20261125T160000Z") is False


@pytest.mark.django_db
def test_maintenance_attempt_closes_terminal_on_base_exception_interrupt(monkeypatch) -> None:
    from types import SimpleNamespace

    from gameplay.models import BotSafetyMetricEvent
    from gameplay.services.virtual_player_core import maintenance
    from gameplay.services.virtual_player_core.contracts import MaintenanceTrigger
    from gameplay.services.virtual_player_core.safety_metrics import (
        MAINTENANCE_ATTEMPT_METRIC,
        MaintenanceAttemptResult,
    )

    monkeypatch.setattr(
        maintenance,
        "check_v2_development_write_preflight",
        lambda **_kw: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(
        maintenance,
        "_run_v2_maintenance_attempt",
        lambda **_kw: (_ for _ in ()).throw(SystemExit(15)),
    )

    with pytest.raises(SystemExit):
        maintenance.maintain_virtual_player_v2(
            999999,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            operation_id="arena-growth-sigterm-test",
            attempt_ordinal=1,
            now=timezone.now(),
        )

    events = {
        e.event_id: e.dimensions
        for e in BotSafetyMetricEvent.objects.filter(
            metric_name=MAINTENANCE_ATTEMPT_METRIC,
            event_id__startswith="maintenance:arena-growth-sigterm-test:1:",
        )
    }
    assert "maintenance:arena-growth-sigterm-test:1:started" in events
    assert "maintenance:arena-growth-sigterm-test:1:terminal" in events
    assert events["maintenance:arena-growth-sigterm-test:1:terminal"]["result"] == MaintenanceAttemptResult.PAUSED.value


@pytest.mark.django_db
def test_daily_window_deduplicates_incidents_already_covered_by_all_24_hourly_windows() -> None:
    day_start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    for hour in range(24):
        hour_start = day_start + timedelta(hours=hour)
        if hour == 2:
            _window(start_at=hour_start, metrics={"duplicate_or_partial_commit_count": 1})
        elif hour == 3:
            _window(start_at=hour_start, incomplete_streams=("safety_monitor",))
        else:
            _window(start_at=hour_start)

    _window(
        kind="daily",
        start_at=day_start,
        metrics={"duplicate_or_partial_commit_count": 1},
        incomplete_streams=("safety_monitor",),
    )
    # 00:00..22:00 小时窗口已消费且人工恢复为 v2_active；23:00 小时窗口与 daily 窗口在本次同批消费。
    state = _routing_state(
        hourly_cursor=day_end - timedelta(hours=1),
        daily_cursor=day_start,
    )

    result = monitor_finalized_safety_windows(now=day_end + timedelta(minutes=5))

    assert result.paused is False
    assert [decision.window_kind for decision in result.decisions] == ["hourly", "daily"]
    assert all(decision.should_pause is False for decision in result.decisions)
    assert all(decision.pause_reasons == () for decision in result.decisions)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    assert state.last_daily_safety_window_end_at == day_end
    assert state.last_hourly_safety_window_end_at == day_end


@pytest.mark.django_db
def test_daily_window_keeps_uncovered_or_incomplete_hourly_day_fail_closed() -> None:
    day_start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    # 24 个小时窗口全部干净，未覆盖 daily 自身的 duplicate_or_partial_commit；仍须 fail-closed。
    for hour in range(24):
        _window(start_at=day_start + timedelta(hours=hour))
    _window(
        kind="daily",
        start_at=day_start,
        metrics={"duplicate_or_partial_commit_count": 1},
    )
    state = _routing_state(
        hourly_cursor=day_end,
        daily_cursor=day_start,
    )

    result = monitor_finalized_safety_windows(now=day_end + timedelta(minutes=5))

    assert result.paused is True
    assert result.decisions[0].pause_reasons == ("duplicate_or_partial_commit",)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_maintenance_pre_commit_and_lock_rollback_database_errors_record_failed_not_commit_uncertain(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from django.db import OperationalError

    from gameplay.models import BotSafetyMetricEvent
    from gameplay.services.virtual_player_core import maintenance
    from gameplay.services.virtual_player_core.contracts import MaintenanceTrigger
    from gameplay.services.virtual_player_core.safety_metrics import (
        MAINTENANCE_ATTEMPT_METRIC,
        MaintenanceAttemptResult,
    )

    monkeypatch.setattr(
        maintenance,
        "check_v2_development_write_preflight",
        lambda **_kw: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(
        maintenance,
        "_run_v2_maintenance_attempt",
        lambda **_kw: (_ for _ in ()).throw(OperationalError(2013, "Lost connection to server during query")),
    )
    planning_snapshot = SimpleNamespace(
        profile=SimpleNamespace(policy_version=2),
        policy_release=None,
        grain_template=None,
    )

    # SCHEDULED policy-2 在 outer transaction.atomic() 提交前抛 2013：事务必未提交，应记 FAILED。
    with pytest.raises(OperationalError) as scheduled_exc:
        maintenance.maintain_virtual_player_v2(
            999991,
            trigger=MaintenanceTrigger.SCHEDULED,
            operation_id="sched-pre-commit-2013",
            attempt_ordinal=1,
            now=timezone.now(),
            _planning_snapshot=planning_snapshot,
        )
    assert getattr(scheduled_exc.value, "_vp_commit_known_rolled_back", False) is True
    sched_terminal = BotSafetyMetricEvent.objects.get(
        metric_name=MAINTENANCE_ATTEMPT_METRIC,
        event_id="maintenance:sched-pre-commit-2013:1:terminal",
    )
    assert sched_terminal.dimensions["result"] == MaintenanceAttemptResult.FAILED.value

    # ARENA_ACCELERATION 无外层 atomic() 时，2013 仍保持 COMMIT_UNCERTAIN。
    with pytest.raises(OperationalError):
        maintenance.maintain_virtual_player_v2(
            999992,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            operation_id="arena-uncertain-2013",
            attempt_ordinal=1,
            now=timezone.now(),
        )
    arena_uncertain = BotSafetyMetricEvent.objects.get(
        metric_name=MAINTENANCE_ATTEMPT_METRIC,
        event_id="maintenance:arena-uncertain-2013:1:terminal",
    )
    assert arena_uncertain.dimensions["result"] == MaintenanceAttemptResult.COMMIT_UNCERTAIN.value

    # MySQL 1213 死锁由 InnoDB 保证回滚，即使在 ARENA_ACCELERATION 也记 FAILED 而非 COMMIT_UNCERTAIN。
    monkeypatch.setattr(
        maintenance,
        "_run_v2_maintenance_attempt",
        lambda **_kw: (_ for _ in ()).throw(
            OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")
        ),
    )
    with pytest.raises(OperationalError):
        maintenance.maintain_virtual_player_v2(
            999993,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            operation_id="arena-deadlock-1213",
            attempt_ordinal=1,
            now=timezone.now(),
        )
    arena_deadlock = BotSafetyMetricEvent.objects.get(
        metric_name=MAINTENANCE_ATTEMPT_METRIC,
        event_id="maintenance:arena-deadlock-1213:1:terminal",
    )
    assert arena_deadlock.dimensions["result"] == MaintenanceAttemptResult.FAILED.value


def _seed_heartbeats(
    *,
    start_at: datetime,
    end_at: datetime,
    skip_intervals: tuple[tuple[datetime, datetime], ...] = (),
    step_minutes: int = 2,
    streams: tuple[str, ...] = REQUIRED_HEARTBEAT_STREAMS,
) -> None:
    rows: list[BotSafetyMetricEvent] = []
    cursor = start_at
    while cursor < end_at:
        if not any(skip_start <= cursor < skip_end for skip_start, skip_end in skip_intervals):
            for stream in streams:
                event_id = f"hb:{stream}:{cursor.strftime('%Y%m%dT%H%M%SZ')}"
                rows.append(
                    BotSafetyMetricEvent(
                        event_id=event_id,
                        metric_name=SAFETY_HEARTBEAT_METRIC,
                        occurred_at=cursor,
                        dimensions={"stream": stream},
                        value=Decimal("1"),
                        payload_digest=sha256(event_id.encode("ascii")).hexdigest(),
                    )
                )
        cursor += timedelta(minutes=step_minutes)
    BotSafetyMetricEvent.objects.bulk_create(rows)


def _finalized_window_from_events(*, kind: str, start_at: datetime) -> BotSafetyMetricWindow:
    end_at = start_at + (timedelta(hours=1) if kind == "hourly" else timedelta(days=1))
    snapshot = build_safety_window_snapshot(window_kind=kind, window_start_at=start_at)
    return BotSafetyMetricWindow.objects.create(
        window_id=f"{kind}:{start_at.strftime('%Y%m%dT%H%M%SZ')}",
        kind=kind,
        window_start_at=start_at,
        window_end_at=end_at,
        snapshot=snapshot,
        snapshot_digest=_snapshot_digest(snapshot),
        finalized_at=end_at + timedelta(minutes=5),
    )


@pytest.mark.django_db
def test_planned_restart_resumed_early_exempts_in_fence_hourly_heartbeat_gap(monkeypatch) -> None:
    from types import SimpleNamespace

    from gameplay.services.virtual_player_core import runtime_routing

    hour_start = datetime(2026, 7, 27, 11, 0, tzinfo=UTC)
    hour_end = hour_start + timedelta(hours=1)
    restart_started = hour_start + timedelta(minutes=40)
    restart_ended = hour_start + timedelta(minutes=46)
    state = _routing_state(hourly_cursor=hour_start)

    clock = iter((restart_started, restart_ended))
    monkeypatch.setattr(runtime_routing, "database_utc_now", lambda: next(clock))
    monkeypatch.setattr(
        "gameplay.services.virtual_player_core.safety_preflight.check_v2_development_write_preflight",
        lambda **_kw: SimpleNamespace(allowed=True, reason=""),
    )

    paused = runtime_configs.prepare_virtual_player_planned_restart_operation(
        expected_revision=state.revision,
        apply=True,
    ).snapshot
    assert paused.last_planned_restart_started_at == restart_started
    assert paused.last_planned_restart_ended_at is None

    resumed = runtime_configs.transition_virtual_player_routing(
        expected_revision=paused.revision,
        bootstrap_mode=paused.bootstrap_mode,
        maintenance_mode=runtime_configs.MaintenanceMode.V2_ACTIVE,
        calibration_routes=(),
        expected_maintenance_mode=runtime_configs.MaintenanceMode.V2_PAUSED,
        expected_pause_reason=runtime_configs.PLANNED_RESTART_PAUSE_REASON,
        resume_paused=True,
    )
    assert resumed.last_planned_restart_started_at == restart_started
    assert resumed.last_planned_restart_ended_at == restart_ended

    _seed_heartbeats(
        start_at=hour_start,
        end_at=hour_end,
        skip_intervals=((restart_started, restart_ended + timedelta(minutes=1)),),
    )
    _finalized_window_from_events(kind="hourly", start_at=hour_start)

    result = monitor_finalized_safety_windows(now=hour_end + timedelta(minutes=5), limit=1)
    assert result.paused is False
    assert result.decisions[0].should_pause is False
    assert result.decisions[0].pause_reasons == ()
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    assert state.last_hourly_safety_window_end_at == hour_end


@pytest.mark.django_db
def test_planned_restart_resumed_early_fails_closed_on_out_of_fence_outage() -> None:
    hour_start = datetime(2026, 7, 27, 11, 0, tzinfo=UTC)
    hour_end = hour_start + timedelta(hours=1)
    restart_started = hour_start + timedelta(minutes=40)
    restart_ended = hour_start + timedelta(minutes=46)
    state = _routing_state(hourly_cursor=hour_start)
    state.last_planned_restart_started_at = restart_started
    state.last_planned_restart_ended_at = restart_ended
    state.save(update_fields=["last_planned_restart_started_at", "last_planned_restart_ended_at", "updated_at"])

    # 11:10..11:25 存在围栏外无故断档，同时 11:40..11:46 是计划重启；必须 fail-closed。
    _seed_heartbeats(
        start_at=hour_start,
        end_at=hour_end,
        skip_intervals=(
            (hour_start + timedelta(minutes=10), hour_start + timedelta(minutes=25)),
            (restart_started, restart_ended),
        ),
    )
    _finalized_window_from_events(kind="hourly", start_at=hour_start)

    result = monitor_finalized_safety_windows(now=hour_end + timedelta(minutes=5), limit=1)
    assert result.paused is True
    assert all(reason.startswith("heartbeat_incomplete:") for reason in result.decisions[0].pause_reasons)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_planned_restart_resumed_early_fails_closed_on_hard_violation_even_in_fence() -> None:
    hour_start = datetime(2026, 7, 27, 11, 0, tzinfo=UTC)
    hour_end = hour_start + timedelta(hours=1)
    restart_started = hour_start + timedelta(minutes=40)
    restart_ended = hour_start + timedelta(minutes=46)
    state = _routing_state(hourly_cursor=hour_start)
    state.last_planned_restart_started_at = restart_started
    state.last_planned_restart_ended_at = restart_ended
    state.save(update_fields=["last_planned_restart_started_at", "last_planned_restart_ended_at", "updated_at"])

    _seed_heartbeats(
        start_at=hour_start,
        end_at=hour_end,
        skip_intervals=((restart_started, restart_ended),),
    )
    BotSafetyMetricEvent.objects.create(
        event_id="hard-violation-in-restart-hour",
        metric_name=HARD_CONSTRAINT_METRIC,
        occurred_at=hour_start + timedelta(minutes=5),
        dimensions={"reason": "test_hard"},
        value=Decimal("1"),
        payload_digest=sha256(b"hard-violation-in-restart-hour").hexdigest(),
    )
    _finalized_window_from_events(kind="hourly", start_at=hour_start)

    result = monitor_finalized_safety_windows(now=hour_end + timedelta(minutes=5), limit=1)
    assert result.paused is True
    assert "hard_constraint_violation" in result.decisions[0].pause_reasons
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_daily_window_deduplicates_heartbeat_gap_with_audited_missing_hourly_slot() -> None:
    from gameplay.models import BotSafetyDecisionAudit

    day_start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    missing_hour_start = day_start + timedelta(hours=9)
    missing_hour_end = missing_hour_start + timedelta(hours=1)

    _seed_heartbeats(
        start_at=day_start,
        end_at=day_end,
        skip_intervals=((missing_hour_start, missing_hour_end),),
        step_minutes=4,
    )
    for hour in range(24):
        if hour == 9:
            continue
        _finalized_window_from_events(kind="hourly", start_at=day_start + timedelta(hours=hour))
    _finalized_window_from_events(kind="daily", start_at=day_start)

    BotSafetyDecisionAudit.objects.create(
        window_id=f"hourly:{missing_hour_start.strftime('%Y%m%dT%H%M%SZ')}",
        policy_version="test",
        policy_mode="scoped",
        reasons=[],
        effective_pause=False,
        scoped_pause=False,
        previous_mode=BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED,
        resulting_mode=BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED,
        previous_reason=runtime_configs.PLANNED_RESTART_PAUSE_REASON,
        resulting_reason=runtime_configs.PLANNED_RESTART_PAUSE_REASON,
        previous_revision=1,
        resulting_revision=2,
    )
    state = _routing_state(hourly_cursor=day_end, daily_cursor=day_start)

    result = monitor_finalized_safety_windows(now=day_end + timedelta(minutes=5))
    assert result.paused is False
    assert [decision.window_kind for decision in result.decisions] == ["daily"]
    assert result.decisions[0].pause_reasons == ()
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    assert state.last_daily_safety_window_end_at == day_end


@pytest.mark.django_db
def test_daily_window_with_missing_hourly_slot_fails_closed_on_uncovered_gap_or_unaudited_slot() -> None:
    from gameplay.models import BotSafetyDecisionAudit

    day_start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    missing_hour_start = day_start + timedelta(hours=9)
    missing_hour_end = missing_hour_start + timedelta(hours=1)
    # 14:56..15:04 跨整点 8 分钟断档：14:00 和 15:00 两个小时各自边界 <= 4 分钟都不报错，但在 daily 合并超标。
    uncovered_start = day_start + timedelta(hours=14, minutes=56, seconds=1)
    uncovered_end = day_start + timedelta(hours=15, minutes=4)

    _seed_heartbeats(
        start_at=day_start,
        end_at=day_end,
        skip_intervals=((missing_hour_start, missing_hour_end), (uncovered_start, uncovered_end)),
        step_minutes=4,
    )
    for hour in range(24):
        if hour == 9:
            continue
        _finalized_window_from_events(kind="hourly", start_at=day_start + timedelta(hours=hour))
    _finalized_window_from_events(kind="daily", start_at=day_start)

    BotSafetyDecisionAudit.objects.create(
        window_id=f"hourly:{missing_hour_start.strftime('%Y%m%dT%H%M%SZ')}",
        policy_version="test",
        policy_mode="scoped",
        reasons=[],
        effective_pause=False,
        scoped_pause=False,
        previous_mode=BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED,
        resulting_mode=BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED,
        previous_reason=runtime_configs.PLANNED_RESTART_PAUSE_REASON,
        resulting_reason=runtime_configs.PLANNED_RESTART_PAUSE_REASON,
        previous_revision=1,
        resulting_revision=2,
    )
    state = _routing_state(hourly_cursor=day_end, daily_cursor=day_start)

    result = monitor_finalized_safety_windows(now=day_end + timedelta(minutes=5))
    assert result.paused is True
    assert all(reason.startswith("heartbeat_incomplete:") for reason in result.decisions[0].pause_reasons)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_daily_window_with_unaudited_missing_hourly_slot_fails_closed() -> None:
    day_start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)
    missing_hour_start = day_start + timedelta(hours=9)
    missing_hour_end = missing_hour_start + timedelta(hours=1)

    _seed_heartbeats(
        start_at=day_start,
        end_at=day_end,
        skip_intervals=((missing_hour_start, missing_hour_end),),
        step_minutes=4,
    )
    for hour in range(24):
        if hour == 9:
            continue
        _finalized_window_from_events(kind="hourly", start_at=day_start + timedelta(hours=hour))
    _finalized_window_from_events(kind="daily", start_at=day_start)
    # 未写入缺失小时的 BotSafetyDecisionAudit 记录：即使游标已越过，仍须 fail-closed。
    state = _routing_state(hourly_cursor=day_end, daily_cursor=day_start)

    result = monitor_finalized_safety_windows(now=day_end + timedelta(minutes=5))
    assert result.paused is True
    assert all(reason.startswith("heartbeat_incomplete:") for reason in result.decisions[0].pause_reasons)
    state.refresh_from_db()
    assert state.maintenance_mode == BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED


@pytest.mark.django_db
def test_planned_restart_gap_never_skips_post_gap_hard_violation_or_exempts_unrelated_outage() -> None:
    # 场景 1：10:00..11:00 因计划重启缺失，11:00..12:00 已定稿但含硬约束违规 -> 绝不可因重启围栏跳过违规窗口
    hour_10 = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    hour_11 = hour_10 + timedelta(hours=1)
    hour_12 = hour_11 + timedelta(hours=1)
    state = _routing_state(hourly_cursor=hour_10)
    state.last_planned_restart_started_at = hour_10 + timedelta(minutes=20)
    state.last_planned_restart_ended_at = hour_10 + timedelta(minutes=40)
    state.save(update_fields=["last_planned_restart_started_at", "last_planned_restart_ended_at", "updated_at"])

    _window(start_at=hour_11, metrics={"hard_constraint_violation_count": 1})

    result = monitor_finalized_safety_windows(now=hour_12 + timedelta(minutes=5), limit=4)
    assert len(result.decisions) == 2
    assert result.decisions[0].window_id == "hourly:20260727T100000Z"
    assert result.decisions[0].should_pause is False
    assert result.decisions[1].window_id == "hourly:20260727T110000Z"
    assert result.decisions[1].should_pause is True
    assert "hard_constraint_violation" in result.decisions[1].pause_reasons
    assert result.paused is True

    # 场景 2：08:00..13:00 缺失 5 小时，而 12:05..12:07 仅有 2 分钟计划重启 -> 必须在首段无关缺口 08:00..09:00 立刻 fail-closed
    hour_08 = datetime(2026, 7, 28, 8, 0, tzinfo=UTC)
    hour_12_b = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    hour_13_b = hour_12_b + timedelta(hours=1)
    state.maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    state.pause_reason = ""
    state.last_hourly_safety_window_end_at = hour_08
    state.last_planned_restart_started_at = hour_12_b + timedelta(minutes=5)
    state.last_planned_restart_ended_at = hour_12_b + timedelta(minutes=7)
    state.save(
        update_fields=[
            "maintenance_mode",
            "pause_reason",
            "last_hourly_safety_window_end_at",
            "last_planned_restart_started_at",
            "last_planned_restart_ended_at",
            "updated_at",
        ]
    )

    outage_res = monitor_finalized_safety_windows(now=hour_13_b + timedelta(minutes=5), limit=6)
    assert outage_res.paused is True
    assert outage_res.decisions[0].window_id == "hourly:20260728T080000Z"
    assert outage_res.decisions[0].pause_reasons == ("missing_finalized_hourly_window",)


@pytest.mark.django_db
def test_hard_violation_during_planned_restart_closes_restart_window_end() -> None:
    hour_start = datetime(2026, 7, 29, 10, 0, tzinfo=UTC)
    restart_started = hour_start + timedelta(minutes=10)
    state = _routing_state(hourly_cursor=hour_start)
    state.maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_PAUSED
    state.pause_reason = runtime_configs.PLANNED_RESTART_PAUSE_REASON
    state.paused_from_maintenance_mode = BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE
    state.last_planned_restart_started_at = restart_started
    state.last_planned_restart_ended_at = None
    state.save(
        update_fields=[
            "maintenance_mode",
            "pause_reason",
            "paused_from_maintenance_mode",
            "last_planned_restart_started_at",
            "last_planned_restart_ended_at",
            "updated_at",
        ]
    )
    window = _window(start_at=hour_start, metrics={"hard_constraint_violation_count": 1})

    result = monitor_finalized_safety_windows(now=window.window_end_at + timedelta(minutes=5), limit=1)
    assert result.paused is True
    state.refresh_from_db()
    assert state.pause_reason == "hard_constraint_violation"
    assert state.last_planned_restart_ended_at is not None
    assert state.last_planned_restart_ended_at >= restart_started
