"""同步练功场加速调整后的建筑描述至 BuildingType。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

TRAINING_GROUND_KEY = "lianggongchang"
OLD_DESCRIPTION = (
    "台上一分钟，台下十年功。此处专司操练家丁招募护院，挥汗如雨只为沙场立功。"
    "升级提升护院招募速度（2级起每级约+3.33%，满级10级约+30%）。"
)
NEW_DESCRIPTION = (
    "台上一分钟，台下十年功。此处专司操练家丁招募护院，挥汗如雨只为沙场立功。"
    "升级提升护院招募速度（2级起每级约+5.56%，满级10级+50%）。"
)


def _sync_training_ground_description(apps: Any, schema_editor: Any, *, description: str) -> None:
    BuildingType = apps.get_model("gameplay", "BuildingType")
    database = schema_editor.connection.alias
    with transaction.atomic(using=database):
        building_type = BuildingType.objects.using(database).select_for_update().filter(key=TRAINING_GROUND_KEY).first()
        if building_type is None or building_type.description == description:
            return
        building_type.description = description
        building_type.save(using=database, update_fields=["description"])


def apply_training_ground_description(apps: Any, schema_editor: Any) -> None:
    _sync_training_ground_description(apps, schema_editor, description=NEW_DESCRIPTION)


def revert_training_ground_description(apps: Any, schema_editor: Any) -> None:
    _sync_training_ground_description(apps, schema_editor, description=OLD_DESCRIPTION)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0370_jiufeng_jiguanniu_device_and_blueprint"),
    ]

    operations = [
        migrations.RunPython(
            apply_training_ground_description,
            revert_training_ground_description,
            atomic=True,
        ),
    ]
