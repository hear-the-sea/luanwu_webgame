"""按真实「后期全紫+终局最多3橙」成长梯度下调终局 6 关难度（含华山论剑与昆仑六圣血池回调），并理顺逐鹿中原剧情文案。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

ZHUOLU_PREVIOUS_DESCRIPTION = (
    "封榜天门之后，封神榜归位，天命暂定。但中原龙脉承受封神余威，竟引动上古涿鹿之战的兵主命格。"
    "九黎战旗自地脉升起，蚩尤率风伯、雨师重开涿鹿战局，欲以兵锋再问中原归属。\n\n"
    "轩辕剑光在梦中示警：此战若败，中原龙脉将被九黎战旗夺走，人间秩序也会重新落入上古兵争。"
    "庄园主须率门客入阵，与蚩尤正面逐鹿，镇住中原气运。\n"
)

ZHUOLU_UPDATED_DESCRIPTION = (
    "封神乱局波及中原地脉，竟引动上古涿鹿之战的兵主命格。"
    "九黎战旗自地脉升起，蚩尤率风伯、雨师重开涿鹿战局，欲以兵锋再问中原归属。\n\n"
    "轩辕剑光在梦中示警：此战若败，中原龙脉将被九黎战旗夺走，人间秩序也会重新落入上古兵争。"
    "庄园主须率门客入阵，与蚩尤正面逐鹿，镇住中原气运。\n"
)

# 终局 6 关新战斗配置 + 逐鹿中原剧情文案理顺（保留五行单兵种克制闭环与全部掉落/次数）
MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "zhuolu_zhongyuan": {
        "description": ZHUOLU_UPDATED_DESCRIPTION,
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.60},
    },
    "fengbang_tianmen": {
        "enemy_troops": {"jian_sheng": 3900},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.48},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.78},
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {"arrow_god": 4800},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.64},
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_troops": {"qiang_wang": 3500},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.40},
    },
    "kunlun_fengtian_tan": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.24},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "zhuolu_zhongyuan": {
        "description": ZHUOLU_PREVIOUS_DESCRIPTION,
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.85},
    },
    "fengbang_tianmen": {
        "enemy_troops": {"jian_sheng": 4500},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.64},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.05},
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {"arrow_god": 5200},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.75},
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_troops": {"qiang_wang": 4100},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.72},
    },
    "kunlun_fengtian_tan": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.60},
    },
}

# 昆仑太古六圣基础血量回调（old_base_hp, new_base_hp），保留头像、技能与四维
BOSS_BASE_HP_UPDATES: dict[str, tuple[int, int]] = {
    "task_kunlun_xuanyuan": (154000, 77000),
    "task_kunlun_fuxi": (136000, 68000),
    "task_kunlun_nvwa": (146000, 73000),
    "task_kunlun_shennong": (161000, 80000),
    "task_kunlun_lier": (128000, 64000),
    "task_kunlun_sunwu": (138000, 69000),
}


def _sync_endgame_difficulty(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")

    mission_updates = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    hp_index = 0 if reverse else 1

    with transaction.atomic(using=database):
        for key, fields in mission_updates.items():
            payload = {field: deepcopy(value) for field, value in fields.items()}
            MissionTemplate.objects.using(database).filter(key=key).update(**payload)

        for key, hp_pair in BOSS_BASE_HP_UPDATES.items():
            GuestTemplate.objects.using(database).filter(key=key).update(base_hp=hp_pair[hp_index])

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_endgame_mission_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_endgame_difficulty(apps, schema_editor, reverse=False)


def revert_endgame_mission_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_endgame_difficulty(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0313_rebalance_high_difficulty_mission_drops"),
    ]

    operations = [
        migrations.RunPython(
            apply_endgame_mission_difficulty,
            revert_endgame_mission_difficulty,
            atomic=True,
        ),
    ]
