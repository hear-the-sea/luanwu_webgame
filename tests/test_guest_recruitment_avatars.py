from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from PIL import Image

from gameplay.services.manor.core import ensure_manor
from guests.avatar import build_guest_avatar_catalog
from guests.models import Guest, GuestTemplate, RecruitmentCandidate, RecruitmentPool
from guests.services.recruitment_guests import bulk_finalize_candidates, finalize_candidate


@pytest.fixture
def avatar_sources(tmp_path, settings, monkeypatch):
    settings.BASE_DIR = tmp_path
    settings.MEDIA_ROOT = tmp_path / "media"
    source_dir = tmp_path / "data" / "images" / "guests"
    source_dir.mkdir(parents=True)
    for tag in ("wen", "wu"):
        for gender in ("male", "female"):
            Image.new("RGB", (40, 60), "red").save(source_dir / f"test_{tag}_{gender}.png")
    monkeypatch.setattr("guests.avatar.get_guest_avatar_catalog", lambda: build_guest_avatar_catalog(source_dir))
    return source_dir


@pytest.fixture
def avatar_manor(django_user_model):
    return ensure_manor(django_user_model.objects.create_user(username="recruit_avatar_owner"))


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("archetype,tag", [("civil", "wen"), ("military", "wu")])
@pytest.mark.parametrize("gender", ["male", "female"])
@pytest.mark.parametrize("template_avatar", ["", "guests/legacy.webp"])
def test_recruitment_persists_matching_avatar(
    avatar_sources,
    avatar_manor,
    settings,
    bulk,
    archetype,
    tag,
    gender,
    template_avatar,
):
    template = GuestTemplate.objects.create(
        key=f"base_gray_{archetype}",
        name="avatar",
        rarity="gray",
        archetype=archetype,
        default_gender=gender,
        avatar=template_avatar,
    )
    pool = RecruitmentPool.objects.create(key="avatar_pool", name="avatar")
    candidates = [
        RecruitmentCandidate.objects.create(
            manor=avatar_manor,
            template=template,
            pool=pool,
            rarity="gray",
            archetype=archetype,
        )
        for _ in range(2 if bulk else 1)
    ]

    if bulk:
        guests, failed = bulk_finalize_candidates(candidates)
        assert failed == []
        assert len(guests) == 2
    else:
        guests = [finalize_candidate(candidates[0])]

    expected = f"guests/test_{tag}_{gender}.webp"
    for guest in guests:
        guest.refresh_from_db()
        assert guest.avatar_asset_key == expected
        assert guest.avatar_url == f"/media/{expected}"
        assert guest.gender == gender
    with Image.open(Path(settings.MEDIA_ROOT) / expected) as image:
        assert image.format == "WEBP"
    assert len(list((Path(settings.MEDIA_ROOT) / "guests").iterdir())) == 1


@pytest.mark.django_db
def test_recruitment_preserves_named_template_avatar(avatar_sources, avatar_manor):
    template = GuestTemplate.objects.create(
        key="named_guest",
        name="named",
        rarity="green",
        avatar="guests/named.webp",
    )
    pool = RecruitmentPool.objects.create(key="named_pool", name="named")
    candidate = RecruitmentCandidate.objects.create(
        manor=avatar_manor,
        template=template,
        pool=pool,
        rarity="green",
        archetype="civil",
    )
    guest = finalize_candidate(candidate)
    assert guest.avatar_asset_key == ""
    assert guest.avatar_url == "/media/guests/named.webp"


@pytest.mark.django_db
def test_backfill_previews_then_repairs_and_is_idempotent(avatar_sources, avatar_manor, settings):
    template = GuestTemplate.objects.create(key="base_gray_civil", name="gray", rarity="gray", archetype="civil")
    guest = Guest.objects.create(manor=avatar_manor, template=template, gender="female")
    preserved = Guest.objects.create(
        manor=avatar_manor,
        template=template,
        gender="male",
        avatar_asset_key="guests/existing.webp",
    )
    disguised = Guest.objects.create(
        manor=avatar_manor,
        template=template,
        gender="male",
        avatar_override_key="super_guest_disguise",
    )
    output = StringIO()

    call_command("backfill_guest_avatars", stdout=output)
    guest.refresh_from_db()
    assert guest.avatar_asset_key == ""
    assert not Path(settings.MEDIA_ROOT).exists()
    assert "mode=dry-run" in output.getvalue()
    assert "ready=1" in output.getvalue()

    call_command("backfill_guest_avatars", apply=True, stdout=StringIO())
    guest.refresh_from_db()
    assert guest.avatar_url == "/media/guests/test_wen_female.webp"
    preserved.refresh_from_db()
    disguised.refresh_from_db()
    assert preserved.avatar_asset_key == "guests/existing.webp"
    assert disguised.avatar_asset_key == ""

    output = StringIO()
    call_command("backfill_guest_avatars", apply=True, stdout=output)
    assert "updated=0" in output.getvalue()


@pytest.mark.django_db
def test_backfill_reports_missing_source_without_writes(avatar_sources, avatar_manor, settings):
    template = GuestTemplate.objects.create(key="base_gray_civil", name="gray", rarity="gray", archetype="civil")
    guest = Guest.objects.create(manor=avatar_manor, template=template, gender="unknown")
    output = StringIO()
    with pytest.raises(CommandError, match="1"):
        call_command("backfill_guest_avatars", apply=True, stdout=output)
    guest.refresh_from_db()
    assert guest.avatar_asset_key == ""
    assert "unavailable=1" in output.getvalue()
    assert not Path(settings.MEDIA_ROOT).exists()


@pytest.mark.django_db
def test_backfill_preserves_template_portrait_and_limits_scope(
    avatar_sources, avatar_manor, settings, django_user_model
):
    media_dir = Path(settings.MEDIA_ROOT) / "guests"
    media_dir.mkdir(parents=True)
    Image.new("RGB", (40, 60)).save(media_dir / "legacy.webp")
    template = GuestTemplate.objects.create(
        key="base_gray_civil",
        name="gray",
        rarity="gray",
        archetype="civil",
        avatar="guests/legacy.webp",
    )
    visible = Guest.objects.create(manor=avatar_manor, template=template, gender="female")
    other_template = GuestTemplate.objects.create(
        key="base_gray_military",
        name="gray",
        rarity="gray",
        archetype="military",
    )
    guests = [Guest.objects.create(manor=avatar_manor, template=other_template, gender="male") for _ in range(2)]
    other_manor = ensure_manor(django_user_model.objects.create_user(username="other_avatar_owner"))
    outside = Guest.objects.create(manor=other_manor, template=other_template, gender="female")
    call_command("backfill_guest_avatars", apply=True, manor_id=avatar_manor.pk, limit=2, stdout=StringIO())
    visible.refresh_from_db()
    outside.refresh_from_db()
    assert visible.avatar_asset_key == ""
    assert outside.avatar_asset_key == ""
    assert Guest.objects.filter(pk__in=[guest.pk for guest in guests]).exclude(avatar_asset_key="").count() == 1


@pytest.mark.django_db
def test_backfill_reports_storage_failure(avatar_sources, avatar_manor, monkeypatch):
    template = GuestTemplate.objects.create(key="base_gray_civil", name="gray", rarity="gray", archetype="civil")
    guest = Guest.objects.create(manor=avatar_manor, template=template, gender="male")

    def fail_save(*args, **kwargs):
        raise PermissionError("media is not writable")

    monkeypatch.setattr("guests.avatar.default_storage.save", fail_save)
    with pytest.raises(CommandError):
        call_command("backfill_guest_avatars", apply=True, stdout=StringIO())
    guest.refresh_from_db()
    assert guest.avatar_asset_key == ""


@pytest.mark.django_db
def test_backfill_does_not_overwrite_concurrent_assignment(avatar_sources, avatar_manor, monkeypatch):
    from guests.management.commands import backfill_guest_avatars

    template = GuestTemplate.objects.create(key="base_gray_civil", name="gray", rarity="gray", archetype="civil")
    guest = Guest.objects.create(manor=avatar_manor, template=template, gender="male")
    original_prepare = backfill_guest_avatars.ensure_guest_avatar_asset

    def assign_before_update(filename):
        Guest.objects.filter(pk=guest.pk).update(avatar_asset_key="guests/concurrent.webp")
        return original_prepare(filename)

    monkeypatch.setattr(backfill_guest_avatars, "ensure_guest_avatar_asset", assign_before_update)
    call_command("backfill_guest_avatars", apply=True, stdout=StringIO())
    guest.refresh_from_db()
    assert guest.avatar_asset_key == "guests/concurrent.webp"


def test_base_black_and_gray_avatar_catalog_covers_all_assets_uniquely():
    import yaml

    from guests.avatar import BASE_GUEST_AVATAR_DIRECTORY, BASE_TEMPLATE_GENDER_AVATARS, INSTANCE_AVATAR_TEMPLATE_KEYS

    base_dir = Path(__file__).resolve().parents[1]
    base_yaml = yaml.safe_load((base_dir / "data" / "guests" / "base.yaml").read_text(encoding="utf-8"))
    heroes = base_yaml["heroes"]
    expected_keys = {entry["key"] for rarity in ("black", "gray") for entry in heroes[rarity]}
    assert INSTANCE_AVATAR_TEMPLATE_KEYS == expected_keys

    images_root = base_dir / "data" / "images" / "guests"
    black_dir = images_root / BASE_GUEST_AVATAR_DIRECTORY
    disk_images = {f"black/{path.name}" for path in black_dir.iterdir() if path.is_file()}
    assert all(path.endswith(".png") for path in disk_images)

    configured_images: list[str] = []
    for template_key in expected_keys:
        for gender in ("male", "female"):
            entries = BASE_TEMPLATE_GENDER_AVATARS[(template_key, gender)]
            assert entries
            for relative_name in entries:
                configured_images.append(relative_name)
                image_path = images_root / relative_name
                assert image_path.is_file()
                with Image.open(image_path) as image:
                    image.verify()

    assert len(configured_images) == len(set(configured_images))
    assert {name for name in configured_images if name.startswith("black/")} == disk_images

    for entry in heroes["black"]:
        fallback = entry.get("avatar")
        assert isinstance(fallback, str) and (fallback.startswith("black/") or fallback == "buyi.png")
        assert (images_root / fallback).is_file()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("template_key", "rarity", "archetype"),
    [
        ("base_black_military", "black", "military"),
        ("base_black_military_2", "black", "military"),
        ("base_black_military_3", "black", "military"),
        ("base_black_military_4", "black", "civil"),
        ("base_black_military_5", "black", "military"),
        ("base_gray_civil", "gray", "civil"),
        ("base_gray_military", "gray", "military"),
    ],
)
@pytest.mark.parametrize("gender", ["male", "female"])
def test_recruitment_assigns_curated_black_folder_avatar_by_template_and_gender(
    avatar_manor,
    tmp_path,
    settings,
    template_key,
    rarity,
    archetype,
    gender,
):
    from urllib.parse import unquote

    from django.core.files.storage import default_storage

    from guests.avatar import BASE_TEMPLATE_GENDER_AVATARS, get_guest_avatar_asset_name

    settings.MEDIA_ROOT = tmp_path / "media"
    template = GuestTemplate.objects.create(
        key=template_key,
        name=template_key,
        rarity=rarity,
        archetype=archetype,
        default_gender=gender,
        avatar="guests/legacy_buyi.webp" if rarity == "black" else "",
    )
    pool = RecruitmentPool.objects.create(key=f"curated_{template_key}_{gender}", name="curated")
    candidate = RecruitmentCandidate.objects.create(
        manor=avatar_manor,
        template=template,
        pool=pool,
        rarity=rarity,
        archetype=archetype,
    )

    guest = finalize_candidate(candidate)
    guest.refresh_from_db()

    expected_assets = {
        get_guest_avatar_asset_name(filename) for filename in BASE_TEMPLATE_GENDER_AVATARS[(template_key, gender)]
    }
    assert guest.gender == gender
    assert guest.avatar_asset_key in expected_assets
    assert guest.avatar_url == default_storage.url(guest.avatar_asset_key)
    assert unquote(guest.avatar_url) == f"/media/{guest.avatar_asset_key}"
    with Image.open(Path(settings.MEDIA_ROOT) / guest.avatar_asset_key) as image:
        assert image.format == "WEBP"


@pytest.mark.django_db
def test_backfill_supports_black_template_curated_avatar_and_rejects_unlisted_dir(avatar_manor, tmp_path, settings):
    from guests.avatar import ensure_guest_avatar_asset, get_guest_avatar_asset_name

    settings.MEDIA_ROOT = tmp_path / "media"
    template = GuestTemplate.objects.create(
        key="base_black_military",
        name="布衣百姓",
        rarity="black",
        archetype="military",
    )
    guest = Guest.objects.create(manor=avatar_manor, template=template, gender="female")

    call_command("backfill_guest_avatars", apply=True, stdout=StringIO())
    guest.refresh_from_db()

    assert guest.avatar_asset_key == get_guest_avatar_asset_name("black/29-08_女辎重兵.png")
    assert ensure_guest_avatar_asset("other/29-08_女辎重兵.png") == ""


@pytest.mark.django_db
def test_conversion_template_reuse_and_migration_0111_sync_source_avatar(avatar_manor):
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.services.inventory.guest_reset_helpers import _get_or_create_rarity_conversion_template
    from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX

    source = GuestTemplate.objects.create(
        key="hero_avatar_sync_source",
        name="石绣云",
        rarity="green",
        archetype="civil",
        recruitable=True,
        avatar="guests/monkey_wen_female10.webp",
    )
    stale_conv = GuestTemplate.objects.create(
        key=f"{RARITY_CONVERSION_TEMPLATE_KEY_PREFIX}blue_{source.pk}",
        name="石绣云",
        rarity="blue",
        archetype="civil",
        recruitable=False,
        avatar="",
    )
    source_stale = GuestTemplate.objects.create(
        key="hero_avatar_sync_stale",
        name="鲍三娘",
        rarity="blue",
        archetype="military",
        recruitable=True,
        avatar="guests/monkey_wu_female3.webp",
    )
    outdated_conv = GuestTemplate.objects.create(
        key=f"{RARITY_CONVERSION_TEMPLATE_KEY_PREFIX}purple_{source_stale.pk}",
        name="鲍三娘",
        rarity="purple",
        archetype="military",
        recruitable=False,
        avatar="guests/old_random.webp",
    )

    # 存量未易容转换门客身上因旧空模板写入的随机 avatar_asset_key 应被清理，已易容门客保持不变
    plain_conv_guest = Guest.objects.create(
        manor=avatar_manor,
        template=stale_conv,
        avatar_asset_key="guests/stale_random_fallback.webp",
    )
    disguised_conv_guest = Guest.objects.create(
        manor=avatar_manor,
        template=stale_conv,
        avatar_asset_key="guests/custom_disguise.webp",
        original_avatar_asset_key="guests/monkey_wen_female10.webp",
        super_disguise_applied=True,
    )

    migration = import_module("guests.migrations.0111_sync_conversion_template_avatars")
    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration.sync_rarity_conversion_avatars(apps, schema)

    stale_conv.refresh_from_db()
    outdated_conv.refresh_from_db()
    plain_conv_guest.refresh_from_db()
    disguised_conv_guest.refresh_from_db()
    assert stale_conv.avatar.name == "guests/monkey_wen_female10.webp"
    assert outdated_conv.avatar.name == "guests/monkey_wu_female3.webp"
    assert plain_conv_guest.avatar_asset_key == ""
    assert disguised_conv_guest.avatar_asset_key == "guests/custom_disguise.webp"

    # 复用已有转换模板时，若源模板头像后续更新，也应同步更新转换模板头像。
    source.avatar = "guests/monkey_wen_female9.webp"
    source.save(update_fields=["avatar"])
    guest = Guest.objects.create(manor=avatar_manor, template=source)
    reused = _get_or_create_rarity_conversion_template(guest, target_rarity="blue")
    assert reused.pk == stale_conv.pk
    assert reused.avatar.name == "guests/monkey_wen_female9.webp"
