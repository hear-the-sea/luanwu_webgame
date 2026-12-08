import pytest

from core.utils.yaml_validators import get_supported_yaml_configs, validate_arena_ring_rules
from gameplay.services.arena import ring_rules


@pytest.fixture(autouse=True)
def reset_rules_cache():
    ring_rules.clear_ring_rules_cache()
    yield
    ring_rules.clear_ring_rules_cache()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "bad",
        {"daily_challenges": True, "tenure_seconds": -1, "max_guests": 0},
    ],
)
def test_malformed_rules_use_safe_defaults(monkeypatch, raw):
    monkeypatch.setattr(ring_rules, "load_yaml_data", lambda *a, **k: raw)
    rules = ring_rules.load_ring_rules()
    assert rules["tenure_seconds"] == 7200
    assert rules["cooldown_seconds"] == 600
    assert rules["challenge_cooldown_seconds"] == 600
    assert rules["max_tenure_challenges"] == 2
    assert rules["daily_challenges"] == 10
    assert rules["max_guests"] == 20


def test_yaml_matches_active_defaults_without_legacy_reward_keys():
    rules = ring_rules.load_ring_rules()
    assert all(rules[key] == value for key, value in ring_rules.DEFAULT_RULES.items())
    for legacy_key in (
        "daily_time_coins",
        "daily_defense_rewards",
        "daily_streak_coins",
        "daily_break_streak_coins",
        "daily_streak_chunqiu_coins",
        "inspection_cost",
        "streak_tiers",
        "chunqiu_streak_tiers",
    ):
        assert legacy_key not in rules


def test_zero_cooldown_cache_clear_and_return_copy(monkeypatch):
    raw = {"cooldown_seconds": 0}
    monkeypatch.setattr(ring_rules, "load_yaml_data", lambda *a, **k: raw)
    rules = ring_rules.load_ring_rules()
    assert rules["cooldown_seconds"] == 0
    rules["tenure_seconds"] = 0
    assert ring_rules.load_ring_rules()["tenure_seconds"] == 7200
    raw["cooldown_seconds"] = 30
    assert ring_rules.load_ring_rules()["cooldown_seconds"] == 0
    ring_rules.clear_ring_rules_cache()
    assert ring_rules.load_ring_rules()["cooldown_seconds"] == 30


def test_ring_yaml_schema_uses_runtime_defaults_and_supports_partial_overrides():
    assert "arena_ring_rules.yaml" in get_supported_yaml_configs()
    assert validate_arena_ring_rules(ring_rules.DEFAULT_RULES).is_valid
    assert validate_arena_ring_rules({}).is_valid
    assert validate_arena_ring_rules({"cooldown_seconds": 0}).is_valid
    assert validate_arena_ring_rules({"daily_challenges": 12, "max_guests": 15}).is_valid


@pytest.mark.parametrize(
    "rules",
    [
        None,
        [],
        {"daily_challenges": True},
        {"max_guests": 1.5},
        {"tenure_seconds": 0},
        {"cooldown_seconds": -1},
        {"daily_challanges": 10},
        {"daily_streak_coins": 210},
        {"daily_defense_rewards": 10},
        {"inspection_cost": 200000},
    ],
)
def test_ring_yaml_schema_rejects_invalid_and_legacy_keys(rules):
    assert not validate_arena_ring_rules(rules).is_valid
