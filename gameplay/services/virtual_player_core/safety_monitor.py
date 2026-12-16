"""虚拟玩家安全监控主入口：CAS 状态机消费、管理员告警与子模块门面。"""

# flake8: noqa: F401
from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from gameplay.models import BotSafetyMetricWindow
from gameplay.services import runtime_configs

from . import safety_baselines
from .config import MaintenanceMode
from .database_clock import database_utc_now as _database_utc_now
from .safety_monitor_evaluation import (
    _BASELINE_BOOTSTRAP_HEALTH_METRICS,
    _DAILY_HOURLY_COVERED_EXACT_REASONS,
    _DAILY_HOURLY_COVERED_REASON_PREFIXES,
    _allow_planned_restart_gap,
    _arena_baseline_bootstrap_ratio_cap,
    _arena_baseline_facts_active,
    _arena_baseline_facts_from_snapshot,
    _arena_baseline_facts_invalid_reason,
    _bootstrap_missing_arena_baselines,
    _bootstrap_window_is_healthy,
    _consecutive_facts,
    _deduplicate_daily_hourly_covered_reasons,
    _fail_closed_decision,
    _hourly_window_incident_reasons,
    _is_hourly_covered_incident_reason,
    _latest_mature_window_end,
    _missing_window_decision,
    _parse_arena_baselines,
    _parse_arena_ratios,
    _parse_scope_list,
    _parse_window_facts,
    _parse_window_history,
    _rate_breached,
    _snapshot_datetime,
    _snapshot_decimal,
    evaluate_finalized_safety_window,
)
from .safety_monitor_snapshot import (
    _DISTRIBUTION_BREACH_WINDOWS,
    _H01_DEGRADED_WINDOWS,
    _MAINTENANCE_FAILURE_WINDOWS,
    _MAX_HISTORY_WINDOWS,
    _PERFORMANCE_BREACH_WINDOWS,
    ARENA_SHORTAGE_INCREASE_THRESHOLD,
    DEFAULT_MAX_CAS_ATTEMPTS,
    DEFAULT_WINDOW_LIMIT,
    H01_DEGRADED_RATE_THRESHOLD,
    HEARTBEAT_MAX_GAP,
    MAINTENANCE_FAILURE_RATE_THRESHOLD,
    SAFETY_SNAPSHOT_SCHEMA_VERSION,
    SAFETY_SNAPSHOT_SCHEMA_VERSION_V1,
    SAFETY_SNAPSHOT_SCHEMA_VERSION_V2,
    SUPPORTED_SAFETY_SNAPSHOT_SCHEMA_VERSIONS,
    InvalidSafetySnapshotError,
    SafetyDecisionConflictExhausted,
    SafetyMonitorCycleResult,
    SafetyMonitorError,
    SafetyMonitorRunResult,
    SafetyWindowDecision,
    _arena_scope_from_dimensions,
    _ArenaBaselineFacts,
    _ArenaRatioFacts,
    _ArenaScope,
    _aware_utc,
    _build_provider_snapshot,
    _canonical_timestamp,
    _event_base_id,
    _heartbeat_snapshot,
    _load_events,
    _Scope,
    _scope_from_dimensions,
    _snapshot_number,
    _validate_limit,
    _window_duration,
    _WindowFacts,
    build_safety_window_snapshot,
    finalize_due_safety_windows,
)
from .safety_policy import safety_policy_mode

logger = logging.getLogger(__name__)


def _apply_with_cas_retry(
    decision: SafetyWindowDecision,
    *,
    max_cas_attempts: int,
) -> tuple[runtime_configs.SafetyRoutingDecisionResult, int]:
    conflicts = 0
    for _attempt in range(max_cas_attempts):
        routing = runtime_configs.read_virtual_player_routing()
        if not routing.persisted or routing.revision is None:
            raise SafetyMonitorError("persisted virtual-player routing is required by the safety monitor")
        expected_pause_reason = (
            routing.pause_reason
            if not decision.should_pause
            and routing.maintenance_mode is runtime_configs.MaintenanceMode.V2_PAUSED
            and runtime_configs.is_recoverable_safety_pause_reason(routing.pause_reason)
            else ""
        )
        try:
            result = runtime_configs.apply_virtual_player_safety_decision(
                expected_revision=routing.revision,
                window_id=decision.window_id,
                window_kind=decision.window_kind,
                window_end_at=decision.window_end_at,
                should_pause=decision.should_pause,
                pause_reason=decision.pause_reason,
                resume_if_healthy=bool(expected_pause_reason),
                expected_pause_reason=expected_pause_reason,
                warning_reasons=decision.warning_reasons,
            )
        except runtime_configs.RuntimeRoutingConflict:
            conflicts += 1
            continue
        return result, conflicts
    raise SafetyDecisionConflictExhausted(f"routing CAS conflicted {max_cas_attempts} times for {decision.window_id}")


def _unconsumed_window_query(
    routing: runtime_configs.RuntimeRoutingSnapshot,
) -> Q:
    hourly = Q(kind=BotSafetyMetricWindow.Kind.HOURLY)
    daily = Q(kind=BotSafetyMetricWindow.Kind.DAILY)
    if routing.last_hourly_safety_window_end_at is not None:
        hourly &= Q(window_end_at__gt=routing.last_hourly_safety_window_end_at)
    if routing.last_daily_safety_window_end_at is not None:
        daily &= Q(window_end_at__gt=routing.last_daily_safety_window_end_at)
    return hourly | daily


def monitor_finalized_safety_windows(
    *,
    now: datetime | None = None,
    limit: int = DEFAULT_WINDOW_LIMIT,
    max_cas_retries: int = DEFAULT_MAX_CAS_ATTEMPTS,
) -> SafetyMonitorRunResult:
    """Consume finalized snapshots in monotonic cursor order and apply routing CAS."""

    resolved_limit = _validate_limit(limit)
    if isinstance(max_cas_retries, bool) or not isinstance(max_cas_retries, int) or not 1 <= max_cas_retries <= 20:
        raise SafetyMonitorError("max_cas_retries must be an integer between 1 and 20")
    resolved_now = _aware_utc(_database_utc_now() if now is None else now, field="now")

    routing = runtime_configs.read_virtual_player_routing()
    if not routing.persisted or routing.revision is None:
        raise SafetyMonitorError("persisted virtual-player routing is required by the safety monitor")
    # 同 window_end_at（如 UTC 00:00）必须先消费 hourly 再消费 daily（'hourly' > 'daily'），
    # 避免日窗口在最后 1 小时窗口违规生效前先被去重并提前触发恢复。
    windows = tuple(
        BotSafetyMetricWindow.objects.filter(
            _unconsumed_window_query(routing),
            finalized_at__isnull=False,
        ).order_by(
            "window_end_at", "-kind", "window_id"
        )[:resolved_limit]
    )

    decisions: list[SafetyWindowDecision] = []
    routing_results: list[runtime_configs.SafetyRoutingDecisionResult] = []
    conflict_count = 0
    current_routing = routing
    batch_window_ids = frozenset(window.window_id for window in windows)
    latest_mature_hourly_end = _latest_mature_window_end(
        resolved_now,
        window_kind=BotSafetyMetricWindow.Kind.HOURLY,
    )

    def _consume_missing_slots(
        *,
        window_kind: str,
        start_cursor: datetime | None,
        target_end: datetime,
    ) -> bool:
        """按单个窗口槽位顺序校验并消费缺失窗口；遇未豁免缺口立即 fail-closed 返回 True。"""
        nonlocal conflict_count, current_routing
        duration = _window_duration(window_kind)
        if start_cursor is None:
            slot_ends = [target_end]
        else:
            slot_ends = []
            slot_end = start_cursor.astimezone(UTC) + duration
            while slot_end <= target_end:
                slot_ends.append(slot_end)
                slot_end += duration

        for slot_end in slot_ends:
            if len(decisions) >= resolved_limit:
                return True
            slot_decision = _missing_window_decision(
                window_kind=window_kind,
                window_end_at=slot_end,
            )
            slot_decision = _allow_planned_restart_gap(slot_decision, routing=current_routing)
            routing_result, conflicts = _apply_with_cas_retry(
                slot_decision,
                max_cas_attempts=max_cas_retries,
            )
            decisions.append(slot_decision)
            routing_results.append(routing_result)
            conflict_count += conflicts
            current_routing = routing_result.snapshot
            if slot_decision.should_pause:
                return True
        return False

    for window in windows:
        if len(decisions) >= resolved_limit:
            break
        if window.kind == BotSafetyMetricWindow.Kind.DAILY:
            # 若当日最后 1 小时（或尾部若干小时）缺失而 daily 已定稿，先补齐/校验该日尾部缺失小时，
            # 避免 daily 在小时游标推进与计划重启审计落盘之前被提前消费。
            hourly_cursor = current_routing.last_hourly_safety_window_end_at
            daily_hourly_target = min(window.window_end_at.astimezone(UTC), latest_mature_hourly_end)
            if hourly_cursor is not None and hourly_cursor.astimezone(UTC) < daily_hourly_target:
                unconsumed_hourly = BotSafetyMetricWindow.objects.filter(
                    kind=BotSafetyMetricWindow.Kind.HOURLY,
                    finalized_at__isnull=False,
                    window_end_at__gt=hourly_cursor,
                    window_end_at__lte=daily_hourly_target,
                ).exists()
                if not unconsumed_hourly:
                    if _consume_missing_slots(
                        window_kind=BotSafetyMetricWindow.Kind.HOURLY,
                        start_cursor=hourly_cursor,
                        target_end=daily_hourly_target,
                    ):
                        break
                    if len(decisions) >= resolved_limit:
                        break

        cursor = (
            current_routing.last_hourly_safety_window_end_at
            if window.kind == BotSafetyMetricWindow.Kind.HOURLY
            else current_routing.last_daily_safety_window_end_at
        )
        window_end_at = window.window_end_at.astimezone(UTC)
        if cursor is not None and cursor.astimezone(UTC) >= window_end_at:
            continue

        duration = _window_duration(window.kind)
        misaligned_gap = False
        if cursor is not None:
            cursor_utc = cursor.astimezone(UTC)
            expected_end = cursor_utc + duration
            if expected_end < window_end_at:
                window_start_utc = window.window_start_at.astimezone(UTC)
                gap_seconds = (window_start_utc - cursor_utc).total_seconds()
                step_seconds = duration.total_seconds()
                if window_start_utc > cursor_utc and gap_seconds % step_seconds == 0:
                    halted = _consume_missing_slots(
                        window_kind=window.kind,
                        start_cursor=cursor_utc,
                        target_end=window_start_utc,
                    )
                    if halted or len(decisions) >= resolved_limit:
                        break
                else:
                    misaligned_gap = True
            elif expected_end > window_end_at:
                misaligned_gap = True

        history = tuple(
            BotSafetyMetricWindow.objects.filter(
                kind=window.kind,
                finalized_at__isnull=False,
                window_end_at__lt=window.window_end_at,
            ).order_by("-window_end_at")[
                : max(
                    _MAX_HISTORY_WINDOWS,
                    int(settings.ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MIN_MATURE_WINDOWS) - 1,
                )
            ]
        )
        if misaligned_gap:
            decision = _fail_closed_decision(
                window,
                reason=f"missing_finalized_{window.kind}_window",
            )
        else:
            try:
                baseline_overrides = _bootstrap_missing_arena_baselines(
                    window,
                    history=history,
                    now=resolved_now,
                )
                decision = evaluate_finalized_safety_window(
                    window,
                    history=history,
                    baseline_overrides=baseline_overrides,
                    now=resolved_now,
                )
            except InvalidSafetySnapshotError as exc:
                decision = _fail_closed_decision(
                    window,
                    reason=f"invalid_safety_snapshot:{exc}",
                )
        decision = _deduplicate_daily_hourly_covered_reasons(
            decision,
            window=window,
            routing=current_routing,
            batch_window_ids=batch_window_ids,
        )
        if not misaligned_gap:
            decision = _allow_planned_restart_gap(decision, routing=current_routing, window=window)

        routing_result, conflicts = _apply_with_cas_retry(
            decision,
            max_cas_attempts=max_cas_retries,
        )
        decisions.append(decision)
        routing_results.append(routing_result)
        conflict_count += conflicts
        current_routing = routing_result.snapshot

    for window_kind in (
        BotSafetyMetricWindow.Kind.HOURLY,
        BotSafetyMetricWindow.Kind.DAILY,
    ):
        if len(decisions) >= resolved_limit:
            break
        cursor = (
            current_routing.last_hourly_safety_window_end_at
            if window_kind == BotSafetyMetricWindow.Kind.HOURLY
            else current_routing.last_daily_safety_window_end_at
        )
        latest_mature_end = _latest_mature_window_end(
            resolved_now,
            window_kind=window_kind,
        )
        if cursor is not None and cursor.astimezone(UTC) >= latest_mature_end:
            continue
        unconsumed = BotSafetyMetricWindow.objects.filter(
            kind=window_kind,
            finalized_at__isnull=False,
            window_end_at__lte=latest_mature_end,
        )
        if cursor is not None:
            unconsumed = unconsumed.filter(window_end_at__gt=cursor)
        if unconsumed.exists():
            continue
        _consume_missing_slots(
            window_kind=window_kind,
            start_cursor=cursor,
            target_end=latest_mature_end,
        )

    _notify_admins_on_non_recoverable_pause(
        current_routing,
        window_id=decisions[-1].window_id if decisions else "",
    )
    return SafetyMonitorRunResult(
        decisions=tuple(decisions),
        routing_results=tuple(routing_results),
        cas_conflicts=conflict_count,
    )


NON_RECOVERABLE_PAUSE_ALERT_COOLDOWN_SECONDS = 6 * 3600


def _notify_admins_on_non_recoverable_pause(
    routing: runtime_configs.RuntimeRoutingSnapshot,
    *,
    window_id: str = "",
) -> bool:
    """不可自动恢复的 v2_paused 状态下，按 6 小时节流向超级管理员发送站内信与错误告警。"""
    if routing.maintenance_mode is not MaintenanceMode.V2_PAUSED:
        return False
    reason = str(routing.pause_reason or "").strip()
    if not reason or runtime_configs.is_recoverable_safety_pause_reason(reason):
        return False

    from django.contrib.auth import get_user_model
    from django.core.cache import cache

    from core.utils.infrastructure import DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS
    from gameplay.models import Manor, Message
    from gameplay.services.utils.messages import create_message

    reason_digest = sha256(reason.encode("utf-8", "replace")).hexdigest()[:16]
    alert_cache_key = f"virtual_player:non_recoverable_pause_alert:{reason_digest}"
    try:
        if not cache.add(alert_cache_key, 1, timeout=NON_RECOVERABLE_PAUSE_ALERT_COOLDOWN_SECONDS):
            return False
        logger.error(
            "Virtual player maintenance routing is in non-recoverable v2_paused state: revision=%s reason=%s window=%s",
            routing.revision,
            reason,
            window_id or routing.last_pause_window_id,
            extra={
                "event": "virtual_player_non_recoverable_pause_alert",
                "revision": routing.revision,
                "pause_reason": reason,
                "window_id": window_id or routing.last_pause_window_id,
            },
        )
        User = get_user_model()
        admin_user_ids = list(User.objects.filter(is_superuser=True, is_active=True).values_list("id", flat=True)[:20])
        if not admin_user_ids:
            return True
        admin_manors = list(Manor.objects.filter(user_id__in=admin_user_ids, bot_profile__isnull=True).only("id"))
        title = "【系统告警】虚拟玩家维护已进入不可自动恢复暂停状态"
        body = (
            f"虚拟玩家运行路由当前处于 v2_paused（revision={routing.revision}），"
            f"触发窗口：{window_id or routing.last_pause_window_id or '未知'}。\n"
            f"暂停原因：{reason}\n"
            "该原因不会自动恢复，请核查后使用 transition_virtual_player_routing --resume-paused 恢复。"
        )
        for manor in admin_manors:
            create_message(
                manor=manor,
                kind=Message.Kind.SYSTEM,
                title=title,
                body=body,
            )
        return True
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to send virtual-player non-recoverable pause admin alert", exc_info=True)
        return False


def run_safety_monitor(
    *,
    now: datetime | None = None,
    limit: int = DEFAULT_WINDOW_LIMIT,
    max_cas_retries: int = DEFAULT_MAX_CAS_ATTEMPTS,
) -> SafetyMonitorCycleResult:
    resolved_now = _aware_utc(_database_utc_now() if now is None else now, field="now")
    finalized = finalize_due_safety_windows(now=resolved_now, limit=limit)
    monitored = monitor_finalized_safety_windows(
        now=resolved_now,
        limit=limit,
        max_cas_retries=max_cas_retries,
    )
    return SafetyMonitorCycleResult(
        finalized_windows=finalized,
        monitor=monitored,
    )


__all__ = [
    "ARENA_SHORTAGE_INCREASE_THRESHOLD",
    "DEFAULT_MAX_CAS_ATTEMPTS",
    "DEFAULT_WINDOW_LIMIT",
    "H01_DEGRADED_RATE_THRESHOLD",
    "HEARTBEAT_MAX_GAP",
    "MAINTENANCE_FAILURE_RATE_THRESHOLD",
    "SAFETY_SNAPSHOT_SCHEMA_VERSION",
    "SAFETY_SNAPSHOT_SCHEMA_VERSION_V1",
    "SAFETY_SNAPSHOT_SCHEMA_VERSION_V2",
    "SUPPORTED_SAFETY_SNAPSHOT_SCHEMA_VERSIONS",
    "InvalidSafetySnapshotError",
    "SafetyDecisionConflictExhausted",
    "SafetyMonitorCycleResult",
    "SafetyMonitorError",
    "SafetyMonitorRunResult",
    "SafetyWindowDecision",
    "build_safety_window_snapshot",
    "evaluate_finalized_safety_window",
    "finalize_due_safety_windows",
    "monitor_finalized_safety_windows",
    "run_safety_monitor",
]
