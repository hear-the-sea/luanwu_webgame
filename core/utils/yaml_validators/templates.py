"""Validators for item, building, guest, troop, mission, and guild mission template YAML configs."""

from __future__ import annotations

import math

from core.config import RARITY_ORDER
from gameplay.item_categories import SUBCATEGORY_TO_CATEGORY, VALID_ITEM_CATEGORIES, VALID_ITEM_SUBCATEGORIES

from .base import ValidationResult, _check_in, _check_positive, _check_required_fields, _check_type, _check_unique_keys

# ---------------------------------------------------------------------------
# Schema: item_templates.yaml
# ---------------------------------------------------------------------------

VALID_ITEM_EFFECT_TYPES = {
    "resource",
    "resource_pack",
    "skill_book",
    "experience_items",
    "medicine",
    "tool",
    "loot_box",
    "equip_helmet",
    "equip_armor",
    "equip_shoes",
    "equip_weapon",
    "equip_mount",
    "equip_ornament",
    "equip_device",
}

_VALID_ITEM_CATEGORY_SET = set(VALID_ITEM_CATEGORIES)
_VALID_ITEM_SUBCATEGORY_SET = set(VALID_ITEM_SUBCATEGORIES)

VALID_ITEM_RARITIES = set(RARITY_ORDER)


def validate_item_templates(data: dict, *, file: str = "item_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    items = data.get("items")
    if items is None:
        result.add(file, "<root>", "missing required key 'items'")
        return result

    if not isinstance(items, list):
        result.add(file, "items", "expected a list")
        return result

    _check_unique_keys(items, "key", result=result, file=file, context="items")

    for idx, item in enumerate(items):
        path = f"items[{idx}]"
        if not isinstance(item, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(item, ["key", "name", "effect_type"], result=result, file=file, path=path)

        key = item.get("key")
        if key is not None:
            _check_type(key, str, result=result, file=file, path=path, field_name="key")

        effect_type = item.get("effect_type")
        if effect_type is not None:
            _check_in(
                effect_type, VALID_ITEM_EFFECT_TYPES, result=result, file=file, path=path, field_name="effect_type"
            )

        category = item.get("category")
        if category is not None:
            _check_in(category, _VALID_ITEM_CATEGORY_SET, result=result, file=file, path=path, field_name="category")

        subcategory = item.get("subcategory")
        if subcategory is not None:
            _check_in(
                subcategory, _VALID_ITEM_SUBCATEGORY_SET, result=result, file=file, path=path, field_name="subcategory"
            )
            if (
                category is not None
                and category in VALID_ITEM_CATEGORIES
                and subcategory in VALID_ITEM_SUBCATEGORIES
                and SUBCATEGORY_TO_CATEGORY[subcategory] != category
            ):
                result.add(
                    file,
                    f"{path}.subcategory",
                    f"subcategory '{subcategory}' belongs to category '{SUBCATEGORY_TO_CATEGORY[subcategory]}', not '{category}'",
                )
        elif category is not None:
            result.add(file, path, "field 'subcategory' is required when 'category' is specified")

        if category is None and subcategory is not None:
            result.add(file, path, "field 'category' is required when 'subcategory' is specified")

        rarity = item.get("rarity")
        if rarity is not None:
            _check_in(rarity, VALID_ITEM_RARITIES, result=result, file=file, path=path, field_name="rarity")

        price = item.get("price")
        if price is not None:
            _check_type(price, (int, float), result=result, file=file, path=path, field_name="price")
            _check_positive(price, result=result, file=file, path=path, field_name="price")

        storage_space = item.get("storage_space")
        if storage_space is not None:
            _check_type(storage_space, int, result=result, file=file, path=path, field_name="storage_space")
            _check_positive(
                storage_space, result=result, file=file, path=path, field_name="storage_space", allow_zero=False
            )

        for bool_field in ("tradeable", "is_usable"):
            val = item.get(bool_field)
            if val is not None:
                _check_type(val, bool, result=result, file=file, path=path, field_name=bool_field)

        payload = item.get("effect_payload")
        groups = payload.get("random_item_groups") if isinstance(payload, dict) else None
        if isinstance(groups, list):
            for group_index, group in enumerate(groups):
                choices = group.get("choices") if isinstance(group, dict) else None
                if not isinstance(choices, list):
                    continue
                for choice_index, choice in enumerate(choices):
                    if not isinstance(choice, dict) or "quantity" not in choice:
                        continue
                    quantity = choice["quantity"]
                    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                        result.add(
                            file,
                            f"{path}.effect_payload.random_item_groups[{group_index}].choices[{choice_index}].quantity",
                            "expected a positive integer",
                        )

        required_pool = payload.get("required_item_pool") if isinstance(payload, dict) else None
        if required_pool is not None:
            pool_path = f"{path}.effect_payload.required_item_pool"
            if not isinstance(required_pool, dict):
                result.add(file, pool_path, "expected a mapping")
            else:
                total_quantity = required_pool.get("total_quantity")
                if isinstance(total_quantity, bool) or not isinstance(total_quantity, int) or total_quantity <= 0:
                    result.add(file, f"{pool_path}.total_quantity", "expected a positive integer")
                pool_keys = required_pool.get("item_keys")
                if not isinstance(pool_keys, list) or not pool_keys:
                    result.add(file, f"{pool_path}.item_keys", "expected a non-empty list of item keys")
                else:
                    seen_pool_keys: set[str] = set()
                    for key_idx, pool_key in enumerate(pool_keys):
                        if not isinstance(pool_key, str) or not pool_key.strip():
                            result.add(file, f"{pool_path}.item_keys[{key_idx}]", "expected a non-empty string")
                        elif pool_key in seen_pool_keys:
                            result.add(file, f"{pool_path}.item_keys[{key_idx}]", f"duplicate item_key '{pool_key}'")
                        else:
                            seen_pool_keys.add(pool_key)

    return result


# ---------------------------------------------------------------------------
# Schema: building_templates.yaml
# ---------------------------------------------------------------------------

VALID_BUILDING_CATEGORIES = {"resource", "storage", "production", "personnel", "special", "city_defense"}
VALID_BUILDING_RESOURCE_TYPES = {"grain", "silver"}


def validate_building_templates(data: dict, *, file: str = "building_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    buildings = data.get("buildings")
    if buildings is None:
        result.add(file, "<root>", "missing required key 'buildings'")
        return result

    if not isinstance(buildings, list):
        result.add(file, "buildings", "expected a list")
        return result

    _check_unique_keys(buildings, "key", result=result, file=file, context="buildings")

    for idx, bld in enumerate(buildings):
        path = f"buildings[{idx}]"
        if not isinstance(bld, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            bld,
            ["key", "name", "category", "resource_type"],
            result=result,
            file=file,
            path=path,
        )

        category = bld.get("category")
        if category is not None:
            _check_in(category, VALID_BUILDING_CATEGORIES, result=result, file=file, path=path, field_name="category")

        resource_type = bld.get("resource_type")
        if resource_type is not None:
            _check_in(
                resource_type,
                VALID_BUILDING_RESOURCE_TYPES,
                result=result,
                file=file,
                path=path,
                field_name="resource_type",
            )

        for num_field in ("base_rate_per_hour", "base_upgrade_time"):
            val = bld.get(num_field)
            if val is not None:
                _check_type(val, (int, float), result=result, file=file, path=path, field_name=num_field)
                _check_positive(val, result=result, file=file, path=path, field_name=num_field)

        for float_field in ("rate_growth", "rate_curve", "time_growth", "cost_growth", "time_curve", "cost_curve"):
            val = bld.get(float_field)
            if val is not None:
                _check_type(val, (int, float), result=result, file=file, path=path, field_name=float_field)
                _check_positive(val, result=result, file=file, path=path, field_name=float_field)
                if (
                    float_field in {"rate_curve", "time_curve", "cost_curve"}
                    and isinstance(val, (int, float))
                    and val < 1
                ):
                    result.add(file, f"{path}.{float_field}", "must be greater than or equal to 1")

        upgrade_time_budget = bld.get("upgrade_time_budget")
        if upgrade_time_budget is not None:
            _check_type(
                upgrade_time_budget,
                (int, float),
                result=result,
                file=file,
                path=path,
                field_name="upgrade_time_budget",
            )
            _check_positive(
                upgrade_time_budget,
                result=result,
                file=file,
                path=path,
                field_name="upgrade_time_budget",
                allow_zero=False,
            )

        base_cost = bld.get("base_cost")
        if base_cost is not None:
            if not isinstance(base_cost, dict):
                result.add(file, path, "field 'base_cost' expected a mapping")
            else:
                for cost_key, cost_val in base_cost.items():
                    if not isinstance(cost_val, (int, float)):
                        result.add(
                            file, f"{path}.base_cost.{cost_key}", f"expected number, got {type(cost_val).__name__}"
                        )

        upgrade_cost_budget = bld.get("upgrade_cost_budget")
        if upgrade_cost_budget is not None:
            if not isinstance(upgrade_cost_budget, dict):
                result.add(file, path, "field 'upgrade_cost_budget' expected a mapping")
            else:
                for cost_key, cost_val in upgrade_cost_budget.items():
                    budget_path = f"{path}.upgrade_cost_budget.{cost_key}"
                    if not isinstance(cost_val, (int, float)):
                        result.add(
                            file,
                            budget_path,
                            f"expected number, got {type(cost_val).__name__}",
                        )
                        continue
                    _check_positive(
                        cost_val,
                        result=result,
                        file=file,
                        path=budget_path,
                        field_name=str(cost_key),
                        allow_zero=False,
                    )

    # Validate categories section if present
    categories = data.get("categories")
    if categories is not None:
        if not isinstance(categories, list):
            result.add(file, "categories", "expected a list")
        else:
            for idx, cat in enumerate(categories):
                cat_path = f"categories[{idx}]"
                if not isinstance(cat, dict):
                    result.add(file, cat_path, "expected a mapping")
                    continue
                _check_required_fields(cat, ["key", "name"], result=result, file=file, path=cat_path)

    return result


# ---------------------------------------------------------------------------
# Schema: guest_templates.yaml
# ---------------------------------------------------------------------------

VALID_GUEST_RARITIES = set(RARITY_ORDER)
VALID_GUEST_ARCHETYPES = {"military", "civil"}


def validate_guest_templates(data: dict, *, file: str = "guest_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    # Validate pools
    pools = data.get("pools")
    if pools is not None:
        if not isinstance(pools, list):
            result.add(file, "pools", "expected a list")
        else:
            _check_unique_keys(pools, "key", result=result, file=file, context="pools")
            for idx, pool in enumerate(pools):
                path = f"pools[{idx}]"
                if not isinstance(pool, dict):
                    result.add(file, path, "expected a mapping")
                    continue
                _check_required_fields(pool, ["key", "name"], result=result, file=file, path=path)

                cost = pool.get("cost")
                if cost is not None and not isinstance(cost, dict):
                    result.add(file, path, "field 'cost' expected a mapping")

                cooldown = pool.get("cooldown_seconds")
                if cooldown is not None:
                    _check_type(cooldown, int, result=result, file=file, path=path, field_name="cooldown_seconds")
                    _check_positive(cooldown, result=result, file=file, path=path, field_name="cooldown_seconds")

                draw_count = pool.get("draw_count")
                if draw_count is not None:
                    _check_type(draw_count, int, result=result, file=file, path=path, field_name="draw_count")
                    _check_positive(
                        draw_count, result=result, file=file, path=path, field_name="draw_count", allow_zero=False
                    )

    # Validate attribute_profiles
    profiles = data.get("attribute_profiles")
    if profiles is not None:
        if not isinstance(profiles, dict):
            result.add(file, "attribute_profiles", "expected a mapping")
        else:
            for rarity, archetypes in profiles.items():
                profile_path = f"attribute_profiles.{rarity}"
                if rarity not in VALID_GUEST_RARITIES:
                    result.add(file, profile_path, f"unknown rarity '{rarity}'")
                if not isinstance(archetypes, dict):
                    result.add(file, profile_path, "expected a mapping of archetypes")
                    continue
                for archetype, stats in archetypes.items():
                    arch_path = f"{profile_path}.{archetype}"
                    if archetype not in VALID_GUEST_ARCHETYPES:
                        result.add(file, arch_path, f"unknown archetype '{archetype}'")
                    if not isinstance(stats, dict):
                        result.add(file, arch_path, "expected a mapping of stat values")

    return result


# ---------------------------------------------------------------------------
# Schema: troop_templates.yaml
# ---------------------------------------------------------------------------


def validate_troop_templates(data: dict, *, file: str = "troop_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    troops = data.get("troops")
    if troops is None:
        result.add(file, "<root>", "missing required key 'troops'")
        return result

    if not isinstance(troops, list):
        result.add(file, "troops", "expected a list")
        return result

    _check_unique_keys(troops, "key", result=result, file=file, context="troops")

    for idx, troop in enumerate(troops):
        path = f"troops[{idx}]"
        if not isinstance(troop, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(troop, ["key", "name"], result=result, file=file, path=path)

        for int_field in ("base_attack", "base_defense", "base_hp", "speed_bonus", "priority", "default_count"):
            val = troop.get(int_field)
            if val is not None:
                _check_type(val, (int, float), result=result, file=file, path=path, field_name=int_field)

        recruit = troop.get("recruit")
        if recruit is not None:
            if not isinstance(recruit, dict):
                result.add(file, path, "field 'recruit' expected a mapping")
            else:
                equipment = recruit.get("equipment")
                if equipment is not None and not isinstance(equipment, list):
                    result.add(file, f"{path}.recruit", "field 'equipment' expected a list")

                for recruit_int in ("tech_level", "retainer_cost", "base_duration"):
                    val = recruit.get(recruit_int)
                    if val is not None:
                        _check_type(val, int, result=result, file=file, path=f"{path}.recruit", field_name=recruit_int)

                guild_only = recruit.get("guild_only")
                if guild_only is not None:
                    _check_type(
                        guild_only,
                        bool,
                        result=result,
                        file=file,
                        path=f"{path}.recruit",
                        field_name="guild_only",
                    )
                guild_tech_key = recruit.get("guild_tech_key")
                if guild_tech_key is not None:
                    _check_type(
                        guild_tech_key,
                        str,
                        result=result,
                        file=file,
                        path=f"{path}.recruit",
                        field_name="guild_tech_key",
                    )
                max_quantity_per_level = recruit.get("max_quantity_per_level")
                if max_quantity_per_level is not None:
                    if isinstance(max_quantity_per_level, bool):
                        result.add(
                            file,
                            f"{path}.recruit",
                            "field 'max_quantity_per_level' expected int, got bool",
                        )
                    else:
                        _check_type(
                            max_quantity_per_level,
                            int,
                            result=result,
                            file=file,
                            path=f"{path}.recruit",
                            field_name="max_quantity_per_level",
                        )
                        _check_positive(
                            max_quantity_per_level,
                            result=result,
                            file=file,
                            path=f"{path}.recruit",
                            field_name="max_quantity_per_level",
                            allow_zero=False,
                        )

    return result


# ---------------------------------------------------------------------------
# Schema: mission_templates.yaml
# ---------------------------------------------------------------------------


def _validate_mission_drop_count(value, *, result: ValidationResult, file: str, path: str) -> None:
    if isinstance(value, bool):
        result.add(file, path, "expected a non-negative integer or min/max mapping")
        return
    if isinstance(value, int):
        if value < 0:
            result.add(file, path, "expected a non-negative integer")
        return
    if not isinstance(value, dict):
        result.add(file, path, "expected a non-negative integer or min/max mapping")
        return

    allowed_keys = {"min", "max", "minimum", "maximum"}
    for key in value.keys() - allowed_keys:
        result.add(file, f"{path}.{key}", "unknown quantity bound")
    minimum_keys = value.keys() & {"min", "minimum"}
    maximum_keys = value.keys() & {"max", "maximum"}
    if len(minimum_keys) != 1 or len(maximum_keys) != 1:
        result.add(file, path, "expected exactly one minimum and one maximum bound")
        return

    minimum_key = next(iter(minimum_keys))
    maximum_key = next(iter(maximum_keys))
    minimum = value[minimum_key]
    maximum = value[maximum_key]
    for key, bound in ((minimum_key, minimum), (maximum_key, maximum)):
        if isinstance(bound, bool) or not isinstance(bound, int) or bound < 0:
            result.add(file, f"{path}.{key}", "expected a non-negative integer")
    if (
        not isinstance(minimum, bool)
        and isinstance(minimum, int)
        and minimum >= 0
        and not isinstance(maximum, bool)
        and isinstance(maximum, int)
        and maximum >= 0
        and minimum > maximum
    ):
        result.add(file, path, "minimum must not exceed maximum")


def validate_mission_templates(
    data: dict,
    *,
    file: str = "mission_templates.yaml",
    item_keys: set[str] | None = None,
    item_rarities: dict[str, str] | None = None,
    troop_keys: set[str] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    missions = data.get("missions")
    if missions is None:
        result.add(file, "<root>", "missing required key 'missions'")
        return result

    if not isinstance(missions, list):
        result.add(file, "missions", "expected a list")
        return result

    _check_unique_keys(missions, "key", result=result, file=file, context="missions")

    for idx, mission in enumerate(missions):
        path = f"missions[{idx}]"
        if not isinstance(mission, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(mission, ["key", "name"], result=result, file=file, path=path)

        daily_limit = mission.get("daily_limit")
        if daily_limit is not None:
            _check_type(daily_limit, int, result=result, file=file, path=path, field_name="daily_limit")
            _check_positive(
                daily_limit, result=result, file=file, path=path, field_name="daily_limit", allow_zero=False
            )

        mission_card_daily_limit = mission.get("mission_card_daily_limit")
        if mission_card_daily_limit is not None:
            _check_type(
                mission_card_daily_limit,
                int,
                result=result,
                file=file,
                path=path,
                field_name="mission_card_daily_limit",
            )
            _check_positive(
                mission_card_daily_limit,
                result=result,
                file=file,
                path=path,
                field_name="mission_card_daily_limit",
            )

        base_travel_time = mission.get("base_travel_time")
        if base_travel_time is not None:
            _check_type(
                base_travel_time, (int, float), result=result, file=file, path=path, field_name="base_travel_time"
            )
            _check_positive(base_travel_time, result=result, file=file, path=path, field_name="base_travel_time")

        display_order = mission.get("display_order")
        if display_order is not None:
            _check_type(display_order, int, result=result, file=file, path=path, field_name="display_order")
            _check_positive(
                display_order, result=result, file=file, path=path, field_name="display_order", allow_zero=False
            )

        available_weekdays = mission.get("available_weekdays")
        if available_weekdays is not None:
            if not isinstance(available_weekdays, list):
                result.add(file, path, "field 'available_weekdays' expected a list")
            else:
                for weekday_idx, weekday in enumerate(available_weekdays):
                    weekday_path = f"{path}.available_weekdays[{weekday_idx}]"
                    if isinstance(weekday, bool) or not isinstance(weekday, int):
                        result.add(file, weekday_path, f"expected int, got {type(weekday).__name__}")
                    elif not 1 <= weekday <= 7:
                        result.add(file, weekday_path, "must be between 1 and 7")

        # Validate enemy_guests
        enemy_guests = mission.get("enemy_guests")
        if enemy_guests is not None:
            if not isinstance(enemy_guests, list):
                result.add(file, path, "field 'enemy_guests' expected a list")
            else:
                for gi, guest in enumerate(enemy_guests):
                    guest_path = f"{path}.enemy_guests[{gi}]"
                    if isinstance(guest, str):
                        pass  # simple string reference
                    elif isinstance(guest, dict):
                        if "key" not in guest:
                            result.add(file, guest_path, "missing required field 'key'")
                    else:
                        result.add(file, guest_path, f"expected string or mapping, got {type(guest).__name__}")

        # Validate enemy_troops with referential integrity
        enemy_troops = mission.get("enemy_troops")
        if enemy_troops is not None:
            if not isinstance(enemy_troops, dict):
                result.add(file, path, "field 'enemy_troops' expected a mapping")
            elif troop_keys is not None:
                for troop_key, count in enemy_troops.items():
                    if troop_key not in troop_keys:
                        result.add(
                            file,
                            f"{path}.enemy_troops",
                            f"troop key '{troop_key}' not found in troop_templates.yaml",
                        )
                    if isinstance(count, bool) or not isinstance(count, (int, float)) or count < 0:
                        result.add(
                            file,
                            f"{path}.enemy_troops.{troop_key}",
                            f"expected a non-negative number, got {count!r}",
                        )

        # 战前兵力展示覆盖仅用于情报，不参与真实兵力结算。
        enemy_troops_display = mission.get("enemy_troops_display")
        if enemy_troops_display is not None:
            display_path = f"{path}.enemy_troops_display"
            if not isinstance(enemy_troops_display, dict):
                result.add(file, display_path, "expected a mapping")
            else:
                for troop_key, count in enemy_troops_display.items():
                    if not isinstance(troop_key, str) or not troop_key.strip():
                        result.add(file, display_path, "expected a non-empty troop key")
                    elif troop_keys is not None and troop_key not in troop_keys:
                        result.add(file, display_path, f"troop key '{troop_key}' not found in troop_templates.yaml")
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        result.add(file, f"{display_path}.{troop_key}", "expected a non-negative integer")

        # Validate enemy_technology
        enemy_tech = mission.get("enemy_technology")
        if enemy_tech is not None:
            if not isinstance(enemy_tech, dict):
                result.add(file, path, "field 'enemy_technology' expected a mapping")
            else:
                level = enemy_tech.get("level")
                if level is not None:
                    _check_type(
                        level, int, result=result, file=file, path=f"{path}.enemy_technology", field_name="level"
                    )

                guest_level = enemy_tech.get("guest_level")
                if guest_level is not None:
                    _check_type(
                        guest_level,
                        int,
                        result=result,
                        file=file,
                        path=f"{path}.enemy_technology",
                        field_name="guest_level",
                    )

                guest_bonus = enemy_tech.get("guest_bonus")
                if guest_bonus is not None:
                    _check_type(
                        guest_bonus,
                        (int, float),
                        result=result,
                        file=file,
                        path=f"{path}.enemy_technology",
                        field_name="guest_bonus",
                    )

        # Validate drop_table referential integrity
        drop_table = mission.get("drop_table")
        if drop_table is not None:
            if not isinstance(drop_table, dict):
                result.add(file, path, "field 'drop_table' expected a mapping")
            elif item_keys is not None:
                # These keys are mission rewards handled outside the item inventory.
                # 'guild_contribution' is consumed by personal guild mission settlement.
                # Entries whose value is a dict with 'choices' are virtual random-pick
                # entries -- the key is a label, not an item key.
                for drop_key, drop_val in drop_table.items():
                    if drop_key in {"silver", "guild_contribution"}:
                        continue
                    is_random_choice = isinstance(drop_val, dict) and "choices" in drop_val
                    if is_random_choice:
                        choices = drop_val["choices"]
                        if not isinstance(choices, list):
                            result.add(file, f"{path}.drop_table.{drop_key}.choices", "expected a list")
                            continue
                        if drop_key.startswith("blueprint_") and len(choices) > 4:
                            result.add(
                                file,
                                f"{path}.drop_table.{drop_key}.choices",
                                "blueprint pool supports at most 4 choices",
                            )
                        blueprint_rarities: set[str] = set()
                        # Validate the individual choices instead
                        for choice in choices:
                            if isinstance(choice, str) and choice not in item_keys:
                                result.add(
                                    file,
                                    f"{path}.drop_table.{drop_key}.choices",
                                    f"choice item key '{choice}' not found in item_templates.yaml",
                                )
                            if drop_key.startswith("blueprint_"):
                                if not isinstance(choice, str) or not choice.startswith("blueprint_"):
                                    result.add(
                                        file,
                                        f"{path}.drop_table.{drop_key}.choices",
                                        "blueprint pool choices must be blueprint item keys",
                                    )
                                elif item_rarities is not None and choice in item_rarities:
                                    blueprint_rarities.add(item_rarities[choice])
                        if drop_key.startswith("blueprint_") and len(blueprint_rarities) > 1:
                            result.add(
                                file,
                                f"{path}.drop_table.{drop_key}.choices",
                                "blueprint pool choices must have one rarity",
                            )
                        continue

                    if isinstance(drop_val, dict):
                        chance_key = "chance" if "chance" in drop_val else "probability"
                        if chance_key in drop_val:
                            chance = drop_val[chance_key]
                            if (
                                isinstance(chance, bool)
                                or not isinstance(chance, (int, float))
                                or not math.isfinite(chance)
                                or chance < 0
                                or chance > 1
                            ):
                                result.add(
                                    file,
                                    f"{path}.drop_table.{drop_key}.{chance_key}",
                                    "expected a number between 0 and 1",
                                )
                        count_key = next(
                            (key for key in ("count", "quantity", "amount") if key in drop_val),
                            None,
                        )
                        if count_key is not None:
                            _validate_mission_drop_count(
                                drop_val[count_key],
                                result=result,
                                file=file,
                                path=f"{path}.drop_table.{drop_key}.{count_key}",
                            )

                    if drop_key not in item_keys:
                        result.add(
                            file,
                            f"{path}.drop_table",
                            f"item key '{drop_key}' not found in item_templates.yaml",
                        )

        entry_cost = mission.get("entry_cost")
        if entry_cost is not None:
            if not isinstance(entry_cost, dict):
                result.add(file, path, "field 'entry_cost' expected a mapping")
            else:
                for item_key, amount in entry_cost.items():
                    if item_keys is not None and item_key not in item_keys:
                        result.add(
                            file,
                            f"{path}.entry_cost",
                            f"entry cost item key '{item_key}' not found in item_templates.yaml",
                        )
                    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                        result.add(
                            file,
                            f"{path}.entry_cost.{item_key}",
                            f"expected a positive integer, got {amount!r}",
                        )

    return result


def validate_guild_mission_templates(data: dict, *, file: str = "guild_mission_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    missions = data.get("missions")
    if missions is None:
        result.add(file, "<root>", "missing required key 'missions'")
        return result

    if not isinstance(missions, list):
        result.add(file, "missions", "expected a list")
        return result

    _check_unique_keys(missions, "key", result=result, file=file, context="missions")

    for idx, mission in enumerate(missions):
        path = f"missions[{idx}]"
        if not isinstance(mission, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(mission, ["key", "name"], result=result, file=file, path=path)

        for field_name in ("description", "difficulty", "task_type"):
            value = mission.get(field_name)
            if value is None:
                continue
            _check_type(value, str, result=result, file=file, path=path, field_name=field_name)

        for field_name in ("base_duration_seconds", "recommended_guest_count", "weekly_limit"):
            value = mission.get(field_name)
            if value is None:
                continue
            _check_type(value, int, result=result, file=file, path=path, field_name=field_name)
            _check_positive(value, result=result, file=file, path=path, field_name=field_name, allow_zero=False)

        ruby_reward = mission.get("ruby_reward")
        if ruby_reward is not None:
            _check_type(ruby_reward, int, result=result, file=file, path=path, field_name="ruby_reward")
            _check_positive(ruby_reward, result=result, file=file, path=path, field_name="ruby_reward")

        sort_weight = mission.get("sort_weight")
        if sort_weight is not None:
            _check_type(sort_weight, int, result=result, file=file, path=path, field_name="sort_weight")

        for bool_field in ("allow_troops", "is_active"):
            value = mission.get(bool_field)
            if value is None:
                continue
            _check_type(value, bool, result=result, file=file, path=path, field_name=bool_field)

        enemy_guests = mission.get("enemy_guests")
        if enemy_guests is not None and not isinstance(enemy_guests, list):
            result.add(file, f"{path}.enemy_guests", "expected a list")

        enemy_troops = mission.get("enemy_troops")
        if enemy_troops is not None and not isinstance(enemy_troops, dict):
            result.add(file, f"{path}.enemy_troops", "expected a mapping")

        enemy_technology = mission.get("enemy_technology")
        if enemy_technology is not None and not isinstance(enemy_technology, dict):
            result.add(file, f"{path}.enemy_technology", "expected a mapping")

    return result
