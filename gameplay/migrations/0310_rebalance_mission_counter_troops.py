"""将首批 8 个核心高难本与洗髓幽谷/易筋秘境（共 10 关）重构为五行主兵种主题阵型，强化护院五行相克策略。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    # 首批：8 个 4~6 系核心王牌高级本（五大毕业日常本实现五行闭环）
    "kunlun_fengtian_tan": {
        "enemy_troops": {"dao_sheng": 5800},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.60},
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_troops": {"qiang_wang": 4100},
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {"arrow_god": 5200},
    },
    "fengbang_tianmen": {
        "enemy_troops": {"jian_sheng": 4500},
    },
    "zhuolu_zhongyuan": {
        "enemy_troops": {"quan_sheng": 4800},
    },
    "shier_xianyin": {
        "enemy_troops": {"jian_sheng": 2900},
    },
    "hulao_qunying_zhan_lvbu": {
        "enemy_troops": {"qiang_wang": 4000},
    },
    "guandu_zhizhan": {
        "enemy_troops": {"arrow_god": 8500},
    },
    # 修行双本：洗髓幽谷与易筋秘境（拳霸 -> 拳圣）
    "xisui_yougu": {
        "enemy_troops": {"quan_ba": 2010},
    },
    "yijin_mijing": {
        "enemy_troops": {"quan_sheng": 3400},
    },
}

PREVIOUS_MISSION_STATES: dict[str, dict[str, Any]] = {
    "kunlun_fengtian_tan": {
        "enemy_troops": {
            "dao_sheng": 980,
            "qiang_wang": 980,
            "jian_sheng": 930,
            "quan_sheng": 860,
            "arrow_god": 980,
            "bloodthirsty_cavalry": 1070,
        },
        "enemy_technology": {
            "level": 10,
            "levels": {
                "wolf_force": 5,
                "wolf_defense": 5,
                "wolf_hp": 5,
                "wolf_agility": 5,
                "wolf_berserk": 2,
            },
            "guest_level": 100,
            "guest_bonus": 0.60,
        },
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_troops": {"dao_sheng": 900, "qiang_wang": 900, "jian_sheng": 900, "quan_sheng": 700, "arrow_god": 900},
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {
            "dao_sheng": 1200,
            "qiang_wang": 1100,
            "jian_sheng": 1000,
            "quan_sheng": 900,
            "arrow_god": 1000,
        },
    },
    "fengbang_tianmen": {
        "enemy_troops": {
            "dao_sheng": 1000,
            "jian_sheng": 1000,
            "arrow_god": 900,
            "qiang_wang": 900,
            "quan_sheng": 700,
        },
    },
    "zhuolu_zhongyuan": {
        "enemy_troops": {
            "dao_sheng": 1000,
            "qiang_wang": 1000,
            "jian_sheng": 1000,
            "quan_sheng": 900,
            "arrow_god": 900,
        },
    },
    "shier_xianyin": {
        "enemy_troops": {"jian_sheng": 850, "arrow_god": 800, "qiang_wang": 750, "quan_sheng": 500},
    },
    "hulao_qunying_zhan_lvbu": {
        "enemy_troops": {
            "dao_sheng": 1200,
            "qiang_wang": 1200,
            "jian_sheng": 1000,
            "quan_sheng": 800,
            "arrow_god": 1000,
        },
    },
    "guandu_zhizhan": {
        "enemy_troops": {
            "dao_sheng": 1400,
            "qiang_wang": 1400,
            "jian_sheng": 1200,
            "quan_sheng": 1000,
            "arrow_god": 1200,
        },
    },
    "xisui_yougu": {
        "enemy_troops": {"archer": 670, "qiang_hao": 670, "quan_ba": 670},
    },
    "yijin_mijing": {
        "enemy_troops": {"arrow_god": 850, "quan_sheng": 1500, "qiang_wang": 1050},
    },
}


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _apply_updates(apps: Any, schema_editor: Any, updates: dict[str, dict[str, Any]], *, sync_copy: bool) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")

    with transaction.atomic(using=database):
        for key, fields in updates.items():
            payload = {field: deepcopy(value) for field, value in fields.items()}
            MissionTemplate.objects.using(database).filter(key=key).update(**payload)

        if sync_copy:
            missions_by_key = {
                str(row["key"]): row
                for row in (_load_yaml("mission_templates.yaml").get("missions") or [])
                if isinstance(row, dict) and row.get("key")
            }
            kunlun_entry = missions_by_key.get("kunlun_fengtian_tan")
            if kunlun_entry and kunlun_entry.get("description"):
                MissionTemplate.objects.using(database).filter(key="kunlun_fengtian_tan").update(
                    description=str(kunlun_entry["description"])
                )
            for _rarity, rows in (_load_yaml("guests/kunlun_fengtian.yaml").get("heroes") or {}).items():
                for row in rows or []:
                    if isinstance(row, dict) and row.get("key") == "task_kunlun_sunwu" and row.get("flavor"):
                        GuestTemplate.objects.using(database).filter(key="task_kunlun_sunwu").update(
                            flavor=str(row["flavor"])
                        )

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def rebalance_mission_counter_troops(apps: Any, schema_editor: Any) -> None:
    _apply_updates(apps, schema_editor, MISSION_UPDATES, sync_copy=True)


def reverse_rebalance_mission_counter_troops(apps: Any, schema_editor: Any) -> None:
    _apply_updates(apps, schema_editor, PREVIOUS_MISSION_STATES, sync_copy=False)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0309_tune_kunlun_v13_agility_and_bonus"),
    ]

    operations = [
        migrations.RunPython(
            rebalance_mission_counter_troops,
            reverse_rebalance_mission_counter_troops,
            atomic=True,
        ),
    ]
