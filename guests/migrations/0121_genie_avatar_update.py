"""更换紫色门客「灯神」（orig_aladdin_genie）头像为灯神.jpeg，并强制重生成确定性 WebP 资产。"""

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
    resolve_image_source_path,
    save_deterministic_webp_asset,
)
from guests.avatar import get_guest_avatar_asset_name

GENIE_TEMPLATE_KEY = "orig_aladdin_genie"
GENIE_AVATAR_SOURCE = "灯神.jpeg"


def _rebuild_genie_webp(relative_source: str) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"灯神头像源文件不存在：{source_dir / relative_source}")
    target_name = get_guest_avatar_asset_name(relative_source)
    # 生产环境可能已存在旧版同名 guests/灯神.webp，此处无条件重压缩并覆盖写入，避免受文件 mtime 影响而跳过。
    content, _ = compress_and_resize_image(source, max_size=(400, 400), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def apply_genie_avatar_update(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    avatar_path = _rebuild_genie_webp(GENIE_AVATAR_SOURCE)

    with transaction.atomic(using=database):
        template = GuestTemplate.objects.using(database).select_for_update().filter(key=GENIE_TEMPLATE_KEY).first()
        if template is not None and (template.avatar.name if template.avatar else "") != avatar_path:
            template.avatar = avatar_path
            template.save(using=database, update_fields=["avatar"])

        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)
        transaction.on_commit(clear_preferred_webp_cache, using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0120_li_yuanba_avatar"),
        ("gameplay", "0366_aladdin_magic_lamp"),
    ]

    operations = [
        migrations.RunPython(
            apply_genie_avatar_update,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
