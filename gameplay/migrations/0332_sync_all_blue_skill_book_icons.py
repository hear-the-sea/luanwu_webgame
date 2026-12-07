"""统一所有蓝色品质技能书图标为蓝书图标（skill2），修正《雷动九天》秘术等遗留图标。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

BLUE_IMAGE_FALLBACK = "items/skill2.webp"
PURPLE_IMAGE_FALLBACK = "items/skill3.webp"
REVERT_PURPLE_BOOK_KEY = "book_thunder_nine_heavens"

BLUE_IMAGE_REFERENCE_KEYS: tuple[str, ...] = (
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_last_chance_revival",
    "book_draw_enemy_blades",
    "book_tangseng_sermon",
)

PURPLE_IMAGE_REFERENCE_KEYS: tuple[str, ...] = (
    "book_five_thunder_descent",
    "book_brahma_true_fire",
    "book_comrade_command",
)


def _resolve_reference_image(ItemTemplate: Any, database: str, ref_keys: tuple[str, ...], fallback: str) -> str:
    for ref_key in ref_keys:
        reference = ItemTemplate.objects.using(database).filter(key=ref_key).only("image").first()
        if reference is not None and reference.image and reference.image.name:
            return str(reference.image.name)
    return fallback


def apply_blue_skill_book_icons(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        target_image = _resolve_reference_image(
            ItemTemplate,
            database,
            BLUE_IMAGE_REFERENCE_KEYS,
            BLUE_IMAGE_FALLBACK,
        )
        blue_books = (
            ItemTemplate.objects.using(database).filter(effect_type="skill_book", rarity="blue").only("id", "image")
        )
        to_update: list[Any] = []
        for book in blue_books:
            current_image = str(book.image.name) if book.image else ""
            if current_image != target_image:
                book.image = target_image
                to_update.append(book)
        if to_update:
            ItemTemplate.objects.using(database).bulk_update(to_update, ["image"])


def revert_blue_skill_book_icons(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        book = ItemTemplate.objects.using(database).filter(key=REVERT_PURPLE_BOOK_KEY).only("id", "image").first()
        if book is None:
            return
        purple_image = _resolve_reference_image(
            ItemTemplate,
            database,
            PURPLE_IMAGE_REFERENCE_KEYS,
            PURPLE_IMAGE_FALLBACK,
        )
        current_image = str(book.image.name) if book.image else ""
        if current_image != purple_image:
            book.image = purple_image
            book.save(using=database, update_fields=["image"])


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0331_tangseng_sermon_blue_icon"),
    ]

    operations = [
        migrations.RunPython(apply_blue_skill_book_icons, revert_blue_skill_book_icons, atomic=True),
    ]
