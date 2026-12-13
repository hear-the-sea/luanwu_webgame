"""优化《倩女幽魂》通关银两与兰若寺宝箱掉率（赤霞剑2%、天师道袍4%、兰若遗宝10%，银两8万、西瓜2个）。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module

from django.db import migrations, transaction


def sync_qiannv_drop_rate_rebalance(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

    mission_row = next(
        row for row in loader._load_yaml("mission_templates.yaml")["missions"] if row["key"] == "qiannv_youhun"
    )
    chest_row = next(
        row
        for row in loader._load_yaml("item_templates.yaml")["items"]
        if row["key"] == "mission_chest_v3_qiannv_youhun"
    )

    missions = apps.get_model("gameplay", "MissionTemplate").objects.using(database)
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)

    with transaction.atomic(using=database):
        missions.filter(key="qiannv_youhun").update(drop_table=deepcopy(mission_row["drop_table"]))
        items.filter(key="mission_chest_v3_qiannv_youhun").update(
            description=chest_row["description"],
            effect_payload=deepcopy(chest_row["effect_payload"]),
        )


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0361_qiannv_chixiajian_archetype_tuning")]
    operations = [migrations.RunPython(sync_qiannv_drop_rate_rebalance, migrations.RunPython.noop)]
