"""Verify the production recruitment draw's complete integer range and replay behavior."""

import random
from collections import Counter

import pytest

from guests.utils.recruitment_utils import (
    can_recruit_orange_with_prestige,
    choose_rarity,
    get_orange_recruitment_min_prestige,
    get_recruitment_rarity_distribution,
    resolve_orange_weight_for_prestige,
)


class FixedRoll:
    def __init__(self, roll):
        self.roll = roll

    def randint(self, lower, upper):
        assert (lower, upper) == (1, 1_000_000)
        assert lower <= self.roll <= upper
        return self.roll


@pytest.mark.parametrize(
    "roll, expected",
    [
        (1, "orange"),
        (150, "orange"),
        (151, "hermit"),
        (450, "hermit"),
        (451, "purple"),
        (1050, "purple"),
        (1051, "blue"),
        (3550, "blue"),
        (3551, "green"),
        (10550, "green"),
        (10551, "gray"),
        (60550, "gray"),
        (60551, "black"),
        (1_000_000, "black"),
    ],
)
def test_actual_draw_boundaries(roll, expected):
    assert choose_rarity(FixedRoll(roll)) == expected


def test_every_possible_roll_has_exact_configured_coverage():
    # 穷举全部一百万个整数，排除端点重叠、漏区间与零权重误命中。
    counts = Counter(choose_rarity(FixedRoll(roll)) for roll in range(1, 1_000_001))
    assert counts == {
        "orange": 150,
        "hermit": 300,
        "purple": 600,
        "blue": 2500,
        "green": 7000,
        "gray": 50000,
        "black": 939450,
    }
    total, _, distribution = get_recruitment_rarity_distribution()
    assert total == sum(weight for _, weight in distribution) == 1_000_000


def test_seed_replays_draws_without_reseeding_each_candidate():
    def draw_batch(seed):
        rng = random.Random(seed)
        return [choose_rarity(rng) for _ in range(10_000)]

    first = draw_batch(20261017)
    assert first == draw_batch(20261017)
    assert first != draw_batch(20261018)
    assert len(set(first)) > 1


@pytest.mark.parametrize(
    "prestige, expected_weight",
    [
        (0, 0),
        (1999, 0),
        (2000, 50),
        (5000, 75),
        (8000, 100),
        (19000, 125),
        (30000, 150),
        (45000, 175),
        (60000, 200),
        (90000, 225),
        (120000, 250),
        (180000, 275),
        (240000, 300),
        (500000, 300),
    ],
)
def test_orange_weight_scales_smoothly_with_prestige_and_locks_below_threshold(prestige, expected_weight):
    assert get_orange_recruitment_min_prestige() == 2000
    assert resolve_orange_weight_for_prestige(prestige) == expected_weight
    assert can_recruit_orange_with_prestige(prestige) is (expected_weight > 0)

    total, _, distribution = get_recruitment_rarity_distribution(prestige=prestige)
    dist_map = dict(distribution)
    assert total == 1_000_000
    assert sum(weight for _, weight in distribution) == 1_000_000
    assert dist_map["orange"] == expected_weight
    assert dist_map["purple"] == 600
    assert dist_map["hermit"] == 300
    assert dist_map["blue"] == 2500
    assert dist_map["green"] == 7000
    assert dist_map["gray"] == 50000
    assert dist_map["black"] == 1_000_000 - (expected_weight + 300 + 600 + 2500 + 7000 + 50000)


def test_low_prestige_full_roll_range_never_produces_orange():
    assert choose_rarity(FixedRoll(1), prestige=1999) == "hermit"
    assert choose_rarity(FixedRoll(1), prestige=2000) == "orange"
    assert choose_rarity(FixedRoll(50), prestige=2000) == "orange"
    assert choose_rarity(FixedRoll(51), prestige=2000) == "hermit"
    assert choose_rarity(FixedRoll(300), prestige=240000) == "orange"
    assert choose_rarity(FixedRoll(301), prestige=240000) == "hermit"
