"""新增通用紫色被动技能「以逸待劳」及技能书《以逸待劳》秘术，并同步被动技能宝箱池。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.db import migrations, transaction

from core.game_data.item_catalog import load_item_templates_payload

YIYI_SKILL_KEY = "yiyi_dailao"
YIYI_BOOK_KEY = "book_yiyi_dailao"
PASSIVE_BOX_KEY = "passive_skill_book_box"


def _load_yaml(relative_path: str) -> dict[str, Any]:
    path = Path(settings.BASE_DIR) / "data" / relative_path
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def _build_skill_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "rarity": str(entry.get("rarity") or "purple"),
        "description": str(entry.get("description") or ""),
        "base_power": int(entry.get("base_power", 0)),
        "base_probability": float(entry.get("base_probability", 0.0)),
        "kind": str(entry.get("kind") or "passive"),
        "status_effect": str(entry.get("status_effect") or ""),
        "status_probability": float(entry.get("status_probability", 0.0)),
        "status_duration": int(entry.get("status_duration", 1)),
        "damage_formula": deepcopy(entry.get("damage_formula") or {}),
        "passive_config": deepcopy(entry.get("passive_config") or {}),
        "required_level": int(entry.get("required_level", 0)),
        "required_force": int(entry.get("required_force", 0)),
        "required_intellect": int(entry.get("required_intellect", 0)),
        "required_defense": int(entry.get("required_defense", 0)),
        "required_agility": int(entry.get("required_agility", 0)),
        "targets": int(entry.get("targets", 1)),
    }


def apply_yiyi_dailao_skill_and_book(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
    items_payload = load_item_templates_payload(Path(settings.BASE_DIR) / "data" / "item_templates.yaml")
    items_by_key = {
        str(row["key"]): row for row in (items_payload.get("items") or []) if isinstance(row, dict) and row.get("key")
    }

    skill_entry = skills_by_key[YIYI_SKILL_KEY]
    book_entry = items_by_key[YIYI_BOOK_KEY]
    box_entry = items_by_key.get(PASSIVE_BOX_KEY)

    with transaction.atomic(using=database):
        Skill.objects.using(database).update_or_create(
            key=YIYI_SKILL_KEY,
            defaults=_build_skill_defaults(skill_entry),
        )

        reference_image = "items/skill3.webp"
        for ref_key in ("book_comrade_command", "book_desperate_beast", "book_bloodthirsty_fury"):
            reference = ItemTemplate.objects.using(database).filter(key=ref_key).only("image").first()
            if reference is not None and reference.image and reference.image.name:
                reference_image = str(reference.image.name)
                break

        book_defaults: dict[str, Any] = {
            "name": str(book_entry["name"]),
            "description": str(book_entry.get("description") or ""),
            "effect_type": str(book_entry.get("effect_type") or "skill_book"),
            "category": str(book_entry.get("category") or "guest_growth"),
            "subcategory": str(book_entry.get("subcategory") or "skill_book"),
            "effect_payload": deepcopy(book_entry.get("effect_payload") or {}),
            "icon": str(book_entry.get("icon") or ""),
            "rarity": str(book_entry.get("rarity") or "purple"),
            "tradeable": bool(book_entry.get("tradeable", True)),
            "default_bound": bool(book_entry.get("default_bound", False)),
            "price": int(book_entry.get("price", 680000)),
            "storage_space": int(book_entry.get("storage_space", 125)),
            "is_usable": bool(book_entry.get("is_usable", False)),
            "image": reference_image,
        }
        ItemTemplate.objects.using(database).update_or_create(
            key=YIYI_BOOK_KEY,
            defaults=book_defaults,
        )

        if box_entry is not None:
            box_obj = ItemTemplate.objects.using(database).filter(key=PASSIVE_BOX_KEY).first()
            if box_obj is not None:
                box_obj.effect_payload = deepcopy(box_entry.get("effect_payload") or {})
                box_obj.save(using=database, update_fields=["effect_payload"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0383_sync_item_sell_price_fixes"),
        ("guests", "0123_diaochan_exclusive_passive_skill"),
    ]

    operations = [
        migrations.RunPython(
            apply_yiyi_dailao_skill_and_book,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
