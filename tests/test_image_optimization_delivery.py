"""图片自动化 WebP 解析、尺寸预算、归一化命令与 Service Worker 交付测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.test import Client
from PIL import Image

from core.utils.image_utils import (
    clear_preferred_webp_cache,
    resolve_image_source_path,
    resolve_preferred_webp_storage_name,
)
from gameplay.models import ItemTemplate
from scripts.prepare_webp_images import prepare_image, resolve_auto_max_size

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_image_bytes(size: tuple[int, int], *, fmt: str = "PNG", color=(180, 120, 60, 255)) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    buf = BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt)
    return buf.getvalue()


def test_resolve_image_source_path_supports_png_webp_bidirectional_fallback(tmp_path: Path):
    source_root = tmp_path / "items"
    source_root.mkdir()

    # 仅存在 webp 时，YAML 配置写 png 也能自动解析到 webp
    webp_only = source_root / "sword.webp"
    webp_only.write_bytes(_make_image_bytes((64, 64), fmt="WEBP"))
    assert resolve_image_source_path(source_root, "sword.png") == webp_only

    # 同时存在 png 和 webp 时优先命中原配置路径
    png_exact = source_root / "sword.png"
    png_exact.write_bytes(_make_image_bytes((64, 64), fmt="PNG"))
    assert resolve_image_source_path(source_root, "sword.png") == png_exact

    # YAML 写 webp 而目录里仅存在 png 时也能自动回退
    png_only = source_root / "shield.png"
    png_only.write_bytes(_make_image_bytes((64, 64), fmt="PNG"))
    assert resolve_image_source_path(source_root, "shield.webp") == png_only

    # 越界路径被严格拒绝
    outside = tmp_path / "secret.png"
    outside.write_bytes(_make_image_bytes((16, 16), fmt="PNG"))
    assert resolve_image_source_path(source_root, "../secret.png") is None


def test_resolve_preferred_webp_storage_name_upgrades_legacy_png_without_touching_webp(tmp_path: Path):
    clear_preferred_webp_cache()
    storage = FileSystemStorage(location=str(tmp_path), base_url="/media/")

    # 已是 webp 直接原样返回
    assert resolve_preferred_webp_storage_name(storage, "items/foo.webp") == "items/foo.webp"

    # 仅存在旧 png 时保持原名
    storage.save("items/legacy.png", ContentFile(_make_image_bytes((32, 32), fmt="PNG")))
    assert resolve_preferred_webp_storage_name(storage, "items/legacy.png") == "items/legacy.png"

    # 仅存在 .png.webp 伴随副本时自动升级
    storage.save("items/legacy.png.webp", ContentFile(_make_image_bytes((32, 32), fmt="WEBP")))
    clear_preferred_webp_cache()
    assert resolve_preferred_webp_storage_name(storage, "items/legacy.png") == "items/legacy.png.webp"

    # 存在同名缩略 .webp 时优先使用 .webp
    storage.save("items/legacy.webp", ContentFile(_make_image_bytes((32, 32), fmt="WEBP")))
    clear_preferred_webp_cache()
    assert resolve_preferred_webp_storage_name(storage, "items/legacy.png") == "items/legacy.webp"

    # 历史带 7 位随机后缀的 .webp 在磁盘缺失时，自动回退到去后缀的规范 .webp
    storage.save("items/zhixuesan.webp", ContentFile(_make_image_bytes((32, 32), fmt="WEBP")))
    clear_preferred_webp_cache()
    assert resolve_preferred_webp_storage_name(storage, "items/zhixuesan_BsGW8Ut.webp") == "items/zhixuesan.webp"

    # 若带 7 位随机后缀的原文件本身存在，优先保留原路径不改写
    storage.save("items/zhixuesan_BsGW8Ut.webp", ContentFile(_make_image_bytes((32, 32), fmt="WEBP")))
    clear_preferred_webp_cache()
    assert (
        resolve_preferred_webp_storage_name(storage, "items/zhixuesan_BsGW8Ut.webp") == "items/zhixuesan_BsGW8Ut.webp"
    )

    # 历史带 7 位随机后缀的 .png 缺失时，也能回退到去后缀的规范 .webp
    clear_preferred_webp_cache()
    assert resolve_preferred_webp_storage_name(storage, "items/zhixuesan_Ab12Cd3.png") == "items/zhixuesan.webp"


@pytest.mark.django_db
def test_webp_image_field_url_automatically_serves_existing_webp_for_legacy_png(settings, tmp_path: Path):
    settings.MEDIA_ROOT = tmp_path
    clear_preferred_webp_cache()

    item_dir = tmp_path / "items"
    item_dir.mkdir(parents=True, exist_ok=True)
    (item_dir / "old_relic.png").write_bytes(_make_image_bytes((400, 400), fmt="PNG"))
    (item_dir / "old_relic.webp").write_bytes(_make_image_bytes((200, 200), fmt="WEBP"))

    item = ItemTemplate.objects.create(
        key="test_legacy_png_url",
        name="旧图测试道具",
        image="items/old_relic.png",
    )
    assert item.image.name == "items/old_relic.png"
    assert item.image.url.endswith("/items/old_relic.webp")


def test_prepare_webp_images_resizes_when_max_size_given_and_preserves_season_assets(tmp_path: Path):
    media_root = tmp_path / "media"
    (media_root / "items").mkdir(parents=True)
    oversized = media_root / "items" / "huge.png"
    oversized.write_bytes(_make_image_bytes((800, 600), fmt="PNG"))

    assert resolve_auto_max_size(media_root, oversized) == (200, 200)

    static_root = tmp_path / "staticfiles"
    assert resolve_auto_max_size(static_root, static_root / "season-assets/river/town.png") is None
    assert resolve_auto_max_size(static_root, static_root / "season-troops/shixuetieqi.png") is None
    assert resolve_auto_max_size(static_root, static_root / "images/buildings/test.png") == (960, 960)
    assert resolve_auto_max_size(static_root, static_root / "images/works/test.png") == (440, 440)

    first = prepare_image(oversized, apply=True, max_size=(200, 200))
    assert first["status"] == "converted"
    companion = oversized.with_name("huge.png.webp")
    with Image.open(companion) as converted:
        assert converted.format == "WEBP"
        assert converted.size == (200, 150)

    second = prepare_image(oversized, apply=True, max_size=(200, 200))
    assert second["status"] == "current"


@pytest.mark.django_db
def test_normalize_media_webp_command_dry_run_and_apply(settings, tmp_path: Path):
    settings.MEDIA_ROOT = tmp_path
    clear_preferred_webp_cache()

    items_dir = tmp_path / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    (items_dir / "big_legacy.png").write_bytes(_make_image_bytes((600, 600), fmt="PNG"))
    (items_dir / "oversized.webp").write_bytes(_make_image_bytes((500, 500), fmt="WEBP"))

    legacy_item = ItemTemplate.objects.create(
        key="norm_legacy_png",
        name="旧PNG物品",
        image="items/big_legacy.png",
    )
    oversized_item = ItemTemplate.objects.create(
        key="norm_oversized_webp",
        name="超尺寸WebP物品",
        image="items/oversized.webp",
    )

    # 默认 dry-run 不改数据库
    call_command("normalize_media_webp", "--models", "items")
    legacy_item.refresh_from_db()
    oversized_item.refresh_from_db()
    assert legacy_item.image.name == "items/big_legacy.png"
    assert oversized_item.image.name == "items/oversized.webp"

    # --apply 归一化并压缩到 200x200 以内，同时保留旧文件
    call_command("normalize_media_webp", "--models", "items", "--apply")
    legacy_item.refresh_from_db()
    oversized_item.refresh_from_db()
    assert legacy_item.image.name == "items/big_legacy.webp"
    assert oversized_item.image.name.endswith("_opt.webp")
    assert (items_dir / "big_legacy.png").is_file()

    with Image.open(tmp_path / legacy_item.image.name) as im1:
        assert im1.format == "WEBP" and im1.width <= 200 and im1.height <= 200
    with Image.open(tmp_path / oversized_item.image.name) as im2:
        assert im2.format == "WEBP" and im2.width <= 200 and im2.height <= 200


@pytest.mark.django_db
def test_service_worker_endpoint_headers_and_etag_304():
    client = Client()
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert "javascript" in response["Content-Type"]
    assert response["Cache-Control"] == "no-cache"
    assert response["Service-Worker-Allowed"] == "/"
    assert response.get("ETag")
    assert b"webgame-img-static-v2" in response.content

    cached_response = client.get("/sw.js", HTTP_IF_NONE_MATCH=response["ETag"])
    assert cached_response.status_code == 304
    assert cached_response["Cache-Control"] == "no-cache"


def test_optimized_static_images_stay_within_display_budgets():
    static_images = PROJECT_ROOT / "static" / "images"
    expectations = {
        "buildings/冶炼坊.webp": (512, 512, 120_000),
        "buildings/青龙擂.webp": (960, 540, 220_000),
        "buildings/白虎擂.webp": (960, 540, 220_000),
        "buildings/3v3车轮战.webp": (960, 540, 240_000),
        "buildings/竞技场.webp": (768, 419, 160_000),
        "buildings/围攻光明顶.webp": (768, 419, 160_000),
        "guild_technology/shixuetieqi.webp": (256, 256, 40_000),
        "guild_technology/route_public.webp": (128, 128, 15_000),
    }
    for rel, (max_w, max_h, max_bytes) in expectations.items():
        path = static_images / rel
        assert path.is_file(), f"missing optimized asset: {rel}"
        assert path.stat().st_size <= max_bytes, f"{rel} too large: {path.stat().st_size}"
        with Image.open(path) as img:
            assert img.format == "WEBP"
            assert img.width <= max_w and img.height <= max_h

    for work_img in (static_images / "works").glob("*.webp"):
        with Image.open(work_img) as img:
            assert img.width <= 440 and img.height <= 440


def test_base_template_preloads_banner_and_loads_image_experience():
    base_html = (PROJECT_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert 'rel="preload" as="image" href="{% static \'images/main.webp\' %}" fetchpriority="high"' in base_html
    assert "js/image_experience.js" in base_html


def test_caddyfile_serves_service_worker_at_edge():
    caddyfile = (PROJECT_ROOT / "docker" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "@service_worker path /sw.js" in caddyfile
    assert 'header Service-Worker-Allowed "/"' in caddyfile
    assert 'header Cache-Control "no-cache"' in caddyfile


def test_diaochan_web_favicons_are_compressed_and_wired(client):
    static_images = PROJECT_ROOT / "static" / "images"
    fav64 = static_images / "favicon-64.png"
    fav_ico = static_images / "favicon.ico"
    apple = static_images / "apple-touch-icon.png"

    assert fav64.is_file() and fav64.stat().st_size <= 12_000
    assert fav_ico.is_file() and fav_ico.stat().st_size <= 20_000
    assert apple.is_file() and apple.stat().st_size <= 40_000

    with Image.open(fav64) as img:
        assert img.size == (64, 64)
    with Image.open(apple) as img:
        assert img.size == (180, 180)

    for tpl_rel in ("templates/base.html", "templates/403_csrf.html"):
        html = (PROJECT_ROOT / tpl_rel).read_text(encoding="utf-8")
        assert "{% static 'images/favicon-64.png' %}" in html
        assert "{% static 'images/favicon.ico' %}" in html
        assert "{% static 'images/apple-touch-icon.png' %}" in html

    caddyfile = (PROJECT_ROOT / "docker" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "@favicon path /favicon.ico" in caddyfile
    assert "rewrite * /images/favicon.ico" in caddyfile
    assert r"not path_regexp (?i)(^|/)(apple-touch-icon|favicon)[^/]*\.png$" in caddyfile

    from scripts.prepare_webp_images import should_skip_webp_source

    assert should_skip_webp_source(apple) is True
    assert should_skip_webp_source(fav64) is True
    assert should_skip_webp_source(static_images / "favicon.png") is True
    assert should_skip_webp_source(static_images / "banner.png") is False

    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert resp["Content-Type"] == "image/x-icon"
    assert resp.content == fav_ico.read_bytes()
    assert resp["ETag"]
    not_modified = client.get("/favicon.ico", HTTP_IF_NONE_MATCH=resp["ETag"])
    assert not_modified.status_code == 304
