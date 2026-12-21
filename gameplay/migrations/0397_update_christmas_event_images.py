"""将「雪夜红袍客」活动的 8 张临时占位图替换为专属圣诞美术素材并生成确定性 WebP 资源。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from guests.avatar import get_guest_avatar_asset_name

# (item_key, new_source_filename, old_placeholder_filename)
ITEM_IMAGE_UPDATES: tuple[tuple[str, str, str], ...] = (
    ("ruixue_bell", "ruixue_bell.png", "equip_tongling.png"),
    ("equip_christmas_hat", "equip_christmas_hat.png", "equip_yanlingmao.png"),
    ("equip_christmas_coat", "equip_christmas_coat.png", "equip_housipao.png"),
    ("equip_christmas_boots", "equip_christmas_boots.png", "equip_tayunxue.png"),
    ("equip_christmas_whip", "equip_christmas_whip.png", "jiulonggangbian.png"),
    ("equip_ruixue_sleigh", "equip_ruixue_sleigh.png", "equip_muniuliuma.png"),
    ("blueprint_ruixue_sleigh", "blueprint_ruixue_sleigh.png", "blueprint_muniuliuma.png"),
)

# (guest_template_key, new_source_filename, old_placeholder_filename)
GUEST_AVATAR_UPDATES: tuple[tuple[str, str, str], ...] = (
    ("task_christmas_attendant", "task_christmas_attendant.png", "moneky/59-09_鹿蜀乐童.png"),
)


def _ensure_deterministic_webp(*, kind: str, relative_source: str, max_size: tuple[int, int]) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / kind
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"圣诞活动图片不存在：{source_dir / relative_source}")
    target_name = (
        get_guest_avatar_asset_name(relative_source)
        if kind == "guests"
        else build_deterministic_webp_asset_name("items/", relative_source)
    )
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=max_size, quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _sync_images(apps: Any, schema_editor: Any, *, use_new: bool) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    GuestTemplate = apps.get_model("guests", "GuestTemplate")

    with transaction.atomic(using=database):
        for item_key, new_file, old_file in ITEM_IMAGE_UPDATES:
            source_file = new_file if use_new else old_file
            webp_name = _ensure_deterministic_webp(kind="items", relative_source=source_file, max_size=(200, 200))
            ItemTemplate.objects.using(database).filter(key=item_key).update(image=webp_name)

        for guest_key, new_file, old_file in GUEST_AVATAR_UPDATES:
            source_file = new_file if use_new else old_file
            webp_name = _ensure_deterministic_webp(kind="guests", relative_source=source_file, max_size=(400, 400))
            GuestTemplate.objects.using(database).filter(key=guest_key).update(avatar=webp_name)

        def _clear_caches() -> None:
            cache.delete("battle:guest_templates")

        transaction.on_commit(_clear_caches, using=database, robust=True)


def apply_christmas_event_images(apps: Any, schema_editor: Any) -> None:
    _sync_images(apps, schema_editor, use_new=True)


def revert_christmas_event_images(apps: Any, schema_editor: Any) -> None:
    _sync_images(apps, schema_editor, use_new=False)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0396_christmas_xueye_hongpaoke_event"),
    ]

    operations = [
        migrations.RunPython(apply_christmas_event_images, revert_christmas_event_images, atomic=True),
    ]
