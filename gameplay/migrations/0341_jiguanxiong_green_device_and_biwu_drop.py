"""将机关熊与机关熊图纸调整为绿色品质并重平衡属性，同步比武招亲/汜水关及帮会机关兽图纸宝箱。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy
from guests.guest_rules import compute_guest_max_hp

_CALIBRATION_275: Any = import_module("gameplay.migrations.0275_equipment_balance_calibration")
STAT_FIELDS: dict[str, str] = dict(_CALIBRATION_275.STAT_FIELDS)
AFFIXES: tuple[str, ...] = tuple(_CALIBRATION_275.AFFIXES)

EQUIPMENT_KEY = "equip_jiguanxiong"

EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_jiguanxiong": {
        "troop_stat_bonus": {"quan": {"attack_pct": 0.005}},
        "required_level": 15,
        "hp": 260,
        "force": 14,
        "defense": 6,
        "agility": 4,
    },
}

SYNCED_ITEM_KEYS: tuple[str, ...] = (
    "blueprint_jiguanxiong",
    "mission_chest_v3_biwu_zhaoqin",
    "mission_chest_v3_sishui_huaxiong_chengwei",
    "guild_mechanism_blueprint_box_1",
    "guild_mechanism_blueprint_box_2",
    "guild_mechanism_blueprint_box_3",
    "guild_mechanism_blueprint_box_4",
    "guild_mechanism_blueprint_box_5",
)


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    from core.game_data.item_catalog import load_item_templates_by_key

    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    return load_item_templates_by_key(yaml_path)


def _build_template_fields(entry: dict[str, Any]) -> dict[str, Any]:
    effect_type = str(entry.get("effect_type") or "tool")
    effect_payload = deepcopy(entry.get("effect_payload") or {})
    category, subcategory = resolve_item_taxonomy(
        category=entry.get("category"),
        subcategory=entry.get("subcategory"),
        key=str(entry.get("key") or ""),
        effect_type=effect_type,
        effect_payload=effect_payload,
    )
    return {
        "name": str(entry.get("name") or ""),
        "description": str(entry.get("description") or ""),
        "effect_type": effect_type,
        "category": category,
        "subcategory": subcategory,
        "effect_payload": effect_payload,
        "rarity": str(entry.get("rarity") or "green"),
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def _sync_item_template(obj: Any, fields: dict[str, Any], database: str) -> None:
    changed_fields: list[str] = []
    for field_name, field_value in fields.items():
        if getattr(obj, field_name) != field_value:
            setattr(obj, field_name, field_value)
            changed_fields.append(field_name)
    if changed_fields:
        obj.save(using=database, update_fields=changed_fields)


def apply_jiguanxiong_green_device_and_biwu_drop(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 统一锁序：庄园 -> 物品模板 -> 装备模板 -> 门客装备 -> 门客。
        list(Manor.objects.using(database).select_for_update().order_by("pk").values_list("pk", flat=True))

        # 1. 同步图纸、任务宝箱与帮会机关兽图纸宝箱模板（保留既有图片）。
        for key in SYNCED_ITEM_KEYS:
            entry = entries.get(key)
            if not entry:
                continue
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                continue
            _sync_item_template(obj, _build_template_fields(entry), database)

        # 2. 同步机关熊本体与潜在词缀变体的 ItemTemplate。
        equip_entry = entries.get(EQUIPMENT_KEY)
        if not equip_entry:
            return
        equip_fields = _build_template_fields(equip_entry)
        base_item = ItemTemplate.objects.using(database).select_for_update().filter(key=EQUIPMENT_KEY).first()
        payloads: dict[str, dict[str, Any]] = {EQUIPMENT_KEY: deepcopy(equip_fields["effect_payload"])}
        if base_item is not None:
            _sync_item_template(base_item, equip_fields, database)

            limit = ItemTemplate._meta.get_field("key").max_length or 50
            variant_map = {_CALIBRATION_275._affix_key(EQUIPMENT_KEY, affix, limit): affix for affix in AFFIXES}
            for variant in (
                ItemTemplate.objects.using(database).select_for_update().filter(key__in=variant_map).order_by("pk")
            ):
                affix = variant_map[variant.key]
                variant_payload = _CALIBRATION_275._affix_payload(base_item, affix)
                payloads[variant.key] = variant_payload
                variant_fields = {
                    "rarity": equip_fields["rarity"],
                    "price": equip_fields["price"],
                    "storage_space": equip_fields["storage_space"],
                    "effect_payload": variant_payload,
                }
                _sync_item_template(variant, variant_fields, database)

        # 3. 同步 GearTemplate 的稀有度、等级需求与属性，并校准已穿戴门客的数值。
        target_rarity = equip_fields["rarity"]
        target_required_level = int(equip_fields["effect_payload"].get("required_level") or 1)
        stat_changes: dict[int, tuple[Any, dict[str, int]]] = {}
        meta_changes: list[Any] = []
        for gear_tpl in (
            GearTemplate.objects.using(database).select_for_update().filter(key__in=payloads).order_by("pk")
        ):
            payload = payloads[gear_tpl.key]
            new_stats = {stat: int(payload[stat]) for stat in STAT_FIELDS if stat in payload}
            stats_changed = (gear_tpl.extra_stats or {}) != new_stats
            meta_changed = gear_tpl.rarity != target_rarity or int(gear_tpl.required_level) != target_required_level
            if stats_changed:
                stat_changes[gear_tpl.pk] = (gear_tpl, new_stats)
            if meta_changed:
                gear_tpl.rarity = target_rarity
                gear_tpl.required_level = target_required_level
                meta_changes.append(gear_tpl)

        if stat_changes:
            affected_gears = list(
                GearItem.objects.using(database)
                .select_for_update()
                .filter(template_id__in=stat_changes, guest_id__isnull=False)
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
                gear_tpl, new_stats = stat_changes[gear.template_id]
                old_stats = gear_tpl.extra_stats or {}
                for stat, field in STAT_FIELDS.items():
                    delta = new_stats.get(stat, 0) - int(old_stats.get(stat, 0))
                    if delta:
                        setattr(guest, field, max(0, int(getattr(guest, field)) + delta))
                        updates[guest.pk].add(field)

            for gear_tpl, new_stats in stat_changes.values():
                gear_tpl.extra_stats = new_stats
                gear_tpl.save(using=database, update_fields=["extra_stats", "rarity", "required_level"])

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

        for gear_tpl in meta_changes:
            if gear_tpl.pk not in stat_changes:
                gear_tpl.save(using=database, update_fields=["rarity", "required_level"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0340_qiuxi_duan_queqiao_mission"),
    ]

    operations = [
        migrations.RunPython(
            apply_jiguanxiong_green_device_and_biwu_drop,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
