"""给已有浩然正气追加开战时的受击权重修正。"""

from importlib import import_module

from django.core.cache import cache
from django.db import migrations, transaction


def sync_haoran_weight(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")
    skills = loader._load_yaml("guest_skills.yaml")["skills"]
    entry = next(row for row in skills if row["key"] == "qn_haoran")
    apps.get_model("guests", "Skill").objects.using(database).filter(key=entry["key"]).update(
        description=entry["description"], passive_config=entry["passive_config"]
    )
    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0355_haoran_bond")]
    operations = [migrations.RunPython(sync_haoran_weight, migrations.RunPython.noop)]
