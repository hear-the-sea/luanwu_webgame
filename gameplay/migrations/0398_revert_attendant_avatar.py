"""将「雪橇侍童」头像切回原使用的鹿蜀乐童素材（moneky/59-09_鹿蜀乐童.png）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import (
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from guests.avatar import get_guest_avatar_asset_name

GUEST_KEY = "task_christmas_attendant"
OLD_AVATAR = "moneky/59-09_鹿蜀乐童.png"
CUSTOM_AVATAR = "task_christmas_attendant.png"


def _ensure_guest_webp(relative_source: str) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"雪橇侍童头像不存在：{source_dir / relative_source}")
    target_name = get_guest_avatar_asset_name(relative_source)
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=(400, 400), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def _sync_avatar(apps: Any, schema_editor: Any, relative_source: str) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    with transaction.atomic(using=database):
        webp_name = _ensure_guest_webp(relative_source)
        GuestTemplate.objects.using(database).filter(key=GUEST_KEY).update(avatar=webp_name)

        def _clear_caches() -> None:
            cache.delete("battle:guest_templates")

        transaction.on_commit(_clear_caches, using=database, robust=True)


def apply_revert_attendant_avatar(apps: Any, schema_editor: Any) -> None:
    _sync_avatar(apps, schema_editor, OLD_AVATAR)


def revert_attendant_avatar(apps: Any, schema_editor: Any) -> None:
    _sync_avatar(apps, schema_editor, CUSTOM_AVATAR)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0397_update_christmas_event_images"),
    ]

    operations = [
        migrations.RunPython(apply_revert_attendant_avatar, revert_attendant_avatar, atomic=True),
    ]
