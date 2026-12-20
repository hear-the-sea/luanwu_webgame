"""按方案 1 校准前期文系法术阶梯：唧唧歪歪、太乙生风、天花乱坠。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

PREVIOUS_FORMULAS: dict[str, dict[str, Any]] = {
    "endless_chatter": {
        "base": 985,
        "ally": {"force": 0.2, "intellect": 3.6, "luck": 0.48},
        "enemy": {"defense": 0.15, "intellect": 0.15},
    },
    "taiyi_wind": {
        "base": 600,
        "ally": {"force": 0.53, "intellect": 5.05, "agility": 0.6},
        "enemy": {"defense": 0.3, "intellect": 0.15},
    },
    "flower_rain": {
        "base": 505,
        "ally": {"force": 0.34, "intellect": 5.75, "luck": 0.72},
        "enemy": {"defense": 0.25, "intellect": 0.15},
    },
}

NEW_FORMULAS: dict[str, dict[str, Any]] = {
    "endless_chatter": {
        "base": 680,
        "ally": {"force": 0.2, "intellect": 3.2, "luck": 0.48},
        "enemy": {"defense": 0.15, "intellect": 0.15},
    },
    "taiyi_wind": {
        "base": 740,
        "ally": {"force": 0.53, "intellect": 5.05, "agility": 0.6},
        "enemy": {"defense": 0.25, "intellect": 0.15},
    },
    "flower_rain": {
        "base": 740,
        "ally": {"force": 0.34, "intellect": 5.75, "luck": 0.72},
        "enemy": {"defense": 0.2, "intellect": 0.15},
    },
}


def _apply_formulas(apps: Any, schema_editor: Any, formulas: dict[str, dict[str, Any]]) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        for skill_key, formula in formulas.items():
            Skill.objects.using(database).filter(key=skill_key).update(damage_formula=deepcopy(formula))
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_formulas(apps, schema_editor, NEW_FORMULAS)


def revert_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_formulas(apps, schema_editor, PREVIOUS_FORMULAS)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0127_rebalance_desperate_hell_dragon_and_desc"),
    ]

    operations = [
        migrations.RunPython(
            apply_rebalance,
            revert_rebalance,
            atomic=True,
        ),
    ]
