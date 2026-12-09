"""将商店直接售卖的 35 件装备（16 件黑装、19 件绿装）属性整体降低一档（约下调 30%~35%）。"""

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
    # 黑装 16 件
    "equip_bumao": {"hp": 60, "defense": 3, "intellect": 5, "agility": 2},
    "equip_bupao": {"hp": 90, "defense": 6, "intellect": 5},
    "equip_shengpijia": {"hp": 90, "defense": 6, "force": 3},
    "equip_buxie": {"hp": 60, "defense": 2, "intellect": 2, "agility": 3},
    "equip_yangpixue": {"hp": 70, "defense": 1, "force": 2, "agility": 5},
    "equip_duanjian": {"hp": 40, "force": 4, "intellect": 3, "agility": 3},
    "equip_changjian": {"hp": 70, "force": 9, "intellect": 2, "agility": 1},
    "equip_duandao": {"hp": 30, "defense": 1, "force": 5, "agility": 2},
    "equip_dakandao": {"hp": 40, "force": 9},
    "equip_changqiang": {"hp": 80, "force": 5, "troop_capacity": 9},
    "equip_baoweiqiang": {"defense": 2, "force": 5, "troop_capacity": 6},
    "equip_changgong": {"force": 6, "agility": 3},
    "equip_fanqugong": {"defense": 2, "force": 6, "agility": 4},
    "equip_niupibian": {"hp": 20, "force": 6, "agility": 3, "luck": 4},
    "equip_zaohongma": {"hp": 20, "defense": 2, "force": 3, "agility": 5},
    "equip_huangbiaoma": {"hp": 90, "defense": 5, "agility": 6},
    # 绿装 19 件
    "equip_tieyekui": {"hp": 120, "defense": 10, "force": 5},
    "equip_yulindin": {"hp": 150, "defense": 7, "force": 1, "agility": 2},
    "equip_baihongkui": {"hp": 90, "defense": 7, "force": 2, "troop_capacity": 6},
    "equip_housipao": {"hp": 140, "defense": 9, "intellect": 6, "agility": 4},
    "equip_shapijia": {"hp": 110, "defense": 8, "force": 4, "agility": 2},
    "equip_gangpianxue": {"hp": 120, "defense": 5, "force": 2, "agility": 6},
    "equip_yanyuxue": {"hp": 80, "defense": 4, "force": 2, "agility": 9},
    "equip_qingmangjian": {"hp": 70, "defense": 3, "force": 9, "agility": 3},
    "equip_duanmajian": {"force": 11, "agility": 5},
    "equip_tongchangdao": {"hp": 90, "defense": 4, "force": 11, "intellect": 2},
    "equip_jingtiedao": {"hp": 70, "defense": 2, "force": 12, "agility": 2},
    "equip_hutoumao": {"defense": 2, "force": 10, "troop_capacity": 9},
    "equip_pansheqiang": {"force": 9, "agility": 3, "troop_capacity": 12},
    "equip_tietaigong": {"defense": 2, "force": 7, "agility": 5},
    "equip_shenbigong": {"force": 10, "agility": 7},
    "equip_jicibian": {"force": 9, "agility": 3, "luck": 5},
    "equip_jiulonggangbian": {"defense": 2, "force": 8, "agility": 6, "luck": 3},
    "equip_mingshejiebian": {"hp": 40, "force": 5, "agility": 3, "luck": 9},
    "equip_dawanma": {"hp": 140, "defense": 7, "agility": 12},
}


def merge_stat_payload(existing_payload: Any, new_stats: dict[str, int]) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(existing_payload) if isinstance(existing_payload, dict) else {}
    for stat in STAT_FIELDS:
        merged.pop(stat, None)
    for stat, value in new_stats.items():
        merged[stat] = int(value)
    return merged


def apply_shop_equipment_tier_downgrade(apps: Any, schema_editor: Any) -> None:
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
        ("gameplay", "0337_mid_autumn_scroll_drop_rates"),
    ]

    operations = [
        migrations.RunPython(
            apply_shop_equipment_tier_downgrade,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
