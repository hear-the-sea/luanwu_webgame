"""回调高血量 BOSS 门客模板的基础生命值至原版 90%（相比 0280 的 80% 回调 +12.5%）。"""

from __future__ import annotations

from django.core.cache import cache
from django.db import migrations, transaction

BOSS_BASE_HP_UPDATES: dict[str, tuple[int, int]] = {
    # 斩龙任务链 BOSS
    "task_zhanlong_tiebeixiong": (520000, 585000),
    "task_zhanlong_caochun": (640000, 720000),
    "task_zhanlong_zhangfei_bridge": (680000, 765000),
    "task_zhanlong_guanyu": (200000, 225000),
    "task_zhanlong_zhangfei": (144000, 162000),
    "task_zhanlong_zhaoyun": (224000, 252000),
    "task_zhanlong_machao": (128000, 144000),
    "task_zhanlong_huangzhong": (80000, 90000),
    # 个人帮会民间传说 BOSS
    "task_legend_crane_attendant": (64000, 72000),
    "task_legend_deer_attendant": (49600, 55800),
    "task_legend_crab_general": (102400, 115200),
    "task_legend_shrimp_vanguard": (97600, 109800),
    "task_legend_east_sea_dragon": (240000, 270000),
    "task_legend_meishan_guard": (288000, 324000),
    "task_legend_celestial_hound": (224000, 252000),
    "task_legend_erlang_shen": (320000, 360000),
    # 姓氏传说与修行突破护法
    "task_surname_li_elai": (240000, 270000),
    "task_cultivation_vajra_guard": (80000, 90000),
    "task_cultivation_mind_guard": (80000, 90000),
    "task_cultivation_demon_guard": (72000, 81000),
    # 常规与帮会副本高血量首领
    "task_matchmaking_bear": (15680, 17640),
    "task_fox_spirit_keeper": (9650, 10850),
    "task_heaven_cave_sentinel": (120000, 135000),
    "guild_wulinzhai_zhai_zhu": (19840, 22320),
    "task_simian_chuge_hanxin_boss": (64000, 72000),
    "task_simian_chuge_pengyue_boss": (64000, 72000),
    "task_simian_chuge_yingbu_boss": (64000, 72000),
    "task_barbarian_chanyu": (80000, 90000),
}


def _sync_boss_base_hp(apps, schema_editor, *, reverse: bool = False) -> None:
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    database = schema_editor.connection.alias
    for key, (old_hp, new_hp) in BOSS_BASE_HP_UPDATES.items():
        target_hp = old_hp if reverse else new_hp
        GuestTemplate.objects.using(database).filter(key=key).update(base_hp=target_hp)
    transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def apply_boss_hp_callback(apps, schema_editor) -> None:
    _sync_boss_base_hp(apps, schema_editor, reverse=False)


def revert_boss_hp_callback(apps, schema_editor) -> None:
    _sync_boss_base_hp(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0282_unify_mission_base_travel_time"),
    ]

    operations = [
        migrations.RunPython(apply_boss_hp_callback, revert_boss_hp_callback, atomic=True),
    ]
