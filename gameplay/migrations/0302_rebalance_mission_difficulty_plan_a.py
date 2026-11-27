"""方案A精准梯度调优：重排初级7关梯次、整体抬升中级10关、补强高级前6关与系列入口2关。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.db import migrations

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    # 初级 (7/9；景阳冈与富贵山庄保持不动)
    "huashan_lunjian": {
        "enemy_technology": {"level": 2, "guest_level": 20, "guest_bonus": 0.08},
    },
    "wulongshan": {
        "enemy_troops": {"qiang_ke": 260},
        "enemy_technology": {"level": 4, "guest_level": 26, "guest_bonus": 0.08},
    },
    "wagangzhai": {
        "enemy_troops": {"jian_xia": 450},
        "enemy_technology": {"level": 5, "guest_level": 38, "guest_bonus": 0.14},
    },
    "biwu_zhaoqin": {
        "enemy_technology": {"level": 4, "guest_level": 86, "guest_bonus": 0.52},
    },
    "jiguanshou_chuxian": {
        "enemy_technology": {"level": 3, "guest_level": 25, "guest_bonus": 0.06},
    },
    "taozi_fenban": {
        "enemy_technology": {"level": 3, "guest_level": 36, "guest_bonus": 0.23},
    },
    "yaolu_hujing": {
        "enemy_technology": {"level": 4, "guest_level": 32, "guest_bonus": 0.15},
    },
    # 中级 (10/11；瓦岗寨的逆袭保持不动作为满月锚点)
    "liangshanbo_zhuyingtai": {
        "enemy_troops": {"qiang_wang": 360, "arrow_god": 360, "dao_sheng": 360},
        "enemy_technology": {"level": 7, "guest_level": 78, "guest_bonus": 0.38},
    },
    "mid_autumn_moon_palace_trial": {
        "enemy_troops": {"quan_wang": 420, "jian_hao": 420, "divine_archer": 300},
        "enemy_technology": {"level": 8, "guest_level": 72, "guest_bonus": 0.25},
    },
    "shizipo_heidian": {
        "enemy_troops": {"quan_wang": 460, "divine_archer": 460, "dao_ba": 240},
        "enemy_technology": {"level": 7, "guest_level": 86, "guest_bonus": 0.3},
    },
    "shiren_daochang": {
        "enemy_technology": {"level": 7, "guest_level": 68, "guest_bonus": 0.26},
    },
    "jiufeng_feihuan": {
        "enemy_troops": {"quan_sheng": 650, "arrow_god": 200},
        "enemy_technology": {"level": 7, "guest_level": 68, "guest_bonus": 0.24},
    },
    "shanhaiguan": {
        "enemy_troops": {"jian_sheng": 780, "quan_wang": 780, "qiang_ba": 780},
        "enemy_technology": {"level": 8, "guest_level": 88, "guest_bonus": 0.38},
    },
    "jiguan_chuniao": {
        "enemy_troops": {"qiang_wang": 420, "jian_sheng": 420},
        "enemy_technology": {"level": 8, "guest_level": 72, "guest_bonus": 0.24},
    },
    "xisui_yougu": {
        "enemy_troops": {"archer": 670, "qiang_hao": 670, "quan_ba": 670},
        "enemy_technology": {"level": 8, "guest_level": 78, "guest_bonus": 0.32},
    },
    "kasukabe_daisakusen": {
        "enemy_troops": {"quan_wang": 490, "archer": 490, "dao_ba": 380},
        "enemy_technology": {"level": 8, "guest_level": 78, "guest_bonus": 0.34},
    },
    "tianpeng_dijiao_1": {
        "enemy_technology": {"level": 8, "guest_level": 66, "guest_bonus": 0.32},
    },
    # 高级前6关（易筋秘境及之后5关保持不动）
    "surname_legend_li": {
        "enemy_troops": {"dao_sheng": 950, "qiang_wang": 500},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.35},
    },
    "zhuiji_manzu": {
        "enemy_troops": {"qiang_wang": 1200},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.36},
    },
    "dongtian_fudi": {
        "enemy_troops": {"arrow_god": 450, "quan_sheng": 1020},
        "enemy_technology": {"level": 9, "guest_level": 88, "guest_bonus": 0.36},
    },
    "chongyang_plague_god": {
        "enemy_troops": {"dao_sheng": 780, "qiang_wang": 780, "arrow_god": 600},
        "enemy_technology": {"level": 10, "guest_level": 98, "guest_bonus": 0.54},
    },
    "simian_chuge": {
        "enemy_troops": {"dao_sheng": 1150, "qiang_wang": 1150},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.82},
    },
    "tianpeng_dijiao_2": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.38},
    },
    # 系列入口2关（其余8关中后段与终章保持不动）
    "biyou_candeng": {
        "enemy_troops": {"dao_sheng": 860, "qiang_wang": 800, "arrow_god": 640},
        "enemy_technology": {"level": 10, "guest_level": 94, "guest_bonus": 0.48},
    },
    "sishui_huaxiong_chengwei": {
        "enemy_troops": {"dao_sheng": 1860, "qiang_wang": 1720, "arrow_god": 1410},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.92},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "huashan_lunjian": {
        "enemy_technology": {"level": 2, "guest_level": 10, "guest_bonus": 0},
    },
    "wulongshan": {
        "enemy_troops": {"qiang_ke": 200},
        "enemy_technology": {"level": 4, "guest_level": 20, "guest_bonus": 0.04},
    },
    "wagangzhai": {
        "enemy_troops": {"jian_xia": 400},
        "enemy_technology": {"level": 5, "guest_level": 35, "guest_bonus": 0.1},
    },
    "biwu_zhaoqin": {
        "enemy_technology": {"level": 4, "guest_level": 55, "guest_bonus": 0.2},
    },
    "jiguanshou_chuxian": {
        "enemy_technology": {"level": 3, "guest_level": 20, "guest_bonus": 0.0},
    },
    "taozi_fenban": {
        "enemy_technology": {"level": 2, "guest_level": 16, "guest_bonus": 0.0},
    },
    "yaolu_hujing": {
        "enemy_technology": {"level": 3, "guest_level": 20, "guest_bonus": 0.0},
    },
    "liangshanbo_zhuyingtai": {
        "enemy_troops": {"qiang_wang": 200, "arrow_god": 200, "dao_sheng": 200},
        "enemy_technology": {"level": 5, "guest_level": 60, "guest_bonus": 0.16},
    },
    "mid_autumn_moon_palace_trial": {
        "enemy_troops": {"quan_wang": 300, "jian_hao": 300, "divine_archer": 200},
        "enemy_technology": {"level": 7, "guest_level": 60, "guest_bonus": 0.12},
    },
    "shizipo_heidian": {
        "enemy_troops": {"quan_wang": 300, "divine_archer": 300, "dao_ba": 100},
        "enemy_technology": {"level": 6, "guest_level": 70, "guest_bonus": 0.1},
    },
    "shiren_daochang": {
        "enemy_technology": {"level": 6, "guest_level": 55, "guest_bonus": 0.08},
    },
    "jiufeng_feihuan": {
        "enemy_troops": {"quan_sheng": 500, "arrow_god": 100},
        "enemy_technology": {"level": 6, "guest_level": 58, "guest_bonus": 0.12},
    },
    "shanhaiguan": {
        "enemy_troops": {"jian_sheng": 500, "quan_wang": 500, "qiang_ba": 500},
        "enemy_technology": {"level": 7, "guest_level": 70, "guest_bonus": 0.18},
    },
    "jiguan_chuniao": {
        "enemy_troops": {"qiang_wang": 300, "jian_sheng": 300},
        "enemy_technology": {"level": 7, "guest_level": 60, "guest_bonus": 0.1},
    },
    "xisui_yougu": {
        "enemy_troops": {"archer": 400, "qiang_hao": 400, "quan_ba": 400},
        "enemy_technology": {"level": 6, "guest_level": 58, "guest_bonus": 0.1},
    },
    "kasukabe_daisakusen": {
        "enemy_troops": {"quan_wang": 300, "archer": 300, "dao_ba": 200},
        "enemy_technology": {"level": 7, "guest_level": 60, "guest_bonus": 0.12},
    },
    "tianpeng_dijiao_1": {
        "enemy_technology": {"level": 8, "guest_level": 50, "guest_bonus": 0.12},
    },
    "surname_legend_li": {
        "enemy_troops": {"dao_sheng": 800, "qiang_wang": 400},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.25},
    },
    "zhuiji_manzu": {
        "enemy_troops": {"qiang_wang": 1000},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.26},
    },
    "dongtian_fudi": {
        "enemy_troops": {"arrow_god": 400, "quan_sheng": 900},
        "enemy_technology": {"level": 9, "guest_level": 86, "guest_bonus": 0.32},
    },
    "chongyang_plague_god": {
        "enemy_troops": {"dao_sheng": 580, "qiang_wang": 580, "arrow_god": 440},
        "enemy_technology": {"level": 9, "guest_level": 92, "guest_bonus": 0.35},
    },
    "simian_chuge": {
        "enemy_troops": {"dao_sheng": 500, "qiang_wang": 500},
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.28},
    },
    "tianpeng_dijiao_2": {
        "enemy_technology": {"level": 9, "guest_level": 100, "guest_bonus": 0.34},
    },
    "biyou_candeng": {
        "enemy_troops": {"dao_sheng": 700, "qiang_wang": 650, "arrow_god": 500},
        "enemy_technology": {"level": 10, "guest_level": 88, "guest_bonus": 0.34},
    },
    "sishui_huaxiong_chengwei": {
        "enemy_troops": {"dao_sheng": 1200, "qiang_wang": 1100, "arrow_god": 900},
        "enemy_technology": {"level": 10, "guest_level": 92, "guest_bonus": 0.58},
    },
}


def _sync_plan_a_difficulty(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    updates = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    for key, fields in updates.items():
        MissionTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))


def apply_plan_a_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_plan_a_difficulty(apps, schema_editor, reverse=False)


def revert_plan_a_difficulty(apps: Any, schema_editor: Any) -> None:
    _sync_plan_a_difficulty(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0301_chongyang_plague_mission"),
    ]

    operations = [
        migrations.RunPython(
            apply_plan_a_difficulty,
            revert_plan_a_difficulty,
            atomic=True,
        ),
    ]
