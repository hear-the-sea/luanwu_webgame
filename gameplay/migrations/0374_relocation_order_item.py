"""新增「迁城令」道具模板与专属图标，并更新庄园迁移冷却说明为7天。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from django.db import migrations, models, transaction

_tiangong = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

RELOCATION_ORDER_ITEM_KEY = "relocation_order"


def apply_relocation_order_item(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)
    item_data = {
        str(row["key"]): row
        for row in (_tiangong._load_yaml("item_templates.yaml").get("items") or [])
        if isinstance(row, dict) and row.get("key")
    }
    row = item_data[RELOCATION_ORDER_ITEM_KEY]

    with transaction.atomic(using=database):
        defaults = _tiangong._build_item_fields(row)
        defaults["image"] = _tiangong._ensure_deterministic_webp(
            kind="items",
            relative_source=str(row.get("image") or ""),
            max_size=(300, 300),
        )
        items.update_or_create(key=RELOCATION_ORDER_ITEM_KEY, defaults=defaults)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0373_upgrade_speedup_card_and_daily_usage"),
    ]

    operations = [
        migrations.AlterField(
            model_name="manor",
            name="last_relocation_at",
            field=models.DateTimeField(
                blank=True,
                help_text="庄园迁移7天冷却",
                null=True,
                verbose_name="上次迁移时间",
            ),
        ),
        migrations.RunPython(
            apply_relocation_order_item,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
