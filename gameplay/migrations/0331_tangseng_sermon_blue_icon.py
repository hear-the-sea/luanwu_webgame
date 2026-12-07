"""将蓝色技能书《唐僧说禅》秘术的图标从紫书图标（skill3）修正为蓝书图标（skill2）。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

BOOK_KEY = "book_tangseng_sermon"
BLUE_IMAGE_FALLBACK = "items/skill2.webp"
PURPLE_IMAGE_FALLBACK = "items/skill3.webp"

BLUE_IMAGE_REFERENCE_KEYS: tuple[str, ...] = (
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_last_chance_revival",
    "book_draw_enemy_blades",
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


def _sync_tangseng_sermon_icon(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    with transaction.atomic(using=database):
        book = ItemTemplate.objects.using(database).filter(key=BOOK_KEY).only("id", "image").first()
        if book is None:
            return
        target_image = _resolve_reference_image(
            ItemTemplate,
            database,
            PURPLE_IMAGE_REFERENCE_KEYS if reverse else BLUE_IMAGE_REFERENCE_KEYS,
            PURPLE_IMAGE_FALLBACK if reverse else BLUE_IMAGE_FALLBACK,
        )
        current_image = str(book.image.name) if book.image else ""
        if current_image != target_image:
            book.image = target_image
            book.save(using=database, update_fields=["image"])


def apply_tangseng_sermon_blue_icon(apps: Any, schema_editor: Any) -> None:
    _sync_tangseng_sermon_icon(apps, schema_editor, reverse=False)


def revert_tangseng_sermon_blue_icon(apps: Any, schema_editor: Any) -> None:
    _sync_tangseng_sermon_icon(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0330_fugui_shanzhuang_ice_curse_drop"),
    ]

    operations = [
        migrations.RunPython(apply_tangseng_sermon_blue_icon, revert_tangseng_sermon_blue_icon, atomic=True),
    ]
