"""校准近期 6 张门客头像源文件背景色后，强制重生成对应的确定性 WebP 资产。"""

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

CALIBRATED_AVATAR_SOURCES = (
    "圣诞老人.jpeg",
    "鲁道夫.jpeg",
    "task_christmas_attendant.png",
    "灯神.jpeg",
    "金童.webp",
    "玉女.webp",
)


def _rebuild_avatar_webp(relative_source: str) -> str:
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    source = resolve_image_source_path(source_dir, relative_source)
    if source is None:
        raise FileNotFoundError(f"门客头像源文件不存在：{source_dir / relative_source}")
    target_name = get_guest_avatar_asset_name(relative_source)
    # 生产环境可能已存在旧版同名 WebP，此处无条件重压缩并覆盖写入，避免受文件 mtime 影响而跳过。
    content, _ = compress_and_resize_image(source, max_size=(400, 400), quality=85, convert_to_webp=True)
    return save_deterministic_webp_asset(default_storage, target_name, content, overwrite=True)


def apply_calibrated_guest_avatars(apps: Any, schema_editor: Any) -> None:
    del apps
    database = schema_editor.connection.alias
    for relative_source in CALIBRATED_AVATAR_SOURCES:
        _rebuild_avatar_webp(relative_source)

    with transaction.atomic(using=database):
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), using=database, robust=True)
        transaction.on_commit(clear_preferred_webp_cache, using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("guests", "0134_simplify_santa_skill_description"),
    ]

    operations = [
        migrations.RunPython(
            apply_calibrated_guest_avatars,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
