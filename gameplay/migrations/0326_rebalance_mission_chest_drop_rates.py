"""上调 P0~P3 偏低任务宝箱掉率：赵云卷轴、姓氏卡与恶人卡、终局橙装/图纸、战国人物卡、四面/蛮族/追击/易筋秘境与梁祝好人卡。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.db import migrations, transaction

from gameplay.item_categories import resolve_item_taxonomy

UPDATED_CHEST_KEYS: tuple[str, ...] = (
    "mission_chest_v3_surname_legend_li",
    "mission_chest_v3_surname_legend_zhang",
    "mission_chest_v3_sengoku_fenghualu",
    "mission_chest_v3_simian_chuge",
    "mission_chest_v3_manzu_ruqin",
    "mission_chest_v3_zhuiji_manzu",
    "mission_chest_v3_liangshanbo_zhuyingtai",
    "mission_chest_v3_shier_xianyin",
    "mission_chest_v3_fengbang_tianmen",
    "mission_chest_v3_zhuolu_zhongyuan",
    "mission_chest_v3_guandu_zhizhan",
    "mission_chest_v3_huashan_lunjian_advanced",
    "mission_chest_v3_zhanlong_yanshan_shizi",
    "mission_chest_v3_zhanlong_changban_tuwei",
    "mission_chest_v3_zhanlong_changban_duanqiao",
    "mission_chest_v3_zhanlong_wuhu_shizhen",
    "mission_chest_v3_hulao_qunying_zhan_lvbu",
    "mission_chest_v3_baimenlou_mingyun_jueze",
    "mission_chest_v3_yijin_mijing",
)


def _load_item_entries_by_key() -> dict[str, dict[str, Any]]:
    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return {
        str(entry["key"]): entry
        for entry in (payload.get("items") or [])
        if isinstance(entry, dict) and entry.get("key")
    }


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
        "storage_space": int(entry.get("storage_space") or 5),
        "is_usable": bool(entry.get("is_usable", True)),
    }


def sync_rebalanced_mission_chest_drop_rates(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    entries = _load_item_entries_by_key()

    with transaction.atomic(using=database):
        # 仅同步本次上调掉率的 19 个任务宝箱模板，保留线上既有图标路径与玩家库存。
        for key in UPDATED_CHEST_KEYS:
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


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0325_add_retention_cleanup_indexes"),
    ]

    operations = [
        migrations.RunPython(sync_rebalanced_mission_chest_drop_rates, migrations.RunPython.noop, atomic=True),
    ]
