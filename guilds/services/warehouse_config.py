"""
帮会仓库科技产出配置加载器

将产出配置从代码中提取到 YAML 文件，便于维护和调整。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, List

from django.conf import settings

from core.utils import safe_int, safe_non_negative_int, safe_positive_int
from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data
from guilds.technology_tree import TECHNOLOGY_NODE_BY_KEY

WAREHOUSE_PRODUCTION_PATH = settings.BASE_DIR / "data" / "warehouse_production.yaml"
logger = logging.getLogger(__name__)

TECH_PRODUCTION_CONFIG_KEY_BY_TECH_KEY = {
    # 保留旧产出服务入口；新科技树仍只展示和调度自己的节点。
    "equipment_forge": "equipment",
    "guard_armory": "guard",
    "experience_refine": "experience",
    "resource_supply": "resource",
    "mysticism": "mysticism",
    "hero_fruit_blueprint": "hero_fruit_blueprint",
    "hero_skill_books": "experience",
    "hero_rebirth_card": "hero_rebirth_card",
    "hero_green_blue_pill": "hero_green_blue_pill",
    "hero_blue_purple_pill": "hero_blue_purple_pill",
    "hero_reset_card": "hero_reset_card",
    "hero_marrow_pill": "hero_marrow_pill",
    "wolf_plunder_card": "wolf_plunder_card",
    "wolf_lightning_horse": "wolf_lightning_horse",
    "wolf_golden_white_horse": "wolf_golden_white_horse",
    "wolf_soul_container": "wolf_soul_container",
    "sheep_grain_card": "sheep_grain_card",
    "sheep_silver_card": "sheep_silver_card",
    "sheep_wrath": "sheep_wrath",
    "forging_mechanism_blueprint": "forging_mechanism_blueprint",
    "forging_equipment_forge": "equipment",
    "forging_slave_card": "forging_slave_card",
    "forging_theft_card": "forging_theft_card",
    "forging_injury_card": "forging_injury_card",
}


LEGACY_EXCHANGE_WHITELIST_KEY = "legacy_exchange_whitelist"


@dataclass(frozen=True)
class LegacyExchangeWhitelistItem:
    """历史存量兑换白名单条目（不再自动产出，仅保留兑换校验与个人周限购）。"""

    item_key: str
    weekly_personal_limit: int = 0


@dataclass
class ProductionItem:
    """单个产出物品配置"""

    item_key: str
    quantity: int
    contribution_cost: int
    weekly_personal_limit: int = 0


@dataclass
class TechProduction:
    """科技产出配置"""

    tech_key: str
    levels: Dict[int, List[ProductionItem]]

    def get_items(self, level: int) -> List[ProductionItem]:
        """获取指定等级的产出物品列表"""
        return self.levels.get(level, [])


def _parse_warehouse_config(
    raw: object,
) -> tuple[Dict[str, TechProduction], tuple[LegacyExchangeWhitelistItem, ...]]:
    data = ensure_mapping(raw, logger=logger, context="warehouse production root")

    result: Dict[str, TechProduction] = {}
    legacy_whitelist: list[LegacyExchangeWhitelistItem] = []

    for tech_key_raw, tech_data_raw in data.items():
        tech_key = str(tech_key_raw or "").strip()
        if not tech_key:
            continue
        if tech_key == LEGACY_EXCHANGE_WHITELIST_KEY:
            entries = ensure_list(
                tech_data_raw, logger=logger, context="warehouse production.legacy_exchange_whitelist"
            )
            for entry_raw in entries:
                entry = ensure_mapping(
                    entry_raw, logger=logger, context="warehouse production.legacy_exchange_whitelist.item"
                )
                item_key = str(entry.get("item_key") or "").strip()
                if not item_key:
                    continue
                weekly_personal_limit = safe_non_negative_int(entry.get("weekly_personal_limit"))
                legacy_whitelist.append(
                    LegacyExchangeWhitelistItem(item_key=item_key, weekly_personal_limit=weekly_personal_limit)
                )
            continue

        tech_data = ensure_mapping(tech_data_raw, logger=logger, context=f"warehouse production [{tech_key}]")
        levels_data = ensure_mapping(tech_data.get("levels"), logger=logger, context=f"{tech_key}.levels")
        levels: Dict[int, List[ProductionItem]] = {}

        for level_raw, items_raw in levels_data.items():
            level_int = safe_int(level_raw, default=None)
            if level_int is None or level_int < 0:
                logger.warning("Skip invalid warehouse production level: tech_key=%s level=%r", tech_key, level_raw)
                continue

            items_list = ensure_list(items_raw, logger=logger, context=f"{tech_key}.levels[{level_int}]")
            normalized_items: List[ProductionItem] = []
            for item_raw in items_list:
                item = ensure_mapping(item_raw, logger=logger, context=f"{tech_key}.levels[{level_int}].item")
                if not item:
                    continue
                item_key = str(item.get("item_key") or "").strip()
                if not item_key:
                    continue
                quantity = safe_positive_int(item.get("quantity"), 1)
                contribution_cost = safe_non_negative_int(item.get("contribution_cost"))
                weekly_personal_limit = safe_non_negative_int(item.get("weekly_personal_limit"))
                normalized_items.append(
                    ProductionItem(
                        item_key=item_key,
                        quantity=quantity,
                        contribution_cost=contribution_cost,
                        weekly_personal_limit=weekly_personal_limit,
                    )
                )
            levels[level_int] = normalized_items

        result[tech_key] = TechProduction(tech_key=tech_key, levels=levels)

    return result, tuple(legacy_whitelist)


def load_warehouse_production() -> Dict[str, TechProduction]:
    """加载现役科技仓库产出配置（不含历史存量兑换白名单）。"""
    raw = load_yaml_data(
        WAREHOUSE_PRODUCTION_PATH,
        logger=logger,
        context="guild warehouse production config",
        default={},
    )
    production, _legacy_whitelist = _parse_warehouse_config(raw)
    return production


@lru_cache(maxsize=1)
def _load_warehouse_config_cached() -> tuple[Dict[str, TechProduction], tuple[LegacyExchangeWhitelistItem, ...]]:
    """缓存版本的完整仓库配置加载（现役产出 + 历史存量兑换白名单）。"""
    raw = load_yaml_data(
        WAREHOUSE_PRODUCTION_PATH,
        logger=logger,
        context="guild warehouse production config",
        default={},
    )
    return _parse_warehouse_config(raw)


def get_warehouse_production() -> Dict[str, TechProduction]:
    """获取仓库产出配置（带缓存）"""
    return _load_warehouse_config_cached()[0]


def get_legacy_exchange_whitelist() -> tuple[LegacyExchangeWhitelistItem, ...]:
    """获取已退役科技的历史存量兑换白名单（带缓存）。"""
    return _load_warehouse_config_cached()[1]


_DERIVED_CACHE_SOURCE: tuple[Dict[str, TechProduction], tuple[LegacyExchangeWhitelistItem, ...]] | None = None
_DERIVED_ITEM_KEYS: frozenset[str] = frozenset()
_DERIVED_WEEKLY_LIMITS: dict[str, int] = {}


def reload_warehouse_production() -> None:
    """重新加载配置（清除缓存）"""
    global _DERIVED_CACHE_SOURCE
    _load_warehouse_config_cached.cache_clear()
    _DERIVED_CACHE_SOURCE = None


def get_tech_production(tech_key: str) -> TechProduction | None:
    """获取指定科技的产出配置"""
    return get_warehouse_production().get(tech_key)


def get_production_items(tech_key: str, level: int) -> List[ProductionItem]:
    """获取指定科技指定等级的产出物品列表"""
    tech = get_tech_production(tech_key)
    if tech:
        return tech.get_items(level)
    return []


def get_technology_production_config_key(tech_key: str) -> str | None:
    """将帮会科技标识转换为仓库产出配置标识。"""
    normalized_key = str(tech_key or "").strip()
    node = TECHNOLOGY_NODE_BY_KEY.get(normalized_key)
    if node is not None and not node["enabled"]:
        return None
    return TECH_PRODUCTION_CONFIG_KEY_BY_TECH_KEY.get(normalized_key)


def get_technology_production_items(tech_key: str, level: int) -> List[ProductionItem]:
    """按帮会科技标识获取对应等级的仓库产出。"""
    production_config_key = get_technology_production_config_key(tech_key)
    if production_config_key is None:
        return []
    return get_production_items(production_config_key, level)


def _get_derived_production_index() -> tuple[frozenset[str], dict[str, int]]:
    global _DERIVED_CACHE_SOURCE, _DERIVED_ITEM_KEYS, _DERIVED_WEEKLY_LIMITS
    production = get_warehouse_production()
    legacy_whitelist = get_legacy_exchange_whitelist()
    source_key = (production, legacy_whitelist)
    if (
        _DERIVED_CACHE_SOURCE is not None
        and _DERIVED_CACHE_SOURCE[0] is production
        and _DERIVED_CACHE_SOURCE[1] is legacy_whitelist
    ):
        return _DERIVED_ITEM_KEYS, _DERIVED_WEEKLY_LIMITS

    item_keys: set[str] = set()
    limits: dict[str, int] = {}
    for tech in production.values():
        for items in tech.levels.values():
            for item in items:
                if not item.item_key:
                    continue
                item_keys.add(item.item_key)
                if item.weekly_personal_limit > limits.get(item.item_key, 0):
                    limits[item.item_key] = item.weekly_personal_limit
    for legacy_item in legacy_whitelist:
        if not legacy_item.item_key:
            continue
        item_keys.add(legacy_item.item_key)
        if legacy_item.weekly_personal_limit > limits.get(legacy_item.item_key, 0):
            limits[legacy_item.item_key] = legacy_item.weekly_personal_limit
    frozen_keys = frozenset(item_keys)
    _DERIVED_ITEM_KEYS = frozen_keys
    _DERIVED_WEEKLY_LIMITS = limits
    _DERIVED_CACHE_SOURCE = source_key
    return frozen_keys, limits


def get_warehouse_production_item_keys() -> frozenset[str]:
    """获取帮会仓库产出与兼容兑换物品键。"""
    item_keys, _limits = _get_derived_production_index()
    return item_keys


def get_weekly_personal_limit(item_key: str) -> int:
    """获取物品每周个人兑换上限；0 表示不限购。"""
    normalized_key = str(item_key or "").strip()
    if not normalized_key:
        return 0
    _item_keys, limits = _get_derived_production_index()
    return limits.get(normalized_key, 0)
