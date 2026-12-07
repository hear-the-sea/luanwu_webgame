"""清理现役任务宝箱（v3）中冗余的 blueprint_material_support 与 blueprint_forging_requirements 字段。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations, transaction

OBSOLETE_PAYLOAD_KEYS = ("blueprint_material_support", "blueprint_forging_requirements")


def strip_chest_blueprint_support_fields(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        chests = (
            ItemTemplate.objects.using(database)
            .filter(key__startswith="mission_chest_v3_")
            .only("id", "effect_payload")
        )
        to_update: list[Any] = []
        for chest in chests:
            if not isinstance(chest.effect_payload, dict):
                continue
            if not any(key in chest.effect_payload for key in OBSOLETE_PAYLOAD_KEYS):
                continue
            payload = deepcopy(chest.effect_payload)
            for key in OBSOLETE_PAYLOAD_KEYS:
                payload.pop(key, None)
            chest.effect_payload = payload
            to_update.append(chest)
        if to_update:
            ItemTemplate.objects.using(database).bulk_update(to_update, ["effect_payload"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0332_sync_all_blue_skill_book_icons"),
    ]

    operations = [
        migrations.RunPython(strip_chest_blueprint_support_fields, migrations.RunPython.noop, atomic=True),
    ]
