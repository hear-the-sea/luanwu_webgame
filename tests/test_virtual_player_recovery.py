from __future__ import annotations

from datetime import timedelta
from functools import partial
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from gameplay.models import BotMaintenanceRecovery, BotPopulationRecomputeDemand
from gameplay.services.virtual_player_core.recovery import (
    RecoveryFailureClass,
    RecoveryPolicy,
    clear_recovery_failure,
    record_recovery_failure,
    recovery_circuit_is_open,
    requeue_recovery,
)


@pytest.mark.django_db
def test_recovery_episode_quarantines_and_formal_requeue_resets_backoff() -> None:
    now = timezone.now()
    policy = RecoveryPolicy(quarantine_after_failures=3, retry_base_seconds=10, retry_max_seconds=60)

    for _attempt in range(3):
        row = record_recovery_failure(
            scope=BotMaintenanceRecovery.Scope.PROFILE,
            entity_key="profile:42",
            failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
            error=RuntimeError("same failure"),
            now=now,
            policy=policy,
        )

    assert row.status == BotMaintenanceRecovery.Status.QUARANTINED
    assert row.failure_streak == 3
    assert row.quarantined_at == now
    assert row.next_retry_at is None

    requeued = requeue_recovery(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        now=now + timedelta(minutes=1),
        reason="repair_complete",
    )
    assert requeued.status == BotMaintenanceRecovery.Status.REQUEUED
    assert requeued.failure_streak == 0
    assert requeued.next_retry_at == now + timedelta(minutes=1)
    assert requeued.last_success_at is None
    assert requeued.payload["requeue_reason"] == "repair_complete"

    assert clear_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        now=now + timedelta(minutes=2),
    )
    requeued.refresh_from_db()
    assert requeued.last_success_at == now + timedelta(minutes=2)


@pytest.mark.django_db
@pytest.mark.parametrize("reset_action", ["clear", "requeue"])
def test_recovered_failure_starts_a_new_episode_after_maximum_age(reset_action: str) -> None:
    now = timezone.now()
    policy = RecoveryPolicy(retry_base_seconds=10, retry_max_seconds=60)
    record_failure = partial(
        record_recovery_failure,
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("recurring defect"),
        policy=policy,
    )
    record_failure(now=now)
    reset_time = now + timedelta(minutes=1)
    if reset_action == "clear":
        clear_recovery_failure(scope=BotMaintenanceRecovery.Scope.PROFILE, entity_key="profile:42", now=reset_time)
    else:
        requeue_recovery(scope=BotMaintenanceRecovery.Scope.PROFILE, entity_key="profile:42", now=reset_time)

    new_failure_time = now + policy.maximum_recovery_age + timedelta(days=1)
    row = record_failure(now=new_failure_time)

    assert row.status == BotMaintenanceRecovery.Status.RETRY
    assert row.failure_streak == 1
    assert row.first_failed_at == new_failure_time
    assert row.last_failed_at == new_failure_time
    assert row.next_retry_at == new_failure_time + timedelta(seconds=10)
    assert row.quarantined_at is None
    assert "quarantine_reason" not in row.payload

    row = record_failure(now=new_failure_time + timedelta(seconds=10))
    assert row.status == BotMaintenanceRecovery.Status.RETRY
    assert row.failure_streak == 2
    assert row.first_failed_at == new_failure_time
    assert row.next_retry_at == new_failure_time + timedelta(seconds=30)

    row = record_failure(now=new_failure_time + timedelta(seconds=30))
    assert row.status == BotMaintenanceRecovery.Status.QUARANTINED
    assert row.failure_streak == 3
    assert row.first_failed_at == new_failure_time
    assert row.next_retry_at is None


@pytest.mark.django_db
def test_unresolved_failure_still_quarantines_at_maximum_age() -> None:
    now = timezone.now()
    policy = RecoveryPolicy(quarantine_after_failures=5)
    record_failure = partial(
        record_recovery_failure,
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("persistent defect"),
        policy=policy,
    )
    record_failure(now=now)

    row = record_failure(now=now + policy.maximum_recovery_age)

    assert row.status == BotMaintenanceRecovery.Status.QUARANTINED
    assert row.failure_streak == 2
    assert row.first_failed_at == now
    assert row.next_retry_at is None
    assert row.payload["quarantine_reason"] == "maximum_recovery_age_exceeded"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("failure_code", "message"),
    [
        (RecoveryFailureClass.PROGRAMMER_ERROR, "different defect"),
        (RecoveryFailureClass.INFRASTRUCTURE, "original defect"),
    ],
)
def test_different_failure_starts_a_new_episode(failure_code: RecoveryFailureClass, message: str) -> None:
    now = timezone.now()
    policy = RecoveryPolicy()
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("original defect"),
        now=now,
        policy=policy,
    )
    new_failure_time = now + policy.maximum_recovery_age

    row = record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="profile:42",
        failure_code=failure_code,
        error=RuntimeError(message),
        now=new_failure_time,
        policy=policy,
    )

    assert row.status == BotMaintenanceRecovery.Status.RETRY
    assert row.failure_streak == 1
    assert row.first_failed_at == new_failure_time
    assert row.quarantined_at is None


@pytest.mark.django_db
def test_population_demand_recovery_blocks_due_claim_until_requeued() -> None:
    from gameplay.services.virtual_player_core.population_runtime import claim_next_population_recompute_demand

    now = timezone.now()
    demand = BotPopulationRecomputeDemand.objects.create(
        region="north",
        prestige_band="newbie",
        requested_revision=1,
        available_at=now,
    )
    record_recovery_failure(
        scope="population_cell",
        entity_key=str(demand.id),
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("poisoned population cell"),
        now=now,
        policy=RecoveryPolicy(retry_base_seconds=60, retry_max_seconds=60, quarantine_after_failures=5),
    )

    assert claim_next_population_recompute_demand(now=now + timedelta(seconds=30)) is None

    requeue_recovery(
        scope="population_cell",
        entity_key=str(demand.id),
        now=now + timedelta(seconds=31),
        reason="population_cell_repaired",
    )
    claim = claim_next_population_recompute_demand(now=now + timedelta(seconds=31))

    assert claim is not None
    assert claim.demand_id == demand.id


@pytest.mark.django_db
def test_same_programmer_failure_digest_opens_a_path_circuit() -> None:
    now = timezone.now()
    policy = RecoveryPolicy(
        retry_base_seconds=10,
        retry_max_seconds=60,
        quarantine_after_failures=5,
        circuit_failure_threshold=3,
        circuit_window=timedelta(minutes=10),
    )
    for entity_key in ("profile:1", "profile:2", "profile:3"):
        record_recovery_failure(
            scope=BotMaintenanceRecovery.Scope.PROFILE,
            entity_key=entity_key,
            failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
            error=RuntimeError("same planner defect"),
            now=now,
            policy=policy,
        )

    assert recovery_circuit_is_open(path="profile", now=now)
    circuit = BotMaintenanceRecovery.objects.get(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="circuit:profile",
    )
    assert circuit.status == BotMaintenanceRecovery.Status.QUARANTINED
    assert circuit.payload["affected_entity_count"] == 3

    requeue_recovery(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="circuit:profile",
        now=now + timedelta(minutes=1),
        reason="planner_repaired",
    )
    assert not recovery_circuit_is_open(path="profile", now=now + timedelta(minutes=1))


@pytest.mark.django_db
def test_population_programmer_circuit_isolated_from_profile_path() -> None:
    now = timezone.now()
    policy = RecoveryPolicy(
        quarantine_after_failures=5,
        circuit_failure_threshold=3,
        circuit_window=timedelta(minutes=10),
    )
    for entity_key in ("1", "2", "3"):
        record_recovery_failure(
            scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
            entity_key=entity_key,
            failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
            error=RuntimeError("same population planner defect"),
            now=now,
            policy=policy,
            circuit_path="population",
        )

    assert recovery_circuit_is_open(path="population", now=now)
    assert not recovery_circuit_is_open(path="profile", now=now)
    circuit = BotMaintenanceRecovery.objects.get(
        scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
        entity_key="circuit:population",
    )
    assert circuit.payload["circuit_scope"] == BotMaintenanceRecovery.Scope.POPULATION_CELL


@pytest.mark.django_db
def test_recovery_management_command_lists_and_requeues_without_direct_row_mutation() -> None:
    now = timezone.now()
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="42",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("poisoned profile"),
        now=now,
    )

    output = StringIO()
    call_command(
        "requeue_virtual_player_recovery",
        "--list",
        "--scope",
        BotMaintenanceRecovery.Scope.PROFILE,
        stdout=output,
    )
    assert "entity_key=42" in output.getvalue()

    call_command(
        "requeue_virtual_player_recovery",
        "--scope",
        BotMaintenanceRecovery.Scope.PROFILE,
        "--entity-key",
        "42",
        "--reason",
        "test_repair",
        stdout=StringIO(),
    )
    row = BotMaintenanceRecovery.objects.get(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="42",
    )
    assert row.status == BotMaintenanceRecovery.Status.REQUEUED
    assert row.payload["requeue_reason"] == "test_repair"


@pytest.mark.django_db
def test_guest_path_circuit_uses_guest_scope_consistently() -> None:
    now = timezone.now()
    policy = RecoveryPolicy(
        quarantine_after_failures=5,
        circuit_failure_threshold=3,
        circuit_window=timedelta(minutes=10),
    )
    for entity_key in ("guest:101", "guest:102", "guest:103"):
        record_recovery_failure(
            scope=BotMaintenanceRecovery.Scope.GUEST,
            entity_key=entity_key,
            failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
            error=RuntimeError("same guest training defect"),
            now=now,
            policy=policy,
            circuit_path="guest",
        )

    # 修复前 recovery_circuit_is_open(path="guest") 会误查 profile scope 返回 False
    assert recovery_circuit_is_open(path="guest", now=now) is True
    assert recovery_circuit_is_open(path="profile", now=now) is False
    circuit = BotMaintenanceRecovery.objects.get(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key="circuit:guest",
    )
    assert circuit.status == BotMaintenanceRecovery.Status.QUARANTINED

    requeue_recovery(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key="circuit:guest",
        now=now + timedelta(minutes=1),
        reason="guest_defect_repaired",
    )
    assert recovery_circuit_is_open(path="guest", now=now + timedelta(minutes=1)) is False


@pytest.mark.django_db
def test_half_open_probe_requeues_stale_quarantines_with_bounded_budget() -> None:
    from django.conf import settings

    import gameplay.tasks as gameplay_tasks
    from gameplay.services.virtual_player_core.recovery import probe_stale_quarantined_recoveries

    now = timezone.now()
    policy = RecoveryPolicy(quarantine_after_failures=1, retry_base_seconds=10, retry_max_seconds=60)
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
        entity_key="21",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("transient cell error"),
        now=now,
        policy=policy,
    )

    # 冷却期内不探测
    assert probe_stale_quarantined_recoveries(now=now + timedelta(hours=12), max_auto_probes=2) == []

    # 第 1 次满 24 小时触发半开探测
    t1 = now + timedelta(hours=24)
    probed_1 = probe_stale_quarantined_recoveries(now=t1, max_auto_probes=2)
    assert len(probed_1) == 1
    assert probed_1[0].status == BotMaintenanceRecovery.Status.REQUEUED
    assert probed_1[0].payload["requeue_reason"] == "half_open_probe"
    assert probed_1[0].payload["auto_probe_count"] == 1

    # 若同一错误复发重新隔离，保留 auto_probe_count=1
    re_failed = record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
        entity_key="21",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("transient cell error"),
        now=t1 + timedelta(minutes=1),
        policy=policy,
    )
    assert re_failed.status == BotMaintenanceRecovery.Status.QUARANTINED
    assert re_failed.payload["auto_probe_count"] == 1

    # 第 2 次满 24 小时触发最后一次半开探测
    t2 = t1 + timedelta(hours=25)
    probed_2 = probe_stale_quarantined_recoveries(now=t2, max_auto_probes=2)
    assert len(probed_2) == 1
    assert probed_2[0].payload["auto_probe_count"] == 2

    # 再次复发后达到上限 2 次，不再自动探测
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
        entity_key="21",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("transient cell error"),
        now=t2 + timedelta(minutes=1),
        policy=policy,
    )
    assert probe_stale_quarantined_recoveries(now=t2 + timedelta(hours=30), max_auto_probes=2) == []

    # 人工正式 requeue 后重置自动探测预算
    manual = requeue_recovery(
        scope=BotMaintenanceRecovery.Scope.POPULATION_CELL,
        entity_key="21",
        now=t2 + timedelta(hours=31),
        reason="manual_fix",
    )
    assert "auto_probe_count" not in manual.payload

    # 校验定时任务导出、路由与调度配置
    assert settings.CELERY_TASK_ROUTES["gameplay.probe_virtual_player_quarantines"] == {
        "queue": settings.CELERY_TIMER_MAINTENANCE_QUEUE
    }
    assert (
        settings.CELERY_BEAT_SCHEDULE["probe-virtual-player-quarantines"]["task"]
        == "gameplay.probe_virtual_player_quarantines"
    )
    task_res = gameplay_tasks.probe_virtual_player_quarantines_task.run(limit=10)
    assert task_res == {"probed_count": 0, "probed_keys": []}


def test_is_transient_mysql_rollback_error_classifies_only_lock_contention_codes() -> None:
    from django.db import DatabaseError, OperationalError

    from gameplay.services.virtual_player_core.recovery import is_transient_mysql_rollback_error

    assert is_transient_mysql_rollback_error(OperationalError(1213, "Deadlock")) is True
    assert is_transient_mysql_rollback_error(OperationalError(1205, "Lock wait timeout")) is True
    assert is_transient_mysql_rollback_error(OperationalError(3572, "NOWAIT")) is True
    assert is_transient_mysql_rollback_error(OperationalError(2006, "MySQL server has gone away")) is False
    assert is_transient_mysql_rollback_error(OperationalError(2013, "Lost connection to server during query")) is False
    assert is_transient_mysql_rollback_error(DatabaseError("generic")) is False
    assert is_transient_mysql_rollback_error(RuntimeError(1213, "not db error")) is False
