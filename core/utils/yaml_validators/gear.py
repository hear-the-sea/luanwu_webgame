"""Validators for forge equipment, shops, blueprints, decompose, and smithy YAML configs."""

from __future__ import annotations

from .base import ValidationResult, _check_in, _check_positive, _check_required_fields, _check_type, _check_unique_keys

# ---------------------------------------------------------------------------
# Schema: forge_equipment.yaml
# ---------------------------------------------------------------------------

VALID_FORGE_CATEGORIES = {"helmet", "armor", "shoes", "sword", "dao", "spear", "bow", "whip"}


def validate_forge_equipment(
    data: dict,
    *,
    file: str = "forge_equipment.yaml",
    item_keys: set[str] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    equipment = data.get("equipment")
    if equipment is None:
        result.add(file, "<root>", "missing required key 'equipment'")
        return result

    if not isinstance(equipment, dict):
        result.add(file, "equipment", "expected a mapping")
        return result

    for equip_key, config in equipment.items():
        path = f"equipment.{equip_key}"
        if not isinstance(config, dict):
            result.add(file, path, "expected a mapping")
            continue

        # Check referential integrity with item_templates
        if item_keys is not None and equip_key not in item_keys:
            result.add(file, path, f"equipment key '{equip_key}' not found in item_templates.yaml")

        category = config.get("category")
        if category is not None:
            _check_in(category, VALID_FORGE_CATEGORIES, result=result, file=file, path=path, field_name="category")

        materials = config.get("materials")
        if materials is not None:
            if not isinstance(materials, dict):
                result.add(file, path, "field 'materials' expected a mapping")

        base_duration = config.get("base_duration")
        if base_duration is not None:
            _check_type(base_duration, int, result=result, file=file, path=path, field_name="base_duration")
            _check_positive(
                base_duration, result=result, file=file, path=path, field_name="base_duration", allow_zero=False
            )

        required_forging = config.get("required_forging")
        if required_forging is not None:
            _check_type(required_forging, int, result=result, file=file, path=path, field_name="required_forging")
            _check_positive(
                required_forging, result=result, file=file, path=path, field_name="required_forging", allow_zero=False
            )

    return result


# ---------------------------------------------------------------------------
# Schema: shop_items.yaml
# ---------------------------------------------------------------------------


def validate_shop_items(
    data: dict,
    *,
    file: str = "shop_items.yaml",
    item_keys: set[str] | None = None,
) -> ValidationResult:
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

    _check_unique_keys(items, "item_key", result=result, file=file, context="items")

    for idx, entry in enumerate(items):
        path = f"items[{idx}]"
        if not isinstance(entry, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(entry, ["item_key"], result=result, file=file, path=path)

        item_key = entry.get("item_key")
        if item_key is not None and item_keys is not None:
            if item_key not in item_keys:
                result.add(file, path, f"item_key '{item_key}' not found in item_templates.yaml")

        stock = entry.get("stock")
        if stock is not None:
            _check_type(stock, int, result=result, file=file, path=path, field_name="stock")

        price = entry.get("price")
        if price is not None:
            _check_type(price, int, result=result, file=file, path=path, field_name="price")

        buy_price = entry.get("buy_price")
        if buy_price is not None:
            _check_type(buy_price, int, result=result, file=file, path=path, field_name="buy_price")

        daily_refresh = entry.get("daily_refresh")
        if daily_refresh is not None:
            _check_type(daily_refresh, bool, result=result, file=file, path=path, field_name="daily_refresh")

        daily_limit = entry.get("daily_limit")
        if daily_limit is not None:
            if _check_type(daily_limit, int, result=result, file=file, path=path, field_name="daily_limit"):
                _check_positive(
                    daily_limit,
                    result=result,
                    file=file,
                    path=path,
                    field_name="daily_limit",
                    allow_zero=False,
                )

    return result


# ---------------------------------------------------------------------------
# Schema: luanwu_shop.yaml
# ---------------------------------------------------------------------------


VALID_LUANWU_SHOP_REWARD_TYPES = {"item", "random_device_blueprint"}


def _check_luanwu_positive_int(
    value: object,
    *,
    result: ValidationResult,
    file: str,
    path: str,
    field_name: str,
) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        result.add(file, path, f"field '{field_name}' expected int, got {type(value).__name__}")
        return False
    return _check_positive(value, result=result, file=file, path=path, field_name=field_name, allow_zero=False)


def validate_luanwu_shop(
    data: dict,
    *,
    file: str = "luanwu_shop.yaml",
    item_keys: set[str] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    currency_item_key = data.get("currency_item_key")
    if currency_item_key is None:
        result.add(file, "<root>", "missing required key 'currency_item_key'")
    elif _check_type(currency_item_key, str, result=result, file=file, path="<root>", field_name="currency_item_key"):
        if not currency_item_key.strip():
            result.add(file, "<root>", "field 'currency_item_key' must not be empty")
        if item_keys is not None and currency_item_key not in item_keys:
            result.add(
                file,
                "<root>",
                f"currency_item_key '{currency_item_key}' not found in item_templates.yaml",
            )

    items = data.get("items")
    if items is None:
        result.add(file, "<root>", "missing required key 'items'")
        return result
    if not isinstance(items, list):
        result.add(file, "items", "expected a list")
        return result

    _check_unique_keys(items, "key", result=result, file=file, context="items")

    for index, entry in enumerate(items):
        path = f"items[{index}]"
        if not isinstance(entry, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            entry,
            ["key", "price", "reward_type"],
            result=result,
            file=file,
            path=path,
        )

        for field_name in ("key", "reward_type"):
            value = entry.get(field_name)
            if value is not None and _check_type(
                value,
                str,
                result=result,
                file=file,
                path=path,
                field_name=field_name,
            ):
                if not value.strip():
                    result.add(file, path, f"field '{field_name}' must not be empty")

        for field_name in ("name", "description"):
            value = entry.get(field_name)
            if value is not None:
                if _check_type(value, str, result=result, file=file, path=path, field_name=field_name):
                    if not value.strip():
                        result.add(file, path, f"field '{field_name}' must not be empty")

        price = entry.get("price")
        if price is not None:
            _check_luanwu_positive_int(
                price,
                result=result,
                file=file,
                path=path,
                field_name="price",
            )

        reward_type = entry.get("reward_type")
        reward_type_valid = (
            _check_in(
                reward_type,
                VALID_LUANWU_SHOP_REWARD_TYPES,
                result=result,
                file=file,
                path=path,
                field_name="reward_type",
            )
            if isinstance(reward_type, str)
            else False
        )

        item_key = entry.get("item_key")
        if reward_type == "item":
            if item_key is None:
                result.add(file, path, "missing required field 'item_key' for item reward")
            elif _check_type(item_key, str, result=result, file=file, path=path, field_name="item_key"):
                if not item_key.strip():
                    result.add(file, path, "field 'item_key' must not be empty")
                if item_keys is not None and item_key not in item_keys:
                    result.add(file, path, f"item_key '{item_key}' not found in item_templates.yaml")
            if entry.get("name") is not None:
                result.add(file, path, "name must be omitted for item reward; use ItemTemplate.name")
            if entry.get("description") is not None:
                result.add(file, path, "description must be omitted for item reward; use ItemTemplate.description")
        elif reward_type == "random_device_blueprint" and item_key is not None:
            result.add(file, path, "item_key must be omitted for random_device_blueprint reward")
        elif not reward_type_valid and item_key is not None:
            _check_type(item_key, str, result=result, file=file, path=path, field_name="item_key")

        if reward_type == "random_device_blueprint":
            if entry.get("name") is None:
                result.add(file, path, "missing required field 'name' for random_device_blueprint reward")
            if entry.get("description") is None:
                result.add(file, path, "missing required field 'description' for random_device_blueprint reward")

        reward_quantity = entry.get("reward_quantity")
        if reward_type == "item" and reward_quantity is None:
            result.add(file, path, "missing required field 'reward_quantity' for item reward")
        elif reward_type == "random_device_blueprint" and reward_quantity is not None:
            result.add(file, path, "reward_quantity must be omitted for random_device_blueprint reward")
        elif reward_quantity is not None:
            _check_luanwu_positive_int(
                reward_quantity,
                result=result,
                file=file,
                path=path,
                field_name="reward_quantity",
            )

        shop_description = entry.get("shop_description")
        if shop_description is not None:
            if (
                _check_type(
                    shop_description,
                    str,
                    result=result,
                    file=file,
                    path=path,
                    field_name="shop_description",
                )
                and not shop_description.strip()
            ):
                result.add(file, path, "field 'shop_description' must not be empty")

        daily_limit = entry.get("daily_limit")
        if daily_limit is not None:
            _check_luanwu_positive_int(
                daily_limit,
                result=result,
                file=file,
                path=path,
                field_name="daily_limit",
            )

    return result


# ---------------------------------------------------------------------------
# Schema: forge_blueprints.yaml
# ---------------------------------------------------------------------------


def validate_forge_blueprints(
    data: dict,
    *,
    file: str = "forge_blueprints.yaml",
    item_keys: set[str] | None = None,
    item_metadata: dict[str, tuple[str, str, bool]] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    recipes = data.get("recipes")
    if recipes is None:
        result.add(file, "<root>", "missing required key 'recipes'")
        return result

    if not isinstance(recipes, list):
        result.add(file, "recipes", "expected a list")
        return result

    _check_unique_keys(recipes, "blueprint_key", result=result, file=file, context="recipes")

    recipe_blueprint_keys: set[str] = set()
    for idx, recipe in enumerate(recipes):
        path = f"recipes[{idx}]"
        if not isinstance(recipe, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            recipe,
            ["blueprint_key", "result_item_key", "required_forging", "quantity_out"],
            result=result,
            file=file,
            path=path,
        )

        blueprint_key = recipe.get("blueprint_key")
        if isinstance(blueprint_key, str):
            recipe_blueprint_keys.add(blueprint_key)
            if not blueprint_key.startswith("blueprint_"):
                result.add(file, path, "blueprint_key must start with 'blueprint_'")
        if blueprint_key is not None and item_keys is not None:
            if blueprint_key not in item_keys:
                result.add(file, path, f"blueprint_key '{blueprint_key}' not found in item_templates.yaml")

        result_item_key = recipe.get("result_item_key")
        if isinstance(result_item_key, str) and not result_item_key.startswith("equip_"):
            result.add(file, path, "result_item_key must start with 'equip_'")
        if result_item_key is not None and item_keys is not None:
            if result_item_key not in item_keys:
                result.add(file, path, f"result_item_key '{result_item_key}' not found in item_templates.yaml")

        blueprint_metadata = (
            item_metadata.get(blueprint_key) if item_metadata is not None and isinstance(blueprint_key, str) else None
        )
        result_metadata = (
            item_metadata.get(result_item_key)
            if item_metadata is not None and isinstance(result_item_key, str)
            else None
        )
        if blueprint_metadata is not None and blueprint_metadata[0] != "tool":
            result.add(file, path, "blueprint_key must reference a tool ItemTemplate")
        if blueprint_metadata is not None and not blueprint_metadata[2]:
            result.add(file, path, "blueprint_key must reference a tradeable ItemTemplate")
        if result_metadata is not None and not result_metadata[0].startswith("equip_"):
            result.add(file, path, "result_item_key must reference an equip_ ItemTemplate")
        if blueprint_metadata is not None and result_metadata is not None:
            if blueprint_metadata[1] != result_metadata[1]:
                result.add(file, path, "blueprint rarity must match result_item_key rarity")

        required_forging = recipe.get("required_forging")
        if required_forging is not None:
            _check_type(required_forging, int, result=result, file=file, path=path, field_name="required_forging")
            _check_positive(
                required_forging, result=result, file=file, path=path, field_name="required_forging", allow_zero=False
            )

        quantity_out = recipe.get("quantity_out")
        if quantity_out is not None:
            _check_type(quantity_out, int, result=result, file=file, path=path, field_name="quantity_out")
            _check_positive(
                quantity_out, result=result, file=file, path=path, field_name="quantity_out", allow_zero=False
            )

        costs = recipe.get("costs")
        if costs is not None and not isinstance(costs, dict):
            result.add(file, path, "field 'costs' expected a mapping")

    if item_metadata is not None:
        for blueprint_key in sorted(key for key in item_metadata if key.startswith("blueprint_")):
            if blueprint_key not in recipe_blueprint_keys:
                result.add(file, "recipes", f"blueprint ItemTemplate '{blueprint_key}' missing forge recipe")

    return result


# ---------------------------------------------------------------------------
# Schema: forge_decompose.yaml
# ---------------------------------------------------------------------------

VALID_DECOMPOSE_RARITIES = {"green", "blue", "purple", "orange"}


def validate_forge_decompose(data: dict, *, file: str = "forge_decompose.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    supported_rarities = data.get("supported_rarities")
    if supported_rarities is None:
        result.add(file, "<root>", "missing required key 'supported_rarities'")
    elif not isinstance(supported_rarities, list):
        result.add(file, "supported_rarities", "expected a list")
    else:
        for rarity in supported_rarities:
            if rarity not in VALID_DECOMPOSE_RARITIES:
                result.add(file, "supported_rarities", f"unknown rarity '{rarity}'")

    # Validate base_materials per rarity
    base_materials = data.get("base_materials")
    if base_materials is not None:
        if not isinstance(base_materials, dict):
            result.add(file, "base_materials", "expected a mapping")
        else:
            for rarity, materials in base_materials.items():
                rarity_path = f"base_materials.{rarity}"
                if rarity not in VALID_DECOMPOSE_RARITIES:
                    result.add(file, rarity_path, f"unknown rarity '{rarity}'")
                if not isinstance(materials, dict):
                    result.add(file, rarity_path, "expected a mapping of material ranges")
                    continue
                for mat_key, mat_range in materials.items():
                    mat_path = f"{rarity_path}.{mat_key}"
                    if not isinstance(mat_range, list) or len(mat_range) != 2:
                        result.add(file, mat_path, "expected a list of [min, max]")
                        continue
                    for i, bound in enumerate(mat_range):
                        if not isinstance(bound, (int, float)) or bound < 0:
                            result.add(file, mat_path, f"bound[{i}] must be a non-negative number, got {bound!r}")

    # Validate chance_rewards per rarity
    chance_rewards = data.get("chance_rewards")
    if chance_rewards is not None:
        if not isinstance(chance_rewards, dict):
            result.add(file, "chance_rewards", "expected a mapping")
        else:
            for rarity, rewards in chance_rewards.items():
                rarity_path = f"chance_rewards.{rarity}"
                if rarity not in VALID_DECOMPOSE_RARITIES:
                    result.add(file, rarity_path, f"unknown rarity '{rarity}'")
                if not isinstance(rewards, dict):
                    result.add(file, rarity_path, "expected a mapping of chance values")
                    continue
                for reward_key, prob in rewards.items():
                    reward_path = f"{rarity_path}.{reward_key}"
                    if not isinstance(prob, (int, float)):
                        result.add(file, reward_path, f"expected a number, got {type(prob).__name__}")
                    elif not (0.0 <= prob <= 1.0):
                        result.add(file, reward_path, f"probability must be between 0 and 1, got {prob}")

    return result


# ---------------------------------------------------------------------------
# Schema: forge_reforge.yaml
# ---------------------------------------------------------------------------

VALID_REFORGE_RARITIES = {"green", "blue", "purple", "orange"}


def validate_forge_reforge(
    data: dict,
    *,
    item_keys: set[str] | None = None,
    file: str = "forge_reforge.yaml",
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    supported_rarities = data.get("supported_rarities")
    if supported_rarities is None:
        result.add(file, "<root>", "missing required key 'supported_rarities'")
    elif not isinstance(supported_rarities, list) or not supported_rarities:
        result.add(file, "supported_rarities", "expected a non-empty list")
    else:
        for rarity in supported_rarities:
            if rarity not in VALID_REFORGE_RARITIES:
                result.add(file, "supported_rarities", f"unknown rarity '{rarity}'")

    costs_by_rarity = data.get("costs_by_rarity")
    if costs_by_rarity is None:
        result.add(file, "<root>", "missing required key 'costs_by_rarity'")
    elif not isinstance(costs_by_rarity, dict):
        result.add(file, "costs_by_rarity", "expected a mapping")
    else:
        for rarity, costs in costs_by_rarity.items():
            rarity_path = f"costs_by_rarity.{rarity}"
            if rarity not in VALID_REFORGE_RARITIES:
                result.add(file, rarity_path, f"unknown rarity '{rarity}'")
            if not isinstance(costs, dict) or not costs:
                result.add(file, rarity_path, "expected a non-empty mapping of material costs")
                continue
            for mat_key, amount in costs.items():
                mat_path = f"{rarity_path}.{mat_key}"
                if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                    result.add(file, mat_path, f"expected a positive integer, got {amount!r}")
                if item_keys is not None and mat_key not in item_keys:
                    result.add(file, mat_path, f"unknown item key '{mat_key}'")
        if isinstance(supported_rarities, list):
            for rarity in supported_rarities:
                if rarity in VALID_REFORGE_RARITIES and rarity not in costs_by_rarity:
                    result.add(file, f"costs_by_rarity.{rarity}", f"missing reforge costs for rarity '{rarity}'")

    rarity_labels = data.get("rarity_labels")
    if rarity_labels is not None:
        if not isinstance(rarity_labels, dict):
            result.add(file, "rarity_labels", "expected a mapping")
        else:
            for rarity, label in rarity_labels.items():
                if rarity not in VALID_REFORGE_RARITIES:
                    result.add(file, f"rarity_labels.{rarity}", f"unknown rarity '{rarity}'")
                elif not isinstance(label, str) or not label.strip():
                    result.add(file, f"rarity_labels.{rarity}", f"expected a non-empty string, got {label!r}")

    rarity_order = data.get("rarity_order")
    if rarity_order is not None:
        if not isinstance(rarity_order, dict):
            result.add(file, "rarity_order", "expected a mapping")
        else:
            for rarity, order in rarity_order.items():
                if rarity not in VALID_REFORGE_RARITIES:
                    result.add(file, f"rarity_order.{rarity}", f"unknown rarity '{rarity}'")
                elif isinstance(order, bool) or not isinstance(order, int):
                    result.add(file, f"rarity_order.{rarity}", f"expected an integer, got {order!r}")

    return result


# ---------------------------------------------------------------------------
# Schema: smithy_production.yaml
# ---------------------------------------------------------------------------

VALID_SMITHY_CATEGORIES = {"metal", "medicine"}


def validate_smithy_production(data: dict, *, file: str = "smithy_production.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    production = data.get("production")
    if production is None:
        result.add(file, "<root>", "missing required key 'production'")
        return result

    if not isinstance(production, dict):
        result.add(file, "production", "expected a mapping")
        return result

    for item_key, item_data in production.items():
        path = f"production.{item_key}"
        if not isinstance(item_data, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            item_data, ["cost_type", "cost_amount", "base_duration"], result=result, file=file, path=path
        )

        cost_amount = item_data.get("cost_amount")
        if cost_amount is not None:
            _check_type(cost_amount, (int, float), result=result, file=file, path=path, field_name="cost_amount")
            _check_positive(
                cost_amount, result=result, file=file, path=path, field_name="cost_amount", allow_zero=False
            )

        base_duration = item_data.get("base_duration")
        if base_duration is not None:
            _check_type(base_duration, int, result=result, file=file, path=path, field_name="base_duration")
            _check_positive(
                base_duration, result=result, file=file, path=path, field_name="base_duration", allow_zero=False
            )

        category = item_data.get("category")
        if category is not None:
            _check_in(category, VALID_SMITHY_CATEGORIES, result=result, file=file, path=path, field_name="category")

    return result
