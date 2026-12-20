"""小幅下调聂小倩专属技「白绫缚魂」（qn_bailing）伤害公式（约 -20%），保留束缚与隐踪机制。"""

from __future__ import annotations

from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "qn_bailing"

PREVIOUS_FORMULA: dict[str, Any] = {
    "base": 1250,
    "ally": {"intellect": 6.2, "agility": 3.5, "luck": 0.5},
    "enemy": {"defense": 0.2, "intellect": 0.2},
}

NEW_FORMULA: dict[str, Any] = {
    "base": 1000,
    "ally": {"intellect": 5.0, "agility": 2.8, "luck": 0.4},
    "enemy": {"defense": 0.2, "intellect": 0.2},
}


def _apply_formula(apps: Any, schema_editor: Any, formula: dict[str, Any]) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        Skill.objects.using(database).filter(key=SKILL_KEY).update(damage_formula=formula)
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_nerf(apps: Any, schema_editor: Any) -> None:
    _apply_formula(apps, schema_editor, NEW_FORMULA)


def revert_nerf(apps: Any, schema_editor: Any) -> None:
    _apply_formula(apps, schema_editor, PREVIOUS_FORMULA)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0124_update_jintong_and_liang_shanbo_skill_descriptions"),
    ]

    operations = [
        migrations.RunPython(
            apply_nerf,
            revert_nerf,
            atomic=True,
        ),
    ]
