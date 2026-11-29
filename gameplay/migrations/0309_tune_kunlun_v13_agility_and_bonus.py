"""适配 v13 战斗引擎：回调「昆仑封天坛」guest_bonus 至 0.60 并下调太古六圣基础敏捷约 15%（实战敏捷）。"""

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


def tune_kunlun_v13_agility_and_bonus(apps: Any, schema_editor: Any) -> None:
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
        # 1. 仅更新太古六圣基础敏捷（保留头像、血量、其余三维、文案与技能绑定）
        for key in GUEST_KEYS:
            entry = guests_by_key.get(key)
            if not entry:
                continue
            stats = entry.get("custom_stats") or {}
            if "agility" not in stats:
                continue
            GuestTemplate.objects.using(database).filter(key=key).update(
                base_agility=int(stats["agility"]),
            )

        # 2. 更新昆仑封天坛敌方科技配置（guest_bonus: 0.70 -> 0.60，保留天兵规模、掉落表、描述与次数上限）
        mission_entry = missions_by_key.get(MISSION_KEY)
        if mission_entry:
            MissionTemplate.objects.using(database).filter(key=MISSION_KEY).update(
                enemy_technology=deepcopy(mission_entry.get("enemy_technology") or {}),
            )

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0308_tune_kunlun_endgame_difficulty"),
    ]

    operations = [
        migrations.RunPython(tune_kunlun_v13_agility_and_bonus, migrations.RunPython.noop, atomic=True),
    ]
