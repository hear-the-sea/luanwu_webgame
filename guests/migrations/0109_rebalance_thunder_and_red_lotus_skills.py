"""调整《雷动九天》伤害定位（强于销魂蚀骨、略弱于唐僧说禅），并将《红莲之舞》改为对标销魂蚀骨的武敏系武技。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_UPDATES: dict[str, dict[str, dict[str, Any]]] = {
    "thunder_nine_heavens": {
        "prev": {
            "damage_formula": {
                "base": 1370,
                "ally": {"force": 0.96, "intellect": 10.0, "agility": 0.96},
                "enemy": {"defense": 0.35, "intellect": 0.2},
            },
            "required_level": 45,
            "required_force": 0,
            "required_intellect": 255,
            "required_agility": 125,
        },
        "new": {
            "damage_formula": {
                "base": 1220,
                "ally": {"force": 0.65, "intellect": 8.9, "agility": 0.8},
                "enemy": {"defense": 0.3, "intellect": 0.2},
            },
            "required_level": 38,
            "required_force": 0,
            "required_intellect": 220,
            "required_agility": 115,
        },
    },
    "red_lotus_dance": {
        "prev": {
            "description": "召唤业火红莲绽放，火焰如舞者般席卷敌阵。",
            "damage_formula": {
                "base": 1140,
                "ally": {"force": 0.58, "intellect": 8.5, "agility": 0.48},
                "enemy": {"defense": 0.25, "intellect": 0.15},
            },
            "required_level": 35,
            "required_force": 0,
            "required_intellect": 205,
            "required_agility": 110,
        },
        "new": {
            "description": "身法疾转如红莲绽放，劲力随快招席卷敌阵，主要依靠武力与敏捷造成伤害。",
            "damage_formula": {
                "base": 660,
                "ally": {"force": 5.4, "agility": 4.6},
                "enemy": {"defense": 0.15, "agility": 0.15},
            },
            "required_level": 32,
            "required_force": 160,
            "required_intellect": 0,
            "required_agility": 100,
        },
    },
}

BOOK_DESCRIPTION_UPDATES: dict[str, tuple[str, str]] = {
    "book_red_lotus_dance": (
        "记载业火红莲召唤之法的珍贵典籍。",
        "记载红莲身法与疾劲武技的珍贵典籍，以武力与敏捷制敌。",
    ),
}


def _save_if_changed(obj: Any, database: str, updates: dict[str, Any]) -> bool:
    changed: list[str] = []
    for field_name, value in updates.items():
        if getattr(obj, field_name) != value:
            setattr(obj, field_name, value)
            changed.append(field_name)
    if changed:
        obj.save(using=database, update_fields=changed)
        return True
    return False


def _sync_skills(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    branch = "prev" if reverse else "new"
    desc_idx = 0 if reverse else 1
    skill_changed = False

    with transaction.atomic(using=database):
        for skill_key, spec in SKILL_UPDATES.items():
            skill = Skill.objects.using(database).filter(key=skill_key).first()
            if skill is not None and _save_if_changed(skill, database, deepcopy(spec[branch])):
                skill_changed = True

        for book_key, descriptions in BOOK_DESCRIPTION_UPDATES.items():
            book = ItemTemplate.objects.using(database).filter(key=book_key).only("id", "description").first()
            if book is not None:
                _save_if_changed(book, database, {"description": descriptions[desc_idx]})

        if skill_changed:
            transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_rebalanced_skills(apps: Any, schema_editor: Any) -> None:
    _sync_skills(apps, schema_editor, reverse=False)


def revert_rebalanced_skills(apps: Any, schema_editor: Any) -> None:
    _sync_skills(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0108_add_retention_cleanup_indexes"),
        ("gameplay", "0331_tangseng_sermon_blue_icon"),
    ]

    operations = [
        migrations.RunPython(apply_rebalanced_skills, revert_rebalanced_skills, atomic=True),
    ]
