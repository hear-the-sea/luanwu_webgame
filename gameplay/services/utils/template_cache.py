from __future__ import annotations


def clear_building_template_cache() -> None:
    from gameplay.services.buildings.base import clear_building_cache
    from gameplay.utils.template_loader import clear_building_types_cache

    clear_building_cache()
    clear_building_types_cache()


def clear_technology_template_cache() -> None:
    from ..technology import clear_technology_cache

    clear_technology_cache()


def clear_troop_template_caches() -> None:
    from battle.troops import invalidate_troop_templates_cache

    from ..recruitment.recruitment import clear_troop_cache

    invalidate_troop_templates_cache()
    clear_troop_cache()


def clear_gear_template_cache() -> None:
    from guests.utils.equipment_utils import clear_gear_template_set_info_cache

    clear_gear_template_set_info_cache()


def clear_item_template_cache() -> None:
    from gameplay.utils.template_loader import clear_item_template_effect_type_cache

    clear_item_template_effect_type_cache()


def clear_all_template_caches() -> None:
    clear_building_template_cache()
    clear_technology_template_cache()
    clear_troop_template_caches()
    clear_gear_template_cache()
    clear_item_template_cache()
