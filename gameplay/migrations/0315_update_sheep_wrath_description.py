"""更新「羊的愤怒」道具描述：消耗 1 根金条，清空目标庄园银两、粮食及庄园内全部护院。"""

from __future__ import annotations

from django.db import migrations

PREVIOUS_DESCRIPTION = (
    "对可攻击的目标庄园使用，消耗使用者10根金条，使目标全部门客重伤并降至1点生命，"
    "同时清空目标庄园的银两和粮食。同一庄园1小时内最多受到一次羊的愤怒影响。"
)
UPDATED_DESCRIPTION = (
    "对可攻击的目标庄园使用，消耗使用者1根金条，清空目标庄园的银两、粮食及庄园内全部护院。"
    "同一庄园1小时内最多受到一次羊的愤怒影响。"
)


def update_sheep_wrath_description_forward(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="guild_sheep_wrath").update(
        description=UPDATED_DESCRIPTION,
    )


def update_sheep_wrath_description_reverse(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="guild_sheep_wrath").update(
        description=PREVIOUS_DESCRIPTION,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0314_rebalance_endgame_mission_difficulty"),
    ]

    operations = [
        migrations.RunPython(
            update_sheep_wrath_description_forward,
            update_sheep_wrath_description_reverse,
            atomic=True,
        ),
    ]
