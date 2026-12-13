"""更新浩然正气及兰若寺剧情简介，保留现有技能归属。"""

from importlib import import_module

from django.core.cache import cache
from django.db import migrations, transaction


def sync_haoran(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")
    entry = next(row for row in loader._load_yaml("guest_skills.yaml")["skills"] if row["key"] == "qn_haoran")
    apps.get_model("guests", "Skill").objects.using(database).update_or_create(
        key=entry["key"], defaults=loader._build_skill_defaults(entry)
    )
    guests = apps.get_model("guests", "GuestTemplate").objects.using(database)
    heroes = loader._load_yaml("guests/qiannv_youhun.yaml")["heroes"]
    for rows in heroes.values():
        for row in rows:
            if row["key"] in {"orig_ning_caichen", "orig_nie_xiaoqian", "orig_yan_chixia"}:
                guests.filter(key=row["key"]).update(flavor=row["flavor"])
    missions = loader._load_yaml("mission_templates.yaml")["missions"]
    mission = next(row for row in missions if row["key"] == "qiannv_youhun")
    apps.get_model("gameplay", "MissionTemplate").objects.using(database).filter(key=mission["key"]).update(
        description=mission["description"]
    )
    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0354_qiannv_chest_description")]
    operations = [migrations.RunPython(sync_haoran, migrations.RunPython.noop)]
