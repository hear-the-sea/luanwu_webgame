"""Sync rebalanced active/passive skill formulas, configs, and requirements to DB."""

from copy import deepcopy

from django.db import migrations

SKILL_KEY = "shenyi_poxu"
DAMAGE_FORMULA = {
    "base": 3500,
    "ally_min": {"stats": ["force", "intellect"], "coefficient": 23},
}
BRAHMA_SKILL_KEY = "brahma_true_fire"
BRAHMA_DAMAGE_FORMULA = {
    "base": 1895,
    "ally": {
        "force": 0.6,
        "intellect": 13.7,
        "agility": 1.2,
    },
    "enemy": {
        "defense": 0.35,
        "intellect": 0.3,
    },
}

SKILL_FIELD_UPDATES = {
    SKILL_KEY: {
        "damage_formula": DAMAGE_FORMULA,
    },
    BRAHMA_SKILL_KEY: {
        "damage_formula": BRAHMA_DAMAGE_FORMULA,
    },
    "prison_break_blade": {
        "required_level": 50,
        "required_force": 265,
        "required_agility": 135,
    },
    "fatal_chain_sword": {
        "damage_formula": {
            "base": 1440,
            "ally": {
                "force": 8.2,
                "agility": 2.4,
                "luck": 0.72,
            },
            "enemy": {
                "defense": 0.2,
                "agility": 0.25,
            },
        },
        "required_force": 180,
        "required_agility": 120,
    },
    "dragon_roar": {
        "damage_formula": {
            "base": 835,
            "ally": {
                "force": 6.1,
                "intellect": 0.4,
                "agility": 0.3,
                "luck": 0.3,
            },
            "enemy": {
                "defense": 0.3,
                "intellect": 0.2,
                "force": 0.2,
            },
        },
    },
    "comrade_command": {
        "passive_config": {
            "triggers": [
                {
                    "timing": "round_start",
                    "chance": 0.35,
                    "conditions": {
                        "ally_alive_template_count_gte": 2,
                    },
                    "effects": [
                        {
                            "type": "emit_log",
                            "log_name": "同袍号令",
                            "message": "全体门客伤害↑",
                        },
                        {
                            "type": "modify_outgoing_damage",
                            "value": 1.10,
                            "target_scope": "allies",
                            "target_kind_is": "guest",
                        },
                    ],
                }
            ]
        },
    },
}


def update_shenyi_poxu_formula(apps, schema_editor):
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    for skill_key, updates in SKILL_FIELD_UPDATES.items():
        Skill.objects.using(database).filter(key=skill_key).update(**deepcopy(updates))


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0102_reconcile_guest_attributes_to_templates"),
        ("gameplay", "0199_shenyi_poxu_skill_book"),
    ]

    operations = [
        migrations.RunPython(update_shenyi_poxu_formula, migrations.RunPython.noop),
    ]
