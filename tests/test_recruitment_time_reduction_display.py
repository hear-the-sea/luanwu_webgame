from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.template.loader import render_to_string
from django.utils.html import strip_tags

from core.config import MANOR
from gameplay.constants import BuildingKeys
from gameplay.models.manor import CITANG_RECRUITMENT_SPEED_BONUS_PER_LEVEL, TRAINING_SPEED_BONUS_PER_LEVEL, Manor
from gameplay.selectors import troop_recruitment as selector
from gameplay.services.manor.troop_capacity import MANOR_TROOP_CAPACITY, TROOP_BANK_CAPACITY
from gameplay.services.recruitment.recruitment import calculate_recruitment_duration


@pytest.mark.parametrize(
    ("training", "citang", "expected_percent"),
    [(1.0, 1.0, 0), (1.25, 1.0, 20), (1.0, 2.0, 50), (1.5, 1.25, 46), (1.3, 2.2, 65)],
)
def test_recruitment_time_reduction_matches_actual_duration(monkeypatch, training, citang, expected_percent):
    manor = SimpleNamespace(
        guard_training_speed_multiplier=training,
        citang_recruitment_speed_multiplier=citang,
        get_building_level=lambda _key: 10,
    )
    for name, value in {
        "has_active_recruitment": False,
        "get_recruitment_options": [],
        "get_active_recruitments": [],
        "get_player_troops": [],
        "get_manor_troop_used_space": 0,
        "get_manor_troop_remaining_space": MANOR_TROOP_CAPACITY,
        "get_troop_bank_used_space": 0,
        "get_troop_bank_remaining_space": TROOP_BANK_CAPACITY,
    }.items():
        monkeypatch.setattr(selector, name, lambda _manor, value=value: value)
    monkeypatch.setattr(
        "gameplay.services.recruitment.recruitment.scale_duration",
        lambda duration, **_kwargs: duration,
    )

    context = selector.get_troop_recruitment_context(manor, selected_category="all")
    duration = calculate_recruitment_duration(1_000_000, manor)

    assert context["speed_bonus_percent"] == expected_percent
    assert abs(context["speed_bonus_percent"] - (1 - duration / 1_000_000) * 100) < 1
    text = "".join(strip_tags(render_to_string("gameplay/troop_recruitment.html", context)).split())
    if expected_percent:
        assert f"时间-{expected_percent}%" in text
    else:
        assert "时间-" not in text
    assert "速度-" not in text


def test_troop_recruitment_speed_curve_and_tier_base_durations(monkeypatch):
    assert TRAINING_SPEED_BONUS_PER_LEVEL == MANOR.TRAINING_SPEED_BONUS_PER_LEVEL
    assert TRAINING_SPEED_BONUS_PER_LEVEL == pytest.approx(0.5 / 9)

    levels = {BuildingKeys.LIANGGONG_CHANG: 10, BuildingKeys.CITANG: 5}
    max_manor = SimpleNamespace(get_building_level=lambda key: levels.get(key, 0))
    training_mult = Manor.guard_training_speed_multiplier.fget(max_manor)
    citang_mult = Manor.citang_recruitment_speed_multiplier.fget(max_manor)
    assert training_mult == 1.5
    assert citang_mult == 1.0 + 4 * CITANG_RECRUITMENT_SPEED_BONUS_PER_LEVEL == 1.25

    max_manor.guard_training_speed_multiplier = training_mult
    max_manor.citang_recruitment_speed_multiplier = citang_mult
    monkeypatch.setattr(
        "gameplay.services.recruitment.recruitment.scale_duration",
        lambda duration, **_kwargs: duration,
    )

    data = yaml.safe_load(Path("data/troop_templates.yaml").read_text(encoding="utf-8"))
    expected_base_by_tech_level = {0: 30, 1: 45, 3: 75, 5: 120, 7: 210}
    expected_max_by_tech_level = {0: 16, 1: 24, 3: 40, 5: 64, 7: 112}

    checked = 0
    for troop in data["troops"]:
        recruit = troop.get("recruit") or {}
        if recruit.get("guild_only"):
            continue
        tech_level = int(recruit.get("tech_level", 0))
        base_duration = int(recruit["base_duration"])
        assert base_duration == expected_base_by_tech_level[tech_level], troop["key"]
        assert calculate_recruitment_duration(base_duration, max_manor) == expected_max_by_tech_level[tech_level]
        checked += 1

    assert checked == 21
