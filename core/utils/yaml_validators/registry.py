"""High-level registry: validate all YAML configs at once."""

from __future__ import annotations

import logging
from pathlib import Path

from core.game_data.item_catalog import load_item_templates_payload, resolve_item_fragment_paths
from core.utils.yaml_loader import load_yaml_data

from .activities import validate_arena_ladder, validate_arena_trial, validate_guild_weekly_boss
from .base import ValidationResult
from .gear import (
    validate_forge_blueprints,
    validate_forge_decompose,
    validate_forge_equipment,
    validate_forge_reforge,
    validate_luanwu_shop,
    validate_shop_items,
    validate_smithy_production,
)
from .jail_persuasion import validate_jail_persuasion_profiles
from .production import (
    validate_guest_growth_rules,
    validate_guest_skills,
    validate_ranch_production,
    validate_stable_production,
    validate_technology_templates,
)
from .rules import (
    validate_arena_coop_rules,
    validate_arena_rewards,
    validate_arena_ring_rules,
    validate_arena_rules,
    validate_auction_items,
    validate_guild_rules,
    validate_map_resource_nodes,
    validate_recruitment_rarity_weights,
    validate_trade_market_rules,
    validate_warehouse_production,
)
from .season import validate_season_campaign, validate_season_rules
from .templates import (
    validate_building_templates,
    validate_guest_templates,
    validate_guild_mission_templates,
    validate_item_templates,
    validate_mission_templates,
    validate_troop_templates,
)
from .virtual_players import validate_virtual_player_names, validate_virtual_player_raids, validate_virtual_players

logger = logging.getLogger(__name__)

SUPPORTED_YAML_CONFIGS = (
    "item_templates.yaml",
    "building_templates.yaml",
    "guest_templates.yaml",
    "troop_templates.yaml",
    "mission_templates.yaml",
    "qiannv_rescue.yaml",
    "forge_equipment.yaml",
    "shop_items.yaml",
    "luanwu_shop.yaml",
    "arena_rules.yaml",
    "arena_ring_rules.yaml",
    "arena_coop_rules.yaml",
    "arena_ladder.yaml",
    "arena_trial.yaml",
    "trade_market_rules.yaml",
    "warehouse_production.yaml",
    "auction_items.yaml",
    "forge_blueprints.yaml",
    "forge_decompose.yaml",
    "forge_reforge.yaml",
    "guest_skills.yaml",
    "arena_coop_special_skills.yaml",
    "recruitment_rarity_weights.yaml",
    "arena_rewards.yaml",
    "smithy_production.yaml",
    "ranch_production.yaml",
    "stable_production.yaml",
    "guild_rules.yaml",
    "guest_growth_rules.yaml",
    "technology_templates.yaml",
    "guild_mission_templates.yaml",
    "guild_weekly_boss.yaml",
    "virtual_players.yaml",
    "virtual_player_names.yaml",
    "virtual_player_raids.yaml",
    "jail_persuasion_profiles.yaml",
    "season_rules.yaml",
    "season_campaign.yaml",
    "map_resource_nodes.yaml",
)


def _derive_forge_blueprint_rarities(
    blueprints_data: dict | None,
    item_metadata: dict[str, tuple[str, str, bool]] | None,
) -> set[str] | None:
    if not isinstance(blueprints_data, dict) or item_metadata is None:
        return None

    recipes = blueprints_data.get("recipes")
    if not isinstance(recipes, list):
        return None

    rarities: set[str] = set()
    for recipe in recipes:
        if not isinstance(recipe, dict):
            continue
        blueprint_key = recipe.get("blueprint_key")
        result_item_key = recipe.get("result_item_key")
        if not isinstance(blueprint_key, str) or not blueprint_key.startswith("blueprint_"):
            continue
        if not isinstance(result_item_key, str):
            continue

        blueprint_metadata = item_metadata.get(blueprint_key)
        result_metadata = item_metadata.get(result_item_key)
        if blueprint_metadata is None or result_metadata is None:
            continue
        blueprint_effect_type, blueprint_rarity, blueprint_tradeable = blueprint_metadata
        result_effect_type, result_rarity, _result_tradeable = result_metadata
        if blueprint_effect_type != "tool" or not blueprint_tradeable:
            continue
        if not result_effect_type.startswith("equip_") or blueprint_rarity != result_rarity:
            continue
        rarities.add(blueprint_rarity)
    return rarities


def _iter_guest_rows_from_payload(payload: dict) -> list[dict]:
    rows: list[dict] = []
    heroes = payload.get("heroes")
    if isinstance(heroes, dict):
        for group in heroes.values():
            if isinstance(group, list):
                rows.extend(row for row in group if isinstance(row, dict))
    elif isinstance(heroes, list):
        rows.extend(row for row in heroes if isinstance(row, dict))
    for fallback_key in ("guests", "templates"):
        fallback = payload.get(fallback_key)
        if isinstance(fallback, list):
            rows.extend(row for row in fallback if isinstance(row, dict))
    return rows


def validate_all_configs(data_dir: str | Path) -> ValidationResult:
    """Load and validate all YAML config files from the data directory."""
    data_path = Path(data_dir)
    result = ValidationResult()

    def _load(filename: str) -> dict | None:
        filepath = data_path / filename
        if not filepath.exists():
            result.add(filename, "<file>", f"file not found: {filepath}")
            return None
        data = load_yaml_data(filepath, logger=logger, context=f"validate {filename}", default=None)
        if data is None:
            result.add(filename, "<file>", "failed to load YAML or file is empty")
            return None
        return data

    # Load all configs (item_templates.yaml automatically aggregates data/items/*.yaml when present)
    item_data = _load("item_templates.yaml")
    if isinstance(item_data, dict):
        fragment_paths = resolve_item_fragment_paths(data_path / "item_templates.yaml", item_data)
        if fragment_paths:
            resolved_data_path = data_path.resolve()
            for frag_path in fragment_paths:
                rel_name = (
                    str(frag_path.relative_to(resolved_data_path))
                    if frag_path.is_relative_to(resolved_data_path)
                    else frag_path.name
                )
                if not frag_path.exists():
                    result.add(rel_name, "<file>", f"file not found: {frag_path}")
                    continue
                frag_data = load_yaml_data(frag_path, logger=logger, context=f"validate {rel_name}", default=None)
                if not isinstance(frag_data, dict) or not isinstance(frag_data.get("items"), list):
                    result.add(rel_name, "<file>", "expected mapping with an 'items' list")
            item_data = load_item_templates_payload(
                data_path / "item_templates.yaml",
                logger_override=logger,
                context="validate item_templates.yaml",
            )
    building_data = _load("building_templates.yaml")
    guest_data = _load("guest_templates.yaml")
    troop_data = _load("troop_templates.yaml")
    mission_data = _load("mission_templates.yaml")
    rescue_data = _load("qiannv_rescue.yaml")
    forge_data = _load("forge_equipment.yaml")
    shop_data = _load("shop_items.yaml")
    luanwu_shop_data = _load("luanwu_shop.yaml")
    arena_data = _load("arena_rules.yaml")
    arena_ring_data = _load("arena_ring_rules.yaml")
    arena_coop_data = _load("arena_coop_rules.yaml")
    arena_ladder_data = _load("arena_ladder.yaml")
    arena_trial_data = _load("arena_trial.yaml")
    trade_data = _load("trade_market_rules.yaml")
    warehouse_data = _load("warehouse_production.yaml")
    auction_data = _load("auction_items.yaml")
    blueprints_data = _load("forge_blueprints.yaml")
    decompose_data = _load("forge_decompose.yaml")
    reforge_data = _load("forge_reforge.yaml")
    skills_data = _load("guest_skills.yaml")
    arena_coop_skills_data = _load("arena_coop_special_skills.yaml")
    rarity_weights_data = _load("recruitment_rarity_weights.yaml")
    arena_rewards_data = _load("arena_rewards.yaml")
    smithy_data = _load("smithy_production.yaml")
    ranch_data = _load("ranch_production.yaml")
    stable_data = _load("stable_production.yaml")
    guild_data = _load("guild_rules.yaml")
    growth_data = _load("guest_growth_rules.yaml")
    tech_data = _load("technology_templates.yaml")
    guild_mission_data = _load("guild_mission_templates.yaml")
    guild_weekly_boss_data = _load("guild_weekly_boss.yaml")
    virtual_players_data = _load("virtual_players.yaml")
    virtual_player_names_data = _load("virtual_player_names.yaml")
    virtual_player_raids_data = _load("virtual_player_raids.yaml")
    jail_persuasion_data = _load("jail_persuasion_profiles.yaml")
    season_rules_data = _load("season_rules.yaml")
    season_campaign_data = _load("season_campaign.yaml")
    map_resource_nodes_data = _load("map_resource_nodes.yaml")

    # Build cross-reference key sets for referential integrity checks
    item_keys: set[str] | None = None
    item_rarities: dict[str, str] | None = None
    item_metadata: dict[str, tuple[str, str, bool]] | None = None
    if item_data is not None:
        result.merge(validate_item_templates(item_data))
        items_list = item_data.get("items") or []
        if isinstance(items_list, list):
            item_keys = {str(item["key"]) for item in items_list if isinstance(item, dict) and item.get("key")}
            item_rarities = {
                str(item["key"]): str(item.get("rarity") or "gray")
                for item in items_list
                if isinstance(item, dict) and item.get("key")
            }
            item_metadata = {
                str(item["key"]): (
                    str(item.get("effect_type") or ""),
                    str(item.get("rarity") or "gray"),
                    bool(item.get("tradeable", False)),
                )
                for item in items_list
                if isinstance(item, dict) and item.get("key")
            }

    forge_blueprint_rarities = _derive_forge_blueprint_rarities(blueprints_data, item_metadata)

    troop_keys: set[str] | None = None
    if troop_data is not None:
        result.merge(validate_troop_templates(troop_data))
        troops_list = troop_data.get("troops") or []
        if isinstance(troops_list, list):
            troop_keys = {str(troop["key"]) for troop in troops_list if isinstance(troop, dict) and troop.get("key")}

    if building_data is not None:
        result.merge(validate_building_templates(building_data))

    guest_keys: set[str] | None = None
    hermit_guest_keys: set[str] | None = None
    if guest_data is not None:
        result.merge(validate_guest_templates(guest_data))
        collected_guest_keys: set[str] = set()
        collected_hermit_keys: set[str] = set()

        def _collect_guest_payload(payload: dict, *, force_hermit: bool = False) -> None:
            for g_row in _iter_guest_rows_from_payload(payload):
                raw_key = g_row.get("key")
                if not isinstance(raw_key, str) or not raw_key.strip():
                    continue
                g_key = raw_key.strip()
                collected_guest_keys.add(g_key)
                if force_hermit or bool(g_row.get("is_hermit", False)):
                    collected_hermit_keys.add(g_key)

        if isinstance(guest_data, dict):
            _collect_guest_payload(guest_data, force_hermit=False)
        guests_dir = data_path / "guests"
        if guests_dir.is_dir():
            for g_file in sorted(guests_dir.glob("*.yaml")):
                g_payload = load_yaml_data(
                    g_file, logger=logger, context=f"validate guests/{g_file.name}", default=None
                )
                if isinstance(g_payload, dict):
                    _collect_guest_payload(g_payload, force_hermit=(g_file.name == "hermits.yaml"))
        if collected_guest_keys:
            guest_keys = collected_guest_keys
        if collected_hermit_keys:
            hermit_guest_keys = collected_hermit_keys

    if mission_data is not None:
        result.merge(
            validate_mission_templates(
                mission_data, item_keys=item_keys, item_rarities=item_rarities, troop_keys=troop_keys
            )
        )

    if rescue_data is not None:
        file = "qiannv_rescue.yaml"
        if not isinstance(rescue_data, dict) or set(rescue_data) != {
            "enemy_guests",
            "enemy_troops",
            "enemy_technology",
        }:
            result.add(file, "<root>", "expected enemy_guests, enemy_troops and enemy_technology")
        else:
            variant = {"key": "qiannv_youhun", "name": "枉死城抢亲", **rescue_data}
            result.merge(validate_mission_templates({"missions": [variant]}, file=file, troop_keys=troop_keys))

    if forge_data is not None:
        result.merge(validate_forge_equipment(forge_data, item_keys=item_keys))

    if shop_data is not None:
        result.merge(validate_shop_items(shop_data, item_keys=item_keys))

    if luanwu_shop_data is not None:
        result.merge(validate_luanwu_shop(luanwu_shop_data, item_keys=item_keys))

    if arena_data is not None:
        result.merge(validate_arena_rules(arena_data))

    if arena_ring_data is not None:
        result.merge(validate_arena_ring_rules(arena_ring_data))

    if arena_coop_data is not None:
        result.merge(validate_arena_coop_rules(arena_coop_data))

    if arena_ladder_data is not None:
        result.merge(validate_arena_ladder(arena_ladder_data, item_keys=item_keys))

    if arena_trial_data is not None:
        result.merge(validate_arena_trial(arena_trial_data, item_keys=item_keys, troop_keys=troop_keys))

    if trade_data is not None:
        result.merge(validate_trade_market_rules(trade_data, item_keys=item_keys))

    if warehouse_data is not None:
        result.merge(validate_warehouse_production(warehouse_data))

    if auction_data is not None:
        result.merge(validate_auction_items(auction_data, item_keys=item_keys))

    if blueprints_data is not None:
        result.merge(validate_forge_blueprints(blueprints_data, item_keys=item_keys, item_metadata=item_metadata))

    if decompose_data is not None:
        result.merge(validate_forge_decompose(decompose_data))

    if reforge_data is not None:
        result.merge(validate_forge_reforge(reforge_data, item_keys=item_keys))

    if skills_data is not None:
        result.merge(validate_guest_skills(skills_data))

    if arena_coop_skills_data is not None:
        result.merge(validate_guest_skills(arena_coop_skills_data, file="arena_coop_special_skills.yaml"))

    if rarity_weights_data is not None:
        result.merge(validate_recruitment_rarity_weights(rarity_weights_data))

    if arena_rewards_data is not None:
        result.merge(
            validate_arena_rewards(
                arena_rewards_data,
                item_keys=item_keys,
                forge_blueprint_rarities=forge_blueprint_rarities,
            )
        )

    if smithy_data is not None:
        result.merge(validate_smithy_production(smithy_data))

    if ranch_data is not None:
        result.merge(validate_ranch_production(ranch_data))

    if stable_data is not None:
        result.merge(validate_stable_production(stable_data, item_keys=item_keys))

    if guild_data is not None:
        result.merge(validate_guild_rules(guild_data))

    if growth_data is not None:
        result.merge(validate_guest_growth_rules(growth_data))

    if tech_data is not None:
        result.merge(validate_technology_templates(tech_data))

    if guild_mission_data is not None:
        result.merge(validate_guild_mission_templates(guild_mission_data))

    if guild_weekly_boss_data is not None:
        result.merge(validate_guild_weekly_boss(guild_weekly_boss_data, item_keys=item_keys, troop_keys=troop_keys))

    if virtual_players_data is not None:
        result.merge(validate_virtual_players(virtual_players_data))

    if virtual_player_names_data is not None:
        result.merge(validate_virtual_player_names(virtual_player_names_data))

    if virtual_player_raids_data is not None:
        result.merge(validate_virtual_player_raids(virtual_player_raids_data))

    if jail_persuasion_data is not None:
        result.merge(validate_jail_persuasion_profiles(jail_persuasion_data))

    if season_rules_data is not None:
        result.merge(validate_season_rules(season_rules_data))

    if season_campaign_data is not None:
        result.merge(validate_season_campaign(season_campaign_data))

    if map_resource_nodes_data is not None:
        result.merge(
            validate_map_resource_nodes(
                map_resource_nodes_data,
                item_keys=item_keys,
                troop_keys=troop_keys,
                guest_keys=guest_keys,
                hermit_guest_keys=hermit_guest_keys,
            )
        )

    return result


def get_supported_yaml_configs() -> tuple[str, ...]:
    """Return the YAML config filenames currently covered by schema validation."""
    return SUPPORTED_YAML_CONFIGS
