"""新增 3 张竞技场角斗士器械图纸模板，并同步 28 件器械按兵种特点定制的护院加成效果。"""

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

NEW_GLADIATOR_BLUEPRINT_KEYS: tuple[str, ...] = (
    "blueprint_qingtongzhijiaodoushi",
    "blueprint_baiyinzhijiaodoushi",
    "blueprint_huangjinzhijiaodoushi",
)

ALL_DEVICE_KEYS: tuple[str, ...] = (
    # green
    "equip_tongchanjiguan",
    "equip_jiguanquan",
    "equip_xiaoxingjiguanshu",
    "equip_mujiaxi",
    "equip_qingtongzhijiaodoushi",
    # blue
    "equip_qingji",
    "equip_jiguanchuniao",
    "equip_jixiemao",
    "equip_jiguanniu",
    "equip_tiebitanglang",
    "equip_zhinanche",
    "equip_baiyinzhijiaodoushi",
    "equip_kuileimuren",
    # purple
    "equip_kuileiren",
    "equip_muniuliuma",
    "equip_jiguanxiong",
    "equip_yazi",
    "equip_bifang",
    "equip_taotieding",
    "equip_huangjinzhijiaodoushi",
    "equip_xuanwujigui",
    # orange
    "equip_feiyuan",
    "equip_baxia",
    "equip_qiongqi",
    "equip_baize",
    "equip_chixiaojifeng",
    "equip_mojiajiguanren",
    "equip_zhuyan",
)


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


def apply_device_bonuses_and_gladiator_blueprints(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 创建或幂等同步 3 张竞技场角斗士器械图纸模板及图标。
        for key in NEW_GLADIATOR_BLUEPRINT_KEYS:
            entry = entries[key]
            fields = _build_template_fields(entry)
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                image_path = _ensure_item_webp(str(entry.get("image") or ""))
                ItemTemplate.objects.using(database).create(
                    key=key,
                    image=image_path,
                    **fields,
                )
            else:
                if not obj.image:
                    fields["image"] = _ensure_item_webp(str(entry.get("image") or ""))
                _sync_item_template(obj, fields, database)

        # 2. 同步既有器械的 effect_payload（保留线上已有图标路径），并保持 GearTemplate 元数据一致。
        for key in ALL_DEVICE_KEYS:
            device_entry = entries.get(key)
            if not device_entry:
                continue
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                continue
            _sync_item_template(obj, {"effect_payload": deepcopy(device_entry.get("effect_payload") or {})}, database)
            slot = EQUIP_SLOT_MAP.get(obj.effect_type)
            if slot:
                gear_defaults = build_gear_template_defaults(obj, slot=slot)
                GearTemplate.objects.using(database).update_or_create(
                    key=obj.key,
                    defaults=gear_defaults,
                )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0392_rebalance_blue_skill_book_prices"),
    ]

    operations = [
        migrations.RunPython(
            apply_device_bonuses_and_gladiator_blueprints,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
