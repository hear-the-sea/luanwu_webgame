"""将好人卡（haorenka）展示分类调整为 门客养成 · 召唤信物。"""

from __future__ import annotations

from django.db import migrations

from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey


def recategorize_haorenka_forward(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="haorenka").update(
        category=ItemCategoryKey.GUEST_GROWTH,
        subcategory=ItemSubcategoryKey.GUEST_SUMMON,
    )


def recategorize_haorenka_reverse(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    ItemTemplate.objects.using(database).filter(key="haorenka").update(
        category=ItemCategoryKey.MATERIAL_TOKEN,
        subcategory=ItemSubcategoryKey.CURRENCY_SUPPLY,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0297_item_template_categories"),
    ]

    operations = [
        migrations.RunPython(recategorize_haorenka_forward, recategorize_haorenka_reverse, atomic=True),
    ]
