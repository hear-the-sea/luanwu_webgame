"""同步帮会高阶装备箱（紫装箱/精铸装备箱/宗师秘匣）的收束池子与文案至既有模板记录。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy

UPDATED_GUILD_GEAR_BOX_KEYS: tuple[str, ...] = (
    "guild_gear_box_purple",
    "guild_gear_box_refined_purple",
    "guild_gear_box_master",
)


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return {
        str(entry["key"]): entry
        for entry in (payload.get("items") or [])
        if isinstance(entry, dict) and entry.get("key")
    }


def _build_template_fields(entry: dict[str, Any]) -> dict[str, Any]:
    effect_type = str(entry.get("effect_type") or "loot_box")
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
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def sync_guild_gear_box_pools(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        for key in UPDATED_GUILD_GEAR_BOX_KEYS:
            entry = entries.get(key)
            if not entry:
                continue
            obj = ItemTemplate.objects.using(database).filter(key=key).first()
            if obj is None:
                continue
            fields = _build_template_fields(entry)
            changed_fields: list[str] = []
            for field_name, field_value in fields.items():
                if getattr(obj, field_name) != field_value:
                    setattr(obj, field_name, field_value)
                    changed_fields.append(field_name)
            if changed_fields:
                obj.save(using=database, update_fields=changed_fields)


class Migration(migrations.Migration):
    dependencies = [
        ("guilds", "0046_sync_weekly_boss_relic_chest_rewards"),
    ]

    operations = [
        migrations.RunPython(sync_guild_gear_box_pools, migrations.RunPython.noop, atomic=True),
    ]
