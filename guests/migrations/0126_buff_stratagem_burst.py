"""按方案 A 加强「奇策突袭」（stratagem_burst）眩晕概率与伤害公式。"""

from __future__ import annotations

from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "stratagem_burst"

PREVIOUS_STATUS_PROBABILITY = 0.3
PREVIOUS_FORMULA: dict[str, Any] = {
    "base": 490,
    "ally": {
        "force": 0.77,
        "intellect": 7.2,
        "agility": 0.24,
    },
    "enemy": {
        "defense": 0.35,
        "intellect": 0.5,
    },
}

NEW_STATUS_PROBABILITY = 0.45
NEW_FORMULA: dict[str, Any] = {
    "base": 700,
    "ally": {
        "force": 0.77,
        "intellect": 8.0,
        "agility": 0.24,
    },
    "enemy": {
        "defense": 0.3,
        "intellect": 0.35,
    },
}


def _apply_skill_tuning(
    apps: Any,
    schema_editor: Any,
    *,
    status_probability: float,
    formula: dict[str, Any],
) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        Skill.objects.using(database).filter(key=SKILL_KEY).update(
            status_probability=status_probability,
            damage_formula=formula,
        )
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_buff(apps: Any, schema_editor: Any) -> None:
    _apply_skill_tuning(
        apps,
        schema_editor,
        status_probability=NEW_STATUS_PROBABILITY,
        formula=NEW_FORMULA,
    )


def revert_buff(apps: Any, schema_editor: Any) -> None:
    _apply_skill_tuning(
        apps,
        schema_editor,
        status_probability=PREVIOUS_STATUS_PROBABILITY,
        formula=PREVIOUS_FORMULA,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0125_nerf_nie_xiaoqian_bailing_damage"),
    ]

    operations = [
        migrations.RunPython(
            apply_buff,
            revert_buff,
            atomic=True,
        ),
    ]
