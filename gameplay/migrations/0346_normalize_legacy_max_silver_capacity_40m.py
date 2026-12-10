"""将满级 30 级银库庄园遗留的旧浮点上限 40,000,346（及满仓存银零头）校准为精确的 40,000,000。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

MAX_LEVEL_SILVER = 30
LEGACY_MAX_SILVER_CAPACITY = 40_000_346
TARGET_MAX_SILVER_CAPACITY = 40_000_000
BATCH_SIZE = 500


def apply_normalize_legacy_max_silver_capacity(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    Manor = apps.get_model("gameplay", "Manor")
    Building = apps.get_model("gameplay", "Building")

    with transaction.atomic(using=database):
        last_manor_id = 0
        while True:
            batch_manor_ids = list(
                Building.objects.using(database)
                .filter(
                    building_type__key="silver_vault",
                    level=MAX_LEVEL_SILVER,
                    manor_id__gt=last_manor_id,
                )
                .order_by("manor_id")
                .values_list("manor_id", flat=True)[:BATCH_SIZE]
            )
            if not batch_manor_ids:
                break
            last_manor_id = int(batch_manor_ids[-1])

            to_update: list[Any] = []
            for manor in (
                Manor.objects.using(database)
                .select_for_update()
                .filter(pk__in=batch_manor_ids, silver_capacity=LEGACY_MAX_SILVER_CAPACITY)
                .order_by("pk")
                .only("id", "silver", "silver_capacity")
            ):
                manor.silver_capacity = TARGET_MAX_SILVER_CAPACITY
                if int(manor.silver) > TARGET_MAX_SILVER_CAPACITY:
                    manor.silver = TARGET_MAX_SILVER_CAPACITY
                to_update.append(manor)

            if to_update:
                Manor.objects.using(database).bulk_update(to_update, ["silver", "silver_capacity"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0345_sync_building_descriptions"),
    ]

    operations = [
        migrations.RunPython(
            apply_normalize_legacy_max_silver_capacity,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
