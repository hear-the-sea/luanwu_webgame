"""
模板加载工具函数

提供统一的模板批量查询接口，减少代码重复并优化查询性能。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List

from django.conf import settings

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.template_loader import load_templates_by_key
from core.utils.yaml_loader import ensure_list, ensure_mapping

if TYPE_CHECKING:
    from battle.models import TroopTemplate
    from guests.models import GuestTemplate, Skill

    from ..models import ItemTemplate

logger = logging.getLogger(__name__)
ITEM_TEMPLATES_YAML_PATH = Path(settings.BASE_DIR) / "data" / "item_templates.yaml"


def _normalize_keys(keys: Iterable[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_key in keys:
        key = str(raw_key).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        normalized.append(key)
    return tuple(normalized)


def get_item_templates_by_keys(keys: Iterable[str]) -> Dict[str, "ItemTemplate"]:
    """
    根据 key 列表批量获取物品模板。

    Args:
        keys: 物品 key 的可迭代对象

    Returns:
        {key: ItemTemplate} 字典

    Example:
        templates = get_item_templates_by_keys(["sword", "shield"])
        sword = templates.get("sword")
    """
    from ..models import ItemTemplate

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}
    return load_templates_by_key(ItemTemplate, keys=normalized_keys)


def get_item_template_names_by_keys(keys: Iterable[str]) -> Dict[str, str]:
    """
    根据 key 列表批量获取物品模板名称。

    Args:
        keys: 物品 key 的可迭代对象

    Returns:
        {key: name} 字典

    Example:
        names = get_item_template_names_by_keys(["sword", "shield"])
        sword_name = names.get("sword", "未知物品")
    """
    from ..models import ItemTemplate

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}
    templates = load_templates_by_key(ItemTemplate, keys=normalized_keys, only_fields=["key", "name"])
    return {key: template.name for key, template in templates.items()}


@lru_cache(maxsize=1)
def load_item_template_yaml_catalog() -> dict[str, dict[str, Any]]:
    """读取并缓存物品模板 YAML 配置（自动聚合 data/items/*.yaml）。"""
    raw = load_item_templates_payload(
        ITEM_TEMPLATES_YAML_PATH,
        logger_override=logger,
        context="item templates catalog",
    )
    root = ensure_mapping(raw, logger=logger, context="item templates catalog root")
    items = ensure_list(root.get("items"), logger=logger, context="item templates catalog.items")

    catalog: dict[str, dict[str, Any]] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        if key:
            catalog[key] = entry
    return catalog


def clear_item_template_yaml_catalog_cache() -> None:
    """清理 YAML 物品目录缓存（主要用于测试刷新）。"""
    load_item_template_yaml_catalog.cache_clear()


def resolve_item_display_names_by_keys(keys: Iterable[str]) -> dict[str, str]:
    """优先从数据库查询物品中文名，缺失时自动回退至 data/item_templates.yaml。"""
    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}

    resolved = dict(get_item_template_names_by_keys(normalized_keys))
    missing_keys = [key for key in normalized_keys if key not in resolved]
    if missing_keys:
        catalog = load_item_template_yaml_catalog()
        for key in missing_keys:
            entry = catalog.get(key)
            if not entry:
                continue
            name = str(entry.get("name") or "").strip()
            if name and name != key:
                resolved[key] = name
    return resolved


def ensure_item_templates_from_yaml(keys: Iterable[str]) -> dict[str, "ItemTemplate"]:
    """批量确保 YAML 中合法定义的物品在数据库中已物化，返回 {key: ItemTemplate}。"""
    from ..models import ItemTemplate

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}

    existing = {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=normalized_keys)}
    missing_keys = [key for key in normalized_keys if key not in existing]
    if not missing_keys:
        return existing

    catalog = load_item_template_yaml_catalog()
    for key in missing_keys:
        entry = catalog.get(key)
        if not entry:
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        from gameplay.item_categories import resolve_item_taxonomy

        effect_type = str(entry.get("effect_type") or ItemTemplate.EffectType.RESOURCE_PACK)
        effect_payload = entry.get("effect_payload") or {}
        category, subcategory = resolve_item_taxonomy(
            category=entry.get("category"),
            subcategory=entry.get("subcategory"),
            key=key,
            effect_type=effect_type,
            effect_payload=effect_payload if isinstance(effect_payload, dict) else None,
        )
        tpl, _created = ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": name,
                "description": str(entry.get("description") or ""),
                "effect_type": effect_type,
                "category": category,
                "subcategory": subcategory,
                "effect_payload": effect_payload,
                "icon": str(entry.get("icon") or ""),
                "rarity": str(entry.get("rarity") or "gray"),
                "tradeable": bool(entry.get("tradeable", False)),
                "default_bound": bool(entry.get("default_bound", False)),
                "price": int(entry.get("price") or 0),
                "storage_space": int(entry.get("storage_space") or 1),
                "is_usable": bool(entry.get("is_usable", False)),
            },
        )
        existing[key] = tpl
    return existing


def get_guest_templates_by_keys(keys: Iterable[str]) -> Dict[str, "GuestTemplate"]:
    """
    根据 key 列表批量获取门客模板。

    Args:
        keys: 门客模板 key 的可迭代对象

    Returns:
        {key: GuestTemplate} 字典
    """
    from guests.models import GuestTemplate

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}
    return load_templates_by_key(GuestTemplate, keys=normalized_keys)


def get_skills_by_keys(keys: Iterable[str]) -> Dict[str, "Skill"]:
    """
    根据 key 列表批量获取技能。

    Args:
        keys: 技能 key 的可迭代对象

    Returns:
        {key: Skill} 字典
    """
    from guests.models import Skill

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}
    return load_templates_by_key(Skill, keys=normalized_keys)


def get_troop_templates_by_keys(keys: Iterable[str]) -> Dict[str, "TroopTemplate"]:
    """
    根据 key 列表批量获取兵种模板。

    Args:
        keys: 兵种 key 的可迭代对象

    Returns:
        {key: TroopTemplate} 字典
    """
    from battle.models import TroopTemplate

    normalized_keys = _normalize_keys(keys)
    if not normalized_keys:
        return {}
    return load_templates_by_key(TroopTemplate, keys=normalized_keys)


@lru_cache(maxsize=1)
def get_all_building_types() -> List:
    """
    获取所有建筑类型（带缓存）。

    Returns:
        BuildingType 列表

    Note:
        使用 lru_cache 缓存结果，避免重复查询。
        如果建筑类型数据有更新，需要调用 get_all_building_types.cache_clear()
    """
    from ..models import BuildingType

    return list(BuildingType.objects.all())


def clear_building_types_cache() -> None:
    """清除建筑类型缓存"""
    get_all_building_types.cache_clear()
