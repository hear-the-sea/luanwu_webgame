from __future__ import annotations

from datetime import timedelta
from time import monotonic, sleep
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.utils import timezone

from gameplay.management.commands._virtual_player_gate_c import (
    invoke_application_service,
    non_negative_int,
    write_operation_summary,
)
from gameplay.models import ArenaVirtualReserveMember, BotSafetyMetricEvent
from gameplay.services import runtime_configs
from gameplay.services.virtual_player_core.safety_metrics import MAINTENANCE_ATTEMPT_METRIC


def _count_in_flight_virtual_player_work(*, lookback_seconds: int = 180) -> tuple[int, int]:
    """返回当前活跃的竞技场成长认领数与近期未闭合的 started 维护事件数。"""
    now = timezone.now()
    active_claims = ArenaVirtualReserveMember.objects.filter(
        growth_claim_token__isnull=False,
        growth_claim_expires_at__gt=now,
    ).count()
    recent_events = BotSafetyMetricEvent.objects.filter(
        metric_name=MAINTENANCE_ATTEMPT_METRIC,
        occurred_at__gte=now - timedelta(seconds=max(30, int(lookback_seconds))),
    ).values_list("event_id", flat=True)
    started_keys: set[str] = set()
    terminal_keys: set[str] = set()
    for event_id in recent_events:
        if event_id.endswith(":started"):
            started_keys.add(event_id[: -len(":started")])
        elif event_id.endswith(":terminal"):
            terminal_keys.add(event_id[: -len(":terminal")])
    unpaired_started = len(started_keys - terminal_keys)
    return int(active_claims), int(unpaired_started)


class Command(BaseCommand):
    help = "Fence V2 virtual-player writes before a planned application restart; defaults to dry-run."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--expected-revision", type=int, required=True)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist the planned-restart fence; without this flag the command is a dry-run.",
        )
        parser.add_argument(
            "--wait-drain-seconds",
            type=int,
            default=0,
            help="After --apply, wait up to N seconds for in-flight maintenance/reserve growth work to drain.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        expected_revision = non_negative_int(
            options["expected_revision"],
            option_name="--expected-revision",
        )
        wait_drain_seconds = non_negative_int(
            options["wait_drain_seconds"],
            option_name="--wait-drain-seconds",
        )
        apply = bool(options["apply"])
        summary = invoke_application_service(
            lambda: runtime_configs.prepare_virtual_player_planned_restart_operation(
                expected_revision=expected_revision,
                apply=apply,
            )
        )
        snapshot = summary.snapshot
        details: list[tuple[str, Any]] = [
            ("revision", snapshot.revision),
            ("bootstrap_mode", snapshot.bootstrap_mode.value),
            ("maintenance_mode", snapshot.maintenance_mode.value),
            ("pause_reason", snapshot.pause_reason),
            ("paused_from_maintenance_mode", snapshot.paused_from_maintenance_mode),
            ("persisted", snapshot.persisted),
        ]
        if apply and wait_drain_seconds > 0:
            deadline = monotonic() + float(wait_drain_seconds)
            active_claims, unpaired_started = _count_in_flight_virtual_player_work()
            while (active_claims > 0 or unpaired_started > 0) and monotonic() < deadline:
                sleep(min(1.0, max(0.05, deadline - monotonic())))
                active_claims, unpaired_started = _count_in_flight_virtual_player_work()
            details.extend(
                [
                    ("drained", active_claims == 0 and unpaired_started == 0),
                    ("in_flight_claims", active_claims),
                    ("unpaired_started", unpaired_started),
                ]
            )
        write_operation_summary(
            self,
            summary,
            apply=apply,
            details=tuple(details),
        )
