"""可招募门客分阶属性权重规范与 0118 数据迁移回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from guests.growth_rules import DEFAULT_GUEST_GROWTH_RULES, load_guest_growth_rules
from guests.models import GuestTemplate

ROOT = Path(__file__).resolve().parents[1]
GUESTS_DIR = ROOT / "data" / "guests"
LOW_RARITIES = frozenset({"black", "gray", "green", "red", "blue"})
HIGH_RARITIES = frozenset({"purple", "orange"})
WEIGHT_KEYS = ("force", "intellect", "defense", "agility")

migration_0118 = import_module("guests.migrations.0118_rebalance_guest_attribute_weights")


def _iter_recruitable_heroes() -> list[tuple[str, str, dict]]:
    rows: list[tuple[str, str, dict]] = []
    for path in sorted(GUESTS_DIR.glob("*.yaml")):
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for rarity, heroes in (payload.get("heroes") or {}).items():
            for hero in heroes or []:
                if not isinstance(hero, dict) or not hero.get("key"):
                    continue
                if hero.get("recruitable", True) is False:
                    continue
                rows.append((path.name, rarity, hero))
    return rows


def test_default_growth_rules_align_with_low_tier_off_stat_cap() -> None:
    loaded = load_guest_growth_rules()["archetype_attribute_weights"]
    defaults = DEFAULT_GUEST_GROWTH_RULES["archetype_attribute_weights"]
    assert loaded == defaults
    assert sum(loaded["military"].values()) == 100
    assert sum(loaded["civil"].values()) == 100
    assert loaded["military"]["intellect"] <= 15
    assert loaded["civil"]["force"] <= 15


def test_all_recruitable_guests_follow_tiered_attribute_weight_rules() -> None:
    heroes = _iter_recruitable_heroes()
    assert len(heroes) > 4000

    dual_counts = {("purple", "military"): 0, ("purple", "civil"): 0, ("orange", "military"): 0, ("orange", "civil"): 0}
    orange_profiles: dict[tuple[str, tuple[int, int, int, int]], str] = {}
    yaml_weights_by_key: dict[str, dict[str, int]] = {}

    for fname, rarity, hero in heroes:
        key = hero["key"]
        arch = hero["archetype"]
        weights = hero.get("attribute_weights")
        assert isinstance(weights, dict), f"{fname}:{key} missing attribute_weights"
        assert set(weights) == set(WEIGHT_KEYS), f"{fname}:{key} invalid keys {weights}"
        assert all(isinstance(v, int) and v > 0 for v in weights.values()), f"{fname}:{key} non-positive {weights}"
        assert sum(weights.values()) == 100, f"{fname}:{key} sum != 100: {weights}"
        yaml_weights_by_key[key] = weights

        force, intellect = weights["force"], weights["intellect"]
        defense, agility = weights["defense"], weights["agility"]
        off_stat = intellect if arch == "military" else force

        if arch == "military":
            assert force > intellect, f"{fname}:{key} military force <= intellect: {weights}"
        else:
            assert intellect > force, f"{fname}:{key} civil intellect <= force: {weights}"

        if rarity in LOW_RARITIES:
            assert off_stat <= 15, f"{fname}:{key} ({rarity} {arch}) off-stat > 15: {weights}"
            assert abs(force - intellect) > 10, f"{fname}:{key} ({rarity} {arch}) must not be dual-stat: {weights}"
        elif rarity in HIGH_RARITIES:
            if rarity == "orange":
                profile = (arch, (force, intellect, defense, agility))
                assert (
                    profile not in orange_profiles
                ), f"Duplicate orange attribute_weights {profile}: {orange_profiles[profile]} vs {key}"
                orange_profiles[profile] = key
            if abs(force - intellect) <= 10:
                assert defense + agility >= 34, f"{fname}:{key} dual-stat glass cannon (D+A<34): {weights}"
                dual_counts[(rarity, arch)] += 1
            else:
                assert off_stat <= 20, f"{fname}:{key} ({rarity} {arch}) non-dual off-stat > 20: {weights}"

    # 紫/橙双全档需具有合理规模且覆盖文武两系
    assert dual_counts[("orange", "military")] >= 8
    assert dual_counts[("orange", "civil")] >= 3
    assert dual_counts[("purple", "military")] >= 50
    assert dual_counts[("purple", "civil")] >= 40

    # 0118 迁移表与当前 YAML 完全一致，杜绝漂移
    for key, (_old_tuple, new_tuple) in migration_0118.WEIGHT_CHANGES.items():
        assert key in yaml_weights_by_key, f"0118 migration key not found in recruitable YAML: {key}"
        assert yaml_weights_by_key[key] == dict(zip(WEIGHT_KEYS, new_tuple)), f"0118 mismatch for {key}"


@pytest.mark.django_db
def test_migration_0118_updates_templates_and_conversions_idempotently_and_reverts() -> None:
    schema = SimpleNamespace(connection=connection)
    sample_key = "hist_sljnbc_0001"  # 曹操
    old_tuple, new_tuple = migration_0118.WEIGHT_CHANGES[sample_key]
    old_weights = dict(zip(WEIGHT_KEYS, old_tuple))
    new_weights = dict(zip(WEIGHT_KEYS, new_tuple))

    parent, _ = GuestTemplate.objects.update_or_create(
        key=sample_key,
        defaults={
            "name": "曹操",
            "archetype": "military",
            "rarity": "orange",
            "attribute_weights": dict(old_weights),
        },
    )
    converted_1, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_purple_{parent.pk}",
        defaults={
            "name": "曹操升阶一",
            "archetype": "military",
            "rarity": "purple",
            "recruitable": False,
            "attribute_weights": dict(old_weights),
        },
    )
    converted_2, _ = GuestTemplate.objects.update_or_create(
        key=f"guest_rarity_conversion_orange_{converted_1.pk}",
        defaults={
            "name": "曹操升阶二",
            "archetype": "military",
            "rarity": "orange",
            "recruitable": False,
            "attribute_weights": dict(old_weights),
        },
    )
    untouched, _ = GuestTemplate.objects.update_or_create(
        key="untouched_custom_0118",
        defaults={
            "name": "未变更测试模板",
            "archetype": "military",
            "rarity": "blue",
            "attribute_weights": {"force": 45, "intellect": 10, "defense": 25, "agility": 20},
        },
    )

    # 连续执行两次保持幂等
    for _ in range(2):
        migration_0118.apply_rebalanced_attribute_weights(apps, schema)

    parent.refresh_from_db()
    converted_1.refresh_from_db()
    converted_2.refresh_from_db()
    untouched.refresh_from_db()
    assert parent.attribute_weights == new_weights
    assert converted_1.attribute_weights == new_weights
    assert converted_2.attribute_weights == new_weights
    assert untouched.attribute_weights == {"force": 45, "intellect": 10, "defense": 25, "agility": 20}

    # 反向回滚恢复旧权重
    migration_0118.revert_rebalanced_attribute_weights(apps, schema)
    parent.refresh_from_db()
    converted_1.refresh_from_db()
    converted_2.refresh_from_db()
    untouched.refresh_from_db()
    assert parent.attribute_weights == old_weights
    assert converted_1.attribute_weights == old_weights
    assert converted_2.attribute_weights == old_weights
    assert untouched.attribute_weights == {"force": 45, "intellect": 10, "defense": 25, "agility": 20}
