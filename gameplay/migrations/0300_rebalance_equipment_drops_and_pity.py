"""同步装备主题归位、橙装稀缺度收紧、60片保底及跨玩法奇珍秘匣。"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path

import yaml
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import compress_and_resize_image
from gameplay.item_categories import resolve_item_taxonomy

NEW_RELIC_CHEST_KEYS: tuple[str, ...] = (
    "arena_trial_relic_chest",
    "guild_boss_relic_chest",
    "auction_ancient_relic_chest",
)

UPDATED_PITY_FRAGMENT_KEYS: tuple[str, ...] = (
    "hulao_halberd_fragment",
    "xuanyuan_sword_intent",
    "baimenlou_dragon_fragment",
    "guandu_emperor_fragment",
    "huashan_sword_fragment",
    "zhuxian_sword_intent",
)

UPDATED_MISSION_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_dongtian_fudi",
    "mission_chest_v3_simian_chuge",
    "mission_chest_v3_biyou_candeng",
    "mission_chest_v3_shier_xianyin",
    "mission_chest_v3_fengbang_tianmen",
    "mission_chest_v3_zhuolu_zhongyuan",
    "mission_chest_v3_guandu_zhizhan",
    "mission_chest_v3_huashan_lunjian_advanced",
    "mission_chest_v3_zhanlong_yanshan_shizi",
    "mission_chest_v3_zhanlong_changban_tuwei",
    "mission_chest_v3_zhanlong_changban_duanqiao",
    "mission_chest_v3_zhanlong_wuhu_shizhen",
    "mission_chest_v3_sishui_huaxiong_chengwei",
    "mission_chest_v3_hulao_qunying_zhan_lvbu",
    "mission_chest_v3_baimenlou_mingyun_jueze",
)


def _load_item_entries_by_key() -> dict[str, dict]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return {
        str(entry["key"]): entry
        for entry in (payload.get("items") or [])
        if isinstance(entry, dict) and entry.get("key")
    }


def _store_relic_chest_image(key: str, image_filename: str) -> str:
    if not image_filename:
        return ""
    source = Path(settings.BASE_DIR) / "data" / "images" / "items" / image_filename
    if not source.exists():
        return f"items/{image_filename}"
    digest = hashlib.sha256(b"relic-chest-v1:webp:200:85:" + source.read_bytes()).hexdigest()[:24]
    target = f"items/relic_chests/{key}_{digest}.webp"
    if not default_storage.exists(target):
        content, _ = compress_and_resize_image(source, max_size=(200, 200), quality=85, convert_to_webp=True)
        target = default_storage.save(target, content)
    return target


def _build_template_fields(entry: dict) -> dict:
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
        "rarity": str(entry.get("rarity") or "gray"),
        "tradeable": bool(entry.get("tradeable", False)),
        "default_bound": bool(entry.get("default_bound", False)),
        "price": int(entry.get("price") or 0),
        "storage_space": int(entry.get("storage_space") or 1),
        "is_usable": bool(entry.get("is_usable", False)),
    }


def sync_equipment_drops_and_pity(apps, schema_editor) -> None:
    from gameplay.services.arena.trial_rules import (
        clear_arena_trial_rules_cache,
        get_trial_theme_config,
        load_arena_trial_rules,
    )

    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ArenaTrialCycle = apps.get_model("gameplay", "ArenaTrialCycle")

    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 1. 创建或同步 3 个跨玩法奇珍秘匣模板及其压缩 WebP 图标
        for key in NEW_RELIC_CHEST_KEYS:
            entry = entries.get(key)
            if not entry:
                continue
            defaults = _build_template_fields(entry)
            defaults["image"] = _store_relic_chest_image(key, str(entry.get("image") or ""))
            ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)

        # 2. 同步 6 条碎片保底与 15 个任务宝箱模板（保留既有图标路径，仅更新配置字段）
        for key in (*UPDATED_PITY_FRAGMENT_KEYS, *UPDATED_MISSION_CHEST_KEYS):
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

        # 3. 同步活跃演武秘境周期快照（F30 与 F35 首通奖励加入演武玄境秘匣）
        clear_arena_trial_rules_cache()
        trial_rules = load_arena_trial_rules()
        if trial_rules.get("floors"):
            for cycle in ArenaTrialCycle.objects.using(database).filter(status="active"):
                new_snapshot = deepcopy(trial_rules)
                theme_cfg = get_trial_theme_config(str(cycle.theme_key or ""), rules=trial_rules)
                new_theme_name = str(theme_cfg.get("name") or cycle.theme_name)
                new_affix = str(theme_cfg.get("summary") or cycle.affix_summary)
                if (
                    cycle.rules_snapshot != new_snapshot
                    or cycle.theme_name != new_theme_name
                    or cycle.affix_summary != new_affix
                ):
                    cycle.rules_snapshot = new_snapshot
                    cycle.theme_name = new_theme_name
                    cycle.affix_summary = new_affix
                    cycle.save(using=database, update_fields=["rules_snapshot", "theme_name", "affix_summary"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0299_rebalance_mission_difficulty_curve"),
    ]

    operations = [
        migrations.RunPython(sync_equipment_drops_and_pity, migrations.RunPython.noop, atomic=True),
    ]
