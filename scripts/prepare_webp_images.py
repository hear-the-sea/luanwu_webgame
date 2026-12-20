"""生成供 Caddy 优先读取的 WebP 副本，保留原文件及所有已有 URL。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from PIL import Image, ImageSequence

from core.utils.image_utils import prepare_webp_frame

SOURCE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"})
EXCLUDED_WEBP_FILENAMES = frozenset({"apple-touch-icon.png", "favicon-64.png", "favicon.png"})
EXCLUDED_WEBP_PREFIXES = ("apple-touch-icon", "favicon-", "favicon.")


def should_skip_webp_source(source: Path) -> bool:
    """跳过浏览器/PWA 图标 PNG，避免以 image/webp + nosniff 投递导致 iOS/标签页图标失效。"""
    name = source.name.lower()
    return name in EXCLUDED_WEBP_FILENAMES or name.startswith(EXCLUDED_WEBP_PREFIXES)


def resolve_auto_max_size(root: Path, source: Path) -> tuple[int, int] | None:
    """按目录约定返回副本像素上限。"""
    try:
        relative = PurePosixPath(source.relative_to(root).as_posix())
    except ValueError:
        return None

    parts = relative.parts
    if not parts:
        return None

    root_name = root.name.lower()
    if root_name == "media":
        top = parts[0].lower()
        if top == "items":
            return (200, 200)
        if top == "guests":
            return (400, 400)
        if top == "troops":
            return (300, 300)
        return None

    top = parts[0].lower()
    if top == "items":
        return (200, 200)
    if len(parts) >= 2 and top == "images":
        sub = parts[1].lower()
        filename = parts[-1].lower()
        if sub == "buildings":
            return (960, 960)
        if sub == "works":
            return (440, 440)
        if sub == "guild_technology":
            if filename.startswith("route_"):
                return (128, 128)
            if filename.startswith("shixuetieqi"):
                return (256, 256)
    return None


def _resize_frame(frame: Image.Image, max_size: tuple[int, int]) -> Image.Image:
    if frame.width <= max_size[0] and frame.height <= max_size[1]:
        return frame
    resized = frame.copy()
    if resized.mode == "RGBA":
        resized = resized.convert("RGBa")
    resized.thumbnail(max_size, Image.Resampling.LANCZOS)
    if resized.mode == "RGBa":
        resized = resized.convert("RGBA")
    return resized


def prepare_image(
    source: Path,
    *,
    apply: bool = False,
    quality: int = 85,
    max_size: tuple[int, int] | None = None,
) -> dict:
    destination = source.with_name(source.name + ".webp")
    result: dict = {"path": str(source), "source_bytes": source.stat().st_size}
    size_tag = f"-max{max_size[0]}x{max_size[1]}" if max_size is not None else ""
    fingerprint = f"webgame-webp-v3-q{quality}-alpha{size_tag}:" + hashlib.sha256(source.read_bytes()).hexdigest()
    if destination.exists():
        with Image.open(destination) as previous:
            if previous.format == "WEBP" and previous.getexif().get(270) == fingerprint:
                if apply and not destination.is_symlink() and stat.S_IMODE(destination.stat().st_mode) != 0o644:
                    os.chmod(destination, 0o644)
                result.update(status="current", webp_bytes=destination.stat().st_size)
                return result
    if not apply:
        return {**result, "status": "planned"}

    with tempfile.NamedTemporaryFile(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
        delete=False,
    ) as temp_file:
        temporary = Path(temp_file.name)
    try:
        with Image.open(source) as image:
            frames = []
            for frame in ImageSequence.Iterator(image):
                prepared = prepare_webp_frame(frame)
                if max_size is not None:
                    prepared = _resize_frame(prepared, max_size)
                frames.append(prepared)
            expected_size = frames[0].size
            metadata = Image.Exif()
            metadata[270] = fingerprint
            options: dict[str, Any] = {"format": "WEBP", "quality": quality, "method": 6, "exif": metadata}
            if len(frames) > 1:
                options.update(
                    save_all=True,
                    append_images=frames[1:],
                    duration=[frame.info.get("duration", 100) for frame in ImageSequence.Iterator(image)],
                    loop=image.info.get("loop", 0),
                )
            frames[0].save(temporary, **options)
            with Image.open(temporary) as check:
                assert check.format == "WEBP" and check.size == expected_size
                assert getattr(check, "n_frames", 1) == len(frames)
                check.load()
        os.chmod(temporary, 0o644)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {**result, "status": "converted", "webp_bytes": destination.stat().st_size}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Write WebP files; otherwise only report the plan.")
    parser.add_argument(
        "--auto-resize",
        action="store_true",
        help="Apply directory-based max display dimensions when generating WebP companions.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Include per-file details in JSON output instead of summary counts only.",
    )
    args = parser.parse_args()
    os.nice(10)
    rows: list[dict] = []
    counts = {"converted": 0, "current": 0, "planned": 0}
    total_source_bytes = 0
    total_webp_bytes = 0
    for root in args.root:
        if not root.is_dir():
            parser.error(f"Image root does not exist: {root}")
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            filenames.sort()
            current_dir = Path(dirpath)
            for filename in filenames:
                source = current_dir / filename
                if (
                    not source.is_symlink()
                    and source.suffix.lower() in SOURCE_EXTENSIONS
                    and not should_skip_webp_source(source)
                ):
                    max_size = resolve_auto_max_size(root, source) if args.auto_resize else None
                    row = prepare_image(source, apply=args.apply, max_size=max_size)
                    status = str(row.get("status") or "")
                    if status in counts:
                        counts[status] += 1
                    total_source_bytes += int(row.get("source_bytes") or 0)
                    total_webp_bytes += int(row.get("webp_bytes") or 0)
                    if args.verbose:
                        rows.append(row)
    payload: dict[str, Any] = {
        "summary": {
            **counts,
            "total": sum(counts.values()),
            "source_bytes": total_source_bytes,
            "webp_bytes": total_webp_bytes,
        }
    }
    if args.verbose:
        payload["images"] = rows
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
