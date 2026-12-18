"""新增 10 件绿/蓝/紫/橙器械及图纸，并同步任务宝箱与帮会机关兽图纸宝箱。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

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
from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

ALL_TROOP_CLASSES: tuple[str, ...] = ("dao", "qiang", "jian", "quan", "gong", "scout")

NEW_EQUIPMENT_KEYS: tuple[str, ...] = (
    "equip_jiguanquan",
    "equip_mujiaxi",
    "equip_zhinanche",
    "equip_tiebitanglang",
    "equip_yazi",
    "equip_bifang",
    "equip_qiongqi",
    "equip_baxia",
    "equip_baize",
    "equip_zhuyan",
)

NEW_BLUEPRINT_KEYS: tuple[str, ...] = (
    "blueprint_jiguanquan",
    "blueprint_mujiaxi",
    "blueprint_zhinanche",
    "blueprint_tiebitanglang",
    "blueprint_yazi",
    "blueprint_bifang",
    "blueprint_qiongqi",
    "blueprint_baxia",
    "blueprint_baize",
    "blueprint_zhuyan",
)

NEW_ITEM_KEYS: tuple[str, ...] = NEW_EQUIPMENT_KEYS + NEW_BLUEPRINT_KEYS

UPDATED_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_jiguanshou_chuxian",
    "mission_chest_v3_wulongshan",
    "mission_chest_v3_jingyanggang",
    "mission_chest_v3_shanhaiguan",
    "mission_chest_v3_shiren_daochang",
    "mission_chest_v3_zhuiji_manzu",
    "mission_chest_v3_guandu_zhizhan",
    "mission_chest_v3_tiangong_weicheng",
    "mission_chest_v3_shier_xianyin",
    "guild_mechanism_blueprint_box_1",
    "guild_mechanism_blueprint_box_2",
    "guild_mechanism_blueprint_box_3",
    "guild_mechanism_blueprint_box_4",
    "guild_mechanism_blueprint_box_5",
)

EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_jiguanquan": {
        "hp": 210,
        "defense": 4,
        "force": 9,
        "agility": 6,
        "troop_stat_bonus": {"dao": {"attack_pct": 0.005}},
        "required_level": 12,
    },
    "equip_mujiaxi": {
        "hp": 280,
        "defense": 7,
        "intellect": 9,
        "agility": 4,
        "troop_stat_bonus": {"qiang": {"defense_pct": 0.005}},
        "required_level": 18,
    },
    "equip_zhinanche": {
        "hp": 240,
        "defense": 7,
        "intellect": 13,
        "agility": 6,
        "luck": 8,
        "troop_stat_bonus": {troop_class: {"defense_pct": 0.005} for troop_class in ALL_TROOP_CLASSES},
        "required_level": 35,
    },
    "equip_tiebitanglang": {
        "hp": 240,
        "defense": 6,
        "force": 14,
        "agility": 12,
        "troop_stat_bonus": {"jian": {"hp_pct": 0.01}},
        "required_level": 35,
    },
    "equip_yazi": {
        "hp": 340,
        "defense": 10,
        "force": 24,
        "agility": 13,
        "troop_stat_bonus": {"dao": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005}},
        "required_level": 50,
    },
    "equip_bifang": {
        "hp": 300,
        "defense": 8,
        "intellect": 22,
        "agility": 14,
        "luck": 12,
        "troop_stat_bonus": {"gong": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005}},
        "required_level": 55,
    },
    "equip_qiongqi": {
        "hp": 360,
        "defense": 10,
        "force": 35,
        "agility": 13,
        "troop_stat_bonus": {"dao": {"attack_pct": 0.015}},
        "required_level": 70,
    },
    "equip_baxia": {
        "hp": 310,
        "defense": 12,
        "force": 16,
        "intellect": 16,
        "agility": 9,
        "luck": 14,
        "troop_stat_bonus": {"qiang": {"attack_pct": 0.005, "defense_pct": 0.01}},
        "required_level": 70,
    },
    "equip_baize": {
        "hp": 320,
        "defense": 9,
        "intellect": 32,
        "agility": 16,
        "luck": 10,
        "troop_stat_bonus": {"jian": {"attack_pct": 0.01, "defense_pct": 0.005}},
        "required_level": 75,
    },
    "equip_zhuyan": {
        "hp": 400,
        "defense": 10,
        "force": 30,
        "agility": 10,
        "luck": 14,
        "troop_stat_bonus": {"quan": {"defense_pct": 0.01}},
        "required_level": 80,
    },
}


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    return load_item_templates_by_key(yaml_path)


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
        "rarity": str(entry.get("rarity") or "blue"),
        "tradeable": bool(entry.get("tradeable", False)),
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


def _sync_item_template(obj: Any, fields: dict[str, Any], database: str) -> None:
    changed_fields: list[str] = []
    for field_name, field_value in fields.items():
        if getattr(obj, field_name) != field_value:
            setattr(obj, field_name, field_value)
            changed_fields.append(field_name)
    if changed_fields:
        obj.save(using=database, update_fields=changed_fields)


def apply_mythic_devices_and_blueprints(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 创建或幂等同步 10 件新器械与 10 张图纸模板，并同步 GearTemplate。
        for key in NEW_ITEM_KEYS:
            entry = entries[key]
            fields = _build_template_fields(entry)
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                image_path = _ensure_item_webp(str(entry.get("image") or ""))
                obj = ItemTemplate.objects.using(database).create(
                    key=key,
                    image=image_path,
                    **fields,
                )
            else:
                if not obj.image:
                    fields["image"] = _ensure_item_webp(str(entry.get("image") or ""))
                _sync_item_template(obj, fields, database)

            slot = EQUIP_SLOT_MAP.get(obj.effect_type)
            if slot:
                gear_defaults = build_gear_template_defaults(obj, slot=slot)
                GearTemplate.objects.using(database).update_or_create(
                    key=obj.key,
                    defaults=gear_defaults,
                )

        # 2. 同步受影响的任务宝箱与 1~5 阶帮会机关兽图纸宝箱（保留既有线上宝箱图标路径）。
        for key in UPDATED_CHEST_KEYS:
            chest_entry = entries.get(key)
            if not chest_entry:
                continue
            obj = ItemTemplate.objects.using(database).select_for_update().filter(key=key).first()
            if obj is None:
                continue
            _sync_item_template(obj, _build_template_fields(chest_entry), database)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0384_yiyi_dailao_passive_skill_and_book"),
    ]

    operations = [
        migrations.RunPython(
            apply_mythic_devices_and_blueprints,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
