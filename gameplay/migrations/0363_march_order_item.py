"""新增庄园行军令截止时间字段并同步「行军令」道具模板与专属图标。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import migrations, models, transaction

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from gameplay.item_categories import resolve_item_taxonomy

MARCH_ORDER_ITEM_KEY = "march_order"


def _ensure_item_webp(relative_source: str) -> str:
    if not relative_source:
        return ""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "items"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"行军令道具图标不存在：{source_dir / relative_source}")
    target_name = build_deterministic_webp_asset_name("items/", relative_source)
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=(300, 300), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _build_item_fields(entry: dict[str, Any], image_path: str) -> dict[str, Any]:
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
        "tradeable": bool(entry.get("tradeable", True)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", True)),
        "image": image_path,
    }


def apply_march_order_item(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    items_payload = load_item_templates_payload(Path(settings.BASE_DIR) / "data" / "item_templates.yaml")
    entries = {
        str(row["key"]): row for row in (items_payload.get("items") or []) if isinstance(row, dict) and row.get("key")
    }
    entry = entries[MARCH_ORDER_ITEM_KEY]
    image_path = _ensure_item_webp(str(entry.get("image") or ""))
    with transaction.atomic(using=database):
        ItemTemplate.objects.using(database).update_or_create(
            key=MARCH_ORDER_ITEM_KEY,
            defaults=_build_item_fields(entry, image_path),
        )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0362_qiannv_drop_rate_rebalance"),
    ]

    operations = [
        migrations.AddField(
            model_name="manor",
            name="march_order_until",
            field=models.DateTimeField(
                blank=True,
                help_text="使用行军令后24小时内所有个人出征时间减少20%",
                null=True,
                verbose_name="行军令截止时间",
            ),
        ),
        migrations.RunPython(
            apply_march_order_item,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
