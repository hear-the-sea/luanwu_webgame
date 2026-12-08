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
