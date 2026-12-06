from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from django.db import connection, connections
from django.test import TestCase
from django.utils import timezone

from core.config import GUEST
from gameplay.models import BotMaintenanceRecovery, BotProfile
from gameplay.services.manor.core import ensure_manor
from gameplay.services.virtual_player_core.recovery import (
    RecoveryFailureClass,
    RecoveryPolicy,
    record_recovery_failure,
    recovery_circuit_is_open,
)
from guests.models import Guest, GuestArchetype, GuestRarity, GuestStatus, GuestTemplate
from guests.services.training import ensure_auto_training, finalize_guest_training
from guests.tasks import complete_guest_training, scan_guest_training


def _create_guest(django_user_model, *, suffix: str) -> Guest:
    user = django_user_model.objects.create_user(username=f"training_reconcile_{suffix}", password="pass123")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key=f"training_reconcile_{suffix}",
        name=f"训练恢复门客-{suffix}",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.GRAY,
    )
    return Guest.objects.create(manor=manor, template=template, level=1)


def _create_bot_profile(guest: Guest) -> BotProfile:
    now = timezone.now()
    return BotProfile.objects.create(
        manor=guest.manor,
        prestige_band="newbie",
        growth_seed=1,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )


@pytest.mark.django_db
def test_ensure_auto_training_schedules_once_for_repeated_calls(monkeypatch, django_user_model):
    guest = _create_guest(django_user_model, suffix="idempotent")
    dispatched = []
    monkeypatch.setattr(
        "guests.services.training._try_enqueue_complete_guest_training",
        lambda scheduled_guest, **kwargs: dispatched.append((scheduled_guest.pk, kwargs)),
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        assert ensure_auto_training(guest) is True
        assert ensure_auto_training(guest) is False

    guest.refresh_from_db()
    assert guest.training_target_level == 2
    assert guest.training_complete_at is not None
    assert len(dispatched) == 1


@pytest.mark.django_db
def test_scan_guest_training_schedules_idle_real_player_orphan(django_user_model):
    guest = _create_guest(django_user_model, suffix="orphan")

    assert scan_guest_training(limit=10) == 1

    guest.refresh_from_db()
    assert guest.training_target_level == 2
    assert guest.training_complete_at is not None


@pytest.mark.django_db
def test_scan_guest_training_reconciles_virtual_player_before_applying_limit(django_user_model):
    from tests.test_virtual_player_recruitment import _seed_healthy_recruitment_runtime

    _seed_healthy_recruitment_runtime(timezone.now())
    virtual_guest = _create_guest(django_user_model, suffix="virtual")
    _create_bot_profile(virtual_guest)
    real_guest = _create_guest(django_user_model, suffix="real_after_virtual")

    assert scan_guest_training(limit=1) == 1

    virtual_guest.refresh_from_db()
    real_guest.refresh_from_db()
    assert virtual_guest.training_complete_at is not None
    assert real_guest.training_complete_at is None


@pytest.mark.django_db
def test_paused_virtual_orphans_do_not_starve_real_training_limit(django_user_model):
    virtual_guest = _create_guest(django_user_model, suffix="paused_virtual")
    _create_bot_profile(virtual_guest)
    real_guest = _create_guest(django_user_model, suffix="real_after_paused_virtual")
    assert scan_guest_training(limit=1) == 1
    virtual_guest.refresh_from_db()
    real_guest.refresh_from_db()
    assert virtual_guest.training_complete_at is None
    assert real_guest.training_complete_at is not None


@pytest.mark.django_db
def test_scan_guest_training_excludes_non_idle_guest_before_applying_limit(django_user_model):
    deployed_guest = _create_guest(django_user_model, suffix="deployed")
    deployed_guest.status = GuestStatus.DEPLOYED
    deployed_guest.save(update_fields=["status"])
    idle_guest = _create_guest(django_user_model, suffix="idle_after_deployed")

    assert scan_guest_training(limit=1) == 1

    deployed_guest.refresh_from_db()
    idle_guest.refresh_from_db()
    assert deployed_guest.training_complete_at is None
    assert idle_guest.training_complete_at is not None


@pytest.mark.django_db
def test_scan_guest_training_excludes_max_level_guest_before_applying_limit(django_user_model):
    max_level_guest = _create_guest(django_user_model, suffix="max_level")
    max_level_guest.level = int(GUEST.MAX_LEVEL)
    max_level_guest.save(update_fields=["level"])
    trainable_guest = _create_guest(django_user_model, suffix="trainable_after_max")

    assert scan_guest_training(limit=1) == 1

    max_level_guest.refresh_from_db()
    trainable_guest.refresh_from_db()
    assert max_level_guest.training_complete_at is None
    assert trainable_guest.training_complete_at is not None


@pytest.mark.django_db
def test_scan_guest_training_prioritizes_due_training_within_limit(monkeypatch, django_user_model):
    due_guest = _create_guest(django_user_model, suffix="due")
    due_guest.training_target_level = 2
    due_guest.training_complete_at = timezone.now() - timedelta(seconds=1)
    due_guest.save(update_fields=["training_target_level", "training_complete_at"])
    orphan_guest = _create_guest(django_user_model, suffix="orphan_after_due")
    finalized = []
    monkeypatch.setattr(
        "guests.services.training.finalize_guest_training",
        lambda guest, now=None: finalized.append(guest.pk) or True,
    )

    assert scan_guest_training(limit=1) == 1

    orphan_guest.refresh_from_db()
    assert finalized == [due_guest.pk]
    assert orphan_guest.training_complete_at is None


@pytest.mark.django_db
def test_finalize_guest_training_reschedules_from_supplied_virtual_time(django_user_model):
    guest = _create_guest(django_user_model, suffix="virtual_clock")
    virtual_now = timezone.now() + timedelta(days=1)
    guest.training_target_level = 2
    guest.training_complete_at = virtual_now - timedelta(seconds=1)
    guest.save(update_fields=["training_target_level", "training_complete_at"])

    with TestCase.captureOnCommitCallbacks(execute=True):
        assert finalize_guest_training(guest, now=virtual_now) is True

    guest.refresh_from_db()
    assert guest.level == 2
    assert guest.training_target_level == 3
    assert guest.training_complete_at is not None
    assert guest.training_complete_at > virtual_now


@pytest.mark.django_db
def test_scan_guest_training_does_not_reschedule_existing_timer(django_user_model):
    guest = _create_guest(django_user_model, suffix="existing_timer")
    assert ensure_auto_training(guest) is True
    scheduled_at = guest.training_complete_at

    assert scan_guest_training(limit=10) == 0

    guest.refresh_from_db()
    assert guest.training_complete_at == scheduled_at


@pytest.mark.django_db
def test_scan_guest_training_is_idempotent_after_reconciliation(django_user_model):
    guest = _create_guest(django_user_model, suffix="repeat_scan")

    assert scan_guest_training(limit=10) == 1
    guest.refresh_from_db()
    scheduled_at = guest.training_complete_at
    assert scan_guest_training(limit=10) == 0

    guest.refresh_from_db()
    assert guest.training_complete_at == scheduled_at


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_ensure_auto_training_concurrent_calls_schedule_once(monkeypatch, django_user_model):
    if connection.vendor == "sqlite":
        pytest.skip("SQLite does not provide row-level select_for_update semantics")

    guest = _create_guest(django_user_model, suffix="concurrent")
    barrier = threading.Barrier(2)
    results = []
    dispatched = []
    errors = []
    monkeypatch.setattr(
        "guests.services.training._try_enqueue_complete_guest_training",
        lambda scheduled_guest, **kwargs: dispatched.append((scheduled_guest.pk, kwargs)),
    )

    def _worker() -> None:
        connections.close_all()
        try:
            local_guest = Guest.objects.get(pk=guest.pk)
            barrier.wait(timeout=5)
            results.append(ensure_auto_training(local_guest))
        except Exception as exc:  # pragma: no cover - asserted in the parent thread
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(results) == [False, True]
    assert len(dispatched) == 1


@pytest.mark.django_db
def test_scan_guest_training_skips_blocked_guest_recoveries_before_limit(monkeypatch, django_user_model):
    from django.test.utils import CaptureQueriesContext

    now = timezone.now()
    monkeypatch.setattr("guests.tasks.timezone.now", lambda: now)

    quarantined_due = _create_guest(django_user_model, suffix="due_quarantined")
    backoff_due = _create_guest(django_user_model, suffix="due_backoff")
    legacy_plain_due = _create_guest(django_user_model, suffix="due_legacy_plain")
    retry_ready_due = _create_guest(django_user_model, suffix="due_retry_ready")
    healthy_due = _create_guest(django_user_model, suffix="due_healthy")
    for idx, guest in enumerate((quarantined_due, backoff_due, legacy_plain_due, retry_ready_due, healthy_due)):
        guest.training_target_level = 2
        guest.training_complete_at = now - timedelta(seconds=10 - idx)
        guest.save(update_fields=["training_target_level", "training_complete_at"])

    quarantined_orphan = _create_guest(django_user_model, suffix="orphan_quarantined")
    legacy_orphan = _create_guest(django_user_model, suffix="orphan_legacy_plain")
    healthy_orphan = _create_guest(django_user_model, suffix="orphan_healthy")

    quarantine_policy = RecoveryPolicy(quarantine_after_failures=1, circuit_failure_threshold=10)
    backoff_policy = RecoveryPolicy(
        quarantine_after_failures=5,
        retry_base_seconds=60,
        retry_max_seconds=60,
        circuit_failure_threshold=10,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=f"guest:{quarantined_due.id}",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("quarantined due"),
        now=now,
        policy=quarantine_policy,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=f"guest:{backoff_due.id}",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("backoff due"),
        now=now,
        policy=backoff_policy,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=str(legacy_plain_due.id),
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("legacy plain due"),
        now=now,
        policy=quarantine_policy,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=f"guest:{retry_ready_due.id}",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("retry ready"),
        now=now - timedelta(seconds=120),
        policy=backoff_policy,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=f"guest:{quarantined_orphan.id}",
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("quarantined orphan"),
        now=now,
        policy=quarantine_policy,
    )
    record_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=str(legacy_orphan.id),
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        error=RuntimeError("legacy orphan"),
        now=now,
        policy=quarantine_policy,
    )
    BotMaintenanceRecovery.objects.create(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key="guest:not-a-number",
        status=BotMaintenanceRecovery.Status.QUARANTINED,
        failure_code=RecoveryFailureClass.PROGRAMMER_ERROR,
        failure_digest="d" * 64,
        first_failed_at=now,
        last_failed_at=now,
        quarantined_at=now,
    )

    assert scan_guest_training(limit=3) == 3

    for skipped in (quarantined_due, backoff_due, legacy_plain_due):
        skipped.refresh_from_db()
        assert skipped.level == 1
    for processed in (retry_ready_due, healthy_due):
        processed.refresh_from_db()
        assert processed.level == 2
    retry_row = BotMaintenanceRecovery.objects.get(
        scope=BotMaintenanceRecovery.Scope.GUEST,
        entity_key=f"guest:{retry_ready_due.id}",
    )
    assert retry_row.last_success_at == now

    for skipped_orphan in (quarantined_orphan, legacy_orphan):
        skipped_orphan.refresh_from_db()
        assert skipped_orphan.training_complete_at is None
    healthy_orphan.refresh_from_db()
    assert healthy_orphan.training_complete_at is not None

    # 当没有阻塞恢复记录时，due_query 与 orphan_query 均不应附加 id IN (...) 排除子句。
    BotMaintenanceRecovery.objects.filter(scope=BotMaintenanceRecovery.Scope.GUEST).delete()
    monkeypatch.setattr("guests.services.training.finalize_guest_training", lambda _guest, now=None: False)
    monkeypatch.setattr("guests.services.training.ensure_auto_training", lambda _guest, now=None: False)
    monkeypatch.setattr("guests.services.training.ensure_auto_training_batch", lambda _guests, now=None: 0)
    with CaptureQueriesContext(connection) as captured:
        scan_guest_training(limit=10)
    guest_table = Guest._meta.db_table
    scan_selects = [
        q["sql"] for q in captured if f'FROM "{guest_table}"' in q["sql"] or f"FROM `{guest_table}`" in q["sql"]
    ]
    assert len(scan_selects) == 2
    assert all(f'"{guest_table}"."id" IN' not in sql and f"`{guest_table}`.`id` IN" not in sql for sql in scan_selects)


@pytest.mark.django_db
def test_finalize_and_ensure_auto_training_return_false_when_guest_deleted(django_user_model):
    guest = _create_guest(django_user_model, suffix="deleted_direct")
    now = timezone.now()
    guest.training_target_level = 2
    guest.training_complete_at = now - timedelta(seconds=1)
    guest.save(update_fields=["training_target_level", "training_complete_at"])
    stale_guest = Guest.objects.get(pk=guest.pk)
    guest.delete()

    assert finalize_guest_training(stale_guest, now=now) is False
    assert ensure_auto_training(stale_guest, now=now) is False


@pytest.mark.django_db
def test_disappeared_guests_do_not_record_recovery_failure_or_trip_circuit(monkeypatch, django_user_model):
    now = timezone.now()
    monkeypatch.setattr("guests.tasks.timezone.now", lambda: now)

    due_guests = [_create_guest(django_user_model, suffix=f"vanish_due_{i}") for i in range(4)]
    for guest in due_guests:
        guest.training_target_level = 2
        guest.training_complete_at = now - timedelta(seconds=5)
        guest.save(update_fields=["training_target_level", "training_complete_at"])

    original_finalize = finalize_guest_training

    def _delete_before_finalize(guest, now=None):
        Guest.objects.filter(pk=guest.pk).delete()
        return original_finalize(guest, now=now)

    monkeypatch.setattr("guests.services.training.finalize_guest_training", _delete_before_finalize)
    assert scan_guest_training(limit=10) == 0

    # 即使底层显式抛出 Guest.DoesNotExist（如并发删除的孤儿扫描或单任务路径），也不得记入恢复失败或打开熔断。
    orphan_guests = [_create_guest(django_user_model, suffix=f"vanish_orphan_{i}") for i in range(4)]
    monkeypatch.setattr(
        "guests.services.training.ensure_auto_training",
        lambda _guest, now=None: (_ for _ in ()).throw(Guest.DoesNotExist("gone")),
    )
    monkeypatch.setattr(
        "guests.services.training.ensure_auto_training_batch",
        lambda _guests, now=None: (_ for _ in ()).throw(Guest.DoesNotExist("gone")),
    )
    assert scan_guest_training(limit=10) == 0

    task_guest = orphan_guests[0]
    task_guest.training_target_level = 2
    task_guest.training_complete_at = now - timedelta(seconds=1)
    task_guest.save(update_fields=["training_target_level", "training_complete_at"])
    monkeypatch.setattr(
        "guests.services.training.finalize_guest_training",
        lambda _guest, now=None: (_ for _ in ()).throw(Guest.DoesNotExist("gone")),
    )
    assert complete_guest_training.run(task_guest.pk) == "not_found"

    assert BotMaintenanceRecovery.objects.filter(scope=BotMaintenanceRecovery.Scope.GUEST).count() == 0
    assert recovery_circuit_is_open(path="guest", now=now) is False
