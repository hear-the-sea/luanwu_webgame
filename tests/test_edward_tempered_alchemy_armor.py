from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.conf import settings
from django.db import connection

from battle.combatants_pkg.core import Combatant
from battle.simulation.damage_application import _apply_unit_damage
from battle.support_effects import get_edward_tempered_alchemy_armor_cap_ratio
from core.exceptions import GuestError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.constants import (
    EDWARD_ARMOR_BLUE_CAP_RATIO,
    EDWARD_ARMOR_BLUE_SKILL_KEY,
    EDWARD_ARMOR_PURPLE_CAP_RATIO,
    EDWARD_ARMOR_PURPLE_SKILL_KEY,
    EDWARD_BLUE_TEMPLATE_KEY,
    EDWARD_PURPLE_TEMPLATE_KEY,
)
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

migration_0133 = importlib.import_module("guests.migrations.0133_edward_tempered_alchemy_armor_skills")


def _load_yaml(relative_path: str) -> dict:
    path = Path(settings.BASE_DIR) / "data" / relative_path
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _make_unit(
    *,
    name: str,
    kind: str = "guest",
    hp: int = 10000,
    max_hp: int = 10000,
    skills: list[dict] | None = None,
) -> Combatant:
    return Combatant(
        side="defender",
        name=name,
        kind=kind,
        rarity="purple",
        luck=50,
        troop_strength=100 if kind == "troop" else 0,
        template_key=name,
        guest_id=1 if kind == "guest" else None,
        combatant_slot=1,
        attack=1000,
        defense=100,
        agility=100,
        hp=hp,
        max_hp=max_hp,
        priority=0,
        skills=list(skills or []),
    )


def test_edward_armor_yaml_and_unforgettable_contract():
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    blue_skill = skills[EDWARD_ARMOR_BLUE_SKILL_KEY]
    purple_skill = skills[EDWARD_ARMOR_PURPLE_SKILL_KEY]

    assert blue_skill["name"] == "钢化炼甲"
    assert blue_skill["rarity"] == "blue"
    assert blue_skill["kind"] == "passive"
    assert purple_skill["name"] == "钢化炼甲"
    assert purple_skill["rarity"] == "purple"
    assert purple_skill["kind"] == "passive"

    heroes = _load_yaml("guests/original.yaml")["heroes"]
    blue_heroes = {row["key"]: row for row in heroes["blue"]}
    purple_heroes = {row["key"]: row for row in heroes["purple"]}
    assert blue_heroes[EDWARD_BLUE_TEMPLATE_KEY]["skills"] == [EDWARD_ARMOR_BLUE_SKILL_KEY]
    assert purple_heroes[EDWARD_PURPLE_TEMPLATE_KEY]["skills"] == [EDWARD_ARMOR_PURPLE_SKILL_KEY]
    assert is_unforgettable_skill(EDWARD_ARMOR_BLUE_SKILL_KEY) is True
    assert is_unforgettable_skill(EDWARD_ARMOR_PURPLE_SKILL_KEY) is True


def test_edward_tempered_alchemy_armor_caps_damage_and_emits_event():
    purple_skill = {"key": EDWARD_ARMOR_PURPLE_SKILL_KEY, "name": "钢化炼甲", "kind": "passive"}
    blue_skill = {"key": EDWARD_ARMOR_BLUE_SKILL_KEY, "name": "钢化炼甲", "kind": "passive"}

    ed_purple = _make_unit(name="紫爱德华", hp=10000, max_hp=10000, skills=[purple_skill])
    assert get_edward_tempered_alchemy_armor_cap_ratio(ed_purple) == pytest.approx(EDWARD_ARMOR_PURPLE_CAP_RATIO)
    assert get_edward_tempered_alchemy_armor_cap_ratio(ed_purple, battle_engine_version="14") is None

    # 未超 40% 不触发事件
    small = _apply_unit_damage(ed_purple, 3999, lambda _u: 100)
    assert small.applied_damage == 3999
    assert small.reaction_passive_events == ()

    # 重置满血，连续两次 9000 核弹都应封顶 4000（不限次数）
    ed_purple.hp = 10000
    hit1 = _apply_unit_damage(ed_purple, 9000, lambda _u: 100)
    assert hit1.raw_damage == 4000
    assert hit1.applied_damage == 4000
    assert hit1.hp_after == 6000
    assert len(hit1.reaction_passive_events) == 1
    assert hit1.reaction_passive_events[0]["effect"] == "钢化炼甲"
    assert "40%" in hit1.reaction_passive_events[0]["message"]
    assert hit1.reaction_passive_events[0]["unit_state"]["current"] == 6000

    hit2 = _apply_unit_damage(ed_purple, 9000, lambda _u: 100)
    assert hit2.applied_damage == 4000
    assert hit2.hp_after == 2000
    assert len(hit2.reaction_passive_events) == 1

    # 蓝版封顶 45%
    ed_blue = _make_unit(name="蓝爱德华", hp=10000, max_hp=10000, skills=[blue_skill])
    assert get_edward_tempered_alchemy_armor_cap_ratio(ed_blue) == pytest.approx(EDWARD_ARMOR_BLUE_CAP_RATIO)
    blue_hit = _apply_unit_damage(ed_blue, 8000, lambda _u: 100)
    assert blue_hit.raw_damage == 4500
    assert blue_hit.applied_damage == 4500
    assert blue_hit.hp_after == 5500
    assert "45%" in blue_hit.reaction_passive_events[0]["message"]

    # 残血不足 40% 时仍会正常阵亡，且不误报挡血事件
    ed_purple.hp = 3500
    lethal = _apply_unit_damage(ed_purple, 8000, lambda _u: 100)
    assert lethal.raw_damage == 4000
    assert lethal.applied_damage == 3500
    assert lethal.defeated is True
    assert lethal.reaction_passive_events == ()

    # 历史版本 14 不触发封顶
    ed_legacy = _make_unit(name="旧版爱德华", hp=10000, max_hp=10000, skills=[purple_skill])
    legacy_hit = _apply_unit_damage(ed_legacy, 8000, lambda _u: 100, battle_engine_version="14")
    assert legacy_hit.applied_damage == 8000
    assert legacy_hit.reaction_passive_events == ()

    # 护院不生效
    troop = _make_unit(name="护院", kind="troop", hp=10000, max_hp=10000, skills=[purple_skill])
    troop_hit = _apply_unit_damage(troop, 8000, lambda _u: 100)
    assert troop_hit.applied_damage == 8000


def test_edward_armor_caps_before_diaochan_biyue_lethal_check():
    purple_skill = {"key": EDWARD_ARMOR_PURPLE_SKILL_KEY, "name": "钢化炼甲", "kind": "passive"}
    biyue_skill = {"key": "diaochan_biyue", "name": "闭月", "kind": "passive"}
    ally = _make_unit(name="队友", hp=10000, max_hp=10000)
    combo = _make_unit(name="混合测试", hp=10000, max_hp=10000, skills=[purple_skill, biyue_skill])

    hit = _apply_unit_damage(combo, 12000, lambda _u: 100, unit_team=[combo, ally])
    assert hit.applied_damage == 4000
    assert hit.hp_after == 6000
    assert hit.defeated is False
    assert not combo.battle_state.get("_diaochan_biyue_used")
    assert [ev["effect"] for ev in hit.reaction_passive_events] == ["钢化炼甲"]


@pytest.mark.django_db
def test_migration_0133_idempotent_unforgettable_and_rebirth_keeps_edward_armor(django_user_model):
    user = django_user_model.objects.create_user(username="edward_mig_user", password="pass123")
    manor = ensure_manor(user)

    blue_tpl, _ = GuestTemplate.objects.update_or_create(
        key=EDWARD_BLUE_TEMPLATE_KEY,
        defaults={"name": "爱德华", "rarity": GuestRarity.BLUE, "archetype": "military", "recruitable": False},
    )
    purple_tpl, _ = GuestTemplate.objects.update_or_create(
        key=EDWARD_PURPLE_TEMPLATE_KEY,
        defaults={"name": "爱德华", "rarity": GuestRarity.PURPLE, "archetype": "military", "recruitable": False},
    )
    purple_conv_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{purple_tpl.pk}",
        defaults={"name": "爱德华", "rarity": GuestRarity.ORANGE, "archetype": "military"},
    )
    unrelated_conv_tpl, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{purple_tpl.pk + 9999}",
        defaults={"name": "其他门客", "rarity": GuestRarity.ORANGE, "archetype": "military"},
    )
    existing_books = [
        Skill.objects.create(key=f"mig0133_book_{i}", name=f"存量书{i}", rarity="purple", kind="active")
        for i in range(1, 4)
    ]

    full_slot_blue = Guest.objects.create(manor=manor, template=blue_tpl, level=40, status=GuestStatus.IDLE)
    full_slot_purple = Guest.objects.create(manor=manor, template=purple_tpl, level=60, status=GuestStatus.IDLE)
    for guest in (full_slot_blue, full_slot_purple):
        for skill in existing_books:
            GuestSkill.objects.create(guest=guest, skill=skill, source=GuestSkill.Source.BOOK)
    orange_edward = Guest.objects.create(manor=manor, template=purple_conv_tpl, level=60, status=GuestStatus.IDLE)
    unrelated_guest = Guest.objects.create(manor=manor, template=unrelated_conv_tpl, level=60, status=GuestStatus.IDLE)

    schema_editor = SimpleNamespace(connection=connection)
    migration_0133.apply_edward_tempered_alchemy_armor_skills(apps, schema_editor)
    # 二次执行严格幂等
    migration_0133.apply_edward_tempered_alchemy_armor_skills(apps, schema_editor)

    assert list(blue_tpl.initial_skills.values_list("key", flat=True)) == [EDWARD_ARMOR_BLUE_SKILL_KEY]
    assert list(purple_tpl.initial_skills.values_list("key", flat=True)) == [EDWARD_ARMOR_PURPLE_SKILL_KEY]
    assert list(purple_conv_tpl.initial_skills.values_list("key", flat=True)) == [EDWARD_ARMOR_PURPLE_SKILL_KEY]
    assert list(unrelated_conv_tpl.initial_skills.values_list("key", flat=True)) == []

    assert set(full_slot_blue.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0133_book_1",
        "mig0133_book_2",
        "mig0133_book_3",
        EDWARD_ARMOR_BLUE_SKILL_KEY,
    }
    assert set(full_slot_purple.guest_skills.values_list("skill__key", flat=True)) == {
        "mig0133_book_1",
        "mig0133_book_2",
        "mig0133_book_3",
        EDWARD_ARMOR_PURPLE_SKILL_KEY,
    }
    assert list(orange_edward.guest_skills.values_list("skill__key", flat=True)) == [EDWARD_ARMOR_PURPLE_SKILL_KEY]
    assert list(unrelated_guest.guest_skills.values_list("skill__key", flat=True)) == []

    # 不可遗忘，且重生卡保留对应品质「钢化炼甲」
    purple_gs = full_slot_purple.guest_skills.get(skill__key=EDWARD_ARMOR_PURPLE_SKILL_KEY)
    assert is_unforgettable_skill(purple_gs.skill) is True
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(full_slot_purple, purple_gs.pk)

    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_edward_rebirth_card",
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
    use_guest_rebirth_card(manor, rebirth_item, full_slot_purple.pk)
    assert list(full_slot_purple.guest_skills.values_list("skill__key", flat=True)) == [EDWARD_ARMOR_PURPLE_SKILL_KEY]
