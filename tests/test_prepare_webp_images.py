"""WebP 副本保留尺寸、动画、透明通道及原图。"""

import stat

from PIL import Image

from core.utils.image_utils import DEFAULT_TRANSPARENT_BACKGROUND_COLOR, flatten_transparent_image
from scripts.prepare_webp_images import prepare_image


def test_dry_run_does_not_write_files(tmp_path):
    source = tmp_path / "asset.png"
    Image.new("RGBA", (12, 10), (20, 30, 40, 0)).save(source)
    assert prepare_image(source)["status"] == "planned"
    assert not source.with_name("asset.png.webp").exists()


def test_conversion_preserves_alpha_dimensions_and_source_and_is_repeatable(tmp_path):
    source = tmp_path / "asset.png"
    image = Image.new("RGBA", (12, 10), (20, 30, 40, 0))
    image.putpixel((0, 0), (200, 100, 50, 128))
    assert flatten_transparent_image(image).getpixel((1, 1)) == DEFAULT_TRANSPARENT_BACKGROUND_COLOR
    image.save(source)
    original = source.read_bytes()
    assert prepare_image(source, apply=True)["status"] == "converted"
    target = source.with_name("asset.png.webp")
    with Image.open(target) as result:
        assert result.format == "WEBP"
        assert result.size == (12, 10)
        assert result.mode == "RGBA"
        assert result.getpixel((1, 1))[3] == 0
        assert abs(result.getpixel((0, 0))[3] - 128) <= 1
    modified = target.stat().st_mtime_ns
    assert prepare_image(source, apply=True)["status"] == "current"
    assert target.stat().st_mtime_ns == modified
    assert source.read_bytes() == original


def test_source_changes_regenerate_companion(tmp_path):
    source = tmp_path / "asset.jpg"
    Image.new("RGB", (12, 10), "red").save(source)
    prepare_image(source, apply=True)
    Image.new("RGB", (24, 20), "blue").save(source)
    assert prepare_image(source, apply=True)["status"] == "converted"
    with Image.open(source.with_name("asset.jpg.webp")) as result:
        assert result.size == (24, 20)


def test_animated_png_preserves_frames(tmp_path):
    source = tmp_path / "animation.png"
    Image.new("RGBA", (12, 10), "red").save(
        source, save_all=True, append_images=[Image.new("RGBA", (12, 10), "blue")], duration=[100, 200], loop=0
    )
    prepare_image(source, apply=True)
    with Image.open(source.with_name("animation.png.webp")) as result:
        assert result.n_frames == 2
        assert result.info["loop"] == 0


def test_conversion_uses_readable_mode_and_leaves_no_temp_files(tmp_path):
    source = tmp_path / "asset.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(source)
    assert prepare_image(source, apply=True)["status"] == "converted"
    target = source.with_name("asset.png.webp")
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert list(tmp_path.glob("*.tmp")) == []


def test_conversion_cleans_up_unique_temp_file_on_failure(tmp_path, monkeypatch):
    source = tmp_path / "asset.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(source)
    import scripts.prepare_webp_images as module

    def _boom(_frame):
        raise RuntimeError("forced failure")

    monkeypatch.setattr(module, "prepare_webp_frame", _boom)
    try:
        prepare_image(source, apply=True)
    except RuntimeError as exc:
        assert str(exc) == "forced failure"
    else:
        raise AssertionError("expected RuntimeError")
    assert not source.with_name("asset.png.webp").exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_current_companion_normalizes_restrictive_mode_only_when_applying(tmp_path):
    source = tmp_path / "asset.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(source)
    assert prepare_image(source, apply=True)["status"] == "converted"
    target = source.with_name("asset.png.webp")
    target.chmod(0o600)

    assert prepare_image(source, apply=False)["status"] == "current"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    assert prepare_image(source, apply=True)["status"] == "current"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_current_companion_symlink_is_not_chmodded(tmp_path):
    source = tmp_path / "asset.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(source)
    assert prepare_image(source, apply=True)["status"] == "converted"
    target = source.with_name("asset.png.webp")
    real_target = tmp_path / "real.webp"
    target.rename(real_target)
    real_target.chmod(0o600)
    target.symlink_to(real_target)

    assert prepare_image(source, apply=True)["status"] == "current"
    assert stat.S_IMODE(real_target.stat().st_mode) == 0o600
