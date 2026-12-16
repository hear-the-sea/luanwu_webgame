"""新增庄园阿拉丁神灯许愿次数字段，并同步神灯、门客卡及灯神/金童/玉女模板与专属被动。"""

from __future__ import annotations

from importlib import import_module

from django.core.cache import cache
from django.db import migrations, models, transaction

_qixi = import_module("gameplay.migrations.0340_qiuxi_duan_queqiao_mission")
_tiangong = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

ITEM_KEYS = (
    "aladdin_magic_lamp",
    "genie_guest_card",
    "jintong_guest_card",
    "yunv_guest_card",
)

SKILL_KEYS = (
    "aladdin_genie_three_wishes",
    "aladdin_jintong_work_silver",
    "aladdin_yunv_work_chest",
)


def apply_aladdin_magic_lamp_content(apps, schema_editor):
    database = schema_editor.connection.alias
    skills = apps.get_model("guests", "Skill").objects.using(database)
    guests = apps.get_model("guests", "GuestTemplate").objects.using(database)
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)

    load = _tiangong._load_yaml
    skill_data = {row["key"]: row for row in load("guest_skills.yaml")["skills"]}
    item_data = {row["key"]: row for row in load("item_templates.yaml")["items"]}
    profiles = load("guest_templates.yaml")["attribute_profiles"]
    heroes = load("guests/aladdin_lamp.yaml")["heroes"]
    guest_data = [(rarity, row) for rarity, rows in heroes.items() for row in rows]

    with transaction.atomic(using=database):
        skill_map = {}
        for key in SKILL_KEYS:
            skill_map[key], _ = skills.update_or_create(
                key=key,
                defaults=_tiangong._build_skill_defaults(skill_data[key]),
            )

        for rarity, row in guest_data:
            avatar = _tiangong._ensure_deterministic_webp(
                kind="guests",
                relative_source=row["avatar"],
                max_size=(400, 400),
            )
            guest, _ = guests.update_or_create(
                key=row["key"],
                defaults=_qixi._build_guest_defaults(row, rarity, profiles, avatar),
            )
            guest.initial_skills.set([skill_map[key] for key in row["skills"]])

        for key in ITEM_KEYS:
            row = item_data[key]
            defaults = _tiangong._build_item_fields(row)
            defaults["image"] = _tiangong._ensure_deterministic_webp(
                kind="items",
                relative_source=row["image"],
                max_size=(300, 300),
            )
            items.update_or_create(key=key, defaults=defaults)

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0365_botruntimeroutingstate_planned_restart_window"),
        ("guests", "0117_rename_qn_qiankun_to_jiefa"),
    ]

    operations = [
        migrations.AddField(
            model_name="manor",
            name="aladdin_lamp_wish_count",
            field=models.PositiveIntegerField(
                default=0,
                help_text="累计使用阿拉丁神灯的次数，用于驱动不同次数对话及累计满20次后的灯神奇遇判定",
                verbose_name="阿拉丁神灯许愿次数",
            ),
        ),
        migrations.RunPython(apply_aladdin_magic_lamp_content, migrations.RunPython.noop),
    ]
