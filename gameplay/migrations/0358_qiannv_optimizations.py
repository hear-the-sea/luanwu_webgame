"""同步倩女幽魂优化配置：天地无极改为不绑定可交易且常驻掉落、解绑存量秘术、补强抢亲、更新简介并调整赤霞剑图标与专武属性。"""

from copy import deepcopy
from importlib import import_module

from django.core.cache import cache
from django.db import migrations, transaction
from django.db.models import Q

from guests.guest_rules import compute_guest_max_hp

STORY_GUEST_KEYS = ("orig_ning_caichen", "orig_nie_xiaoqian", "orig_yan_chixia")
CHIXIA_KEY = "equip_chixiajian"


def _sync_chixia_equipment(apps, database, chixia_row, chixia_image):
    calibration = import_module("gameplay.migrations.0275_equipment_balance_calibration")
    stat_fields = calibration.STAT_FIELDS
    affixes = calibration.AFFIXES

    Manor = apps.get_model("gameplay", "Manor")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")

    # 保持与历史装备校准迁移一致的锁序：庄园 -> 模板 -> 门客装备 -> 门客。
    list(Manor.objects.using(database).select_for_update().order_by("pk").values_list("pk", flat=True))

    base_item = ItemTemplate.objects.using(database).select_for_update().filter(key=CHIXIA_KEY).first()
    if base_item is None:
        return

    base_payload = deepcopy(chixia_row["effect_payload"])
    update_fields = []
    if base_item.effect_payload != base_payload:
        base_item.effect_payload = base_payload
        update_fields.append("effect_payload")
    if base_item.image.name != chixia_image:
        base_item.image = chixia_image
        update_fields.append("image")
    if update_fields:
        base_item.save(using=database, update_fields=update_fields)

    limit = ItemTemplate._meta.get_field("key").max_length or 50
    payloads = {CHIXIA_KEY: base_payload}
    variant_keys = {}
    for affix in affixes:
        variant_key = calibration._affix_key(CHIXIA_KEY, affix, limit)
        variant_keys[variant_key] = affix
        payloads[variant_key] = calibration._affix_payload(base_item, affix)

    for variant in (
        ItemTemplate.objects.using(database)
        .select_for_update()
        .filter(Q(key__in=variant_keys) | Q(effect_payload__equipment_base_key=CHIXIA_KEY))
        .order_by("pk")
    ):
        affix = (variant.effect_payload or {}).get("equipment_affix") or variant_keys.get(variant.key)
        target_payload = calibration._affix_payload(base_item, affix) if affix in affixes else variant.effect_payload
        payloads[variant.key] = target_payload
        v_fields = []
        if variant.effect_payload != target_payload:
            variant.effect_payload = target_payload
            v_fields.append("effect_payload")
        if variant.image.name != chixia_image:
            variant.image = chixia_image
            v_fields.append("image")
        if v_fields:
            variant.save(using=database, update_fields=v_fields)

    changes = {}
    for tpl in GearTemplate.objects.using(database).select_for_update().filter(key__in=payloads).order_by("pk"):
        payload = payloads[tpl.key]
        new_stats = {stat: int(payload[stat]) for stat in stat_fields if stat in payload}
        required_level = int(payload.get("required_level", tpl.required_level))
        if tpl.extra_stats != new_stats or tpl.required_level != required_level:
            changes[tpl.pk] = (tpl, new_stats, required_level)

    if not changes:
        return

    affected_gears = list(
        GearItem.objects.using(database)
        .select_for_update()
        .filter(template_id__in=changes, guest_id__isnull=False)
        .order_by("pk")
    )
    guest_ids = {gear.guest_id for gear in affected_gears}
    guests = {
        guest.pk: guest
        for guest in Guest.objects.using(database)
        .select_for_update()
        .filter(pk__in=guest_ids)
        .select_related("template")
        .order_by("pk")
    }
    was_full_hp = {pk: int(guest.current_hp) >= compute_guest_max_hp(guest) for pk, guest in guests.items()}
    updates = {pk: set() for pk in guests}

    for gear in affected_gears:
        guest = guests[gear.guest_id]
        tpl, new_stats, _ = changes[gear.template_id]
        old_stats = tpl.extra_stats or {}
        for stat, field in stat_fields.items():
            delta = new_stats.get(stat, 0) - int(old_stats.get(stat, 0))
            if delta:
                setattr(guest, field, max(0, int(getattr(guest, field)) + delta))
                updates[guest.pk].add(field)

    for tpl, new_stats, required_level in changes.values():
        tpl.extra_stats = new_stats
        tpl.required_level = required_level
        tpl.save(using=database, update_fields=["extra_stats", "required_level"])

    for pk, guest in guests.items():
        maximum_hp = compute_guest_max_hp(guest)
        if was_full_hp[pk] and int(guest.current_hp) != maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        elif int(guest.current_hp) > maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        if updates[pk]:
            guest.save(using=database, update_fields=sorted(updates[pk]))


def sync_qiannv_optimizations(apps, schema_editor):
    database = schema_editor.connection.alias
    loader = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)
    inventory = apps.get_model("gameplay", "InventoryItem").objects.using(database)
    missions = apps.get_model("gameplay", "MissionTemplate").objects.using(database)
    guests = apps.get_model("guests", "GuestTemplate").objects.using(database)
    skills = apps.get_model("guests", "Skill").objects.using(database)

    item_data = {row["key"]: row for row in loader._load_yaml("item_templates.yaml")["items"]}
    skill_data = {row["key"]: row for row in loader._load_yaml("guest_skills.yaml")["skills"]}
    heroes = loader._load_yaml("guests/qiannv_youhun.yaml")["heroes"]
    guest_rows = {row["key"]: row for rows in heroes.values() for row in rows}
    mission_row = next(
        row for row in loader._load_yaml("mission_templates.yaml")["missions"] if row["key"] == "qiannv_youhun"
    )
    chixia_image = loader._ensure_deterministic_webp(
        kind="items",
        relative_source=item_data[CHIXIA_KEY]["image"],
        max_size=(200, 200),
    )

    with transaction.atomic(using=database):
        _sync_chixia_equipment(apps, database, item_data[CHIXIA_KEY], chixia_image)

        tiandi_book = item_data["qn_tiandi_book"]
        items.filter(key="qn_tiandi_book").update(
            description=tiandi_book["description"],
            tradeable=bool(tiandi_book.get("tradeable", True)),
            default_bound=bool(tiandi_book.get("default_bound", False)),
        )
        # 存量已开出的绑定《天地无极》统一解绑为可交易。
        inventory.filter(template__key="qn_tiandi_book", bound_quantity__gt=0).update(bound_quantity=0)

        chest = item_data["mission_chest_v3_qiannv_youhun"]
        items.filter(key="mission_chest_v3_qiannv_youhun").update(
            description=chest["description"],
            effect_payload=chest["effect_payload"],
        )

        for skill_key in ("qn_haoran", "qn_bailing", "qn_qiankun", "qn_tiandi", "qn_judge"):
            row = skill_data[skill_key]
            fields = {"description": row["description"]}
            if skill_key == "qn_qiankun":
                fields["damage_formula"] = deepcopy(row["damage_formula"])
            skills.filter(key=skill_key).update(**fields)

        for key in STORY_GUEST_KEYS:
            guests.filter(key=key).update(
                flavor=guest_rows[key]["flavor"],
                attribute_weights=deepcopy(guest_rows[key]["attribute_weights"]),
            )

        judge = guests.filter(key="task_qn_judge").first()
        if judge is not None:
            judge_skills = list(skills.filter(key__in=guest_rows["task_qn_judge"]["skills"]))
            if len(judge_skills) == len(guest_rows["task_qn_judge"]["skills"]):
                judge.initial_skills.set(judge_skills)

        missions.filter(key="qiannv_youhun").update(description=mission_row["description"])
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0357_qiannv_exclusive_skills")]
    operations = [migrations.RunPython(sync_qiannv_optimizations, migrations.RunPython.noop)]
