"""更新「羊的愤怒」道具描述：同一庄园冷却时间由 1 小时调整为 7 天（一周）。"""

from __future__ import annotations

from django.db import migrations

PREVIOUS_DESCRIPTION = (
    "别惹老实人，更别惹发飙的羊！消耗1根金条对可攻击目标使用，瞬间席卷清空对方庄园的银两、粮食与全部护院"
    "（同一庄园1小时内至多中招1次）。"
)
UPDATED_DESCRIPTION = (
    "别惹老实人，更别惹发飙的羊！消耗1根金条对可攻击目标使用，瞬间席卷清空对方庄园的银两、粮食与全部护院"
    "（同一庄园7天内至多中招1次）。"
)


def update_sheep_wrath_cooldown_description_forward(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="guild_sheep_wrath").update(
        description=UPDATED_DESCRIPTION,
    )


def update_sheep_wrath_cooldown_description_reverse(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="guild_sheep_wrath").update(
        description=PREVIOUS_DESCRIPTION,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0387_remove_season_gameplay_models"),
    ]

    operations = [
        migrations.RunPython(
            update_sheep_wrath_cooldown_description_forward,
            update_sheep_wrath_cooldown_description_reverse,
        ),
    ]
