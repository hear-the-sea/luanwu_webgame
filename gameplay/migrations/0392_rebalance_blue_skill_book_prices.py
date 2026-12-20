"""校准《雷动九天》与《天花乱坠》技能书定价。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

PREVIOUS_PRICES: dict[str, int] = {
    "book_thunder_nine_heavens": 320000,
    "book_flower_rain": 180000,
}

NEW_PRICES: dict[str, int] = {
    "book_thunder_nine_heavens": 280000,
    "book_flower_rain": 140000,
}


def _apply_prices(apps: Any, schema_editor: Any, prices: dict[str, int]) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    with transaction.atomic(using=database):
        for item_key, price in prices.items():
            ItemTemplate.objects.using(database).filter(key=item_key).update(price=price)


def apply_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_prices(apps, schema_editor, NEW_PRICES)


def revert_rebalance(apps: Any, schema_editor: Any) -> None:
    _apply_prices(apps, schema_editor, PREVIOUS_PRICES)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0391_ningfeng_zhiying_skill_and_book"),
    ]

    operations = [
        migrations.RunPython(
            apply_rebalance,
            revert_rebalance,
            atomic=True,
        ),
    ]
