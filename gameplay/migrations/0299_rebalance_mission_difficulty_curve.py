"""校准个人任务与帮会个人任务全阶段难度曲线：开荒破冰、防守归位、填补高级中段、抬升零战损顶级本并平滑战龙第一关。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

GUEST_STAT_UPDATES: dict[str, dict[str, int]] = {
    "task_jingyang_tiger": {
        "base_attack": 34,
        "base_defense": 18,
        "base_agility": 32,
        "base_hp": 420,
    },
}

PREVIOUS_GUEST_STAT_UPDATES: dict[str, dict[str, int]] = {
    "task_jingyang_tiger": {
        "base_attack": 55,
        "base_defense": 30,
        "base_agility": 50,
        "base_hp": 1000,
    },
}

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 1, "guest_level": 8, "guest_bonus": 0.0},
    },
    "huashan_lunjian": {
        "enemy_guests": [
            {"key": "task_huashan_jianwang", "label": "贱王之王"},
            {"key": "task_huashan_jianjing", "label": "顶级贱精"},
            {"key": "task_huashan_audience_a", "label": "观众甲"},
        ],
        "enemy_technology": {"level": 2, "guest_level": 10, "guest_bonus": 0},
    },
    "wagangzhai_nixi": {
        "enemy_technology": {"level": 6, "guest_level": 68, "guest_bonus": 0.1},
    },
    "dongtian_fudi": {
        "enemy_troops": {"arrow_god": 400, "quan_sheng": 900},
        "enemy_technology": {"level": 9, "guest_level": 86, "guest_bonus": 0.32},
    },
    "tianpeng_dijiao_2": {
        "enemy_technology": {"level": 9, "guest_level": 100, "guest_bonus": 0.34},
    },
    "yijin_mijing": {
        "enemy_troops": {"arrow_god": 850, "quan_sheng": 1500, "qiang_wang": 1050},
        "enemy_technology": {"level": 9, "guest_level": 97, "guest_bonus": 0.6},
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.85},
    },
    "zhanlong_yanshan_shizi": {
        "enemy_troops": {"dao_sheng": 250, "qiang_wang": 250, "arrow_god": 3800},
        "enemy_technology": {"level": 10, "guest_level": 92, "guest_bonus": 0.5},
    },
    "guild_personal_zhenlong_qipu": {
        "enemy_technology": {"level": 5, "guest_level": 40, "guest_bonus": 0.0},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.05},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "jingyanggang": {
        "enemy_technology": {"level": 3, "guest_level": 15, "guest_bonus": 0.02},
    },
    "huashan_lunjian": {
        "enemy_guests": [
            {"key": "task_huashan_jianwang", "label": "贱王之王"},
            {"key": "task_huashan_jianjing", "label": "顶级贱精"},
            {"key": "task_huashan_jianjing", "label": "顶级贱精"},
            {"key": "task_huashan_audience_a", "label": "观众甲"},
        ],
        "enemy_technology": {"level": 2, "guest_level": 12, "guest_bonus": 0},
    },
    "wagangzhai_nixi": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.3},
    },
    "dongtian_fudi": {
        "enemy_troops": {"arrow_god": 300, "quan_sheng": 700},
        "enemy_technology": {"level": 9, "guest_level": 80, "guest_bonus": 0.26},
    },
    "tianpeng_dijiao_2": {
        "enemy_technology": {"level": 9, "guest_level": 100, "guest_bonus": 0.2},
    },
    "yijin_mijing": {
        "enemy_troops": {"arrow_god": 300, "quan_sheng": 700},
        "enemy_technology": {"level": 9, "guest_level": 80, "guest_bonus": 0.26},
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.92},
    },
    "zhanlong_yanshan_shizi": {
        "enemy_troops": {"dao_sheng": 600, "qiang_wang": 600, "arrow_god": 3800},
        "enemy_technology": {"level": 10, "guest_level": 92, "guest_bonus": 0.62},
    },
    "guild_personal_zhenlong_qipu": {
        "enemy_technology": {"level": 7, "guest_level": 80, "guest_bonus": 0.28},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.8},
    },
}


def _sync_mission_difficulty_curve(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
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


def apply_mission_difficulty_curve(apps: Any, schema_editor: Any) -> None:
    _sync_mission_difficulty_curve(apps, schema_editor, reverse=False)


def revert_mission_difficulty_curve(apps: Any, schema_editor: Any) -> None:
    _sync_mission_difficulty_curve(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0298_recategorize_haorenka_guest_summon"),
    ]

    operations = [
        migrations.RunPython(
            apply_mission_difficulty_curve,
            revert_mission_difficulty_curve,
            atomic=True,
        ),
    ]
