"""同步已有兰若寺宝箱的独立掉落概率说明。"""

from django.db import migrations


def sync_description(apps, schema_editor):
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(schema_editor.connection.alias)
    chest = items.filter(key="mission_chest_v3_qiannv_youhun").first()
    if chest:
        description = chest.description.replace("（20箱保底）", "（10%）").replace("（50箱保底）", "（2%）")
        if description != chest.description:
            items.filter(pk=chest.pk).update(description=description)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0353_qiannv_content")]
    operations = [migrations.RunPython(sync_description, migrations.RunPython.noop)]
