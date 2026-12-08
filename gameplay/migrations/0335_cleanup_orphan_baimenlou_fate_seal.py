"""清理全仓库无产出/无消耗且零玩家存量的孤立物品模板 baimenlou_fate_seal。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

ORPHAN_ITEM_KEY = "baimenlou_fate_seal"
RESTORE_DEFAULTS = {
    "name": "白门楼命印",
    "description": "白门楼决战后留下的碎裂玉印，裂痕记录着吕布一生的荣辱，也见证了这场乱世抉择的终局。",
    "effect_type": "resource",
    "category": "material_token",
    "subcategory": "quest_token",
    "rarity": "orange",
    "tradeable": False,
    "price": 0,
    "storage_space": 20,
    "is_usable": False,
    "effect_payload": {},
}


def cleanup_orphan_baimenlou_fate_seal(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    InventoryItem = apps.get_model("gameplay", "InventoryItem")
    GuildWarehouse = apps.get_model("guilds", "GuildWarehouse")
    MarketListing = apps.get_model("trade", "MarketListing")
    AuctionSlot = apps.get_model("trade", "AuctionSlot")
    AuctionDelivery = apps.get_model("trade", "AuctionDelivery")

    with transaction.atomic(using=database):
        template = ItemTemplate.objects.using(database).filter(key=ORPHAN_ITEM_KEY).first()
        if template is None:
            return
        in_use = (
            InventoryItem.objects.using(database).filter(template_id=template.pk).exists()
            or GuildWarehouse.objects.using(database).filter(item_key=ORPHAN_ITEM_KEY).exists()
            or MarketListing.objects.using(database).filter(item_template_id=template.pk).exists()
            or AuctionSlot.objects.using(database).filter(item_template_id=template.pk).exists()
            or AuctionDelivery.objects.using(database).filter(item_template_id=template.pk).exists()
        )
        if not in_use:
            template.delete(using=database)


def restore_orphan_baimenlou_fate_seal(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    with transaction.atomic(using=database):
        ItemTemplate.objects.using(database).get_or_create(key=ORPHAN_ITEM_KEY, defaults=RESTORE_DEFAULTS)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0334_sync_all_skill_book_rarity_icons"),
        ("guilds", "0050_add_guild_log_indexes"),
        ("trade", "0012_market_partial_purchases"),
    ]

    operations = [
        migrations.RunPython(cleanup_orphan_baimenlou_fate_seal, restore_orphan_baimenlou_fate_seal, atomic=True),
    ]
