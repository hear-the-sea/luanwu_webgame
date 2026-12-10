"""新增高级防守任务「天工围城」、公输班攻城敌将与专属技能、墨守云履与残卷，以及跨任务掉落交换。"""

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
from guests.services.equipment_payloads import build_gear_template_defaults
from guests.utils.equipment_utils import EQUIP_SLOT_MAP

MISSION_KEY = "tiangong_weicheng"
KUNLUN_MISSION_KEY = "kunlun_fengtian_tan"

SKILL_KEYS: tuple[str, ...] = (
    "tiangong_nine_changes",
    "tiangong_ladder_shift",
)
GUEST_KEYS: tuple[str, ...] = (
    "task_tiangong_gongshuban",
    "task_tiangong_ram_captain",
    "task_tiangong_vanguard",
    "task_tiangong_crossbowman",
)
NEW_ITEM_KEYS: tuple[str, ...] = (
    "equip_moshouyunlv",
    "tiangong_moshou_fragment",
    "mission_chest_v3_tiangong_weicheng",
)
UPDATED_MISSION_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_zhuolu_zhongyuan",
    "mission_chest_v3_fengbang_tianmen",
    "mission_chest_v3_kunlun_fengtian_tan",
)
EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_moshouyunlv": {
        "required_level": 70,
        "hp": 240,
        "defense": 23,
        "intellect": 30,
        "agility": 16,
        "troop_capacity": 16,
    },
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
        raise FileNotFoundError(f"天工围城图片不存在：{source_dir / relative_source}")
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
        "rarity": str(entry.get("rarity") or "orange"),
        "description": str(entry.get("description") or ""),
        "base_power": int(entry.get("base_power", 100)),
        "base_probability": float(entry.get("base_probability", 0.1)),
        "targets": int(entry.get("targets", 1)),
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
    }


def _build_guest_defaults(entry: dict[str, Any], rarity: str, avatar_path: str) -> dict[str, Any]:
    stats = entry.get("custom_stats") or {}
    return {
        "name": str(entry["name"]),
        "archetype": str(entry.get("archetype") or "military"),
        "rarity": rarity,
        "base_attack": int(stats.get("force", 100)),
        "base_intellect": int(stats.get("intellect", 100)),
        "base_defense": int(stats.get("defense", 100)),
        "base_agility": int(stats.get("agility", 80)),
        "base_luck": int(stats.get("luck", 50)),
        "base_hp": int(stats.get("base_hp", 800)),
        "flavor": str(entry.get("flavor") or ""),
        "default_gender": str(entry.get("default_gender") or "unknown"),
        "default_morality": int(entry.get("default_morality", 50)),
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
        "rarity": str(entry.get("rarity") or "orange"),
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
        "difficulty": str(entry.get("difficulty") or "advanced"),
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
        "base_travel_time": int(entry.get("base_travel_time", 1800)),
        "daily_limit": int(entry.get("daily_limit", 1)),
        "mission_card_daily_limit": int(entry.get("mission_card_daily_limit", 2)),
    }


def apply_tiangong_weicheng_mission(apps: Any, schema_editor: Any) -> None:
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
    guests_by_key: dict[str, tuple[str, dict[str, Any]]] = {}
    for rarity, rows in (_load_yaml("guests/tiangong_weicheng.yaml").get("heroes") or {}).items():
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
        # 1. 同步公输班专属技能，并兜底补齐敌将引用的既有共享技能
        for key in SKILL_KEYS:
            Skill.objects.using(database).update_or_create(
                key=key,
                defaults=_build_skill_defaults(skills_by_key[key]),
            )

        referenced_shared_skills = {
            s_key
            for key in GUEST_KEYS
            for s_key in (guests_by_key[key][1].get("skills") or [])
            if s_key not in SKILL_KEYS
        }
        existing_shared = set(
            Skill.objects.using(database).filter(key__in=referenced_shared_skills).values_list("key", flat=True)
        )
        for s_key in referenced_shared_skills - existing_shared:
            if s_key in skills_by_key:
                Skill.objects.using(database).update_or_create(
                    key=s_key,
                    defaults=_build_skill_defaults(skills_by_key[s_key]),
                )

        all_skill_keys = set(SKILL_KEYS) | referenced_shared_skills
        skill_map = {row.key: row for row in Skill.objects.using(database).filter(key__in=all_skill_keys)}

        # 2. 同步天工围城敌将模板及压缩 WebP 头像
        for key in GUEST_KEYS:
            rarity, entry = guests_by_key[key]
            avatar_path = _ensure_deterministic_webp(
                kind="guests",
                relative_source=str(entry.get("avatar") or ""),
                max_size=(400, 400),
            )
            guest, _ = GuestTemplate.objects.using(database).update_or_create(
                key=key,
                defaults=_build_guest_defaults(entry, rarity, avatar_path),
            )
            desired_skills = [skill_map[s_key] for s_key in (entry.get("skills") or []) if s_key in skill_map]
            guest.initial_skills.set(desired_skills)

        # 3. 同步新装备「墨守云履」（含 GearTemplate）、60片保底残卷与「天工围城宝箱」
        for key in NEW_ITEM_KEYS:
            entry = items_by_key[key]
            defaults = _build_item_fields(entry)
            defaults["image"] = _ensure_deterministic_webp(
                kind="items",
                relative_source=str(entry.get("image") or ""),
                max_size=(200, 200),
            )
            item_obj, _ = ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)
            slot = EQUIP_SLOT_MAP.get(item_obj.effect_type)
            if slot:
                gear_defaults = build_gear_template_defaults(item_obj, slot=slot)
                GearTemplate.objects.using(database).update_or_create(
                    key=item_obj.key,
                    defaults=gear_defaults,
                )

        # 4. 同步三个跨任务装备交换的旧宝箱（保留既有宝箱图标路径）
        for key in UPDATED_MISSION_CHEST_KEYS:
            chest_entry = items_by_key.get(key)
            if not chest_entry:
                continue
            obj = ItemTemplate.objects.using(database).filter(key=key).first()
            if obj is None:
                continue
            fields = _build_item_fields(chest_entry)
            changed_fields: list[str] = []
            for field_name, field_value in fields.items():
                if getattr(obj, field_name) != field_value:
                    setattr(obj, field_name, field_value)
                    changed_fields.append(field_name)
            if changed_fields:
                obj.save(using=database, update_fields=changed_fields)

        # 5. 创建或同步「天工围城」高级防守任务模板，并同步昆仑封天坛文案
        MissionTemplate.objects.using(database).update_or_create(
            key=MISSION_KEY,
            defaults=_build_mission_defaults(missions_by_key[MISSION_KEY]),
        )
        kunlun_entry = missions_by_key.get(KUNLUN_MISSION_KEY)
        if kunlun_entry:
            kunlun_obj = MissionTemplate.objects.using(database).filter(key=KUNLUN_MISSION_KEY).first()
            if kunlun_obj is not None and kunlun_obj.description != str(kunlun_entry.get("description") or ""):
                kunlun_obj.description = str(kunlun_entry.get("description") or "")
                kunlun_obj.save(using=database, update_fields=["description"])

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


def revert_tiangong_weicheng_mission(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    InventoryItem = apps.get_model("gameplay", "InventoryItem")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    with transaction.atomic(using=database):
        # 1. 回滚逐鹿中原（蚩尤宝箱）权重与龙皇冠
        zhuolu = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_zhuolu_zhongyuan").first()
        if zhuolu is not None and isinstance(zhuolu.effect_payload, dict):
            payload = deepcopy(zhuolu.effect_payload)
            for group in payload.get("random_item_groups") or []:
                if str(group.get("label") or "") != "蚩尤秘藏":
                    continue
                choices = group.get("choices") or []
                existing = {str(c.get("item_key") or "") for c in choices}
                for choice in choices:
                    key = str(choice.get("item_key") or "")
                    if key == "equip_chiyouzhanxue":
                        choice["weight"] = 25
                    elif key == "equip_tuwujian":
                        choice["weight"] = 20
                    elif key == "chunqiu_coin":
                        choice["weight"] = 340
                if "equip_longhuangguan" not in existing:
                    insert_idx = next(
                        (
                            idx + 1
                            for idx, c in enumerate(choices)
                            if str(c.get("item_key") or "") == "equip_xuanyuanjian"
                        ),
                        len(choices),
                    )
                    choices.insert(insert_idx, {"item_key": "equip_longhuangguan", "weight": 15, "quantity": 1})
                group["choices"] = choices
            zhuolu.effect_payload = payload
            zhuolu.description = (
                "逐鹿之战的兵主宝箱，必得一张蚩尤卡与一缕轩辕剑意，再从北斗七星甲、蚩尤甲图纸、"
                "蚩尤战靴、屠巫剑、轩辕剑、龙皇冠、春秋币与修行珍品中额外抽取一项奖励。"
            )
            zhuolu.save(using=database, update_fields=["effect_payload", "description"])

        # 2. 回滚封榜天门宝箱（长生剑 -> 太清玉册）
        fengbang = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_fengbang_tianmen").first()
        if fengbang is not None and isinstance(fengbang.effect_payload, dict):
            payload = deepcopy(fengbang.effect_payload)
            for group in payload.get("random_item_groups") or []:
                if str(group.get("label") or "") != "封神至宝":
                    continue
                for choice in group.get("choices") or []:
                    if str(choice.get("item_key") or "") == "equip_changshengjian":
                        choice["item_key"] = "equip_taiqingyuce"
            fengbang.effect_payload = payload
            fengbang.save(using=database, update_fields=["effect_payload"])

        # 3. 回滚昆仑封天宝箱与任务描述（太虚帝冠+无极行靴 -> 周天星盘，概率 0.33 -> 0.3）
        kunlun_chest = ItemTemplate.objects.using(database).filter(key="mission_chest_v3_kunlun_fengtian_tan").first()
        if kunlun_chest is not None and isinstance(kunlun_chest.effect_payload, dict):
            payload = deepcopy(kunlun_chest.effect_payload)
            for group in payload.get("random_item_groups") or []:
                if str(group.get("label") or "") != "上古镇世至宝":
                    continue
                group["chance"] = 0.3
                choices = [
                    c
                    for c in (group.get("choices") or [])
                    if str(c.get("item_key") or "") not in {"equip_taixudiguan", "equip_wujixingxue"}
                ]
                if not any(str(c.get("item_key") or "") == "equip_zhoutianxingpan" for c in choices):
                    insert_idx = next(
                        (idx + 1 for idx, c in enumerate(choices) if str(c.get("item_key") or "") == "equip_qingluan"),
                        len(choices),
                    )
                    choices.insert(insert_idx, {"item_key": "equip_zhoutianxingpan", "weight": 2})
                group["choices"] = choices
            kunlun_chest.effect_payload = payload
            kunlun_chest.description = kunlun_chest.description.replace("太虚帝冠、无极行靴", "周天星盘")
            kunlun_chest.save(using=database, update_fields=["effect_payload", "description"])

        kunlun_mission = MissionTemplate.objects.using(database).filter(key=KUNLUN_MISSION_KEY).first()
        if kunlun_mission is not None and "太虚帝冠、无极行靴" in kunlun_mission.description:
            kunlun_mission.description = kunlun_mission.description.replace("太虚帝冠、无极行靴", "周天星盘")
            kunlun_mission.save(using=database, update_fields=["description"])

        # 4. 移除天工围城任务模板及未被玩家持有的新增模板
        MissionTemplate.objects.using(database).filter(key=MISSION_KEY).delete()

        if not GearItem.objects.using(database).filter(template__key="equip_moshouyunlv").exists():
            GearTemplate.objects.using(database).filter(key="equip_moshouyunlv").delete()
        for item_key in NEW_ITEM_KEYS:
            if not InventoryItem.objects.using(database).filter(template__key=item_key).exists():
                ItemTemplate.objects.using(database).filter(key=item_key).delete()
        for guest_key in GUEST_KEYS:
            if not Guest.objects.using(database).filter(template__key=guest_key).exists():
                GuestTemplate.objects.using(database).filter(key=guest_key).delete()
        Skill.objects.using(database).filter(key__in=SKILL_KEYS).delete()

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0347_manor_resource_sync_enabled_and_more"),
        ("guests", "0114_guest_guest_hp_rec_cover_idx"),
    ]

    operations = [
        migrations.RunPython(apply_tiangong_weicheng_mission, revert_tiangong_weicheng_mission, atomic=True),
    ]
