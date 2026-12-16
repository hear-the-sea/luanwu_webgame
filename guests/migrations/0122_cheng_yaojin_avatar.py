"""将紫色门客「程咬金」（hero_cheng_yaojin）头像更换为 23-01_程咬金.png。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import (
    clear_preferred_webp_cache,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from guests.avatar import get_guest_avatar_asset_name

CHENG_YAOJIN_TEMPLATE_KEY = "hero_cheng_yaojin"
CHENG_YAOJIN_AVATAR_SOURCE = "23-01_程咬金.png"


def _ensure_guest_webp(relative_source: str) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"程咬金头像源文件不存在：{source_dir / relative_source}")
    target_name = get_guest_avatar_asset_name(relative_source)
    if is_deterministic_webp_asset_fresh(default_storage, target_name, source):
        return target_name
    content, _ = compress_and_resize_image(source, max_size=(400, 400), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def apply_cheng_yaojin_avatar(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    avatar_path = _ensure_guest_webp(CHENG_YAOJIN_AVATAR_SOURCE)

    with transaction.atomic(using=database):
        template = (
            GuestTemplate.objects.using(database).select_for_update().filter(key=CHENG_YAOJIN_TEMPLATE_KEY).first()
        )
        if template is not None and (template.avatar.name if template.avatar else "") != avatar_path:
            template.avatar = avatar_path
            template.save(using=database, update_fields=["avatar"])

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)
        transaction.on_commit(clear_preferred_webp_cache, using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0121_genie_avatar_update"),
    ]

    operations = [
        migrations.RunPython(
            apply_cheng_yaojin_avatar,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
