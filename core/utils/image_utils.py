"""图片处理工具"""

import hashlib
import re
import time
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Protocol, Tuple, cast

from django.core.files.base import ContentFile
from PIL import Image, ImageSequence

DEFAULT_TRANSPARENT_BACKGROUND_COLOR = (248, 248, 232)
BITMAP_CONVERTIBLE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"})
_SOURCE_FALLBACK_EXTENSIONS = (".webp", ".png", ".jpg", ".jpeg")
_PREFERRED_WEBP_CACHE_LIMIT = 4096
_PREFERRED_WEBP_CACHE_TTL_SECONDS = 60.0
_PREFERRED_WEBP_STORAGE_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_DJANGO_RANDOM_SUFFIX_RE = re.compile(r"_[A-Za-z0-9]{7}(?=\.[^./]+$)")


def normalize_webp_stem(original_name: str) -> str:
    """剥离末尾 .webp 及双扩展名（如 foo.png.webp -> foo），避免生成重复后缀路径。"""
    candidate = Path(str(original_name or "")).name
    if not candidate:
        return "image"
    current = Path(candidate)
    while current.suffix.lower() in BITMAP_CONVERTIBLE_EXTENSIONS or current.suffix.lower() == ".webp":
        next_stem = current.stem
        if not next_stem:
            break
        current = Path(next_stem)
    return current.name or "image"


def build_deterministic_webp_asset_name(prefix: str, relative_source: str | Path) -> str:
    """将源图相对路径映射为单层、无子目录冲突的规范 WebP 存储路径。"""
    source_path = Path(str(relative_source or ""))
    stem_parts = [*source_path.parent.parts, normalize_webp_stem(source_path.name)]
    asset_stem = "__".join(part for part in stem_parts if part and part not in {".", "..", "/"})
    normalized_prefix = prefix if not prefix or prefix.endswith("/") else f"{prefix}/"
    return f"{normalized_prefix}{asset_stem or 'image'}.webp"


def is_deterministic_webp_asset_fresh(storage: Any, target_name: str, source_path: Path) -> bool:
    """仅当目标文件存在、非空且不早于源图修改时间时允许直接复用。"""
    if not storage.exists(target_name):
        return False
    try:
        if int(storage.size(target_name)) <= 0:
            return False
    except (OSError, ValueError, TypeError, NotImplementedError, AttributeError):
        return False
    try:
        target_mtime = storage.get_modified_time(target_name).timestamp()
        source_mtime = source_path.stat().st_mtime
        if source_mtime > target_mtime:
            return False
    except (OSError, NotImplementedError, AttributeError):
        pass
    return True


def save_deterministic_webp_asset(
    storage: Any,
    target_name: str,
    content: ContentFile,
    *,
    overwrite: bool = False,
) -> str:
    """以确定性路径写入媒体资产；支持源图更新/坏文件覆盖，并回收并发竞态产生的随机后缀副本。"""
    if storage.exists(target_name):
        target_empty = False
        try:
            target_empty = int(storage.size(target_name)) <= 0
        except (OSError, ValueError, TypeError, NotImplementedError, AttributeError):
            target_empty = True
        if not overwrite and not target_empty:
            return target_name
        try:
            storage.delete(target_name)
        except OSError:
            pass

    try:
        content.seek(0)
    except (AttributeError, OSError):
        pass

    saved_name = storage.save(target_name, content)
    if saved_name != target_name and storage.exists(target_name):
        try:
            storage.delete(saved_name)
        except OSError:
            pass
        return target_name
    return saved_name


class SeekableBinaryFile(Protocol):
    def read(self, size: int = -1) -> bytes: ...

    def seek(self, offset: int, whence: int = 0) -> int: ...

    def tell(self) -> int: ...


def flatten_transparent_image(image: Image.Image) -> Image.Image:
    """将透明区域合成到与现有门客素材接近的浅暖黄色底色。"""
    rgba_image = image.convert("RGBA")
    background = Image.new("RGBA", rgba_image.size, (*DEFAULT_TRANSPARENT_BACKGROUND_COLOR, 255))
    return Image.alpha_composite(background, rgba_image).convert("RGB")


def prepare_webp_frame(image: Image.Image) -> Image.Image:
    """转换为 WebP 支持的 RGB/RGBA 模式，并保留源图透明通道。"""
    has_transparency = "A" in image.getbands() or "transparency" in image.info
    return image.convert("RGBA" if has_transparency else "RGB")


def convert_image_content_to_webp(
    image_file: SeekableBinaryFile,
    original_name: str,
    max_size: Tuple[int, int] | None = None,
    quality: int = 85,
) -> Tuple[ContentFile, str]:
    """把上传图片统一转为 WebP，并保留透明通道及动画帧。"""
    try:
        image_file.seek(0)
    except (AttributeError, OSError):
        pass
    output_name = f"{normalize_webp_stem(original_name)}.webp"
    with Image.open(cast(BinaryIO, image_file)) as image:
        frame_count = getattr(image, "n_frames", 1)
        exceeds_max_size = max_size is not None and (image.width > max_size[0] or image.height > max_size[1])

        # 已经是符合尺寸限制的单帧 WebP（含透明通道）时直接复用编码数据，避免无谓的二次有损压缩。
        if image.format == "WEBP" and frame_count == 1 and not exceeds_max_size:
            image_file.seek(0)
            source_bytes = image_file.read()
            return ContentFile(source_bytes), output_name

        loop = image.info.get("loop", 0)
        frames = []
        durations = []
        for frame in ImageSequence.Iterator(image):
            prepared = prepare_webp_frame(frame)
            if max_size is not None:
                if prepared.mode == "RGBA":
                    prepared = prepared.convert("RGBa")
                prepared.thumbnail(max_size, Image.Resampling.LANCZOS)
                if prepared.mode == "RGBa":
                    prepared = prepared.convert("RGBA")
            frames.append(prepared)
            durations.append(frame.info.get("duration", image.info.get("duration", 100)))

        buffer = BytesIO()
        options: dict[str, Any] = {"format": "WEBP", "quality": quality, "method": 6}
        if len(frames) > 1:
            options.update(save_all=True, append_images=frames[1:], duration=durations, loop=loop)
        frames[0].save(buffer, **options)
    return ContentFile(buffer.getvalue()), output_name


def get_file_hash(file_path: Path) -> str:
    """
    计算文件的 MD5 哈希值

    Args:
        file_path: 文件路径

    Returns:
        MD5 哈希值（16进制字符串）
    """
    hash_md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def compress_and_resize_image(
    image_path: Path,
    max_size: Tuple[int, int] = (400, 400),
    quality: int = 85,
    convert_to_webp: bool = True,
) -> Tuple[ContentFile, str]:
    """
    压缩并调整图片大小

    Args:
        image_path: 原始图片路径
        max_size: 最大尺寸 (width, height)
        quality: 压缩质量 (1-100)
        convert_to_webp: 是否转换为 WebP 格式

    Returns:
        (压缩后的文件对象, 文件名)
    """
    if convert_to_webp:
        with image_path.open("rb") as image_file:
            return convert_image_content_to_webp(
                image_file,
                image_path.name,
                max_size=max_size,
                quality=quality,
            )

    with Image.open(image_path) as image:
        image_format = image.format or "JPEG"
        prepared = flatten_transparent_image(image)
        prepared.thumbnail(max_size, Image.Resampling.LANCZOS)
        buffer = BytesIO()
        prepared.save(buffer, format=image_format, quality=quality, optimize=True)
    return ContentFile(buffer.getvalue()), image_path.name


def get_image_info(image_path: Path) -> dict:
    """
    获取图片信息

    Args:
        image_path: 图片路径

    Returns:
        包含图片信息的字典
    """
    with Image.open(image_path) as img:
        return {
            "width": img.width,
            "height": img.height,
            "format": img.format,
            "mode": img.mode,
            "size_bytes": image_path.stat().st_size,
        }


def resolve_image_source_path(source_root: Path, configured_name: str) -> Path | None:
    """解析 YAML/配置中的图片路径：优先命中原文件，找不到时自动在 WebP 与常见位图格式间回退。"""
    cleaned = str(configured_name or "").strip()
    if not cleaned:
        return None
    try:
        resolved_root = source_root.resolve()
    except OSError:
        return None

    direct = source_root / cleaned
    candidates: list[Path] = [direct]
    suffix = direct.suffix.lower()
    if suffix in BITMAP_CONVERTIBLE_EXTENSIONS:
        candidates.append(direct.with_suffix(".webp"))
        candidates.append(direct.with_name(direct.name + ".webp"))
    elif suffix == ".webp":
        for ext in _SOURCE_FALLBACK_EXTENSIONS:
            if ext != ".webp":
                candidates.append(direct.with_suffix(ext))

    for candidate in candidates:
        try:
            resolved_candidate = candidate.resolve()
        except OSError:
            continue
        if not resolved_candidate.is_relative_to(resolved_root):
            continue
        if candidate.is_file():
            return candidate
    return None


def clear_preferred_webp_cache() -> None:
    """清空运行期 WebP 优先解析缓存（主要用于测试或批量迁移后刷新）。"""
    _PREFERRED_WEBP_STORAGE_CACHE.clear()


def resolve_preferred_webp_storage_name(storage: Any, name: str) -> str:
    """读取媒体路径时，自动优先返回已存在的同源缩略 WebP；若历史随机后缀文件缺失，则回退到去后缀的规范 WebP。"""
    if not name:
        return name
    posix_name = name.replace("\\", "/")
    suffix = PurePosixPath(posix_name).suffix.lower()
    stripped_name = _DJANGO_RANDOM_SUFFIX_RE.sub("", posix_name)
    has_random_suffix = stripped_name != posix_name

    if suffix == ".webp" and not has_random_suffix:
        return name
    if suffix != ".webp" and suffix not in BITMAP_CONVERTIBLE_EXTENSIONS:
        return name

    storage_key = str(getattr(storage, "location", id(storage)))
    cache_key = (storage_key, posix_name)
    now = time.monotonic()
    cached = _PREFERRED_WEBP_STORAGE_CACHE.get(cache_key)
    if cached is not None and cached[1] > now:
        return cached[0]

    resolved = name
    if suffix == ".webp":
        # 仅当原始随机后缀 WebP 在存储中缺失时，才回退到规范去后缀 WebP。
        try:
            exists_original = storage.exists(posix_name)
        except (OSError, ValueError):
            exists_original = True
        if not exists_original:
            try:
                if storage.exists(stripped_name):
                    resolved = stripped_name
            except (OSError, ValueError):
                pass
    else:
        sibling_webp = str(PurePosixPath(posix_name).with_suffix(".webp"))
        companion_webp = f"{posix_name}.webp"
        candidates = [sibling_webp, companion_webp]
        if has_random_suffix:
            stripped_webp = str(PurePosixPath(stripped_name).with_suffix(".webp"))
            if stripped_webp not in candidates:
                candidates.append(stripped_webp)
        for candidate in candidates:
            try:
                if storage.exists(candidate):
                    resolved = candidate
                    break
            except (OSError, ValueError):
                continue

    if len(_PREFERRED_WEBP_STORAGE_CACHE) >= _PREFERRED_WEBP_CACHE_LIMIT:
        _PREFERRED_WEBP_STORAGE_CACHE.clear()
    _PREFERRED_WEBP_STORAGE_CACHE[cache_key] = (resolved, now + _PREFERRED_WEBP_CACHE_TTL_SECONDS)
    return resolved
