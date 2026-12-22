"""将圣诞老人「超载派送」（santa_overloaded_delivery）描述中的“直接伤害”统一简化为“伤害”。"""

from __future__ import annotations

from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "santa_overloaded_delivery"

PREVIOUS_DESCRIPTION = (
    "按战斗回合（自先攻回合起计第1回合）生效：第1~2回合背负超重礼袋，有效敏捷-10%、所受直接伤害-15%，"
    "每次实际受击且存活时颠出礼盒叠1层「颠礼」（最多3层，每层直接伤害+6%，满层+18%）；"
    "自第3回合起抛空礼袋卸除负重与减伤，有效敏捷+22%并保留已叠「颠礼」增伤直至战斗结束（第3回合起不再叠层）。"
)

NEW_DESCRIPTION = (
    "按战斗回合（自先攻回合起计第1回合）生效：第1~2回合背负超重礼袋，有效敏捷-10%、所受伤害-15%，"
    "每次实际受击且存活时颠出礼盒叠1层「颠礼」（最多3层，每层伤害+6%，满层+18%）；"
    "自第3回合起抛空礼袋卸除负重与减伤，有效敏捷+22%并保留已叠「颠礼」增伤直至战斗结束（第3回合起不再叠层）。"
)


def _update_description(apps: Any, schema_editor: Any, description: str) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    with transaction.atomic(using=database):
        Skill.objects.using(database).filter(key=SKILL_KEY).update(description=description)
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_update(apps: Any, schema_editor: Any) -> None:
    _update_description(apps, schema_editor, NEW_DESCRIPTION)


def revert_update(apps: Any, schema_editor: Any) -> None:
    _update_description(apps, schema_editor, PREVIOUS_DESCRIPTION)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0133_edward_tempered_alchemy_armor_skills"),
    ]

    operations = [
        migrations.RunPython(
            apply_update,
            revert_update,
            atomic=True,
        ),
    ]
