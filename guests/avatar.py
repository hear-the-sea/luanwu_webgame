"""门客头像解析及按文武/性别选择头像资源。"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import cast

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.paginator import Paginator

from core.utils.image_utils import (
    build_deterministic_webp_asset_name,
    compress_and_resize_image,
    is_deterministic_webp_asset_fresh,
    resolve_image_source_path,
    save_deterministic_webp_asset,
)

from .constants import GUEST_DISGUISE_AVATAR_PREFIXES, SUPER_GUEST_DISGUISE_AVATAR_KEY, SUPER_GUEST_DISGUISE_AVATAR_PATH

logger = logging.getLogger(__name__)

GUEST_AVATAR_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
GUEST_AVATAR_STORAGE_PREFIX = "guests/"
BASE_GUEST_AVATAR_DIRECTORY = Path("black")
CUSTOM_GUEST_AVATAR_DIRECTORY = Path("monkey") / "其他随机角色"
CUSTOM_GUEST_PIG_AVATAR_DIRECTORY = Path("pig")
CUSTOM_GUEST_AVATAR_PAGE_SIZE = 16
CUSTOM_GUEST_AVATAR_GROUP_LABELS = {
    "original": "乱舞原版形象",
    "monkey": "拓展悠嘻猴形象",
    "pig": "拓展Mr.Pig形象",
}
BASE_TEMPLATE_GENDER_AVATARS: dict[tuple[str, str], tuple[str, ...]] = {
    ("base_black_military", "male"): ("black/52-01_河船艄公.png",),
    ("base_black_military", "female"): ("black/29-08_女辎重兵.png",),
    ("base_black_military_2", "male"): ("black/52-06_卖菱人.png",),
    ("base_black_military_2", "female"): ("black/52-04_分鱼女掌柜.png",),
    ("base_black_military_3", "male"): (
        "black/53-04_竹桥巡手.png",
        "black/29-04_瞭望哨兵.png",
    ),
    ("base_black_military_3", "female"): ("black/53-01_女采药人.png",),
    ("base_black_military_4", "male"): ("black/49-06_奉茶小侍.png",),
    ("base_black_military_4", "female"): ("black/53-06_谷口女信使.png",),
    ("base_black_military_5", "male"): (
        "black/24-07_王佐.png",
        "buyi.png",
    ),
    ("base_black_military_5", "female"): ("black/52-07_等船女旅人.png",),
    ("base_gray_civil", "male"): (
        "black/28-09_无名流浪诗人.png",
        "black/69-03_海瑞.png",
    ),
    ("base_gray_civil", "female"): ("black/29-07_女驿骑.png",),
    ("base_gray_military", "male"): (
        "black/25-02_山雨剑客.png",
        "black/26-07_独行刀客.png",
        "black/29-01_前锋.png",
    ),
    ("base_gray_military", "female"): ("black/30-03_岚岭女刀客.png",),
}
INSTANCE_AVATAR_TEMPLATE_KEYS = frozenset(template_key for template_key, _gender in BASE_TEMPLATE_GENDER_AVATARS)
GUEST_DISGUISE_AVATAR_LABELS = {
    "monkey": "猴",
    "pig": "猪",
    "duck": "鸭",
}
GUEST_DISGUISE_AVATAR_PART_LABELS = {
    "wen": "文",
    "wu": "武",
    "male": "男",
    "female": "女",
    "special": "特别",
    "mission": "任务",
    "mistry": "神秘",
}
_CUSTOM_AVATAR_SERIES_PREFIXES = {
    CUSTOM_GUEST_AVATAR_DIRECTORY: "悠嘻猴",
    CUSTOM_GUEST_PIG_AVATAR_DIRECTORY: "萌猪",
}
_CHINESE_SEGMENT_RE = re.compile(r"[\u4e00-\u9fff]+")


def uses_instance_avatar_generation(template_key: str | None) -> bool:
    """判断门客模板是否应在生成门客实例时按性别选择头像。"""
    return template_key in INSTANCE_AVATAR_TEMPLATE_KEYS


def extract_guest_avatar_tags(filename: str) -> tuple[str | None, str | None]:
    """从头像文件名提取文/武和男/女标签。"""
    normalized = filename.lower().replace("-", "_")
    archetype = None
    if "_wen_" in normalized or "_wen." in normalized:
        archetype = "civil"
    elif "_wu_" in normalized or "_wu." in normalized:
        archetype = "military"

    gender = None
    if "_female" in normalized:
        gender = "female"
    elif "_male" in normalized:
        gender = "male"
    return archetype, gender


def build_guest_avatar_catalog(image_source_dir: Path) -> dict[tuple[str, str], list[str]]:
    """构建按文武和性别分组的头像源文件目录。"""
    catalog: dict[tuple[str, str], list[str]] = {
        ("civil", "male"): [],
        ("civil", "female"): [],
        ("military", "male"): [],
        ("military", "female"): [],
    }
    if not image_source_dir.exists():
        return catalog

    for path in image_source_dir.iterdir():
        if not path.is_file() or path.suffix.lower() not in GUEST_AVATAR_EXTENSIONS:
            continue
        archetype, gender = extract_guest_avatar_tags(path.name)
        if archetype and gender:
            catalog[(archetype, gender)].append(path.name)

    for filenames in catalog.values():
        filenames.sort()
    return catalog


@lru_cache(maxsize=1)
def get_guest_avatar_catalog() -> dict[tuple[str, str], list[str]]:
    """读取默认头像目录；进程内缓存，避免每次召唤扫描文件系统。"""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    return build_guest_avatar_catalog(source_dir)


def get_template_gender_avatar_filenames(
    template_key: str | None,
    gender: str | None,
    *,
    image_source_dir: Path | None = None,
) -> tuple[str, ...]:
    """返回指定基础模板与性别在本地素材目录中可用的专属头像列表。"""
    if not template_key or gender not in {"male", "female"}:
        return ()
    configured = BASE_TEMPLATE_GENDER_AVATARS.get((template_key, gender), ())
    if not configured:
        return ()
    source_dir = image_source_dir or (Path(settings.BASE_DIR) / "data" / "images" / "guests")
    return tuple(filename for filename in configured if resolve_image_source_path(source_dir, filename) is not None)


def pick_guest_avatar_filename(
    avatar_catalog: dict[tuple[str, str], list[str]],
    archetype: str | None,
    gender: str | None,
    *,
    template_key: str | None = None,
    image_source_dir: Path | None = None,
    seed_key: str | None = None,
    rng: random.Random | None = None,
    fallback_to_any: bool = True,
) -> str | None:
    """从头像目录选择头像；优先命中模板专属性别池，召唤流程可关闭跨类别兜底以保证标签匹配。"""
    candidates: Sequence[str] = ()
    if template_key and gender in {"male", "female"}:
        candidates = get_template_gender_avatar_filenames(
            template_key,
            gender,
            image_source_dir=image_source_dir,
        )

    if not candidates and archetype in {"civil", "military"} and gender in {"male", "female"}:
        candidates = avatar_catalog.get((archetype, gender), [])

    if not candidates and fallback_to_any:
        any_candidates: list[str] = []
        if archetype in {"civil", "military"}:
            any_candidates.extend(avatar_catalog.get((archetype, "male"), []))
            any_candidates.extend(avatar_catalog.get((archetype, "female"), []))
        if not any_candidates:
            for filenames in avatar_catalog.values():
                any_candidates.extend(filenames)
        candidates = any_candidates

    if not candidates:
        return None
    chooser = rng or random.Random(seed_key or "")
    return chooser.choice(list(candidates))


def get_guest_avatar_asset_name(source_filename: str) -> str:
    """保持嵌套素材名称独立，并使用现有头像解析支持的单层存储路径。"""
    return build_deterministic_webp_asset_name(GUEST_AVATAR_STORAGE_PREFIX, source_filename)


def ensure_guest_avatar_asset(source_filename: str) -> str:
    """将头像源图压缩到媒体目录并返回受控的存储路径。"""
    source_dir = Path(settings.BASE_DIR) / "data" / "images" / "guests"
    relative_path = Path(source_filename)
    if relative_path.parent not in {
        Path("."),
        BASE_GUEST_AVATAR_DIRECTORY,
        CUSTOM_GUEST_AVATAR_DIRECTORY,
        CUSTOM_GUEST_PIG_AVATAR_DIRECTORY,
    }:
        return ""
    source_path = resolve_image_source_path(source_dir, source_filename)
    if source_path is None:
        return ""

    target_name = get_guest_avatar_asset_name(source_filename)
    try:
        if is_deterministic_webp_asset_fresh(default_storage, target_name, source_path):
            _mark_avatar_asset_exists(target_name)
            return target_name
        compressed_file, _new_filename = compress_and_resize_image(
            source_path,
            max_size=(400, 400),
            quality=85,
            convert_to_webp=True,
        )
        saved_name = save_deterministic_webp_asset(default_storage, target_name, compressed_file, overwrite=True)
        _mark_avatar_asset_exists(saved_name)
        return saved_name
    except OSError as exc:
        logger.warning("Failed to prepare guest avatar %s: %s", source_filename, exc)
        return ""


_AVATAR_ASSET_EXISTS_CACHE_MAX = 2048
_AVATAR_ASSET_EXISTS_CACHE: set[tuple[str, str]] = set()


def _get_default_storage_cache_location() -> str | None:
    """仅对未被单测 monkeypatch 且带固定本地目录的存储返回缓存目录键。"""
    location = getattr(default_storage, "location", None)
    if not location:
        return None
    # default_storage 是 Django LazyObject，解包 _wrapped 后再比对未打补丁的底层 exists 方法。
    wrapped = getattr(default_storage, "_wrapped", default_storage)
    exists_attr = getattr(default_storage, "exists", None)
    exists_func = getattr(exists_attr, "__func__", None)
    if exists_func is None or exists_func is not getattr(type(wrapped), "exists", None):
        return None
    return str(location)


def _mark_avatar_asset_exists(asset_path: str) -> None:
    cache_location = _get_default_storage_cache_location()
    if not asset_path or cache_location is None:
        return
    if len(_AVATAR_ASSET_EXISTS_CACHE) >= _AVATAR_ASSET_EXISTS_CACHE_MAX:
        _AVATAR_ASSET_EXISTS_CACHE.clear()
    _AVATAR_ASSET_EXISTS_CACHE.add((cache_location, asset_path))


@lru_cache(maxsize=8)
def _cached_disguise_avatar_filenames(base_dir: str) -> tuple[str, ...]:
    source_dir = Path(base_dir) / "data" / "images" / "guests"
    if not source_dir.exists():
        return ()

    filenames = []
    for path in source_dir.iterdir():
        if not path.is_file() or path.suffix.lower() not in GUEST_AVATAR_EXTENSIONS:
            continue
        normalized_name = path.name.lower()
        if any(normalized_name.startswith(prefix) for prefix in GUEST_DISGUISE_AVATAR_PREFIXES):
            filenames.append(path.name)
    prefix_rank = {prefix: index for index, prefix in enumerate(GUEST_DISGUISE_AVATAR_PREFIXES)}

    def sort_key(filename: str) -> tuple[int, str]:
        normalized_name = filename.lower()
        rank = next(
            (prefix_rank[prefix] for prefix in GUEST_DISGUISE_AVATAR_PREFIXES if normalized_name.startswith(prefix)),
            len(prefix_rank),
        )
        return rank, normalized_name

    return tuple(sorted(filenames, key=sort_key))


def get_guest_disguise_avatar_filenames() -> tuple[str, ...]:
    """返回门客易容卡可使用的受控头像文件。"""
    return _cached_disguise_avatar_filenames(str(settings.BASE_DIR))


def _extract_chinese_avatar_parts(raw_text: str) -> tuple[str, list[str]]:
    gender = ""
    descriptors: list[str] = []
    for raw_part in raw_text.replace("-", "_").split("_"):
        for segment in _CHINESE_SEGMENT_RE.findall(raw_part):
            if segment in {"文", "武"}:
                continue
            cleaned = segment[1:] if segment.startswith(("文", "武")) and segment[1:] in {"男", "女"} else segment
            if cleaned in {"男", "女"}:
                if not gender:
                    gender = cleaned
                continue
            descriptors.append(cleaned)
    return gender, descriptors


@lru_cache(maxsize=16)
def _cached_custom_avatar_labels(base_dir: str, directory_posix: str) -> dict[str, str]:
    directory = Path(directory_posix)
    series_label = _CUSTOM_AVATAR_SERIES_PREFIXES.get(directory, "门客")
    labels: dict[str, str] = {}
    bucket_counts: dict[str, int] = {}
    for filename in _cached_custom_guest_directory_filenames(base_dir, directory_posix):
        gender, descriptors = _extract_chinese_avatar_parts(Path(filename).stem)
        if descriptors:
            parts = [gender, *descriptors] if gender else descriptors
            base_label = f"{series_label}·{'·'.join(parts)}"
            count = bucket_counts.get(base_label, 0) + 1
            bucket_counts[base_label] = count
            labels[filename] = base_label if count == 1 else f"{base_label}{count:02d}"
            continue
        bucket = gender or "造型"
        count = bucket_counts.get(bucket, 0) + 1
        bucket_counts[bucket] = count
        labels[filename] = f"{series_label}·{bucket}{count:02d}"
    return labels


def _guest_disguise_avatar_label(filename: str) -> str:
    path = Path(filename)
    if path.parent in _CUSTOM_AVATAR_SERIES_PREFIXES:
        cached_label = _cached_custom_avatar_labels(str(settings.BASE_DIR), path.parent.as_posix()).get(path.as_posix())
        if cached_label:
            return cached_label
        series_label = _CUSTOM_AVATAR_SERIES_PREFIXES[path.parent]
        gender, descriptors = _extract_chinese_avatar_parts(path.stem)
        parts = [gender, *descriptors] if gender else descriptors
        detail = "·".join(parts)
        return f"{series_label}·{detail}" if detail else f"{series_label}·造型"

    stem = path.stem
    normalized_stem = stem.lower()
    prefix = next(
        (candidate for candidate in GUEST_DISGUISE_AVATAR_PREFIXES if normalized_stem.startswith(candidate)),
        "",
    )
    prefix_label = GUEST_DISGUISE_AVATAR_LABELS.get(prefix, "门客")
    suffix = stem[len(prefix) :].lstrip("_-") if prefix else stem
    label_parts: list[str] = []
    for part in suffix.replace("-", "_").split("_"):
        normalized_part = part.lower()
        # 文件名中的文/武仅用于区分资源，玩家选择形象时不需要看到这层技术标记。
        if not normalized_part or normalized_part in {"wen", "wu", "文", "武"}:
            continue
        translated_label = next(
            (
                f"{translated}{normalized_part[len(english):]}"
                for english, translated in GUEST_DISGUISE_AVATAR_PART_LABELS.items()
                if normalized_part.startswith(english)
                and (len(normalized_part) == len(english) or normalized_part[len(english) :].isdigit())
            ),
            "",
        )
        if translated_label:
            label_parts.append(translated_label)
            continue
        gender, descriptors = _extract_chinese_avatar_parts(part)
        if gender:
            label_parts.append(gender)
        label_parts.extend(descriptors)
    detail = "".join(label_parts)
    return f"{prefix_label}·{detail}" if detail else f"{prefix_label}形象"


def get_guest_disguise_avatar_options() -> list[dict[str, str]]:
    """准备门客易容卡弹窗展示的头像选项及名称。"""
    return _build_guest_avatar_options(get_guest_disguise_avatar_filenames())


@lru_cache(maxsize=16)
def _cached_custom_guest_directory_filenames(base_dir: str, directory_posix: str) -> tuple[str, ...]:
    directory = Path(directory_posix)
    source_dir = Path(base_dir) / "data" / "images" / "guests" / directory
    if not source_dir.is_dir():
        return ()
    return tuple(
        sorted(
            (directory / path.name).as_posix()
            for path in source_dir.iterdir()
            if path.is_file() and path.suffix.lower() in GUEST_AVATAR_EXTENSIONS
        )
    )


def _custom_guest_directory_filenames(directory: Path) -> tuple[str, ...]:
    return _cached_custom_guest_directory_filenames(str(settings.BASE_DIR), directory.as_posix())


def get_custom_guest_avatar_catalog() -> dict[str, tuple[str, ...]]:
    """仅列出各栏源文件，展开前不压缩图片或访问媒体存储。"""
    return {
        "original": get_guest_disguise_avatar_filenames(),
        "monkey": _custom_guest_directory_filenames(CUSTOM_GUEST_AVATAR_DIRECTORY),
        "pig": _custom_guest_directory_filenames(CUSTOM_GUEST_PIG_AVATAR_DIRECTORY),
    }


def get_custom_guest_avatar_filenames() -> tuple[str, ...]:
    """自定义门客可使用的全部受控素材。"""
    return tuple(filename for filenames in get_custom_guest_avatar_catalog().values() for filename in filenames)


def get_custom_guest_avatar_options(group_key: str | None = None) -> list[dict[str, str]]:
    """准备指定栏目的形象，未指定时保留完整列表调用方式。"""
    filenames = (
        get_custom_guest_avatar_catalog().get(group_key, ())
        if group_key is not None
        else get_custom_guest_avatar_filenames()
    )
    return _build_guest_avatar_options(filenames)


def get_custom_guest_avatar_page(group_key: str, page_number: str | None) -> dict:
    """先对素材分页，再处理当前页头像，避免翻页时加载整栏图片。"""
    filenames = get_custom_guest_avatar_catalog().get(group_key, ())
    page = Paginator(filenames, CUSTOM_GUEST_AVATAR_PAGE_SIZE).get_page(page_number)
    return {
        "avatars": _build_guest_avatar_options(cast(Sequence[str], page.object_list)),
        "page": page.number,
        "pages": page.paginator.num_pages,
        "total": page.paginator.count,
    }


def get_custom_guest_avatar_option(source_filename: str) -> dict[str, str] | None:
    """确认预览只处理玩家已选中的一张图片。"""
    if source_filename not in get_custom_guest_avatar_filenames():
        return None
    options = _build_guest_avatar_options((source_filename,))
    return options[0] if options else None


def _build_guest_avatar_options(filenames: Sequence[str]) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    for filename in filenames:
        asset_path = ensure_guest_avatar_asset(filename)
        if not asset_path:
            continue
        try:
            asset_url = str(default_storage.url(asset_path) or "")
        except (AttributeError, ValueError):
            asset_url = ""
        if not asset_url:
            continue
        options.append(
            {
                "key": filename,
                "label": _guest_disguise_avatar_label(filename),
                "url": asset_url,
            }
        )
    return options


def resolve_guest_disguise_avatar_asset(source_filename: object) -> str:
    """通过受控素材目录解析客户端选择的头像。"""
    if not isinstance(source_filename, str):
        return ""
    normalized_filename = source_filename.strip()
    if normalized_filename not in get_guest_disguise_avatar_filenames():
        return ""
    return ensure_guest_avatar_asset(normalized_filename)


def resolve_custom_guest_avatar_asset(source_filename: object) -> str:
    """仅接受自定义门客形象列表中的素材。"""
    if not isinstance(source_filename, str):
        return ""
    normalized_filename = source_filename.strip()
    if normalized_filename not in get_custom_guest_avatar_filenames():
        return ""
    return ensure_guest_avatar_asset(normalized_filename)


def prepare_guest_avatar_asset(
    *,
    archetype: str | None,
    gender: str | None,
    rng: random.Random,
    template_key: str | None = None,
) -> str:
    """按门客模板、文/武和性别选择并准备头像资源。"""
    source_filename = pick_guest_avatar_filename(
        get_guest_avatar_catalog(),
        archetype,
        gender,
        template_key=template_key,
        rng=rng,
        fallback_to_any=False,
    )
    if not source_filename:
        return ""
    return ensure_guest_avatar_asset(source_filename)


def _resolve_guest_avatar_asset_path(guest: object, field_name: str = "avatar_asset_key") -> str:
    raw_asset_path = getattr(guest, field_name, "")
    if not isinstance(raw_asset_path, str):
        return ""
    asset_path = raw_asset_path.strip()
    if not asset_path.startswith(GUEST_AVATAR_STORAGE_PREFIX):
        return ""
    if Path(asset_path).name != asset_path.removeprefix(GUEST_AVATAR_STORAGE_PREFIX):
        return ""
    cache_location = _get_default_storage_cache_location()
    cache_key = (cache_location, asset_path) if cache_location is not None else None
    if cache_key is not None and cache_key in _AVATAR_ASSET_EXISTS_CACHE:
        return asset_path
    try:
        if default_storage.exists(asset_path):
            if cache_key is not None:
                if len(_AVATAR_ASSET_EXISTS_CACHE) >= _AVATAR_ASSET_EXISTS_CACHE_MAX:
                    _AVATAR_ASSET_EXISTS_CACHE.clear()
                _AVATAR_ASSET_EXISTS_CACHE.add(cache_key)
            return asset_path
        return ""
    except (OSError, ValueError):
        return ""


def has_guest_avatar_override(guest: object) -> bool:
    """Return whether a guest has a supported runtime avatar override or selection."""
    override_key = getattr(guest, "avatar_override_key", "")
    if isinstance(override_key, str) and override_key.strip() == SUPER_GUEST_DISGUISE_AVATAR_KEY:
        return True
    return bool(_resolve_guest_avatar_asset_path(guest))


def resolve_guest_avatar_url(guest: object) -> str:
    """Resolve a guest's effective avatar URL without exposing arbitrary storage paths."""
    if getattr(guest, "use_original_avatar", False) is True:
        original_path = _resolve_guest_avatar_asset_path(guest, "original_avatar_asset_key")
        if original_path:
            try:
                return str(default_storage.url(original_path) or "")
            except (AttributeError, ValueError):
                pass
    else:
        override_key = getattr(guest, "avatar_override_key", "")
        if isinstance(override_key, str) and override_key.strip() == SUPER_GUEST_DISGUISE_AVATAR_KEY:
            return default_storage.url(SUPER_GUEST_DISGUISE_AVATAR_PATH)

        # 单次检查 avatar_asset_key 存在性，避免先调 has_guest_avatar_override 再重复触发磁盘 stat()
        asset_path = _resolve_guest_avatar_asset_path(guest)
        if asset_path:
            try:
                return str(default_storage.url(asset_path) or "")
            except (AttributeError, ValueError):
                return ""

    avatar = getattr(getattr(guest, "template", None), "avatar", None)
    if not avatar:
        return ""
    try:
        return str(avatar.url or "")
    except (AttributeError, ValueError):
        return ""
