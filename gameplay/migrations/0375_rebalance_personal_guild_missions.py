"""优化帮会个人任务（白蛇盗仙草/八仙渡东海/沉香劈山救母）的简介文案并下调至合理成长梯度。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from django.core.cache import cache
from django.db import migrations, transaction

MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "guild_personal_zhenlong_qipu": {
        "description": (
            "端午惊变，许仙受惊危在旦夕，小青连夜向帮会求援，恳请江湖同道护送白素贞赴昆仑盗取灵芝仙草。\n\n"
            "此战仅可派遣门客（不带护院）。药圃前由鹤童、鹿童联手把守：鹤童擅以奇策突袭扰乱阵脚，"
            "鹿童凭铁壁心法稳守前排。整体压力温和，适合刚入帮会的庄园主带队初试锋芒。\n"
        ),
        "enemy_technology": {"level": 3, "guest_level": 20, "guest_bonus": 0.0},
    },
    "guild_personal_shaolin_night_shadow": {
        "description": (
            "八仙各执法宝渡海，惊动东海龙宫，惊涛骤起间水族封锁航道。帮会应邀遣人驰援，助众仙冲破海面围堵。\n\n"
            "此战仅可派遣门客（不带护院）。蟹将横甲嘲讽护阵，虾兵先锋趁势突进单点，东海龙王居中以龙吟横扫全局。"
            "建议先集火破开蟹将防线，适合中期成型的蓝紫门客阵容稳步挑战。\n"
        ),
        "enemy_technology": {"level": 6, "guest_level": 55, "guest_bonus": 0.0},
    },
    "guild_personal_yanziwu_secret_letter": {
        "description": (
            "沉香负斧独赴华山，欲劈绝壁救出三圣母，山门之外却已被天兵天将层层封锁。"
            "帮会义不容辞，派你率众牵制守军，为他争得劈山之机。\n\n"
            "此战仅可派遣门客（不带护院）。梅山守将铁壁引敌，哮天犬残血愈战愈勇，二郎神更兼破防与谋略压制。"
            "需注意阵容续航与爆发配合，适合后期紫将队伍挑战，赢取丰厚帮会贡献与红宝石。\n"
        ),
        "enemy_technology": {"level": 8, "guest_level": 78, "guest_bonus": 0.2},
    },
}

PREVIOUS_MISSION_UPDATES: dict[str, dict[str, Any]] = {
    "guild_personal_zhenlong_qipu": {
        "description": (
            "端午一杯雄黄酒，白素贞现出原形，许仙惊惧倒地，命悬一线。为救丈夫，白素贞远赴昆仑仙山，"
            "求取能起死回生的灵芝仙草。帮会收到小青的求援，请你带门客入山相助。\n\n"
            "仙草近在眼前，鹤童与鹿童却拦住去路：鹤童身法轻灵，以奇策突袭扰乱来人；"
            "鹿童守住药圃，以铁壁心法抵挡攻势。击退二童，助白素贞带草归杭，让断魂之人重回人间。\n"
        ),
        "enemy_technology": {"level": 5, "guest_level": 40, "guest_bonus": 0.0},
    },
    "guild_personal_shaolin_night_shadow": {
        "description": (
            "八仙行至东海，不乘云驾雾，各执法宝渡海：铁拐李抛下葫芦，汉钟离展开芭蕉扇，"
            "吕洞宾踏剑逐浪，何仙姑立于荷花之上。正当众仙各显神通，海面忽然翻涌，龙宫水族拦住去路。\n\n"
            "蟹将横甲在前，引敌护阵；虾兵持刃突进，专打立足未稳之人；东海龙王居中发出龙吟，震得浪头齐起。"
            "帮会应邀助阵，请你带门客破开水族封锁，助八仙平安渡海。\n"
        ),
        "enemy_technology": {"level": 9, "guest_level": 94, "guest_bonus": 0.72},
    },
    "guild_personal_yanziwu_secret_letter": {
        "description": (
            "三圣母因与凡人相爱，被二郎神压在华山之下。沉香长大后得知身世，历经艰险，终于持斧来到山前。"
            "山腹深处，母亲的声音依稀可闻；山门之外，守山之阵尚未松动。\n\n"
            "梅山守将披甲当关，哮天犬踏石扑来，二郎神持三尖两刃刀立于高处。"
            "帮会愿为这场救母之行出一份力，请你带门客迎战守军，为沉香争得劈山的一刻，让母子终能相见。\n"
        ),
        "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.78},
    },
}

# 民间传说敌将基础血量回调（old_base_hp, new_base_hp），保留头像、技能与四维
BOSS_BASE_HP_UPDATES: dict[str, tuple[int, int]] = {
    "task_legend_crane_attendant": (72000, 24000),
    "task_legend_deer_attendant": (55800, 18000),
    "task_legend_crab_general": (115200, 48000),
    "task_legend_shrimp_vanguard": (109800, 45000),
    "task_legend_east_sea_dragon": (270000, 108000),
    "task_legend_meishan_guard": (324000, 140000),
    "task_legend_celestial_hound": (252000, 110000),
    "task_legend_erlang_shen": (360000, 160000),
}


def _sync_personal_guild_missions(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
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


def apply_personal_guild_mission_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_personal_guild_missions(apps, schema_editor, reverse=False)


def revert_personal_guild_mission_rebalance(apps: Any, schema_editor: Any) -> None:
    _sync_personal_guild_missions(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0374_relocation_order_item"),
    ]

    operations = [
        migrations.RunPython(
            apply_personal_guild_mission_rebalance,
            revert_personal_guild_mission_rebalance,
            atomic=True,
        ),
    ]
