"""将门客技能书科技平滑收敛为3级，并同步3级体系帮会装备箱与技能书箱的奖池、文案及仓库兑换价。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy
from guilds.technology_tree import TECHNOLOGY_ROUTES, is_technology_route_complete

SKILL_BOOKS_TECH_KEY = "hero_skill_books"
SKILL_BOOKS_NEW_MAX_LEVEL = 3

UPDATED_GUILD_BOX_KEYS: tuple[str, ...] = (
    "guild_gear_box_blue",
    "guild_gear_box_refined_purple",
    "guild_gear_box_master",
    "guild_skill_book_box_blue",
    "guild_skill_book_box_refined",
    "guild_skill_book_box_master",
)

UPDATED_WAREHOUSE_CONTRIBUTION_COSTS: dict[str, int] = {
    "guild_gear_box_blue": 500,
    "guild_gear_box_refined_purple": 1500,
    "guild_gear_box_master": 3000,
    "guild_skill_book_box_blue": 300,
    "guild_skill_book_box_refined": 1000,
    "guild_skill_book_box_master": 2000,
}


def _map_legacy_skill_books_level(old_level: int) -> int:
    """按原10级门客技能书已解锁的箱子档位无损映射至新3级体系。"""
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


def rebalance_guild_skill_and_gear_boxes_3tier(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Guild = apps.get_model("guilds", "Guild")
    GuildTechnology = apps.get_model("guilds", "GuildTechnology")
    GuildWarehouse = apps.get_model("guilds", "GuildWarehouse")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 将既有 10 级门客技能书科技平滑收敛至 3 级（重复执行保持幂等）。
        for tech in GuildTechnology.objects.using(database).filter(tech_key=SKILL_BOOKS_TECH_KEY):
            if int(tech.max_level or 0) > SKILL_BOOKS_NEW_MAX_LEVEL:
                new_level = _map_legacy_skill_books_level(int(tech.level or 0))
            else:
                new_level = min(max(0, int(tech.level or 0)), SKILL_BOOKS_NEW_MAX_LEVEL)
            changed_fields: list[str] = []
            if tech.level != new_level:
                tech.level = new_level
                changed_fields.append("level")
            if tech.max_level != SKILL_BOOKS_NEW_MAX_LEVEL:
                tech.max_level = SKILL_BOOKS_NEW_MAX_LEVEL
                changed_fields.append("max_level")
            if changed_fields:
                tech.save(using=database, update_fields=changed_fields)

        # 1.5 若因 0051/0052 压缩（原 9/10 级 -> 3/3 满级）导致当前在研锻造系或英雄系整条路线已满级，同步结算完成态。
        affected_routes = {route["key"]: route for route in TECHNOLOGY_ROUTES if route["key"] in {"forging", "hero"}}
        for guild in Guild.objects.using(database).filter(active_technology_route__in=tuple(affected_routes)):
            route = affected_routes.get(str(guild.active_technology_route or ""))
            if route is None:
                continue
            route_levels = {
                key: int(level or 0)
                for key, level in GuildTechnology.objects.using(database)
                .filter(guild_id=guild.pk, tech_key__in=[node["key"] for node in route["nodes"]])
                .values_list("tech_key", "level")
            }
            if is_technology_route_complete(route, route_levels):
                completed_routes = list(guild.completed_technology_routes or [])
                if route["key"] not in completed_routes:
                    completed_routes.append(route["key"])
                guild.completed_technology_routes = completed_routes
                guild.active_technology_route = ""
                guild.save(using=database, update_fields=["completed_technology_routes", "active_technology_route"])

        # 2. 同步既有帮会仓库中 6 个现役装备箱与技能书箱的兑换贡献价。
        for item_key, new_cost in UPDATED_WAREHOUSE_CONTRIBUTION_COSTS.items():
            GuildWarehouse.objects.using(database).filter(item_key=item_key).exclude(contribution_cost=new_cost).update(
                contribution_cost=new_cost
            )

        # 3. 同步 6 个现役帮会箱的奖池概率、单箱抽数与文案（保留既有图片）。
        for key in UPDATED_GUILD_BOX_KEYS:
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
        ("guilds", "0051_rebalance_guild_tech_and_gear_boxes"),
        ("gameplay", "0340_qiuxi_duan_queqiao_mission"),
    ]

    operations = [
        migrations.RunPython(rebalance_guild_skill_and_gear_boxes_3tier, migrations.RunPython.noop, atomic=True),
    ]
