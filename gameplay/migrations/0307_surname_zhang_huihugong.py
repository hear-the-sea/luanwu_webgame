"""新增姓氏传说之“张”专属橙色入门武器「挥弧弓」，并将其加入张氏宝箱独立掉落组。"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import compress_and_resize_image
from gameplay.item_categories import resolve_item_taxonomy
from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

WEAPON_KEY = "equip_huihugong"
CHEST_KEY = "mission_chest_v3_surname_legend_zhang"
EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    WEAPON_KEY: {
        "required_level": 65,
        "hp": 120,
        "defense": 5,
        "force": 35,
        "agility": 20,
        "troop_capacity": 30,
    },
}


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return {str(row["key"]): row for row in (payload.get("items") or []) if isinstance(row, dict) and row.get("key")}


def _store_compressed_webp(key: str, relative_source: str) -> str:
    if not relative_source:
        return ""
    source = Path(settings.BASE_DIR) / "data" / "images" / "items" / relative_source
    if not source.is_file():
        raise FileNotFoundError(f"挥弧弓图片不存在：{source}")
    digest = hashlib.sha256(b"surname-zhang-huihugong-v1:items:webp:200x200:85:" + source.read_bytes()).hexdigest()[:24]
    target = f"items/surname_zhang/{key}_{digest}.webp"
    if not default_storage.exists(target):
        content, _ = compress_and_resize_image(source, max_size=(200, 200), quality=85, convert_to_webp=True)
        target = default_storage.save(target, content)
    return target


def _build_item_fields(entry: dict[str, Any], *, default_effect_type: str, default_rarity: str) -> dict[str, Any]:
    effect_type = str(entry.get("effect_type") or default_effect_type)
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
        "rarity": str(entry.get("rarity") or default_rarity),
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def sync_surname_zhang_huihugong(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")

    items_by_key = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 创建或同步橙色武器「挥弧弓」ItemTemplate、压缩 WebP 图标及对应 GearTemplate
        weapon_entry = items_by_key[WEAPON_KEY]
        weapon_defaults = _build_item_fields(
            weapon_entry,
            default_effect_type="equip_weapon",
            default_rarity="orange",
        )
        weapon_defaults["image"] = _store_compressed_webp(
            WEAPON_KEY,
            str(weapon_entry.get("image") or ""),
        )
        weapon_item, _ = ItemTemplate.objects.using(database).update_or_create(
            key=WEAPON_KEY,
            defaults=weapon_defaults,
        )
        slot = EQUIP_SLOT_MAP.get(weapon_item.effect_type)
        if slot:
            gear_defaults = build_gear_template_defaults(weapon_item, slot=slot)
            GearTemplate.objects.using(database).update_or_create(
                key=weapon_item.key,
                defaults=gear_defaults,
            )

        # 2. 更新张氏宝箱配置与文案（保留既有宝箱图标路径）
        chest_entry = items_by_key.get(CHEST_KEY)
        if chest_entry:
            chest = ItemTemplate.objects.using(database).filter(key=CHEST_KEY).first()
            if chest is not None:
                chest_fields = _build_item_fields(
                    chest_entry,
                    default_effect_type="loot_box",
                    default_rarity="purple",
                )
                changed_fields: list[str] = []
                for field_name, field_value in chest_fields.items():
                    if getattr(chest, field_name) != field_value:
                        setattr(chest, field_name, field_value)
                        changed_fields.append(field_name)
                if changed_fields:
                    chest.save(using=database, update_fields=changed_fields)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0306_rebalance_kunlun_fengtian_tan"),
        ("guests", "0104_sync_rarity_conversion_base_stats"),
    ]

    operations = [
        migrations.RunPython(sync_surname_zhang_huihugong, migrations.RunPython.noop, atomic=True),
    ]
