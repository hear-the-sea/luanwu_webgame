"""新增初级过渡任务「英雄救美」、花旦/老生/武丑敌将、小美/孙阿牛门客与门客卡，并调整比武招亲宝箱霓裳绿装归属。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from gameplay.item_categories import resolve_item_taxonomy
from guests.avatar import get_guest_avatar_asset_name
from guests.growth_rules import RARITY_HP_PROFILES

NEW_GUEST_KEYS: tuple[str, ...] = (
    "orig_sun_aniu",
    "orig_xiaomei",
    "task_yingxiong_huadan",
    "task_yingxiong_laosheng",
    "task_yingxiong_wuchou",
)

NEW_ITEM_KEYS: tuple[str, ...] = (
    "sun_aniu_guest_card",
    "xiaomei_guest_card",
    "mission_chest_v3_yingxiong_jiumei",
)

MOVED_BIWU_EQUIPMENT_KEYS: tuple[str, ...] = (
    "equip_nichangyuyi",
    "equip_nichangwuxie",
)

SHIFTED_JUNIOR_DISPLAY_ORDER: dict[str, tuple[int, int]] = {
    "wulongshan": (4, 5),
    "wagangzhai": (5, 6),
    "biwu_zhaoqin": (6, 7),
    "jiguanshou_chuxian": (7, 8),
    "taozi_fenban": (8, 9),
    "yaolu_hujing": (9, 10),
}


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(yaml_path)
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _ensure_deterministic_webp(
    *,
    kind: str,
    relative_source: str,
    max_size: tuple[int, int],
) -> str:
    if not relative_source:
        return ""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / kind
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"英雄救美图片不存在：{source_dir / relative_source}")
    target_name = (
        get_guest_avatar_asset_name(relative_source)
        if kind == "guests"
        else build_deterministic_webp_asset_name("items/", relative_source)
    )
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=max_size, quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _build_guest_defaults(
    entry: dict[str, Any],
    rarity: str,
    attribute_profiles: dict[str, Any],
    avatar_path: str,
) -> dict[str, Any]:
    archetype = str(entry.get("archetype") or "military")
    stats = entry.get("custom_stats") or (attribute_profiles.get(rarity) or {}).get(archetype) or {}
    hp_profile = RARITY_HP_PROFILES.get(rarity, {"base": 600})
    return {
        "name": str(entry["name"]),
        "archetype": archetype,
        "rarity": rarity,
        "base_attack": int(stats.get("force", entry.get("base_attack", 100))),
        "base_intellect": int(stats.get("intellect", entry.get("base_intellect", 100))),
        "base_defense": int(stats.get("defense", entry.get("base_defense", 100))),
        "base_agility": int(stats.get("agility", entry.get("base_agility", 80))),
        "base_luck": int(stats.get("luck", entry.get("base_luck", 50))),
        "base_hp": int(stats.get("base_hp", entry.get("base_hp", hp_profile["base"]))),
        "flavor": str(entry.get("flavor") or ""),
        "default_gender": str(entry.get("default_gender") or "unknown"),
        "default_morality": int(entry.get("default_morality", 70)),
        "recruitable": bool(entry.get("recruitable", False)),
        "is_hermit": bool(entry.get("is_hermit", False)),
        "is_world_unique": bool(entry.get("is_world_unique", False)),
        "growth_range": deepcopy(entry.get("growth_range") or []),
        "attribute_weights": deepcopy(entry.get("attribute_weights") or {}),
        "avatar": avatar_path,
    }


def _build_item_fields(entry: dict[str, Any]) -> dict[str, Any]:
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
        "rarity": str(entry.get("rarity") or "green"),
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def _build_mission_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "display_order": int(entry.get("display_order", 1000)),
        "difficulty": str(entry.get("difficulty") or "junior"),
        "description": str(entry.get("description") or ""),
        "battle_type": str(entry.get("battle_type") or "task1"),
        "is_defense": bool(entry.get("is_defense", False)),
        "guest_only": bool(entry.get("guest_only", False)),
        "enemy_guests": deepcopy(entry.get("enemy_guests") or []),
        "enemy_troops": deepcopy(entry.get("enemy_troops") or {}),
        "enemy_technology": deepcopy(entry.get("enemy_technology") or {}),
        "entry_cost": deepcopy(entry.get("entry_cost") or {}),
        "drop_table": deepcopy(entry.get("drop_table") or {}),
        "probability_drop_table": deepcopy(entry.get("probability_drop_table") or {}),
        "available_weekdays": deepcopy(entry.get("available_weekdays") or []),
        "base_travel_time": int(entry.get("base_travel_time", 1200)),
        "daily_limit": int(entry.get("daily_limit", 3)),
        "mission_card_daily_limit": int(entry.get("mission_card_daily_limit", 3)),
    }


def _update_biwu_chest_equipment_pool(ItemTemplate: Any, database: str, *, remove_nichang: bool) -> None:
    chest = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_biwu_zhaoqin").first()
    if chest is None or not isinstance(chest.effect_payload, dict):
        return
    payload = deepcopy(chest.effect_payload)
    groups = payload.get("random_item_groups")
    if not isinstance(groups, list):
        return
    changed = False
    for group in groups:
        if str(group.get("label") or "") != "biwu_equipment_pool":
            continue
        choices = group.get("choices")
        if not isinstance(choices, list):
            continue
        if remove_nichang:
            new_choices = [c for c in choices if str(c.get("item_key") or "") not in MOVED_BIWU_EQUIPMENT_KEYS]
            if len(new_choices) != len(choices):
                group["choices"] = new_choices
                changed = True
        else:
            existing_keys = {str(c.get("item_key") or "") for c in choices}
            insert_idx = next(
                (idx + 1 for idx, c in enumerate(choices) if str(c.get("item_key") or "") == "equip_jifengxue"),
                len(choices),
            )
            to_insert = [
                {"item_key": key, "weight": 1} for key in MOVED_BIWU_EQUIPMENT_KEYS if key not in existing_keys
            ]
            if to_insert:
                group["choices"] = choices[:insert_idx] + to_insert + choices[insert_idx:]
                changed = True
    if changed:
        chest.effect_payload = payload
        chest.save(using=database, update_fields=["effect_payload"])


def apply_yingxiong_jiumei_mission(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    attribute_profiles = _load_yaml("guest_templates.yaml").get("attribute_profiles") or {}
    guests_by_key: dict[str, tuple[str, dict[str, Any]]] = {}
    for filename in ("guests/original.yaml", "guests/special.yaml"):
        for rarity, rows in (_load_yaml(filename).get("heroes") or {}).items():
            for row in rows or []:
                if isinstance(row, dict) and row.get("key"):
                    guests_by_key[str(row["key"])] = (str(rarity), row)

    items_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("item_templates.yaml").get("items") or [])
        if isinstance(row, dict) and row.get("key")
    }
    missions_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("mission_templates.yaml").get("missions") or [])
        if isinstance(row, dict) and row.get("key")
    }

    with transaction.atomic(using=database):
        for key in NEW_GUEST_KEYS:
            rarity, entry = guests_by_key[key]
            avatar_path = _ensure_deterministic_webp(
                kind="guests",
                relative_source=str(entry.get("avatar") or ""),
                max_size=(400, 400),
            )
            guest, _ = GuestTemplate.objects.using(database).update_or_create(
                key=key,
                defaults=_build_guest_defaults(entry, rarity, attribute_profiles, avatar_path),
            )
            guest.initial_skills.set([])

        for key in NEW_ITEM_KEYS:
            entry = items_by_key[key]
            defaults = _build_item_fields(entry)
            defaults["image"] = _ensure_deterministic_webp(
                kind="items",
                relative_source=str(entry.get("image") or ""),
                max_size=(200, 200),
            )
            ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)

        _update_biwu_chest_equipment_pool(ItemTemplate, database, remove_nichang=True)

        mission_entry = missions_by_key["yingxiong_jiumei"]
        MissionTemplate.objects.using(database).update_or_create(
            key="yingxiong_jiumei",
            defaults=_build_mission_defaults(mission_entry),
        )

        for key, (_prev_order, new_order) in SHIFTED_JUNIOR_DISPLAY_ORDER.items():
            MissionTemplate.objects.using(database).filter(key=key).update(display_order=new_order)

        def _clear_caches() -> None:
            cache.delete("battle:guest_templates")

        transaction.on_commit(_clear_caches, using=database, robust=True)


def revert_yingxiong_jiumei_mission(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    with transaction.atomic(using=database):
        _update_biwu_chest_equipment_pool(ItemTemplate, database, remove_nichang=False)
        for key, (prev_order, _new_order) in SHIFTED_JUNIOR_DISPLAY_ORDER.items():
            MissionTemplate.objects.using(database).filter(key=key).update(display_order=prev_order)
        MissionTemplate.objects.using(database).filter(key="yingxiong_jiumei").delete()

        def _clear_caches() -> None:
            cache.delete("battle:guest_templates")

        transaction.on_commit(_clear_caches, using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0335_cleanup_orphan_baimenlou_fate_seal"),
        ("guests", "0110_cleanup_orphan_barbarian_vanguard"),
    ]

    operations = [
        migrations.RunPython(apply_yingxiong_jiumei_mission, revert_yingxiong_jiumei_mission, atomic=True),
    ]
