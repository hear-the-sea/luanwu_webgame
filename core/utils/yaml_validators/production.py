"""Validators for ranch, stable, guest skills/growth, and technology YAML configs."""

from __future__ import annotations

import math

from battle.active_config import ACTIVE_OPTION_KEYS, VALID_ACTIVE_SUPPORT_EFFECTS, VALID_SUPPORT_PARAMS_BY_EFFECT
from core.config import RARITY_ORDER

from .base import ValidationResult, _check_in, _check_positive, _check_required_fields, _check_type, _check_unique_keys

# ---------------------------------------------------------------------------
# Schema: ranch_production.yaml
# ---------------------------------------------------------------------------


def _validate_grain_production_yaml(
    data: dict,
    *,
    file: str,
    item_keys: set[str] | None = None,
) -> ValidationResult:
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

        if item_keys is not None and item_key not in item_keys:
            result.add(file, path, f"production key '{item_key}' not found in item_templates.yaml")

        _check_required_fields(item_data, ["grain_cost", "base_duration"], result=result, file=file, path=path)

        grain_cost = item_data.get("grain_cost")
        if grain_cost is not None:
            _check_type(grain_cost, (int, float), result=result, file=file, path=path, field_name="grain_cost")
            _check_positive(grain_cost, result=result, file=file, path=path, field_name="grain_cost", allow_zero=False)

        base_duration = item_data.get("base_duration")
        if base_duration is not None:
            _check_type(base_duration, int, result=result, file=file, path=path, field_name="base_duration")
            _check_positive(
                base_duration, result=result, file=file, path=path, field_name="base_duration", allow_zero=False
            )

    return result


def validate_ranch_production(data: dict, *, file: str = "ranch_production.yaml") -> ValidationResult:
    return _validate_grain_production_yaml(data, file=file)


# ---------------------------------------------------------------------------
# Schema: stable_production.yaml
# ---------------------------------------------------------------------------


def validate_stable_production(
    data: dict,
    *,
    file: str = "stable_production.yaml",
    item_keys: set[str] | None = None,
) -> ValidationResult:
    return _validate_grain_production_yaml(data, file=file, item_keys=item_keys)


# ---------------------------------------------------------------------------
# Schema: guest_skills.yaml
# ---------------------------------------------------------------------------

VALID_SKILL_RARITIES = set(RARITY_ORDER)
VALID_SKILL_KINDS = {"active", "passive"}
VALID_PASSIVE_TIMINGS = {
    "battle_start",
    "round_start",
    "action_before",
    "action_end",
    "attack_before",
    "hit_taken",
    "attack_after",
}
VALID_PASSIVE_CONDITION_KEYS = {
    "hp_ratio_lt",
    "hp_ratio_lte",
    "hp_ratio_gt",
    "hp_ratio_gte",
    "self_is_boss",
    "self_template_in",
    "target_kind_is",
    "state_present",
    "state_absent",
    "ally_alive_template_count_gte",
    "ally_alive_template_count_lte",
}
VALID_PASSIVE_EFFECT_TYPES = {
    "enrage",
    "set_counter",
    "add_true_damage",
    "heal_ratio",
    "lose_hp_ratio",
    "modify_outgoing_damage",
    "modify_incoming_damage",
    "modify_target_weight",
    "random_extra_target_true_damage",
    "set_softcap",
    "set_reflect",
    "set_state",
    "emit_log",
}
VALID_PASSIVE_TARGET_SCOPES = {"self", "allies"}
VALID_PASSIVE_MODIFIER_SCOPES = {"battle", "round", "action"}
PASSIVE_MODIFIER_EFFECT_TYPES = {
    "set_counter",
    "add_true_damage",
    "modify_outgoing_damage",
    "modify_incoming_damage",
    "modify_target_weight",
    "set_softcap",
    "set_reflect",
}
PASSIVE_ALLOWED_MODIFIER_SCOPES_BY_TIMING = {
    "battle_start": {"battle"},
    "round_start": {"battle", "round"},
    "action_before": VALID_PASSIVE_MODIFIER_SCOPES,
    "action_end": VALID_PASSIVE_MODIFIER_SCOPES,
    "attack_before": VALID_PASSIVE_MODIFIER_SCOPES,
    "hit_taken": VALID_PASSIVE_MODIFIER_SCOPES,
    "attack_after": VALID_PASSIVE_MODIFIER_SCOPES,
}


def _validate_passive_effects(
    effects: list[dict],
    *,
    timing: str | None,
    result: ValidationResult,
    file: str,
    path: str,
) -> None:
    for effect_idx, effect in enumerate(effects):
        effect_path = f"{path}.effects[{effect_idx}]"
        if not isinstance(effect, dict):
            result.add(file, effect_path, "expected a mapping")
            continue

        effect_type = effect.get("type")
        if effect_type is None:
            result.add(file, effect_path, "missing required field 'type'")
        else:
            _check_in(
                effect_type,
                VALID_PASSIVE_EFFECT_TYPES,
                result=result,
                file=file,
                path=effect_path,
                field_name="type",
            )

        modifier_scope = effect.get("scope")
        if effect_type == "enrage":
            from battle.passive_transformations import validate_enrage_effect

            try:
                validate_enrage_effect(effect)
            except AssertionError as exc:
                result.add(file, effect_path, str(exc))
        if effect_type == "set_counter":
            for key, upper in (("chance", 1.0), ("damage_multiplier", None)):
                value = effect.get(key)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                    or (upper is not None and value > upper)
                ):
                    result.add(file, effect_path, f"invalid counter '{key}'")
        if modifier_scope is not None:
            if not isinstance(modifier_scope, str) or not modifier_scope.strip():
                result.add(file, effect_path, "field 'scope' expected non-empty string")
            else:
                _check_in(
                    modifier_scope,
                    VALID_PASSIVE_MODIFIER_SCOPES,
                    result=result,
                    file=file,
                    path=effect_path,
                    field_name="scope",
                )
                if effect_type not in PASSIVE_MODIFIER_EFFECT_TYPES:
                    result.add(file, effect_path, f"effect '{effect_type}' does not support modifier scope")
                allowed_scopes = PASSIVE_ALLOWED_MODIFIER_SCOPES_BY_TIMING.get(timing or "")
                if allowed_scopes is not None and modifier_scope not in allowed_scopes:
                    result.add(
                        file,
                        effect_path,
                        f"scope '{modifier_scope}' is not supported for timing '{timing}'",
                    )

        target_scope = effect.get("target_scope")
        if target_scope is not None:
            _check_in(
                target_scope,
                VALID_PASSIVE_TARGET_SCOPES,
                result=result,
                file=file,
                path=effect_path,
                field_name="target_scope",
            )

        target_template_in = effect.get("target_template_in")
        if target_template_in is not None:
            if not isinstance(target_template_in, list):
                result.add(file, effect_path, "field 'target_template_in' expected list")
            else:
                for item_idx, item in enumerate(target_template_in):
                    if not isinstance(item, str) or not item.strip():
                        result.add(
                            file,
                            f"{effect_path}.target_template_in[{item_idx}]",
                            "expected a non-empty string",
                        )

        target_kind_is = effect.get("target_kind_is")
        if target_kind_is is not None and (not isinstance(target_kind_is, str) or not target_kind_is.strip()):
            result.add(file, effect_path, "field 'target_kind_is' expected non-empty string")


def _validate_support_params(
    support_params: object,
    *,
    support_effect: object,
    result: ValidationResult,
    file: str,
    path: str,
) -> None:
    if not isinstance(support_params, dict):
        result.add(file, path, "expected a mapping")
        return
    allowed_keys = VALID_SUPPORT_PARAMS_BY_EFFECT.get(support_effect) if isinstance(support_effect, str) else None
    if support_effect is None:
        result.add(file, path, "support_params requires a valid support_effect")
    int_keys = {
        "duration_rounds",
        "duration_actions",
        "bond_ally_duration_actions",
        "max_charges",
        "armor_break_rounds",
        "self_vuln_rounds",
    }
    ratio_keys = {
        "heavy_dr_threshold",
        "qi_dmg_base",
        "qi_dmg_cap",
        "zheng_dr_mult",
        "zheng_heal_hp_cap",
        "bond_ally_dmg_bonus",
        "dr_mult",
        "bond_dr_mult",
        "heal_hp_cap",
        "bond_heal_hp_cap",
        "share_ratio",
        "min_protector_hp_ratio",
        "vuln_bonus",
        "bond_vuln_bonus",
        "self_vuln_bonus",
        "bully_dmg_bonus",
        "timid_dmg_penalty",
    }
    strict_positive_keys = {"weight_mult", "qi_dmg_int_div", "bond_heal_mult"}
    for param_key, param_val in support_params.items():
        param_path = f"{path}.{param_key}"
        if allowed_keys is not None and param_key not in allowed_keys:
            result.add(file, param_path, f"unsupported support_param for support_effect '{support_effect}'")
            continue
        if isinstance(param_val, bool) or not isinstance(param_val, (int, float)) or not math.isfinite(param_val):
            result.add(file, param_path, "expected finite number")
            continue
        if param_key in int_keys:
            if not isinstance(param_val, int) or param_val <= 0:
                result.add(file, param_path, "expected positive integer")
        elif param_key in ratio_keys:
            if param_key == "timid_dmg_penalty":
                if float(param_val) <= 0.0 or float(param_val) > 0.9:
                    result.add(file, param_path, "expected number in (0, 0.9]")
            elif float(param_val) <= 0.0 or float(param_val) > 1.0:
                result.add(file, param_path, "expected number in (0, 1]")
        elif param_key in strict_positive_keys:
            if float(param_val) <= 0.0:
                result.add(file, param_path, "expected positive number")
        elif float(param_val) < 0.0:
            result.add(file, param_path, "expected non-negative number")

    def _is_valid_number(value: object) -> bool:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)

    if _is_valid_number(support_params.get("qi_dmg_base")) and _is_valid_number(support_params.get("qi_dmg_cap")):
        if float(support_params["qi_dmg_base"]) > float(support_params["qi_dmg_cap"]):
            result.add(file, f"{path}.qi_dmg_base", "must not exceed qi_dmg_cap")
    if _is_valid_number(support_params.get("qi_luck_base")) and _is_valid_number(support_params.get("qi_luck_cap")):
        if float(support_params["qi_luck_base"]) > float(support_params["qi_luck_cap"]):
            result.add(file, f"{path}.qi_luck_base", "must not exceed qi_luck_cap")


def _validate_passive_config(
    passive_config: dict,
    *,
    result: ValidationResult,
    file: str,
    path: str,
    kind: object = None,
) -> None:
    active = passive_config.get("active")
    if active is not None:
        if not isinstance(active, dict):
            result.add(file, f"{path}.active", "expected a mapping")
        else:
            support_effect_val = active.get("support_effect")
            for key, value in active.items():
                option_path = f"{path}.active.{key}"
                if key not in ACTIVE_OPTION_KEYS:
                    result.add(file, option_path, "unsupported active option")
                elif key == "target_priority":
                    if not isinstance(value, str) or value not in {
                        "lowest_hp_ratio",
                        "lowest_hp_guest",
                        "highest_defense_guest",
                        "highest_agility",
                        "highest_attack_unsilenced_guest",
                    }:
                        result.add(
                            file,
                            option_path,
                            "expected 'lowest_hp_ratio', 'lowest_hp_guest', 'highest_defense_guest', "
                            "'highest_agility', or 'highest_attack_unsilenced_guest'",
                        )
                elif key == "support_effect":
                    if kind == "passive":
                        result.add(file, option_path, "support_effect is only allowed on active skills")
                    elif not isinstance(value, str) or value not in VALID_ACTIVE_SUPPORT_EFFECTS:
                        result.add(file, option_path, "unsupported active support_effect")
                elif key == "normal_round_only":
                    if not isinstance(value, bool):
                        result.add(file, option_path, "expected boolean")
                elif key == "cooldown_rounds":
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        result.add(file, option_path, "expected non-negative integer")
                elif key == "support_params":
                    _validate_support_params(
                        value,
                        support_effect=support_effect_val,
                        result=result,
                        file=file,
                        path=option_path,
                    )
                elif (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                    or (
                        key in {"trigger_chance", "target_priority_chance", "execute_hp_ratio", "execute_hp_ratio_lt"}
                        and value > 1
                    )
                ):
                    result.add(file, option_path, "expected finite non-negative number within the option range")
            execute_thresholds = {"execute_hp_ratio", "execute_hp_ratio_lt"}.intersection(active)
            if len(execute_thresholds) > 1:
                result.add(file, f"{path}.active", "only one execute HP threshold is allowed")
            if bool(execute_thresholds) != ("execute_multiplier" in active):
                result.add(
                    file, f"{path}.active", "execute HP threshold and execute_multiplier must be provided together"
                )
    if "speed_suppression" in passive_config:
        speed_cfg = passive_config.get("speed_suppression")
        if not isinstance(speed_cfg, dict):
            result.add(file, f"{path}.speed_suppression", "expected a mapping")
        else:
            allowed_keys = {"scale", "max_reduction"}
            for key, value in speed_cfg.items():
                opt_path = f"{path}.speed_suppression.{key}"
                if key not in allowed_keys:
                    result.add(file, opt_path, f"unsupported speed_suppression key: {key!r}")
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    result.add(file, opt_path, "expected finite number")
                    continue
                if key == "scale" and value < 0:
                    result.add(file, opt_path, "expected non-negative number")
                elif key == "max_reduction" and not (0.0 <= float(value) <= 1.0):
                    result.add(file, opt_path, "expected number between 0 and 1")
    if "agility_suppression" in passive_config:
        agi_cfg = passive_config.get("agility_suppression")
        if not isinstance(agi_cfg, dict):
            result.add(file, f"{path}.agility_suppression", "expected a mapping")
        else:
            allowed_keys = {
                "enemy_agility_cap",
                "scale",
                "max_bonus",
                "base_slow_chance",
                "fast_slow_chance",
                "slow_duration",
            }
            for key, value in agi_cfg.items():
                opt_path = f"{path}.agility_suppression.{key}"
                if key not in allowed_keys:
                    result.add(file, opt_path, f"unsupported agility_suppression key: {key!r}")
                    continue
                if key == "slow_duration":
                    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                        result.add(file, opt_path, "expected positive integer")
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    result.add(file, opt_path, "expected finite number")
                    continue
                if key == "enemy_agility_cap" and value <= 0:
                    result.add(file, opt_path, "expected positive number")
                elif key == "scale" and value < 0:
                    result.add(file, opt_path, "expected non-negative number")
                elif key == "max_bonus" and not (0.0 <= float(value) <= 2.0):
                    result.add(file, opt_path, "expected number between 0 and 2")
                elif key in {"base_slow_chance", "fast_slow_chance"} and not (0.0 <= float(value) <= 1.0):
                    result.add(file, opt_path, "expected number between 0 and 1")
    triggers = passive_config.get("triggers")
    if triggers is None:
        return
    if not isinstance(triggers, list):
        result.add(file, f"{path}.triggers", "expected a list")
        return

    for trigger_idx, trigger in enumerate(triggers):
        trigger_path = f"{path}.triggers[{trigger_idx}]"
        if not isinstance(trigger, dict):
            result.add(file, trigger_path, "expected a mapping")
            continue

        timing = trigger.get("timing")
        if timing is not None and (not isinstance(timing, str) or not timing.strip()):
            result.add(file, trigger_path, "field 'timing' expected non-empty string")
        elif isinstance(timing, str):
            _check_in(timing, VALID_PASSIVE_TIMINGS, result=result, file=file, path=trigger_path, field_name="timing")

        if "chance" in trigger:
            chance = trigger.get("chance")
            _check_type(chance, (int, float), result=result, file=file, path=trigger_path, field_name="chance")
            if isinstance(chance, bool):
                result.add(file, trigger_path, "field 'chance' expected int | float, got bool")
            elif isinstance(chance, (int, float)) and not (0.0 <= float(chance) <= 1.0):
                result.add(file, trigger_path, f"field 'chance' must be between 0 and 1, got {chance}")

        conditions = trigger.get("conditions")
        if conditions is not None and not isinstance(conditions, dict):
            result.add(file, trigger_path, "field 'conditions' expected mapping")
        elif isinstance(conditions, dict):
            for condition_key in conditions:
                _check_in(
                    condition_key,
                    VALID_PASSIVE_CONDITION_KEYS,
                    result=result,
                    file=file,
                    path=f"{trigger_path}.conditions",
                    field_name=str(condition_key),
                )

        effects = trigger.get("effects")
        if effects is None:
            result.add(file, trigger_path, "missing required field 'effects'")
            continue
        if not isinstance(effects, list):
            result.add(file, f"{trigger_path}.effects", "expected a list")
            continue
        _validate_passive_effects(
            effects,
            timing=timing if isinstance(timing, str) else None,
            result=result,
            file=file,
            path=trigger_path,
        )
        if timing == "action_before":
            for effect_idx, effect in enumerate(effects):
                if (
                    isinstance(effect, dict)
                    and effect.get("type") == "random_extra_target_true_damage"
                    and effect.get("target_scope", "self") != "self"
                ):
                    result.add(
                        file,
                        f"{trigger_path}.effects[{effect_idx}]",
                        "effect 'random_extra_target_true_damage' only supports target_scope 'self'",
                    )
        elif isinstance(effects, list):
            for effect_idx, effect in enumerate(effects):
                if isinstance(effect, dict) and effect.get("type") == "random_extra_target_true_damage":
                    result.add(
                        file,
                        f"{trigger_path}.effects[{effect_idx}]",
                        "effect 'random_extra_target_true_damage' only supports timing 'action_before'",
                    )


def validate_guest_skills(data: dict, *, file: str = "guest_skills.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    skills = data.get("skills")
    if skills is None:
        result.add(file, "<root>", "missing required key 'skills'")
        return result

    if not isinstance(skills, list):
        result.add(file, "skills", "expected a list")
        return result

    _check_unique_keys(skills, "key", result=result, file=file, context="skills")

    for idx, skill in enumerate(skills):
        path = f"skills[{idx}]"
        if not isinstance(skill, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(skill, ["key", "name", "rarity"], result=result, file=file, path=path)

        rarity = skill.get("rarity")
        if rarity is not None:
            _check_in(rarity, VALID_SKILL_RARITIES, result=result, file=file, path=path, field_name="rarity")

        kind = skill.get("kind")
        if kind is not None:
            _check_in(kind, VALID_SKILL_KINDS, result=result, file=file, path=path, field_name="kind")

        base_power = skill.get("base_power")
        if base_power is not None:
            _check_type(base_power, (int, float), result=result, file=file, path=path, field_name="base_power")
            _check_positive(base_power, result=result, file=file, path=path, field_name="base_power")

        base_probability = skill.get("base_probability")
        if base_probability is not None:
            _check_type(
                base_probability, (int, float), result=result, file=file, path=path, field_name="base_probability"
            )
            if isinstance(base_probability, (int, float)) and not (0.0 <= base_probability <= 1.0):
                result.add(file, path, f"field 'base_probability' must be between 0 and 1, got {base_probability}")

        targets = skill.get("targets")
        if targets is not None:
            _check_type(targets, int, result=result, file=file, path=path, field_name="targets")
            _check_positive(targets, result=result, file=file, path=path, field_name="targets", allow_zero=False)

        required_level = skill.get("required_level")
        if required_level is not None:
            _check_type(required_level, int, result=result, file=file, path=path, field_name="required_level")
            _check_positive(
                required_level, result=result, file=file, path=path, field_name="required_level", allow_zero=False
            )

        for field_name in ("required_force", "required_intellect", "required_defense", "required_agility"):
            required_value = skill.get(field_name)
            if required_value is None:
                continue
            _check_type(required_value, int, result=result, file=file, path=path, field_name=field_name)
            _check_positive(
                required_value, result=result, file=file, path=path, field_name=field_name, allow_zero=False
            )

        passive_config = skill.get("passive_config")
        if passive_config is not None:
            if isinstance(passive_config, dict):
                _validate_passive_config(
                    passive_config,
                    result=result,
                    file=file,
                    path=f"{path}.passive_config",
                    kind=skill.get("kind"),
                )
            else:
                result.add(file, f"{path}.passive_config", "expected a mapping")

        formula = skill.get("damage_formula")
        if isinstance(formula, dict) and "ally_min" in formula:
            term = formula["ally_min"]
            valid = isinstance(term, dict) and set(term) == {"stats", "coefficient"}
            stats = term.get("stats") if valid else None
            coefficient = term.get("coefficient") if valid else None
            valid = (
                valid
                and isinstance(stats, list)
                and len(stats) == 2
                and all(
                    isinstance(stat, str)
                    and stat in {"attack", "defense", "force", "intellect", "agility", "luck", "hp"}
                    for stat in stats
                )
                and stats[0] != stats[1]
                and isinstance(coefficient, (int, float))
                and not isinstance(coefficient, bool)
            )
            try:
                valid = valid and isinstance(coefficient, (int, float)) and math.isfinite(coefficient)
            except OverflowError:
                valid = False
            if not valid:
                result.add(
                    file,
                    f"{path}.damage_formula.ally_min",
                    "expected two distinct known stats and a finite coefficient",
                )

    return result


# ---------------------------------------------------------------------------
# Schema: guest_growth_rules.yaml
# ---------------------------------------------------------------------------

VALID_GROWTH_RARITIES = set(RARITY_ORDER)
VALID_GROWTH_ARCHETYPES = {"military", "civil"}


def validate_guest_growth_rules(data: dict, *, file: str = "guest_growth_rules.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    # Validate rarity_hp_profiles
    hp_profiles = data.get("rarity_hp_profiles")
    if hp_profiles is not None:
        if not isinstance(hp_profiles, dict):
            result.add(file, "rarity_hp_profiles", "expected a mapping")
        else:
            for rarity, profile in hp_profiles.items():
                path = f"rarity_hp_profiles.{rarity}"
                if rarity not in VALID_GROWTH_RARITIES:
                    result.add(file, path, f"unknown rarity '{rarity}'")
                if not isinstance(profile, dict):
                    result.add(file, path, "expected a mapping")
                    continue
                base = profile.get("base")
                if base is not None:
                    _check_type(base, (int, float), result=result, file=file, path=path, field_name="base")
                    _check_positive(base, result=result, file=file, path=path, field_name="base", allow_zero=False)

    # Validate rarity_skill_point_gains
    skill_point_gains = data.get("rarity_skill_point_gains")
    if skill_point_gains is not None:
        if not isinstance(skill_point_gains, dict):
            result.add(file, "rarity_skill_point_gains", "expected a mapping")
        else:
            for rarity, gain in skill_point_gains.items():
                path = f"rarity_skill_point_gains.{rarity}"
                if rarity not in VALID_GROWTH_RARITIES:
                    result.add(file, path, f"unknown rarity '{rarity}'")
                if not isinstance(gain, (int, float)) or gain < 0:
                    result.add(file, path, f"expected a non-negative number, got {gain!r}")

    # Validate rarity_attribute_growth_range
    growth_ranges = data.get("rarity_attribute_growth_range")
    if growth_ranges is not None:
        if not isinstance(growth_ranges, dict):
            result.add(file, "rarity_attribute_growth_range", "expected a mapping")
        else:
            for rarity, growth_range in growth_ranges.items():
                path = f"rarity_attribute_growth_range.{rarity}"
                if rarity not in VALID_GROWTH_RARITIES:
                    result.add(file, path, f"unknown rarity '{rarity}'")
                if not isinstance(growth_range, list) or len(growth_range) != 2:
                    result.add(file, path, "expected a list of [min, max]")

    # Validate archetype_attribute_weights
    archetype_weights = data.get("archetype_attribute_weights")
    if archetype_weights is not None:
        if not isinstance(archetype_weights, dict):
            result.add(file, "archetype_attribute_weights", "expected a mapping")
        else:
            for archetype, weights in archetype_weights.items():
                path = f"archetype_attribute_weights.{archetype}"
                if archetype not in VALID_GROWTH_ARCHETYPES:
                    result.add(file, path, f"unknown archetype '{archetype}'")
                if not isinstance(weights, dict):
                    result.add(file, path, "expected a mapping of attribute weights")

    return result


# ---------------------------------------------------------------------------
# Schema: technology_templates.yaml
# ---------------------------------------------------------------------------

VALID_TECH_CATEGORIES = {"basic", "martial", "production"}


def _validate_technology_upgrade_budget_fields(
    value: dict,
    *,
    result: ValidationResult,
    file: str,
    path: str,
) -> None:
    for field_name in ("upgrade_time_budget", "upgrade_cost_budget"):
        field_value = value.get(field_name)
        if field_value is None:
            continue
        _check_type(field_value, (int, float), result=result, file=file, path=path, field_name=field_name)
        _check_positive(field_value, result=result, file=file, path=path, field_name=field_name, allow_zero=False)

    for field_name in ("time_curve", "cost_curve"):
        field_value = value.get(field_name)
        if field_value is None:
            continue
        _check_type(field_value, (int, float), result=result, file=file, path=path, field_name=field_name)
        _check_positive(field_value, result=result, file=file, path=path, field_name=field_name, allow_zero=False)
        if isinstance(field_value, (int, float)) and field_value < 1:
            result.add(file, f"{path}.{field_name}", "must be greater than or equal to 1")


def validate_technology_templates(data: dict, *, file: str = "technology_templates.yaml") -> ValidationResult:
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add(file, "<root>", "expected a mapping at root level")
        return result

    upgrade_profiles = data.get("upgrade_profiles")
    if upgrade_profiles is not None:
        if not isinstance(upgrade_profiles, dict):
            result.add(file, "upgrade_profiles", "expected a mapping")
        else:
            for profile_key, profile in upgrade_profiles.items():
                profile_path = f"upgrade_profiles.{profile_key}"
                if not isinstance(profile, dict):
                    result.add(file, profile_path, "expected a mapping")
                    continue
                _validate_technology_upgrade_budget_fields(
                    profile,
                    result=result,
                    file=file,
                    path=profile_path,
                )

    # Validate categories section
    categories = data.get("categories")
    if categories is not None:
        if not isinstance(categories, list):
            result.add(file, "categories", "expected a list")
        else:
            _check_unique_keys(categories, "key", result=result, file=file, context="categories")
            for idx, cat in enumerate(categories):
                cat_path = f"categories[{idx}]"
                if not isinstance(cat, dict):
                    result.add(file, cat_path, "expected a mapping")
                    continue
                _check_required_fields(cat, ["key", "name"], result=result, file=file, path=cat_path)

    # Validate technologies list
    technologies = data.get("technologies")
    if technologies is None:
        result.add(file, "<root>", "missing required key 'technologies'")
        return result

    if not isinstance(technologies, list):
        result.add(file, "technologies", "expected a list")
        return result

    _check_unique_keys(technologies, "key", result=result, file=file, context="technologies")

    for idx, tech in enumerate(technologies):
        path = f"technologies[{idx}]"
        if not isinstance(tech, dict):
            result.add(file, path, "expected a mapping")
            continue

        _check_required_fields(
            tech,
            ["key", "name", "category", "effect_type", "max_level", "base_cost"],
            result=result,
            file=file,
            path=path,
        )

        category = tech.get("category")
        if category is not None:
            _check_in(category, VALID_TECH_CATEGORIES, result=result, file=file, path=path, field_name="category")

        max_level = tech.get("max_level")
        if max_level is not None:
            _check_type(max_level, int, result=result, file=file, path=path, field_name="max_level")
            _check_positive(max_level, result=result, file=file, path=path, field_name="max_level", allow_zero=False)

        base_cost = tech.get("base_cost")
        if base_cost is not None:
            _check_type(base_cost, (int, float), result=result, file=file, path=path, field_name="base_cost")
            _check_positive(base_cost, result=result, file=file, path=path, field_name="base_cost", allow_zero=False)

        _validate_technology_upgrade_budget_fields(
            tech,
            result=result,
            file=file,
            path=path,
        )

        effect_per_level = tech.get("effect_per_level")
        if effect_per_level is not None:
            _check_type(
                effect_per_level, (int, float), result=result, file=file, path=path, field_name="effect_per_level"
            )

    return result
