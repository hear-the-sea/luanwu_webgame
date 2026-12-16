"""吴刚专属被动「伐桂」（无法释放/学习主动技能，普攻伤害翻倍）全覆盖测试。"""

from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection, transaction
from django.urls import reverse

from battle.combatants_pkg.core import Combatant
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.report_compaction import compact_rounds_for_storage, hydrate_event_for_display
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.simulation.damage_calculation import calculate_attack_damage
from battle.skills import trigger_skills
from battle.support_effects import (
    WU_GANG_SKILL_KEY,
    WU_GANG_TEMPLATE_KEY,
    get_wu_gang_normal_attack_multiplier,
    initialize_wugang_battle_effects,
    unit_forbids_active_skills,
)
from core.exceptions import GuestError, GuestNotRequirementError
from core.utils.yaml_validators import validate_all_configs
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import (
    collect_unmet_skill_requirements,
    forget_guest_skill,
    guest_forbids_active_skills,
    is_unforgettable_skill,
    learn_guest_skill,
    learn_guest_skill_from_virtual_book_locked,
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0113 = import_module("guests.migrations.0113_wugang_exclusive_passive_skill")


def _load_yaml(relative_path: str) -> dict:
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def _skill_payload_from_yaml(skill_key: str) -> dict:
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    return dict(skills[skill_key])


def _make_combatant(
    *,
    name: str,
    side: str,
    template_key: str,
    hp: int = 10000,
    max_hp: int = 10000,
    attack: int = 400,
    defense: int = 150,
    force_attr: int = 400,
    intellect_attr: int = 80,
    agility: int = 150,
    luck: int = 300,
    kind: str = "guest",
    troop_strength: int = 0,
    unit_defense: float = 0,
    unit_hp: int = 0,
    skills: list[dict] | None = None,
    combatant_slot: int = 1,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        rarity="blue",
        priority=0,
        kind=kind,
        troop_strength=troop_strength,
        initial_troop_strength=troop_strength,
        unit_defense=unit_defense,
        unit_hp=unit_hp,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=max_hp,
        initial_hp=max_hp,
        agility=agility,
        luck=luck,
        force_attr=force_attr,
        intellect_attr=intellect_attr,
        defense_attr=defense,
        skills=list(skills or []),
        template_key=template_key,
        combatant_slot=combatant_slot,
    )


class _FixedRng:
    def __init__(self, *, variance: float = 1.0, crit_roll: float = 0.99):
        self._variance = variance
        self._crit_roll = crit_roll

    def uniform(self, _a: float, _b: float) -> float:
        return self._variance

    def random(self) -> float:
        return self._crit_roll

    def choice(self, seq):
        return seq[0]


def test_wugang_yaml_contract():
    assert validate_all_configs(DATA).errors == []

    original = _load_yaml("guests/original.yaml")["heroes"]
    wugang = next(row for row in original["blue"] if row["key"] == WU_GANG_TEMPLATE_KEY)
    assert wugang["name"] == "吴刚"
    assert wugang["skills"] == [WU_GANG_SKILL_KEY]

    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    axe = skills[WU_GANG_SKILL_KEY]
    assert (axe["name"], axe["rarity"], axe["kind"]) == ("伐桂", "blue", "passive")


def test_wugang_blocks_all_active_skills_while_keeping_passives_in_v15():
    axe = _skill_payload_from_yaml(WU_GANG_SKILL_KEY)
    iron_wall = _skill_payload_from_yaml("iron_wall_heart")
    forced_active = {
        "key": "forced_active_test",
        "name": "必发主动技",
        "kind": "active",
        "targets": 2,
        "trigger_chance": 1.0,
        "damage_formula": {"base": 3000, "ally": {}, "enemy": {}},
    }
    wugang = _make_combatant(
        name="吴刚",
        side="attacker",
        template_key=WU_GANG_TEMPLATE_KEY,
        luck=300,
        skills=[axe, iron_wall, forced_active],
    )
    enemy = _make_combatant(name="木桩", side="defender", template_key="dummy", agility=1, hp=50000, max_hp=50000)

    triggered = trigger_skills(wugang, random.Random(1), battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION)
    assert [s["key"] for s in triggered] == [WU_GANG_SKILL_KEY, "iron_wall_heart"]

    event = perform_attack(
        wugang,
        [wugang],
        [enemy],
        random.Random(1),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert event is not None
    assert event["skills"] == []
    assert not event.get("additional_attacks")


@pytest.mark.parametrize("crit_roll", [0.99, 0.01])
def test_wugang_doubles_normal_attack_damage_without_doubling_true_damage(crit_roll):
    axe = _skill_payload_from_yaml(WU_GANG_SKILL_KEY)

    plain_guest = _make_combatant(name="普通武将", side="attacker", template_key="plain_mil", attack=500, skills=[])
    wugang = _make_combatant(name="吴刚", side="attacker", template_key=WU_GANG_TEMPLATE_KEY, attack=500, skills=[axe])

    # 1. 对门客普攻（非暴击与暴击均精确 ×2.0）
    enemy_guest = _make_combatant(name="敌方门客", side="defender", template_key="enemy_g", defense=300)
    base_res = calculate_attack_damage(
        plain_guest,
        enemy_guest,
        skills=[],
        rng=_FixedRng(crit_roll=crit_roll),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    wg_res = calculate_attack_damage(
        wugang,
        enemy_guest,
        skills=[],
        rng=_FixedRng(crit_roll=crit_roll),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert wg_res.is_crit == base_res.is_crit
    assert wg_res.damage == pytest.approx(base_res.damage * 2, abs=1)

    # 2. 对护院普攻同样 ×2.0
    enemy_troop = _make_combatant(
        name="敌方刀客",
        side="defender",
        template_key="dao_ke",
        kind="troop",
        hp=100000,
        max_hp=100000,
        troop_strength=1000,
        unit_defense=10,
        unit_hp=100,
    )
    base_troop_res = calculate_attack_damage(
        plain_guest,
        enemy_troop,
        skills=[],
        rng=_FixedRng(crit_roll=crit_roll),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    wg_troop_res = calculate_attack_damage(
        wugang,
        enemy_troop,
        skills=[],
        rng=_FixedRng(crit_roll=crit_roll),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert wg_troop_res.damage == pytest.approx(base_troop_res.damage * 2, abs=1)

    # 3. 附加被动真伤不吃普攻 ×2.0（仅普攻部分翻倍，真伤按 1x 叠加）
    plain_guest.battle_modifiers["true_damage_ratio_sources"] = {"test_td": {"value": 0.1}}
    wugang.battle_modifiers["true_damage_ratio_sources"] = {"test_td": {"value": 0.1}}
    true_dmg = int(wugang.max_hp * 0.1)  # 1000
    wg_with_td = calculate_attack_damage(
        wugang,
        enemy_guest,
        skills=[],
        rng=_FixedRng(crit_roll=crit_roll),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert wg_with_td.damage == wg_res.damage + true_dmg


def test_wugang_v14_replay_isolation_and_simulate_battle_report():
    axe = _skill_payload_from_yaml(WU_GANG_SKILL_KEY)
    active_skill = {
        "key": "v14_active",
        "name": "旧版主动技",
        "kind": "active",
        "targets": 1,
        "trigger_chance": 1.0,
        "damage_formula": {"base": 1500, "ally": {}, "enemy": {}},
    }
    wugang = _make_combatant(
        name="吴刚",
        side="attacker",
        template_key=WU_GANG_TEMPLATE_KEY,
        attack=400,
        agility=200,
        luck=300,
        skills=[axe, active_skill],
    )
    enemy = _make_combatant(
        name="山贼头目", side="defender", template_key="enemy_1", hp=20000, max_hp=20000, agility=100
    )

    # 1. v14 历史回放不受影响（生产引擎版本号为 "14"）
    assert unit_forbids_active_skills(wugang, battle_engine_version="14") is False
    assert get_wu_gang_normal_attack_multiplier(wugang, battle_engine_version="14") == 1.0
    assert initialize_wugang_battle_effects([wugang], [enemy], battle_engine_version="14") == []
    v14_triggered = trigger_skills(wugang, random.Random(1), battle_engine_version="14")
    assert any(s["key"] == "v14_active" for s in v14_triggered)

    # 2. v15 完整模拟：开战出现「伐桂」被动提示，且全程零主动技触发
    sim = simulate_battle(
        [wugang],
        [enemy],
        random.Random(7),
        seed=7,
        travel_seconds=0,
        config={"max_rounds": 4},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    compacted = compact_rounds_for_storage(sim.rounds)
    first_round_events = [hydrate_event_for_display(ev) for ev in compacted[0]["events"]]
    assert any(ev.get("effect") == "伐桂" and "普通攻击伤害翻倍" in ev.get("message", "") for ev in first_round_events)
    for round_entry in compacted:
        for ev in round_entry.get("events") or []:
            if ev.get("actor") == "吴刚":
                assert not ev.get("skills")


@pytest.mark.django_db
def test_wugang_skill_learning_restrictions_unforgettable_and_detail_modal(client, django_user_model):
    user = django_user_model.objects.create_user(username="wugang_skill_user", password="pass123")
    manor = ensure_manor(user)

    axe_skill, _ = Skill.objects.update_or_create(
        key=WU_GANG_SKILL_KEY,
        defaults={"name": "伐桂", "rarity": "blue", "kind": "passive"},
    )
    active_skill = Skill.objects.create(key="wg_test_active", name="测试主动技", rarity="blue", kind="active")
    passive_skill = Skill.objects.create(key="wg_test_passive", name="测试被动技", rarity="green", kind="passive")

    active_book_tpl = ItemTemplate.objects.create(
        key="wg_test_active_book",
        name="测试主动技秘籍",
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        effect_payload={"skill_key": active_skill.key},
    )
    passive_book_tpl = ItemTemplate.objects.create(
        key="wg_test_passive_book",
        name="测试被动技秘籍",
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        effect_payload={"skill_key": passive_skill.key},
    )
    active_book_item = InventoryItem.objects.create(
        manor=manor,
        template=active_book_tpl,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    passive_book_item = InventoryItem.objects.create(
        manor=manor,
        template=passive_book_tpl,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    wg_tpl, _ = GuestTemplate.objects.get_or_create(
        key=WU_GANG_TEMPLATE_KEY,
        defaults={"name": "吴刚", "rarity": GuestRarity.BLUE, "archetype": "military"},
    )
    wugang = Guest.objects.create(
        manor=manor,
        template=wg_tpl,
        level=50,
        force=300,
        intellect=80,
        defense_stat=220,
        agility=150,
        status=GuestStatus.IDLE,
    )
    axe_gs = GuestSkill.objects.create(guest=wugang, skill=axe_skill, source=GuestSkill.Source.TEMPLATE)

    assert is_unforgettable_skill(axe_skill) is True
    assert guest_forbids_active_skills(wugang) is True
    assert collect_unmet_skill_requirements(wugang, active_skill) == ["已携带专属被动「伐桂」，无法学习主动技能"]
    assert collect_unmet_skill_requirements(wugang, passive_skill) == []

    # 1. 无法遗忘「伐桂」
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(wugang, axe_gs.pk)

    # 2. 拒绝学习主动技能书且不扣库存；虚拟技能书同样拒绝
    with pytest.raises(GuestNotRequirementError, match="无法学习主动技能"):
        learn_guest_skill(wugang, active_skill, active_book_item)
    active_book_item.refresh_from_db()
    assert active_book_item.quantity == 2

    with pytest.raises(GuestNotRequirementError, match="无法学习主动技能"):
        with transaction.atomic():
            locked_wg = Guest.objects.select_for_update().get(pk=wugang.pk)
            learn_guest_skill_from_virtual_book_locked(
                manor,
                locked_wg,
                active_book_tpl.pk,
                expected_skill_id=active_skill.pk,
            )

    # 3. 详情页技能书弹窗：主动书不可学且给出原因，被动书可学
    client.force_login(user)
    resp = client.get(reverse("guests:detail", kwargs={"pk": wugang.pk}))
    assert resp.status_code == 200
    books_by_key = {row["skill_key"]: row for row in resp.context["skill_books"]}
    assert books_by_key[active_skill.key]["can_learn"] is False
    assert "无法学习主动技能" in books_by_key[active_skill.key]["unmet_requirements"][0]
    assert books_by_key[passive_skill.key]["can_learn"] is True
    assert "已携带专属被动「伐桂」，无法学习主动技能" in resp.content.decode("utf-8")

    # 4. 允许学习被动技能书；使用重生卡清空普通被动但保留「伐桂」
    learn_guest_skill(wugang, passive_skill, passive_book_item)
    passive_book_item.refresh_from_db()
    assert passive_book_item.quantity == 1
    assert set(wugang.guest_skills.values_list("skill__key", flat=True)) == {WU_GANG_SKILL_KEY, passive_skill.key}

    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_wg_rebirth_card",
        defaults={
            "name": "重生卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "effect_payload": {"action": "rebirth_guest"},
        },
    )
    rebirth_item = InventoryItem.objects.create(
        manor=manor,
        template=rebirth_tpl,
        quantity=1,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    use_guest_rebirth_card(manor, rebirth_item, wugang.pk)
    assert list(wugang.guest_skills.values_list("skill__key", flat=True)) == [WU_GANG_SKILL_KEY]


@pytest.mark.django_db
def test_migration_0113_idempotent_for_base_and_converted_wugang(client, django_user_model):
    user = django_user_model.objects.create_user(username="wugang_mig_user", password="pass123")
    manor = ensure_manor(user)

    base_tpl, _ = GuestTemplate.objects.update_or_create(
        key=WU_GANG_TEMPLATE_KEY,
        defaults={"name": "吴刚", "rarity": GuestRarity.BLUE, "archetype": "military", "recruitable": True},
    )
    converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_purple_{base_tpl.pk}",
        defaults={"name": "吴刚", "rarity": GuestRarity.PURPLE, "archetype": "military"},
    )
    unrelated_converted_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_purple_{base_tpl.pk + 9999}",
        defaults={"name": "其他升阶门客", "rarity": GuestRarity.PURPLE, "archetype": "military"},
    )
    existing_passives = [
        Skill.objects.create(key=f"mig0113_p_{i}", name=f"存量被动{i}", rarity="green", kind="passive")
        for i in range(1, 4)
    ]

    full_slot_wugang = Guest.objects.create(manor=manor, template=base_tpl, level=40, status=GuestStatus.IDLE)
    for skill in existing_passives:
        GuestSkill.objects.create(guest=full_slot_wugang, skill=skill, source=GuestSkill.Source.BOOK)
    purple_wugang = Guest.objects.create(manor=manor, template=converted_tpl, level=40, status=GuestStatus.IDLE)
    unrelated_guest = Guest.objects.create(
        manor=manor, template=unrelated_converted_tpl, level=40, status=GuestStatus.IDLE
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_0113.apply_wugang_exclusive_passive_skill(apps, schema_editor)
    # 二次执行严格幂等
    migration_0113.apply_wugang_exclusive_passive_skill(apps, schema_editor)

    assert list(base_tpl.initial_skills.values_list("key", flat=True)) == [WU_GANG_SKILL_KEY]
    assert list(converted_tpl.initial_skills.values_list("key", flat=True)) == [WU_GANG_SKILL_KEY]
    assert list(unrelated_converted_tpl.initial_skills.values_list("key", flat=True)) == []
    assert set(full_slot_wugang.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0113_p_1",
        "mig0113_p_2",
        "mig0113_p_3",
        WU_GANG_SKILL_KEY,
    }
    assert list(purple_wugang.guest_skills.values_list("skill__key", flat=True)) == [WU_GANG_SKILL_KEY]
    assert list(unrelated_guest.guest_skills.values_list("skill__key", flat=True)) == []

    # 4 技能存量门客在虚拟技能书替换下应抛可控 SkillSlotFullError，不触发未捕获 ValidationError
    from core.exceptions import SkillSlotFullError

    extra_passive = Skill.objects.create(key="mig0113_extra_p", name="额外被动", rarity="purple", kind="passive")
    extra_book_tpl = ItemTemplate.objects.create(
        key="mig0113_extra_p_book",
        name="额外被动书",
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        effect_payload={"skill_key": extra_passive.key},
    )
    first_book_gs = full_slot_wugang.guest_skills.filter(skill=existing_passives[0]).first()
    assert first_book_gs is not None
    with pytest.raises(SkillSlotFullError):
        with transaction.atomic():
            locked_wg = Guest.objects.select_for_update().get(pk=full_slot_wugang.pk)
            learn_guest_skill_from_virtual_book_locked(
                manor,
                locked_wg,
                extra_book_tpl.pk,
                expected_skill_id=extra_passive.pk,
                replace_guest_skill_id=first_book_gs.pk,
            )

    # 监牢快照归还：4 技能存量吴刚完整保留「伐桂」及全部 3 个技能
    from gameplay.services.jail_return import _restore_guest_skills_from_snapshot, build_prisoner_guest_snapshot

    snapshot = build_prisoner_guest_snapshot(full_slot_wugang)
    restored_guest = Guest.objects.create(manor=manor, template=base_tpl, level=40, status=GuestStatus.IDLE)
    _restore_guest_skills_from_snapshot(restored_guest, snapshot)
    assert set(restored_guest.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0113_p_1",
        "mig0113_p_2",
        "mig0113_p_3",
        WU_GANG_SKILL_KEY,
    }

    # 品阶转换模板创建/复用同步复制 initial_skills
    from gameplay.services.inventory.guest_reset_helpers import _get_or_create_rarity_conversion_template

    with transaction.atomic():
        orange_conv_tpl = _get_or_create_rarity_conversion_template(full_slot_wugang, target_rarity=GuestRarity.ORANGE)
    assert list(orange_conv_tpl.initial_skills.values_list("key", flat=True)) == [WU_GANG_SKILL_KEY]

    # 天梯虚拟宿敌同步：清理残留主动技且满槽升阶绝不删掉「伐桂」
    from gameplay.services.arena.ladder_virtual import _sync_guest_skills_compliant

    ladder_wg = Guest.objects.create(
        manor=manor, template=base_tpl, level=80, force=400, defense_stat=300, agility=200, status=GuestStatus.IDLE
    )
    axe_skill_obj = Skill.objects.get(key=WU_GANG_SKILL_KEY)
    stale_active = Skill.objects.create(key="ladder_stale_active", name="残留主动", rarity="green", kind="active")
    green_p1 = Skill.objects.create(key="ladder_green_p1", name="绿被动1", rarity="green", kind="passive")
    green_p2 = Skill.objects.create(key="ladder_green_p2", name="绿被动2", rarity="green", kind="passive")
    purple_p = Skill.objects.create(key="ladder_purple_p", name="紫被动", rarity="purple", kind="passive")
    GuestSkill.objects.create(guest=ladder_wg, skill=axe_skill_obj, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=ladder_wg, skill=stale_active, source=GuestSkill.Source.VIRTUAL)
    GuestSkill.objects.create(guest=ladder_wg, skill=green_p1, source=GuestSkill.Source.VIRTUAL)

    _sync_guest_skills_compliant(
        guest=ladder_wg,
        skill_pool=[stale_active, green_p1, green_p2, purple_p],
        quantile=0.9,
        power_capped=False,
        rng=random.Random(1),
    )
    synced_keys = set(ladder_wg.guest_skills.values_list("skill__key", flat=True))
    assert WU_GANG_SKILL_KEY in synced_keys
    assert stale_active.key not in synced_keys

    # 监牢在押门客若在迁移前被俘（快照中 skills 为空列表），归还时自动从 template.initial_skills 补回「伐桂」
    empty_snapshot_guest = Guest.objects.create(manor=manor, template=base_tpl, level=30, status=GuestStatus.IDLE)
    _restore_guest_skills_from_snapshot(empty_snapshot_guest, {"skills": []})
    assert list(empty_snapshot_guest.guest_skills.values_list("skill__key", flat=True)) == [WU_GANG_SKILL_KEY]

    # 详情页展示：4 槽祖父吴刚 + 存量主动技能失效提示
    stale_active_for_detail = Skill.objects.create(
        key="mig0113_old_active", name="历史旧主动", rarity="blue", kind="active"
    )
    old_active_wg = Guest.objects.create(manor=manor, template=base_tpl, level=40, status=GuestStatus.IDLE)
    GuestSkill.objects.create(guest=old_active_wg, skill=axe_skill_obj, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=old_active_wg, skill=stale_active_for_detail, source=GuestSkill.Source.BOOK)

    client.force_login(user)
    resp = client.get(reverse("guests:detail", kwargs={"pk": full_slot_wugang.pk}))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "门客技能（4/4）" in html
    assert "伐桂" in html
    assert 'disabled title="不可遗忘"' in html

    resp_old = client.get(reverse("guests:detail", kwargs={"pk": old_active_wg.pk}))
    assert resp_old.status_code == 200
    assert "受「伐桂」影响已失效，可遗忘" in resp_old.content.decode("utf-8")


@pytest.mark.django_db
def test_v2_bootstrap_wugang_grants_axe_cleave_and_blocks_active_skills():
    from datetime import UTC, datetime

    from gameplay.services.virtual_player_core.bootstrap_assets import EMPTY_PAYLOAD_DIGEST, _guest_targets
    from gameplay.services.virtual_player_core.bootstrap_catalog import (
        BootstrapCatalog,
        GuestCatalogEntry,
        SkillCatalogEntry,
    )
    from gameplay.services.virtual_player_core.bootstrap_materializer import (
        BootstrapMaterializationError,
        _materialize_guests,
    )
    from gameplay.services.virtual_player_core.config import load_virtual_player_config
    from gameplay.services.virtual_player_core.projection import BootstrapGuestTarget
    from gameplay.services.virtual_player_core.random_context import RandomContext

    axe_skill, _ = Skill.objects.update_or_create(
        key=WU_GANG_SKILL_KEY,
        defaults={"name": "伐桂", "rarity": "purple", "kind": "passive"},
    )
    active_book_skill, _ = Skill.objects.update_or_create(
        key="v2_boot_active_skill",
        defaults={"name": "测试主动书", "rarity": "green", "kind": "active"},
    )
    passive_book_skill, _ = Skill.objects.update_or_create(
        key="iron_wall_heart",
        defaults={"name": "铁壁心法", "rarity": "green", "kind": "passive"},
    )
    wg_tpl, _ = GuestTemplate.objects.update_or_create(
        key=WU_GANG_TEMPLATE_KEY,
        defaults={
            "name": "吴刚",
            "rarity": GuestRarity.PURPLE,
            "archetype": "military",
            "base_hp": 1200,
            "base_attack": 95,
            "base_intellect": 40,
            "base_defense": 90,
            "base_agility": 55,
            "base_luck": 50,
            "default_gender": "male",
            "default_morality": 70,
            "recruitable": True,
        },
    )
    wg_tpl.initial_skills.set([axe_skill])

    catalog = BootstrapCatalog(
        buildings=(),
        technologies=(),
        guests=(
            GuestCatalogEntry(
                key=WU_GANG_TEMPLATE_KEY,
                rarity="purple",
                archetype="military",
                recruitable=True,
                is_hermit=False,
                base_hp=1200,
                base_attack=95,
                base_intellect=40,
                base_defense=90,
                base_agility=55,
                base_luck=50,
                default_gender="male",
                default_morality=70,
                initial_skill_keys=(WU_GANG_SKILL_KEY,),
                recruitment_weight=10,
            ),
        ),
        gear=(),
        skills=(
            SkillCatalogEntry(
                key=passive_book_skill.key,
                kind="passive",
                rarity="green",
                required_level=1,
                required_force=0,
                required_intellect=0,
                required_defense=0,
                required_agility=0,
            ),
            SkillCatalogEntry(
                key=active_book_skill.key,
                kind="active",
                rarity="green",
                required_level=1,
                required_force=0,
                required_intellect=0,
                required_defense=0,
                required_agility=0,
            ),
        ),
        troops=(),
        inventory=(),
        digest=EMPTY_PAYLOAD_DIGEST,
    )
    plan = SimpleNamespace(
        preferred_guest_archetypes=("military",),
        preferred_gear_stats=(),
        preferred_skill_kinds=("active", "passive"),
    )
    targets = _guest_targets(
        context=RandomContext(1, 20261209, 1, 1, 2, 0),
        plan=plan,
        catalog=catalog,
        guest_count=1,
        max_guest_level=45,
        growth_stage=6,
        prestige_band="senior",
        historical_age_days=30,
        target_arena_power=100000,
        config=load_virtual_player_config(),
    )
    assert len(targets) == 1
    assert targets[0].skill_keys == (WU_GANG_SKILL_KEY, passive_book_skill.key)
    assert active_book_skill.key not in targets[0].skill_keys

    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user(username="v2_boot_wugang_user", password="p")
    manor = ensure_manor(user)
    now = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
    v2_raw_config = load_virtual_player_config()
    assets = SimpleNamespace(guests=targets)
    guests, _gear, skill_rows = _materialize_guests(
        manor=manor,
        context=RandomContext(1, 20261209, 1, 1, 2, 0),
        assets=assets,  # type: ignore[arg-type]
        catalog=catalog,
        config=v2_raw_config,
        account_created_at=now,
        now=now,
        growth_stage=6,
        prestige_band="senior",
    )
    assert len(guests) == 1
    assert {(row.skill.key, row.source) for row in skill_rows} == {
        (WU_GANG_SKILL_KEY, GuestSkill.Source.TEMPLATE),
        (passive_book_skill.key, GuestSkill.Source.BOOK),
    }

    # 紧预算下：吴刚的不可裁剪基线战力（含 45 级升级成长与「伐桂」）必须严格纳入预算计算，不超 target_arena_power
    from gameplay.services.virtual_player_core.bootstrap_assets import (
        _simulate_leveled_bootstrap_guest,
        _simulated_guest_arena_power,
        guest_seed_attributes,
    )

    wg_entry = catalog.guests[0]
    tight_ctx = RandomContext(1, 20261209, 1, 1, 2, 0)
    seed_attr = guest_seed_attributes(tight_ctx, ordinal=1, template=wg_entry)
    sim_wg = _simulate_leveled_bootstrap_guest(
        context=tight_ctx,
        ordinal=1,
        template=wg_entry,
        seed=seed_attr,
        level=45,
    )
    tight_budget = _simulated_guest_arena_power(wg_entry, sim_wg, skill_keys=(WU_GANG_SKILL_KEY,))
    tight_targets = _guest_targets(
        context=RandomContext(1, 20261209, 1, 1, 2, 0),
        plan=plan,
        catalog=catalog,
        guest_count=1,
        max_guest_level=45,
        growth_stage=6,
        prestige_band="senior",
        historical_age_days=30,
        target_arena_power=tight_budget,
        config=v2_raw_config,
    )
    assert tight_targets[0].skill_keys == (WU_GANG_SKILL_KEY,)
    assert (
        _simulated_guest_arena_power(
            wg_entry,
            _simulate_leveled_bootstrap_guest(
                context=tight_ctx,
                ordinal=1,
                template=wg_entry,
                seed=seed_attr,
                level=tight_targets[0].level,
            ),
            skill_keys=tight_targets[0].skill_keys,
        )
        <= tight_budget
    )
    from gameplay.services.virtual_player_core.bootstrap_assets import BootstrapAssetPlanningError

    with pytest.raises(BootstrapAssetPlanningError, match="exceeds the bootstrap arena cap"):
        _guest_targets(
            context=RandomContext(1, 20261209, 1, 1, 2, 0),
            plan=plan,
            catalog=catalog,
            guest_count=1,
            max_guest_level=45,
            growth_stage=6,
            prestige_band="senior",
            historical_age_days=30,
            target_arena_power=tight_budget - 1,
            config=v2_raw_config,
        )

    # 若伪造计划缺少「伐桂」，materializer 也必须拒绝写入
    missing_axe_target = BootstrapGuestTarget(
        ordinal=1,
        template_key=WU_GANG_TEMPLATE_KEY,
        level=45,
        investment_tier="core",
        gear_template_keys=(),
        skill_keys=(passive_book_skill.key,),
        created_day_offset=0,
        gear_acquired_day_offsets=(),
        skill_learned_day_offsets=(0,),
    )
    manor3 = ensure_manor(get_user_model().objects.create_user(username="v2_boot_wugang_user3", password="p"))
    with pytest.raises(BootstrapMaterializationError, match="missing mandatory initial skill"):
        _materialize_guests(
            manor=manor3,
            context=RandomContext(1, 20261209, 1, 1, 2, 0),
            assets=SimpleNamespace(guests=(missing_axe_target,)),  # type: ignore[arg-type]
            catalog=catalog,
            config=v2_raw_config,
            account_created_at=now,
            now=now,
            growth_stage=6,
            prestige_band="senior",
        )

    # 若伪造计划强行塞入主动技能，materializer 必须拒绝写入
    bad_target = BootstrapGuestTarget(
        ordinal=1,
        template_key=WU_GANG_TEMPLATE_KEY,
        level=45,
        investment_tier="core",
        gear_template_keys=(),
        skill_keys=(WU_GANG_SKILL_KEY, active_book_skill.key),
        created_day_offset=0,
        gear_acquired_day_offsets=(),
        skill_learned_day_offsets=(0, 1),
    )
    bad_assets = SimpleNamespace(guests=(bad_target,))
    manor2 = ensure_manor(get_user_model().objects.create_user(username="v2_boot_wugang_user2", password="p"))
    with pytest.raises(BootstrapMaterializationError, match="cannot learn active skills"):
        _materialize_guests(
            manor=manor2,
            context=RandomContext(1, 20261209, 1, 1, 2, 0),
            assets=bad_assets,  # type: ignore[arg-type]
            catalog=catalog,
            config=v2_raw_config,
            account_created_at=now,
            now=now,
            growth_stage=6,
            prestige_band="senior",
        )
