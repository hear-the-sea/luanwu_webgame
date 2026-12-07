"""调整个人任务默认及现有基础行军耗时：进攻任务单程 20 分钟（往返 40 分钟），防守任务 30 分钟。"""

from __future__ import annotations

from django.db import migrations, models

OFFENSE_MISSION_BASE_TRAVEL_TIME = 1200
DEFENSE_MISSION_BASE_TRAVEL_TIME = 1800


def apply_mission_base_travel_time(apps, schema_editor) -> None:
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    database = schema_editor.connection.alias
    MissionTemplate.objects.using(database).filter(is_defense=False).exclude(
        base_travel_time=OFFENSE_MISSION_BASE_TRAVEL_TIME
    ).update(base_travel_time=OFFENSE_MISSION_BASE_TRAVEL_TIME)
    MissionTemplate.objects.using(database).filter(is_defense=True).exclude(
        base_travel_time=DEFENSE_MISSION_BASE_TRAVEL_TIME
    ).update(base_travel_time=DEFENSE_MISSION_BASE_TRAVEL_TIME)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0323_jail_prisoner_executed_status"),
    ]

    operations = [
        migrations.AlterField(
            model_name="missiontemplate",
            name="base_travel_time",
            field=models.PositiveIntegerField(
                default=OFFENSE_MISSION_BASE_TRAVEL_TIME,
                help_text="单程基础耗时（秒，进攻任务往返为2倍；防守任务为等待时长）",
            ),
        ),
        migrations.RunPython(apply_mission_base_travel_time, migrations.RunPython.noop, atomic=True),
    ]
