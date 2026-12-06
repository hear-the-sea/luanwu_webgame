from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

import gameplay.tasks as gameplay_tasks
from battle.models import BattleReport
from core.config import MESSAGE
from gameplay.models import (
    ArenaExchangeRecord,
    ArenaFillServiceEpisode,
    ArenaFillServiceOutcome,
    BotSafetyDecisionAudit,
    JailPrisoner,
    Message,
    ResourceEvent,
    ResourceType,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.utils.cache import CacheKeys
from gameplay.tasks.maintenance import (
    ARENA_EXCHANGE_RETENTION_DAYS,
    ARENA_FILL_SERVICE_RETENTION_DAYS,
    BATTLE_REPORT_RETENTION_DAYS,
    RESOURCE_EVENT_RETENTION_DAYS,
    VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS,
    cleanup_expired_jail_prisoners_task,
    cleanup_old_data_task,
    decay_prisoner_loyalty_task,
)
from guests.models import GuestTemplate


def _create_battle_report(manor, *, opponent_name: str = "test-opponent") -> BattleReport:
    now = timezone.now()
    return BattleReport.objects.create(
        manor=manor,
        opponent_name=opponent_name,
        battle_type="skirmish",
        attacker_team=[],
        attacker_troops={},
        defender_team=[],
        defender_troops={},
        rounds=[],
        losses={},
        drops={},
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )


@pytest.mark.django_db
def test_cleanup_old_data_task_cleans_old_rows_and_keeps_recent(django_user_model, caplog):
    user = django_user_model.objects.create_user(
        username="cleanup_old_data_user",
        password="pass123",
        email="cleanup_old_data_user@test.local",
    )
    manor = ensure_manor(user)

    now = timezone.now()

    old_resource_event = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=123,
        reason=ResourceEvent.Reason.ADMIN_ADJUST,
        note="old resource event",
    )
    new_resource_event = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=456,
        reason=ResourceEvent.Reason.ADMIN_ADJUST,
        note="new resource event",
    )
    ResourceEvent.objects.filter(pk=old_resource_event.pk).update(
        created_at=now - timedelta(days=RESOURCE_EVENT_RETENTION_DAYS + 1)
    )

    old_exchange = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="cleanup_reward_old",
        reward_name="旧兑换",
        cost_coins=100,
        quantity=1,
        payload={},
    )
    new_exchange = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="cleanup_reward_new",
        reward_name="新兑换",
        cost_coins=100,
        quantity=1,
        payload={},
    )
    ArenaExchangeRecord.objects.filter(pk=old_exchange.pk).update(
        created_at=now - timedelta(days=ARENA_EXCHANGE_RETENTION_DAYS + 1)
    )

    old_report = _create_battle_report(manor, opponent_name="old-report")
    new_report = _create_battle_report(manor, opponent_name="new-report")
    BattleReport.objects.filter(pk=old_report.pk).update(
        created_at=now - timedelta(days=BATTLE_REPORT_RETENTION_DAYS + 1)
    )

    old_message = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="old message")
    protected_message = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="old protected reward",
        attachments={"resources": {"silver": 10}},
    )
    claimed_message = Message.objects.create(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="old claimed reward",
        attachments={"resources": {"silver": 10}},
        is_claimed=True,
    )
    new_message = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="new message")
    Message.objects.filter(pk__in=[old_message.pk, protected_message.pk, claimed_message.pk]).update(
        created_at=now - timedelta(days=MESSAGE.RETENTION_DAYS + 1)
    )

    with caplog.at_level(logging.INFO, logger="gameplay.tasks.maintenance"):
        deleted_count = cleanup_old_data_task.run()
    assert deleted_count >= 5

    assert ResourceEvent.objects.filter(pk=old_resource_event.pk).exists() is False
    assert ArenaExchangeRecord.objects.filter(pk=old_exchange.pk).exists() is False
    assert BattleReport.objects.filter(pk=old_report.pk).exists() is False
    assert Message.objects.filter(pk=old_message.pk).exists() is False
    assert Message.objects.filter(pk=claimed_message.pk).exists() is False
    assert Message.objects.filter(pk=protected_message.pk).exists() is True

    assert ResourceEvent.objects.filter(pk=new_resource_event.pk).exists() is True
    assert ArenaExchangeRecord.objects.filter(pk=new_exchange.pk).exists() is True
    assert BattleReport.objects.filter(pk=new_report.pk).exists() is True
    assert Message.objects.filter(pk=new_message.pk).exists() is True
    assert "protected_messages=1" in caplog.text
    assert "dynamically_protected_candidates=" not in caplog.text


@pytest.mark.django_db
def test_cleanup_old_data_task_protects_active_60_day_arena_exchange_limit_records(django_user_model):
    user = django_user_model.objects.create_user(
        username="cleanup_60d_exchange_user",
        password="pass123",
        email="cleanup_60d_exchange_user@test.local",
    )
    manor = ensure_manor(user)
    now = timezone.now()

    active_60d = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="blue_to_purple_pill_exchange",
        reward_name="蓝转紫丸子",
        cost_coins=20000,
        quantity=1,
        payload={},
    )
    expired_60d = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="blue_to_purple_pill_exchange",
        reward_name="蓝转紫丸子",
        cost_coins=20000,
        quantity=1,
        payload={},
    )
    active_30d = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="green_to_blue_pill_exchange",
        reward_name="绿转蓝丸子",
        cost_coins=6000,
        quantity=1,
        payload={},
    )
    expired_30d = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="green_to_blue_pill_exchange",
        reward_name="绿转蓝丸子",
        cost_coins=6000,
        quantity=1,
        payload={},
    )
    old_regular = ArenaExchangeRecord.objects.create(
        manor=manor,
        reward_key="grain_pack_small",
        reward_name="粮草补给",
        cost_coins=80,
        quantity=1,
        payload={},
    )

    ArenaExchangeRecord.objects.filter(pk=active_60d.pk).update(created_at=now - timedelta(days=30))
    ArenaExchangeRecord.objects.filter(pk=expired_60d.pk).update(created_at=now - timedelta(days=61))
    ArenaExchangeRecord.objects.filter(pk=active_30d.pk).update(created_at=now - timedelta(days=20))
    ArenaExchangeRecord.objects.filter(pk=expired_30d.pk).update(created_at=now - timedelta(days=31))
    ArenaExchangeRecord.objects.filter(pk=old_regular.pk).update(
        created_at=now - timedelta(days=ARENA_EXCHANGE_RETENTION_DAYS + 1)
    )

    cleanup_old_data_task.run()

    assert ArenaExchangeRecord.objects.filter(pk=active_60d.pk).exists() is True
    assert ArenaExchangeRecord.objects.filter(pk=expired_60d.pk).exists() is False
    assert ArenaExchangeRecord.objects.filter(pk=active_30d.pk).exists() is True
    assert ArenaExchangeRecord.objects.filter(pk=expired_30d.pk).exists() is False
    assert ArenaExchangeRecord.objects.filter(pk=old_regular.pk).exists() is False


@pytest.mark.django_db
def test_cleanup_old_data_task_deletes_only_published_terminal_fill_evidence_and_old_audits(caplog):
    now = timezone.now()
    old_at = now - timedelta(days=ARENA_FILL_SERVICE_RETENTION_DAYS + 1)
    old_episode = ArenaFillServiceEpisode.objects.create(
        mode="coop",
        event_id=9001,
        virtual_fill_at=old_at,
        checkpoint_at=old_at,
        first_observed_at=old_at,
        last_observed_at=old_at,
        first_real_entry_at=old_at,
        first_demand_at=old_at,
        closed_at=old_at,
        terminal_reason="fulfilled",
        slo_result="human_satisfied",
        last_snapshot={},
        pending_outcomes={},
        publication_pending=False,
    )
    old_outcome = ArenaFillServiceOutcome.objects.create(
        episode=old_episode,
        phase="slo",
        result="human_satisfied",
        logical_at=old_at,
        observed_at=old_at,
        payload={"result": "human_satisfied"},
    )
    ArenaFillServiceOutcome.objects.filter(pk=old_outcome.pk).update(published_at=old_at)
    recent_episode = ArenaFillServiceEpisode.objects.create(
        mode="coop",
        event_id=9002,
        virtual_fill_at=now,
        checkpoint_at=now,
        first_observed_at=now,
        last_observed_at=now,
        closed_at=now,
        terminal_reason="fulfilled",
        slo_result="human_satisfied",
        last_snapshot={},
        pending_outcomes={},
        publication_pending=False,
    )
    old_open_episode = ArenaFillServiceEpisode.objects.create(
        mode="coop",
        event_id=9003,
        virtual_fill_at=old_at,
        checkpoint_at=old_at,
        first_observed_at=old_at,
        last_observed_at=old_at,
        last_snapshot={},
        pending_outcomes={},
        publication_pending=False,
    )
    old_pending_episode = ArenaFillServiceEpisode.objects.create(
        mode="coop",
        event_id=9004,
        virtual_fill_at=old_at,
        checkpoint_at=old_at,
        first_observed_at=old_at,
        last_observed_at=old_at,
        closed_at=old_at,
        terminal_reason="fulfilled",
        slo_result="human_satisfied",
        last_snapshot={},
        pending_outcomes={"slo": {"result": "human_satisfied"}},
        publication_pending=True,
    )
    old_audit = BotSafetyDecisionAudit.objects.create(
        window_id="retention-test",
        policy_version="arena-scoped-v1",
        policy_mode="scoped",
        operation="monitor",
        reasons=[],
        previous_mode="v2_active",
        resulting_mode="v2_active",
        previous_revision=1,
        resulting_revision=2,
    )
    BotSafetyDecisionAudit.objects.filter(pk=old_audit.pk).update(
        created_at=now - timedelta(days=VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS + 1)
    )

    with caplog.at_level(logging.INFO, logger="gameplay.tasks.maintenance"):
        cleanup_old_data_task.run()

    assert not ArenaFillServiceEpisode.objects.filter(pk=old_episode.pk).exists()
    assert not ArenaFillServiceOutcome.objects.filter(pk=old_outcome.pk).exists()
    assert ArenaFillServiceEpisode.objects.filter(pk=recent_episode.pk).exists()
    assert ArenaFillServiceEpisode.objects.filter(pk=old_open_episode.pk).exists()
    assert ArenaFillServiceEpisode.objects.filter(pk=old_pending_episode.pk).exists()
    assert not BotSafetyDecisionAudit.objects.filter(pk=old_audit.pk).exists()
    assert "fill_service_episodes=1" in caplog.text
    assert "fill_service_outcomes=1" in caplog.text
    assert "safety_audits=1" in caplog.text


@pytest.mark.django_db
def test_cleanup_old_data_task_honors_configured_batch_limit(monkeypatch, django_user_model, settings):
    from gameplay.tasks import maintenance

    user = django_user_model.objects.create_user(username="cleanup_batch_limit_user", password="pass123")
    manor = ensure_manor(user)
    stale = [
        ResourceEvent.objects.create(
            manor=manor,
            resource_type=ResourceType.SILVER,
            delta=1,
            reason=ResourceEvent.Reason.ADMIN_ADJUST,
            note=f"stale-{index}",
        )
        for index in range(2)
    ]
    cutoff = timezone.now() - timedelta(days=RESOURCE_EVENT_RETENTION_DAYS + 1)
    ResourceEvent.objects.filter(pk__in=[row.pk for row in stale]).update(created_at=cutoff)
    monkeypatch.setattr(maintenance, "CLEANUP_TASK_BATCH_SIZE", 1)
    monkeypatch.setattr(maintenance, "CLEANUP_HISTORY_BATCH_SIZE", 1)
    settings.CLEANUP_TASK_MAX_BATCHES = 1

    cleanup_old_data_task.run()

    assert ResourceEvent.objects.filter(pk__in=[row.pk for row in stale]).count() == 1

    cleanup_old_data_task.run()

    assert ResourceEvent.objects.filter(pk__in=[row.pk for row in stale]).exists() is False


@pytest.mark.django_db
def test_cleanup_old_data_task_invalidates_unread_cache_for_each_deleted_message_manor(
    django_user_model,
):
    cache_keys = []
    for index in range(2):
        user = django_user_model.objects.create_user(
            username=f"cleanup_message_cache_user_{index}",
            password="pass123",
        )
        manor = ensure_manor(user)
        message = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title=f"old message {index}")
        Message.objects.filter(pk=message.pk).update(
            created_at=timezone.now() - timedelta(days=MESSAGE.RETENTION_DAYS + 1)
        )
        cache_key = CacheKeys.unread_count(manor.pk)
        cache.set(cache_key, 999, timeout=60)
        cache_keys.append(cache_key)

    try:
        cleanup_old_data_task.run()

        assert [cache.get(cache_key) for cache_key in cache_keys] == [None, None]
    finally:
        cache.delete_many(cache_keys)


@pytest.mark.django_db
def test_decay_prisoner_loyalty_clamps_to_floor_and_preserves_lower_values(
    django_user_model,
):
    captor = ensure_manor(django_user_model.objects.create_user(username="loyalty_decay_captor"))
    original = ensure_manor(django_user_model.objects.create_user(username="loyalty_decay_original"))
    template = GuestTemplate.objects.create(
        key="loyalty_decay_prisoner",
        name="忠诚衰减囚徒",
        rarity="gray",
        archetype="civil",
        base_attack=10,
        base_intellect=10,
    )

    prisoners = [
        JailPrisoner.objects.create(
            captor=captor,
            original_manor=original,
            guest_template=template,
            original_guest_name=f"衰减测试{index}",
            original_level=1,
            loyalty=loyalty,
            captured_loyalty=loyalty,
            status=status,
        )
        for index, (loyalty, status) in enumerate(
            (
                (20, JailPrisoner.Status.HELD),
                (35, JailPrisoner.Status.HELD),
                (38, JailPrisoner.Status.HELD),
                (40, JailPrisoner.Status.HELD),
                (43, JailPrisoner.Status.HELD),
                (50, JailPrisoner.Status.RELEASED),
            )
        )
    ]

    assert decay_prisoner_loyalty_task.run() == 3
    assert list(
        JailPrisoner.objects.filter(pk__in=[prisoner.pk for prisoner in prisoners])
        .order_by("pk")
        .values_list("loyalty", flat=True)
    ) == [20, 35, 35, 35, 38, 50]


@pytest.mark.django_db
def test_decay_prisoner_loyalty_floors_unsigned_values_without_underflow(
    django_user_model,
    monkeypatch,
):
    from gameplay.constants import PVPConstants

    monkeypatch.setattr(PVPConstants, "JAIL_LOYALTY_DECAY_FLOOR", 0)
    captor = ensure_manor(django_user_model.objects.create_user(username="loyalty_decay_zero_captor"))
    original = ensure_manor(django_user_model.objects.create_user(username="loyalty_decay_zero_original"))
    template = GuestTemplate.objects.create(
        key="loyalty_decay_zero_prisoner",
        name="零下限衰减囚徒",
        rarity="gray",
        archetype="civil",
        base_attack=10,
        base_intellect=10,
    )

    prisoners = [
        JailPrisoner.objects.create(
            captor=captor,
            original_manor=original,
            guest_template=template,
            original_guest_name=f"零下限测试{index}",
            original_level=1,
            loyalty=loyalty,
            captured_loyalty=loyalty,
            status=status,
        )
        for index, (loyalty, status) in enumerate(
            (
                (3, JailPrisoner.Status.HELD),
                (5, JailPrisoner.Status.HELD),
                (8, JailPrisoner.Status.HELD),
                (3, JailPrisoner.Status.RELEASED),
            )
        )
    ]

    assert decay_prisoner_loyalty_task.run() == 3
    assert list(
        JailPrisoner.objects.filter(pk__in=[prisoner.pk for prisoner in prisoners])
        .order_by("pk")
        .values_list("loyalty", flat=True)
    ) == [0, 0, 3, 3]


def test_cleanup_expired_jail_prisoners_task_freezes_as_of_and_returns_summary(monkeypatch):
    as_of = datetime(2026, 7, 29, 0, 0, tzinfo=UTC)
    observed = {}

    class _Result:
        def to_payload(self):
            return {"cutoff": "2026-06-29T00:00:00+00:00", "released": 2, "skipped": 0, "failed": 0}

    def _cleanup(*, as_of, batch_size, max_batches):
        observed.update(as_of=as_of, batch_size=batch_size, max_batches=max_batches)
        return _Result()

    monkeypatch.setattr("gameplay.tasks.maintenance.cleanup_expired_jail_prisoners", _cleanup)
    monkeypatch.setattr(
        "gameplay.tasks.maintenance.cleanup_expired_pending_return_prisoners",
        lambda *, as_of, batch_size, max_batches: 0,
    )

    result = cleanup_expired_jail_prisoners_task.run(as_of=as_of.isoformat(), batch_size=7, max_batches=3)

    assert observed == {"as_of": as_of, "batch_size": 7, "max_batches": 3}
    assert result["released"] == 2


def test_cleanup_expired_jail_prisoners_task_is_exported_routed_and_runs_every_five_minutes():
    task = cleanup_expired_jail_prisoners_task
    assert gameplay_tasks.cleanup_expired_jail_prisoners_task is task
    assert task.name == "gameplay.cleanup_expired_jail_prisoners"
    assert settings.CELERY_TASK_ROUTES[task.name] == {"queue": settings.CELERY_TIMER_MAINTENANCE_QUEUE}
    schedule = settings.CELERY_BEAT_SCHEDULE["cleanup-expired-jail-prisoners"]
    assert schedule["task"] == task.name
    assert schedule["schedule"]._orig_minute == "*/5"
