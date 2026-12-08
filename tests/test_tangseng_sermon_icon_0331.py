"""《唐僧说禅》秘术蓝色技能书图标修正与迁移 0331 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import ItemTemplate

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0331 = import_module("gameplay.migrations.0331_tangseng_sermon_blue_icon")


def _load_items_by_key() -> dict[str, dict]:
    payload = load_item_templates_payload((DATA / "item_templates.yaml"))
    return {entry["key"]: entry for entry in payload["items"]}


def test_tangseng_sermon_yaml_uses_blue_skill_book_icon():
    items = _load_items_by_key()
    book = items["book_tangseng_sermon"]
    assert book["rarity"] == "blue"
    assert book["image"] == "skill2.png"
    assert (DATA / "images" / "items" / book["image"]).is_file()


@pytest.mark.django_db
def test_migration_0331_updates_tangseng_sermon_icon_idempotently_and_reversibly():
    items = _load_items_by_key()
    schema = SimpleNamespace(connection=connection)

    blue_ref_image = "items/custom_blue_skill2.webp"
    purple_ref_image = "items/custom_purple_skill3.webp"

    blue_defaults = _build_item_defaults(items["book_flower_rain"])
    blue_defaults["image"] = blue_ref_image
    ItemTemplate.objects.update_or_create(key="book_flower_rain", defaults=blue_defaults)

    purple_defaults = _build_item_defaults(items["book_five_thunder_descent"])
    purple_defaults["image"] = purple_ref_image
    ItemTemplate.objects.update_or_create(key="book_five_thunder_descent", defaults=purple_defaults)

    book_defaults = _build_item_defaults(items["book_tangseng_sermon"])
    book_defaults["image"] = purple_ref_image
    ItemTemplate.objects.update_or_create(key="book_tangseng_sermon", defaults=book_defaults)

    # 连续正向执行两次，验证复用线上蓝书参考路径且幂等
    for _ in range(2):
        migration_0331.apply_tangseng_sermon_blue_icon(apps, schema)

    book = ItemTemplate.objects.get(key="book_tangseng_sermon")
    assert book.image.name == blue_ref_image

    # 回滚后恢复为紫书参考路径
    migration_0331.revert_tangseng_sermon_blue_icon(apps, schema)
    book.refresh_from_db()
    assert book.image.name == purple_ref_image

    # 无参考样本时兜底为确定性 WebP 路径 items/skill2.webp
    ItemTemplate.objects.filter(key__in=migration_0331.BLUE_IMAGE_REFERENCE_KEYS).delete()
    migration_0331.apply_tangseng_sermon_blue_icon(apps, schema)
    book.refresh_from_db()
    assert book.image.name == migration_0331.BLUE_IMAGE_FALLBACK
