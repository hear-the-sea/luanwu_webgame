"""Validators for arena, coop arena, trade, warehouse, auction, guild, and recruitment YAML configs."""

from __future__ import annotations

import math

from common.constants.resources import ResourceType
from core.game_data.arena_ring_rules import DEFAULT_RULES as RING_DEFAULT_RULES

from .base import ValidationResult, _check_positive, _check_required_fields, _check_type, _check_unique_keys

# ---------------------------------------------------------------------------
# Schema: arena_rules.yaml
# ---------------------------------------------------------------------------


def validate_arena_ring_rules(data: dict, *, file: str = "arena_ring_rules.yaml") -> ValidationResult:
    result = ValidationResult()
    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    for key, value in data.items():
        if key not in RING_DEFAULT_RULES:
            result.add(file, str(key), "unknown rule")
        elif isinstance(value, bool) or not isinstance(value, int):
            result.add(file, str(key), "expected an integer")
        elif value < (0 if key == "cooldown_seconds" else 1):
            result.add(file, str(key), "integer is below the runtime minimum")
    return result


def validate_arena_rules(data: dict, *, file: str = "arena_rules.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    for section in ("registration", "runtime", "rewards"):
        section_data = data.get(section)
        if section_data is None:
            result.add(file, "<root>", f"missing required section '{section}'")
        elif not isinstance(section_data, dict):
            result.add(file, section, "expected a mapping")

    reg = data.get("registration")
    if isinstance(reg, dict):
        for int_field in (
            "max_guests_per_entry",
            "registration_silver_cost",
            "daily_participation_limit",
            "tournament_player_limit",
        ):
            val = reg.get(int_field)
            if val is not None:
                _check_type(val, int, result=result, file=file, path="registration", field_name=int_field)
                _check_positive(
                    val, result=result, file=file, path="registration", field_name=int_field, allow_zero=False
                )

    runtime = data.get("runtime")
    if isinstance(runtime, dict):
        virtual_fill_wait = runtime.get("virtual_fill_wait_seconds")
        if virtual_fill_wait is not None:
            _check_type(
                virtual_fill_wait,
                int,
                result=result,
                file=file,
                path="runtime",
                field_name="virtual_fill_wait_seconds",
            )
            _check_positive(
                virtual_fill_wait,
                result=result,
                file=file,
                path="runtime",
                field_name="virtual_fill_wait_seconds",
                allow_zero=False,
            )

    rewards = data.get("rewards")
    if isinstance(rewards, dict):
        base_coins = rewards.get("base_participation_coins")
        if base_coins is not None:
            _check_type(
                base_coins, int, result=result, file=file, path="rewards", field_name="base_participation_coins"
            )
            _check_positive(base_coins, result=result, file=file, path="rewards", field_name="base_participation_coins")

        rank_bonus = rewards.get("rank_bonus_coins")
        if rank_bonus is not None:
            if not isinstance(rank_bonus, dict):
                result.add(file, "rewards.rank_bonus_coins", "expected a mapping")

    return result


def validate_arena_coop_rules(data: dict, *, file: str = "arena_coop_rules.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    for section in ("registration", "runtime", "contribution", "rewards", "rare_drop", "enemy"):
        section_data = data.get(section)
        if section_data is None:
            result.add(file, "<root>", f"missing required section '{section}'")
        elif not isinstance(section_data, dict):
            result.add(file, section, "expected a mapping")

    registration = data.get("registration")
    if isinstance(registration, dict):
        for field_name in (
            "player_limit",
            "guest_limit_per_entry",
            "daily_participation_limit",
            "prepare_duration_seconds",
            "registration_silver_cost",
            "recruiting_lock_timeout",
        ):
            value = registration.get(field_name)
            if value is None:
                continue
            _check_type(value, int, result=result, file=file, path="registration", field_name=field_name)
            _check_positive(
                value,
                result=result,
                file=file,
                path="registration",
                field_name=field_name,
                allow_zero=field_name == "registration_silver_cost",
            )
        recruiting_lock_key = registration.get("recruiting_lock_key")
        if recruiting_lock_key is not None:
            _check_type(
                recruiting_lock_key,
                str,
                result=result,
                file=file,
                path="registration",
                field_name="recruiting_lock_key",
            )

    runtime = data.get("runtime")
    if isinstance(runtime, dict):
        for field_name in ("virtual_fill_wait_seconds", "completed_retention_seconds"):
            value = runtime.get(field_name)
            if value is None:
                continue
            _check_type(value, int, result=result, file=file, path="runtime", field_name=field_name)
            _check_positive(
                value,
                result=result,
                file=file,
                path="runtime",
                field_name=field_name,
                allow_zero=field_name == "completed_retention_seconds",
            )

    contribution = data.get("contribution")
    if isinstance(contribution, dict):
        minimum_share_bps = contribution.get("minimum_share_bps")
        if minimum_share_bps is not None:
            _check_type(
                minimum_share_bps,
                int,
                result=result,
                file=file,
                path="contribution",
                field_name="minimum_share_bps",
            )
            _check_positive(
                minimum_share_bps,
                result=result,
                file=file,
                path="contribution",
                field_name="minimum_share_bps",
            )

    rewards = data.get("rewards")
    if isinstance(rewards, dict):
        for field_name in ("participation_coins", "clear_coins"):
            value = rewards.get(field_name)
            if value is None:
                continue
            _check_type(value, int, result=result, file=file, path="rewards", field_name=field_name)
            _check_positive(value, result=result, file=file, path="rewards", field_name=field_name)

        damage_tiers = rewards.get("damage_tiers")
        if damage_tiers is not None:
            if not isinstance(damage_tiers, list):
                result.add(file, "rewards.damage_tiers", "expected a list")
            else:
                for idx, row in enumerate(damage_tiers):
                    row_path = f"rewards.damage_tiers[{idx}]"
                    if not isinstance(row, dict):
                        result.add(file, row_path, "expected a mapping")
                        continue
                    _check_required_fields(
                        row,
                        ["min_share_bps", "coins"],
                        result=result,
                        file=file,
                        path=row_path,
                    )
                    for field_name in ("min_share_bps", "coins"):
                        value = row.get(field_name)
                        if value is None:
                            continue
                        _check_type(value, int, result=result, file=file, path=row_path, field_name=field_name)
                        _check_positive(value, result=result, file=file, path=row_path, field_name=field_name)

        rank_rewards = rewards.get("rank_rewards")
        if rank_rewards is not None and not isinstance(rank_rewards, dict):
            result.add(file, "rewards.rank_rewards", "expected a mapping")

    rare_drop = data.get("rare_drop")
    if isinstance(rare_drop, dict):
        for field_name in ("enabled", "requires_clear", "requires_minimum_contribution"):
            value = rare_drop.get(field_name)
            if value is None:
                continue
            _check_type(value, bool, result=result, file=file, path="rare_drop", field_name=field_name)
        item_key = rare_drop.get("item_key")
        if item_key is not None:
            _check_type(item_key, str, result=result, file=file, path="rare_drop", field_name="item_key")
        chance_bps = rare_drop.get("chance_bps")
        if chance_bps is not None:
            _check_type(chance_bps, int, result=result, file=file, path="rare_drop", field_name="chance_bps")
            _check_positive(chance_bps, result=result, file=file, path="rare_drop", field_name="chance_bps")

    enemy = data.get("enemy")
    if isinstance(enemy, dict):
        boss = enemy.get("boss")
        if boss is not None:
            if not isinstance(boss, dict):
                result.add(file, "enemy.boss", "expected a mapping")
            else:
                _check_required_fields(
                    boss,
                    ["template_key", "display_name"],
                    result=result,
                    file=file,
                    path="enemy.boss",
                )
        guards = enemy.get("guards")
        if guards is not None:
            if not isinstance(guards, list):
                result.add(file, "enemy.guards", "expected a list")
            else:
                for idx, guard in enumerate(guards):
                    guard_path = f"enemy.guards[{idx}]"
                    if not isinstance(guard, dict):
                        result.add(file, guard_path, "expected a mapping")
                        continue
                    _check_required_fields(
                        guard,
                        ["template_key", "display_name"],
                        result=result,
                        file=file,
                        path=guard_path,
                    )

    return result


# ---------------------------------------------------------------------------
# Schema: arena_rewards.yaml
# ---------------------------------------------------------------------------


def validate_arena_rewards(
    data: dict,
    *,
    file: str = "arena_rewards.yaml",
    item_keys: set[str] | None = None,
    forge_blueprint_rarities: set[str] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    rewards = data.get("rewards")
    if rewards is None:
        result.add(file, "<root>", "missing required key 'rewards'")
        return result

    if not isinstance(rewards, list):
        result.add(file, "rewards", "expected a list")
        return result

    _check_unique_keys(rewards, "key", result=result, file=file, context="rewards")

    for idx, entry in enumerate(rewards):
        path = f"rewards[{idx}]"
        if not isinstance(entry, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(entry, ["key", "name", "cost_coins"], result=result, file=file, path=path)

        cost_coins = entry.get("cost_coins")
        if cost_coins is not None:
            _check_type(cost_coins, int, result=result, file=file, path=path, field_name="cost_coins")
            _check_positive(cost_coins, result=result, file=file, path=path, field_name="cost_coins", allow_zero=False)

        daily_limit = entry.get("daily_limit")
        if daily_limit is not None:
            _check_type(daily_limit, int, result=result, file=file, path=path, field_name="daily_limit")
            _check_positive(
                daily_limit, result=result, file=file, path=path, field_name="daily_limit", allow_zero=False
            )

        weekly_limit = entry.get("weekly_limit")
        if weekly_limit is not None:
            if isinstance(weekly_limit, bool):
                result.add(file, path, "field 'weekly_limit' expected int, got bool")
            else:
                _check_type(weekly_limit, int, result=result, file=file, path=path, field_name="weekly_limit")
                _check_positive(
                    weekly_limit, result=result, file=file, path=path, field_name="weekly_limit", allow_zero=False
                )

        period_days = entry.get("period_days")
        period_limit = entry.get("period_limit")
        if (period_days is None) != (period_limit is None):
            result.add(file, path, "fields 'period_days' and 'period_limit' must be configured together")
        for period_field, period_value in (("period_days", period_days), ("period_limit", period_limit)):
            if period_value is None:
                continue
            if isinstance(period_value, bool):
                result.add(file, path, f"field '{period_field}' expected int, got bool")
            else:
                _check_type(period_value, int, result=result, file=file, path=path, field_name=period_field)
                _check_positive(
                    period_value, result=result, file=file, path=path, field_name=period_field, allow_zero=False
                )

        reward_data = entry.get("rewards")
        if reward_data is not None and not isinstance(reward_data, dict):
            result.add(file, path, "field 'rewards' expected a mapping")

        # Validate random_items referential integrity
        if isinstance(reward_data, dict) and item_keys is not None:
            random_items = reward_data.get("random_items")
            if random_items is not None:
                if not isinstance(random_items, list):
                    result.add(file, f"{path}.rewards", "field 'random_items' expected a list")
                else:
                    for ri, rand_item in enumerate(random_items):
                        ri_path = f"{path}.rewards.random_items[{ri}]"
                        if not isinstance(rand_item, dict):
                            result.add(file, ri_path, "expected a mapping")
                            continue
                        rand_item_key = rand_item.get("item_key")
                        if rand_item_key is not None and rand_item_key not in item_keys:
                            result.add(file, ri_path, f"item_key '{rand_item_key}' not found in item_templates.yaml")
                        weight = rand_item.get("weight")
                        if weight is not None:
                            _check_type(weight, int, result=result, file=file, path=ri_path, field_name="weight")
                            _check_positive(
                                weight, result=result, file=file, path=ri_path, field_name="weight", allow_zero=False
                            )

        rotating_pool = entry.get("rotating_blueprint_pool")
        if rotating_pool is not None:
            pool_path = f"{path}.rotating_blueprint_pool"
            if not isinstance(rotating_pool, dict):
                result.add(file, pool_path, "expected a mapping")
                continue

            rarity = rotating_pool.get("rarity")
            if not isinstance(rarity, str) or not rarity.strip():
                result.add(file, pool_path, "field 'rarity' expected a non-empty string")

            blueprint_keys = rotating_pool.get("blueprint_keys")
            if not isinstance(blueprint_keys, list):
                result.add(file, pool_path, "field 'blueprint_keys' expected a list")
                continue
            if not all(isinstance(blueprint_key, str) for blueprint_key in blueprint_keys):
                result.add(file, pool_path, "field 'blueprint_keys' expected a list of strings")
            elif len(blueprint_keys) != 4 or len(set(blueprint_keys)) != len(blueprint_keys):
                result.add(file, pool_path, "field 'blueprint_keys' must contain exactly four unique entries")

            for blueprint_index, blueprint_key in enumerate(blueprint_keys):
                blueprint_path = f"{pool_path}.blueprint_keys[{blueprint_index}]"
                if not isinstance(blueprint_key, str) or not blueprint_key.startswith("blueprint_"):
                    result.add(file, blueprint_path, "expected a blueprint_* item key")
                    continue
                if item_keys is not None and blueprint_key not in item_keys:
                    result.add(file, blueprint_path, f"item_key '{blueprint_key}' not found in item_templates.yaml")

        random_pool = entry.get("random_blueprint_pool")
        if random_pool is not None:
            pool_path = f"{path}.random_blueprint_pool"
            if not isinstance(random_pool, dict):
                result.add(file, pool_path, "expected a mapping")
                continue

            rarity = random_pool.get("rarity")
            if not isinstance(rarity, str) or not rarity.strip():
                result.add(file, pool_path, "field 'rarity' expected a non-empty string")
            elif forge_blueprint_rarities is not None and rarity.strip() not in forge_blueprint_rarities:
                result.add(
                    file,
                    pool_path,
                    f"random blueprint rarity '{rarity.strip()}' has no valid forge blueprint",
                )

        if rotating_pool is not None and random_pool is not None:
            result.add(
                file,
                path,
                "fields 'rotating_blueprint_pool' and 'random_blueprint_pool' are mutually exclusive",
            )

    return result


# ---------------------------------------------------------------------------
# Schema: trade_market_rules.yaml
# ---------------------------------------------------------------------------


def _is_finite_number(val: object) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def validate_trade_market_rules(
    data: dict,
    *,
    item_keys: set[str] | None = None,
    file: str = "trade_market_rules.yaml",
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    listing_fees = data.get("listing_fees")
    if listing_fees is None:
        result.add(file, "<root>", "missing required key 'listing_fees'")
        return result

    if not isinstance(listing_fees, dict):
        result.add(file, "listing_fees", "expected a mapping")
        return result

    for duration, fee in listing_fees.items():
        path = f"listing_fees.{duration}"
        if isinstance(fee, bool) or not isinstance(fee, (int, float)):
            result.add(file, path, f"expected a number, got {type(fee).__name__}")
        elif not math.isfinite(float(fee)):
            result.add(file, path, f"expected a finite number, got {fee!r}")
        elif float(fee) < 0:
            result.add(file, path, f"fee must be >= 0, got {fee}")

    pricing = data.get("pricing")
    if pricing is not None:
        if not isinstance(pricing, dict):
            result.add(file, "pricing", "expected a mapping")
        else:
            parsed_floats: dict[str, float] = {}
            for float_field in ("min_multiplier", "max_multiplier", "median_floor_ratio", "median_ceiling_ratio"):
                val = pricing.get(float_field)
                if val is not None:
                    if not _is_finite_number(val) or float(val) <= 0:
                        result.add(file, f"pricing.{float_field}", f"expected a positive finite number, got {val!r}")
                    else:
                        parsed_floats[float_field] = float(val)
            if (
                "min_multiplier" in parsed_floats
                and "max_multiplier" in parsed_floats
                and parsed_floats["max_multiplier"] < parsed_floats["min_multiplier"]
            ):
                result.add(file, "pricing.max_multiplier", "max_multiplier must be >= min_multiplier")
            if (
                "median_floor_ratio" in parsed_floats
                and "median_ceiling_ratio" in parsed_floats
                and parsed_floats["median_ceiling_ratio"] < parsed_floats["median_floor_ratio"]
            ):
                result.add(
                    file,
                    "pricing.median_ceiling_ratio",
                    "median_ceiling_ratio must be >= median_floor_ratio",
                )
            for int_field in ("median_window_days", "min_median_samples"):
                val = pricing.get(int_field)
                if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                    result.add(file, f"pricing.{int_field}", f"expected a positive integer, got {val!r}")
            affix_mult = pricing.get("affix_equipment_multiplier")
            if affix_mult is not None and (not _is_finite_number(affix_mult) or float(affix_mult) < 1.0):
                result.add(
                    file,
                    "pricing.affix_equipment_multiplier",
                    f"expected a finite number >= 1.0, got {affix_mult!r}",
                )
            cat_rules = pricing.get("category_reference_rules")
            if cat_rules is not None:
                if not isinstance(cat_rules, dict):
                    result.add(file, "pricing.category_reference_rules", "expected a mapping")
                else:
                    valid_cats = {"equip_device", "equipment", "forge_blueprint"}
                    valid_rars = {"black", "gray", "green", "blue", "purple", "orange", "red"}
                    for cat_key, rar_map in cat_rules.items():
                        if cat_key not in valid_cats:
                            result.add(
                                file,
                                f"pricing.category_reference_rules.{cat_key}",
                                f"unknown category {cat_key!r}",
                            )
                            continue
                        if not isinstance(rar_map, dict):
                            result.add(file, f"pricing.category_reference_rules.{cat_key}", "expected a mapping")
                            continue
                        for rar_key, spec in rar_map.items():
                            spec_path = f"pricing.category_reference_rules.{cat_key}.{rar_key}"
                            if rar_key not in valid_rars:
                                result.add(file, spec_path, f"unknown rarity {rar_key!r}")
                                continue
                            if not isinstance(spec, dict):
                                result.add(file, spec_path, "expected a mapping")
                                continue
                            unknown_keys = set(spec) - {"fixed", "multiplier", "min_price"}
                            if unknown_keys:
                                result.add(file, spec_path, f"unknown rule keys {sorted(unknown_keys)!r}")
                            has_fixed = "fixed" in spec
                            has_mult = "multiplier" in spec
                            if has_fixed == has_mult:
                                result.add(file, spec_path, "must specify exactly one of 'fixed' or 'multiplier'")
                            if has_fixed:
                                fval = spec["fixed"]
                                if isinstance(fval, bool) or not isinstance(fval, int) or fval <= 0:
                                    result.add(file, f"{spec_path}.fixed", f"expected a positive integer, got {fval!r}")
                            if has_mult:
                                mval = spec["multiplier"]
                                if not _is_finite_number(mval) or float(mval) <= 0:
                                    result.add(
                                        file,
                                        f"{spec_path}.multiplier",
                                        f"expected a positive finite number, got {mval!r}",
                                    )
                            if "min_price" in spec:
                                mpval = spec["min_price"]
                                if isinstance(mpval, bool) or not isinstance(mpval, int) or mpval <= 0:
                                    result.add(
                                        file,
                                        f"{spec_path}.min_price",
                                        f"expected a positive integer, got {mpval!r}",
                                    )
            overrides = pricing.get("reference_price_overrides")
            if overrides is not None:
                if not isinstance(overrides, dict):
                    result.add(file, "pricing.reference_price_overrides", "expected a mapping")
                else:
                    for item_key, ref_price in overrides.items():
                        if not isinstance(item_key, str) or not item_key.strip():
                            result.add(file, "pricing.reference_price_overrides", f"invalid item key {item_key!r}")
                            continue
                        if item_keys is not None and item_key not in item_keys:
                            result.add(
                                file,
                                f"pricing.reference_price_overrides.{item_key}",
                                f"unknown item_key '{item_key}'",
                            )
                        if isinstance(ref_price, bool) or not isinstance(ref_price, int) or ref_price <= 0:
                            result.add(
                                file,
                                f"pricing.reference_price_overrides.{item_key}",
                                f"expected a positive integer, got {ref_price!r}",
                            )

    visibility_delay = data.get("visibility_delay")
    if visibility_delay is not None:
        if not isinstance(visibility_delay, dict):
            result.add(file, "visibility_delay", "expected a mapping")
        else:
            enabled = visibility_delay.get("enabled")
            if enabled is not None and not isinstance(enabled, bool):
                result.add(file, "visibility_delay.enabled", f"expected a boolean, got {enabled!r}")
            min_sec = visibility_delay.get("min_seconds")
            max_sec = visibility_delay.get("max_seconds")
            if min_sec is not None and (isinstance(min_sec, bool) or not isinstance(min_sec, int) or min_sec < 0):
                result.add(file, "visibility_delay.min_seconds", f"expected a non-negative integer, got {min_sec!r}")
            if max_sec is not None and (isinstance(max_sec, bool) or not isinstance(max_sec, int) or max_sec < 0):
                result.add(file, "visibility_delay.max_seconds", f"expected a non-negative integer, got {max_sec!r}")
            if (
                isinstance(min_sec, int)
                and not isinstance(min_sec, bool)
                and isinstance(max_sec, int)
                and not isinstance(max_sec, bool)
                and max_sec < min_sec
            ):
                result.add(file, "visibility_delay.max_seconds", "max_seconds must be >= min_seconds")

    return result


# ---------------------------------------------------------------------------
# Schema: warehouse_production.yaml
# ---------------------------------------------------------------------------

VALID_WAREHOUSE_TECH_KEYS = {
    "equipment",
    "experience",
    "guard",
    "mysticism",
    "resource",
    "hero_fruit_blueprint",
    "hero_rebirth_card",
    "hero_green_blue_pill",
    "hero_blue_purple_pill",
    "hero_reset_card",
    "hero_marrow_pill",
    "wolf_plunder_card",
    "wolf_lightning_horse",
    "wolf_golden_white_horse",
    "wolf_soul_container",
    "sheep_grain_card",
    "sheep_silver_card",
    "sheep_wrath",
    "forging_mechanism_blueprint",
    "legacy_forging_mechanism_blueprint",
    "forging_slave_card",
    "forging_theft_card",
    "forging_injury_card",
}


def validate_warehouse_production(data: dict, *, file: str = "warehouse_production.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    for tech_key, tech_data in data.items():
        path = tech_key
        if tech_key == "legacy_exchange_whitelist":
            if not isinstance(tech_data, list):
                result.add(file, path, "expected a list of legacy whitelist items")
                continue
            seen_legacy_keys: set[str] = set()
            for idx, item in enumerate(tech_data):
                item_path = f"{path}[{idx}]"
                if not isinstance(item, dict):
                    result.add(file, item_path, "expected a mapping")
                    continue
                _check_required_fields(item, ["item_key"], result=result, file=file, path=item_path)
                item_key = item.get("item_key")
                if item_key is not None:
                    _check_type(item_key, str, result=result, file=file, path=item_path, field_name="item_key")
                    if isinstance(item_key, str):
                        if not item_key.strip():
                            result.add(file, item_path, "field 'item_key' must be non-empty")
                        elif item_key in seen_legacy_keys:
                            result.add(file, item_path, f"duplicate item_key '{item_key}'")
                        else:
                            seen_legacy_keys.add(item_key)
                weekly_personal_limit = item.get("weekly_personal_limit")
                if weekly_personal_limit is not None:
                    _check_type(
                        weekly_personal_limit,
                        int,
                        result=result,
                        file=file,
                        path=item_path,
                        field_name="weekly_personal_limit",
                    )
                    _check_positive(
                        weekly_personal_limit,
                        result=result,
                        file=file,
                        path=item_path,
                        field_name="weekly_personal_limit",
                        allow_zero=False,
                    )
            continue

        if tech_key not in VALID_WAREHOUSE_TECH_KEYS:
            result.add(file, path, f"unknown tech section '{tech_key}'")

        if not isinstance(tech_data, dict):
            result.add(file, path, "expected a mapping")
            continue

        levels = tech_data.get("levels")
        if levels is None:
            result.add(file, path, "missing required key 'levels'")
            continue

        if not isinstance(levels, dict):
            result.add(file, f"{path}.levels", "expected a mapping")
            continue

        for level_key, items in levels.items():
            level_path = f"{path}.levels.{level_key}"
            if not isinstance(items, list):
                result.add(file, level_path, "expected a list of items")
                continue

            for idx, item in enumerate(items):
                item_path = f"{level_path}[{idx}]"
                if not isinstance(item, dict):
                    result.add(file, item_path, "expected a mapping")
                    continue
                _check_required_fields(
                    item,
                    ["item_key", "quantity", "contribution_cost"],
                    result=result,
                    file=file,
                    path=item_path,
                )
                quantity = item.get("quantity")
                if quantity is not None:
                    _check_type(quantity, int, result=result, file=file, path=item_path, field_name="quantity")
                    _check_positive(
                        quantity, result=result, file=file, path=item_path, field_name="quantity", allow_zero=False
                    )
                contribution_cost = item.get("contribution_cost")
                if contribution_cost is not None:
                    _check_type(
                        contribution_cost, int, result=result, file=file, path=item_path, field_name="contribution_cost"
                    )
                    _check_positive(
                        contribution_cost,
                        result=result,
                        file=file,
                        path=item_path,
                        field_name="contribution_cost",
                        allow_zero=False,
                    )
                weekly_personal_limit = item.get("weekly_personal_limit")
                if weekly_personal_limit is not None:
                    _check_type(
                        weekly_personal_limit,
                        int,
                        result=result,
                        file=file,
                        path=item_path,
                        field_name="weekly_personal_limit",
                    )
                    _check_positive(
                        weekly_personal_limit,
                        result=result,
                        file=file,
                        path=item_path,
                        field_name="weekly_personal_limit",
                    )

    return result


# ---------------------------------------------------------------------------
# Schema: auction_items.yaml
# ---------------------------------------------------------------------------


def validate_auction_items(
    data: dict,
    *,
    file: str = "auction_items.yaml",
    item_keys: set[str] | None = None,
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    settings_data = data.get("settings")
    if settings_data is not None:
        if not isinstance(settings_data, dict):
            result.add(file, "settings", "expected a mapping")
        else:
            cycle_days = settings_data.get("cycle_days")
            if cycle_days is not None:
                _check_type(cycle_days, int, result=result, file=file, path="settings", field_name="cycle_days")
                _check_positive(
                    cycle_days, result=result, file=file, path="settings", field_name="cycle_days", allow_zero=False
                )
            close_hour = settings_data.get("close_hour")
            if close_hour is not None:
                _check_type(close_hour, int, result=result, file=file, path="settings", field_name="close_hour")
                if isinstance(close_hour, int) and not isinstance(close_hour, bool) and not (0 <= close_hour <= 23):
                    result.add(file, "settings.close_hour", "must be between 0 and 23")
            close_minute = settings_data.get("close_minute")
            if close_minute is not None:
                _check_type(close_minute, int, result=result, file=file, path="settings", field_name="close_minute")
                if (
                    isinstance(close_minute, int)
                    and not isinstance(close_minute, bool)
                    and not (0 <= close_minute <= 59)
                ):
                    result.add(file, "settings.close_minute", "must be between 0 and 59")

    defined_pools: set[str] | None = None
    pools_data = data.get("pools")
    if pools_data is not None:
        if not isinstance(pools_data, dict):
            result.add(file, "pools", "expected a mapping")
        else:
            defined_pools = set()
            for pool_key, pool_cfg in pools_data.items():
                pool_path = f"pools.{pool_key}"
                if not isinstance(pool_key, str) or not pool_key.strip():
                    result.add(file, "pools", f"pool key {pool_key!r} must be a non-empty string")
                    continue
                normalized_pool_key = pool_key.strip()
                if not isinstance(pool_cfg, dict):
                    result.add(file, pool_path, "expected a mapping")
                    continue
                defined_pools.add(normalized_pool_key)
                pick_count = pool_cfg.get("pick_count")
                if pick_count is None:
                    result.add(file, pool_path, "missing required key 'pick_count'")
                else:
                    _check_type(pick_count, int, result=result, file=file, path=pool_path, field_name="pick_count")
                    _check_positive(
                        pick_count,
                        result=result,
                        file=file,
                        path=pool_path,
                        field_name="pick_count",
                        allow_zero=False,
                    )

    themes_data = data.get("themes")
    if themes_data is not None:
        if not isinstance(themes_data, list):
            result.add(file, "themes", "expected a list")
        else:
            _check_unique_keys(themes_data, "key", result=result, file=file, context="themes")
            for idx, theme in enumerate(themes_data):
                theme_path = f"themes[{idx}]"
                if not isinstance(theme, dict):
                    result.add(file, theme_path, "expected a mapping")
                    continue
                _check_required_fields(theme, ["key", "name"], result=result, file=file, path=theme_path)
                for req_str_field in ("key", "name"):
                    val = theme.get(req_str_field)
                    if val is not None:
                        _check_type(val, str, result=result, file=file, path=theme_path, field_name=req_str_field)
                        if isinstance(val, str) and not val.strip():
                            result.add(file, f"{theme_path}.{req_str_field}", "must be a non-empty string")
                subtitle = theme.get("subtitle")
                if subtitle is not None:
                    _check_type(subtitle, str, result=result, file=file, path=theme_path, field_name="subtitle")
                preferred_item_keys = theme.get("preferred_item_keys")
                if preferred_item_keys is not None:
                    if not isinstance(preferred_item_keys, list):
                        result.add(file, f"{theme_path}.preferred_item_keys", "expected a list")
                    else:
                        for key_idx, pref_key in enumerate(preferred_item_keys):
                            if not isinstance(pref_key, str) or not pref_key.strip():
                                result.add(
                                    file,
                                    f"{theme_path}.preferred_item_keys[{key_idx}]",
                                    "must be a non-empty string",
                                )
                pool_picks = theme.get("pool_picks")
                if pool_picks is not None:
                    if not isinstance(pool_picks, dict):
                        result.add(file, f"{theme_path}.pool_picks", "expected a mapping")
                    else:
                        for pick_pool_key, pick_count in pool_picks.items():
                            pick_path = f"{theme_path}.pool_picks.{pick_pool_key}"
                            if not isinstance(pick_pool_key, str) or not pick_pool_key.strip():
                                result.add(file, f"{theme_path}.pool_picks", "pool key must be a non-empty string")
                                continue
                            normalized_pick_pool = pick_pool_key.strip()
                            if defined_pools is not None and normalized_pick_pool not in defined_pools:
                                result.add(file, pick_path, f"unknown pool '{normalized_pick_pool}'")
                            _check_type(
                                pick_count,
                                int,
                                result=result,
                                file=file,
                                path=f"{theme_path}.pool_picks",
                                field_name=normalized_pick_pool,
                            )
                            _check_positive(
                                pick_count,
                                result=result,
                                file=file,
                                path=f"{theme_path}.pool_picks",
                                field_name=normalized_pick_pool,
                                allow_zero=True,
                            )

    items = data.get("items")
    if items is None:
        result.add(file, "<root>", "missing required key 'items'")
        return result

    if not isinstance(items, list):
        result.add(file, "items", "expected a list")
        return result

    _check_unique_keys(items, "item_key", result=result, file=file, context="items")

    valid_tiers = {"headline", "featured", "standard"}
    for idx, entry in enumerate(items):
        path = f"items[{idx}]"
        if not isinstance(entry, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            entry, ["item_key", "slots", "quantity_per_slot", "starting_price"], result=result, file=file, path=path
        )

        item_key = entry.get("item_key")
        if item_key is not None and item_keys is not None:
            if item_key not in item_keys:
                result.add(file, path, f"item_key '{item_key}' not found in item_templates.yaml")

        for pos_int_field in (
            "slots",
            "quantity_per_slot",
            "starting_price",
            "min_increment",
            "bundle_quantity",
            "weight",
        ):
            val = entry.get(pos_int_field)
            if val is not None:
                _check_type(val, int, result=result, file=file, path=path, field_name=pos_int_field)
                _check_positive(val, result=result, file=file, path=path, field_name=pos_int_field, allow_zero=False)

        tier = entry.get("tier")
        if tier is not None and (not isinstance(tier, str) or tier not in valid_tiers):
            result.add(file, f"{path}.tier", f"must be one of {sorted(valid_tiers)}")

        pool = entry.get("pool")
        if pool is not None:
            _check_type(pool, str, result=result, file=file, path=path, field_name="pool")
            if isinstance(pool, str) and pool and defined_pools is not None and pool not in defined_pools:
                result.add(file, f"{path}.pool", f"unknown pool '{pool}'")

        slot_label = entry.get("slot_label")
        if slot_label is not None:
            _check_type(slot_label, str, result=result, file=file, path=path, field_name="slot_label")

        enabled = entry.get("enabled")
        if enabled is not None:
            _check_type(enabled, bool, result=result, file=file, path=path, field_name="enabled")

    return result


# ---------------------------------------------------------------------------
# Schema: guild_rules.yaml
# ---------------------------------------------------------------------------


def validate_guild_rules(data: dict, *, file: str = "guild_rules.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    cavalry = data.get("cavalry_recruitment")
    if cavalry is not None:
        if not isinstance(cavalry, dict):
            result.add(file, "cavalry_recruitment", "expected a mapping")
        else:
            for key in ("silver_per_unit", "grain_per_unit", "contribution_per_unit", "max_batch", "seconds_per_unit"):
                if key in cavalry and (
                    not isinstance(cavalry[key], int) or isinstance(cavalry[key], bool) or cavalry[key] <= 0
                ):
                    result.add(file, f"cavalry_recruitment.{key}", "expected a positive integer")

    for section in ("pagination", "creation", "contribution"):
        section_data = data.get(section)
        if section_data is None:
            result.add(file, "<root>", f"missing required section '{section}'")
        elif not isinstance(section_data, dict):
            result.add(file, section, "expected a mapping")

    pagination = data.get("pagination")
    if isinstance(pagination, dict):
        for int_field in ("guild_list_page_size", "guild_hall_display_limit"):
            val = pagination.get(int_field)
            if val is not None:
                _check_type(val, int, result=result, file=file, path="pagination", field_name=int_field)
                _check_positive(
                    val, result=result, file=file, path="pagination", field_name=int_field, allow_zero=False
                )

    contribution = data.get("contribution")
    if isinstance(contribution, dict):
        contribution_units = contribution.get("units")
        if contribution_units is not None:
            if not isinstance(contribution_units, dict):
                result.add(file, "contribution.units", "expected a mapping")
            else:
                for resource, unit in contribution_units.items():
                    if not isinstance(unit, int) or isinstance(unit, bool) or unit <= 0:
                        result.add(
                            file,
                            f"contribution.units.{resource}",
                            f"expected a positive integer, got {unit!r}",
                        )

        min_donation = contribution.get("min_donation_amount")
        if min_donation is not None:
            _check_type(
                min_donation,
                (int, float),
                result=result,
                file=file,
                path="contribution",
                field_name="min_donation_amount",
            )
            _check_positive(
                min_donation,
                result=result,
                file=file,
                path="contribution",
                field_name="min_donation_amount",
                allow_zero=False,
            )

        daily_limits = contribution.get("daily_limits")
        if daily_limits is not None:
            if not isinstance(daily_limits, dict):
                result.add(file, "contribution.daily_limits", "expected a mapping")
            else:
                for resource, limit in daily_limits.items():
                    if not isinstance(limit, (int, float)) or limit < 0:
                        result.add(
                            file,
                            f"contribution.daily_limits.{resource}",
                            f"expected a non-negative number, got {limit!r}",
                        )

        troop_rates = contribution.get("troop_rates")
        if troop_rates is not None:
            if not isinstance(troop_rates, dict):
                result.add(file, "contribution.troop_rates", "expected a mapping")
            else:
                for level, rate in troop_rates.items():
                    if not isinstance(rate, int) or isinstance(rate, bool) or rate < 0:
                        result.add(
                            file,
                            f"contribution.troop_rates.{level}",
                            f"expected a non-negative integer, got {rate!r}",
                        )

        troop_daily_limit = contribution.get("daily_troop_contribution_limit")
        if troop_daily_limit is not None:
            if not isinstance(troop_daily_limit, int) or isinstance(troop_daily_limit, bool) or troop_daily_limit < 0:
                result.add(
                    file,
                    "contribution.daily_troop_contribution_limit",
                    f"expected a non-negative integer, got {troop_daily_limit!r}",
                )

    technology = data.get("technology")
    if technology is not None:
        if not isinstance(technology, dict):
            result.add(file, "technology", "expected a mapping")
        else:
            production_upkeep = technology.get("production_upkeep")
            if production_upkeep is not None:
                if not isinstance(production_upkeep, dict):
                    result.add(file, "technology.production_upkeep", "expected a mapping")
                else:
                    allowed_upkeep_keys = {
                        "silver_per_contribution",
                        "grain_per_contribution",
                    }
                    for field_name, amount in production_upkeep.items():
                        path = f"technology.production_upkeep.{field_name}"
                        if field_name not in allowed_upkeep_keys:
                            result.add(file, path, "unknown production upkeep rule")
                        elif not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                            result.add(file, path, "expected a non-negative integer")

            for text_map_field in ("names", "descriptions"):
                text_map = technology.get(text_map_field)
                if text_map is None:
                    continue
                if not isinstance(text_map, dict):
                    result.add(file, f"technology.{text_map_field}", "expected a mapping")
                    continue
                for tech_key, text_value in text_map.items():
                    if not isinstance(text_value, str) or not text_value.strip():
                        result.add(
                            file,
                            f"technology.{text_map_field}.{tech_key}",
                            f"expected a non-empty string, got {text_value!r}",
                        )

            cost_curves = technology.get("upgrade_cost_curves")
            if cost_curves is not None:
                if not isinstance(cost_curves, dict):
                    result.add(file, "technology.upgrade_cost_curves", "expected a mapping")
                else:
                    for curve_key, levels in cost_curves.items():
                        curve_path = f"technology.upgrade_cost_curves.{curve_key}"
                        if not isinstance(levels, dict):
                            result.add(file, curve_path, "expected a mapping of target levels")
                            continue
                        for target_level, multiplier in levels.items():
                            level_path = f"{curve_path}.{target_level}"
                            if not isinstance(target_level, int) or isinstance(target_level, bool) or target_level < 2:
                                result.add(file, level_path, "target level must be an integer of at least 2")
                            if not isinstance(multiplier, int) or isinstance(multiplier, bool) or multiplier < 1:
                                result.add(file, level_path, "multiplier must be a positive integer")

            curve_by_tech = technology.get("upgrade_cost_curve_by_tech")
            if curve_by_tech is not None:
                if not isinstance(curve_by_tech, dict):
                    result.add(file, "technology.upgrade_cost_curve_by_tech", "expected a mapping")
                else:
                    for tech_key, curve_key in curve_by_tech.items():
                        path = f"technology.upgrade_cost_curve_by_tech.{tech_key}"
                        if not isinstance(curve_key, str) or not curve_key.strip():
                            result.add(file, path, f"expected a non-empty string, got {curve_key!r}")
                        elif isinstance(cost_curves, dict) and curve_key not in cost_curves:
                            result.add(file, path, f"unknown upgrade cost curve '{curve_key}'")

            cost_overrides = technology.get("upgrade_cost_overrides")
            if cost_overrides is not None:
                if not isinstance(cost_overrides, dict):
                    result.add(file, "technology.upgrade_cost_overrides", "expected a mapping")
                else:
                    for tech_key, levels in cost_overrides.items():
                        tech_path = f"technology.upgrade_cost_overrides.{tech_key}"
                        if not isinstance(levels, dict):
                            result.add(file, tech_path, "expected a mapping of target levels")
                            continue
                        for target_level, costs in levels.items():
                            level_path = f"{tech_path}.{target_level}"
                            if not isinstance(target_level, int) or isinstance(target_level, bool) or target_level < 1:
                                result.add(file, level_path, "target level must be a positive integer")
                            if not isinstance(costs, dict):
                                result.add(file, level_path, "expected a mapping of resource costs")
                                continue
                            for resource_key, amount in costs.items():
                                if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                                    result.add(
                                        file,
                                        f"{level_path}.{resource_key}",
                                        f"expected a non-negative integer, got {amount!r}",
                                    )

    membership = data.get("membership")
    if membership is not None:
        if not isinstance(membership, dict):
            result.add(file, "membership", "expected a mapping")
        else:
            for int_field in (
                "rejoin_cooldown_seconds",
                "warehouse_exchange_min_membership_seconds",
                "personal_mission_min_membership_seconds",
                "personal_mission_guild_weekly_limit",
            ):
                val = membership.get(int_field)
                if val is not None:
                    _check_type(val, int, result=result, file=file, path="membership", field_name=int_field)
                    _check_positive(
                        val, result=result, file=file, path="membership", field_name=int_field, allow_zero=True
                    )

    hero_pool = data.get("hero_pool")
    if hero_pool is not None:
        if not isinstance(hero_pool, dict):
            result.add(file, "hero_pool", "expected a mapping")
        else:
            for int_field in ("slot_limit", "battle_lineup_limit", "replace_cooldown_seconds"):
                val = hero_pool.get(int_field)
                if val is not None:
                    _check_type(val, int, result=result, file=file, path="hero_pool", field_name=int_field)
                    _check_positive(
                        val, result=result, file=file, path="hero_pool", field_name=int_field, allow_zero=False
                    )

    return result


# ---------------------------------------------------------------------------
# Schema: recruitment_rarity_weights.yaml
# ---------------------------------------------------------------------------

VALID_RARITY_WEIGHT_KEYS = {"orange", "hermit", "purple", "red", "blue", "green", "gray", "black"}


def validate_recruitment_rarity_weights(
    data: dict, *, file: str = "recruitment_rarity_weights.yaml"
) -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    total_weight = data.get("total_weight")
    if total_weight is None:
        result.add(file, "<root>", "missing required key 'total_weight'")
    else:
        _check_type(total_weight, int, result=result, file=file, path="<root>", field_name="total_weight")
        _check_positive(
            total_weight, result=result, file=file, path="<root>", field_name="total_weight", allow_zero=False
        )

    weights = data.get("weights")
    if weights is None:
        result.add(file, "<root>", "missing required key 'weights'")
        return result

    if not isinstance(weights, dict):
        result.add(file, "weights", "expected a mapping")
        return result

    for rarity, weight in weights.items():
        path = f"weights.{rarity}"
        if rarity not in VALID_RARITY_WEIGHT_KEYS:
            result.add(file, path, f"unknown rarity '{rarity}'")
        if not isinstance(weight, int) or isinstance(weight, bool):
            result.add(file, path, f"expected int, got {type(weight).__name__}")
        elif weight < 0:
            result.add(file, path, f"weight must be >= 0, got {weight}")

    if isinstance(total_weight, int) and not isinstance(total_weight, bool) and total_weight > 0:
        base_non_black_sum = sum(
            w for r, w in weights.items() if r != "black" and isinstance(w, int) and not isinstance(w, bool) and w > 0
        )
        if base_non_black_sum > total_weight:
            result.add(
                file,
                "weights",
                f"sum of non-black weights ({base_non_black_sum}) exceeds total_weight ({total_weight})",
            )

    orange_scaling = data.get("orange_prestige_scaling")
    if orange_scaling is not None:
        if not isinstance(orange_scaling, dict):
            result.add(file, "orange_prestige_scaling", "expected a mapping")
            return result

        min_prestige = orange_scaling.get("min_prestige")
        if min_prestige is None:
            result.add(file, "orange_prestige_scaling", "missing required key 'min_prestige'")
        elif not isinstance(min_prestige, int) or isinstance(min_prestige, bool):
            result.add(
                file,
                "orange_prestige_scaling.min_prestige",
                f"expected int, got {type(min_prestige).__name__}",
            )
        elif min_prestige < 0:
            result.add(
                file,
                "orange_prestige_scaling.min_prestige",
                f"min_prestige must be >= 0, got {min_prestige}",
            )

        points = orange_scaling.get("points")
        if not isinstance(points, list) or not points:
            result.add(file, "orange_prestige_scaling.points", "expected a non-empty list")
            return result

        other_non_black_weight = sum(
            weight
            for rarity, weight in weights.items()
            if rarity not in {"orange", "black"}
            and isinstance(weight, int)
            and not isinstance(weight, bool)
            and weight >= 0
        )
        prev_prestige: int | None = None
        prev_weight: int | None = None
        for idx, point in enumerate(points):
            point_path = f"orange_prestige_scaling.points[{idx}]"
            if not isinstance(point, dict):
                result.add(file, point_path, "expected a mapping")
                continue
            p_val = point.get("prestige")
            w_val = point.get("weight")
            if not isinstance(p_val, int) or isinstance(p_val, bool):
                result.add(file, f"{point_path}.prestige", f"expected int, got {type(p_val).__name__}")
            elif p_val < 0:
                result.add(file, f"{point_path}.prestige", f"prestige must be >= 0, got {p_val}")
            else:
                if (
                    idx == 0
                    and isinstance(min_prestige, int)
                    and not isinstance(min_prestige, bool)
                    and p_val < min_prestige
                ):
                    result.add(
                        file,
                        f"{point_path}.prestige",
                        f"first prestige point {p_val} must be >= min_prestige ({min_prestige})",
                    )
                if prev_prestige is not None and p_val <= prev_prestige:
                    result.add(
                        file,
                        f"{point_path}.prestige",
                        f"prestige points must be strictly increasing ({p_val} <= {prev_prestige})",
                    )
                prev_prestige = p_val

            if not isinstance(w_val, int) or isinstance(w_val, bool):
                result.add(file, f"{point_path}.weight", f"expected int, got {type(w_val).__name__}")
            elif w_val < 0:
                result.add(file, f"{point_path}.weight", f"weight must be >= 0, got {w_val}")
            else:
                if prev_weight is not None and w_val < prev_weight:
                    result.add(
                        file,
                        f"{point_path}.weight",
                        f"orange weights must be non-decreasing ({w_val} < {prev_weight})",
                    )
                if (
                    isinstance(total_weight, int)
                    and not isinstance(total_weight, bool)
                    and total_weight > 0
                    and other_non_black_weight + w_val > total_weight
                ):
                    result.add(
                        file,
                        f"{point_path}.weight",
                        f"weight {w_val} plus other weights exceeds total_weight ({total_weight})",
                    )
                prev_weight = w_val

    return result


# ---------------------------------------------------------------------------
# Schema: map_resource_nodes.yaml
# ---------------------------------------------------------------------------


def validate_map_resource_nodes(
    data: dict,
    *,
    item_keys: set[str] | None = None,
    troop_keys: set[str] | None = None,
    guest_keys: set[str] | None = None,
    hermit_guest_keys: set[str] | None = None,
    file: str = "map_resource_nodes.yaml",
) -> ValidationResult:
    result = ValidationResult()
    valid_tiers = {1, 2, 3, 4, 5, 6, 7, 8}
    max_tier = max(valid_tiers)
    valid_resources = set(ResourceType.values)
    valid_node_kinds = {"grain", "silver", "material", "fruit", "mixed"}

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    for section in ("rules", "gathering_multiplier", "spawning", "hermit", "garrisons", "templates"):
        if section not in data or data.get(section) is None:
            result.add(file, "<root>", f"missing required section '{section}'")

    rules = data.get("rules")
    if isinstance(rules, dict):
        for int_key in (
            "base_travel_time_seconds",
            "max_hold_seconds",
            "node_lifetime_seconds",
            "max_concurrent_active",
            "action_points_cost",
            "daily_full_rate_seconds",
            "rate_precision",
        ):
            val = rules.get(int_key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                result.add(file, f"rules.{int_key}", f"expected a positive integer, got {val!r}")
        for non_neg_int_key in (
            "capture_protection_seconds",
            "capture_recall_lock_seconds",
            "daily_robbery_limit",
            "protected_max_open_tier",
        ):
            val = rules.get(non_neg_int_key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                result.add(file, f"rules.{non_neg_int_key}", f"expected a non-negative integer, got {val!r}")
            elif non_neg_int_key == "protected_max_open_tier" and isinstance(val, int) and val > max_tier:
                result.add(
                    file,
                    "rules.protected_max_open_tier",
                    f"expected an integer in 0..{max_tier}, got {val!r}",
                )
        pool_hours = rules.get("pool_base_hours")
        if pool_hours is not None and (not _is_finite_number(pool_hours) or float(pool_hours) <= 0):
            result.add(file, "rules.pool_base_hours", f"expected a positive finite number, got {pool_hours!r}")
        for ratio_key in ("daily_overflow_efficiency", "early_recall_keep_ratio", "robbery_ratio"):
            val = rules.get(ratio_key)
            if val is not None and (not _is_finite_number(val) or not (0.0 <= float(val) <= 1.0)):
                result.add(file, f"rules.{ratio_key}", f"expected a finite ratio in [0, 1], got {val!r}")
    elif rules is not None:
        result.add(file, "rules", "expected a mapping")

    mult = data.get("gathering_multiplier")
    if isinstance(mult, dict):
        for key in ("base", "per_guest", "max_guest_bonus", "per_100_troops", "max_troop_bonus", "max_multiplier"):
            val = mult.get(key)
            if val is not None and (not _is_finite_number(val) or float(val) < 0):
                result.add(file, f"gathering_multiplier.{key}", f"expected a non-negative finite number, got {val!r}")
    elif mult is not None:
        result.add(file, "gathering_multiplier", "expected a mapping")

    spawning = data.get("spawning")
    if isinstance(spawning, dict):
        for key in ("active_days", "min_effective_humans", "min_total", "max_total"):
            val = spawning.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                result.add(file, f"spawning.{key}", f"expected a positive integer, got {val!r}")
        if (
            isinstance(spawning.get("min_total"), int)
            and isinstance(spawning.get("max_total"), int)
            and not isinstance(spawning.get("min_total"), bool)
            and not isinstance(spawning.get("max_total"), bool)
            and spawning["max_total"] < spawning["min_total"]
        ):
            result.add(file, "spawning.max_total", "max_total must be >= min_total")
        for key in ("ratio", "offset"):
            val = spawning.get(key)
            if val is not None and (not _is_finite_number(val) or float(val) < 0):
                result.add(file, f"spawning.{key}", f"expected a non-negative finite number, got {val!r}")
        tier_weights = spawning.get("tier_weights")
        if isinstance(tier_weights, dict):
            for raw_tier, weight in tier_weights.items():
                if isinstance(raw_tier, bool):
                    result.add(file, f"spawning.tier_weights.{raw_tier}", "invalid tier key")
                    continue
                try:
                    tier = int(raw_tier)
                except (TypeError, ValueError):
                    result.add(file, f"spawning.tier_weights.{raw_tier}", "invalid tier key")
                    continue
                if tier not in valid_tiers:
                    result.add(file, f"spawning.tier_weights.{raw_tier}", f"tier must be in 1..{max_tier}, got {tier}")
                if not _is_finite_number(weight) or float(weight) < 0:
                    result.add(
                        file, f"spawning.tier_weights.{raw_tier}", f"expected non-negative number, got {weight!r}"
                    )
        elif tier_weights is not None:
            result.add(file, "spawning.tier_weights", "expected a mapping")

        tier_limits = spawning.get("tier_limits")
        if isinstance(tier_limits, dict):
            seen_limit_tiers: set[int] = set()
            for raw_tier, entry in tier_limits.items():
                if isinstance(raw_tier, bool):
                    result.add(file, f"spawning.tier_limits.{raw_tier}", "invalid tier key")
                    continue
                try:
                    tier = int(raw_tier)
                except (TypeError, ValueError):
                    result.add(file, f"spawning.tier_limits.{raw_tier}", "invalid tier key")
                    continue
                if tier not in valid_tiers:
                    result.add(file, f"spawning.tier_limits.{raw_tier}", f"tier must be in 1..{max_tier}, got {tier}")
                    continue
                seen_limit_tiers.add(tier)
                if not isinstance(entry, dict):
                    result.add(file, f"spawning.tier_limits.{raw_tier}", "expected a mapping")
                    continue
                min_c = entry.get("min", 0)
                max_c = entry.get("max", 0)
                if isinstance(min_c, bool) or not isinstance(min_c, int) or min_c < 0:
                    result.add(
                        file, f"spawning.tier_limits.{raw_tier}.min", f"expected non-negative int, got {min_c!r}"
                    )
                if isinstance(max_c, bool) or not isinstance(max_c, int) or max_c < 0:
                    result.add(
                        file, f"spawning.tier_limits.{raw_tier}.max", f"expected non-negative int, got {max_c!r}"
                    )
                if (
                    isinstance(min_c, int)
                    and not isinstance(min_c, bool)
                    and isinstance(max_c, int)
                    and not isinstance(max_c, bool)
                    and max_c < min_c
                ):
                    result.add(file, f"spawning.tier_limits.{raw_tier}.max", "max must be >= min")
                min_when_gte = entry.get("min_when_total_gte")
                if min_when_gte is not None and (
                    isinstance(min_when_gte, bool) or not isinstance(min_when_gte, int) or min_when_gte < 0
                ):
                    result.add(
                        file,
                        f"spawning.tier_limits.{raw_tier}.min_when_total_gte",
                        f"expected non-negative int, got {min_when_gte!r}",
                    )
            for missing_tier in sorted(valid_tiers - seen_limit_tiers):
                result.add(file, "spawning.tier_limits", f"missing tier_limits spec for tier {missing_tier}")
        else:
            result.add(file, "spawning.tier_limits", f"expected a mapping covering tiers 1..{max_tier}")
    elif spawning is not None:
        result.add(file, "spawning", "expected a mapping")

    hermit = data.get("hermit")
    if isinstance(hermit, dict):
        for pos_int_key in ("max_active_global", "mail_expire_days"):
            val = hermit.get(pos_int_key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                result.add(file, f"hermit.{pos_int_key}", f"expected a positive integer, got {val!r}")
        tick_interval = hermit.get("tick_interval_seconds")
        if tick_interval is not None and (
            isinstance(tick_interval, bool) or not isinstance(tick_interval, int) or tick_interval < 60
        ):
            result.add(file, "hermit.tick_interval_seconds", f"expected an integer >= 60, got {tick_interval!r}")
        for non_neg_int_key in (
            "global_cooldown_seconds",
            "pity_boost_after_seconds",
            "personal_cooldown_days",
            "max_ticks_per_node",
        ):
            val = hermit.get(non_neg_int_key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                result.add(file, f"hermit.{non_neg_int_key}", f"expected a non-negative integer, got {val!r}")
        pity_mult = hermit.get("pity_boost_multiplier")
        if pity_mult is not None and (not _is_finite_number(pity_mult) or float(pity_mult) < 1.0):
            result.add(file, "hermit.pity_boost_multiplier", f"expected a finite number >= 1.0, got {pity_mult!r}")

        fallback_gift = hermit.get("fallback_gift")
        if isinstance(fallback_gift, dict):
            fg_resources = fallback_gift.get("resources")
            if isinstance(fg_resources, dict):
                for res_key, amount in fg_resources.items():
                    if res_key not in valid_resources:
                        result.add(file, f"hermit.fallback_gift.resources.{res_key}", f"unknown resource '{res_key}'")
                    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                        result.add(
                            file, f"hermit.fallback_gift.resources.{res_key}", f"expected positive int, got {amount!r}"
                        )
            elif fg_resources is not None:
                result.add(file, "hermit.fallback_gift.resources", "expected a mapping")

            fg_items = fallback_gift.get("items")
            if isinstance(fg_items, dict):
                for item_key, amount in fg_items.items():
                    if item_keys is not None and item_key not in item_keys:
                        result.add(file, f"hermit.fallback_gift.items.{item_key}", f"unknown item_key '{item_key}'")
                    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                        result.add(
                            file, f"hermit.fallback_gift.items.{item_key}", f"expected positive int, got {amount!r}"
                        )
            elif fg_items is not None:
                result.add(file, "hermit.fallback_gift.items", "expected a mapping")
        elif fallback_gift is not None:
            result.add(file, "hermit.fallback_gift", "expected a mapping")

        pools = hermit.get("pools")
        if isinstance(pools, dict):
            for pool_name, pool_keys in pools.items():
                if not isinstance(pool_keys, list) or not pool_keys:
                    result.add(file, f"hermit.pools.{pool_name}", "expected a non-empty list")
                    continue
                for idx, g_key in enumerate(pool_keys):
                    if not isinstance(g_key, str) or not g_key.strip():
                        result.add(file, f"hermit.pools.{pool_name}[{idx}]", f"invalid guest key {g_key!r}")
                    elif hermit_guest_keys is not None and g_key not in hermit_guest_keys:
                        result.add(file, f"hermit.pools.{pool_name}[{idx}]", f"unknown hermit guest key '{g_key}'")
        elif pools is not None:
            result.add(file, "hermit.pools", "expected a mapping")

        for chance_map_name in ("spawn_chance_by_tier", "tick_chance_by_tier", "deplete_chance_by_tier"):
            cmap = hermit.get(chance_map_name)
            if isinstance(cmap, dict):
                for raw_tier, prob in cmap.items():
                    if isinstance(raw_tier, bool):
                        result.add(file, f"hermit.{chance_map_name}.{raw_tier}", "invalid tier key")
                        continue
                    try:
                        tier = int(raw_tier)
                    except (TypeError, ValueError):
                        result.add(file, f"hermit.{chance_map_name}.{raw_tier}", "invalid tier key")
                        continue
                    if tier not in valid_tiers:
                        result.add(
                            file,
                            f"hermit.{chance_map_name}.{raw_tier}",
                            f"tier must be in 1..{max_tier}, got {tier}",
                        )
                    if not _is_finite_number(prob) or not (0.0 <= float(prob) <= 1.0):
                        result.add(
                            file,
                            f"hermit.{chance_map_name}.{raw_tier}",
                            f"expected finite probability in [0, 1], got {prob!r}",
                        )
            elif cmap is not None:
                result.add(file, f"hermit.{chance_map_name}", "expected a mapping")

        pool_weights_by_tier = hermit.get("pool_weights_by_tier")
        if isinstance(pool_weights_by_tier, dict):
            defined_pools = set(pools.keys()) if isinstance(pools, dict) else None
            for raw_tier, weight_map in pool_weights_by_tier.items():
                if isinstance(raw_tier, bool):
                    result.add(file, f"hermit.pool_weights_by_tier.{raw_tier}", "invalid tier key")
                    continue
                try:
                    tier = int(raw_tier)
                except (TypeError, ValueError):
                    result.add(file, f"hermit.pool_weights_by_tier.{raw_tier}", "invalid tier key")
                    continue
                if tier not in valid_tiers:
                    result.add(
                        file,
                        f"hermit.pool_weights_by_tier.{raw_tier}",
                        f"tier must be in 1..{max_tier}, got {tier}",
                    )
                    continue
                tpath = f"hermit.pool_weights_by_tier.{tier}"
                if not isinstance(weight_map, dict) or not weight_map:
                    result.add(file, tpath, "expected a non-empty mapping of pool weights")
                    continue
                total_weight = 0
                for pool_name, weight in weight_map.items():
                    if defined_pools is not None and pool_name not in defined_pools:
                        result.add(file, f"{tpath}.{pool_name}", f"unknown hermit pool '{pool_name}'")
                    if isinstance(weight, bool) or not isinstance(weight, int) or weight < 0:
                        result.add(file, f"{tpath}.{pool_name}", f"expected non-negative int, got {weight!r}")
                    else:
                        total_weight += weight
                if total_weight <= 0:
                    result.add(file, tpath, "total pool weight must be > 0")
        elif pool_weights_by_tier is not None:
            result.add(file, "hermit.pool_weights_by_tier", "expected a mapping")
    elif hermit is not None:
        result.add(file, "hermit", "expected a mapping")

    garrisons = data.get("garrisons")
    if isinstance(garrisons, dict):
        seen_garrison_tiers: set[int] = set()
        for raw_tier, entry in garrisons.items():
            if isinstance(raw_tier, bool):
                result.add(file, f"garrisons.{raw_tier}", "invalid tier key")
                continue
            try:
                tier = int(raw_tier)
            except (TypeError, ValueError):
                result.add(file, f"garrisons.{raw_tier}", "invalid tier key")
                continue
            if tier not in valid_tiers:
                result.add(file, f"garrisons.{raw_tier}", f"tier must be in 1..{max_tier}, got {tier}")
                continue
            seen_garrison_tiers.add(tier)
            gpath = f"garrisons.{tier}"
            if not isinstance(entry, dict):
                result.add(file, gpath, "expected a mapping")
                continue
            first_clear_silver = entry.get("first_clear_silver")
            if first_clear_silver is not None and (
                isinstance(first_clear_silver, bool)
                or not isinstance(first_clear_silver, int)
                or first_clear_silver < 0
            ):
                result.add(
                    file, f"{gpath}.first_clear_silver", f"expected non-negative int, got {first_clear_silver!r}"
                )
            guests_list = entry.get("enemy_guests")
            if not isinstance(guests_list, list) or not guests_list:
                result.add(file, f"{gpath}.enemy_guests", "expected a non-empty list")
            else:
                for idx, g_entry in enumerate(guests_list):
                    g_key = (
                        g_entry
                        if isinstance(g_entry, str)
                        else (g_entry.get("key") if isinstance(g_entry, dict) else None)
                    )
                    if not isinstance(g_key, str) or not g_key.strip():
                        result.add(file, f"{gpath}.enemy_guests[{idx}]", "missing guest key")
                    elif guest_keys is not None and g_key not in guest_keys:
                        result.add(file, f"{gpath}.enemy_guests[{idx}]", f"unknown guest key '{g_key}'")
            enemy_troops = entry.get("enemy_troops")
            if isinstance(enemy_troops, dict):
                for t_key, qty in enemy_troops.items():
                    if troop_keys is not None and t_key not in troop_keys:
                        result.add(file, f"{gpath}.enemy_troops.{t_key}", f"unknown troop key '{t_key}'")
                    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                        result.add(file, f"{gpath}.enemy_troops.{t_key}", f"expected positive int, got {qty!r}")
            elif enemy_troops is not None:
                result.add(file, f"{gpath}.enemy_troops", "expected a mapping")
            enemy_tech = entry.get("enemy_technology")
            if isinstance(enemy_tech, dict):
                t_level = enemy_tech.get("level")
                if t_level is not None and (isinstance(t_level, bool) or not isinstance(t_level, int) or t_level < 0):
                    result.add(file, f"{gpath}.enemy_technology.level", f"expected non-negative int, got {t_level!r}")
                g_level = enemy_tech.get("guest_level")
                if g_level is not None and (isinstance(g_level, bool) or not isinstance(g_level, int) or g_level <= 0):
                    result.add(file, f"{gpath}.enemy_technology.guest_level", f"expected positive int, got {g_level!r}")
                g_bonus = enemy_tech.get("guest_bonus")
                if g_bonus is not None and (not _is_finite_number(g_bonus) or float(g_bonus) < 0):
                    result.add(
                        file,
                        f"{gpath}.enemy_technology.guest_bonus",
                        f"expected non-negative finite number, got {g_bonus!r}",
                    )
                tech_levels = enemy_tech.get("levels")
                if isinstance(tech_levels, dict):
                    for tk, tv in tech_levels.items():
                        if isinstance(tv, bool) or not isinstance(tv, int) or tv < 0:
                            result.add(
                                file,
                                f"{gpath}.enemy_technology.levels.{tk}",
                                f"expected non-negative int, got {tv!r}",
                            )
                elif tech_levels is not None:
                    result.add(file, f"{gpath}.enemy_technology.levels", "expected a mapping")
            elif enemy_tech is not None:
                result.add(file, f"{gpath}.enemy_technology", "expected a mapping")
        for missing_tier in sorted(valid_tiers - seen_garrison_tiers):
            result.add(file, "garrisons", f"missing garrison spec for tier {missing_tier}")
    elif garrisons is not None:
        result.add(file, "garrisons", "expected a mapping")

    templates = data.get("templates")
    if isinstance(templates, list):
        _check_unique_keys(templates, "key", result=result, file=file, context="templates")
        covered_tiers: set[int] = set()
        for idx, tpl in enumerate(templates):
            tpath = f"templates[{idx}]"
            if not isinstance(tpl, dict):
                result.add(file, tpath, "expected a mapping")
                continue
            _check_required_fields(tpl, ["key", "name", "tier"], result=result, file=file, path=tpath)
            raw_tier = tpl.get("tier")
            if isinstance(raw_tier, bool) or not isinstance(raw_tier, int) or raw_tier not in valid_tiers:
                result.add(file, f"{tpath}.tier", f"expected integer tier in 1..{max_tier}, got {raw_tier!r}")
            else:
                covered_tiers.add(raw_tier)
            node_kind = tpl.get("node_kind", "mixed")
            if node_kind not in valid_node_kinds:
                result.add(file, f"{tpath}.node_kind", f"invalid node_kind '{node_kind}'")
            tpl_weight = tpl.get("weight")
            if tpl_weight is not None and (
                isinstance(tpl_weight, bool) or not isinstance(tpl_weight, int) or tpl_weight <= 0
            ):
                result.add(file, f"{tpath}.weight", f"expected a positive integer, got {tpl_weight!r}")

            hourly_resources = tpl.get("hourly_resources")
            if isinstance(hourly_resources, dict):
                for res_key, rate in hourly_resources.items():
                    if res_key not in valid_resources:
                        result.add(file, f"{tpath}.hourly_resources.{res_key}", f"unknown resource '{res_key}'")
                    if not _is_finite_number(rate) or float(rate) < 0:
                        result.add(
                            file, f"{tpath}.hourly_resources.{res_key}", f"expected non-negative number, got {rate!r}"
                        )
            elif hourly_resources is not None:
                result.add(file, f"{tpath}.hourly_resources", "expected a mapping")

            hourly_items = tpl.get("hourly_items")
            if isinstance(hourly_items, dict):
                for item_key, rate in hourly_items.items():
                    if item_keys is not None and item_key not in item_keys:
                        result.add(file, f"{tpath}.hourly_items.{item_key}", f"unknown item_key '{item_key}'")
                    if not _is_finite_number(rate) or float(rate) < 0:
                        result.add(
                            file, f"{tpath}.hourly_items.{item_key}", f"expected non-negative number, got {rate!r}"
                        )
            elif hourly_items is not None:
                result.add(file, f"{tpath}.hourly_items", "expected a mapping")

            hourly_item_pools = tpl.get("hourly_item_pools")
            if isinstance(hourly_item_pools, list):
                for p_idx, pool in enumerate(hourly_item_pools):
                    ppath = f"{tpath}.hourly_item_pools[{p_idx}]"
                    if not isinstance(pool, dict):
                        result.add(file, ppath, "expected a mapping")
                        continue
                    pool_key = pool.get("key")
                    if not isinstance(pool_key, str) or not pool_key.strip():
                        result.add(file, f"{ppath}.key", "expected a non-empty string")
                    rate = pool.get("rate_per_hour")
                    if rate is None or not _is_finite_number(rate) or float(rate) <= 0:
                        result.add(file, f"{ppath}.rate_per_hour", f"expected positive number, got {rate!r}")
                    p_items = pool.get("items")
                    if not isinstance(p_items, list) or not p_items:
                        result.add(file, f"{ppath}.items", "expected a non-empty list")
                    else:
                        for ik_idx, ik in enumerate(p_items):
                            if not isinstance(ik, str) or not ik.strip():
                                result.add(file, f"{ppath}.items[{ik_idx}]", f"invalid item_key {ik!r}")
                            elif item_keys is not None and ik not in item_keys:
                                result.add(file, f"{ppath}.items[{ik_idx}]", f"unknown item_key '{ik}'")
            elif hourly_item_pools is not None:
                result.add(file, f"{tpath}.hourly_item_pools", "expected a list")
        for missing_tier in sorted(valid_tiers - covered_tiers):
            result.add(file, "templates", f"missing templates for tier {missing_tier}")
    elif templates is not None:
        result.add(file, "templates", "expected a list")

    return result
