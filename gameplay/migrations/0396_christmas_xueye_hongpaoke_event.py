"""新增圣诞活动任务「雪夜红袍客」、瑞雪铃铛多选兑换、圣诞礼装绿套、瑞雪驯鹿橇器械与图纸、圣诞老人与鲁道夫及专属技能。"""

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
from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

NEW_SKILL_KEYS: tuple[str, ...] = (
    "santa_overloaded_delivery",
    "rudolph_sleigh_express",
)

NEW_GUEST_KEYS: tuple[str, ...] = (
    "orig_rudolph",
    "orig_santa_claus",
    "task_christmas_santa_boss",
    "task_christmas_rudolph_foe",
    "task_christmas_attendant",
)

NEW_ITEM_KEYS: tuple[str, ...] = (
    "ruixue_bell",
    "equip_christmas_hat",
    "equip_christmas_coat",
    "equip_christmas_boots",
    "equip_christmas_whip",
    "equip_ruixue_sleigh",
    "blueprint_ruixue_sleigh",
    "mission_chest_v3_xueye_hongpaoke_t1",
    "mission_chest_v3_xueye_hongpaoke_t2",
    "mission_chest_v3_xueye_hongpaoke_t3",
    "mission_chest_v3_xueye_hongpaoke_t4",
    "mission_chest_v3_xueye_hongpaoke_t5",
)

EQUIPMENT_KEYS: tuple[str, ...] = (
    "equip_christmas_hat",
    "equip_christmas_coat",
    "equip_christmas_boots",
    "equip_christmas_whip",
    "equip_ruixue_sleigh",
)

MISSION_KEY = "xueye_hongpaoke"


def _load_yaml(relative_path: str) -> dict[str, Any]:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(yaml_path)
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _ensure_deterministic_webp(*, kind: str, relative_source: str, max_size: tuple[int, int]) -> str:
    if not relative_source:
        return ""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / kind
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"雪夜红袍客图片不存在：{source_dir / relative_source}")
    target_name = (
        get_guest_avatar_asset_name(relative_source)
        if kind == "guests"
        else build_deterministic_webp_asset_name("items/", relative_source)
    )
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=max_size, quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _build_skill_defaults(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(entry["name"]),
        "rarity": str(entry.get("rarity") or "blue"),
        "description": str(entry.get("description") or ""),
        "base_power": int(entry.get("base_power", 100)),
        "base_probability": float(entry.get("base_probability", 0.75)),
        "kind": str(entry.get("kind") or "active"),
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
        "prestige_scaling": deepcopy(entry.get("prestige_scaling") or {}),
        "entry_cost": deepcopy(entry.get("entry_cost") or {}),
        "drop_table": deepcopy(entry.get("drop_table") or {}),
        "probability_drop_table": deepcopy(entry.get("probability_drop_table") or {}),
        "available_weekdays": deepcopy(entry.get("available_weekdays") or []),
        "base_travel_time": int(entry.get("base_travel_time", 1200)),
        "daily_limit": int(entry.get("daily_limit", 3)),
        "mission_card_daily_limit": int(entry.get("mission_card_daily_limit", 3)),
    }


def apply_christmas_event(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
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
        skill_map: dict[str, Any] = {}
        for skill_key in NEW_SKILL_KEYS:
            entry = skills_by_key[skill_key]
            skill_obj, _ = Skill.objects.using(database).update_or_create(
                key=skill_key,
                defaults=_build_skill_defaults(entry),
            )
            skill_map[skill_key] = skill_obj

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
            initial_skill_objs = []
            for sk in (str(s) for s in (entry.get("skills") or []) if str(s)):
                if sk in skill_map:
                    initial_skill_objs.append(skill_map[sk])
                else:
                    existing = Skill.objects.using(database).filter(key=sk).first()
                    if existing is not None:
                        initial_skill_objs.append(existing)
            guest.initial_skills.set(initial_skill_objs)

        for key in NEW_ITEM_KEYS:
            entry = items_by_key[key]
            defaults = _build_item_fields(entry)
            defaults["image"] = _ensure_deterministic_webp(
                kind="items",
                relative_source=str(entry.get("image") or ""),
                max_size=(200, 200),
            )
            item_obj, _ = ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)
            if key in EQUIPMENT_KEYS:
                slot = EQUIP_SLOT_MAP.get(item_obj.effect_type)
                if slot:
                    GearTemplate.objects.using(database).update_or_create(
                        key=item_obj.key,
                        defaults=build_gear_template_defaults(item_obj, slot=slot),
                    )

        MissionTemplate.objects.using(database).update_or_create(
            key=MISSION_KEY,
            defaults=_build_mission_defaults(missions_by_key[MISSION_KEY]),
        )

        def _clear_caches() -> None:
            cache.delete("battle:guest_templates")

        transaction.on_commit(_clear_caches, using=database, robust=True)


def revert_christmas_event(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    with transaction.atomic(using=database):
        MissionTemplate.objects.using(database).filter(key=MISSION_KEY).delete()
        GearTemplate.objects.using(database).filter(key__in=EQUIPMENT_KEYS).delete()
        ItemTemplate.objects.using(database).filter(key__in=NEW_ITEM_KEYS).delete()
        GuestTemplate.objects.using(database).filter(key__in=NEW_GUEST_KEYS).delete()
        Skill.objects.using(database).filter(key__in=NEW_SKILL_KEYS).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0395_mission_prestige_scaling_and_item_exchange"),
    ]

    operations = [
        migrations.RunPython(apply_christmas_event, revert_christmas_event, atomic=True),
    ]
