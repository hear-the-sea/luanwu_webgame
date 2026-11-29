from __future__ import annotations

import pytest

from gameplay.models import Building, InventoryItem, ItemTemplate
from gameplay.services.virtual_player_core import maintenance
from gameplay.services.virtual_player_core.contracts import MaintenanceOutcome, MaintenanceTrigger
from gameplay.services.virtual_player_core.maintenance_action_specs import SkillLearningActionSpec
from gameplay.services.virtual_player_core.maintenance_candidates import build_skill_learning_candidates
from gameplay.services.virtual_player_core.maintenance_read_models import (
    build_locked_snapshot_strength,
    guest_arena_power,
    guest_skill_keys_by_guest_id,
)
from gameplay.services.virtual_player_core.policy_registry import release_configured_policy_operation
from gameplay.services.virtual_player_core.reference_snapshots import load_manor_strength_summary
from gameplay.services.virtual_player_core.safety_metrics import record_safety_heartbeat
from gameplay.services.virtual_player_core.virtual_candidate_pools import build_virtual_skill_learning_candidates
from guests.models import Guest, GuestArchetype, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill, SkillKind
from tests.test_virtual_player_maintenance_v2 import FIXED_NOW, _create_v2_profile, _set_active_routing

pytestmark = pytest.mark.django_db


@pytest.fixture
def v2_profile(db, game_data):
    release_configured_policy_operation(version=2, apply=True)
    _set_active_routing()
    record_safety_heartbeat("safety_monitor", now=FIXED_NOW)
    return _create_v2_profile(seed=995_307)


def _create_skill_and_book(
    *,
    key: str,
    name: str,
    kind: str,
    rarity: str,
    base_power: int = 120,
    required_level: int = 1,
    required_intellect: int = 0,
) -> tuple[Skill, ItemTemplate]:
    skill, _ = Skill.objects.update_or_create(
        key=key,
        defaults={
            "name": name,
            "kind": kind,
            "rarity": rarity,
            "base_power": base_power,
            "required_level": required_level,
            "required_intellect": required_intellect,
        },
    )
    book, _ = ItemTemplate.objects.update_or_create(
        key=f"book_{key}",
        defaults={
            "name": f"{name}秘籍",
            "rarity": rarity,
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "effect_payload": {"skill_key": skill.key},
            "price": 5000,
        },
    )
    return skill, book


def _prepare_high_luck_civil_guest(
    manor,
) -> tuple[Guest, tuple[GuestSkill, ...], dict[str, tuple[Skill, ItemTemplate]]]:
    Guest.objects.filter(manor=manor).delete()
    template, _ = GuestTemplate.objects.update_or_create(
        key="vp_skill_dilute_civil_tpl",
        defaults={
            "name": "高运文官",
            "rarity": GuestRarity.ORANGE,
            "archetype": GuestArchetype.CIVIL,
            "base_hp": 1200,
            "base_luck": 120,
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        level=100,
        force=200,
        intellect=520,
        defense_stat=220,
        agility=200,
        luck=238,
        status=GuestStatus.IDLE,
    )
    catalog = {
        "stratagem_burst": _create_skill_and_book(
            key="stratagem_burst", name="奇策突袭", kind=SkillKind.ACTIVE, rarity="purple", base_power=220
        ),
        "endless_chatter": _create_skill_and_book(
            key="endless_chatter", name="唧唧歪歪", kind=SkillKind.ACTIVE, rarity="green", base_power=100
        ),
        "ice_curse": _create_skill_and_book(
            key="ice_curse", name="寒冰咒", kind=SkillKind.ACTIVE, rarity="green", base_power=90
        ),
        "brahma_true_fire": _create_skill_and_book(
            key="brahma_true_fire", name="梵天真火", kind=SkillKind.ACTIVE, rarity="purple", base_power=260
        ),
        "iron_wall_heart": _create_skill_and_book(
            key="iron_wall_heart", name="铁壁心法", kind=SkillKind.PASSIVE, rarity="green", base_power=80
        ),
    }
    gs1 = GuestSkill.objects.create(guest=guest, skill=catalog["stratagem_burst"][0], source=GuestSkill.Source.BOOK)
    gs2 = GuestSkill.objects.create(guest=guest, skill=catalog["endless_chatter"][0], source=GuestSkill.Source.BOOK)
    return guest, (gs1, gs2), catalog


def test_skill_learning_candidates_skip_diluting_active_skills_and_match_locked_snapshot_strength(
    v2_profile,
    settings,
) -> None:
    settings.ARENA_POWER_FORMULA_VERSION = 2
    manor = v2_profile.manor
    guest, learned_rows, catalog = _prepare_high_luck_civil_guest(manor)
    guests = (guest,)
    buildings = tuple(Building.objects.filter(manor=manor).select_related("building_type"))

    learned_map = guest_skill_keys_by_guest_id(learned_rows)
    learned_keys = learned_map[guest.id]
    base_power = guest_arena_power(
        guest,
        force=guest.force,
        intellect=guest.intellect,
        defense=guest.defense_stat,
        agility=guest.agility,
        skill_keys=learned_keys,
    )
    diluted_power = guest_arena_power(
        guest,
        force=guest.force,
        intellect=guest.intellect,
        defense=guest.defense_stat,
        agility=guest.agility,
        skill_keys=(*learned_keys, "ice_curse"),
    )
    upgraded_power = guest_arena_power(
        guest,
        force=guest.force,
        intellect=guest.intellect,
        defense=guest.defense_stat,
        agility=guest.agility,
        skill_keys=(*learned_keys, "brahma_true_fire"),
    )
    passive_power = guest_arena_power(
        guest,
        force=guest.force,
        intellect=guest.intellect,
        defense=guest.defense_stat,
        agility=guest.agility,
        skill_keys=(*learned_keys, "iron_wall_heart"),
    )
    assert diluted_power < base_power
    assert upgraded_power > base_power
    assert passive_power > base_power

    strength_before = load_manor_strength_summary(
        manor_id=manor.id,
        guests=guests,
        guest_skill_keys_by_guest=learned_map,
    )
    development_plan = maintenance.parse_development_plan(
        v2_profile.development_profile,
        catalog=maintenance.development_plan_catalog_v1(),
    )

    candidate_keys = ("ice_curse", "brahma_true_fire", "iron_wall_heart")
    warehouse_books = tuple(
        InventoryItem.objects.create(
            manor=manor,
            template=catalog[key][1],
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        for key in candidate_keys
    )
    all_skills = tuple(entry[0] for entry in catalog.values())
    virtual_books = tuple(catalog[key][1] for key in candidate_keys)

    ordinary_candidates, ordinary_specs = build_skill_learning_candidates(
        manor_id=manor.id,
        prestige_band=str(v2_profile.current_prestige_band),
        strength_before=strength_before,
        development_plan=development_plan,
        guests=guests,
        guest_skills=learned_rows,
        warehouse_items=warehouse_books,
        skills=all_skills,
        gear_items=(),
    )
    virtual_candidates, virtual_specs = build_virtual_skill_learning_candidates(
        prestige_band=str(v2_profile.current_prestige_band),
        strength_before=strength_before,
        development_plan=development_plan,
        guests=guests,
        skill_books=virtual_books,
        skills=all_skills,
        guest_skills=learned_rows,
        gear_items=(),
    )

    for label, candidates, specs in (
        ("ordinary", ordinary_candidates, ordinary_specs),
        ("virtual", virtual_candidates, virtual_specs),
    ):
        emitted_skill_keys = {specs[c.business_key].skill_key for c in candidates}
        assert emitted_skill_keys == {"brahma_true_fire", "iron_wall_heart"}, label
        troop_total = int(strength_before.components["troop_total"])
        for candidate in candidates:
            spec = specs[candidate.business_key]
            assert isinstance(spec, SkillLearningActionSpec)
            expected_strength = build_locked_snapshot_strength(
                manor=manor,
                guests=guests,
                buildings=buildings,
                troop_total=troop_total,
                guest_skill_keys_by_guest={guest.id: (*learned_keys, spec.skill_key)},
            )
            assert candidate.strength_after == expected_strength, (label, spec.skill_key)


def test_skill_learning_candidates_preserve_zero_power_delta_under_v1_and_synthetic_skills(
    v2_profile,
    settings,
) -> None:
    manor = v2_profile.manor
    guest, learned_rows, catalog = _prepare_high_luck_civil_guest(manor)
    guests = (guest,)
    learned_map = guest_skill_keys_by_guest_id(learned_rows)
    development_plan = maintenance.parse_development_plan(
        v2_profile.development_profile,
        catalog=maintenance.development_plan_catalog_v1(),
    )

    # 1) formula_version=1 下技能不影响战力（delta=0），候选仍应保留
    settings.ARENA_POWER_FORMULA_VERSION = 1
    strength_v1 = load_manor_strength_summary(manor_id=manor.id, guests=guests)
    v1_candidates, v1_specs = build_virtual_skill_learning_candidates(
        prestige_band=str(v2_profile.current_prestige_band),
        strength_before=strength_v1,
        development_plan=development_plan,
        guests=guests,
        skill_books=(catalog["ice_curse"][1],),
        skills=(catalog["ice_curse"][0],),
        guest_skills=learned_rows,
        gear_items=(),
    )
    assert len(v1_candidates) == 1
    assert v1_specs[v1_candidates[0].business_key].skill_key == "ice_curse"
    assert v1_candidates[0].strength_after == strength_v1

    # 2) formula_version=2 下无战力减损的零增量合成技能同样保留
    settings.ARENA_POWER_FORMULA_VERSION = 2
    synth_skill, synth_book = _create_skill_and_book(
        key="vp_zero_delta_synthetic_skill",
        name="零增量测试技能",
        kind=SkillKind.ACTIVE,
        rarity="blue",
    )
    strength_v2 = load_manor_strength_summary(
        manor_id=manor.id,
        guests=guests,
        guest_skill_keys_by_guest=learned_map,
    )
    synth_item = InventoryItem.objects.create(
        manor=manor,
        template=synth_book,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    ord_zero, _ = build_skill_learning_candidates(
        manor_id=manor.id,
        prestige_band=str(v2_profile.current_prestige_band),
        strength_before=strength_v2,
        development_plan=development_plan,
        guests=guests,
        guest_skills=learned_rows,
        warehouse_items=(synth_item,),
        skills=(synth_skill,),
        gear_items=(),
    )
    virt_zero, _ = build_virtual_skill_learning_candidates(
        prestige_band=str(v2_profile.current_prestige_band),
        strength_before=strength_v2,
        development_plan=development_plan,
        guests=guests,
        skill_books=(synth_book,),
        skills=(synth_skill,),
        guest_skills=learned_rows,
        gear_items=(),
    )
    assert len(ord_zero) == 1 and ord_zero[0].strength_after == strength_v2
    assert len(virt_zero) == 1 and virt_zero[0].strength_after == strength_v2


def test_execute_v2_maintenance_plan_skips_diluting_skill_and_commits_beneficial_skill(
    v2_profile,
    settings,
    monkeypatch,
) -> None:
    settings.ARENA_POWER_FORMULA_VERSION = 2
    manor = v2_profile.manor
    guest, _learned_rows, catalog = _prepare_high_luck_civil_guest(manor)

    # 只允许技能学习候选进入选择，屏蔽其他动作类型以直击技能学习规划与提交闭环
    monkeypatch.setattr(maintenance, "build_virtual_equipment_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_equipment_equip_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_virtual_troop_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "_troop_recruitment_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_building_upgrade_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_technology_upgrade_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_inventory_acquisition_candidates", lambda **_kwargs: ((), {}))
    monkeypatch.setattr(maintenance, "build_virtual_inventory_batch_candidate", lambda **_kwargs: (None, None))

    # 限制可用虚拟技能池为稀释技能 ice_curse + 增益技能 iron_wall_heart
    allowed_books = [catalog["ice_curse"][1], catalog["iron_wall_heart"][1]]
    allowed_skills = (
        catalog["stratagem_burst"][0],
        catalog["endless_chatter"][0],
        catalog["ice_curse"][0],
        catalog["iron_wall_heart"][0],
    )
    orig_build_virtual = maintenance.build_virtual_skill_learning_candidates

    def scoped_virtual_skills(**kwargs):
        kwargs["skill_books"] = tuple(allowed_books)
        kwargs["skills"] = allowed_skills
        return orig_build_virtual(**kwargs)

    monkeypatch.setattr(maintenance, "build_virtual_skill_learning_candidates", scoped_virtual_skills)

    now = FIXED_NOW
    # 1) 仅剩稀释技能 ice_curse 时，不应规划出任何技能学习动作（杜绝提交时战力与冻结意图冲突）
    allowed_books[:] = [catalog["ice_curse"][1]]
    diluting_only_plan = maintenance.build_virtual_player_v2_maintenance_plan(
        v2_profile.id,
        trigger=MaintenanceTrigger.SCHEDULED,
        now=now,
    )
    assert diluting_only_plan.action_kind != SkillLearningActionSpec.action_kind

    # 2) 同时存在稀释技能 ice_curse 与增益技能 iron_wall_heart 时，跳过前者并顺利提交后者
    allowed_books[:] = [catalog["ice_curse"][1], catalog["iron_wall_heart"][1]]
    plan = maintenance.build_virtual_player_v2_maintenance_plan(
        v2_profile.id,
        trigger=MaintenanceTrigger.SCHEDULED,
        now=now,
    )
    assert plan.action_kind == SkillLearningActionSpec.action_kind
    assert isinstance(plan.action_spec, SkillLearningActionSpec)
    assert plan.action_spec.skill_key == "iron_wall_heart"

    result = maintenance.execute_virtual_player_v2_maintenance_plan(plan)
    assert result.outcome == MaintenanceOutcome.APPLIED
    learned_keys = set(GuestSkill.objects.filter(guest=guest).values_list("skill__key", flat=True))
    assert "iron_wall_heart" in learned_keys
    assert "ice_curse" not in learned_keys
