"""新增九峰匪患蓝色器械「机关牛」与「机关牛图纸」，并同步九峰匪患宝箱与帮会机关兽图纸宝箱。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.game_data.item_catalog import load_item_templates_by_key
from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from gameplay.item_categories import resolve_item_taxonomy
from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

EQUIPMENT_KEY = "equip_jiguanniu"
BLUEPRINT_KEY = "blueprint_jiguanniu"

NEW_ITEM_KEYS: tuple[str, ...] = (
    EQUIPMENT_KEY,
    BLUEPRINT_KEY,
)

UPDATED_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_jiufeng_feihuan",
    "guild_mechanism_blueprint_box_2",
    "guild_mechanism_blueprint_box_3",
)

EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_jiguanniu": {
        "hp": 360,
        "defense": 11,
        "force": 16,
        "troop_stat_bonus": {"dao": {"defense_pct": 0.01}},
        "required_level": 35,
    },
}


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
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
        "rarity": str(entry.get("rarity") or "blue"),
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def _ensure_item_webp(relative_source: str) -> str:
    if not relative_source:
        return ""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "items"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"物品图片不存在：{source_dir / relative_source}")
    target_name = build_deterministic_webp_asset_name("items/", relative_source)
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=(300, 300), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _sync_item_template(obj: Any, fields: dict[str, Any], database: str) -> None:
    changed_fields: list[str] = []
    for field_name, field_value in fields.items():
        if getattr(obj, field_name) != field_value:
            setattr(obj, field_name, field_value)
            changed_fields.append(field_name)
    if changed_fields:
        obj.save(using=database, update_fields=changed_fields)


def apply_jiufeng_jiguanniu_device_and_blueprint(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 创建或同步「机关牛」与「机关牛图纸」物品模板，并同步装备对应的 GearTemplate。
        for key in NEW_ITEM_KEYS:
            entry = entries[key]
            fields = _build_template_fields(entry)
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                image_path = _ensure_item_webp(str(entry.get("image") or ""))
                obj = ItemTemplate.objects.using(database).create(
                    key=key,
                    image=image_path,
                    **fields,
                )
            else:
                if not obj.image:
                    fields["image"] = _ensure_item_webp(str(entry.get("image") or ""))
                _sync_item_template(obj, fields, database)

            slot = EQUIP_SLOT_MAP.get(obj.effect_type)
            if slot:
                gear_defaults = build_gear_template_defaults(obj, slot=slot)
                GearTemplate.objects.using(database).update_or_create(
                    key=obj.key,
                    defaults=gear_defaults,
                )

        # 2. 同步九峰匪患宝箱与帮会机关兽图纸宝箱（保留既有宝箱图标路径）。
        for key in UPDATED_CHEST_KEYS:
            chest_entry = entries.get(key)
            if not chest_entry:
                continue
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                continue
            _sync_item_template(obj, _build_template_fields(chest_entry), database)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0369_ceyin_heji_cooldown_and_troop_trigger"),
    ]

    operations = [
        migrations.RunPython(
            apply_jiufeng_jiguanniu_device_and_blueprint,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
