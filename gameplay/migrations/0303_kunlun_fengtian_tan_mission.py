"""新增终极双皇冠副本「昆仑封天坛」、太古六圣敌将与专属技能、昆仑封天宝箱及上古至宝掉落归位。"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path

import yaml
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import compress_and_resize_image
from gameplay.item_categories import resolve_item_taxonomy

SKILL_KEYS: tuple[str, ...] = (
    "kunlun_xuanyuan_sword",
    "kunlun_xuanyuan_dragon_pulse",
    "kunlun_fuxi_bagua",
    "kunlun_fuxi_mirror",
    "kunlun_nvwa_mend",
    "kunlun_shennong_blight",
    "kunlun_lier_seal",
    "kunlun_sunwu_art_of_war",
    "shenyi_poxu",
)
GUEST_KEYS: tuple[str, ...] = (
    "task_kunlun_xuanyuan",
    "task_kunlun_fuxi",
    "task_kunlun_nvwa",
    "task_kunlun_shennong",
    "task_kunlun_lier",
    "task_kunlun_sunwu",
)
NEW_ITEM_KEYS: tuple[str, ...] = ("mission_chest_v3_kunlun_fengtian_tan",)
UPDATED_MISSION_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_fengbang_tianmen",
    "mission_chest_fengbang_tianmen",
    "mission_chest_v3_zhuolu_zhongyuan",
    "mission_chest_v3_guandu_zhizhan",
    "mission_chest_v3_zhanlong_wuhu_shizhen",
    "guild_skill_book_box_master",
)
MISSION_KEYS: tuple[str, ...] = ("kunlun_fengtian_tan",)


def _load_yaml(relative_path: str) -> dict:
    yaml_path = Path(settings.BASE_DIR) / "data" / relative_path
    if relative_path == "item_templates.yaml":
        from core.game_data.item_catalog import load_item_templates_payload

        return load_item_templates_payload(yaml_path)
    return yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}


def _store_compressed_webp(
    *,
    kind: str,
    key: str,
    relative_source: str,
    max_size: tuple[int, int],
) -> str:
    if not relative_source:
        return ""
    source = Path(settings.BASE_DIR) / "data" / "images" / kind / relative_source
    if not source.is_file():
        raise FileNotFoundError(f"昆仑封天坛图片不存在：{source}")
    digest = hashlib.sha256(
        f"kunlun-fengtian-v1:{kind}:webp:{max_size[0]}x{max_size[1]}:85:".encode() + source.read_bytes()
    ).hexdigest()[:24]
    target = f"{kind}/kunlun_fengtian/{key}_{digest}.webp"
    if not default_storage.exists(target):
        content, _ = compress_and_resize_image(source, max_size=max_size, quality=85, convert_to_webp=True)
        target = default_storage.save(target, content)
    return target


def _build_skill_defaults(entry: dict) -> dict:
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


def _build_guest_defaults(entry: dict, rarity: str, avatar_path: str) -> dict:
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
        "default_morality": int(entry.get("default_morality", 70)),
        "recruitable": bool(entry.get("recruitable", False)),
        "is_hermit": bool(entry.get("is_hermit", False)),
        "is_world_unique": bool(entry.get("is_world_unique", False)),
        "growth_range": deepcopy(entry.get("growth_range") or []),
        "attribute_weights": deepcopy(entry.get("attribute_weights") or {}),
        "avatar": avatar_path,
    }


def _build_item_fields(entry: dict) -> dict:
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


def _build_mission_defaults(entry: dict) -> dict:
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
        "base_travel_time": int(entry.get("base_travel_time", 2400)),
        "daily_limit": int(entry.get("daily_limit", 1)),
        "mission_card_daily_limit": int(entry.get("mission_card_daily_limit", 0)),
    }


def sync_kunlun_fengtian_tan(apps, schema_editor) -> None:
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")

    skills_by_key = {
        str(row["key"]): row
        for row in (_load_yaml("guest_skills.yaml").get("skills") or [])
        if isinstance(row, dict) and row.get("key")
    }
    guests_by_key: dict[str, tuple[str, dict]] = {}
    for rarity, rows in (_load_yaml("guests/kunlun_fengtian.yaml").get("heroes") or {}).items():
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
        # 1. 同步太古六圣专属技能
        for key in SKILL_KEYS:
            entry = skills_by_key[key]
            Skill.objects.using(database).update_or_create(
                key=key,
                defaults=_build_skill_defaults(entry),
            )

        # 确保六圣引用的既有共享技能也在 Skill 表中可查（若尚未初始化则由 YAML 兜底补齐）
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

        # 2. 同步太古六圣敌将模板及其压缩 WebP 头像
        for key in GUEST_KEYS:
            rarity, entry = guests_by_key[key]
            avatar_path = _store_compressed_webp(
                kind="guests",
                key=key,
                relative_source=str(entry.get("avatar") or ""),
                max_size=(400, 400),
            )
            guest, _ = GuestTemplate.objects.using(database).update_or_create(
                key=key,
                defaults=_build_guest_defaults(entry, rarity, avatar_path),
            )
            desired_skills = [skill_map[s_key] for s_key in (entry.get("skills") or []) if s_key in skill_map]
            guest.initial_skills.set(desired_skills)

        # 3. 创建或同步昆仑封天宝箱及其压缩 WebP 图标
        for key in NEW_ITEM_KEYS:
            entry = items_by_key[key]
            defaults = _build_item_fields(entry)
            defaults["image"] = _store_compressed_webp(
                kind="items",
                key=key,
                relative_source=str(entry.get("image") or ""),
                max_size=(200, 200),
            )
            ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)

        # 4. 同步四个迁出至宝的旧宝箱（保留既有图标路径，仅更新配置字段）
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

        # 5. 创建或同步「昆仑封天坛」终极任务模板
        for key in MISSION_KEYS:
            entry = missions_by_key[key]
            MissionTemplate.objects.using(database).update_or_create(
                key=key,
                defaults=_build_mission_defaults(entry),
            )

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0302_rebalance_mission_difficulty_plan_a"),
        ("guests", "0103_shenyi_poxu_formula_rebalance"),
    ]

    operations = [
        migrations.RunPython(sync_kunlun_fengtian_tan, migrations.RunPython.noop, atomic=True),
    ]
