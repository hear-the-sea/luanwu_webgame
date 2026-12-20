"""补充「同袍号令」（comrade_command）触发条件、概率及同名不叠加说明。"""

from __future__ import annotations

from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEY = "comrade_command"
PREVIOUS_DESCRIPTION = "借队伍完整之势统一号令，让同袍门客的输出更像一个整体（仅提升门客伤害，不影响护院）。"
NEW_DESCRIPTION = (
    "借队伍完整之势统一号令：己方至少2个单位存活时，每回合开始有35%概率令全体存活门客伤害提升10%"
    "（不影响护院，同名号令不叠加）。"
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
        ("guests", "0128_rebalance_early_civil_spells"),
    ]

    operations = [
        migrations.RunPython(
            apply_update,
            revert_update,
            atomic=True,
        ),
    ]
