from __future__ import annotations

from io import StringIO

import pytest
from django.conf import settings
from django.core.management import call_command

from core.utils.yaml_validators import get_supported_yaml_configs


@pytest.mark.django_db
def test_validate_yaml_configs_reports_all_supported_files():
    """Default data directory YAML files should all have schema coverage."""
    stdout = StringIO()

    call_command(
        "validate_yaml_configs",
        data_dir=str(settings.BASE_DIR / "data"),
        dry_run=True,
        stdout=stdout,
    )

    output = stdout.getvalue()
    assert "Validated" in output
    assert "supported YAML config file" in output
    assert "Skipped YAML files without schema coverage" not in output


def test_supported_yaml_configs_include_recent_runtime_and_template_files():
    supported = set(get_supported_yaml_configs())

    assert "arena_coop_rules.yaml" in supported
    assert "arena_coop_special_skills.yaml" in supported
    assert "arena_trial.yaml" in supported
    assert "guild_mission_templates.yaml" in supported
    assert "guild_weekly_boss.yaml" in supported
    assert "jail_persuasion_profiles.yaml" in supported
    assert "luanwu_shop.yaml" in supported


def test_validate_yaml_configs_strict_coverage_fails_for_unsupported_files(tmp_path):
    for filename in get_supported_yaml_configs():
        (tmp_path / filename).write_text("{}", encoding="utf-8")
    (tmp_path / "unsupported.yaml").write_text("key: value\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="1"):
        call_command("validate_yaml_configs", data_dir=str(tmp_path), strict_coverage=True)


def test_item_catalog_respects_explicit_sources_without_items_dir(tmp_path):
    from core.game_data.item_catalog import load_item_templates_payload, resolve_item_fragment_paths
    from core.utils.yaml_validators import validate_all_configs

    index_path = tmp_path / "item_templates.yaml"
    index_path.write_text("sources:\n  - missing_fragment.yaml\nitems: []\n", encoding="utf-8")

    fragments = resolve_item_fragment_paths(index_path, {"sources": ["missing_fragment.yaml"], "items": []})
    assert fragments == [(tmp_path / "missing_fragment.yaml").resolve()]

    with pytest.raises(FileNotFoundError):
        load_item_templates_payload(index_path, raise_on_error=True)

    # Relative data_dir should also report missing declared fragments cleanly.
    result = validate_all_configs(tmp_path)
    assert any("missing_fragment.yaml" in str(err) for err in result.errors)


def test_validate_virtual_player_names_rejects_empty_and_missing_required_keys():
    from core.utils.yaml_validators import validate_virtual_player_names

    empty_result = validate_virtual_player_names({})
    assert not empty_result.is_valid
    messages = [str(err) for err in empty_result.errors]
    for required_key in (
        "legacy_robotic_markers",
        "legacy_encyclopedia_exact",
        "valid_lao_words",
        "estate_diversity_suffixes",
        "colloquial_lead_chars",
        "franchise_by_name",
        "base_diversity_caps",
    ):
        assert any(required_key in msg for msg in messages)


def test_validate_all_configs_rejects_invalid_guest_and_hermit_keys_in_map_resource_nodes(tmp_path):
    import yaml

    from core.utils.yaml_validators import validate_all_configs

    real_data_dir = settings.BASE_DIR / "data"
    for entry in real_data_dir.iterdir():
        if entry.name == "map_resource_nodes.yaml":
            continue
        (tmp_path / entry.name).symlink_to(entry)

    nodes_cfg = yaml.safe_load((real_data_dir / "map_resource_nodes.yaml").read_text(encoding="utf-8"))
    nodes_cfg["garrisons"][1]["enemy_guests"][0]["key"] = "nonexistent_garrison_guest_key"
    nodes_cfg["hermit"]["pools"]["junior"].append("nonexistent_hermit_guest_key")
    (tmp_path / "map_resource_nodes.yaml").write_text(
        yaml.safe_dump(nodes_cfg, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    result = validate_all_configs(tmp_path)
    assert not result.is_valid
    error_texts = [str(err) for err in result.errors]
    assert any("nonexistent_garrison_guest_key" in text for text in error_texts)
    assert any("nonexistent_hermit_guest_key" in text for text in error_texts)


def test_validate_map_resource_nodes_hardened_schema_and_malformed_containers():
    from core.utils.yaml_validators.rules import validate_map_resource_nodes

    malformed = {
        "rules": {},
        "gathering_multiplier": {},
        "spawning": {
            "tier_weights": "not-a-dict",
            "tier_limits": {
                1: {"min": 1, "max": 5, "min_when_total_gte": -1},
                2: {"min": 1, "max": 5, "min_when_total_gte": True},
            },
        },
        "hermit": {
            "fallback_gift": {"resources": ["bad"], "items": 123},
            "pools": "not-a-dict",
            "spawn_chance_by_tier": {99: 0.5},
            "tick_chance_by_tier": {"bad": 0.1},
            "deplete_chance_by_tier": {0: 0.2},
        },
        "garrisons": {
            1: {"enemy_guests": ["g1"], "enemy_troops": "bad"},
        },
        "templates": [
            {
                "key": "t1_bad",
                "name": "异常点",
                "tier": 1,
                "hourly_resources": ["bad"],
                "hourly_items": "bad",
                "hourly_item_pools": [
                    {"key": "", "rate_per_hour": 1.0, "items": ["ok_item"]},
                ],
            },
            {
                "key": "t2_bad_pools",
                "name": "异常池",
                "tier": 2,
                "hourly_item_pools": 123,
            },
        ],
    }

    result = validate_map_resource_nodes(malformed)
    assert not result.is_valid
    messages = [str(err) for err in result.errors]
    assert any("missing tier_limits spec for tier 3" in msg for msg in messages)
    assert any("min_when_total_gte" in msg for msg in messages)
    assert any("spawn_chance_by_tier.99" in msg for msg in messages)
    assert any("tick_chance_by_tier.bad" in msg for msg in messages)
    assert any("deplete_chance_by_tier.0" in msg for msg in messages)
    assert any("hourly_item_pools[0].key" in msg for msg in messages)
    assert any("hourly_resources" in msg for msg in messages)
    assert any("hourly_items" in msg for msg in messages)
    assert any("hourly_item_pools" in msg and "expected a list" in msg for msg in messages)


def test_validate_map_resource_nodes_and_forge_reforge_strict_field_checks():
    from core.utils.yaml_validators.gear import validate_forge_reforge
    from core.utils.yaml_validators.rules import validate_map_resource_nodes

    bad_rn = {
        "rules": {"protected_max_open_tier": 9},
        "spawning": {
            "tier_limits": {t: {"min": 0, "max": 2} for t in range(1, 9)},
        },
        "hermit": {
            "max_active_global": 0,
            "global_cooldown_seconds": -1,
            "pity_boost_after_seconds": -5,
            "pity_boost_multiplier": 0.5,
            "personal_cooldown_days": -1,
            "mail_expire_days": 0,
            "tick_interval_seconds": 30,
            "max_ticks_per_node": -2,
            "pools": {"junior": ["h1"]},
            "pool_weights_by_tier": {
                1: {"nonexistent_pool": 10},
                2: {"junior": 0},
                9: {"junior": 1},
            },
        },
        "garrisons": {
            t: {
                "first_clear_silver": -10 if t == 1 else 1000,
                "enemy_guests": ["g1"],
                "enemy_technology": (
                    {"level": -1, "guest_level": 0, "guest_bonus": -0.2, "levels": {"wolf": -1}} if t == 1 else {}
                ),
            }
            for t in range(1, 9)
        },
        "templates": [
            {
                "key": f"t{t}",
                "name": f"矿{t}",
                "tier": t,
                "weight": 0 if t == 1 else 10,
                "hourly_item_pools": (
                    [{"key": "p1", "rate_per_hour": 1.0, "items": ["missing_item"]}] if t == 1 else []
                ),
            }
            for t in range(1, 9)
        ],
    }

    rn_res = validate_map_resource_nodes(bad_rn, item_keys={"known_item"}, guest_keys={"g1"}, hermit_guest_keys={"h1"})
    rn_msgs = [str(err) for err in rn_res.errors]
    assert any("rules.protected_max_open_tier" in msg for msg in rn_msgs)
    assert any("hermit.max_active_global" in msg for msg in rn_msgs)
    assert any("hermit.tick_interval_seconds" in msg for msg in rn_msgs)
    assert any("hermit.pity_boost_multiplier" in msg for msg in rn_msgs)
    assert any("hermit.pool_weights_by_tier.1.nonexistent_pool" in msg for msg in rn_msgs)
    assert any("hermit.pool_weights_by_tier.2" in msg and "total pool weight" in msg for msg in rn_msgs)
    assert any("hermit.pool_weights_by_tier.9" in msg for msg in rn_msgs)
    assert any("garrisons.1.first_clear_silver" in msg for msg in rn_msgs)
    assert any("garrisons.1.enemy_technology.level" in msg for msg in rn_msgs)
    assert any("garrisons.1.enemy_technology.guest_level" in msg for msg in rn_msgs)
    assert any("garrisons.1.enemy_technology.guest_bonus" in msg for msg in rn_msgs)
    assert any("garrisons.1.enemy_technology.levels.wolf" in msg for msg in rn_msgs)
    assert any("templates[0].weight" in msg for msg in rn_msgs)
    assert any("templates[0].hourly_item_pools[0].items[0]" in msg for msg in rn_msgs)

    reforge_res = validate_forge_reforge(
        {
            "supported_rarities": ["green"],
            "costs_by_rarity": {"green": {"gold_bar": 1}},
            "rarity_labels": {"green": "", "mythic": "神话"},
            "rarity_order": {"green": True, "mythic": 9},
        },
        item_keys={"gold_bar"},
    )
    reforge_msgs = [str(err) for err in reforge_res.errors]
    assert any("rarity_labels.green" in msg for msg in reforge_msgs)
    assert any("rarity_labels.mythic" in msg for msg in reforge_msgs)
    assert any("rarity_order.green" in msg for msg in reforge_msgs)
    assert any("rarity_order.mythic" in msg for msg in reforge_msgs)
