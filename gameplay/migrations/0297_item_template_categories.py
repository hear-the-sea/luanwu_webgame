"""为 ItemTemplate 新增显式的一级/二级展示分类字段并幂等回填历史物品模板。"""

from __future__ import annotations

import logging
from pathlib import Path

from django.conf import settings
from django.db import migrations, models

from gameplay.item_categories import ITEM_CATEGORY_CHOICES, ITEM_SUBCATEGORY_CHOICES, resolve_item_taxonomy

logger = logging.getLogger(__name__)


def _load_yaml_taxonomy_map() -> dict[str, tuple[str, str]]:
    from core.game_data.item_catalog import load_item_templates_payload

    yaml_path = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"
    if not yaml_path.is_file():
        return {}
    raw = load_item_templates_payload(yaml_path, logger_override=logger, context="migration item_templates taxonomy")
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return {}
    mapping: dict[str, tuple[str, str]] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        mapping[key] = resolve_item_taxonomy(
            category=entry.get("category"),
            subcategory=entry.get("subcategory"),
            key=key,
            effect_type=entry.get("effect_type"),
            effect_payload=entry.get("effect_payload") if isinstance(entry.get("effect_payload"), dict) else None,
        )
    return mapping


def backfill_item_template_categories(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    yaml_taxonomy = _load_yaml_taxonomy_map()

    pending = []
    queryset = (
        ItemTemplate.objects.using(database)
        .only("id", "key", "effect_type", "effect_payload", "category", "subcategory")
        .order_by("id")
    )
    for template in queryset.iterator(chunk_size=500):
        if template.key in yaml_taxonomy:
            target_category, target_subcategory = yaml_taxonomy[template.key]
        else:
            target_category, target_subcategory = resolve_item_taxonomy(
                category=template.category,
                subcategory=template.subcategory,
                key=template.key or "",
                effect_type=template.effect_type,
                effect_payload=template.effect_payload if isinstance(template.effect_payload, dict) else None,
            )
        if template.category != target_category or template.subcategory != target_subcategory:
            template.category = target_category
            template.subcategory = target_subcategory
            pending.append(template)
            if len(pending) >= 500:
                ItemTemplate.objects.using(database).bulk_update(pending, ["category", "subcategory"], batch_size=500)
                pending.clear()
    if pending:
        ItemTemplate.objects.using(database).bulk_update(pending, ["category", "subcategory"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0296_backfill_real_manor_last_active_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="itemtemplate",
            name="category",
            field=models.CharField(
                blank=True,
                choices=ITEM_CATEGORY_CHOICES,
                db_index=True,
                default="",
                max_length=32,
                verbose_name="一级分类",
            ),
        ),
        migrations.AddField(
            model_name="itemtemplate",
            name="subcategory",
            field=models.CharField(
                blank=True,
                choices=ITEM_SUBCATEGORY_CHOICES,
                db_index=True,
                default="",
                max_length=32,
                verbose_name="二级分类",
            ),
        ),
        migrations.AddIndex(
            model_name="itemtemplate",
            index=models.Index(fields=["category", "subcategory"], name="item_tpl_cat_subcat_idx"),
        ),
        migrations.RunPython(backfill_item_template_categories, migrations.RunPython.noop, atomic=True),
    ]
