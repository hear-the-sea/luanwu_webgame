from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.utils import timezone

from battle.models import TroopTemplate
from gameplay.models import (
    ArenaTournament,
    ArenaVirtualDemand,
    ArenaVirtualReserveMember,
    BotExternalStrengthReconciliation,
    BotMaintenanceRecovery,
    BotProfile,
    BotRuntimeRoutingState,
    BotSafetyMetricEvent,
    Building,
    BuildingType,
    InventoryItem,
    ItemTemplate,
    Message,
    PlayerTechnology,
)
from gameplay.services.arena.ladder_core import get_or_create_active_ladder_season, get_or_create_participant_locked
from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
from gameplay.services.arena.ladder_virtual import (
    _RARITY_RANK,
    _skill_meets_guest_requirements,
    simulate_virtual_ladder_circulation,
    sync_arena_ladder_virtual_pool,
)
from gameplay.services.manor.core import finalize_building_upgrade, get_manor
from gameplay.services.technology import finalize_technology_upgrade
from gameplay.services.virtual_player_core.bootstrap_assets import _gear_targets, _troop_targets
from gameplay.services.virtual_player_core.bootstrap_catalog import (
    GearCatalogEntry,
    TroopCatalogEntry,
    clear_bootstrap_catalog_cache,
    load_bootstrap_catalog,
)
from gameplay.services.virtual_player_core.config import load_virtual_player_config, load_virtual_player_v2_config
from gameplay.services.virtual_player_core.external_reconciliation import (
    EXTERNAL_RECONCILIATION_RESULT_SCHEMA_VERSION,
    EXTERNAL_RECONCILIATION_STRENGTH_SCHEMA_VERSION,
    _validate_profile_result_summary,
)
from gameplay.services.virtual_player_core.maintenance_candidate_helpers import _training_candidates
from gameplay.services.virtual_player_core.profile_store import (
    any_non_policy2_profiles_exist,
    list_v1_enrollment_candidates,
    runtime_eligible_v1_profile_count,
)
from gameplay.services.virtual_player_core.random_context import RandomContext
from gameplay.services.virtual_player_core.recovery import (
    clear_recovery_failure,
    probe_stale_quarantined_recoveries,
    record_scope_circuit_success,
)
from gameplay.services.virtual_player_core.reference_snapshots import load_manor_strength_summary
from gameplay.services.virtual_player_core.runtime_preflight import _database_checks
from gameplay.services.virtual_player_core.selectors import list_active_ordinary_bot_manors_for_ladder
from gameplay.services.virtual_player_core.strategy import (
    development_plan_catalog_v1,
    generate_development_plan,
    parse_development_plan,
)
from gameplay.services.virtual_player_core.virtual_candidate_pools import (
    build_virtual_equipment_candidates,
    build_virtual_skill_learning_candidates,
)
from guests.models import (
    GearItem,
    GearSlot,
    GearTemplate,
    Guest,
    GuestArchetype,
    GuestRarity,
    GuestStatus,
    GuestTemplate,
    Skill,
    SkillKind,
)
from guests.rarity import GUEST_RARITY_ORDER
from guests.services.equipment import equip_guest, return_guest_gear_to_inventory_locked
from guests.services.training import auto_allocate_bot_manor_guest_points_locked

FIXED_NOW = datetime(2026, 12, 6, 4, 0, tzinfo=UTC)


def _make_bot_profile(
    django_user_model,
    *,
    username: str,
    prestige: int = 2000,
    band: str = "middle",
    engine_version: int = 2,
    policy_version: int = 2,
    state: str = BotProfile.State.ACTIVE,
    is_ladder_dedicated: bool = False,
) -> BotProfile:
    user = django_user_model.objects.create_user(username=username, password="password123")
    manor = get_manor(user)
    manor.prestige = prestige
    manor.save(update_fields=["prestige"])
    now = timezone.now()
    return BotProfile.objects.create(
        manor=manor,
        archetype=BotProfile.Archetype.BALANCED,
        state=state,
        engine_version=engine_version,
        rng_version=1 if engine_version == 2 else 0,
        plan_schema_version=1 if engine_version == 2 else 0,
        policy_version=policy_version if engine_version == 2 else 0,
        policy_checksum=("a" * 64) if engine_version == 2 else "",
        last_strength_increase_at=now if engine_version == 2 else None,
        v2_enrolled_at=now if engine_version == 2 else None,
        prestige_band=band,
        target_prestige_band=band,
        current_prestige_band=band,
        is_ladder_dedicated=is_ladder_dedicated,
        growth_seed=abs(hash(username)) % 100000 + 1,
        growth_stage=6,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )


def _make_guest_template(
    *,
    key: str,
    archetype: str = GuestArchetype.MILITARY,
    rarity: str = GuestRarity.PURPLE,
) -> GuestTemplate:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": key,
            "archetype": archetype,
            "rarity": rarity,
            "base_attack": 80,
            "base_intellect": 60,
            "base_defense": 60,
            "base_agility": 50,
            "base_luck": 20,
            "base_hp": 2000,
        },
    )
    return tpl


def _default_dev_plan(profile: BotProfile):
    if profile.development_profile:
        return parse_development_plan(profile.development_profile, catalog=development_plan_catalog_v1())
    return generate_development_plan(
        archetype=str(profile.archetype),
        context=RandomContext(1, int(profile.growth_seed), 2, 1, 2, 0),
        catalog=development_plan_catalog_v1(),
    )


def test_ladder_rarity_rank_matches_canonical_guest_rarity_order():
    expected = {rarity: idx for idx, rarity in enumerate(GUEST_RARITY_ORDER)}
    assert _RARITY_RANK == expected
    assert _RARITY_RANK[GuestRarity.ORANGE] > _RARITY_RANK[GuestRarity.PURPLE]
    assert _RARITY_RANK[GuestRarity.PURPLE] > _RARITY_RANK[GuestRarity.BLUE]
    assert _RARITY_RANK[GuestRarity.BLUE] > _RARITY_RANK[GuestRarity.RED]


def test_bootstrap_troop_targets_respects_technology_prerequisites():
    basic_troop = TroopCatalogEntry(
        key="dao_ke",
        troop_class="infantry",
        base_attack=10,
        base_defense=10,
        base_hp=100,
        speed_bonus=0,
        required_tech_key="tech_infantry",
        required_tech_level=0,
    )
    high_troop = TroopCatalogEntry(
        key="dao_sheng",
        troop_class="infantry",
        base_attack=50,
        base_defense=50,
        base_hp=500,
        speed_bonus=5,
        required_tech_key="tech_infantry",
        required_tech_level=10,
    )
    catalog = SimpleNamespace(troops=(basic_troop, high_troop))
    plan = SimpleNamespace(troop_mix=(("infantry", 1.0),))
    ctx = RandomContext(1, 77, 2, 1, 2, 0)

    low_tech_result = _troop_targets(
        context=ctx,
        plan=plan,
        catalog=catalog,
        troop_total=100,
        technology_levels={"tech_infantry": 3},
    )
    assert list(low_tech_result.keys()) == ["dao_ke"]

    high_tech_result = _troop_targets(
        context=ctx,
        plan=plan,
        catalog=catalog,
        troop_total=100,
        technology_levels={"tech_infantry": 10},
    )
    assert "dao_sheng" in high_tech_result


@pytest.mark.django_db
def test_bootstrap_catalog_parses_real_troop_yaml_tech_prerequisites():
    TroopTemplate.objects.get_or_create(
        key="dao_sheng",
        defaults={"name": "刀圣", "base_attack": 40, "base_defense": 35, "base_hp": 300, "speed_bonus": 5},
    )
    clear_bootstrap_catalog_cache()
    catalog = load_bootstrap_catalog(load_virtual_player_config())
    dao_sheng = next((t for t in catalog.troops if t.key == "dao_sheng"), None)
    assert dao_sheng is not None
    assert dao_sheng.required_tech_key != ""
    assert dao_sheng.required_tech_level > 0


def test_bootstrap_gear_targets_allows_high_rarity_set_gears_with_real_config():
    vp_config = load_virtual_player_config()
    assert vp_config is not None
    high_weapon = GearCatalogEntry(
        key="purple_set_sword",
        slot="weapon",
        rarity="purple",
        set_key="dragon_set",
        attack_bonus=120,
        defense_bonus=10,
        extra_stats_digest="nonempty_extra",
        set_bonus_digest="nonempty_set",
        required_level=40,
    )
    high_armor = GearCatalogEntry(
        key="purple_set_armor",
        slot="armor",
        rarity="purple",
        set_key="dragon_set",
        attack_bonus=10,
        defense_bonus=110,
        extra_stats_digest="nonempty_extra",
        set_bonus_digest="nonempty_set",
        required_level=40,
    )
    low_weapon = GearCatalogEntry(
        key="black_plain_sword",
        slot="weapon",
        rarity="black",
        set_key="",
        attack_bonus=15,
        defense_bonus=0,
        extra_stats_digest="empty",
        set_bonus_digest="empty",
        required_level=1,
    )
    # data/virtual_players.yaml 中 gear_max_rarity_by_stage 从 stage 11 解锁 purple
    selected = _gear_targets(
        context=RandomContext(1, 42, 2, 1, 2, 0),
        plan=SimpleNamespace(preferred_gear_stats=("force", "defense")),
        catalog=SimpleNamespace(gear=(low_weapon, high_weapon, high_armor)),
        guest_ordinal=1,
        guest_level=50,
        growth_stage=11,
        config=vp_config,
    )
    assert "purple_set_sword" in selected
    assert "purple_set_armor" in selected


@pytest.mark.django_db
def test_auto_training_guest_can_equip_learn_skills_filter_cross_class_and_accelerate_long_training(django_user_model):
    profile = _make_bot_profile(django_user_model, username="vp_auto_train_cand", prestige=3000)
    manor = profile.manor
    tpl = _make_guest_template(key="vp_auto_train_mil", archetype=GuestArchetype.MILITARY)
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=40,
        force=260,
        intellect=60,
        defense_stat=120,
        agility=130,
        status=GuestStatus.IDLE,
        training_target_level=41,
        training_complete_at=FIXED_NOW + timedelta(hours=5),
    )
    guest.current_hp = guest.max_hp
    guest.save(update_fields=["current_hp"])

    gear_tpl, _ = GearTemplate.objects.get_or_create(
        key="vp_test_blade_lv20",
        defaults={
            "name": "精铁长刀",
            "slot": GearSlot.WEAPON,
            "rarity": GuestRarity.BLUE,
            "required_level": 20,
            "attack_bonus": 90,
            "defense_bonus": 10,
        },
    )
    good_skill, _ = Skill.objects.get_or_create(
        key="vp_test_mil_slash",
        defaults={
            "name": "裂空斩",
            "rarity": GuestRarity.BLUE,
            "kind": SkillKind.ACTIVE,
            "required_level": 10,
            "required_force": 80,
            "base_power": 180,
            "damage_formula": {"ally": {"force": 1.2}},
        },
    )
    cross_class_skill, _ = Skill.objects.get_or_create(
        key="vp_test_pure_intellect_nuke",
        defaults={
            "name": "文心策论",
            "rarity": GuestRarity.BLUE,
            "kind": SkillKind.ACTIVE,
            "required_level": 10,
            "required_intellect": 20,
            "base_power": 0,
            "damage_formula": {"ally": {"intellect": 1.5}},
        },
    )
    good_book, _ = ItemTemplate.objects.get_or_create(
        key="book_vp_test_mil_slash",
        defaults={
            "name": "裂空斩秘籍",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "rarity": "blue",
            "tradeable": True,
            "is_usable": True,
            "effect_payload": {"skill_key": good_skill.key},
        },
    )
    cross_book, _ = ItemTemplate.objects.get_or_create(
        key="book_vp_test_pure_intellect_nuke",
        defaults={
            "name": "文心策论秘籍",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "rarity": "blue",
            "tradeable": True,
            "is_usable": True,
            "effect_payload": {"skill_key": cross_class_skill.key},
        },
    )

    skill_keys_map = {int(guest.id): ()}
    strength = load_manor_strength_summary(
        manor_id=manor.id,
        guests=(guest,),
        guest_skill_keys_by_guest=skill_keys_map,
    )
    dev_plan = _default_dev_plan(profile)

    equip_intents, _equip_specs = build_virtual_equipment_candidates(
        manor_id=manor.id,
        prestige_band="middle",
        strength_before=strength,
        development_plan=dev_plan,
        guests=(guest,),
        gear_templates=(gear_tpl,),
        growth_stage=10,
        rarity_stage_caps={1: "green", 7: "blue", 11: "purple"},
        guest_skill_keys_by_guest=skill_keys_map,
    )
    assert equip_intents, "自动练功中的虚拟门客仍应可以生成穿装候选"

    _skill_intents, skill_specs = build_virtual_skill_learning_candidates(
        prestige_band="middle",
        strength_before=strength,
        development_plan=dev_plan,
        guests=(guest,),
        skill_books=(good_book, cross_book),
        skills=(good_skill, cross_class_skill),
        guest_skills=(),
        allow_skill_replacement=True,
    )
    learned_candidate_keys = {spec.skill_key for spec in skill_specs.values()}
    assert good_skill.key in learned_candidate_keys, "自动练功中的虚拟门客仍应可以生成合规技能候选"
    assert cross_class_skill.key not in learned_candidate_keys, "武将应通过 damage_formula['ally'] 拦截纯智力输出技能"

    # 长耗时在训门客（剩余 5 小时 >= 3600s）可进入常规 V2 缩时加速候选
    train_intents, _train_meta = _training_candidates(
        manor=manor,
        prestige_band="middle",
        strength_before=strength,
        context=RandomContext(1, 55, 2, 1, 2, 0),
        development_plan=dev_plan,
        minimum_guest_count=None,
        minimum_guest_level=None,
        max_guest_level_step=1,
        guests=(guest,),
        defer_completion=True,
        free_subsidy=False,
        guest_skill_keys_by_guest=skill_keys_map,
        now=FIXED_NOW,
    )
    assert train_intents, "长耗时自动练功门客（>=1小时）应能生成常规 V2 练功加速候选"


@pytest.mark.django_db
def test_virtual_capture_gear_return_destroys_without_creating_inventory(django_user_model):
    profile = _make_bot_profile(django_user_model, username="vp_capture_gear_iso", prestige=2000)
    bot_manor = profile.manor
    tpl = _make_guest_template(key="vp_cap_iso_tpl")
    guest = Guest.objects.create(manor=bot_manor, template=tpl, level=30, force=150, status=GuestStatus.IDLE)

    ItemTemplate.objects.get_or_create(
        key="vp_cap_iso_sword",
        defaults={"name": "虚拟青锋剑", "effect_type": ItemTemplate.EffectType.TOOL, "rarity": "blue"},
    )
    gear_tpl, _ = GearTemplate.objects.get_or_create(
        key="vp_cap_iso_sword",
        defaults={
            "name": "虚拟青锋剑",
            "slot": GearSlot.WEAPON,
            "rarity": GuestRarity.BLUE,
            "attack_bonus": 100,
            "defense_bonus": 15,
            "extra_stats": {"force": 25},
        },
    )
    gear = GearItem.objects.create(manor=bot_manor, template=gear_tpl, inventory_backed=False)
    equip_guest(gear, guest)
    guest.refresh_from_db()
    assert guest.force == 175
    assert guest.attack_bonus == 100

    with transaction.atomic():
        returned = return_guest_gear_to_inventory_locked(bot_manor, guest)
    assert returned == 0
    guest.refresh_from_db()
    assert guest.force == 150
    assert guest.attack_bonus == 0
    assert not GearItem.objects.filter(pk=gear.pk).exists()
    assert not InventoryItem.objects.filter(manor=bot_manor, template__key="vp_cap_iso_sword").exists()


@pytest.mark.django_db
def test_dedicated_ladder_bot_isolated_from_v2_gates_preflight_and_reserve_excluded_from_ladder(django_user_model):
    _make_bot_profile(
        django_user_model,
        username="ladder_ded_v1_bot",
        engine_version=1,
        policy_version=1,
        is_ladder_dedicated=True,
    )
    assert any_non_policy2_profiles_exist() is False
    assert runtime_eligible_v1_profile_count() == 0
    assert list_v1_enrollment_candidates(limit=100) == ()

    preflight_checks = {c.code: c for c in _database_checks()}
    assert preflight_checks["db_single_policy_profiles"].passed is True

    ord_free = _make_bot_profile(django_user_model, username="ord_ladder_free", prestige=4000)
    ord_reserved = _make_bot_profile(django_user_model, username="ord_ladder_reserved", prestige=5000)
    tournament = ArenaTournament.objects.create()
    demand = ArenaVirtualDemand.objects.create(
        tournament=tournament,
        status=ArenaVirtualDemand.Status.ACTIVE,
        target_guest_count=3,
        target_team_power=3000,
        reserve_target_count=1,
        warm_target_count=1,
        max_reserve_target_count=2,
    )
    ArenaVirtualReserveMember.objects.create(
        demand=demand,
        profile=ord_reserved,
        state=ArenaVirtualReserveMember.State.TRAINING,
    )

    candidates = list_active_ordinary_bot_manors_for_ladder(exclude_manor_ids=set(), limit=20)
    candidate_ids = {m.id for m, _ in candidates}
    assert ord_free.manor_id in candidate_ids
    assert ord_reserved.manor_id not in candidate_ids


@pytest.mark.django_db
def test_ladder_skill_check_enforces_non_equipment_attribute_floor(django_user_model):
    user = django_user_model.objects.create_user(username="ladder_nonequip_check", password="password123")
    manor = get_manor(user)
    tpl = _make_guest_template(key="ladder_nonequip_tpl")
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=70,
        force=200,
        intellect=80,
        defense_stat=120,
        agility=100,
    )
    gear_tpl, _ = GearTemplate.objects.get_or_create(
        key="ladder_nonequip_gear",
        defaults={
            "name": "堆武刀",
            "slot": GearSlot.WEAPON,
            "rarity": GuestRarity.PURPLE,
            "attack_bonus": 50,
            "extra_stats": {"force": 90},
        },
    )
    GearItem.objects.create(manor=manor, guest=guest, template=gear_tpl)
    purple_skill, _ = Skill.objects.get_or_create(
        key="ladder_nonequip_purple_skill",
        defaults={
            "name": "天罡斩",
            "rarity": GuestRarity.PURPLE,
            "required_level": 50,
            "required_force": 200,
            "base_power": 300,
        },
    )
    assert _skill_meets_guest_requirements(purple_skill, guest) is False

    guest.force = 260
    guest.save(update_fields=["force"])
    assert _skill_meets_guest_requirements(purple_skill, guest) is True


@pytest.mark.django_db
def test_ladder_virtual_pool_respects_v2_paused_and_circulation_excludes_retired_ordinary(django_user_model):
    p1_prof = _make_bot_profile(django_user_model, username="ladder_circ_bot1", prestige=2000)
    p2_prof = _make_bot_profile(django_user_model, username="ladder_circ_bot2", prestige=2000)
    p3_retired = _make_bot_profile(
        django_user_model,
        username="ladder_circ_retired",
        prestige=2000,
        state=BotProfile.State.RETIRED,
    )

    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={"bootstrap_mode": "v2_active", "maintenance_mode": "v2_paused", "calibration_routes": []},
    )
    paused_summary = sync_arena_ladder_virtual_pool(now=FIXED_NOW, creation_batch_limit=2, sync_batch_limit=2)
    assert paused_summary == {
        "enrolled_ordinary": 0,
        "created_dedicated": 0,
        "grown_dedicated": 0,
        "synced_lineups": 0,
        "simulated_pairs": 0,
    }

    rules = load_arena_ladder_rules()
    season = get_or_create_active_ladder_season(now=FIXED_NOW)
    with transaction.atomic():
        part1 = get_or_create_participant_locked(season, p1_prof.manor, now=FIXED_NOW, is_virtual=True, rules=rules)
        part2 = get_or_create_participant_locked(season, p2_prof.manor, now=FIXED_NOW, is_virtual=True, rules=rules)
        part3 = get_or_create_participant_locked(season, p3_retired.manor, now=FIXED_NOW, is_virtual=True, rules=rules)
    part1.score = 600
    part2.score = 600
    part3.score = 600
    part1.save(update_fields=["score"])
    part2.save(update_fields=["score"])
    part3.save(update_fields=["score"])

    simulated = simulate_virtual_ladder_circulation(
        season,
        rules=rules,
        now=FIXED_NOW,
        pairs=4,
        rng=random.Random(123),
    )
    assert simulated == 2
    part1.refresh_from_db()
    part2.refresh_from_db()
    part3.refresh_from_db()
    # 默认配置 max_attacks_per_run=1 / max_defenses_per_run=1，2 名活跃虚拟玩家单轮各攻防 1 次（总计 2 场）
    assert part1.matches_played + part2.matches_played == 2
    assert part1.daily_defense_count + part2.daily_defense_count == 2
    assert part3.matches_played == 0, "已退役普通虚拟玩家不应再参与排位模拟流动"


@pytest.mark.django_db
def test_high_level_auto_allocate_persists_allocated_defense_and_preserves_full_hp(django_user_model):
    profile = _make_bot_profile(django_user_model, username="vp_def_alloc_bot", prestige=6000)
    tpl = _make_guest_template(key="vp_def_alloc_tpl")
    guest = Guest.objects.create(
        manor=profile.manor,
        template=tpl,
        level=70,
        force=300,
        intellect=80,
        defense_stat=100,
        agility=150,
        attribute_points=100,
    )
    guest.current_hp = guest.max_hp
    guest.save(update_fields=["current_hp"])

    with transaction.atomic():
        updated = auto_allocate_bot_manor_guest_points_locked(profile.manor)
    assert updated == 1
    guest.refresh_from_db()
    assert guest.attribute_points == 0
    assert guest.allocated_defense > 0
    assert guest.defense_stat == 100 + guest.allocated_defense
    assert guest.allocated_force + guest.allocated_defense + guest.allocated_agility == 100
    assert guest.current_hp == guest.max_hp, "补体魄抬升 max_hp 时应同步抬升 current_hp，保持满血不阻断练功"


@pytest.mark.django_db
def test_recovery_circuit_reset_and_population_phase_external_reconciliation_probe_valid(django_user_model):
    profile = _make_bot_profile(django_user_model, username="vp_probe_bot", prestige=2000)
    stale_time = FIXED_NOW - timedelta(hours=30)

    circuit = BotMaintenanceRecovery.objects.create(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key="circuit:profile",
        status=BotMaintenanceRecovery.Status.REQUEUED,
        failure_code="db_timeout",
        failure_digest="d1",
        failure_streak=5,
        first_failed_at=stale_time,
        last_failed_at=stale_time,
    )
    assert record_scope_circuit_success(scope=BotMaintenanceRecovery.Scope.PROFILE, now=FIXED_NOW) == 1
    circuit.refresh_from_db()
    assert circuit.failure_streak == 0
    assert circuit.last_success_at == FIXED_NOW

    clear_recovery_failure(
        scope=BotMaintenanceRecovery.Scope.PROFILE,
        entity_key=str(profile.id),
        now=FIXED_NOW + timedelta(minutes=1),
    )
    circuit.refresh_from_db()
    assert circuit.last_success_at == FIXED_NOW + timedelta(minutes=1)

    profile.manor.region = "east"
    profile.manor.save(update_fields=["region"])
    strength_components = {
        "arena_lineup_power": 500.0,
        "core_building_level": 5.0,
        "guest_count": 3.0,
        "max_guest_level": 30.0,
        "prestige": 3000.0,
        "troop_total": 100.0,
    }
    zero_components = {k: 0.0 for k in strength_components}
    valid_pop_summary = {
        "schema_version": EXTERNAL_RECONCILIATION_RESULT_SCHEMA_VERSION,
        "pre_prestige_band": "middle",
        "current_prestige_band": "veteran",
        "region": "east",
        "post_strength_summary": {
            "schema_version": EXTERNAL_RECONCILIATION_STRENGTH_SCHEMA_VERSION,
            "composite": 1000.0,
            "components": strength_components,
        },
        "strength_delta": {"composite": 100.0, "components": zero_components},
        "strength_increased": True,
        "last_strength_increase_at": stale_time.isoformat(),
        "population_handoff_required": True,
    }
    recon = BotExternalStrengthReconciliation.objects.create(
        profile_id=profile.id,
        domain_event_kind="guest_training",
        domain_event_id="guest_training:888",
        origin_committed_at=stale_time,
        pre_strength_summary={"composite": 900.0, "components": strength_components},
        pre_prestige_band="middle",
        status=BotExternalStrengthReconciliation.Status.QUARANTINED,
        quarantined_at=stale_time,
        quarantined_phase=BotExternalStrengthReconciliation.Phase.POPULATION,
        available_at=stale_time,
        population_attempt_count=12,
        failure_code="db_timeout",
        last_error_digest="err-digest-1",
        result_summary=valid_pop_summary,
    )
    probe_stale_quarantined_recoveries(now=FIXED_NOW, probe_after=timedelta(hours=24), limit=10)
    recon.refresh_from_db()
    assert recon.status == BotExternalStrengthReconciliation.Status.PENDING_POPULATION
    assert recon.available_at == FIXED_NOW
    assert recon.population_attempt_count == 0
    # 关键验证：带 probe 元数据的 POPULATION 阶段 summary 必须通过严格校验，不自杀回隔离！
    region, pre_b, cur_b = _validate_profile_result_summary(recon)
    assert (region, pre_b, cur_b) == ("east", "middle", "veteran")


@pytest.mark.django_db
def test_bot_building_and_tech_completion_suppress_system_messages(django_user_model):
    profile = _make_bot_profile(django_user_model, username="vp_quiet_notify_bot", prestige=2000)
    bot_manor = profile.manor
    human_user = django_user_model.objects.create_user(username="human_loud_notify", password="password123")
    human_manor = get_manor(human_user)

    btype, _ = BuildingType.objects.get_or_create(
        key="farm",
        defaults={"name": "良田", "base_silver_cost": 100, "base_grain_cost": 0, "base_upgrade_seconds": 60},
    )
    now = timezone.now()
    bot_b, _ = Building.objects.update_or_create(
        manor=bot_manor,
        building_type=btype,
        defaults={"level": 1, "is_upgrading": True, "upgrade_complete_at": now - timedelta(seconds=5)},
    )
    human_b, _ = Building.objects.update_or_create(
        manor=human_manor,
        building_type=btype,
        defaults={"level": 1, "is_upgrading": True, "upgrade_complete_at": now - timedelta(seconds=5)},
    )

    assert finalize_building_upgrade(bot_b, send_notification=True, now=now) is True
    assert finalize_building_upgrade(human_b, send_notification=True, now=now) is True
    assert not Message.objects.filter(manor=bot_manor, title__contains="升级完成").exists()
    assert Message.objects.filter(manor=human_manor, title__contains="升级完成").exists()

    bot_t = PlayerTechnology.objects.create(
        manor=bot_manor,
        tech_key="tech_infantry",
        level=1,
        is_upgrading=True,
        upgrade_complete_at=now - timedelta(seconds=5),
    )
    human_t = PlayerTechnology.objects.create(
        manor=human_manor,
        tech_key="tech_infantry",
        level=1,
        is_upgrading=True,
        upgrade_complete_at=now - timedelta(seconds=5),
    )
    assert finalize_technology_upgrade(bot_t, send_notification=True, now=now) is True
    assert finalize_technology_upgrade(human_t, send_notification=True, now=now) is True
    assert not Message.objects.filter(manor=bot_manor, title__contains="研究完成").exists()
    assert Message.objects.filter(manor=human_manor, title__contains="研究完成").exists()


@pytest.mark.django_db
def test_repair_virtual_player_cultivation_state_command_dry_run_apply_and_idempotency(django_user_model):
    from gameplay.services.virtual_player_core.policy_registry import release_configured_policy_operation
    from gameplay.services.virtual_player_core.safety_metrics import record_safety_heartbeat

    release = release_configured_policy_operation(version=2, apply=True)
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={"bootstrap_mode": "v2_active", "maintenance_mode": "v2_active", "calibration_routes": []},
    )
    record_safety_heartbeat("safety_monitor", now=timezone.now())
    profile = _make_bot_profile(
        django_user_model,
        username="vp_repair_cmd_bot",
        prestige=12000,
        band="veteran",
        engine_version=2,
        policy_version=2,
    )
    BotProfile.objects.filter(pk=profile.pk).update(policy_checksum=release.checksum)
    manor = profile.manor
    tpl = _make_guest_template(key="vp_repair_cmd_tpl")
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=65,
        force=260,
        intellect=70,
        defense_stat=110,
        agility=100,
        attribute_points=50,
        status=GuestStatus.IDLE,
        training_complete_at=None,
    )
    guest.current_hp = guest.max_hp
    guest.save(update_fields=["current_hp"])

    gear_tpl, _ = GearTemplate.objects.get_or_create(
        key="vp_repair_orphan_gear",
        defaults={"name": "孤儿旧刀", "slot": GearSlot.WEAPON, "rarity": GuestRarity.GREEN, "attack_bonus": 20},
    )
    orphan_gear = GearItem.objects.create(manor=manor, guest=None, template=gear_tpl, inventory_backed=False)

    # 1. 默认 dry-run 只统计不修改
    dry_out = StringIO()
    call_command("repair_virtual_player_cultivation_state", stdout=dry_out)
    dry_payload = json.loads(dry_out.getvalue())
    assert dry_payload["mode"] == "dry_run"
    assert dry_payload["prestige_bands"]["mismatched_found"] >= 1
    assert dry_payload["prestige_bands"]["repaired"] == 0
    assert dry_payload["attribute_points"]["points_found"] >= 50
    assert dry_payload["orphan_gear"]["found"] >= 1
    assert dry_payload["orphan_gear"]["deleted"] == 0
    assert dry_payload["auto_training"]["found"] >= 1
    assert dry_payload["auto_training"]["restarted"] == 0

    profile.refresh_from_db()
    guest.refresh_from_db()
    assert profile.current_prestige_band == "veteran"
    assert guest.attribute_points == 50
    assert GearItem.objects.filter(pk=orphan_gear.pk).exists()
    assert guest.training_complete_at is None

    # 2. --apply --restart-auto-training 真正修复
    apply_out = StringIO()
    call_command(
        "repair_virtual_player_cultivation_state",
        "--apply",
        "--restart-auto-training",
        stdout=apply_out,
    )
    apply_payload = json.loads(apply_out.getvalue())
    assert apply_payload["mode"] == "apply"
    assert apply_payload["prestige_bands"]["repaired"] >= 1
    assert apply_payload["attribute_points"]["guests_updated"] >= 1
    assert apply_payload["orphan_gear"]["deleted"] >= 1
    assert apply_payload["auto_training"]["restarted"] >= 1

    profile.refresh_from_db()
    guest.refresh_from_db()
    v2_config = load_virtual_player_v2_config()
    assert v2_config is not None
    assert profile.current_prestige_band == v2_config.band_for_prestige(12000).name
    assert guest.attribute_points == 0
    assert guest.allocated_defense > 0
    assert guest.current_hp == guest.max_hp
    assert not GearItem.objects.filter(pk=orphan_gear.pk).exists()
    assert guest.training_complete_at is not None

    # 3. 二次执行完全幂等
    second_out = StringIO()
    call_command(
        "repair_virtual_player_cultivation_state",
        "--apply",
        "--restart-auto-training",
        stdout=second_out,
    )
    second_payload = json.loads(second_out.getvalue())
    assert second_payload["prestige_bands"]["mismatched_found"] == 0
    assert second_payload["attribute_points"]["guests_found"] == 0
    assert second_payload["orphan_gear"]["found"] == 0
    assert second_payload["auto_training"]["found"] == 0


@pytest.mark.django_db
def test_pre_commit_database_error_in_v2_maintenance_records_failed_not_commit_uncertain(
    monkeypatch,
    django_user_model,
):
    from gameplay.services.virtual_player_core import maintenance, maintenance_orchestration
    from gameplay.services.virtual_player_core.contracts import MaintenanceTrigger
    from gameplay.services.virtual_player_core.policy_registry import release_configured_policy_operation
    from gameplay.services.virtual_player_core.safety_metrics import record_safety_heartbeat

    release = release_configured_policy_operation(version=2, apply=True)
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={"bootstrap_mode": "v2_active", "maintenance_mode": "v2_active", "calibration_routes": []},
    )
    record_safety_heartbeat("safety_monitor", now=FIXED_NOW)
    profile = _make_bot_profile(django_user_model, username="vp_pre_commit_fail", prestige=3000)
    BotProfile.objects.filter(pk=profile.pk).update(policy_checksum=release.checksum)

    def _boom_plan(*args, **kwargs):
        raise DatabaseError(2013, "Lost connection during read-only planning")

    monkeypatch.setattr(maintenance, "build_virtual_player_v2_maintenance_plan", _boom_plan)
    monkeypatch.setattr(maintenance_orchestration, "build_virtual_player_v2_maintenance_plan", _boom_plan)
    with pytest.raises(DatabaseError) as exc_info:
        maintenance_orchestration.maintain_virtual_player_v2(
            profile.id,
            now=FIXED_NOW,
            trigger=MaintenanceTrigger.ARENA_ACCELERATION,
            _safety_started_at=FIXED_NOW,
        )
    assert getattr(exc_info.value, "_vp_commit_known_rolled_back", False) is True

    events = list(BotSafetyMetricEvent.objects.filter(dimensions__profile_id=profile.id))
    assert not any(
        e.metric_name == "vp_v2_commit_uncertain" or (e.dimensions or {}).get("outcome") == "commit_uncertain"
        for e in events
    )


@pytest.mark.django_db
def test_p1_5_p1_6_p1_14_resource_basis_useful_buildings_and_free_upgrade_prestige(django_user_model):
    from gameplay.services.manor.core import apply_building_upgrade_free_locked, quote_building_upgrade
    from gameplay.services.resources import load_resource_production_bases, settle_resource_production_locked
    from gameplay.services.virtual_player_core.asset_policy import (
        VIRTUAL_PLAYER_USEFUL_BUILDING_KEYS,
        is_virtual_player_building_useful,
    )
    from gameplay.tasks.resources import sync_resource_production_task

    # P1-6: 高价值运行时建筑纳入有用白名单，不破坏禁用建筑策略
    assert {"youxia_baota", "liangong_chang", "xiaoyao_shanzhuang"} <= set(VIRTUAL_PLAYER_USEFUL_BUILDING_KEYS)
    assert not is_virtual_player_building_useful("wall")
    assert not is_virtual_player_building_useful("jiadingfang")

    # P1-5: V2 虚拟玩家在通用资源结算中也统一按 retainer_count=0 口径，且排位专属宿敌不占同步额度
    v2_bot = _make_bot_profile(django_user_model, username="p1_5_v2_bot", prestige=2000)
    v2_bot.manor.retainer_count = 300
    v2_bot.manor.resource_updated_at = FIXED_NOW - timedelta(hours=2)
    v2_bot.manor.save(update_fields=["retainer_count", "resource_updated_at"])
    bases = load_resource_production_bases((v2_bot.manor,))
    assert bases[v2_bot.manor_id].retainer_count == 0

    ded_bot = _make_bot_profile(
        django_user_model,
        username="p1_5_ded_bot",
        prestige=2000,
        engine_version=1,
        policy_version=1,
        is_ladder_dedicated=True,
    )
    ded_old_ts = FIXED_NOW - timedelta(days=5)
    ded_bot.manor.resource_updated_at = ded_old_ts
    ded_bot.manor.save(update_fields=["resource_updated_at"])
    sync_resource_production_task(limit=50)
    ded_bot.manor.refresh_from_db(fields=["resource_updated_at"])
    assert ded_bot.manor.resource_updated_at == ded_old_ts

    # P1-5: preserve_truncated_remainder=True 按入账比例推进时间戳保留未结算尾数
    v2_bot.manor.silver = 0
    v2_bot.manor.silver_capacity = 100_000
    v2_bot.manor.resource_updated_at = FIXED_NOW - timedelta(hours=2)
    v2_bot.manor.save(update_fields=["silver", "silver_capacity", "resource_updated_at"])
    from gameplay.services.resources import ResourceProductionBasis, ResourceType

    with transaction.atomic():
        locked_m = type(v2_bot.manor).objects.select_for_update().get(pk=v2_bot.manor_id)
        settled = settle_resource_production_locked(
            locked_m,
            now=FIXED_NOW,
            positive_limits={ResourceType.SILVER: 500, ResourceType.GRAIN: 0},
            production_basis=ResourceProductionBasis(
                hourly_rates=((ResourceType.SILVER, 500.0),),
                personnel_grain_cost_per_hour=0,
            ),
            preserve_truncated_remainder=True,
        )
    assert settled.get(ResourceType.SILVER) == 500
    v2_bot.manor.refresh_from_db(fields=["resource_updated_at"])
    assert v2_bot.manor.resource_updated_at == FIXED_NOW - timedelta(hours=1)

    # P1-14: 储备池免费升级聚贤庄同步计入等效声望
    juxian_type, _ = BuildingType.objects.get_or_create(
        key="juxianzhuang",
        defaults={"name": "聚贤庄", "base_silver_cost": 5000, "base_grain_cost": 0, "base_upgrade_seconds": 60},
    )
    building, _ = Building.objects.update_or_create(
        manor=v2_bot.manor,
        building_type=juxian_type,
        defaults={"level": 1, "is_upgrading": False, "upgrade_complete_at": None},
    )
    prestige_before = int(v2_bot.manor.prestige)
    with transaction.atomic():
        locked_m = type(v2_bot.manor).objects.select_for_update().get(pk=v2_bot.manor_id)
        locked_b = Building.objects.select_for_update().select_related("building_type").get(pk=building.pk)
        quote = quote_building_upgrade(locked_m, locked_b)
        result = apply_building_upgrade_free_locked(locked_m, locked_b, quote)
    v2_bot.manor.refresh_from_db(fields=["prestige"])
    expected_gain = int(dict(quote.resource_cost).get("silver", 0)) // 1000
    assert result.prestige_gained == expected_gain
    assert v2_bot.manor.prestige == prestige_before + expected_gain


@pytest.mark.django_db
def test_reactivate_virtual_player_auto_allocates_stale_attribute_points(django_user_model):
    from gameplay.services.virtual_player_core.maintenance_lifecycle import reactivate_locked_virtual_player_profile

    retired_bot = _make_bot_profile(
        django_user_model,
        username="vp_reactivate_alloc_ord",
        prestige=3000,
        state=BotProfile.State.RETIRED,
    )
    tpl = _make_guest_template(key="vp_reactivate_alloc_tpl")
    guest = Guest.objects.create(
        manor=retired_bot.manor,
        template=tpl,
        level=70,
        force=100,
        defense_stat=50,
        agility=50,
        attribute_points=100,
        status=GuestStatus.IDLE,
    )
    guest.current_hp = guest.max_hp
    guest.save(update_fields=["current_hp"])

    with transaction.atomic():
        locked = BotProfile.objects.select_for_update().select_related("manor").get(pk=retired_bot.pk)
        reactivate_locked_virtual_player_profile(locked, now=FIXED_NOW)

    retired_bot.refresh_from_db(fields=["state"])
    guest.refresh_from_db()
    assert retired_bot.state == BotProfile.State.ACTIVE
    assert guest.attribute_points == 0
    assert guest.allocated_force + guest.allocated_defense + guest.allocated_agility + guest.allocated_intellect == 100
    assert guest.current_hp == guest.max_hp

    dedicated_bot = _make_bot_profile(
        django_user_model,
        username="vp_reactivate_alloc_ded",
        prestige=3000,
        engine_version=1,
        policy_version=1,
        state=BotProfile.State.RETIRED,
        is_ladder_dedicated=True,
    )
    ded_guest = Guest.objects.create(
        manor=dedicated_bot.manor,
        template=tpl,
        level=40,
        force=80,
        attribute_points=40,
        status=GuestStatus.IDLE,
    )
    with transaction.atomic():
        locked_ded = BotProfile.objects.select_for_update().select_related("manor").get(pk=dedicated_bot.pk)
        reactivate_locked_virtual_player_profile(locked_ded, now=FIXED_NOW)

    ded_guest.refresh_from_db(fields=["attribute_points"])
    assert ded_guest.attribute_points == 40


def test_scan_guest_training_beat_schedule_runs_every_two_minutes_with_expiry():
    from celery.schedules import crontab
    from django.conf import settings

    entry = settings.CELERY_BEAT_SCHEDULE["scan-guest-training"]
    assert entry["task"] == "guests.scan_training"
    assert entry["schedule"] == crontab(minute="*/2")
    assert entry["options"]["expires"] == 90
