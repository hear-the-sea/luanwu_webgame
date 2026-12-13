"""同步倩女幽魂两套敌阵使用的技能、门客、宝箱与个人任务。"""

from importlib import import_module

from django.core.cache import cache
from django.db import migrations, transaction

from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

_qixi = import_module("gameplay.migrations.0340_qiuxi_duan_queqiao_mission")
_tiangong = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

ITEM_KEYS = (
    "qn_ning_card",
    "qn_tiandi_book",
    "equip_tianshidaopao",
    "equip_chixiajian",
    "mission_chest_v3_qiannv_youhun",
)


def apply_qiannv_content(apps, schema_editor):
    database = schema_editor.connection.alias
    skills = apps.get_model("guests", "Skill").objects.using(database)
    guests = apps.get_model("guests", "GuestTemplate").objects.using(database)
    gear = apps.get_model("guests", "GearTemplate").objects.using(database)
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)
    missions = apps.get_model("gameplay", "MissionTemplate").objects.using(database)

    load = _tiangong._load_yaml
    skill_data = {row["key"]: row for row in load("guest_skills.yaml")["skills"]}
    item_data = {row["key"]: row for row in load("item_templates.yaml")["items"]}
    profiles = load("guest_templates.yaml")["attribute_profiles"]
    heroes = load("guests/qiannv_youhun.yaml")["heroes"]
    guest_data = [(rarity, row) for rarity, rows in heroes.items() for row in rows]
    mission = next(row for row in load("mission_templates.yaml")["missions"] if row["key"] == "qiannv_youhun")
    rescue_enemies = load("qiannv_rescue.yaml")["enemy_guests"]
    # 抢亲会覆写树妖和黑山老妖的技能，二者的强化被动不在默认敌将模板中。
    skill_keys = {key for _, row in guest_data for key in row["skills"]}
    skill_keys.update(key for row in rescue_enemies for key in row.get("skills", []))
    skill_keys.add("qn_tiandi")

    with transaction.atomic(using=database):
        skill_map = {}
        for key in sorted(skill_keys):
            sync = skills.update_or_create if key.startswith("qn_") else skills.get_or_create
            skill_map[key], _ = sync(key=key, defaults=_tiangong._build_skill_defaults(skill_data[key]))

        for rarity, row in guest_data:
            avatar = _tiangong._ensure_deterministic_webp(
                kind="guests", relative_source=row["avatar"], max_size=(400, 400)
            )
            guest, _ = guests.update_or_create(
                key=row["key"], defaults=_qixi._build_guest_defaults(row, rarity, profiles, avatar)
            )
            guest.initial_skills.set([skill_map[key] for key in row["skills"]])

        for key in ITEM_KEYS:
            row = item_data[key]
            defaults = _tiangong._build_item_fields(row)
            defaults["image"] = _tiangong._ensure_deterministic_webp(
                kind="items", relative_source=row["image"], max_size=(200, 200)
            )
            item, _ = items.update_or_create(key=key, defaults=defaults)
            slot = EQUIP_SLOT_MAP.get(item.effect_type)
            if slot:
                gear.update_or_create(key=key, defaults=build_gear_template_defaults(item, slot=slot))

        missions.update_or_create(key=mission["key"], defaults=_tiangong._build_mission_defaults(mission))
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0352_qiannv_progress")]
    # 可能已有玩家持有这些门客和装备，回退时保留数据。
    operations = [migrations.RunPython(apply_qiannv_content, migrations.RunPython.noop)]
