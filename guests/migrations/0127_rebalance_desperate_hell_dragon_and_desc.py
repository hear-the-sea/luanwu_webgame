"""重平衡困兽犹斗、瞬狱杀阵、破龙咒，并优化奇策突袭描述。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

PREVIOUS_SKILL_FIELDS: dict[str, dict[str, Any]] = {
    "stratagem_burst": {
        "description": "随机对敌人造成高额伤害并可能眩晕。",
    },
    "dragon_break_curse": {
        "description": "以咒力震慑龙气，专破护甲坚固之敌，忽视大部分防御。",
        "status_effect": "",
        "status_probability": 0.0,
        "status_duration": 1,
        "damage_formula": {
            "base": 575,
            "ally": {"force": 0.2, "intellect": 2.9, "luck": 0.24},
            "enemy": {"defense": 0.05, "intellect": 0.05},
        },
    },
    "hell_instant_formation": {
        "description": "身法化影布下杀阵，刹那间连袭多名敌人，招招夺命。",
        "damage_formula": {
            "base": 830,
            "ally": {"force": 1.7, "agility": 3.55, "luck": 0.72},
            "enemy": {"defense": 0.5, "agility": 0.2},
        },
        "passive_config": {},
    },
    "desperate_beast": {
        "description": "陷入绝境时强行压榨战意，攻势更狠，但防线也会露出破绽。",
        "passive_config": {
            "triggers": [
                {
                    "timing": "round_start",
                    "conditions": {"hp_ratio_lte": 0.35},
                    "effects": [
                        {"type": "emit_log", "log_name": "困兽犹斗", "message": "进入狂暴"},
                        {"type": "modify_outgoing_damage", "value": 1.16, "target_scope": "self"},
                        {"type": "modify_incoming_damage", "value": 1.05, "target_scope": "self"},
                    ],
                }
            ]
        },
    },
}

NEW_SKILL_FIELDS: dict[str, dict[str, Any]] = {
    "stratagem_burst": {
        "description": "兵行诡道，趁敌阵隙间骤起奇谋。随机袭向一名敌人造成基于智力的策略伤害，并有较高概率使其眩晕（1回合）。",
    },
    "dragon_break_curse": {
        "description": "以咒力震慑龙气，无视目标防御扣减造成策略伤害，并有40%概率使其破甲（2回合，有效防御降低25%）。",
        "status_effect": "armor_broken",
        "status_probability": 0.4,
        "status_duration": 2,
        "damage_formula": {
            "base": 700,
            "ally": {"force": 0.2, "intellect": 3.0, "luck": 0.24},
            "enemy": {"defense": 0.0, "intellect": 0.05},
        },
    },
    "hell_instant_formation": {
        "description": "身法化影布下杀阵，刹那间连袭三名敌人；对生命低于35%的目标伤害提高25%。",
        "damage_formula": {
            "base": 900,
            "ally": {"force": 1.7, "agility": 3.8, "luck": 0.72},
            "enemy": {"defense": 0.38, "agility": 0.2},
        },
        "passive_config": {
            "active": {
                "execute_hp_ratio_lt": 0.35,
                "execute_multiplier": 1.25,
            }
        },
    },
    "desperate_beast": {
        "description": "陷入绝境时越战越勇：行动前生命不高于50%时本回合伤害提升18%，不高于25%时改为提升32%。",
        "passive_config": {
            "triggers": [
                {
                    "timing": "action_before",
                    "conditions": {"hp_ratio_lte": 0.5, "hp_ratio_gt": 0.25},
                    "effects": [
                        {"type": "emit_log", "log_name": "困兽犹斗", "message": "陷入苦战，伤害提升18%"},
                        {"type": "modify_outgoing_damage", "value": 1.18, "scope": "round", "target_scope": "self"},
                    ],
                },
                {
                    "timing": "action_before",
                    "conditions": {"hp_ratio_lte": 0.25},
                    "effects": [
                        {"type": "emit_log", "log_name": "困兽犹斗", "message": "困兽反扑，伤害提升32%"},
                        {"type": "modify_outgoing_damage", "value": 1.32, "scope": "round", "target_scope": "self"},
                    ],
                },
            ]
        },
    },
}


def _apply_skill_updates(apps: Any, schema_editor: Any, updates: dict[str, dict[str, Any]]) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        for skill_key, fields in updates.items():
            Skill.objects.using(database).filter(key=skill_key).update(**deepcopy(fields))
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_skill_updates(apps, schema_editor, NEW_SKILL_FIELDS)


def revert_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_skill_updates(apps, schema_editor, PREVIOUS_SKILL_FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0126_buff_stratagem_burst"),
    ]

    operations = [
        migrations.RunPython(
            apply_rebalance,
            revert_rebalance,
            atomic=True,
        ),
    ]
