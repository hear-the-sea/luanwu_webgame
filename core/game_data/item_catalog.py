"""物品模板分目录配置统一加载器（单一真源）。

支持两种形态：
1. 索引 + 分域目录（默认）：``data/item_templates.yaml`` 作为索引与字段说明，
   自动聚合 ``data/items/*.yaml`` 中的全部物品条目；
2. 单文件回退：测试或命令行传入自定义单文件 ``--file /tmp/xxx.yaml`` 时，
   直接读取该文件中的 ``items`` 列表，保持 100% 向后兼容。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data

logger = logging.getLogger(__name__)

DEFAULT_ITEM_TEMPLATES_PATH = Path(__file__).resolve().parents[2] / "data" / "item_templates.yaml"
DEFAULT_ITEMS_SUBDIR = "items"


def resolve_item_fragment_paths(
    index_path: Path,
    root: dict[str, Any],
    *,
    items_dir: Path | None = None,
) -> list[Path]:
    """返回需要合并的物品分域 YAML 文件路径列表（先按 sources 声明顺序，再按文件名补齐目录新增项）。"""
    fragments_dir = items_dir if items_dir is not None else index_path.parent / DEFAULT_ITEMS_SUBDIR
    raw_sources = root.get("sources")
    inline_items = root.get("items")
    has_declared_sources = isinstance(raw_sources, list) and len(raw_sources) > 0
    # 若调用方显式指定了 items_dir，或主索引声明了 sources，或主索引未内联 items，则加载分域文件
    if items_dir is None and not has_declared_sources and isinstance(inline_items, list) and len(inline_items) > 0:
        return []

    ordered: list[Path] = []
    seen: set[Path] = set()
    if isinstance(raw_sources, list):
        for entry in raw_sources:
            if not isinstance(entry, str) or not entry.strip():
                continue
            candidate = (index_path.parent / entry.strip()).resolve()
            if candidate not in seen:
                seen.add(candidate)
                ordered.append(candidate)

    if fragments_dir.is_dir():
        for yaml_file in sorted(fragments_dir.glob("*.yaml")):
            resolved = yaml_file.resolve()
            if resolved not in seen:
                seen.add(resolved)
                ordered.append(resolved)

    return ordered


def load_item_templates_payload(
    path: str | Path | None = None,
    *,
    items_dir: str | Path | None = None,
    logger_override: logging.Logger | None = None,
    context: str = "item templates",
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """加载完整物品模板配置，返回 ``{"items": [...]}``。"""
    active_logger = logger_override or logger
    index_path = Path(path) if path is not None else DEFAULT_ITEM_TEMPLATES_PATH
    explicit_dir = Path(items_dir) if items_dir is not None else None

    raw = load_yaml_data(
        index_path,
        logger=active_logger,
        context=context,
        default={},
        raise_on_error=raise_on_error,
    )
    root = ensure_mapping(raw, logger=active_logger, context=f"{context} root")
    merged_items: list[Any] = list(ensure_list(root.get("items"), logger=active_logger, context=f"{context}.items"))

    fragment_paths = resolve_item_fragment_paths(index_path, root, items_dir=explicit_dir)
    for fragment_path in fragment_paths:
        fragment_raw = load_yaml_data(
            fragment_path,
            logger=active_logger,
            context=f"{context} ({fragment_path.name})",
            default={},
            raise_on_error=raise_on_error,
        )
        fragment_root = ensure_mapping(
            fragment_raw,
            logger=active_logger,
            context=f"{context} ({fragment_path.name}) root",
        )
        merged_items.extend(
            ensure_list(
                fragment_root.get("items"),
                logger=active_logger,
                context=f"{context} ({fragment_path.name}).items",
            )
        )

    payload: dict[str, Any] = {k: v for k, v in root.items() if k != "items"}
    payload["items"] = merged_items
    return payload


def load_item_templates_list(
    path: str | Path | None = None,
    *,
    items_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """返回全部物品模板字典列表。"""
    payload = load_item_templates_payload(path=path, items_dir=items_dir)
    return [entry for entry in payload.get("items") or [] if isinstance(entry, dict)]


def load_item_templates_by_key(
    path: str | Path | None = None,
    *,
    items_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """返回按 ``key`` 索引的物品模板映射。"""
    return {
        str(entry["key"]): entry
        for entry in load_item_templates_list(path=path, items_dir=items_dir)
        if entry.get("key")
    }
