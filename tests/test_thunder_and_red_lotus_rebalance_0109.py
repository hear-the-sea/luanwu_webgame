"""《雷动九天》定位微调与《红莲之舞》武敏化重做（guests/0109）回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from battle.utils.battle_calculator import calculate_skill_bonus
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import ItemTemplate
from gameplay.services.arena.ladder_virtual import _classify_skill_affinity
from guests.models import Skill

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0109 = import_module("guests.migrations.0109_rebalance_thunder_and_red_lotus_skills")


def _load_yaml_by_key(filename: str, root_key: str) -> dict[str, dict]:
    payload = (
        load_item_templates_payload(DATA / filename)
        if filename == "item_templates.yaml"
        else yaml.safe_load((DATA / filename).read_text(encoding="utf-8"))
    )
    return {entry["key"]: entry for entry in payload[root_key]}


def _combatant(*, force: float, intellect: float, defense: float = 200, agility: float = 150, luck: float = 100):
    return SimpleNamespace(
        kind="guest",
        force_attr=force,
        intellect_attr=intellect,
        defense=defense,
        agility=agility,
        luck=luck,
    )


def test_thunder_nine_heavens_and_red_lotus_dance_yaml_curves_and_roles():
    skills = _load_yaml_by_key("guest_skills.yaml", "skills")
    items = _load_yaml_by_key("item_templates.yaml", "items")

    soul_erode = skills["soul_erode"]
    thunder = skills["thunder_nine_heavens"]
    tangseng = skills["tangseng_sermon"]
    red_lotus = skills["red_lotus_dance"]
    fatal_sword = skills["fatal_chain_sword"]

    # 1. 雷动九天定位：门槛与伤害均稳定高于销魂蚀骨、略低于唐僧说禅
    assert soul_erode["required_level"] < thunder["required_level"] < tangseng["required_level"]
    assert soul_erode["required_intellect"] < thunder["required_intellect"] < tangseng["required_intellect"]

    enemies = (
        _combatant(force=200, intellect=250, defense=250, agility=200),
        _combatant(force=300, intellect=120, defense=600, agility=150),
        _combatant(force=100, intellect=500, defense=180, agility=220),
    )
    civils = (
        _combatant(force=50, intellect=260, agility=120, luck=90),
        _combatant(force=75, intellect=450, agility=160, luck=130),
        _combatant(force=110, intellect=750, agility=220, luck=180),
        _combatant(force=110, intellect=700, agility=320, luck=120),
    )
    for actor in civils:
        for target in enemies:
            d_soul = calculate_skill_bonus(soul_erode, actor, target)
            d_thunder = calculate_skill_bonus(thunder, actor, target)
            d_tangseng = calculate_skill_bonus(tangseng, actor, target)
            assert d_soul < d_thunder < d_tangseng
            # 确认处于“强于销魂、略弱于唐僧”的上半区间（65%~92%）
            ratio = (d_thunder - d_soul) / (d_tangseng - d_soul)
            assert 0.65 <= ratio <= 0.92

    # 2. 红莲之舞：武系（仅武力与敏捷加成，无智力需求/加成），同练度强度对标销魂蚀骨且低于夺命连环剑
    assert red_lotus["rarity"] == "blue"
    assert red_lotus["required_level"] == 32
    assert red_lotus["required_force"] == 160
    assert red_lotus.get("required_intellect", 0) == 0
    assert red_lotus["required_agility"] == 100
    assert set(red_lotus["damage_formula"]["ally"]) == {"force", "agility"}
    assert "武力" in red_lotus["description"] and "敏捷" in red_lotus["description"]
    assert "武力" in items["book_red_lotus_dance"]["description"]

    balanced_enemy = _combatant(force=200, intellect=250, defense=250, agility=200)
    civil_mid = _combatant(force=75, intellect=450, agility=150, luck=120)
    military_std = _combatant(force=420, intellect=75, agility=180, luck=120)
    military_agi = _combatant(force=340, intellect=75, agility=260, luck=120)
    d_soul_mid = calculate_skill_bonus(soul_erode, civil_mid, balanced_enemy)
    for mil_actor in (military_std, military_agi):
        d_lotus = calculate_skill_bonus(red_lotus, mil_actor, balanced_enemy)
        d_fatal = calculate_skill_bonus(fatal_sword, mil_actor, balanced_enemy)
        assert abs(d_lotus - d_soul_mid) / d_soul_mid <= 0.05
        assert d_lotus < d_fatal


@pytest.mark.django_db
def test_migration_0109_syncs_and_reverts_skills_and_book_description():
    skills_yaml = _load_yaml_by_key("guest_skills.yaml", "skills")
    items_yaml = _load_yaml_by_key("item_templates.yaml", "items")
    schema = SimpleNamespace(connection=connection)

    for key in ("thunder_nine_heavens", "red_lotus_dance"):
        entry = skills_yaml[key]
        Skill.objects.update_or_create(
            key=key,
            defaults={
                "name": entry["name"],
                "rarity": entry["rarity"],
                "description": entry["description"],
                "kind": entry["kind"],
                "damage_formula": deepcopy(entry["damage_formula"]),
                "required_level": entry.get("required_level", 0),
                "required_force": entry.get("required_force", 0),
                "required_intellect": entry.get("required_intellect", 0),
                "required_agility": entry.get("required_agility", 0),
                "targets": entry.get("targets", 1),
            },
        )
    book_defaults = _build_item_defaults(items_yaml["book_red_lotus_dance"])
    preserved_image = "items/preserved_0109_red_lotus.webp"
    book_defaults["image"] = preserved_image
    ItemTemplate.objects.update_or_create(key="book_red_lotus_dance", defaults=book_defaults)

    # 先回滚到 0108 旧状态
    migration_0109.revert_rebalanced_skills(apps, schema)
    old_lotus = Skill.objects.get(key="red_lotus_dance")
    old_thunder = Skill.objects.get(key="thunder_nine_heavens")
    assert _classify_skill_affinity(old_lotus) == "civil"
    assert old_lotus.required_force == 0 and old_lotus.required_intellect == 205
    assert old_thunder.damage_formula["ally"]["intellect"] == 10.0

    # 连续正向执行两次，验证幂等、与 YAML 一致且红莲之舞自动识别为武系
    for _ in range(2):
        migration_0109.apply_rebalanced_skills(apps, schema)

    new_lotus = Skill.objects.get(key="red_lotus_dance")
    new_thunder = Skill.objects.get(key="thunder_nine_heavens")
    book = ItemTemplate.objects.get(key="book_red_lotus_dance")

    assert _classify_skill_affinity(new_lotus) == "military"
    assert _classify_skill_affinity(new_thunder) == "civil"
    assert new_lotus.damage_formula == skills_yaml["red_lotus_dance"]["damage_formula"]
    assert new_lotus.required_force == 160 and new_lotus.required_intellect == 0 and new_lotus.required_agility == 100
    assert new_thunder.damage_formula == skills_yaml["thunder_nine_heavens"]["damage_formula"]
    assert new_thunder.required_level == 38 and new_thunder.required_intellect == 220
    assert book.description == items_yaml["book_red_lotus_dance"]["description"]
    assert book.image.name == preserved_image

    # 再次回滚确认完整还原
    migration_0109.revert_rebalanced_skills(apps, schema)
    new_lotus.refresh_from_db()
    new_thunder.refresh_from_db()
    book.refresh_from_db()
    assert new_lotus.damage_formula == migration_0109.SKILL_UPDATES["red_lotus_dance"]["prev"]["damage_formula"]
    assert new_thunder.damage_formula == migration_0109.SKILL_UPDATES["thunder_nine_heavens"]["prev"]["damage_formula"]
    assert book.description == migration_0109.BOOK_DESCRIPTION_UPDATES["book_red_lotus_dance"][0]
    assert book.image.name == preserved_image
