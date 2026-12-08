"""姓氏传说之“李”与“张”奖励补强、原副本紫装/秘术池精简，并清空三位姓氏召唤门客的默认初始技能。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy

UPDATED_MISSION_KEYS: tuple[str, ...] = (
    "surname_legend_li",
    "surname_legend_zhang",
)

UPDATED_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_surname_legend_li",
    "mission_chest_v3_surname_legend_zhang",
    "mission_chest_v3_dongtian_fudi",
    "mission_chest_v3_simian_chuge",
    "mission_chest_v3_sishui_huaxiong_chengwei",
)

CLEARED_INITIAL_SKILL_GUEST_KEYS: tuple[str, ...] = (
    "hero_li_lizhen",
    "hero_heishan_laoyao",
    "hero_zhang_hui",
)


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    if relative_path == "item_templates.yaml":
        from core.game_data.item_catalog import load_item_templates_payload

        return load_item_templates_payload(yaml_path)
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _build_chest_fields(entry: dict[str, Any]) -> dict[str, Any]:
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
        "storage_space": int(entry.get("storage_space") or 5),
        "is_usable": bool(entry.get("is_usable", True)),
    }


def sync_surname_mission_drops(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")

    missions_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("mission_templates.yaml").get("missions") or [])
        if isinstance(row, dict) and row.get("key")
    }
    items_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("item_templates.yaml").get("items") or [])
        if isinstance(row, dict) and row.get("key")
    }

    with transaction.atomic(using=database):
        # 1. 同步两个姓氏任务的 drop_table（补充基础银两，保留其他字段）
        for mission_key in UPDATED_MISSION_KEYS:
            entry = missions_by_key.get(mission_key)
            if not entry:
                continue
            mission = MissionTemplate.objects.using(database).filter(key=mission_key).first()
            if mission is None:
                continue
            new_drop_table = deepcopy(entry.get("drop_table") or {})
            if mission.drop_table != new_drop_table:
                mission.drop_table = new_drop_table
                mission.save(using=database, update_fields=["drop_table"])

        # 2. 同步李氏/张氏宝箱与三个减负原副本宝箱（保留既有图标路径，仅更新配置字段）
        for chest_key in UPDATED_CHEST_KEYS:
            entry = items_by_key.get(chest_key)
            if not entry:
                continue
            chest = ItemTemplate.objects.using(database).filter(key=chest_key).first()
            if chest is None:
                continue
            fields = _build_chest_fields(entry)
            changed_fields: list[str] = []
            for field_name, field_value in fields.items():
                if getattr(chest, field_name) != field_value:
                    setattr(chest, field_name, field_value)
                    changed_fields.append(field_name)
            if changed_fields:
                chest.save(using=database, update_fields=changed_fields)

        # 3. 清空李利贞、黑山老妖、张挥三位召唤门客模板的自带初始技能（不影响玩家既有门客）
        for guest_key in CLEARED_INITIAL_SKILL_GUEST_KEYS:
            guest = GuestTemplate.objects.using(database).filter(key=guest_key).first()
            if guest is not None:
                guest.initial_skills.clear()

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0304_surname_zhang_mission"),
    ]

    operations = [
        migrations.RunPython(sync_surname_mission_drops, migrations.RunPython.noop, atomic=True),
    ]
