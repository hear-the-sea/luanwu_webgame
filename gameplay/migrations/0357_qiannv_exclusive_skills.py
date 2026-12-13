"""更新白绫缚魂与乾坤正法，保留门客已学技能和技能槽。"""

from importlib import import_module

from django.core.cache import cache
from django.db import migrations, transaction


def sync_exclusive_skills(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")
    entries = {row["key"]: row for row in loader._load_yaml("guest_skills.yaml")["skills"]}
    skills = apps.get_model("guests", "Skill").objects.using(database)
    for key in ("qn_bailing", "qn_qiankun"):
        entry = entries[key]
        skills.filter(key=key).update(
            description=entry["description"],
            damage_formula=entry["damage_formula"],
            passive_config=entry.get("passive_config", {}),
        )
    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0356_haoran_target_weight")]
    operations = [migrations.RunPython(sync_exclusive_skills, migrations.RunPython.noop)]
