"""新增建筑科技加速卡模板及每日使用记录表。"""

from __future__ import annotations

from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models, transaction

_tiangong = import_module("gameplay.migrations.0348_tiangong_weicheng_mission")

ITEM_KEY = "upgrade_speedup_card"


def apply_upgrade_speedup_card_template(apps, schema_editor):
    database = schema_editor.connection.alias
    items = apps.get_model("gameplay", "ItemTemplate").objects.using(database)
    item_data = {row["key"]: row for row in _tiangong._load_yaml("item_templates.yaml")["items"]}
    row = item_data[ITEM_KEY]

    with transaction.atomic(using=database):
        defaults = _tiangong._build_item_fields(row)
        defaults["image"] = _tiangong._ensure_deterministic_webp(
            kind="items",
            relative_source=row["image"],
            max_size=(300, 300),
        )
        items.update_or_create(key=ITEM_KEY, defaults=defaults)


class Migration(migrations.Migration):

    dependencies = [
        ("gameplay", "0372_rebalance_troop_gear_self_crafting_prices"),
    ]

    operations = [
        migrations.CreateModel(
            name="UpgradeSpeedupDailyUsage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("usage_date", models.DateField(verbose_name="使用日期")),
                ("used_quantity", models.PositiveIntegerField(default=0, verbose_name="当日已用张数")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                (
                    "manor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="upgrade_speedup_daily_usages",
                        to="gameplay.manor",
                        verbose_name="庄园",
                    ),
                ),
            ],
            options={
                "verbose_name": "建筑科技加速卡每日使用记录",
                "verbose_name_plural": "建筑科技加速卡每日使用记录",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("manor", "usage_date"),
                        name="upgrade_speedup_daily_manor_date_uniq",
                    )
                ],
            },
        ),
        migrations.RunPython(apply_upgrade_speedup_card_template, migrations.RunPython.noop),
    ]
