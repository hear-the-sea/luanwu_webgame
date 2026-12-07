"""按绿/蓝/紫品质统一同步全部技能书图标（skill1 / skill2 / skill3），修正《流星贯月》秘术紫书图标。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

RARITY_ICON_SPECS: dict[str, tuple[tuple[str, ...], str]] = {
    "green": (
        ("book_ice_curse", "book_thunder_control", "book_dragon_break_curse", "book_endless_chatter"),
        "items/skill1.webp",
    ),
    "blue": (
        ("book_flower_rain", "book_soul_erode", "book_red_lotus_dance", "book_fatal_chain_sword"),
        "items/skill2.webp",
    ),
    "purple": (
        ("book_five_thunder_descent", "book_brahma_true_fire", "book_comrade_command", "book_prison_break_blade"),
        "items/skill3.webp",
    ),
}


def _resolve_reference_image(ItemTemplate: Any, database: str, ref_keys: tuple[str, ...], fallback: str) -> str:
    for ref_key in ref_keys:
        reference = ItemTemplate.objects.using(database).filter(key=ref_key).only("image").first()
        if reference is not None and reference.image and reference.image.name:
            return str(reference.image.name)
    return fallback


def apply_all_skill_book_rarity_icons(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        target_by_rarity = {
            rarity: _resolve_reference_image(ItemTemplate, database, ref_keys, fallback)
            for rarity, (ref_keys, fallback) in RARITY_ICON_SPECS.items()
        }
        books = (
            ItemTemplate.objects.using(database)
            .filter(effect_type="skill_book", rarity__in=tuple(target_by_rarity))
            .only("id", "rarity", "image")
        )
        to_update: list[Any] = []
        for book in books:
            target_image = target_by_rarity[str(book.rarity)]
            current_image = str(book.image.name) if book.image else ""
            if current_image != target_image:
                book.image = target_image
                to_update.append(book)
        if to_update:
            ItemTemplate.objects.using(database).bulk_update(to_update, ["image"])


def revert_all_skill_book_rarity_icons(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        book = ItemTemplate.objects.using(database).filter(key="book_meteor_pierce_moon").only("id", "image").first()
        if book is None:
            return
        blue_ref_keys, blue_fallback = RARITY_ICON_SPECS["blue"]
        blue_image = _resolve_reference_image(ItemTemplate, database, blue_ref_keys, blue_fallback)
        current_image = str(book.image.name) if book.image else ""
        if current_image != blue_image:
            book.image = blue_image
            book.save(using=database, update_fields=["image"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0333_strip_chest_blueprint_support_fields"),
    ]

    operations = [
        migrations.RunPython(apply_all_skill_book_rarity_icons, revert_all_skill_book_rarity_icons, atomic=True),
    ]
