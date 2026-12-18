"""全仓库 YAML 清理不变量、门客头像完整性、绿/蓝/紫技能书图标及迁移 0334 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import ItemTemplate
from guests.growth_rules import DEFAULT_GUEST_GROWTH_RULES

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0334 = import_module("gameplay.migrations.0334_sync_all_skill_book_rarity_icons")

EXPECTED_ICON_BY_RARITY = {
    "green": "skill1.png",
    "blue": "skill2.png",
    "purple": "skill3.png",
}
VALID_ATTRIBUTE_WEIGHT_KEYS = frozenset({"force", "intellect", "defense", "agility"})
AVATAR_EXEMPT_FILES = frozenset({"base.yaml", "custom.yaml"})
EXPONENTIAL_COST_BUILDINGS: frozenset[str] = frozenset()


def _load_yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_all_green_blue_purple_skill_books_match_skill_rarity_and_icons():
    skills = {entry["key"]: entry for entry in _load_yaml("guest_skills.yaml")["skills"]}
    items = _load_yaml("item_templates.yaml")["items"]
    skill_books = [entry for entry in items if entry.get("effect_type") == "skill_book"]

    assert len(skill_books) == 31
    rarity_counts = {"green": 0, "blue": 0, "purple": 0}
    for book in skill_books:
        rarity = book["rarity"]
        assert rarity in EXPECTED_ICON_BY_RARITY, book["key"]
        rarity_counts[rarity] += 1

        skill_key = (book.get("effect_payload") or {}).get("skill_key")
        assert skill_key in skills, f"{book['key']} references unknown skill {skill_key}"
        assert skills[skill_key]["rarity"] == rarity, f"{book['key']} rarity != {skill_key} rarity"

        expected_icon = EXPECTED_ICON_BY_RARITY[rarity]
        assert book.get("image") == expected_icon, f"{book['key']} expected {expected_icon}, got {book.get('image')}"
        assert (DATA / "images" / "items" / expected_icon).is_file()

    assert rarity_counts == {"green": 7, "blue": 8, "purple": 16}
    meteor_book = next(book for book in skill_books if book["key"] == "book_meteor_pierce_moon")
    assert meteor_book["rarity"] == "purple"
    assert meteor_book["image"] == "skill3.png"


@pytest.mark.django_db
def test_migration_0334_aligns_all_rarity_skill_book_icons_idempotently_and_reverts():
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    schema = SimpleNamespace(connection=connection)

    green_ref = "items/custom_green_0334.webp"
    blue_ref = "items/custom_blue_0334.webp"
    purple_ref = "items/custom_purple_0334.webp"

    # 建立三档品质参考记录以及各一条错配记录，另建一条非技能书用于确认不会被波及
    seed_specs = [
        ("book_ice_curse", green_ref),
        ("book_steadfast_planning", blue_ref),
        ("book_flower_rain", blue_ref),
        ("book_tangseng_sermon", purple_ref),
        ("book_five_thunder_descent", purple_ref),
        ("book_meteor_pierce_moon", blue_ref),
    ]
    for key, image_path in seed_specs:
        defaults = _build_item_defaults(items[key])
        defaults["image"] = image_path
        ItemTemplate.objects.update_or_create(key=key, defaults=defaults)

    non_book_defaults = _build_item_defaults(items["buxuedan"])
    non_book_defaults["image"] = "items/untouched_buxuedan.webp"
    ItemTemplate.objects.update_or_create(key="buxuedan", defaults=non_book_defaults)

    # 连续正向执行两次保持幂等
    for _ in range(2):
        migration_0334.apply_all_skill_book_rarity_icons(apps, schema)

    assert ItemTemplate.objects.get(key="book_ice_curse").image.name == green_ref
    assert ItemTemplate.objects.get(key="book_steadfast_planning").image.name == green_ref
    assert ItemTemplate.objects.get(key="book_flower_rain").image.name == blue_ref
    assert ItemTemplate.objects.get(key="book_tangseng_sermon").image.name == blue_ref
    assert ItemTemplate.objects.get(key="book_five_thunder_descent").image.name == purple_ref
    assert ItemTemplate.objects.get(key="book_meteor_pierce_moon").image.name == purple_ref
    assert ItemTemplate.objects.get(key="buxuedan").image.name == "items/untouched_buxuedan.webp"

    # 回滚仅将《流星贯月》恢复为蓝书图标，其他记录保持不变
    migration_0334.revert_all_skill_book_rarity_icons(apps, schema)
    assert ItemTemplate.objects.get(key="book_meteor_pierce_moon").image.name == blue_ref
    assert ItemTemplate.objects.get(key="book_five_thunder_descent").image.name == purple_ref
    assert ItemTemplate.objects.get(key="book_steadfast_planning").image.name == green_ref

    # 参考路径为空时回落至内置兜底路径
    ref_keys = [key for keys, _ in migration_0334.RARITY_ICON_SPECS.values() for key in keys]
    ItemTemplate.objects.filter(key__in=ref_keys).update(image="")
    migration_0334.apply_all_skill_book_rarity_icons(apps, schema)
    assert ItemTemplate.objects.get(key="book_steadfast_planning").image.name == "items/skill1.webp"
    assert ItemTemplate.objects.get(key="book_tangseng_sermon").image.name == "items/skill2.webp"
    assert ItemTemplate.objects.get(key="book_meteor_pierce_moon").image.name == "items/skill3.webp"


def test_all_named_guests_have_valid_avatars_clean_weights_and_no_redundant_defaults():
    guests_dir = DATA / "guests"
    avatar_dir = DATA / "images" / "guests"
    found_wudaozi = False
    found_shinchan = False

    for yaml_path in sorted(guests_dir.glob("*.yaml")):
        payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        heroes_by_rarity = payload.get("heroes") or {}
        for rarity, heroes in heroes_by_rarity.items():
            for hero in heroes or []:
                key = hero["key"]
                assert hero.get("recruitable") is not True, f"{yaml_path.name}:{key} has redundant recruitable: true"
                assert (
                    hero.get("is_world_unique") is not False
                ), f"{yaml_path.name}:{key} has redundant is_world_unique: false"

                if yaml_path.name not in AVATAR_EXEMPT_FILES:
                    avatar = str(hero.get("avatar") or "").strip()
                    assert avatar, f"{yaml_path.name}:{key} missing avatar"
                    assert (avatar_dir / avatar).is_file(), f"{yaml_path.name}:{key} avatar missing on disk: {avatar}"

                weights = hero.get("attribute_weights")
                if weights is not None:
                    assert set(weights) <= VALID_ATTRIBUTE_WEIGHT_KEYS, f"{yaml_path.name}:{key} invalid weights"
                    assert all(value > 0 for value in weights.values()), f"{yaml_path.name}:{key} non-positive weight"
                    if yaml_path.name != "custom.yaml":
                        assert sum(weights.values()) == 100, f"{yaml_path.name}:{key} weights sum != 100"

                if key == "hist_suitang_0200_wudaozi":
                    found_wudaozi = True
                    assert hero["avatar"] == "monkey/104-03_吴道子.png"
                if key == "orig_crayon_shinchan_purple":
                    found_shinchan = True
                    assert "luck" not in hero["attribute_weights"]
                    assert sum(hero["attribute_weights"].values()) == 100

    assert found_wudaozi
    assert found_shinchan

    growth_yaml = _load_yaml("guest_growth_rules.yaml")
    assert (
        DEFAULT_GUEST_GROWTH_RULES["rarity_attribute_growth_range"]["orange"]
        == growth_yaml["rarity_attribute_growth_range"]["orange"]
    )


def test_cleaned_yaml_invariants_across_repo():
    # 技能配置不再含废弃 base_probability
    for skill_file in ("guest_skills.yaml", "arena_coop_special_skills.yaml"):
        for skill in _load_yaml(skill_file)["skills"]:
            assert "base_probability" not in skill, f"{skill_file}:{skill['key']}"

    # 物品配置已清理无用元数据，保留三个旧宝箱
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    for kept_box in ("fengshen_equipment_box", "civil_skill_book_box", "saiwai_equipment_box"):
        assert kept_box in items
    deprecated_v2_chests = [
        k for k in items if k.startswith("mission_chest_") and not k.startswith("mission_chest_v3_")
    ]
    assert deprecated_v2_chests == []
    forbidden_payload_keys = {
        "blueprint_material_support",
        "blueprint_forging_requirements",
        "show_reward_probabilities",
        "reward_theme",
        "reward_balance_version",
        "experience_fruit_source",
        "mission_key",
        "collection_cost",
    }
    for key, entry in items.items():
        payload = entry.get("effect_payload")
        if payload is not None:
            assert payload != {}, f"{key} has empty effect_payload"
            assert not (
                set(payload) & forbidden_payload_keys
            ), f"{key} still has {set(payload) & forbidden_payload_keys}"

    # 任务配置不含冗余默认项与空表
    for mission in _load_yaml("mission_templates.yaml")["missions"]:
        assert mission.get("is_defense") is not False, mission["key"]
        assert mission.get("probability_drop_table") != {}, mission["key"]
        assert mission.get("enemy_troops") != {}, mission["key"]

    # 建筑配置已移除未读字段与预算模式下的失效增长率（全 22 座建筑已统一为预算模式）
    for building in _load_yaml("building_templates.yaml")["buildings"]:
        key = building["key"]
        assert "icon" not in building, key
        assert "time_growth" not in building, key
        assert building.get("base_rate_per_hour") != 0, key
        assert building.get("rate_growth") != 0.0, key
        assert building.get("rate_curve") != 1.0, key
        if key in EXPONENTIAL_COST_BUILDINGS:
            assert "cost_growth" in building, key
            assert "upgrade_cost_budget" not in building, key
        else:
            assert "cost_growth" not in building, key
            assert "upgrade_cost_budget" in building, key

    # 商城、锻造、分解、拍卖行
    for shop_item in _load_yaml("shop_items.yaml")["items"]:
        assert shop_item.get("stock") != -1, shop_item["item_key"]
        assert "daily_refresh" not in shop_item, shop_item["item_key"]

    for recipe in _load_yaml("forge_blueprints.yaml")["recipes"]:
        assert "description" not in recipe, recipe["blueprint_key"]

    decompose = _load_yaml("forge_decompose.yaml")
    assert "iron_essence" not in (decompose.get("chance_rewards", {}).get("blue") or {})

    auction_raw = (DATA / "auction_items.yaml").read_bytes()
    assert b"\r\n" not in auction_raw
    auction = yaml.safe_load(auction_raw.decode("utf-8"))
    assert "min_increment_ratio" not in auction.get("settings", {})
    assert "default_min_increment" not in auction.get("settings", {})

    # 竞技场、帮会与赛季
    assert "anchor_date" not in (_load_yaml("arena_ladder.yaml").get("season") or {})
    assert "auto_start_scan_seconds" not in (_load_yaml("arena_coop_rules.yaml").get("runtime") or {})
    assert "exchange_costs" not in (_load_yaml("guild_rules.yaml").get("warehouse") or {})
    assert "mysticism" not in _load_yaml("warehouse_production.yaml")

    for floor in _load_yaml("arena_trial.yaml")["floors"]:
        for enemy in floor.get("enemies") or []:
            assert enemy.get("hp_scale") != 1.0, floor["floor"]
    for boss in _load_yaml("guild_weekly_boss.yaml")["bosses"]:
        assert boss.get("hp_scale") != 1.0, boss["key"]
        assert boss.get("troops") != {}, boss["key"]
        assert boss.get("technology") != {}, boss["key"]

    season_rules = _load_yaml("season_rules.yaml")
    for legacy_key in ("max_guests", "daily_actions", "weekly_pve_cap", "weekly_pvp_cap", "pvp_daily_same_opponent"):
        assert legacy_key not in season_rules

    coalition = _load_yaml("season_campaign.yaml")["coalition"]
    assert "reinforcement_interval_seconds" not in coalition
    assert "reinforcement_per_tick" not in coalition
