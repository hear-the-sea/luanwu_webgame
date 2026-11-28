"""校准终极双皇冠副本「昆仑封天坛」难度：下调天兵规模、移除敌方狼牙科技并回调六圣血池与技能压迫。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

SKILL_KEYS: tuple[str, ...] = (
    "kunlun_xuanyuan_sword",
    "kunlun_fuxi_bagua",
    "kunlun_fuxi_mirror",
    "kunlun_nvwa_mend",
    "kunlun_shennong_blight",
    "kunlun_lier_seal",
    "kunlun_sunwu_art_of_war",
)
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


def rebalance_kunlun_fengtian_tan(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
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
        # 1. 更新太古六圣专属技能数值与说明
        for key in SKILL_KEYS:
            entry = skills_by_key.get(key)
            if not entry:
                continue
            Skill.objects.using(database).filter(key=key).update(
                description=str(entry.get("description") or ""),
                status_probability=float(entry.get("status_probability", 0.0)),
                damage_formula=deepcopy(entry.get("damage_formula") or {}),
                passive_config=deepcopy(entry.get("passive_config") or {}),
            )

        # 2. 更新太古六圣敌将基础属性与文案（保留已生成的 WebP 头像路径与技能绑定）
        for key in GUEST_KEYS:
            entry = guests_by_key.get(key)
            if not entry:
                continue
            stats = entry.get("custom_stats") or {}
            GuestTemplate.objects.using(database).filter(key=key).update(
                base_attack=int(stats.get("force", 100)),
                base_intellect=int(stats.get("intellect", 100)),
                base_defense=int(stats.get("defense", 100)),
                base_agility=int(stats.get("agility", 80)),
                base_luck=int(stats.get("luck", 50)),
                base_hp=int(stats.get("base_hp", 800)),
                flavor=str(entry.get("flavor") or ""),
            )

        # 3. 更新昆仑封天坛敌军配置与文案（保留掉落表、每日次数与展示排序）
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
        ("gameplay", "0305_rebalance_surname_mission_drops"),
    ]

    operations = [
        migrations.RunPython(rebalance_kunlun_fengtian_tan, migrations.RunPython.noop, atomic=True),
    ]
