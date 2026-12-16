"""验证紫色门客「程咬金」（hero_cheng_yaojin）头像更换配置与迁移。"""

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
migration_0122 = import_module("guests.migrations.0122_cheng_yaojin_avatar")


def test_suitang_yaml_sets_cheng_yaojin_avatar():
    suitang = yaml.safe_load((DATA / "guests" / "suitang.yaml").read_text(encoding="utf-8"))
    purple_heroes = {row["key"]: row for row in suitang["heroes"]["purple"]}
    cheng = purple_heroes["hero_cheng_yaojin"]

    assert cheng["name"] == "程咬金"
    assert cheng["avatar"] == "23-01_程咬金.png"
    assert (DATA / "images" / "guests" / cheng["avatar"]).is_file()


@pytest.mark.django_db
def test_migration_0122_updates_cheng_yaojin_template_avatar_and_generates_webp(tmp_path, django_user_model):
    user = django_user_model.objects.create_user(username="cheng_yaojin_avatar_tester", password="password123")
    manor = ensure_manor(user)
    template, _ = GuestTemplate.objects.update_or_create(
        key="hero_cheng_yaojin",
        defaults={
            "name": "程咬金",
            "archetype": "military",
            "rarity": GuestRarity.PURPLE,
            "default_gender": "male",
            "avatar": "guests/monkey__任务__程咬金.webp",
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        gender="male",
    )

    with override_settings(MEDIA_ROOT=str(tmp_path)):
        expected_asset = get_guest_avatar_asset_name("23-01_程咬金.png")
        schema_editor = SimpleNamespace(connection=connection)
        migration_0122.apply_cheng_yaojin_avatar(apps, schema_editor)
        # 幂等重跑
        migration_0122.apply_cheng_yaojin_avatar(apps, schema_editor)

        template.refresh_from_db()
        assert template.avatar.name == expected_asset
        assert default_storage.exists(expected_asset)

        guest.refresh_from_db()
        avatar_url = unquote(resolve_guest_avatar_url(guest))
        assert expected_asset in avatar_url
