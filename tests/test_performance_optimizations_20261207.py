from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.db.models import BooleanField, Value
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from gameplay.models import (
    ArenaLadderLineupSlot,
    BotMaintenanceAttempt,
    BotMaintenanceCompletionEvent,
    BotMaintenanceCycle,
    BotProfile,
    Building,
    BuildingType,
    Manor,
    MissionRun,
    PlayerTechnology,
    ResourceType,
)
from gameplay.selectors.arena.ladder import build_ladder_page_context
from gameplay.services.manor.core import ensure_manor
from gameplay.services.resources import load_resource_production_bases
from gameplay.services.technology import (
    clear_technology_cache,
    get_player_resource_production_technologies,
    get_resource_production_tech_keys,
)
from gameplay.services.virtual_player_core import maintenance_completion
from gameplay.utils.resource_calculator import get_hourly_rates
from guests.models import Guest, GuestRarity, GuestRecruitment, GuestStatus, GuestTemplate
from guests.services.recruitment_templates import _get_recruitable_templates_by_rarity, clear_template_cache
from guests.services.training import ensure_auto_training, ensure_auto_training_batch, finalize_guest_training
from guests.tasks import scan_guest_training

FIXED_NOW = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)


def _create_bot_manor(
    django_user_model,
    *,
    username: str,
    state: str = BotProfile.State.ACTIVE,
    is_ladder_dedicated: bool = False,
) -> tuple[Manor, BotProfile]:
    user = django_user_model.objects.create_user(username=username, password="password123")
    manor = ensure_manor(user)
    profile = BotProfile.objects.create(
        manor=manor,
        state=state,
        engine_version=2,
        rng_version=1,
        plan_schema_version=1,
        policy_version=2,
        policy_checksum="perf-opt-test-checksum",
        is_ladder_dedicated=is_ladder_dedicated,
        prestige_band="newbie",
        current_prestige_band="newbie",
        target_prestige_band="newbie",
        growth_seed=1,
        next_growth_at=FIXED_NOW + timedelta(hours=1),
        abandon_at=FIXED_NOW + timedelta(days=30),
        retire_at=FIXED_NOW + timedelta(days=60),
        last_strength_increase_at=FIXED_NOW,
        v2_enrolled_at=FIXED_NOW,
    )
    return manor, profile


def test_retention_and_template_indexes_registered_on_models() -> None:
    assert "bot_maint_completion_ret_idx" in {idx.name for idx in BotMaintenanceCompletionEvent._meta.indexes}
    assert "bot_maint_cycle_ret_idx" in {idx.name for idx in BotMaintenanceCycle._meta.indexes}
    assert "bot_maint_attempt_ret_idx" in {idx.name for idx in BotMaintenanceAttempt._meta.indexes}
    assert "mission_run_ret_idx" in {idx.name for idx in MissionRun._meta.indexes}
    assert "guest_recruit_ret_idx" in {idx.name for idx in GuestRecruitment._meta.indexes}
    assert "guest_tpl_unique_rec_rar_idx" in {idx.name for idx in GuestTemplate._meta.indexes}


@pytest.mark.django_db
def test_retired_and_stale_bots_excluded_from_auto_training_and_orphan_scan(
    django_user_model,
    monkeypatch,
) -> None:
    monkeypatch.setattr("guests.services.training._try_enqueue_complete_guest_training", lambda *a, **k: None)
    monkeypatch.setattr("guests.tasks.timezone.now", lambda: FIXED_NOW)
    monkeypatch.setattr(
        "gameplay.services.virtual_player_core.training_gate.virtual_auto_training_write_guard",
        lambda *, now: Value(True, output_field=BooleanField()),
    )

    tpl = GuestTemplate.objects.create(
        key="perf_opt_retired_train_tpl",
        name="休眠测试门客",
        archetype="military",
        rarity=GuestRarity.GREEN,
        recruitable=True,
    )
    real_user = django_user_model.objects.create_user(username="perf_opt_real_train", password="password123")
    real_manor = ensure_manor(real_user)
    retired_manor, _ = _create_bot_manor(
        django_user_model,
        username="perf_opt_retired_bot",
        state=BotProfile.State.RETIRED,
    )
    stale_manor, _ = _create_bot_manor(
        django_user_model,
        username="perf_opt_stale_bot",
        state=BotProfile.State.STALE,
    )
    active_manor, _ = _create_bot_manor(
        django_user_model,
        username="perf_opt_active_bot",
        state=BotProfile.State.ACTIVE,
    )

    real_guest = Guest.objects.create(manor=real_manor, template=tpl, level=1, status=GuestStatus.IDLE)
    retired_guest = Guest.objects.create(manor=retired_manor, template=tpl, level=1, status=GuestStatus.IDLE)
    stale_guest = Guest.objects.create(manor=stale_manor, template=tpl, level=1, status=GuestStatus.IDLE)
    active_guest = Guest.objects.create(manor=active_manor, template=tpl, level=1, status=GuestStatus.IDLE)

    assert ensure_auto_training(retired_guest, now=FIXED_NOW) is False
    assert ensure_auto_training(stale_guest, now=FIXED_NOW) is False
    assert ensure_auto_training_batch([retired_guest, stale_guest, real_guest, active_guest], now=FIXED_NOW) == 2

    retired_guest.refresh_from_db()
    stale_guest.refresh_from_db()
    real_guest.refresh_from_db()
    active_guest.refresh_from_db()
    assert retired_guest.training_complete_at is None
    assert stale_guest.training_complete_at is None
    assert real_guest.training_complete_at is not None
    assert active_guest.training_complete_at is not None

    # 已有在途修炼的休眠虚拟玩家，到期仍正常结算并补加属性点，但不开启下一轮自动修炼
    retired_guest.training_target_level = 2
    retired_guest.training_complete_at = FIXED_NOW - timedelta(seconds=5)
    retired_guest.save(update_fields=["training_target_level", "training_complete_at"])
    assert finalize_guest_training(retired_guest, now=FIXED_NOW) is True
    retired_guest.refresh_from_db()
    assert retired_guest.level == 2
    assert retired_guest.attribute_points == 0
    assert retired_guest.training_complete_at is None

    # 孤儿扫描同样不调度休眠/失效虚拟玩家，不占用真实玩家配额
    real_guest2 = Guest.objects.create(manor=real_manor, template=tpl, level=1, status=GuestStatus.IDLE)
    started = scan_guest_training(limit=1)
    assert started == 1
    retired_guest.refresh_from_db()
    stale_guest.refresh_from_db()
    real_guest2.refresh_from_db()
    assert retired_guest.training_complete_at is None
    assert stale_guest.training_complete_at is None
    assert real_guest2.training_complete_at is not None


@pytest.mark.django_db
def test_record_guest_training_completion_skips_unrelated_auto_training_and_keeps_cycle_or_wake_events(
    django_user_model,
    monkeypatch,
) -> None:
    dispatched: list[int] = []
    monkeypatch.setattr(
        maintenance_completion, "_queue_reconcile_task", lambda event_id: dispatched.append(event_id) or True
    )

    manor, profile = _create_bot_manor(
        django_user_model,
        username="perf_opt_completion_v2",
        state=BotProfile.State.ACTIVE,
    )
    dedicated_manor, _ = _create_bot_manor(
        django_user_model,
        username="perf_opt_completion_dedicated",
        state=BotProfile.State.ACTIVE,
        is_ladder_dedicated=True,
    )
    tpl = GuestTemplate.objects.create(
        key="perf_opt_comp_tpl",
        name="对账测试门客",
        archetype="civil",
        rarity=GuestRarity.BLUE,
        recruitable=True,
    )
    guest = Guest.objects.create(manor=manor, template=tpl, level=5, status=GuestStatus.IDLE)
    completion_at = FIXED_NOW + timedelta(minutes=30)

    # 1. 无周期的常规自动修炼不写事件也不派发对账
    assert (
        maintenance_completion.record_virtual_player_maintenance_completion(
            manor_id=manor.id,
            domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.GUEST_TRAINING,
            domain_object_id=guest.id,
            origin_completed_at=completion_at,
            available_at=completion_at,
        )
        is None
    )
    assert BotMaintenanceCompletionEvent.objects.filter(profile=profile).count() == 0

    # 2. 排位宿敌即使触发建筑事件也不写对账事件
    assert (
        maintenance_completion.record_virtual_player_maintenance_completion(
            manor_id=dedicated_manor.id,
            domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.BUILDING_UPGRADE,
            domain_object_id=1,
            origin_completed_at=completion_at,
            available_at=completion_at,
        )
        is None
    )

    # 3. 非修炼领域事件（如建筑升级）无周期时仍保留原样记录
    building_event_id = maintenance_completion.record_virtual_player_maintenance_completion(
        manor_id=manor.id,
        domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.BUILDING_UPGRADE,
        domain_object_id=99,
        origin_completed_at=completion_at,
        available_at=completion_at,
    )
    assert building_event_id is not None

    # 4. 存在匹配 pending_domain_actions 的训练完成正常记录
    cycle = BotMaintenanceCycle.objects.create(
        cycle_id="perf-opt-pending-cycle",
        interval_seed="perf-opt-pending-cycle",
        profile=profile,
        cycle_ordinal=1,
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
        max_actions=16,
        action_ordinal=1,
        current_action_state=BotMaintenanceCycle.ActionState.SUBMITTED,
        last_action_completion_source="guest.training_complete_at",
        started_at=FIXED_NOW,
        payload={
            "pending_domain_actions": [
                {
                    "action_kind": "training",
                    "action_ordinal": 1,
                    "domain_event_kind": "guest_training",
                    "domain_object_id": int(guest.id),
                    "expected_completion_at": completion_at.isoformat().replace("+00:00", "Z"),
                }
            ]
        },
    )
    matched_id = maintenance_completion.record_virtual_player_maintenance_completion(
        manor_id=manor.id,
        domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.GUEST_TRAINING,
        domain_object_id=guest.id,
        origin_completed_at=completion_at,
        available_at=completion_at,
    )
    assert matched_id is not None

    # 5. 周期无待对账训练但有含 guest_training 的未过期冷却池时，仍记录以唤醒冷却池
    cycle.current_action_state = BotMaintenanceCycle.ActionState.NO_ACTION
    cycle.last_action_completion_source = ""
    cycle.payload = {
        "candidate_pool_cooldowns": [
            {
                "action_kind": "skill_learning",
                "reason": "no_candidate",
                "reason_source": "empty_candidate_pool",
                "observed_at": FIXED_NOW.isoformat().replace("+00:00", "Z"),
                "retry_at": (FIXED_NOW + timedelta(hours=6)).isoformat().replace("+00:00", "Z"),
                "wake_domains": ["guest_training", "guest_recruitment"],
            }
        ]
    }
    cycle.save(update_fields=["current_action_state", "last_action_completion_source", "payload"])

    wake_time = FIXED_NOW + timedelta(minutes=45)
    wake_id = maintenance_completion.record_virtual_player_maintenance_completion(
        manor_id=manor.id,
        domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.GUEST_TRAINING,
        domain_object_id=guest.id,
        origin_completed_at=wake_time,
        available_at=wake_time,
    )
    assert wake_id is not None

    # 6. 冷却池已过期的常规修炼不再写入空转事件
    expired_time = FIXED_NOW + timedelta(hours=7)
    assert (
        maintenance_completion.record_virtual_player_maintenance_completion(
            manor_id=manor.id,
            domain_event_kind=BotMaintenanceCompletionEvent.DomainKind.GUEST_TRAINING,
            domain_object_id=guest.id,
            origin_completed_at=expired_time,
            available_at=expired_time,
        )
        is None
    )


@pytest.mark.django_db
def test_resource_production_only_queries_resource_technologies(django_user_model) -> None:
    clear_technology_cache()
    resource_keys = get_resource_production_tech_keys()
    assert "farming" in resource_keys
    assert len(resource_keys) < 10

    user = django_user_model.objects.create_user(username="perf_opt_res_tech", password="password123")
    manor = ensure_manor(user)
    farm_type, _ = BuildingType.objects.get_or_create(
        key="farm",
        defaults={
            "name": "农田",
            "resource_type": ResourceType.GRAIN,
            "base_rate_per_hour": 100.0,
            "rate_growth": 0.1,
            "base_cost": {"silver": 100},
        },
    )
    Building.objects.update_or_create(manor=manor, building_type=farm_type, defaults={"level": 5})
    PlayerTechnology.objects.update_or_create(manor=manor, tech_key="farming", defaults={"level": 4})
    PlayerTechnology.objects.update_or_create(manor=manor, tech_key="gong_attack", defaults={"level": 10})
    PlayerTechnology.objects.update_or_create(manor=manor, tech_key="march_speed", defaults={"level": 8})

    filtered = get_player_resource_production_technologies(manor)
    assert filtered == {"farming": 4}

    bases = load_resource_production_bases([manor])
    batch_rates = dict(bases[manor.id].hourly_rates)
    single_rates = get_hourly_rates(manor)
    assert batch_rates[ResourceType.GRAIN] == pytest.approx(single_rates[ResourceType.GRAIN])


def test_resource_sync_transaction_batch_size_default_is_20() -> None:
    from django.conf import settings

    assert settings.RESOURCE_SYNC_TRANSACTION_BATCH_SIZE == 20


@pytest.mark.django_db
def test_recruitable_template_cache_defers_flavor_and_respects_live_recruitable_flag() -> None:
    tpl = GuestTemplate.objects.create(
        key="perf_opt_defer_flavor_tpl",
        name="缓存测试门客",
        archetype="military",
        rarity=GuestRarity.BLUE,
        flavor="一段很长的背景简介",
        recruitable=True,
        is_world_unique=False,
    )
    clear_template_cache()
    first = _get_recruitable_templates_by_rarity()
    matched = next(item for item in first[GuestRarity.BLUE] if item.id == tpl.id)
    assert "flavor" in matched.get_deferred_fields()

    # 缓存命中路径同样 defer flavor 且实时过滤已禁用的模板
    second = _get_recruitable_templates_by_rarity()
    matched_cached = next(item for item in second[GuestRarity.BLUE] if item.id == tpl.id)
    assert "flavor" in matched_cached.get_deferred_fields()

    GuestTemplate.objects.filter(pk=tpl.pk).update(recruitable=False)
    third = _get_recruitable_templates_by_rarity()
    assert tpl.id not in {item.id for item in third.get(GuestRarity.BLUE, [])}


@pytest.mark.django_db
def test_ladder_page_context_reuses_owned_guests_and_lineup_slots(
    django_user_model,
) -> None:
    user = django_user_model.objects.create_user(username="perf_opt_ladder_user", password="password123")
    manor = ensure_manor(user)
    manor.prestige = 5000
    manor.save(update_fields=["prestige"])
    tpl = GuestTemplate.objects.create(
        key="perf_opt_ladder_tpl",
        name="排位测试门客",
        archetype="military",
        rarity=GuestRarity.PURPLE,
        recruitable=True,
    )
    guest = Guest.objects.create(manor=manor, template=tpl, level=20, status=GuestStatus.IDLE)
    snap = {
        "display_name": guest.display_name,
        "rarity": guest.rarity,
        "archetype": tpl.archetype,
        "template_key": tpl.key,
        "level": guest.level,
    }
    ArenaLadderLineupSlot.objects.create(
        manor=manor,
        side=ArenaLadderLineupSlot.Side.ATTACK,
        team_no=1,
        slot_order=1,
        guest=guest,
        original_guest_id=guest.id,
        power=1234,
        snapshot=snap,
    )
    ArenaLadderLineupSlot.objects.create(
        manor=manor,
        side=ArenaLadderLineupSlot.Side.DEFENSE,
        team_no=1,
        slot_order=1,
        guest=guest,
        original_guest_id=guest.id,
        power=1234,
        snapshot=snap,
    )

    with override_settings(DEBUG=False), CaptureQueriesContext(connection) as queries:
        context = build_ladder_page_context(manor, now=FIXED_NOW)

    guest_table_queries = [q["sql"] for q in queries if 'FROM "guests_guest"' in q["sql"]]
    slot_table_queries = [q["sql"] for q in queries if 'FROM "gameplay_arenaladderlineupslot"' in q["sql"]]
    assert len(guest_table_queries) == 1
    assert len(slot_table_queries) == 1
    assert context["attack_lineup"]["valid_count"] == 1
    assert context["defense_lineup"]["valid_count"] == 1
    assert context["attack_lineup"]["team1"][0]["guest_id"] == guest.id
    assert context["defense_lineup"]["team1"][0]["guest_id"] == guest.id
    assert len(context["owned_guests"]) == 1
    assert context["owned_guests"][0]["id"] == guest.id
