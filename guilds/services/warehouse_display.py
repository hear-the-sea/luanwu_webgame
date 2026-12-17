"""Guild warehouse display metadata, resource-exchange math, and exchangeability rules."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.files.storage import default_storage

import guilds.constants as guild_constants
from core.exceptions import GuildWarehouseError
from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_loader import ensure_list, ensure_mapping
from gameplay.models import ItemTemplate

from ..models import Guild
from .warehouse_config import (
    get_tech_production,
    get_technology_production_config_key,
    get_warehouse_production_item_keys,
)

PROJECTED_RESOURCE_KEYS = ("silver",)
REAL_GUILD_RESOURCE_ITEM_KEYS = ("grain", "gold_bar")
MANOR_RESOURCE_ITEM_KEYS = ("silver", "grain")
WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS = PROJECTED_RESOURCE_KEYS + REAL_GUILD_RESOURCE_ITEM_KEYS
NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS = frozenset({"red_ruby", "silver", "grain", "gold_bar"})
PROJECTED_RESOURCE_LABELS = {
    "silver": "银两",
    "grain": "粮食",
    "gold_bar": "金条",
}
WAREHOUSE_ITEM_LABELS = {
    **PROJECTED_RESOURCE_LABELS,
    "red_ruby": "红宝石",
    "bloodthirsty_cavalry": "嗜血铁骑",
}
GUILD_ASSET_STATIC_IMAGE_PATHS = {
    "guild_slave_card": "images/guild_item_icons/guild_slave_card.webp",
    "guild_theft_card": "images/guild_item_icons/guild_theft_card.webp",
    "guild_injury_card": "images/guild_item_icons/guild_injury_card.webp",
    "guild_grain_boost_card": "images/guild_item_icons/guild_grain_boost_card.webp",
    "guild_silver_boost_card": "images/guild_item_icons/guild_silver_boost_card.webp",
    "guild_sheep_wrath": "images/guild_item_icons/guild_sheep_wrath.webp",
    "equip_bailongju": "images/guild_item_icons/equip_bailongju_centered.webp",
    "equip_jinjingbailongju": "images/guild_item_icons/equip_bailongju_centered.webp",
    "equip_zhuidian": "images/guild_item_icons/equip_zhuidian_centered.webp",
    "equip_shandianqiulongju": "images/guild_item_icons/equip_zhuidian_centered.webp",
}

logger = logging.getLogger(__name__)
ITEM_TEMPLATES_PATH = settings.BASE_DIR / "data" / "item_templates.yaml"


@lru_cache(maxsize=1)
def _load_item_display_catalog() -> dict[str, dict[str, Any]]:
    raw = load_item_templates_payload(ITEM_TEMPLATES_PATH, logger_override=logger, context="item templates")
    root = ensure_mapping(raw, logger=logger, context="item templates root")
    items = ensure_list(root.get("items"), logger=logger, context="item templates.items")

    catalog: dict[str, dict[str, Any]] = {}
    for entry_raw in items:
        entry = ensure_mapping(entry_raw, logger=logger, context="item templates.item")
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        catalog[key] = {
            "name": str(entry.get("name") or "未知物品").strip() or "未知物品",
            "description": str(entry.get("description") or "").strip(),
            "effect_type": str(entry.get("effect_type") or ItemTemplate.EffectType.RESOURCE_PACK).strip(),
            "effect_payload": entry.get("effect_payload") or {},
            "icon": str(entry.get("icon") or "").strip(),
            "image": str(entry.get("image") or "").strip(),
            "rarity": str(entry.get("rarity") or "gray").strip(),
            "tradeable": bool(entry.get("tradeable", False)),
            "price": int(entry.get("price", 0) or 0),
            "storage_space": int(entry.get("storage_space", 1) or 1),
            "is_usable": bool(entry.get("is_usable", False)),
        }
    return catalog


def _get_item_display_meta(item_key: str) -> dict[str, Any]:
    if item_key == "bloodthirsty_cavalry":
        from .cavalry import CAVALRY_DESCRIPTION, CAVALRY_NAME

        return {"name": CAVALRY_NAME, "description": CAVALRY_DESCRIPTION, "is_usable": True}
    return _load_item_display_catalog().get(str(item_key or "").strip(), {})


def resolve_warehouse_item_display_meta(item_key: str) -> dict[str, Any]:
    """对外暴露物品展示元信息查询。"""
    return _get_item_display_meta(item_key)


def resolve_warehouse_item_display_name(
    item_key: str,
    template_names: Mapping[str, str] | None = None,
) -> str:
    """解析仓库物品中文显示名称，未知 key 统一回退为未知物品。"""
    normalized_key = str(item_key or "").strip()
    display_meta = _get_item_display_meta(normalized_key)
    candidates = (
        WAREHOUSE_ITEM_LABELS.get(normalized_key),
        display_meta.get("name"),
        (template_names or {}).get(normalized_key),
    )
    return next(
        (
            str(candidate).strip()
            for candidate in candidates
            if candidate and str(candidate).strip() and str(candidate).strip() != normalized_key
        ),
        "未知物品",
    )


def resolve_warehouse_item_display_name_with_db(item_key: str) -> str:
    """单物品名称解析：优先查静态标签与 YAML，缺失时回查 ItemTemplate。"""
    normalized_key = str(item_key or "").strip()
    resolved = resolve_warehouse_item_display_name(normalized_key)
    if resolved != "未知物品" or not normalized_key:
        return resolved
    template_name = ItemTemplate.objects.filter(key=normalized_key).values_list("name", flat=True).first()
    if template_name:
        return resolve_warehouse_item_display_name(normalized_key, {normalized_key: template_name})
    return resolved


def get_item_rarity_map(item_keys: Iterable[str]) -> dict[str, str]:
    """批量读取物品稀有度，优先使用模板数据并回退到 YAML 配置。"""
    normalized_keys = {str(item_key or "").strip() for item_key in item_keys if str(item_key or "").strip()}
    if not normalized_keys:
        return {}

    template_rarities = dict(ItemTemplate.objects.filter(key__in=normalized_keys).values_list("key", "rarity"))
    catalog = _load_item_display_catalog()
    return {
        item_key: str(template_rarities.get(item_key) or catalog.get(item_key, {}).get("rarity") or "gray").strip()
        or "gray"
        for item_key in normalized_keys
    }


@lru_cache(maxsize=512)
def _resolve_fallback_item_image_url(source_name: str, storage_location: str, storage_class_name: str) -> str:
    """缓存回退媒体图标的存在性探测，避免每次帮会仓库渲染对同一文件名重复 stat()。"""
    _ = (storage_location, storage_class_name)
    image_paths = (f"items/{Path(source_name).stem}.webp", f"items/{source_name}")
    for image_path in image_paths:
        if default_storage.exists(image_path):
            try:
                return default_storage.url(image_path)
            except ValueError:
                return ""
    return ""


def get_item_display_image_url(item_key: str, template: ItemTemplate | None, display_meta: Mapping[str, Any]) -> str:
    static_image_path = GUILD_ASSET_STATIC_IMAGE_PATHS.get(item_key)
    if static_image_path:
        try:
            return staticfiles_storage.url(static_image_path)
        except ValueError:
            pass

    image = getattr(template, "image", None)
    if image and getattr(image, "name", ""):
        try:
            return image.url
        except ValueError:
            pass

    image_filename = str(display_meta.get("image") or "").strip()
    if not image_filename and item_key == "silver":
        image_filename = "resource_pack_silver.png"
    if not image_filename:
        return ""

    source_name = Path(image_filename).name
    storage_location = str(getattr(default_storage, "location", "") or "")
    storage_class_name = type(default_storage).__name__
    return _resolve_fallback_item_image_url(source_name, storage_location, storage_class_name)


_get_item_display_image_url = get_item_display_image_url


def get_technology_daily_output_display(tech_key: str, tech_level: int) -> str | None:
    """使用真实仓库产出配置生成科技产出文案。"""
    production_config_key = get_technology_production_config_key(tech_key)
    if production_config_key is None:
        return None

    production = get_tech_production(production_config_key)
    if production is None or not production.levels:
        return "暂无产出"

    display_level = min(max(1, int(tech_level)), max(production.levels))
    items = production.get_items(display_level)
    if not items:
        return "暂无产出"

    output_parts = []
    for item in items:
        display_meta = _get_item_display_meta(item.item_key)
        item_name = str(display_meta.get("name") or item.item_key)
        output_parts.append(f"{item_name} ×{item.quantity}")
    return "、".join(output_parts)


def _is_projected_resource_item(item_key: str) -> bool:
    return item_key in PROJECTED_RESOURCE_KEYS


def _get_projected_resource_quantity(guild: Guild, item_key: str) -> int:
    if item_key not in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS:
        return 0
    return max(0, int(getattr(guild, item_key, 0) or 0))


def _get_projected_resource_exchange_cost(item_key: str) -> int:
    return max(0, int(guild_constants.CONTRIBUTION_RATES.get(item_key, 0) or 0))


def ensure_guild_item_exchangeable_key(item_key: str) -> None:
    """拒绝兑换/领用禁止流出的帮会核心资源（银两、粮食、金条、红宝石）。"""
    normalized_key = str(item_key or "").strip().lower()
    if normalized_key in NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS:
        label = WAREHOUSE_ITEM_LABELS.get(normalized_key, "该资源")
        raise GuildWarehouseError(f"帮会{label}禁止兑换")


def is_resource_exchange_item(item_key: str) -> bool:
    return item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS and item_key not in NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS


def get_resource_exchange_unit(item_key: str) -> int:
    if not is_resource_exchange_item(item_key):
        return 1
    return max(1, int(guild_constants.CONTRIBUTION_UNITS.get(item_key, 1) or 1))


def calculate_resource_exchange_cost(item_key: str, quantity: int) -> int:
    unit = get_resource_exchange_unit(item_key)
    if quantity % unit:
        label = PROJECTED_RESOURCE_LABELS.get(item_key, item_key)
        raise GuildWarehouseError(f"{label}兑换数量必须是{unit}的整数倍")
    return (quantity // unit) * _get_projected_resource_exchange_cost(item_key)


def _is_projected_warehouse_listing_item(item_key: str) -> bool:
    return item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS


def _is_real_guild_resource_item(item_key: str) -> bool:
    return item_key in REAL_GUILD_RESOURCE_ITEM_KEYS


def is_free_guild_battle_reward_item(*, template: Any, contribution_cost: int) -> bool:
    if template is None or max(0, int(contribution_cost or 0)) != 0:
        return False
    effect_type = str(getattr(template, "effect_type", "") or "")
    return str(getattr(template, "key", "") or "") == "experience_fruit" or effect_type.startswith("equip_")


_is_free_guild_battle_reward_item = is_free_guild_battle_reward_item


def is_warehouse_item_exchangeable(
    item_key: str,
    *,
    template: Any = None,
    display_meta: Mapping[str, Any] | None = None,
    contribution_cost: int = 0,
    is_projected: bool = False,
    production_item_keys: Iterable[str] | None = None,
    require_display_meta_for_production: bool = False,
) -> bool:
    """Single source of truth for whether a guild warehouse item can be exchanged."""
    if item_key in NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS:
        return False
    if is_projected or _is_real_guild_resource_item(item_key):
        return True
    prod_keys = production_item_keys if production_item_keys is not None else get_warehouse_production_item_keys()
    if item_key in prod_keys and (not require_display_meta_for_production or bool(display_meta)):
        return True
    resolved_meta = display_meta if display_meta is not None else {}
    effective_template = template
    if effective_template is None and resolved_meta:
        effect_type = str(resolved_meta.get("effect_type", "") or "")
        effective_template = type("TemplateStub", (), {"key": item_key, "effect_type": effect_type})()
    if is_free_guild_battle_reward_item(template=effective_template, contribution_cost=contribution_cost):
        return True
    if template is not None:
        return bool(getattr(template, "is_usable", False))
    return bool(resolved_meta.get("is_usable", False))
