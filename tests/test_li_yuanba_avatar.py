"""验证橙色门客「李元霸」（hero_suitang_0101）专属头像配置与迁移。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import default_storage
from django.db import connection
from django.test import override_settings

from gameplay.services.manor.core import ensure_manor
from guests.avatar import get_guest_avatar_asset_name, resolve_guest_avatar_url
from guests.models import Guest, GuestRarity, GuestTemplate

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0120 = import_module("guests.migrations.0120_li_yuanba_avatar")


def test_suitang_yaml_sets_li_yuanba_exclusive_avatar():
    suitang = yaml.safe_load((DATA / "guests" / "suitang.yaml").read_text(encoding="utf-8"))
    orange_heroes = {row["key"]: row for row in suitang["heroes"]["orange"]}
    li_yuanba = orange_heroes["hero_suitang_0101"]

    assert li_yuanba["name"] == "李元霸"
    assert li_yuanba["avatar"] == "23-05_李元霸.png"
    assert (DATA / "images" / "guests" / li_yuanba["avatar"]).is_file()


@pytest.mark.django_db
def test_migration_0120_updates_li_yuanba_template_avatar_and_generates_webp(tmp_path, django_user_model):
    user = django_user_model.objects.create_user(username="li_yuanba_avatar_tester", password="password123")
    manor = ensure_manor(user)
    template, _ = GuestTemplate.objects.update_or_create(
        key="hero_suitang_0101",
        defaults={
            "name": "李元霸",
            "archetype": "military",
            "rarity": GuestRarity.ORANGE,
            "is_world_unique": True,
            "default_gender": "male",
            "avatar": "guests/monkey_wu_male1.webp",
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        gender="male",
    )

    with override_settings(MEDIA_ROOT=str(tmp_path)):
        expected_asset = get_guest_avatar_asset_name("23-05_李元霸.png")
        schema_editor = SimpleNamespace(connection=connection)
        migration_0120.apply_li_yuanba_avatar(apps, schema_editor)
        # 幂等重跑
        migration_0120.apply_li_yuanba_avatar(apps, schema_editor)

        template.refresh_from_db()
        assert template.avatar.name == expected_asset
        assert default_storage.exists(expected_asset)

        guest.refresh_from_db()
        avatar_url = unquote(resolve_guest_avatar_url(guest))
        assert expected_asset in avatar_url
