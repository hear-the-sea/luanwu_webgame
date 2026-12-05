"""Tests for natural, player-like virtual player manor naming."""

from __future__ import annotations

import random

from gameplay.services.manor.naming import validate_manor_name
from gameplay.services.virtual_player_core.identity import (
    build_manor_name_candidate,
    fallback_manor_name_candidate,
    select_manor_name_style,
)


def test_select_manor_name_style_covers_all_natural_styles() -> None:
    assert select_manor_name_style(0.05) == "everyday"
    assert select_manor_name_style(0.35) == "latin"
    assert select_manor_name_style(0.60) == "modern"
    assert select_manor_name_style(0.78) == "nickname"
    assert select_manor_name_style(0.95) == "classical"


def test_generated_virtual_manor_names_pass_validation_and_avoid_robotic_templates() -> None:
    rng = random.Random(20261204)
    samples: list[str] = []
    styles_seen: set[str] = set()
    for variant in range(3000):
        style = select_manor_name_style(rng.random())
        styles_seen.add(style)
        candidate = build_manor_name_candidate(rng, style=style, variant=variant)
        is_valid, error = validate_manor_name(candidate)
        assert is_valid, f"invalid candidate={candidate!r} style={style}: {error}"
        samples.append(candidate)

    for _ in range(500):
        fallback = fallback_manor_name_candidate(rng)
        is_valid, error = validate_manor_name(fallback)
        assert is_valid, f"invalid fallback={fallback!r}: {error}"

    assert styles_seen == {"everyday", "latin", "modern", "nickname", "classical"}
    assert any(name.isascii() for name in samples)
    assert any(name.endswith("的庄园") for name in samples)
    assert any(any(ch.isdigit() for ch in name) for name in samples)
    assert all("观察哨" not in name and "补给站" not in name and "枕霞" not in name for name in samples)
    for name in samples:
        if "_" in name:
            left, right = name.split("_", 1)
            assert left.lower() != right.lower(), f"self-duplicated latin name: {name!r}"
    assert len(set(samples)) >= 1500
