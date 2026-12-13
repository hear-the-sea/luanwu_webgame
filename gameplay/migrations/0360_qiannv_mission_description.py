"""同步优化后的《倩女幽魂》任务简介，聚焦剧情背景与隐藏门客线索。"""

from importlib import import_module

from django.db import migrations


def sync_qiannv_mission_description(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")
    mission_row = next(
        row for row in loader._load_yaml("mission_templates.yaml")["missions"] if row["key"] == "qiannv_youhun"
    )
    missions = apps.get_model("gameplay", "MissionTemplate").objects.using(database)
    missions.filter(key="qiannv_youhun").update(description=mission_row["description"])


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0359_qiannv_pending_claim_mail")]
    operations = [migrations.RunPython(sync_qiannv_mission_description, migrations.RunPython.noop)]
