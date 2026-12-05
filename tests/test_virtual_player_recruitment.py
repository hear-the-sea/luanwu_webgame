from __future__ import annotations

import random
from datetime import UTC, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from gameplay.constants import BuildingKeys
from gameplay.models import BotProfile, BotRuntimeRoutingState, BotSafetyMetricEvent, Building, Manor
from gameplay.services.manor.core import ensure_manor
from gameplay.services.virtual_player_core import recruitment as virtual_recruitment
from gameplay.services.virtual_player_core.archetype_pacing import resolve_archetype_pacing
from gameplay.services.virtual_player_core.config import load_virtual_player_config
from gameplay.services.virtual_player_core.recruitment import (
    VIRTUAL_RECRUITMENT_LOCKED_POOL_PLAN,
    VIRTUAL_RECRUITMENT_POOL_PLAN,
    VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    VIRTUAL_RECRUITMENT_RARITY_POLICY_VERSION,
    VirtualRecruitmentError,
    VirtualRecruitmentStatus,
    _frozen_rarity,
    _virtual_recruitment_rarity_distribution,
    finalize_virtual_guest_recruitment,
    iter_virtual_recruitment_schedule,
    load_virtual_recruitment_pool_silver_costs,
    schedule_due_virtual_recruitments,
    start_next_due_virtual_recruitment,
    start_virtual_recruitment,
    virtual_recruitment_daily_silver_cost,
)
from gameplay.services.virtual_player_core.safety_metrics import SAFETY_HEARTBEAT_METRIC
from guests.models import (
    Guest,
    GuestRecruitment,
    GuestTemplate,
    RecruitmentCandidate,
    RecruitmentPool,
    RecruitmentRecord,
)
from guests.services.recruitment_guests import create_guest_from_template
from guests.utils.recruitment_utils import get_recruitment_rarity_distribution


def _seed_healthy_recruitment_runtime(now):
    """Exercise real routing/preflight with evidence at each test's logical clock."""
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={"bootstrap_mode": "v2_active", "maintenance_mode": "v2_active", "calibration_routes": []},
    )
    heartbeat_at = now.astimezone(UTC).replace(second=0, microsecond=0)
    BotSafetyMetricEvent.objects.update_or_create(
        event_id=f"safety-heartbeat:safety_monitor:{heartbeat_at.strftime('%Y%m%dT%H%MZ')}",
        defaults={
            "metric_name": SAFETY_HEARTBEAT_METRIC,
            "occurred_at": heartbeat_at,
            "dimensions": {"stream": "safety_monitor"},
            "value": 1,
            "payload_digest": "a" * 64,
        },
    )


def _create_v2_profile(
    django_user_model,
    *,
    username: str,
    silver: int = 1_000_000,
    prestige: int = 0,
    juxian_level: int = 15,
) -> BotProfile:
    user = django_user_model.objects.create_user(username=username, password="pass123")
    manor = ensure_manor(user)
    Building.objects.filter(manor=manor, building_type__key=BuildingKeys.JUXIAN_ZHUANG).update(level=juxian_level)
    Manor.objects.filter(pk=manor.pk).update(silver=silver, grain=100_000, prestige=prestige)
    now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)
    return BotProfile.objects.create(
        manor=manor,
        archetype=BotProfile.Archetype.BALANCED,
        state=BotProfile.State.ACTIVE,
        prestige_band="newbie",
        target_prestige_band="newbie",
        current_prestige_band="newbie",
        growth_seed=991_000 + int(manor.id),
        growth_stage=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
        engine_version=2,
        rng_version=1,
        plan_schema_version=1,
        policy_version=2,
        policy_checksum="b" * 64,
        last_strength_increase_at=now,
        v2_enrolled_at=now,
    )


@pytest.mark.django_db
def test_virtual_recruitment_cashflow_forecast_reuses_real_pool_prices(load_guest_data):
    costs = dict(load_virtual_recruitment_pool_silver_costs())

    assert (
        virtual_recruitment_daily_silver_cost(
            prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD - 1,
            pool_silver_costs=costs,
        )
        == 3 * costs["xiangshi"] + 3 * costs["cunmu"]
    )
    assert (
        virtual_recruitment_daily_silver_cost(
            prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
            pool_silver_costs=costs,
        )
        == 3 * costs["dianshi"] + 3 * costs["xiangshi"] + 3 * costs["cunmu"]
    )


def test_virtual_recruitment_rarity_policy_scales_down_high_rarities():
    from guests.utils.recruitment_utils import get_recruitment_rarity_distribution

    base_total, _base_weights, base_distribution = get_recruitment_rarity_distribution()
    virtual_total, virtual_distribution = _virtual_recruitment_rarity_distribution()

    base_weights = dict(base_distribution)
    adjusted_weights = dict(virtual_distribution)
    assert virtual_total == base_total
    assert adjusted_weights["green"] == base_weights["green"] // 2
    assert adjusted_weights["blue"] == base_weights["blue"] // 5
    assert adjusted_weights["hermit"] == base_weights["hermit"] // 5
    assert adjusted_weights["purple"] == base_weights["purple"] // 10
    assert adjusted_weights["orange"] == 0
    removed_total = sum(
        base_weights[rarity] - adjusted_weights[rarity] for rarity in ("green", "blue", "hermit", "purple", "orange")
    )
    assert adjusted_weights["black"] == base_weights["black"] + removed_total
    assert all(
        adjusted_weights[rarity] == base_weights[rarity]
        for rarity in base_weights
        if rarity not in {"green", "blue", "hermit", "purple", "orange", "black"}
    )
    # The virtual overlay is pure; the real-player cache remains untouched.
    refreshed_total, _refreshed_weights, refreshed_distribution = get_recruitment_rarity_distribution()
    assert refreshed_total == base_total
    assert dict(refreshed_distribution) == base_weights


def test_virtual_recruitment_rarity_policy_keeps_legacy_snapshots_usable():
    assert (
        _frozen_rarity(
            random.Random(1),
            {
                "rarity": {
                    "total_weight": 1,
                    "distribution": [{"rarity": "black", "weight": 1}],
                }
            },
        )
        == "black"
    )
    # Historical v2 queued snapshots remain settleable after upgrading policy to v3.
    assert (
        _frozen_rarity(
            random.Random(1),
            {
                "rarity": {
                    "policy_version": 2,
                    "adjustments": {
                        "purple": {"numerator": 1, "denominator": 2},
                        "orange": {"numerator": 1, "denominator": 2},
                    },
                    "total_weight": 1,
                    "distribution": [{"rarity": "black", "weight": 1}],
                }
            },
        )
        == "black"
    )


def test_virtual_recruitment_rarity_policy_rejects_mismatched_current_metadata():
    with pytest.raises(VirtualRecruitmentError, match="策略元数据不一致"):
        _frozen_rarity(
            random.Random(1),
            {
                "rarity": {
                    "policy_version": VIRTUAL_RECRUITMENT_RARITY_POLICY_VERSION,
                    "adjustments": {},
                    "total_weight": 1,
                    "distribution": [{"rarity": "black", "weight": 1}],
                }
            },
        )


def test_virtual_recruitment_rarity_policy_rejects_non_exact_weight_scaling(monkeypatch):
    import gameplay.services.virtual_player_core.recruitment as virtual_recruitment_service

    monkeypatch.setattr(
        virtual_recruitment_service,
        "get_recruitment_rarity_distribution",
        lambda: (100, (), (("black", 97), ("purple", 3), ("orange", 0))),
    )
    with pytest.raises(VirtualRecruitmentError, match="无法按策略精确缩放"):
        _virtual_recruitment_rarity_distribution()


@pytest.mark.django_db
def test_virtual_recruitment_schedule_is_deterministic_and_balanced(django_user_model, load_guest_data):
    profile = _create_v2_profile(django_user_model, username="virtual_recruit_schedule")
    now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)

    first = iter_virtual_recruitment_schedule(profile.id, now=now)
    second = iter_virtual_recruitment_schedule(profile.id, now=now)

    assert first == second
    assert len(first) == 6
    assert tuple(item.pool_key for item in first) == VIRTUAL_RECRUITMENT_LOCKED_POOL_PLAN
    assert {
        pool_key: sum(row.pool_key == pool_key for row in first) for pool_key in ("dianshi", "xiangshi", "cunmu")
    } == {
        "dianshi": 0,
        "xiangshi": 3,
        "cunmu": 3,
    }
    assert len({item.operation_id for item in first}) == 6


@pytest.mark.django_db
def test_virtual_recruitment_restores_dianshi_at_prestige_threshold(django_user_model, load_guest_data):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_threshold",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    )

    schedule = iter_virtual_recruitment_schedule(profile.id, now=timezone.now())

    assert len(schedule) == 9
    assert tuple(item.pool_key for item in schedule) == VIRTUAL_RECRUITMENT_POOL_PLAN
    assert all(item.dianshi_unlocked for item in schedule)


@pytest.mark.django_db
def test_virtual_recruitment_daily_snapshot_does_not_add_dianshi_midday(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_snapshot_boundary",
        prestige=0,
    )
    now = timezone.localtime(timezone.now()).replace(hour=10, minute=0, second=0, microsecond=0)

    first = iter_virtual_recruitment_schedule(profile.id, now=now)
    assert len(first) == 6

    _seed_healthy_recruitment_runtime(first[0].due_at + timedelta(seconds=1))
    settled = start_virtual_recruitment(first[0], now=first[0].due_at + timedelta(seconds=1))
    assert settled.status is VirtualRecruitmentStatus.STARTED

    Manor.objects.filter(pk=profile.manor_id).update(prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD)
    same_day = iter_virtual_recruitment_schedule(profile.id, now=now + timedelta(hours=1))
    assert len(same_day) == 6
    assert not any(item.pool_key == "dianshi" for item in same_day)

    next_day = iter_virtual_recruitment_schedule(profile.id, now=now + timedelta(days=1))
    assert len(next_day) == 9
    assert sum(item.pool_key == "dianshi" for item in next_day) == 3


@pytest.mark.django_db
def test_virtual_recruitment_low_prestige_batch_has_no_dianshi_records(django_user_model, load_guest_data):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_no_dianshi_below_target",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD - 1,
    )
    schedule = iter_virtual_recruitment_schedule(profile.id, now=timezone.now())
    assert len(schedule) == 6
    assert all(item.pool_key != "dianshi" for item in schedule)

    _seed_healthy_recruitment_runtime(schedule[0].due_at + timedelta(seconds=1))
    result = start_virtual_recruitment(schedule[0], now=schedule[0].due_at + timedelta(seconds=1))

    assert result.status is VirtualRecruitmentStatus.STARTED
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
        quota_date=schedule[0].quota_date,
    )
    assert recruitments.count() == 6
    assert not recruitments.filter(pool__key="dianshi").exists()
    assert {row.pool.key for row in recruitments} == {"xiangshi", "cunmu"}


@pytest.mark.django_db
def test_virtual_recruitment_schedule_uses_archetype_pool_weights(django_user_model, load_guest_data):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_weighted",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    )
    pacing = resolve_archetype_pacing(load_virtual_player_config(), "dojo")

    schedule = iter_virtual_recruitment_schedule(profile.id, now=timezone.now(), pacing=pacing)
    pool_keys = dict(pacing.recruitment_pool_weights)
    counts = {pool_key: sum(item.pool_key == pool_key for item in schedule) for pool_key in pool_keys}

    assert sum(counts.values()) == 9
    assert counts == {"dianshi": 3, "xiangshi": 3, "cunmu": 3}
    assert all(item.pool_quota == counts[item.pool_key] for item in schedule)


@pytest.mark.django_db
def test_virtual_recruitment_starts_with_snapshot_and_without_action_points(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_start",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    )
    manor = profile.manor
    pool = RecruitmentPool.objects.get(key="cunmu")
    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == pool.key
    )
    now = schedule.due_at + timedelta(seconds=1)
    manor.refresh_from_db()
    before_silver = manor.silver
    before_action_points = manor.action_points

    _seed_healthy_recruitment_runtime(now)
    result = start_virtual_recruitment(schedule, now=now)

    assert result.status is VirtualRecruitmentStatus.STARTED
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
        quota_date=schedule.quota_date,
    )
    assert recruitments.count() == 9
    assert not recruitments.filter(status=GuestRecruitment.Status.PENDING).exists()
    recruitment = recruitments.get(operation_id=schedule.operation_id)
    manor.refresh_from_db()
    assert recruitment.source == GuestRecruitment.Source.VIRTUAL
    assert recruitment.bot_profile_id == profile.id
    assert recruitment.quota_date == schedule.quota_date
    assert recruitment.quota_ordinal == schedule.quota_ordinal
    assert recruitment.pool_snapshot["snapshot_version"] == 1
    rarity_snapshot = recruitment.pool_snapshot["rarity"]
    assert rarity_snapshot["policy_version"] == VIRTUAL_RECRUITMENT_RARITY_POLICY_VERSION
    assert rarity_snapshot["adjustments"] == {
        "green": {"numerator": 1, "denominator": 2},
        "blue": {"numerator": 1, "denominator": 5},
        "hermit": {"numerator": 1, "denominator": 5},
        "purple": {"numerator": 1, "denominator": 10},
        "orange": {"numerator": 0, "denominator": 1},
    }
    assert rarity_snapshot["distribution"]
    rarity_weights = {row["rarity"]: row["weight"] for row in rarity_snapshot["distribution"]}
    total_weight, _, base_distribution = get_recruitment_rarity_distribution()
    base_weights = dict(base_distribution)
    assert rarity_weights["green"] == base_weights["green"] // 2
    assert rarity_weights["blue"] == base_weights["blue"] // 5
    assert rarity_weights["hermit"] == base_weights["hermit"] // 5
    assert rarity_weights["purple"] == base_weights["purple"] // 10
    assert rarity_weights["orange"] == 0
    assert rarity_weights["black"] == base_weights["black"] + sum(
        base_weights[rarity] - rarity_weights[rarity] for rarity in ("green", "blue", "hermit", "purple", "orange")
    )
    assert sum(rarity_weights.values()) == total_weight
    preview = recruitment.pool_snapshot["candidate_preview"]
    assert preview["salary"] == recruitment.salary_commitment
    assert preview["template_id"] > 0
    assert preview["custom_name"]
    assert recruitment.pool_snapshot["pool"]["draw_count"] == pool.draw_count + manor.tavern_recruitment_bonus
    total_cost = sum(int((row.cost or {}).get("silver", 0)) for row in recruitments)
    assert manor.silver == before_silver - total_cost
    assert manor.action_points == before_action_points
    assert not RecruitmentCandidate.objects.filter(manor_id=manor.id).exists()


@pytest.mark.django_db
def test_virtual_recruitment_is_immediate_and_idempotent(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_complete",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    )
    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == "cunmu"
    )
    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(seconds=1))
    start_result = start_virtual_recruitment(schedule, now=schedule.due_at + timedelta(seconds=1))
    recruitment = GuestRecruitment.objects.get(pk=start_result.recruitment_id)
    recruitment.refresh_from_db()

    first_guest_count = Guest.objects.filter(manor_id=profile.manor_id).count()
    first_record_count = RecruitmentRecord.objects.filter(manor_id=profile.manor_id).count()
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
        quota_date=schedule.quota_date,
    )
    assert recruitments.count() == 9
    assert first_guest_count > 0
    assert first_record_count == sum(int(row.result_count) for row in recruitments)
    assert not RecruitmentCandidate.objects.filter(manor_id=profile.manor_id).exists()
    assert recruitment.duration_seconds == 0
    assert recruitment.pool_snapshot["settlement"]["mode"] == "instant_batch"
    assert recruitment.refresh_from_db() is None
    assert recruitment.status == GuestRecruitment.Status.COMPLETED
    assert recruitment.result_count in {0, 1}

    assert finalize_virtual_guest_recruitment(recruitment.id, now=timezone.now()) is False
    assert Guest.objects.filter(manor_id=profile.manor_id).count() == first_guest_count
    assert RecruitmentRecord.objects.filter(manor_id=profile.manor_id).count() == first_record_count


@pytest.mark.django_db
def test_virtual_recruitment_does_not_schedule_completion_worker(
    django_user_model,
    load_guest_data,
):
    from guests.tasks import complete_guest_recruitment

    profile = _create_v2_profile(django_user_model, username="virtual_recruit_event")
    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == "cunmu"
    )
    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(seconds=1))
    start_result = start_virtual_recruitment(schedule, now=schedule.due_at + timedelta(seconds=1))
    recruitment = GuestRecruitment.objects.get(pk=start_result.recruitment_id)

    assert recruitment.status == GuestRecruitment.Status.COMPLETED
    assert complete_guest_recruitment.run(recruitment.id) == "skipped"


@pytest.mark.django_db
def test_virtual_recruitment_ignores_salary_runway_and_spends_recruitment_cost(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(django_user_model, username="virtual_recruit_runway", silver=1_000)
    manor = profile.manor
    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == "cunmu"
    )
    Manor.objects.filter(pk=profile.manor_id).update(resource_updated_at=schedule.due_at)
    manor.refresh_from_db()
    before_silver = manor.silver

    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(seconds=1))
    result = start_virtual_recruitment(schedule, now=schedule.due_at + timedelta(seconds=1))

    manor.refresh_from_db()
    assert result.status is VirtualRecruitmentStatus.DEFERRED
    assert result.reason == "insufficient_resource"
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
    )
    assert recruitments.exists()
    assert result.recruitment_ids == tuple(recruitments.order_by("quota_ordinal").values_list("id", flat=True))
    assert result.deferred_slots > 0
    assert manor.silver == before_silver - sum(int((row.cost or {}).get("silver", 0)) for row in recruitments)


@pytest.mark.django_db
def test_virtual_recruitment_insufficient_silver_defers_without_consuming_quota(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(django_user_model, username="virtual_recruit_deferred", silver=0)
    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == "cunmu"
    )
    now = schedule.due_at + timedelta(seconds=1)
    Manor.objects.filter(pk=profile.manor_id).update(resource_updated_at=now)

    _seed_healthy_recruitment_runtime(now)
    deferred = start_virtual_recruitment(schedule, now=now)

    assert deferred.status is VirtualRecruitmentStatus.DEFERRED
    assert deferred.reason == "insufficient_resource"
    assert not GuestRecruitment.objects.filter(operation_id=schedule.operation_id).exists()

    Manor.objects.filter(pk=profile.manor_id).update(silver=1_000_000)
    _seed_healthy_recruitment_runtime(now + timedelta(minutes=15))
    retried = start_virtual_recruitment(schedule, now=now + timedelta(minutes=15))

    assert retried.status is VirtualRecruitmentStatus.STARTED
    assert GuestRecruitment.objects.filter(operation_id=schedule.operation_id).count() == 1


@pytest.mark.django_db
def test_virtual_recruitment_defers_without_spending_when_roster_is_full(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(django_user_model, username="virtual_recruit_full_roster", juxian_level=1)
    manor = profile.manor
    full_roster_template = GuestTemplate.objects.create(
        key="virtual_recruit_full_roster_orange",
        name="满员测试门客",
        archetype="military",
        rarity="orange",
        base_attack=10_000,
        base_intellect=10_000,
        base_defense=10_000,
        base_agility=10_000,
        base_hp=10_000,
        recruitable=False,
    )
    capacity = manor.guest_capacity
    for index in range(capacity):
        create_guest_from_template(
            manor=manor,
            template=full_roster_template,
            rarity="orange",
            custom_name=f"满员测试门客{index + 1}",
        )

    schedule = next(
        item for item in iter_virtual_recruitment_schedule(profile.id, now=timezone.now()) if item.pool_key == "cunmu"
    )
    manor.refresh_from_db()
    before_silver = manor.silver
    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(seconds=1))
    start_result = start_virtual_recruitment(schedule, now=schedule.due_at + timedelta(seconds=1))

    profile.refresh_from_db()
    manor.refresh_from_db()
    assert start_result.status is VirtualRecruitmentStatus.STARTED
    assert start_result.reason == "guest_capacity_full"
    assert len(start_result.recruitment_ids) == len(iter_virtual_recruitment_schedule(profile.id, now=timezone.now()))
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
        quota_date=schedule.quota_date,
    )
    assert recruitments.count() == len(start_result.recruitment_ids)
    assert all(recruitment.status == GuestRecruitment.Status.COMPLETED for recruitment in recruitments)
    assert all(recruitment.result_count == 0 for recruitment in recruitments)
    assert all(recruitment.error_message == "guest_capacity_full" for recruitment in recruitments)
    assert all(recruitment.salary_commitment == 0 for recruitment in recruitments)
    assert manor.silver == before_silver
    assert Guest.objects.filter(manor_id=manor.id).count() == capacity
    assert profile.next_recruitment_at is not None
    assert timezone.localtime(profile.next_recruitment_at).date() > schedule.quota_date
    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(minutes=15))
    assert (
        start_next_due_virtual_recruitment(profile.id, now=schedule.due_at + timedelta(minutes=15)).status
        is VirtualRecruitmentStatus.NOT_DUE
    )


@pytest.mark.django_db
@pytest.mark.parametrize("legacy_queue", [False, True])
def test_virtual_recruitment_keeps_existing_guest_when_roster_has_space(
    django_user_model,
    load_guest_data,
    monkeypatch,
    legacy_queue,
):
    from gameplay.services.virtual_player_core import recruitment as virtual_recruitment

    profile = _create_v2_profile(django_user_model, username=f"virtual_recruit_spare_slot_{legacy_queue}")
    manor = profile.manor
    low_template = GuestTemplate.objects.create(
        key="virtual_recruit_spare_slot_black", name="原有门客", archetype="military", rarity="black"
    )
    high_template = GuestTemplate.objects.create(
        key="virtual_recruit_spare_slot_green", name="新门客", archetype="military", rarity="green"
    )
    existing = create_guest_from_template(manor=manor, template=low_template, rarity="black")
    schedule = iter_virtual_recruitment_schedule(profile.id, now=timezone.now())[0]
    now = schedule.due_at + timedelta(seconds=1)
    Guest.objects.filter(pk=existing.pk).update(training_complete_at=now + timedelta(hours=1))

    def draw_candidate(**kwargs):
        guest = create_guest_from_template(manor=kwargs["manor"], template=high_template, rarity="green", save=False)
        return [virtual_recruitment._DrawnGuest(guest=guest, rarity="green", template_id=high_template.id)]

    monkeypatch.setattr(virtual_recruitment, "_draw_virtual_candidates", draw_candidate)
    _seed_healthy_recruitment_runtime(now)
    assert manor.guest_capacity > 1 + len(iter_virtual_recruitment_schedule(profile.id, now=now))

    if legacy_queue:
        recruitment = GuestRecruitment.objects.create(
            manor=manor,
            bot_profile=profile,
            pool=RecruitmentPool.objects.get(key=schedule.pool_key),
            source=GuestRecruitment.Source.VIRTUAL,
            operation_id=schedule.operation_id,
            quota_date=schedule.quota_date,
            quota_ordinal=schedule.quota_ordinal,
            status=GuestRecruitment.Status.PENDING,
            seed=1,
            complete_at=now,
        )
        assert finalize_virtual_guest_recruitment(recruitment.id, now=now)
        recruited_count = 1
    else:
        result = start_virtual_recruitment(schedule, now=now)
        assert result.status is VirtualRecruitmentStatus.STARTED
        recruited_count = sum(
            GuestRecruitment.objects.filter(bot_profile=profile).values_list("result_count", flat=True)
        )

    existing.refresh_from_db()
    assert existing.training_complete_at == now + timedelta(hours=1)
    assert Guest.objects.filter(manor=manor).count() == 1 + recruited_count


@pytest.mark.django_db
def test_virtual_recruitment_replaces_lower_power_guest_when_rarity_is_higher(
    django_user_model,
    load_guest_data,
):
    from gameplay.services.virtual_player_core import recruitment as virtual_recruitment

    profile = _create_v2_profile(django_user_model, username="virtual_recruit_rarity_only", juxian_level=1)
    victim_template = GuestTemplate.objects.create(
        key="virtual_recruit_rarity_only_green",
        name="高战力低稀有度门客",
        archetype="military",
        rarity="green",
        base_attack=10_000,
        base_intellect=10_000,
        base_defense=10_000,
        base_agility=10_000,
        base_hp=10_000,
        recruitable=False,
    )
    candidate_template = GuestTemplate.objects.create(
        key="virtual_recruit_rarity_only_orange",
        name="低战力高稀有度门客",
        archetype="military",
        rarity="orange",
        base_attack=1,
        base_intellect=1,
        base_defense=1,
        base_agility=1,
        base_hp=1,
        recruitable=False,
    )
    victim = create_guest_from_template(manor=profile.manor, template=victim_template, rarity="green")
    candidate_guest = create_guest_from_template(
        manor=profile.manor,
        template=candidate_template,
        rarity="orange",
        save=False,
    )
    candidate = virtual_recruitment._DrawnGuest(
        guest=candidate_guest,
        rarity="orange",
        template_id=int(candidate_template.id),
    )

    assert virtual_recruitment._guest_power(victim) > virtual_recruitment._guest_power(candidate_guest)
    assert virtual_recruitment._replacement_guest(guests=[victim], candidate=candidate) == victim


@pytest.mark.django_db
def test_virtual_recruitment_scanner_is_bounded_and_does_not_duplicate_pending_queue(
    django_user_model,
    load_guest_data,
):
    profile = _create_v2_profile(
        django_user_model,
        username="virtual_recruit_scan",
        prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
    )
    schedule_now = timezone.now() + timedelta(days=1)
    scan_now = iter_virtual_recruitment_schedule(profile.id, now=schedule_now)[0].due_at + timedelta(seconds=1)

    _seed_healthy_recruitment_runtime(scan_now)
    assert schedule_due_virtual_recruitments(now=scan_now, limit=1) == 1
    assert schedule_due_virtual_recruitments(now=scan_now, limit=1) == 0
    recruitments = GuestRecruitment.objects.filter(
        bot_profile_id=profile.id,
        source=GuestRecruitment.Source.VIRTUAL,
    )
    assert recruitments.count() == 9
    assert not recruitments.filter(status=GuestRecruitment.Status.PENDING).exists()
    assert all(recruitment.duration_seconds == 0 for recruitment in recruitments)


@pytest.mark.django_db
def test_virtual_recruitment_scan_yields_at_its_time_budget(
    django_user_model,
    monkeypatch,
):
    first = _create_v2_profile(django_user_model, username="virtual_recruit_budget_first")
    second = _create_v2_profile(django_user_model, username="virtual_recruit_budget_second")
    scan_now = timezone.now()
    BotProfile.objects.filter(pk__in=(first.pk, second.pk)).update(next_recruitment_at=scan_now - timedelta(minutes=1))
    _seed_healthy_recruitment_runtime(scan_now)

    monotonic_values = iter((0.0, 0.0, virtual_recruitment.VIRTUAL_RECRUITMENT_SCAN_BUDGET_SECONDS + 1))
    monkeypatch.setattr(virtual_recruitment, "monotonic", lambda: next(monotonic_values))
    processed_profile_ids: list[int] = []

    def _start_next_due(profile_id, *, now, pacing):
        processed_profile_ids.append(profile_id)
        return virtual_recruitment.VirtualRecruitmentResult(VirtualRecruitmentStatus.STARTED, "started")

    monkeypatch.setattr(virtual_recruitment, "start_next_due_virtual_recruitment", _start_next_due)
    monkeypatch.setattr(virtual_recruitment, "_refresh_recruitment_due_hint", lambda *_args, **_kwargs: None)

    assert virtual_recruitment.schedule_due_virtual_recruitments(now=scan_now, limit=2) == 1
    assert processed_profile_ids == [first.pk]
    assert BotProfile.objects.filter(pk=second.pk, next_recruitment_at__lte=scan_now).exists()


@pytest.mark.django_db
def test_virtual_recruitment_due_index_skips_future_head_and_reaches_later_due_profile(
    django_user_model,
    load_guest_data,
):
    head = _create_v2_profile(django_user_model, username="virtual_recruit_future_head")
    due = _create_v2_profile(django_user_model, username="virtual_recruit_later_due")
    schedule_now = timezone.now() + timedelta(days=1)
    scan_now = iter_virtual_recruitment_schedule(due.id, now=schedule_now)[0].due_at + timedelta(seconds=1)
    BotProfile.objects.filter(pk=head.pk).update(next_recruitment_at=scan_now + timedelta(days=1))
    BotProfile.objects.filter(pk=due.pk).update(next_recruitment_at=scan_now - timedelta(minutes=1))

    _seed_healthy_recruitment_runtime(scan_now)
    assert schedule_due_virtual_recruitments(now=scan_now, limit=1) == 1
    assert GuestRecruitment.objects.filter(bot_profile_id=due.id, source=GuestRecruitment.Source.VIRTUAL).exists()
    assert not GuestRecruitment.objects.filter(bot_profile_id=head.id, source=GuestRecruitment.Source.VIRTUAL).exists()


@pytest.mark.django_db
def test_virtual_recruitment_due_index_prioritizes_known_due_rows_over_uninitialized_hints(
    django_user_model,
    load_guest_data,
):
    uninitialized = _create_v2_profile(django_user_model, username="virtual_recruit_uninitialized")
    due = _create_v2_profile(django_user_model, username="virtual_recruit_known_due")
    schedule_now = timezone.now() + timedelta(days=1)
    scan_now = iter_virtual_recruitment_schedule(due.id, now=schedule_now)[0].due_at + timedelta(seconds=1)
    BotProfile.objects.filter(pk=due.pk).update(next_recruitment_at=scan_now - timedelta(minutes=1))

    _seed_healthy_recruitment_runtime(scan_now)
    assert schedule_due_virtual_recruitments(now=scan_now, limit=1) == 1
    assert GuestRecruitment.objects.filter(bot_profile_id=due.id, source=GuestRecruitment.Source.VIRTUAL).exists()
    assert not GuestRecruitment.objects.filter(
        bot_profile_id=uninitialized.id,
        source=GuestRecruitment.Source.VIRTUAL,
    ).exists()


@pytest.mark.django_db
def test_virtual_recruitment_batch_scan_reuses_catalog_and_avoids_second_hint_transaction(
    django_user_model,
    load_guest_data,
    monkeypatch,
):
    profiles = [
        _create_v2_profile(
            django_user_model,
            username=f"virtual_recruit_batch_opt_{index}",
            prestige=VIRTUAL_RECRUITMENT_PRESTIGE_THRESHOLD,
        )
        for index in range(3)
    ]
    schedule_now = timezone.now() + timedelta(days=1)
    scan_now = max(
        iter_virtual_recruitment_schedule(profile.id, now=schedule_now)[0].due_at for profile in profiles
    ) + timedelta(seconds=1)
    _seed_healthy_recruitment_runtime(scan_now)

    refresh_hint_calls: list[int] = []
    original_refresh = virtual_recruitment._refresh_recruitment_due_hint

    def _track_refresh(profile_id, **kwargs):
        refresh_hint_calls.append(int(profile_id))
        return original_refresh(profile_id, **kwargs)

    monkeypatch.setattr(virtual_recruitment, "_refresh_recruitment_due_hint", _track_refresh)

    with CaptureQueriesContext(connection) as captured:
        started = schedule_due_virtual_recruitments(now=scan_now, limit=3)

    assert started == 3
    assert refresh_hint_calls == []
    pool_queries = [
        row["sql"]
        for row in captured
        if "guests_recruitmentpool" in row["sql"] and "guests_recruitmentpoolentry" not in row["sql"]
    ]
    assert len(pool_queries) == 1
    for profile in profiles:
        profile.refresh_from_db()
        assert profile.next_recruitment_at is not None
        assert profile.next_recruitment_at > scan_now


@pytest.mark.django_db
def test_virtual_recruitment_syncs_oath_bond_for_newly_recruited_purple_guest(
    django_user_model,
    load_guest_data,
    monkeypatch,
):
    from gameplay.constants import BuildingKeys
    from gameplay.models import Building, BuildingType, OathBond

    profile = _create_v2_profile(django_user_model, username="virtual_recruit_oath_sync", juxian_level=3)
    manor = profile.manor
    oath_type, _ = BuildingType.objects.get_or_create(key=BuildingKeys.OATH_GROVE, defaults={"name": "结义林"})
    Building.objects.update_or_create(manor=manor, building_type=oath_type, defaults={"level": 1})

    green_tpl = GuestTemplate.objects.create(
        key="vr_oath_green",
        name="旧绿将",
        archetype="military",
        rarity="green",
    )
    old_green = create_guest_from_template(manor=manor, template=green_tpl, rarity="green")
    OathBond.objects.create(manor=manor, guest=old_green)

    purple_tpl = GuestTemplate.objects.create(
        key="vr_oath_purple",
        name="新紫将",
        archetype="military",
        rarity="purple",
    )

    def _draw_purple(**kwargs):
        guest = create_guest_from_template(manor=kwargs["manor"], template=purple_tpl, rarity="purple", save=False)
        return [virtual_recruitment._DrawnGuest(guest=guest, rarity="purple", template_id=purple_tpl.id)]

    monkeypatch.setattr(virtual_recruitment, "_draw_virtual_candidates", _draw_purple)

    now = timezone.now()
    schedule = iter_virtual_recruitment_schedule(profile.id, now=now)[0]
    _seed_healthy_recruitment_runtime(schedule.due_at + timedelta(seconds=1))
    result = start_virtual_recruitment(schedule, now=schedule.due_at + timedelta(seconds=1))
    assert result.recruitment_id is not None

    bonded_ids = list(OathBond.objects.filter(manor=manor).values_list("guest_id", flat=True))
    purple_ids = set(Guest.objects.filter(manor=manor, template=purple_tpl).values_list("id", flat=True))
    # 结义林满额（1级=1人）时，自动把旧绿将替换为新招到的紫将保护。
    assert len(bonded_ids) == 1
    assert bonded_ids[0] in purple_ids
    assert old_green.id not in bonded_ids


@pytest.mark.django_db
def test_virtual_recruitment_excludes_non_unique_orange_and_settles_legacy_v2_snapshot(
    game_data,
    django_user_model,
):
    profile = _create_v2_profile(django_user_model, username="virtual_legacy_orange_guard", juxian_level=4)
    manor = profile.manor
    pool = RecruitmentPool.objects.get(key="cunmu")

    black_tpl = GuestTemplate.objects.create(
        key="vr_legacy_black",
        name="旧快照兜底黑",
        archetype="military",
        rarity="black",
        recruitable=True,
        is_world_unique=False,
    )
    non_unique_orange = GuestTemplate.objects.create(
        key="vr_non_unique_orange",
        name="老服非唯一橙",
        archetype="military",
        rarity="orange",
        recruitable=True,
        is_world_unique=False,
    )
    unique_orange = GuestTemplate.objects.create(
        key="vr_now_unique_orange",
        name="已转唯一橙",
        archetype="military",
        rarity="orange",
        recruitable=True,
        is_world_unique=True,
    )

    # 1. 新快照绝不包含任何橙将（即使是非唯一橙）。
    fresh_snapshot = virtual_recruitment._build_pool_snapshot(pool=pool, manor=manor, captured_at=timezone.now())
    assert "orange" not in fresh_snapshot["template_ids_by_rarity"]

    # 2. 历史 v2 在途 PENDING 快照里冻结了已转全服唯一的橙将 ID，仍能平滑降级结算而不报 FAILED。
    now = timezone.now()
    legacy_snapshot = {
        "snapshot_version": virtual_recruitment.VIRTUAL_RECRUITMENT_SNAPSHOT_VERSION,
        "captured_at": now.isoformat(),
        "pool": {
            "id": int(pool.id),
            "key": str(pool.key),
            "name": str(pool.name),
            "tier": str(pool.tier),
            "cost": {"silver": 100},
            "duration_seconds": 60,
            "draw_count": 2,
        },
        "rarity": {
            "policy_version": 2,
            "source": "real_player_default",
            "total_weight": 1_000_000,
            "distribution": [
                {"rarity": "orange", "weight": 1_000_000},
            ],
        },
        "entries": [
            {"id": 1, "template_id": int(unique_orange.id), "rarity": "orange", "archetype": "military", "weight": 10},
            {"id": 2, "template_id": None, "rarity": "black", "archetype": None, "weight": 10},
        ],
        "template_ids_by_rarity": {
            "orange": [int(non_unique_orange.id), int(unique_orange.id)],
            "black": [int(black_tpl.id)],
            "hermit": [],
        },
    }
    row = GuestRecruitment.objects.create(
        manor=manor,
        bot_profile=profile,
        pool=pool,
        source=GuestRecruitment.Source.VIRTUAL,
        seed=42,
        status=GuestRecruitment.Status.PENDING,
        complete_at=now - timedelta(seconds=5),
        operation_id="legacy-v2-orange-snapshot-1",
        quota_date=timezone.localdate(now),
        quota_ordinal=1,
        pool_snapshot=legacy_snapshot,
    )
    _seed_healthy_recruitment_runtime(now)
    ok = finalize_virtual_guest_recruitment(row.id, now=now)
    assert ok is True
    row.refresh_from_db()
    assert row.status == GuestRecruitment.Status.COMPLETED
    assert not Guest.objects.filter(manor=manor, template__rarity="orange").exists()
    assert Guest.objects.filter(manor=manor, template=black_tpl).exists()
