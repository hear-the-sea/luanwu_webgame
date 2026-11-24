"""理顺全槽位跨品质边界与紫散件/紫套装单件强弱，补强弱势橙散件，严格零上限膨胀。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from typing import Any

from django.db import migrations

from guests.guest_rules import compute_guest_max_hp

_CALIBRATION_275: Any = import_module("gameplay.migrations.0275_equipment_balance_calibration")
STAT_FIELDS: dict[str, str] = dict(_CALIBRATION_275.STAT_FIELDS)
AFFIXES: tuple[str, ...] = tuple(_CALIBRATION_275.AFFIXES)

EQUIPMENT_STAT_UPDATES: dict[str, dict[str, int]] = {
    # 1. 修复跨品质倒挂（绿/蓝/紫下限）
    "equip_qingmangjian": {"hp": 120, "defense": 6, "force": 16, "agility": 4},
    "equip_qinglongkui": {"hp": 320, "intellect": 22, "defense": 21},
    "equip_feiyunzui": {"hp": 220, "defense": 10, "intellect": 14, "agility": 20},
    "equip_xuantiejie": {"hp": 320, "force": 18, "defense": 15},
    "equip_jiguanxiong": {"hp": 450, "force": 30, "defense": 15, "agility": 8},
    "equip_xuanwujigui": {"hp": 450, "force": 14, "defense": 18, "agility": 10},
    "equip_kuileiren": {"hp": 300, "intellect": 28, "defense": 12, "agility": 13},
    "equip_muniuliuma": {"hp": 300, "intellect": 24, "defense": 6, "agility": 13, "luck": 16},
    # 2. 紫鞋：微收狐仙套鞋，强化天机履
    "equip_huxianxie": {"hp": 260, "intellect": 32, "defense": 13, "agility": 22},
    "equip_tianjilu": {"hp": 260, "defense": 13, "intellect": 35, "agility": 20, "troop_capacity": 8},
    # 3. 紫头：微收紫套装头，为凤翎冠补充先手敏捷，强化天机冠与霸王盔
    "equip_fenglingguan": {"hp": 380, "intellect": 36, "defense": 24, "agility": 6},
    "equip_qilinkui": {"hp": 380, "force": 30, "defense": 31},
    "equip_xuanwukui": {"hp": 440, "intellect": 22, "defense": 38},
    "equip_tianjiguan": {"hp": 340, "intellect": 38, "defense": 20, "agility": 14},
    "equip_bawangkui": {"hp": 380, "force": 28, "defense": 30, "troop_capacity": 16},
    # 4. 紫甲：微收紫套装甲，强化天机道袍/开阳/玉衡
    "equip_qilinjia": {"hp": 480, "force": 26, "defense": 32},
    "equip_huxianpao": {"hp": 400, "intellect": 30, "defense": 19, "agility": 11},
    "equip_xuanwujia": {"hp": 540, "intellect": 20, "defense": 38},
    "equip_tianjidaopao": {"hp": 460, "intellect": 50, "defense": 20, "agility": 9, "troop_capacity": 8},
    "equip_kaiyangkaijia": {"hp": 460, "force": 14, "defense": 28, "luck": 18},
    "equip_yuhengkaijia": {"hp": 540, "force": 24, "intellect": 24, "defense": 32},
    # 5. 紫武：微收紫套装武（为凤翎扇补充敏捷），补齐垫底散件武器
    "equip_huxianjian": {"hp": 220, "force": 32, "intellect": 52, "defense": 8, "agility": 9},
    "equip_fenglingshan": {"hp": 200, "intellect": 48, "defense": 10, "agility": 6, "luck": 14},
    "equip_qilindao": {"hp": 360, "force": 60, "defense": 17},
    "equip_xuanwuchui": {"hp": 380, "force": 42, "defense": 28},
    "equip_xuedao": {"hp": 320, "force": 64, "agility": 14},
    "equip_ziweiruanjian": {"hp": 160, "force": 42, "intellect": 18, "agility": 22},
    "equip_tulongdao": {"hp": 460, "force": 78, "defense": 8},
    "equip_jinshezui": {"hp": 180, "force": 40, "intellect": 38, "agility": 20},
    "equip_xiuhuazhen": {"hp": 160, "force": 36, "agility": 28},
    # 6. 紫饰与紫坐骑：补齐弱势散件饰品与文系紫饰/紫坐骑身板敏捷（稳压紫套装饰品）
    "equip_fenghuangyu": {"hp": 180, "intellect": 34, "defense": 10, "agility": 4, "luck": 14},
    "equip_xuanmingdeng": {"hp": 300, "intellect": 52, "defense": 12, "agility": 11},
    "equip_zijinhulu": {"hp": 320, "intellect": 42, "defense": 22, "agility": 9},
    "equip_qingshuanglu": {"hp": 300, "intellect": 26, "defense": 14, "agility": 23, "luck": 22},
    "equip_tianyinguqin": {"hp": 280, "intellect": 43, "agility": 15},
    "equip_longjingzhu": {"hp": 240, "force": 24, "agility": 12, "luck": 16},
    "equip_zhuyuye": {"hp": 300, "force": 18, "defense": 20, "luck": 16},
    "equip_guiyuanzhu": {"hp": 480, "defense": 18, "luck": 24},
    "equip_tianjiyupei": {"hp": 220, "intellect": 32, "agility": 10, "troop_capacity": 30},
    # 7. 橙装：对齐文武高阶橙装预算、有效生命与先手敏捷，消除文系紫压橙与Lv.80橙武倒挂（不抬高槽位天花板）
    "equip_taixudiguan": {"hp": 480, "defense": 36, "intellect": 63, "agility": 18, "troop_capacity": 20},
    "equip_hundunlongpao": {"hp": 640, "defense": 38, "intellect": 67, "agility": 20},
    "equip_zhuxianjian": {"hp": 360, "defense": 12, "intellect": 96, "agility": 20},
    "equip_changshengjian": {"hp": 500, "defense": 32, "intellect": 64, "agility": 18, "troop_capacity": 16},
    "equip_wujixingxue": {"hp": 380, "defense": 22, "intellect": 46, "agility": 39, "troop_capacity": 16},
    "equip_qilin": {"hp": 420, "defense": 28, "intellect": 28, "agility": 24, "luck": 28},
    "equip_fengshenbang": {"hp": 380, "defense": 10, "intellect": 58, "agility": 14, "troop_capacity": 46},
    "equip_taiqingyuce": {"hp": 340, "defense": 14, "intellect": 52, "agility": 15, "luck": 18},
    "equip_heshibi": {"hp": 460, "defense": 28, "intellect": 32, "agility": 11, "luck": 26},
    "equip_feiyuan": {"hp": 450, "defense": 12, "intellect": 32, "agility": 14, "luck": 22},
    "equip_chixiaojifeng": {"hp": 450, "defense": 12, "force": 40, "agility": 12},
    "equip_yuanyuewandao": {"hp": 340, "defense": 10, "force": 62, "intellect": 24, "agility": 32},
    "equip_kongquelin": {"hp": 300, "defense": 14, "force": 18, "intellect": 58, "agility": 22, "luck": 18},
    "equip_tuwujian": {"hp": 220, "force": 84, "intellect": 8, "defense": 8, "agility": 12},
    "equip_hanxuebaoma": {"hp": 440, "defense": 20, "agility": 34, "troop_capacity": 20},
    "equip_qingluan": {"hp": 380, "intellect": 42, "defense": 18, "agility": 34},
    "equip_shendiao": {"hp": 400, "force": 40, "defense": 22, "agility": 26},
}


def merge_stat_payload(existing_payload: Any, new_stats: dict[str, int]) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(existing_payload) if isinstance(existing_payload, dict) else {}
    for stat in STAT_FIELDS:
        merged.pop(stat, None)
    for stat, value in new_stats.items():
        merged[stat] = int(value)
    return merged


def apply_equipment_tier_and_standalone_rebalance(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")

    # 保持统一锁序：庄园 -> 模板 -> 门客装备 -> 门客。
    list(Manor.objects.using(database).select_for_update().order_by("pk").values_list("pk", flat=True))

    bases: dict[str, Any] = {}
    payloads: dict[str, dict[str, Any]] = {}
    for item in (
        ItemTemplate.objects.using(database).select_for_update().filter(key__in=EQUIPMENT_STAT_UPDATES).order_by("pk")
    ):
        payload = merge_stat_payload(item.effect_payload, EQUIPMENT_STAT_UPDATES[item.key])
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])
        bases[item.key] = item
        payloads[item.key] = payload

    limit = ItemTemplate._meta.get_field("key").max_length or 50
    variants = {
        _CALIBRATION_275._affix_key(key, affix, limit): (base, affix)
        for key, base in bases.items()
        for affix in AFFIXES
    }
    for key, (base, affix) in variants.items():
        payloads[key] = _CALIBRATION_275._affix_payload(base, affix)

    for item in ItemTemplate.objects.using(database).select_for_update().filter(key__in=variants).order_by("pk"):
        payload = payloads[item.key]
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])

    changes: dict[int, tuple[Any, dict[str, int]]] = {}
    for template in GearTemplate.objects.using(database).select_for_update().filter(key__in=payloads).order_by("pk"):
        payload = payloads[template.key]
        stats = {stat: int(payload[stat]) for stat in STAT_FIELDS if stat in payload}
        if template.extra_stats != stats:
            changes[template.pk] = (template, stats)

    if not changes:
        return

    affected_gears = list(
        GearItem.objects.using(database)
        .select_for_update()
        .filter(template_id__in=changes, guest_id__isnull=False)
        .order_by("pk")
    )
    guest_ids = {gear.guest_id for gear in affected_gears}
    guests: dict[int, Any] = {
        guest.pk: guest
        for guest in Guest.objects.using(database)
        .select_for_update()
        .filter(pk__in=guest_ids)
        .select_related("template")
        .order_by("pk")
    }
    was_full_hp = {pk: int(guest.current_hp) >= compute_guest_max_hp(guest) for pk, guest in guests.items()}
    updates: dict[int, set[str]] = {pk: set() for pk in guests}

    for gear in affected_gears:
        guest = guests[gear.guest_id]
        template, new_stats = changes[gear.template_id]
        old_stats = template.extra_stats or {}
        for stat, field in STAT_FIELDS.items():
            delta = new_stats.get(stat, 0) - int(old_stats.get(stat, 0))
            if delta:
                setattr(guest, field, max(0, int(getattr(guest, field)) + delta))
                updates[guest.pk].add(field)

    for template, new_stats in changes.values():
        template.extra_stats = new_stats
        template.save(using=database, update_fields=["extra_stats"])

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


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0286_lvbu_set_counter_weaken"),
    ]

    operations = [
        migrations.RunPython(
            apply_equipment_tier_and_standalone_rebalance,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
