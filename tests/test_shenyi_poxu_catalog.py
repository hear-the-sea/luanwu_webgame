import importlib
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core.game_data.item_catalog import load_item_templates_payload

migration = importlib.import_module("gameplay.migrations.0199_shenyi_poxu_skill_book")
ROOT = Path(__file__).resolve().parents[1]


def test_shenyi_poxu_config_has_balanced_single_target_formula_and_learning_gates():
    skills = yaml.safe_load((ROOT / "data/guest_skills.yaml").read_text())["skills"]
    matches = [row for row in skills if row["key"] == migration.SKILL_KEY]
    assert len(matches) == 1
    row = matches[0]
    assert row["name"] == "神意破虚"
    for field, value in row.items():
        if field not in {"key", "damage_formula"}:
            assert migration.SKILL_DEFAULTS[field] == value
    assert row["kind"] == "active"
    assert row["rarity"] == "purple"
    assert row["targets"] == 1
    assert row["required_level"] == 80
    assert row["required_force"] == row["required_intellect"] == 400
    assert row["damage_formula"] == {
        "base": 3500,
        "ally_min": {"stats": ["force", "intellect"], "coefficient": 24},
    }


def test_shenyi_poxu_book_matches_snapshot_and_has_only_requested_sources():
    polish_376 = importlib.import_module("gameplay.migrations.0376_polish_item_descriptions")
    rows = load_item_templates_payload((ROOT / "data/item_templates.yaml"))["items"]
    matches = [row for row in rows if row["key"] == migration.BOOK_KEY]
    assert len(matches) == 1
    row = matches[0]
    expected_book = {"key": migration.BOOK_KEY, "image": "skill3.png", **migration.BOOK_DEFAULTS}
    if migration.BOOK_KEY in polish_376.ITEM_DESCRIPTION_UPDATES:
        expected_book["description"] = polish_376.ITEM_DESCRIPTION_UPDATES[migration.BOOK_KEY][1]
    # YAML catalog unified "秘笈" -> "秘术" while historical migrations 0199/0376 remain immutable.
    expected_book["name"] = expected_book["name"].replace("秘笈", "秘术")
    expected_book["description"] = expected_book["description"].replace("秘笈", "秘术")
    for field, expected in expected_book.items():
        assert row[field] == expected
    sources = {
        other["key"]
        for other in rows
        if other["key"] != migration.BOOK_KEY and migration.BOOK_KEY in repr(other.get("effect_payload", {}))
    }
    assert sources == {
        "mission_chest_v3_kunlun_fengtian_tan",
    }


@pytest.mark.django_db
def test_shenyi_poxu_migration_updates_in_place_and_reuses_existing_media():
    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate
    from guests.models import Skill

    ItemTemplate.objects.create(key="book_brahma_true_fire", name="reference", image="items/existing_skill3.webp")
    skill, _ = Skill.objects.update_or_create(key=migration.SKILL_KEY, defaults={"name": "old", "required_force": 1})
    book, _ = ItemTemplate.objects.update_or_create(
        key=migration.BOOK_KEY, defaults={"name": "old", "image": "items/old.webp"}
    )
    unrelated = ItemTemplate.objects.create(key="shenyi_unrelated", name="untouched", effect_payload={"x": 1})
    migration.add_shenyi_poxu(apps, SimpleNamespace(connection=connection))
    migration.add_shenyi_poxu(apps, SimpleNamespace(connection=connection))
    skill.refresh_from_db()
    book.refresh_from_db()
    assert Skill.objects.filter(key=migration.SKILL_KEY).count() == 1
    assert ItemTemplate.objects.filter(key=migration.BOOK_KEY).count() == 1
    for field, value in migration.SKILL_DEFAULTS.items():
        assert getattr(skill, field) == value
    for field, value in migration.BOOK_DEFAULTS.items():
        assert getattr(book, field) == value
    assert book.image.name == "items/existing_skill3.webp"
    unrelated.refresh_from_db()
    assert unrelated.effect_payload == {"x": 1}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "force,intellect,level,allowed",
    [
        (400, 400, 80, True),
        (399, 400, 80, False),
        (400, 399, 80, False),
        (400, 400, 79, False),
    ],
)
def test_shenyi_poxu_learning_consumes_one_book_only_after_requirements_pass(
    django_user_model,
    force,
    intellect,
    level,
    allowed,
):
    from core.exceptions import GuestNotRequirementError
    from gameplay.models import InventoryItem, ItemTemplate
    from guests.models import GuestSkill, Skill
    from guests.services.skills import learn_guest_skill
    from tests.test_equipment_template_sync import _create_guest

    manor, guest = _create_guest(django_user_model, f"shenyi_{force}_{intellect}_{level}")
    guest.force, guest.intellect, guest.level = force, intellect, level
    guest.save(update_fields=["force", "intellect", "level"])
    skill, _ = Skill.objects.update_or_create(key=migration.SKILL_KEY, defaults=deepcopy(migration.SKILL_DEFAULTS))
    book, _ = ItemTemplate.objects.update_or_create(key=migration.BOOK_KEY, defaults=deepcopy(migration.BOOK_DEFAULTS))
    inventory = InventoryItem.objects.create(manor=manor, template=book, quantity=2)
    if allowed:
        learned = learn_guest_skill(guest, skill, inventory)
        assert learned.source == GuestSkill.Source.BOOK
        assert learned.skill_id == skill.pk
    else:
        with pytest.raises(GuestNotRequirementError):
            learn_guest_skill(guest, skill, inventory)
        assert not GuestSkill.objects.filter(guest=guest, skill=skill).exists()
    inventory.refresh_from_db()
    assert inventory.quantity == (1 if allowed else 2)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "naked_force,naked_intellect,allowed",
    [
        (280, 280, True),
        (279, 280, False),
        (280, 279, False),
    ],
)
def test_shenyi_poxu_retains_purple_book_non_equipment_70_percent_gate(
    django_user_model,
    naked_force,
    naked_intellect,
    allowed,
):
    from core.exceptions import GuestNotRequirementError
    from gameplay.models import InventoryItem, ItemTemplate
    from guests.models import GearItem, GearTemplate, GuestSkill, Skill
    from guests.services.skills import learn_guest_skill
    from tests.test_equipment_template_sync import _create_guest

    manor, guest = _create_guest(django_user_model, f"shenyi_naked_{naked_force}_{naked_intellect}")
    guest.force = guest.intellect = 400
    guest.level = 80
    guest.save(update_fields=["force", "intellect", "level"])
    equipment = GearTemplate.objects.create(
        key="shenyi_gate_gear",
        name="学习门槛测试装备",
        slot="weapon",
        extra_stats={"force": 400 - naked_force, "intellect": 400 - naked_intellect},
    )
    GearItem.objects.create(manor=manor, guest=guest, template=equipment)
    skill, _ = Skill.objects.update_or_create(key=migration.SKILL_KEY, defaults=deepcopy(migration.SKILL_DEFAULTS))
    book, _ = ItemTemplate.objects.update_or_create(key=migration.BOOK_KEY, defaults=deepcopy(migration.BOOK_DEFAULTS))
    inventory = InventoryItem.objects.create(manor=manor, template=book, quantity=2)
    if allowed:
        assert learn_guest_skill(guest, skill, inventory).source == GuestSkill.Source.BOOK
    else:
        with pytest.raises(GuestNotRequirementError):
            learn_guest_skill(guest, skill, inventory)
        assert not GuestSkill.objects.filter(guest=guest, skill=skill).exists()
    inventory.refresh_from_db()
    assert inventory.quantity == (1 if allowed else 2)


@pytest.mark.django_db
def test_0103_skill_rebalance_migration_matches_yaml_and_syncs_all_six_skills():
    from django.apps import apps
    from django.db import connection

    from guests.models import Skill

    rebalance_103 = importlib.import_module("guests.migrations.0103_shenyi_poxu_formula_rebalance")
    yaml_skills = {row["key"]: row for row in yaml.safe_load((ROOT / "data/guest_skills.yaml").read_text())["skills"]}

    for key, updates in rebalance_103.SKILL_FIELD_UPDATES.items():
        row = yaml_skills[key]
        if key != rebalance_103.SKILL_KEY:
            for field, expected in updates.items():
                assert row[field] == expected, (key, field)
        else:
            assert row["damage_formula"] == {
                "base": 3500,
                "ally_min": {"stats": ["force", "intellect"], "coefficient": 24},
            }
        Skill.objects.update_or_create(
            key=key,
            defaults={
                "name": row["name"],
                "kind": row.get("kind", "active"),
                "rarity": row["rarity"],
                "damage_formula": {"base": 1},
                "passive_config": {},
                "required_level": 1,
                "required_force": 1,
                "required_agility": 1,
            },
        )

    rebalance_103.update_shenyi_poxu_formula(apps, SimpleNamespace(connection=connection))
    rebalance_103.update_shenyi_poxu_formula(apps, SimpleNamespace(connection=connection))

    for key, updates in rebalance_103.SKILL_FIELD_UPDATES.items():
        skill = Skill.objects.get(key=key)
        for field, expected in updates.items():
            assert getattr(skill, field) == expected, (key, field)
