"""微调赤霞剑属性以拉开橙武流派分化（武62/智24/防20），并同步存量前缀变体与已佩戴门客属性。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

CHIXIA_KEY = "equip_chixiajian"
EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_tianshidaopao": {
        "required_level": 55,
        "hp": 500,
        "defense": 39,
        "intellect": 18,
        "agility": 6,
        "troop_capacity": 7,
    },
    "equip_chixiajian": {
        "required_level": 65,
        "hp": 180,
        "force": 62,
        "intellect": 24,
        "defense": 20,
    },
}


def sync_chixiajian_archetype_tuning(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")
    opt_358 = import_module("gameplay.migrations.0358_qiannv_optimizations")

    item_data = {row["key"]: row for row in loader._load_yaml("item_templates.yaml")["items"]}
    chixia_image = loader._ensure_deterministic_webp(
        kind="items",
        relative_source=item_data[CHIXIA_KEY]["image"],
        max_size=(200, 200),
    )

    with transaction.atomic(using=database):
        opt_358._sync_chixia_equipment(apps, database, item_data[CHIXIA_KEY], chixia_image)
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0360_qiannv_mission_description")]
    operations = [migrations.RunPython(sync_chixiajian_archetype_tuning, migrations.RunPython.noop)]
