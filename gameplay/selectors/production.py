from __future__ import annotations

from typing import Any

from django.core.paginator import Paginator

from gameplay.constants import UIConstants
from gameplay.selectors.production_helpers import (
    annotate_blueprint_synthesis_options,
    build_categories_with_all,
    get_filtered_equipment_options,
    normalize_forge_category,
    resolve_decompose_category,
)
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings.forge_helpers import (
    DECOMPOSE_CATEGORIES,
    DECOMPOSE_WEAPON_CATEGORIES,
    REFORGE_CATEGORIES,
)
from gameplay.services.buildings.ranch import (
    get_active_livestock_productions,
    get_livestock_options,
    get_livestock_queue_capacity,
    get_max_livestock_quantity,
    get_ranch_speed_bonus,
)
from gameplay.services.buildings.smithy import (
    get_active_smelting_productions,
    get_max_smelting_quantity,
    get_max_smithy_medicine_quantity,
    get_metal_options,
    get_smelting_queue_capacity,
    get_smithy_speed_bonus,
)
from gameplay.services.buildings.stable import (
    get_active_productions,
    get_horse_options,
    get_horse_queue_capacity,
    get_max_production_quantity,
    get_stable_speed_bonus,
)
from gameplay.services.technology import (
    get_guild_production_effects,
    get_guild_production_technology_level,
    get_player_technology_level,
)

SMITHY_CATEGORIES = (
    {"key": "metal", "label": "金属"},
    {"key": "medicine", "label": "药品"},
)


def get_stable_page_context(manor: Any) -> dict[str, Any]:
    from gameplay.services.inventory.core import get_warehouse_grain_quantity

    guild_tech_level = get_guild_production_technology_level(manor, "sheep_horsemanship")
    speed_bonus = get_stable_speed_bonus(manor, guild_tech_level=guild_tech_level)
    active_productions = get_active_productions(manor)
    horse_options = get_horse_options(manor, guild_tech_level=guild_tech_level)
    image_urls = {option["key"]: option["image_url"] for option in horse_options}
    for production in active_productions:
        setattr(production, "image_url", image_urls.get(production.horse_key, ""))
    queue_capacity = get_horse_queue_capacity(manor)
    return {
        "horse_options": horse_options,
        "active_productions": active_productions,
        "speed_bonus": speed_bonus,
        "speed_bonus_percent": int(speed_bonus * 100),
        "guild_production_effects": get_guild_production_effects(guild_tech_level),
        "horsemanship_level": get_player_technology_level(manor, "horsemanship"),
        "max_production_quantity": get_max_production_quantity(manor, guild_tech_level=guild_tech_level),
        "is_producing": bool(active_productions),
        "active_production_count": len(active_productions),
        "production_queue_capacity": queue_capacity,
        "production_queue_full": len(active_productions) >= queue_capacity,
        "warehouse_grain_quantity": get_warehouse_grain_quantity(manor),
    }


def get_ranch_page_context(manor: Any) -> dict[str, Any]:
    from gameplay.services.inventory.core import get_warehouse_grain_quantity

    guild_tech_level = get_guild_production_technology_level(manor, "sheep_breeding")
    speed_bonus = get_ranch_speed_bonus(manor, guild_tech_level=guild_tech_level)
    active_productions = get_active_livestock_productions(manor)
    livestock_options = get_livestock_options(manor, guild_tech_level=guild_tech_level)
    image_urls = {option["key"]: option["image_url"] for option in livestock_options}
    for production in active_productions:
        setattr(production, "image_url", image_urls.get(production.livestock_key, ""))
    queue_capacity = get_livestock_queue_capacity(manor)
    return {
        "livestock_options": livestock_options,
        "active_productions": active_productions,
        "speed_bonus": speed_bonus,
        "speed_bonus_percent": int(speed_bonus * 100),
        "guild_production_effects": get_guild_production_effects(guild_tech_level),
        "animal_husbandry_level": get_player_technology_level(manor, "animal_husbandry"),
        "max_livestock_quantity": get_max_livestock_quantity(manor, guild_tech_level=guild_tech_level),
        "is_producing": bool(active_productions),
        "active_production_count": len(active_productions),
        "production_queue_capacity": queue_capacity,
        "production_queue_full": len(active_productions) >= queue_capacity,
        "warehouse_grain_quantity": get_warehouse_grain_quantity(manor),
    }


def _normalize_smithy_category(raw_category: str | None) -> str:
    category = (raw_category or "metal").strip()
    available = {item["key"] for item in SMITHY_CATEGORIES}
    return category if category in available else "metal"


def get_smithy_page_context(manor: Any, *, current_category: str | None = None) -> dict[str, Any]:
    guild_tech_level = get_guild_production_technology_level(manor, "sheep_metallurgy")
    speed_bonus = get_smithy_speed_bonus(manor, guild_tech_level=guild_tech_level)
    normalized_category = _normalize_smithy_category(current_category)
    metal_options = get_metal_options(manor, guild_tech_level=guild_tech_level)
    max_smelting_quantity = get_max_smelting_quantity(manor, guild_tech_level=guild_tech_level)
    max_current_quantity = (
        get_max_smithy_medicine_quantity(manor, guild_tech_level=guild_tech_level)
        if normalized_category == "medicine"
        else max_smelting_quantity
    )
    active_productions = get_active_smelting_productions(manor)
    image_urls = {option["key"]: option["image_url"] for option in metal_options}
    for production in active_productions:
        setattr(production, "image_url", image_urls.get(production.metal_key, ""))
    queue_capacity = get_smelting_queue_capacity(manor)
    return {
        "current_smithy_category": normalized_category,
        "smithy_categories": SMITHY_CATEGORIES,
        "metal_options": metal_options,
        "selected_metal_options": [option for option in metal_options if option.get("category") == normalized_category],
        "active_productions": active_productions,
        "speed_bonus": speed_bonus,
        "speed_bonus_percent": int(speed_bonus * 100),
        "guild_production_effects": get_guild_production_effects(guild_tech_level),
        "smelting_level": get_player_technology_level(manor, "smelting"),
        "max_smelting_quantity": max_smelting_quantity,
        "max_current_quantity": max_current_quantity,
        "is_producing": bool(active_productions),
        "active_production_count": len(active_productions),
        "production_queue_capacity": queue_capacity,
        "production_queue_full": len(active_productions) >= queue_capacity,
    }


def _normalize_forge_mode(raw_mode: str | None, *, default: str = "synthesize") -> str:
    mode = (raw_mode or default).strip()
    if mode not in {"synthesize", "decompose", "reforge"}:
        return default
    return mode


def get_forge_page_context(
    manor: Any,
    *,
    current_mode: str,
    current_category: str,
    page: str | int,
    items_per_page: int = UIConstants.FORGE_ITEMS_PER_PAGE,
    decompose_items_per_page: int = UIConstants.FORGE_DECOMPOSE_ITEMS_PER_PAGE,
    reforge_items_per_page: int = UIConstants.FORGE_REFORGE_ITEMS_PER_PAGE,
    blueprint_items_per_page: int = UIConstants.FORGE_BLUEPRINTS_PER_PAGE,
    blueprint_page: str | int = 1,
) -> dict[str, Any]:
    forging_level = get_player_technology_level(manor, "forging")
    max_quantity = forge_service.get_max_forging_quantity(manor)
    normalized_mode = _normalize_forge_mode(current_mode, default="synthesize")

    active_categories = REFORGE_CATEGORIES if normalized_mode == "reforge" else DECOMPOSE_CATEGORIES
    normalized_category = normalize_forge_category(
        current_category or "all",
        active_categories=active_categories,
        weapon_categories=DECOMPOSE_WEAPON_CATEGORIES,
    )
    reforge_available_gold_bars = 0
    if normalized_mode == "synthesize":
        equipment_list = get_filtered_equipment_options(
            manor=manor,
            current_category=normalized_category,
            weapon_categories=DECOMPOSE_WEAPON_CATEGORIES,
            get_equipment_options=forge_service.get_equipment_options,
        )
        page_obj = Paginator(equipment_list, items_per_page).get_page(page)

        blueprint_synthesis_options = annotate_blueprint_synthesis_options(
            forge_service.get_blueprint_synthesis_options(manor),
            active_categories=active_categories,
            current_category=normalized_category,
            infer_equipment_category=forge_service.infer_equipment_category,
            to_decompose_category=forge_service.to_decompose_category,
        )
        blueprint_page_obj = Paginator(blueprint_synthesis_options, blueprint_items_per_page).get_page(blueprint_page)
        empty_decompose_items: list[dict[str, Any]] = []
        decompose_page_obj = Paginator(empty_decompose_items, decompose_items_per_page).get_page(1)
        empty_reforge_items: list[dict[str, Any]] = []
        reforge_page_obj = Paginator(empty_reforge_items, reforge_items_per_page).get_page(1)
    elif normalized_mode == "reforge":
        empty_forge_items: list[dict[str, Any]] = []
        page_obj = Paginator(empty_forge_items, items_per_page).get_page(1)
        blueprint_synthesis_options = []
        empty_blueprint_items: list[dict[str, Any]] = []
        blueprint_page_obj = Paginator(empty_blueprint_items, blueprint_items_per_page).get_page(1)
        empty_decompose_items = []
        decompose_page_obj = Paginator(empty_decompose_items, decompose_items_per_page).get_page(1)
        reforge_category = resolve_decompose_category(normalized_category)
        reforgeable_equipment = forge_service.get_reforge_equipment_options(manor, category=reforge_category)
        reforge_page_obj = Paginator(reforgeable_equipment, reforge_items_per_page).get_page(page)
        reforge_available_gold_bars = forge_service.get_reforge_available_gold_bars(manor)
    else:
        empty_forge_items = []
        page_obj = Paginator(empty_forge_items, items_per_page).get_page(1)
        blueprint_synthesis_options = []
        empty_blueprint_items = []
        blueprint_page_obj = Paginator(empty_blueprint_items, blueprint_items_per_page).get_page(1)
        decompose_category = resolve_decompose_category(normalized_category)
        decomposable_equipment = forge_service.get_decomposable_equipment_options(manor, category=decompose_category)
        decompose_page_obj = Paginator(decomposable_equipment, decompose_items_per_page).get_page(page)
        empty_reforge_items = []
        reforge_page_obj = Paginator(empty_reforge_items, reforge_items_per_page).get_page(1)

    speed_bonus = forge_service.get_forge_speed_bonus(manor)
    active_forgings = forge_service.get_active_forgings(manor)
    is_forging = bool(active_forgings)
    queue_capacity = forge_service.get_forging_queue_capacity(manor)

    return {
        "current_mode": normalized_mode,
        "equipment_categories": build_categories_with_all(active_categories),
        "current_category": normalized_category,
        "equipment_list": page_obj,
        "page_obj": page_obj,
        "decompose_page_obj": decompose_page_obj,
        "reforge_page_obj": reforge_page_obj,
        "active_forgings": active_forgings,
        "blueprint_synthesis_options": blueprint_synthesis_options,
        "blueprint_page_obj": blueprint_page_obj,
        "decomposable_equipment": decompose_page_obj,
        "reforgeable_equipment": reforge_page_obj,
        "reforge_available_gold_bars": reforge_available_gold_bars,
        "speed_bonus": speed_bonus,
        "speed_bonus_percent": int(speed_bonus * 100),
        "forging_level": forging_level,
        "max_forging_quantity": max_quantity,
        "is_forging": is_forging,
        "active_production_count": len(active_forgings),
        "production_queue_capacity": queue_capacity,
        "production_queue_full": len(active_forgings) >= queue_capacity,
    }
