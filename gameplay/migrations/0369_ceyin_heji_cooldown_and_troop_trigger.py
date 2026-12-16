"""Update 策印合击 skill config with 2-round cooldown and troop detonation wording."""

from __future__ import annotations

from copy import deepcopy

from django.core.cache import cache
from django.db import migrations, transaction

CEYIN_SKILL_KEY = "ceyin_heji"

NEW_DESCRIPTION = (
    "识破敌阵破绽，施展后进入2回合冷却：对敌方攻势最盛的门客施加策印，令其2回合内更易成为己方集火目标；"
    "期间每次受到己方门客或护院攻击时至多引爆1层策印（上限4层），额外造成基于施法者智力的策略伤害。"
    "重复施加保留更强印记并补满层数。"
)
NEW_PASSIVE_CONFIG = {
    "active": {
        "support_effect": "ceyin_heji",
        "cooldown_rounds": 2,
        "support_params": {
            "weight_mult": 10.0,
            "duration_rounds": 2,
            "max_charges": 4,
            "heavy_dr_threshold": 0.7,
        },
    }
}

OLD_DESCRIPTION = (
    "识破敌阵破绽，对敌方攻势最盛的门客施加策印，令其2回合内更易成为己方集火目标；"
    "期间每次受到己方门客攻击时至多引爆1层策印（上限4层），额外造成基于施法者智力的策略伤害。"
    "重复施加保留更强印记并补满层数。"
)
OLD_PASSIVE_CONFIG = {
    "active": {
        "support_effect": "ceyin_heji",
        "support_params": {
            "weight_mult": 10.0,
            "duration_rounds": 2,
            "max_charges": 4,
            "heavy_dr_threshold": 0.7,
        },
    }
}


def _sync_ceyin_skill(apps, schema_editor, *, description: str, passive_config: dict) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        skill = Skill.objects.using(database).select_for_update().filter(key=CEYIN_SKILL_KEY).first()
        if skill is None:
            return
        desired_config = deepcopy(passive_config)
        if skill.description == description and skill.passive_config == desired_config:
            return
        skill.description = description
        skill.passive_config = desired_config
        skill.save(using=database, update_fields=["description", "passive_config"])
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_ceyin_update(apps, schema_editor):
    _sync_ceyin_skill(apps, schema_editor, description=NEW_DESCRIPTION, passive_config=NEW_PASSIVE_CONFIG)


def revert_ceyin_update(apps, schema_editor):
    _sync_ceyin_skill(apps, schema_editor, description=OLD_DESCRIPTION, passive_config=OLD_PASSIVE_CONFIG)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0368_virtual_player_retaliatory_raids"),
        ("guests", "0117_rename_qn_qiankun_to_jiefa"),
    ]

    operations = [
        migrations.RunPython(apply_ceyin_update, revert_ceyin_update, atomic=True),
    ]
