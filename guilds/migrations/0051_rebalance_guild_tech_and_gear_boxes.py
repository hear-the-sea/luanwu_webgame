"""将装备锻造科技平滑收敛为3级，并同步既有帮会装备箱的奖池、文案与仓库兑换价。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy

EQUIPMENT_FORGE_TECH_KEY = "forging_equipment_forge"
EQUIPMENT_FORGE_NEW_MAX_LEVEL = 3

UPDATED_GUILD_GEAR_BOX_KEYS: tuple[str, ...] = (
    "guild_gear_box_refined_purple",
    "guild_gear_box_master",
)

UPDATED_WAREHOUSE_CONTRIBUTION_COSTS: dict[str, int] = {
    "guild_gear_box_refined_purple": 2000,
    "guild_gear_box_master": 3500,
}


def _map_legacy_equipment_forge_level(old_level: int) -> int:
    """按原10级装备锻造已解锁的箱子档位无损映射至新3级体系。"""
    level = max(0, int(old_level or 0))
    if level == 0:
        return 0
    if level <= 6:
        return 1
    if level <= 8:
        return 2
    return 3


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    from core.game_data.item_catalog import load_item_templates_by_key

    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    return load_item_templates_by_key(yaml_path)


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


def rebalance_guild_tech_and_gear_boxes(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuildTechnology = apps.get_model("guilds", "GuildTechnology")
    GuildWarehouse = apps.get_model("guilds", "GuildWarehouse")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 将既有 10 级装备锻造科技平滑收敛至 3 级（重复执行保持幂等）。
        for tech in GuildTechnology.objects.using(database).filter(tech_key=EQUIPMENT_FORGE_TECH_KEY):
            if int(tech.max_level or 0) > EQUIPMENT_FORGE_NEW_MAX_LEVEL:
                new_level = _map_legacy_equipment_forge_level(int(tech.level or 0))
            else:
                new_level = min(max(0, int(tech.level or 0)), EQUIPMENT_FORGE_NEW_MAX_LEVEL)
            changed_fields: list[str] = []
            if tech.level != new_level:
                tech.level = new_level
                changed_fields.append("level")
            if tech.max_level != EQUIPMENT_FORGE_NEW_MAX_LEVEL:
                tech.max_level = EQUIPMENT_FORGE_NEW_MAX_LEVEL
                changed_fields.append("max_level")
            if changed_fields:
                tech.save(using=database, update_fields=changed_fields)

        # 2. 同步既有帮会仓库中精铸箱与宗师秘匣的兑换贡献价。
        for item_key, new_cost in UPDATED_WAREHOUSE_CONTRIBUTION_COSTS.items():
            GuildWarehouse.objects.using(database).filter(item_key=item_key).exclude(contribution_cost=new_cost).update(
                contribution_cost=new_cost
            )

        # 3. 同步帮会精铸装备箱与帮会宗师秘匣的奖池概率和文案（保留既有图片）。
        for key in UPDATED_GUILD_GEAR_BOX_KEYS:
            entry = entries.get(key)
            if not entry:
                continue
            obj = ItemTemplate.objects.using(database).filter(key=key).first()
            if obj is None:
                continue
            fields = _build_template_fields(entry)
            changed_fields = []
            for field_name, field_value in fields.items():
                if getattr(obj, field_name) != field_value:
                    setattr(obj, field_name, field_value)
                    changed_fields.append(field_name)
            if changed_fields:
                obj.save(using=database, update_fields=changed_fields)


class Migration(migrations.Migration):
    dependencies = [
        ("guilds", "0050_add_guild_log_indexes"),
    ]

    operations = [
        migrations.RunPython(rebalance_guild_tech_and_gear_boxes, migrations.RunPython.noop, atomic=True),
    ]
