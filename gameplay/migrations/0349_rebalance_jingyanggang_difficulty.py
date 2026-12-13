"""上调「景阳冈」难度至 3 名 10 级门客标准开荒强度（猛虎 Lv15 + 属性上调，维持一星开荒锚点）。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

GUEST_STAT_UPDATES: dict[str, dict[str, int]] = {
    "task_jingyang_tiger": {
        "base_attack": 112,
        "base_defense": 64,
        "base_agility": 66,
        "base_hp": 2550,
    },
}

PREVIOUS_GUEST_STAT_UPDATES: dict[str, dict[str, int]] = {
    "task_jingyang_tiger": {
        "base_attack": 34,
        "base_defense": 18,
        "base_agility": 32,
        "base_hp": 420,
    },
}

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 2, "guest_level": 15, "guest_bonus": 0.0},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 1, "guest_level": 8, "guest_bonus": 0.0},
    },
}


def _sync_jingyanggang_difficulty(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    guest_map = PREVIOUS_GUEST_STAT_UPDATES if reverse else GUEST_STAT_UPDATES
    for key, fields in guest_map.items():
        GuestTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))

    mission_map = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    for key, fields in mission_map.items():
        MissionTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))

    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_jingyanggang_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_jingyanggang_difficulty(apps, schema_editor, reverse=False)


def revert_jingyanggang_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_jingyanggang_difficulty(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0348_tiangong_weicheng_mission"),
    ]

    operations = [
        migrations.RunPython(
            apply_jingyanggang_difficulty,
            revert_jingyanggang_difficulty,
            atomic=True,
        ),
    ]
