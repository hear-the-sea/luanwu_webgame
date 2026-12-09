"""校准绿色机关兽图纸与饕餮鼎（含词缀变体）的物品标价。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

from gameplay.services.equipment_affixes import AFFIX_STAT_KEYS, equipment_affix_key

GREEN_DEVICE_BLUEPRINT_KEYS: tuple[str, ...] = (
    "blueprint_xiaoxingjiguanshu",
    "blueprint_tongchanjiguan",
    "blueprint_jiguanxiong",
)
GREEN_DEVICE_BLUEPRINT_PRICE = 1000
TAOTIEDING_KEY = "equip_taotieding"
TAOTIEDING_PRICE = 16000


def sync_device_blueprint_and_taotieding_prices(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    taotieding_keys = {
        TAOTIEDING_KEY,
        *(equipment_affix_key(TAOTIEDING_KEY, affix) for affix in AFFIX_STAT_KEYS),
    }
    target_prices = {
        **{key: GREEN_DEVICE_BLUEPRINT_PRICE for key in GREEN_DEVICE_BLUEPRINT_KEYS},
        **{key: TAOTIEDING_PRICE for key in taotieding_keys},
    }

    with transaction.atomic(using=database):
        for item in (
            ItemTemplate.objects.using(database).select_for_update().filter(key__in=target_prices).order_by("pk")
        ):
            expected_price = target_prices[item.key]
            if int(item.price or 0) != expected_price:
                item.price = expected_price
                item.save(using=database, update_fields=["price"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0341_jiguanxiong_green_device_and_biwu_drop"),
    ]

    operations = [
        migrations.RunPython(
            sync_device_blueprint_and_taotieding_prices,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
