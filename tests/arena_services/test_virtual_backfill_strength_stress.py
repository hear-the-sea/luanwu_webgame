"""End-to-end stress tests verifying virtual manors can match real player strength and backfill arenas."""

from __future__ import annotations

import random
from collections import Counter
from datetime import datetime, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from gameplay.models import (
    ArenaEntry,
    ArenaEntryGuest,
    ArenaTournament,
    ArenaVirtualDemand,
    ArenaVirtualReserveMember,
    BotProfile,
    BotRuntimeRoutingState,
    ItemTemplate,
    OathBond,
)
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.arena.virtual_lineups import lineup_power_window
from gameplay.services.arena.virtual_reserve_fill import fill_due_tournament_reserve
from gameplay.services.arena.virtual_reserve_pool import grow_due_virtual_reserves, replenish_virtual_reserve
from gameplay.services.arena.virtual_reserve_reconcile import reconcile_tournament_demand
from gameplay.services.manor.core import ensure_manor
from gameplay.services.virtual_player_core import bootstrap
from gameplay.services.virtual_player_core.bootstrap_assets import RARITY_RANK
from gameplay.services.virtual_player_core.contracts import ArenaGrowthObjective
from gameplay.services.virtual_player_core.maintenance_read_models import arena_growth_priority_guests
from gameplay.services.virtual_player_core.policy_registry import release_configured_policy_operation
from gameplay.services.virtual_player_core.projection import StrengthSummary
from gameplay.services.virtual_player_core.safety_metrics import record_safety_heartbeat
from gameplay.services.virtual_player_core.strategy import BotDevelopmentPlan
from gameplay.services.virtual_player_core.virtual_candidate_pools import (
    build_virtual_equipment_candidates,
    build_virtual_skill_learning_candidates,
)
from guests.growth_engine import allocate_level_up_attributes, apply_training_completion
from guests.models import GearItem, GearSlot, GearTemplate, Guest, GuestSkill, GuestTemplate, Skill
from guests.services.equipment import equip_guest_from_virtual_template_locked
from guests.services.equipment_stats import slot_capacity
from guests.services.recruitment_guests import allocate_attribute_points, create_guest_from_template
from guests.services.skills import assert_guest_meets_skill_requirements, learn_guest_skill_from_virtual_book_locked
from guests.services.training import apply_training_locked, project_training_completion


@pytest.fixture(scope="module")
def production_equipment_catalog(require_env_services, django_db_setup, django_db_blocker) -> int:
    from tests.conftest import ensure_game_data_loaded

    with django_db_blocker.unblock():
        ensure_game_data_loaded()
        if GuestTemplate.objects.count() < 100:
            call_command("load_guest_templates", skip_images=True, verbosity=0)
        if GearTemplate.objects.count() < 100:
            call_command("load_item_templates", skip_images=True, verbosity=0)
            call_command("repair_equipment_templates", verbosity=0)
        return GearTemplate.objects.count()


def _materialize_v2_bot(
    *,
    region: str,
    band: str,
    seed: int,
    now: datetime,
    archetype: str = BotProfile.Archetype.GUARD,
) -> BotProfile:
    plan = bootstrap.build_virtual_player_v2_bootstrap_plan(
        region,
        band,
        archetype,
        seed,
        now,
    )
    with transaction.atomic():
        permit = bootstrap._issue_v2_bootstrap_population_permit(
            region=plan.region,
            prestige_band=plan.prestige_band,
        )
        return bootstrap.create_virtual_player_v2(
            plan=plan,
            population_permit=permit,
            now=now,
        )


def _setup_v2_runtime(now: datetime) -> None:
    release_configured_policy_operation(version=2, apply=True)
    record_safety_heartbeat("safety_monitor", now=now)
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={
            "bootstrap_mode": BotRuntimeRoutingState.BootstrapMode.V2_ACTIVE,
            "maintenance_mode": BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE,
            "calibration_routes": [],
        },
    )


def _gear_score(tpl: GearTemplate) -> int:
    extra = tpl.extra_stats or {}
    return (
        int(tpl.attack_bonus or 0) * 2
        + int(tpl.defense_bonus or 0) * 2
        + int(extra.get("force", 0) or 0) * 4
        + int(extra.get("intellect", 0) or 0) * 3
        + int(extra.get("defense", 0) or 0) * 4
        + int(extra.get("agility", 0) or 0) * 4
        + int(extra.get("luck", 0) or 0) * 3
        + int(extra.get("hp", 0) or 0) // 15
    )


def _build_realistic_player_lineup(
    *,
    manor,
    entry: ArenaEntry,
    guest_rarities: tuple[str, ...],
    guest_level: int,
    gear_rarity_cap: str,
    skill_count: int,
    allocate_points: bool,
    rng_seed: int,
) -> list[Guest]:
    """用生产真实门客模板、正式升级公式、真实顶级装备与真实技能书构造真人对手阵容。"""

    rng = random.Random(rng_seed)
    max_gear_rank = RARITY_RANK[gear_rarity_cap]
    gear_by_slot: dict[str, list[GearTemplate]] = {}
    for tpl in GearTemplate.objects.all():
        if int(tpl.required_level or 1) > guest_level:
            continue
        if RARITY_RANK.get(str(tpl.rarity or "").lower(), 99) > max_gear_rank:
            continue
        gear_by_slot.setdefault(str(tpl.slot), []).append(tpl)
    for slot, items in gear_by_slot.items():
        items.sort(key=lambda item: (_gear_score(item), int(item.required_level or 0), item.key), reverse=True)

    skill_books = list(ItemTemplate.objects.filter(effect_type=ItemTemplate.EffectType.SKILL_BOOK).order_by("key"))
    skills_by_key = {str(skill.key): skill for skill in Skill.objects.all()}
    skill_books.sort(
        key=lambda book: (
            RARITY_RANK.get(str(book.rarity or "").lower(), 0),
            book.key,
        ),
        reverse=True,
    )

    used_template_ids: set[int] = set()
    created_guests: list[Guest] = []
    for idx, rarity in enumerate(guest_rarities):
        # 优先挑选同稀有度高成长历史武将（如吕布等），逼近真实服大佬上限。
        qs = GuestTemplate.objects.filter(rarity=rarity, recruitable=True).exclude(id__in=used_template_ids)
        tpl = qs.order_by("-base_attack", "-base_defense", "-base_agility", "key").first()
        if tpl is None:
            tpl = GuestTemplate.objects.filter(rarity=rarity).exclude(id__in=used_template_ids).first()
        assert tpl is not None
        used_template_ids.add(int(tpl.id))

        guest = create_guest_from_template(
            manor=manor,
            template=tpl,
            rarity=str(tpl.rarity),
            archetype=str(tpl.archetype),
            custom_name=f"真人主力_{idx + 1}",
            rng=rng,
            grant_skills=True,
            save=True,
            allow_world_unique=True,
        )
        if guest_level > 1:
            apply_training_completion(
                guest,
                levels_gained=guest_level - 1,
                allocate_level_up_attributes_func=lambda current, gained, _rng: allocate_level_up_attributes(
                    current, gained, rng
                ),
            )
            guest.save(
                update_fields=[
                    "level",
                    "force",
                    "intellect",
                    "defense_stat",
                    "agility",
                    "attribute_points",
                    "experience",
                    "current_hp",
                ]
            )
            if allocate_points and int(guest.attribute_points) > 0:
                main_attr = "force" if str(guest.archetype) == "military" else "intellect"
                allocate_attribute_points(guest, main_attr, int(guest.attribute_points))
                guest.refresh_from_db()

        # 按槽位穿戴该段位最高战力真实装备
        with transaction.atomic():
            locked = Guest.objects.select_for_update().get(pk=guest.pk)
            for slot, candidates in sorted(gear_by_slot.items()):
                cap = slot_capacity(slot)
                equipped_for_slot = 0
                for gear_tpl in candidates:
                    if equipped_for_slot >= cap:
                        break
                    try:
                        equip_guest_from_virtual_template_locked(
                            manor,
                            locked,
                            int(gear_tpl.id),
                            expected_template_key=str(gear_tpl.key),
                            expected_slot=slot,
                        )
                        equipped_for_slot += 1
                    except Exception:
                        continue
            # 学习最高品质可用技能书直至目标技能数
            for book in skill_books:
                if locked.guest_skills.count() >= skill_count:
                    break
                payload = book.effect_payload or {}
                skill_key = str(payload.get("skill_key") or "").strip()
                skill = skills_by_key.get(skill_key)
                if skill is None or locked.guest_skills.filter(skill=skill).exists():
                    continue
                try:
                    assert_guest_meets_skill_requirements(locked, skill)
                    learn_guest_skill_from_virtual_book_locked(
                        manor,
                        locked,
                        int(book.id),
                        expected_skill_id=int(skill.id),
                        expected_item_key=str(book.key),
                    )
                except Exception:
                    continue

        guest.refresh_from_db()
        snapshot = build_entry_guest_snapshot(guest)
        ArenaEntryGuest.objects.create(entry=entry, guest=guest, snapshot=snapshot)
        created_guests.append(guest)
    return created_guests


@pytest.mark.integration
@pytest.mark.capacity
@override_settings(ARENA_POWER_FORMULA_VERSION=2)
@pytest.mark.django_db
@pytest.mark.parametrize(
    "band, guest_rarities, guest_level, gear_rarity_cap, skill_count, allocate_points",
    [
        ("middle", ("blue", "blue", "green", "green"), 30, "blue", 1, True),
        ("veteran", ("purple", "purple", "purple", "blue", "blue"), 65, "purple", 2, True),
        ("elite", ("purple", "purple", "purple", "purple", "purple"), 85, "purple", 3, True),
        ("legend", ("orange", "orange", "purple", "purple", "purple"), 100, "orange", 3, True),
        ("mythic", ("orange", "orange", "orange", "orange", "orange"), 100, "orange", 3, True),
    ],
)
def test_virtual_manor_can_grow_and_backfill_arena_against_real_player_tier(
    game_data,
    production_equipment_catalog: int,
    band: str,
    guest_rarities: tuple[str, ...],
    guest_level: int,
    gear_rarity_cap: str,
    skill_count: int,
    allocate_points: bool,
) -> None:
    assert production_equipment_catalog >= 100
    now = timezone.now()
    _setup_v2_runtime(now)

    tournament = ArenaTournament.objects.create(
        status=ArenaTournament.Status.RECRUITING,
        player_limit=2,
        virtual_fill_at=now + timedelta(hours=12),
    )
    band_prestige = {
        "middle": 4_000,
        "veteran": 40_000,
        "elite": 80_000,
        "legend": 160_000,
        "mythic": 260_000,
    }[band]
    user_model = get_user_model()
    real_user = user_model.objects.create_user(username=f"stress_real_{band}")
    real_manor = ensure_manor(real_user)
    real_manor.region = "north"
    real_manor.prestige = band_prestige
    real_manor.save(update_fields=["region", "prestige"])
    real_entry = ArenaEntry.objects.create(
        tournament=tournament,
        manor=real_manor,
    )
    _build_realistic_player_lineup(
        manor=real_manor,
        entry=real_entry,
        guest_rarities=guest_rarities,
        guest_level=guest_level,
        gear_rarity_cap=gear_rarity_cap,
        skill_count=skill_count,
        allocate_points=allocate_points,
        rng_seed=990_000 + guest_level + band_prestige,
    )

    demand = reconcile_tournament_demand(tournament.id, now=now)
    assert demand is not None
    lower_bound, upper_bound = lineup_power_window(int(demand.target_team_power), mode="tournament")
    coop_lower, _ = lineup_power_window(int(demand.target_team_power), mode="coop")

    # 按正式服补给规则在需求对应的主供给段位创建真实 V2 虚拟庄园，零手造作弊属性。
    supply_band = str(demand.arena_supply_prestige_band or band)
    profile = _materialize_v2_bot(
        region="north",
        band=supply_band,
        seed=880_200 + len(guest_rarities) * 10 + guest_level + (1 if gear_rarity_cap == "orange" else 0),
        now=now,
    )

    replenish_result = replenish_virtual_reserve(demand.id, now=now)
    assert replenish_result.ready_count + replenish_result.training_count >= 1

    member = ArenaVirtualReserveMember.objects.get(demand=demand, profile=profile)
    initial_power = int(member.current_lineup_power)
    rounds = 0
    cursor = now
    for step in range(1, 260):
        member.refresh_from_db()
        if member.state in {ArenaVirtualReserveMember.State.READY, ArenaVirtualReserveMember.State.EXHAUSTED}:
            break
        cursor = max(cursor + timedelta(minutes=1), (member.next_acceleration_at or cursor) + timedelta(seconds=1))
        record_safety_heartbeat("safety_monitor", now=cursor)
        grew = grow_due_virtual_reserves(now=cursor, limit=10)
        rounds = step
        if grew == 0:
            member.refresh_from_db()
            if member.state in {ArenaVirtualReserveMember.State.READY, ArenaVirtualReserveMember.State.EXHAUSTED}:
                break

    member.refresh_from_db()
    guests = list(Guest.objects.filter(manor=profile.manor).select_related("template"))
    rarity_counts = dict(Counter(guest.rarity for guest in guests))
    oath_count = OathBond.objects.filter(manor=profile.manor).count()
    max_level = max((int(guest.level) for guest in guests), default=0)
    gear_count = GearItem.objects.filter(manor=profile.manor, guest__isnull=False).count()
    skill_total = GuestSkill.objects.filter(guest__manor=profile.manor).count()
    ratio_pct = int(member.current_lineup_power) * 100.0 / max(1, int(demand.target_team_power))

    print(
        f"\n[STRESS v2 {band:7s}] real_target={demand.target_team_power} "
        f"tourney=[{lower_bound},{upper_bound}] coop_min={coop_lower} "
        f"bot_init={initial_power} bot_final={member.current_lineup_power} ({ratio_pct:.1f}%) "
        f"state={member.state} retry_reason={member.growth_retry_reason!r} rounds={rounds} "
        f"rarities={rarity_counts} max_lvl={max_level} gear={gear_count} skills={skill_total} "
        f"oath={oath_count}/{profile.manor.oath_capacity}"
    )

    if member.state != ArenaVirtualReserveMember.State.READY:
        guest_details = [
            (
                guest.template.key,
                guest.rarity,
                guest.archetype,
                int(guest.level),
                int(guest.force),
                int(guest.intellect),
                int(guest.defense_stat),
                int(guest.agility),
                int(guest.attribute_points),
                GearItem.objects.filter(guest=guest).count(),
                list(guest.guest_skills.values_list("skill__key", flat=True)),
            )
            for guest in guests
        ]
        print(f"[STRESS v2 {band} DETAIL] guests={guest_details}")

    assert member.state == ArenaVirtualReserveMember.State.READY, (
        f"band={band} failed to reach READY: state={member.state}, "
        f"final_power={member.current_lineup_power} < lower_bound={lower_bound}, "
        f"reason={member.growth_retry_reason}, rarities={rarity_counts}, max_lvl={max_level}, "
        f"gear={gear_count}, skills={skill_total}"
    )
    assert int(member.current_lineup_power) >= lower_bound
    assert "orange" not in rarity_counts

    fill_now = max(cursor, tournament.virtual_fill_at) + timedelta(seconds=1)
    record_safety_heartbeat("safety_monitor", now=fill_now)
    filled = fill_due_tournament_reserve(tournament.id, now=fill_now)
    assert filled == 1
    assert ArenaEntry.objects.filter(tournament=tournament, source=ArenaEntry.Source.VIRTUAL).count() == 1
    assert ArenaVirtualDemand.objects.get(pk=demand.id).last_failure_reason == ""


@override_settings(ARENA_POWER_FORMULA_VERSION=2)
@pytest.mark.django_db
def test_virtual_multi_slot_gear_skill_replacement_and_auto_allocate_parity(manor_factory) -> None:
    manor, _user = manor_factory(username="arena_upgrade_parity_user")
    tpl = GuestTemplate.objects.create(
        key="stress_unit_purple_mil",
        name="压测紫将",
        rarity="purple",
        archetype="military",
        base_attack=60,
        base_intellect=20,
        base_defense=50,
        base_agility=45,
        base_luck=50,
        base_hp=800,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=80,
        force=260,
        intellect=80,
        defense_stat=180,
        agility=150,
        luck=60,
        attribute_points=5,
        current_hp=6000,
    )

    # 1. 自动加点预测与执行严格一致
    projection = project_training_completion(
        guest,
        levels=10,
        rng=random.Random(2026),
        allow_active_training=True,
        auto_allocate_points=True,
    )
    with transaction.atomic():
        applied = apply_training_locked(
            manor,
            int(guest.id),
            levels=10,
            rng=random.Random(2026),
            sync_production=False,
            free_subsidy=True,
            auto_allocate_points=True,
        )
    assert applied.level == 90
    assert applied.attribute_points == 0
    assert applied.force == projection.force
    assert applied.allocated_force == projection.allocated_force == 15

    # 1b. 低敏捷武将满 60 级后自动加点优先补足高阶绝学 70% 非装备敏捷门槛（123），再投主属性且预测执行一致
    low_agi_guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=70,
        force=320,
        intellect=80,
        defense_stat=220,
        agility=110,
        luck=60,
        attribute_points=20,
        current_hp=6000,
    )
    low_agi_proj = project_training_completion(
        low_agi_guest,
        levels=1,
        rng=random.Random(2027),
        allow_active_training=True,
        auto_allocate_points=True,
        gear_items=(),
    )
    with transaction.atomic():
        low_agi_applied = apply_training_locked(
            manor,
            int(low_agi_guest.id),
            levels=1,
            rng=random.Random(2027),
            sync_production=False,
            free_subsidy=True,
            auto_allocate_points=True,
        )
    assert low_agi_applied.attribute_points == 0
    assert low_agi_applied.agility == low_agi_proj.agility == 123
    assert low_agi_applied.allocated_agility == low_agi_proj.allocated_agility > 0
    assert low_agi_applied.force == low_agi_proj.force
    assert low_agi_applied.allocated_force == low_agi_proj.allocated_force > 0
    low_agi_guest.delete()

    # 2. 满 3 件饰品后允许替换最弱饰品，且被替换的虚拟装备绝不回流到真实仓库变成可掠夺装备
    weak_ornaments = [
        GearTemplate.objects.create(
            key=f"weak_orn_{idx}",
            name=f"弱饰品{idx}",
            slot=GearSlot.ORNAMENT,
            rarity="green",
            required_level=1,
            extra_stats={"force": 2 + idx},
        )
        for idx in range(3)
    ]
    # 故意创建同名可交易 ItemTemplate，验证虚拟替换不会把它写进仓库。
    ItemTemplate.objects.get_or_create(
        key="weak_orn_0",
        defaults={
            "name": "弱饰品0",
            "effect_type": "equip_ornament",
            "rarity": "green",
            "tradeable": True,
        },
    )
    strong_orn = GearTemplate.objects.create(
        key="strong_orn_orange",
        name="顶配橙饰品",
        slot=GearSlot.ORNAMENT,
        rarity="orange",
        required_level=60,
        extra_stats={"force": 80, "agility": 50},
    )
    with transaction.atomic():
        locked = Guest.objects.select_for_update().get(pk=applied.pk)
        for orn in weak_ornaments:
            equip_guest_from_virtual_template_locked(manor, locked, int(orn.id))

    guest.refresh_from_db()
    equipped = tuple(GearItem.objects.filter(manor=manor, guest=guest).select_related("template"))
    assert len(equipped) == 3
    plan = BotDevelopmentPlan(
        schema_version=1,
        optimization_bias=0.75,
        inertia_bias=0.4,
        roster_focus=0.8,
        preferred_guest_archetypes=("military",),
        primary_troop_class="dao",
        secondary_troop_class="qiang",
        troop_mix=(("dao", 0.7), ("qiang", 0.3)),
        preferred_gear_stats=("force",),
        preferred_skill_kinds=("active",),
        building_focuses=("farm",),
        technology_focuses=("farming",),
    )
    strength = StrengthSummary(
        composite=1000.0,
        components={
            "arena_lineup_power": 1000,
            "troop_total": 0,
            "guest_count": 1,
            "max_guest_level": 90,
            "core_building_level": 1,
        },
    )
    candidates, specs = build_virtual_equipment_candidates(
        manor_id=int(manor.id),
        prestige_band="mythic",
        strength_before=strength,
        development_plan=plan,
        guests=(guest,),
        gear_templates=(strong_orn,),
        equipped_items=equipped,
        growth_stage=16,
        allow_multi_slot_replacement=True,
        prioritize_power_gain=True,
    )
    assert len(candidates) == 1
    spec = specs[candidates[0].business_key]
    assert spec.replace_gear_item_id is not None
    with transaction.atomic():
        locked = Guest.objects.select_for_update().get(pk=guest.pk)
        equip_guest_from_virtual_template_locked(
            manor,
            locked,
            spec.item_template_id,
            expected_template_key=spec.item_key,
            expected_slot=spec.slot,
            replace_gear_item_id=spec.replace_gear_item_id,
        )
    equipped_keys = set(GearItem.objects.filter(manor=manor, guest=guest).values_list("template__key", flat=True))
    assert "strong_orn_orange" in equipped_keys
    assert "weak_orn_0" not in equipped_keys
    assert len(equipped_keys) == 3
    from gameplay.models import InventoryItem

    assert not InventoryItem.objects.filter(manor=manor, template__key="weak_orn_0").exists()

    # 3. 满 3 个技能后允许遗忘最弱技能并学习强力技能
    weak_skills = [
        Skill.objects.create(
            key=f"stress_weak_sk_{idx}",
            name=f"弱技能{idx}",
            kind="passive",
            rarity="black",
            base_power=10 + idx,
        )
        for idx in range(3)
    ]
    strong_skill, _ = Skill.objects.get_or_create(
        key="prison_break_blade",
        defaults={
            "name": "破狱狂刀",
            "kind": "active",
            "rarity": "purple",
            "base_power": 900,
        },
    )
    strong_book, _ = ItemTemplate.objects.get_or_create(
        key="book_prison_break_blade",
        defaults={
            "name": "破狱狂刀秘籍",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "effect_payload": {"skill_key": "prison_break_blade"},
            "rarity": "purple",
        },
    )
    learned_rows = tuple(GuestSkill.objects.create(guest=guest, skill=sk) for sk in weak_skills)
    sk_candidates, sk_specs = build_virtual_skill_learning_candidates(
        prestige_band="mythic",
        strength_before=strength,
        development_plan=plan,
        guests=(guest,),
        skill_books=(strong_book,),
        skills=(*weak_skills, strong_skill),
        guest_skills=learned_rows,
        allow_skill_replacement=True,
        prioritize_power_gain=True,
    )
    assert len(sk_candidates) == 1
    sk_spec = sk_specs[sk_candidates[0].business_key]
    assert sk_spec.replace_guest_skill_id is not None
    with transaction.atomic():
        locked = Guest.objects.select_for_update().get(pk=guest.pk)
        learn_guest_skill_from_virtual_book_locked(
            manor,
            locked,
            sk_spec.item_template_id,
            expected_skill_id=sk_spec.skill_id,
            expected_item_key=sk_spec.item_key,
            replace_guest_skill_id=sk_spec.replace_guest_skill_id,
        )
    final_skill_keys = set(GuestSkill.objects.filter(guest=guest).values_list("skill__key", flat=True))
    assert "prison_break_blade" in final_skill_keys
    assert len(final_skill_keys) == 3


@override_settings(ARENA_POWER_FORMULA_VERSION=2)
@pytest.mark.django_db
def test_arena_growth_priority_guests_focuses_core_high_rarity_below_floor(manor_factory) -> None:
    manor, _user = manor_factory(username="arena_priority_focus_user")
    green_tpl = GuestTemplate.objects.create(
        key="prio_green", name="绿替补", rarity="green", archetype="military", base_hp=400
    )
    purple_tpl = GuestTemplate.objects.create(
        key="prio_purple", name="紫主力", rarity="purple", archetype="military", base_hp=800
    )
    bench = [
        Guest.objects.create(
            manor=manor,
            template=green_tpl,
            level=30,
            force=160,
            defense_stat=120,
            agility=100,
            current_hp=3000,
        )
        for _ in range(4)
    ]
    core = [
        Guest.objects.create(
            manor=manor,
            template=purple_tpl,
            level=1,
            force=60,
            defense_stat=50,
            agility=45,
            current_hp=800,
        )
        for _ in range(5)
    ]
    objective = ArenaGrowthObjective(
        critical_guest_count=5,
        preferred_guest_count=9,
        selected_power_lower_bound=60000,
        selected_power_upper_bound=90000,
        selected_power_before=2000,
        target_team_power=75000,
        lineup_mode="tournament",
        lineup_event_id=1,
        lineup_max_size=5,
        minimum_guest_level=85,
        recruitment_rarity_cap="purple",
        max_guest_level_step=10,
    )
    selected = arena_growth_priority_guests(tuple([*bench, *core]), objective)
    assert len(selected) == 5
    assert all(guest.rarity == "purple" for guest in selected)
