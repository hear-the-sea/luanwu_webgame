"""回调「昆仑封天坛」至严苛毕业档（A3.5）：天兵增至5800、恢复狼牙5级/狂暴2级、guest_bonus 0.70 并回调六圣血池。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

GUEST_KEYS: tuple[str, ...] = (
    "task_kunlun_xuanyuan",
    "task_kunlun_fuxi",
    "task_kunlun_nvwa",
    "task_kunlun_shennong",
    "task_kunlun_lier",
    "task_kunlun_sunwu",
)
MISSION_KEY = "kunlun_fengtian_tan"


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def tune_kunlun_endgame_difficulty(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    guests_by_key: dict[str, dict[str, Any]] = {}
    for _rarity, rows in (_load_yaml("guests/kunlun_fengtian.yaml").get("heroes") or {}).items():
        for row in rows or []:
            if isinstance(row, dict) and row.get("key"):
                guests_by_key[str(row["key"])] = row
    missions_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("mission_templates.yaml").get("missions") or [])
        if isinstance(row, dict) and row.get("key")
    }

    with transaction.atomic(using=database):
        # 1. 更新太古六圣基础血量与文案（保留头像、技能绑定与 0306 已校准的四维）
        for key in GUEST_KEYS:
            entry = guests_by_key.get(key)
            if not entry:
                continue
            stats = entry.get("custom_stats") or {}
            GuestTemplate.objects.using(database).filter(key=key).update(
                base_hp=int(stats.get("base_hp", 800)),
                flavor=str(entry.get("flavor") or ""),
            )

        # 2. 更新昆仑封天坛敌军规模、敌方狼牙科技与文案（保留掉落表、每日次数与排序）
        mission_entry = missions_by_key.get(MISSION_KEY)
        if mission_entry:
            MissionTemplate.objects.using(database).filter(key=MISSION_KEY).update(
                description=str(mission_entry.get("description") or ""),
                enemy_troops=deepcopy(mission_entry.get("enemy_troops") or {}),
                enemy_technology=deepcopy(mission_entry.get("enemy_technology") or {}),
            )

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0307_surname_zhang_huihugong"),
    ]

    operations = [
        migrations.RunPython(tune_kunlun_endgame_difficulty, migrations.RunPython.noop, atomic=True),
    ]
