"""新增「逍遥卡」道具模板与专属图标，并同步逍遥山庄建筑说明。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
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

XIAOYAO_CARD_ITEM_KEY = "xiaoyao_card"
XIAOYAO_BUILDING_KEY = "xiaoyao_shanzhuang"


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
        "rarity": str(entry.get("rarity") or "purple"),
        "tradeable": bool(entry.get("tradeable", True)),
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


def _load_xiaoyao_building_description() -> str:
    yaml_path = Path(settings.BASE_DIR) / "data" / "building_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    for row in payload.get("buildings") or []:
        if isinstance(row, dict) and str(row.get("key") or "") == XIAOYAO_BUILDING_KEY:
            return str(row.get("description") or "")
    return ""


def apply_xiaoyao_card_item_and_description(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    BuildingType = apps.get_model("gameplay", "BuildingType")

    items_by_key = load_item_templates_by_key(Path(settings.BASE_DIR) / "data" / "item_templates.yaml")
    entry = items_by_key[XIAOYAO_CARD_ITEM_KEY]
    building_description = _load_xiaoyao_building_description()

    with transaction.atomic(using=database):
        fields = _build_template_fields(entry)
        fields["image"] = _ensure_item_webp(str(entry.get("image") or ""))
        ItemTemplate.objects.using(database).update_or_create(
            key=XIAOYAO_CARD_ITEM_KEY,
            defaults=fields,
        )

        if building_description:
            building_type = (
                BuildingType.objects.using(database).select_for_update().filter(key=XIAOYAO_BUILDING_KEY).first()
            )
            if building_type is not None and building_type.description != building_description:
                building_type.description = building_description
                building_type.save(using=database, update_fields=["description"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0385_mythic_devices_and_blueprints"),
    ]

    operations = [
        migrations.RunPython(
            apply_xiaoyao_card_item_and_description,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
