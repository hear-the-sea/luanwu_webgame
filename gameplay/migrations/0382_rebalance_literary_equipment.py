"""平衡文武门客装备配比：调整 28 件绿/蓝/紫/橙装备为文门客向属性（同步基础模板、词条变体与已穿戴门客属性）。"""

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
    # 绿装 9 件
    "equip_yulindin": {"hp": 150, "defense": 7, "intellect": 1, "agility": 2},
    "equip_baihongkui": {"hp": 90, "defense": 7, "intellect": 2, "troop_capacity": 6},
    "equip_qingzhujia": {"hp": 170, "defense": 17, "intellect": 4, "agility": 8},
    "equip_yanyuxue": {"hp": 80, "defense": 4, "intellect": 2, "agility": 9},
    "equip_qingmangjian": {"hp": 70, "defense": 3, "intellect": 11, "agility": 3},
    "equip_jiulonggangbian": {"defense": 2, "intellect": 9, "agility": 6, "luck": 3},
    "equip_mingshejiebian": {"hp": 40, "intellect": 8, "agility": 3, "luck": 9},
    "equip_tongchanjiguan": {"hp": 170, "force": 4, "intellect": 12, "agility": 10},
    "equip_taxuema": {"defense": 4, "intellect": 6, "agility": 18, "luck": 12},
    # 蓝装 7 件
    "equip_zhuifengxue": {"hp": 140, "defense": 5, "intellect": 6, "agility": 22},
    "equip_hanyuejian": {"defense": 7, "intellect": 30, "agility": 14},
    "equip_duanhunbian": {"intellect": 29, "agility": 15, "luck": 10},
    "equip_baguadao": {"hp": 160, "defense": 4, "force": 8, "intellect": 34, "luck": 6},
    "equip_jixiemao": {"hp": 340, "force": 9, "intellect": 15, "agility": 9},
    "equip_jiguanchuniao": {"hp": 340, "intellect": 13, "agility": 14},
    "equip_zhuidian": {"hp": 210, "defense": 5, "intellect": 8, "agility": 24},
    # 紫装 7 件
    "equip_shuanghuagong": {"hp": 80, "defense": 7, "intellect": 37, "agility": 19},
    "equip_ziweiruanjian": {"hp": 130, "force": 6, "intellect": 40, "agility": 22},
    "equip_jinlun": {"hp": 230, "defense": 21, "force": 10, "intellect": 46},
    "equip_yuanyangdao": {"hp": 270, "force": 26, "intellect": 45, "agility": 11, "troop_capacity": 16},
    "equip_jinshezui": {"hp": 150, "force": 14, "intellect": 41, "agility": 18, "luck": 8},
    "equip_duoqinghuan": {"hp": 250, "defense": 11, "force": 14, "intellect": 40, "agility": 6, "luck": 8},
    "equip_jueying": {"hp": 300, "defense": 14, "intellect": 13, "agility": 26},
    # 橙装 5 件
    "equip_ruanweijia": {"hp": 600, "defense": 43, "intellect": 20, "agility": 10},
    "equip_shenxingxue": {"hp": 320, "defense": 19, "intellect": 15, "agility": 42},
    "equip_yitianjian": {
        "hp": 320,
        "defense": 14,
        "force": 30,
        "intellect": 55,
        "agility": 13,
        "troop_capacity": 11,
    },
    "equip_xiaolifeidao": {"hp": 100, "intellect": 35, "agility": 32, "luck": 16},
    "equip_yuanyuewandao": {"hp": 290, "defense": 7, "force": 21, "intellect": 55, "agility": 30},
}


def merge_stat_payload(existing_payload: Any, new_stats: dict[str, int]) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(existing_payload) if isinstance(existing_payload, dict) else {}
    for stat in STAT_FIELDS:
        merged.pop(stat, None)
    for stat, value in new_stats.items():
        merged[stat] = int(value)
    return merged


def apply_literary_equipment_rebalance(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")

    # 保持统一锁序：庄园 -> 模板 -> 门客装备 -> 门客（不触碰灵魂容器饰品 soulorn_*）。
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
        ("gameplay", "0381_resource_node_occupation_reinforcement"),
        ("guests", "0115_increase_defense_hp_multiplier_to_50"),
    ]

    operations = [
        migrations.RunPython(
            apply_literary_equipment_rebalance,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
