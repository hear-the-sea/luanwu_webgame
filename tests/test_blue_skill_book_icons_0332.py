"""全部蓝色技能书图标统一（skill2）与迁移 0332 回归测试。"""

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
migration_0332 = import_module("gameplay.migrations.0332_sync_all_blue_skill_book_icons")

EXPECTED_BLUE_SKILL_BOOKS = {
    "book_fatal_chain_sword",
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_last_chance_revival",
    "book_draw_enemy_blades",
    "book_thunder_nine_heavens",
    "book_tangseng_sermon",
}


def _load_items_by_key() -> dict[str, dict]:
    payload = load_item_templates_payload((DATA / "item_templates.yaml"))
    return {entry["key"]: entry for entry in payload["items"]}


def test_all_blue_skill_books_in_yaml_use_blue_icon():
    items = _load_items_by_key()
    blue_books = {
        key: entry
        for key, entry in items.items()
        if entry.get("effect_type") == "skill_book" and entry.get("rarity") == "blue"
    }
    assert set(blue_books) == EXPECTED_BLUE_SKILL_BOOKS
    for key, entry in blue_books.items():
        assert entry["image"] == "skill2.png", key
        assert (DATA / "images" / "items" / entry["image"]).is_file()


@pytest.mark.django_db
def test_migration_0332_aligns_all_blue_skill_book_icons_and_reverts_cleanly():
    items = _load_items_by_key()
    schema = SimpleNamespace(connection=connection)

    blue_ref_image = "items/custom_blue_0332.webp"
    purple_ref_image = "items/custom_purple_0332.webp"
    green_ref_image = "items/custom_green_0332.webp"

    for key in EXPECTED_BLUE_SKILL_BOOKS:
        defaults = _build_item_defaults(items[key])
        defaults["image"] = purple_ref_image if key == "book_thunder_nine_heavens" else blue_ref_image
        ItemTemplate.objects.update_or_create(key=key, defaults=defaults)

    purple_defaults = _build_item_defaults(items["book_five_thunder_descent"])
    purple_defaults["image"] = purple_ref_image
    ItemTemplate.objects.update_or_create(key="book_five_thunder_descent", defaults=purple_defaults)

    green_defaults = _build_item_defaults(items["book_ice_curse"])
    green_defaults["image"] = green_ref_image
    ItemTemplate.objects.update_or_create(key="book_ice_curse", defaults=green_defaults)

    # 连续正向执行两次，所有蓝书统一对齐蓝书参考图标，绿/紫书不受影响
    for _ in range(2):
        migration_0332.apply_blue_skill_book_icons(apps, schema)

    for key in EXPECTED_BLUE_SKILL_BOOKS:
        assert ItemTemplate.objects.get(key=key).image.name == blue_ref_image, key
    assert ItemTemplate.objects.get(key="book_five_thunder_descent").image.name == purple_ref_image
    assert ItemTemplate.objects.get(key="book_ice_curse").image.name == green_ref_image

    # 回滚仅恢复雷动九天为紫书图标，其余蓝书保持不变
    migration_0332.revert_blue_skill_book_icons(apps, schema)
    assert ItemTemplate.objects.get(key="book_thunder_nine_heavens").image.name == purple_ref_image
    for key in EXPECTED_BLUE_SKILL_BOOKS - {"book_thunder_nine_heavens"}:
        assert ItemTemplate.objects.get(key=key).image.name == blue_ref_image, key

    # 无蓝书参考路径时兜底为 items/skill2.webp
    ItemTemplate.objects.filter(key__in=migration_0332.BLUE_IMAGE_REFERENCE_KEYS).update(image="")
    migration_0332.apply_blue_skill_book_icons(apps, schema)
    for key in EXPECTED_BLUE_SKILL_BOOKS:
        assert ItemTemplate.objects.get(key=key).image.name == migration_0332.BLUE_IMAGE_FALLBACK, key
