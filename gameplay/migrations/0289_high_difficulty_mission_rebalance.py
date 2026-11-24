"""校准高难个人任务与帮会任务难度：补强脆皮首领并压减兵海，缓和战龙四断崖与黑风关超标。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

BOSS_BASE_HP_UPDATES: dict[str, tuple[int, int]] = {
    # 虎牢关 / 白门楼：告别“将死兵海”，把血量还给核心 Boss
    "task_hulao_lvbu": (7600, 160000),
    "task_baimenlou_lvbu": (8600, 115000),
    "task_baimenlou_gaoshun": (6500, 58000),
    "task_baimenlou_zhangliao": (6400, 48000),
    "task_baimenlou_chengong": (5800, 40000),
    "task_baimenlou_zangba": (6400, 48000),
    # 封神终章：封榜天门六将补足血线
    "task_wanxian_randeng": (4300, 26000),
    "task_wanxian_nanji_xianweng": (4520, 26000),
    "task_wanxian_jiang_ziya": (4400, 30000),
    "task_wanxian_dashenbian": (4100, 22000),
    "task_wanxian_bangshangming": (4200, 22000),
    "task_wanxian_yuxu_tianfa": (5200, 34000),
    # 战龙四：缓和 15 人顶配到 18 人的末端断崖
    "task_zhanlong_guanyu": (225000, 195000),
    "task_zhanlong_zhangfei": (162000, 140000),
    "task_zhanlong_zhaoyun": (252000, 220000),
    "task_zhanlong_machao": (144000, 125000),
    "task_zhanlong_huangzhong": (90000, 78000),
    # 华山论剑专属首领
    "task_huashan_huang_shang": (6500, 85000),
}

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "hulao_qunying_zhan_lvbu": {
        "enemy_troops": {
            "dao_sheng": 1200,
            "qiang_wang": 1200,
            "jian_sheng": 1000,
            "quan_sheng": 800,
            "arrow_god": 1000,
        },
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {
            "dao_sheng": 1200,
            "qiang_wang": 1100,
            "jian_sheng": 1000,
            "quan_sheng": 900,
            "arrow_god": 1000,
        },
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.75},
    },
    "fengbang_tianmen": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.64},
    },
    "zhanlong_yanshan_shizi": {
        "enemy_troops": {"dao_sheng": 600, "qiang_wang": 600, "arrow_god": 3800},
        "enemy_technology": {"level": 10, "guest_level": 92, "guest_bonus": 0.62},
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.72},
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.92},
    },
    "guild_personal_shaolin_night_shadow": {
        "enemy_technology": {"level": 9, "guest_level": 94, "guest_bonus": 0.72},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.80},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "hulao_qunying_zhan_lvbu": {
        "enemy_troops": {
            "dao_sheng": 1500,
            "qiang_wang": 1500,
            "jian_sheng": 1300,
            "quan_sheng": 1000,
            "arrow_god": 1300,
        },
    },
    "baimenlou_mingyun_jueze": {
        "enemy_troops": {
            "dao_sheng": 1800,
            "qiang_wang": 1700,
            "jian_sheng": 1600,
            "quan_sheng": 1200,
            "arrow_god": 1500,
        },
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.8},
    },
    "fengbang_tianmen": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.62},
    },
    "zhanlong_yanshan_shizi": {
        "enemy_troops": {"dao_sheng": 500, "qiang_wang": 500, "arrow_god": 3800},
        "enemy_technology": {"level": 10, "guest_level": 92, "guest_bonus": 0.58},
    },
    "zhanlong_wuhu_shizhen": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.78},
    },
    "huashan_lunjian_advanced": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.68},
    },
    "guild_personal_shaolin_night_shadow": {
        "enemy_technology": {"level": 9, "guest_level": 94, "guest_bonus": 0.46},
    },
    "guild_personal_yanziwu_secret_letter": {
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.68},
    },
}

GUILD_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "guild_supply_escort": {
        "enemy_troops": {"qiang_ba": 960, "jian_hao": 800, "divine_archer": 880, "quan_wang": 700},
        "enemy_technology": {"level": 9, "guest_level": 96, "guest_bonus": 0.48},
    },
    "guild_blackwind_assault": {
        "enemy_troops": {
            "qiang_wang": 900,
            "jian_sheng": 800,
            "arrow_god": 900,
            "quan_sheng": 600,
            "dao_sheng": 600,
        },
        "enemy_technology": {"level": 10, "guest_level": 96, "guest_bonus": 0.50},
    },
}

PREVIOUS_GUILD_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "guild_supply_escort": {
        "enemy_troops": {"qiang_ba": 1180, "jian_hao": 980, "divine_archer": 1080, "quan_wang": 860},
        "enemy_technology": {"level": 10, "guest_level": 102, "guest_bonus": 0.62},
    },
    "guild_blackwind_assault": {
        "enemy_troops": {
            "qiang_wang": 1700,
            "jian_sheng": 1450,
            "arrow_god": 1620,
            "quan_sheng": 980,
            "dao_sheng": 930,
        },
        "enemy_technology": {"level": 12, "guest_level": 108, "guest_bonus": 0.96},
    },
}


def _sync_high_difficulty_missions(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    GuildMissionTemplate = apps.get_model("guilds", "GuildMissionTemplate")

    for key, (old_hp, new_hp) in BOSS_BASE_HP_UPDATES.items():
        GuestTemplate.objects.using(database).filter(key=key).update(base_hp=old_hp if reverse else new_hp)

    mission_map = PREVIOUS_MISSION_UPDATES if reverse else MISSION_UPDATES
    for key, fields in mission_map.items():
        MissionTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))

    guild_map = PREVIOUS_GUILD_MISSION_UPDATES if reverse else GUILD_MISSION_UPDATES
    for key, fields in guild_map.items():
        GuildMissionTemplate.objects.using(database).filter(key=key).update(**deepcopy(fields))

    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_high_difficulty_mission_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_high_difficulty_missions(apps, schema_editor, reverse=False)


def revert_high_difficulty_mission_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_high_difficulty_missions(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0288_equipment_slot_role_rebalance"),
        ("guilds", "0040_enable_hero_blue_purple_pill"),
    ]

    operations = [
        migrations.RunPython(
            apply_high_difficulty_mission_rebalance,
            revert_high_difficulty_mission_rebalance,
            atomic=True,
        ),
    ]
