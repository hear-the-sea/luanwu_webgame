"""调整「铁壁心法」（iron_wall_heart）为 75% 概率使自身本回合所受伤害降低 20%。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "iron_wall_heart"

PREVIOUS_FIELDS: dict[str, Any] = {
    "description": "回合开始时，若自身生命不低于35%，有50%概率使自身本回合所受伤害降低30%。",
    "passive_config": {
        "triggers": [
            {
                "timing": "round_start",
                "chance": 0.5,
                "conditions": {"hp_ratio_gte": 0.35},
                "effects": [
                    {"type": "emit_log", "log_name": "铁壁心法", "message": "获得减伤"},
                    {"type": "modify_incoming_damage", "value": 0.70, "target_scope": "self"},
                ],
            }
        ]
    },
}

NEW_FIELDS: dict[str, Any] = {
    "description": "回合开始时，若自身生命不低于35%，有75%概率使自身本回合所受伤害降低20%。",
    "passive_config": {
        "triggers": [
            {
                "timing": "round_start",
                "chance": 0.75,
                "conditions": {"hp_ratio_gte": 0.35},
                "effects": [
                    {"type": "emit_log", "log_name": "铁壁心法", "message": "获得减伤"},
                    {"type": "modify_incoming_damage", "value": 0.80, "target_scope": "self"},
                ],
            }
        ]
    },
}


def _apply_skill_update(apps: Any, schema_editor: Any, fields: dict[str, Any]) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        Skill.objects.using(database).filter(key=SKILL_KEY).update(**deepcopy(fields))
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_skill_update(apps, schema_editor, NEW_FIELDS)


def revert_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_skill_update(apps, schema_editor, PREVIOUS_FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0130_alter_guest_rarity_pill_used"),
    ]

    operations = [
        migrations.RunPython(
            apply_rebalance,
            revert_rebalance,
            atomic=True,
        ),
    ]
