from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Dict, Optional

from django.conf import settings

from core.utils import safe_int as _safe_int_core
from core.utils.yaml_loader import ensure_mapping, load_yaml_data


def _coerce_int(value: Any, default: int = 0) -> int:
    """Safe integer coercion, returning int (never None)."""
    result = _safe_int_core(value, default=default)
    return default if result is None else result


logger = logging.getLogger(__name__)
TECHNOLOGY_TEMPLATES_PATH = settings.BASE_DIR / "data" / "technology_templates.yaml"
TROOP_DISPLAY_CLASSES = ("gong", "quan", "qiang", "jian", "dao", "scout")


@lru_cache(maxsize=1)
def _troop_display_ranks() -> dict[str, tuple[int, int]]:
    """护院仅展示排序；沿用科技配置中的兵种等级，不影响战斗顺序。"""
    classes = load_technology_templates().get("troop_classes", {})
    ranks = {
        str(key): (class_index, tier)
        for class_index, class_key in enumerate(TROOP_DISPLAY_CLASSES)
        for tier, key in enumerate(classes.get(class_key, {}).get("troops", []))
    }
    data = load_yaml_data(
        settings.BASE_DIR / "data" / "troop_templates.yaml", logger=logger, context="troop display ranks", default={}
    )
    for troop in data.get("troops", []):
        if troop.get("key") in ranks:
            ranks[str(troop.get("name", ""))] = ranks[troop["key"]]
    return ranks


def troop_display_sort_key(key: str, name: str = "") -> tuple[int, int, str]:
    ranks = _troop_display_ranks()
    rank = ranks.get(key, ranks.get(name, (len(TROOP_DISPLAY_CLASSES), 0)))
    return (*rank, key or name)


def _coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@lru_cache(maxsize=1)
def load_technology_templates() -> Dict[str, Any]:
    """
    Load technology templates from YAML.

    Kept in core to allow multiple apps (battle/gameplay/...) to share the same
    read-only calculations without creating cross-app import cycles.
    """
    raw = load_yaml_data(
        TECHNOLOGY_TEMPLATES_PATH,
        logger=logger,
        context="technology templates",
        default={},
    )
    return ensure_mapping(raw, logger=logger, context="technology templates root")


@lru_cache(maxsize=1)
def _build_troop_to_class_index() -> Dict[str, str]:
    data = load_technology_templates()
    index: Dict[str, str] = {}
    for class_key, class_info in (data.get("troop_classes") or {}).items():
        if not isinstance(class_info, dict):
            continue
        for troop_key in class_info.get("troops", []) or []:
            troop_key_str = str(troop_key).strip()
            if troop_key_str:
                index[troop_key_str] = str(class_key)
    return index


def get_troop_class_for_key(troop_key: str) -> Optional[str]:
    """Return troop class key for a troop key (e.g. dao_ke -> dao)."""
    return _build_troop_to_class_index().get(troop_key)


_TECH_INDEX_CACHE: tuple[int, Dict[str, Dict[str, Any]], Dict[str, list[tuple[str, Optional[str], float]]]] | None = (
    None
)


def _get_technology_indexes() -> tuple[Dict[str, Dict[str, Any]], Dict[str, list[tuple[str, Optional[str], float]]]]:
    """按模板对象 id 构建只读索引，兼容单测替换 load_technology_templates 而不命中脏缓存。"""
    global _TECH_INDEX_CACHE
    data = load_technology_templates()
    data_id = id(data)
    cached = _TECH_INDEX_CACHE
    if cached is not None and cached[0] == data_id:
        return cached[1], cached[2]

    by_key: Dict[str, Dict[str, Any]] = {}
    by_effect_type: Dict[str, list[tuple[str, Optional[str], float]]] = {}
    for tech in data.get("technologies", []) or []:
        if not isinstance(tech, dict):
            continue
        tech_key = str(tech.get("key") or "").strip()
        if not tech_key:
            continue
        by_key[tech_key] = tech
        effect_type = tech.get("effect_type")
        if effect_type:
            by_effect_type.setdefault(str(effect_type), []).append(
                (
                    tech_key,
                    tech.get("troop_class"),
                    _coerce_float(tech.get("effect_per_level", 0.10), 0.10),
                )
            )
    _TECH_INDEX_CACHE = (data_id, by_key, by_effect_type)
    return by_key, by_effect_type


def get_technology_template_by_key(tech_key: str) -> Optional[Dict[str, Any]]:
    by_key, _by_effect = _get_technology_indexes()
    return by_key.get(tech_key)


def get_tech_bonus_from_levels(levels: Dict[str, int], effect_type: str, troop_class: Optional[str] = None) -> float:
    """
    Pure data technology bonus calculation (used for AI/enemy/preview).

    Returns a multiplier (e.g. 0.3 means +30%).
    """
    if not levels:
        return 0.0
    _by_key, by_effect_type = _get_technology_indexes()
    entries = by_effect_type.get(effect_type)
    if not entries:
        return 0.0
    total = 0.0
    for tech_key, tech_troop_class, effect_per_level in entries:
        if tech_troop_class and troop_class and tech_troop_class != troop_class:
            continue
        raw_level = levels.get(tech_key)
        if not raw_level:
            continue
        level = _coerce_int(raw_level, 0)
        if level <= 0:
            continue
        total += level * effect_per_level
    return total


def get_troop_stat_bonuses_from_levels(levels: Dict[str, int], troop_key: str) -> Dict[str, float]:
    """Return per-stat bonus multipliers for a troop key based on provided tech levels."""
    if troop_key == "bloodthirsty_cavalry":
        from .cavalry import CAVALRY_STAT_TECHS

        cavalry_bonuses: dict[str, float] = {}
        for tech_key, (stat_key, per_level, max_level) in CAVALRY_STAT_TECHS.items():
            level = max(0, min(max_level, _coerce_int(levels.get(tech_key, 0), 0)))
            if level > 0:
                cavalry_bonuses[stat_key] = level * per_level
        return cavalry_bonuses

    troop_class = get_troop_class_for_key(troop_key)
    if not troop_class:
        return {}

    bonuses: Dict[str, float] = {}
    for effect_type, stat_key in [
        ("troop_attack", "attack"),
        ("troop_defense", "defense"),
        ("troop_agility", "agility"),
        ("troop_hp", "hp"),
    ]:
        bonus = get_tech_bonus_from_levels(levels, effect_type, troop_class)
        if bonus > 0:
            bonuses[stat_key] = bonus
    return bonuses


def build_uniform_tech_levels(level: int) -> Dict[str, int]:
    """Map a single level to all technology keys, clamped by each tech's max_level."""
    data = load_technology_templates()
    base_level = max(0, _coerce_int(level, 0))
    resolved: Dict[str, int] = {}
    for tech in data.get("technologies", []) or []:
        if not isinstance(tech, dict):
            continue
        tech_key = str(tech.get("key") or "").strip()
        if not tech_key:
            continue
        max_level = max(0, _coerce_int(tech.get("max_level", base_level), base_level))
        resolved[tech_key] = max(0, min(base_level, max_level))
    return resolved


def resolve_enemy_tech_levels(config: Dict[str, Any]) -> Dict[str, int]:
    """
    Merge rules:
    1) config.level sets a uniform baseline; 2) config.levels overrides per key.
    """
    if not config or not isinstance(config, dict):
        return {}
    levels: Dict[str, int] = {}
    if config.get("level") is not None:
        levels = build_uniform_tech_levels(_coerce_int(config.get("level", 0), 0))
    for key, val in (config.get("levels") or {}).items():
        normalized_key = str(key).strip()
        if not normalized_key:
            continue
        levels[normalized_key] = max(0, _coerce_int(val, 0))
    return levels


def get_guest_stat_bonuses(config: Dict[str, Any]) -> Dict[str, float]:
    """
    Compute guest stat bonuses from config.

    Currently supports:
    - guest_bonus: uniform percent bonus to attack, defense, and HP.
    """
    if not config:
        return {}

    bonuses: Dict[str, float] = {}
    if "guest_bonus" in config:
        bonus_percent = _coerce_float(config.get("guest_bonus", 0), 0.0)
        bonuses["attack"] = bonus_percent
        bonuses["defense"] = bonus_percent
        bonuses["hp"] = bonus_percent
    return bonuses


def clear_technology_cache() -> None:
    """Clear YAML caches (useful for tests or runtime reload)."""
    _troop_display_ranks.cache_clear()
    load_cache_clear = getattr(load_technology_templates, "cache_clear", None)
    if callable(load_cache_clear):
        load_cache_clear()

    index_cache_clear = getattr(_build_troop_to_class_index, "cache_clear", None)
    if callable(index_cache_clear):
        index_cache_clear()
