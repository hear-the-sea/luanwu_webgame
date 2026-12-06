"""Backward-compatible re-export shim; pure helpers live in gameplay.selectors.production_helpers."""

from __future__ import annotations

from gameplay.selectors.production_helpers import (
    annotate_blueprint_synthesis_options,
    build_categories_with_all,
    get_filtered_equipment_options,
    normalize_forge_category,
    resolve_decompose_category,
    sort_equipment_options,
)

__all__ = [
    "annotate_blueprint_synthesis_options",
    "build_categories_with_all",
    "get_filtered_equipment_options",
    "normalize_forge_category",
    "resolve_decompose_category",
    "sort_equipment_options",
]
