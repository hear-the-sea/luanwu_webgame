"""帮会宝箱的品质档位、实际开箱数量与绑定继承。"""

from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor

DATA = Path(__file__).resolve().parents[1] / "data"
ITEMS = {item["key"]: item for item in load_item_templates_payload((DATA / "item_templates.yaml"))["items"]}


def _draws(key, choices_field):
    payload = ITEMS[key]["effect_payload"]
    assert payload["skill_book_chance" if choices_field == "skill_book_choices" else "gear_chance"] == 1
    draws = [payload[choices_field]]
    for group in payload.get("random_item_groups", []):
        assert group["chance"] == group["min_quantity"] == group["max_quantity"] == 1
        draws.append(group["choices"])
    return draws


def test_three_tier_skill_boxes_follow_85_15_90_10_and_75_25_progression():
    all_blue_books = {
        "book_flower_rain",
        "book_soul_erode",
        "book_red_lotus_dance",
        "book_fatal_chain_sword",
        "book_last_chance_revival",
        "book_draw_enemy_blades",
        "book_tangseng_sermon",
        "book_thunder_nine_heavens",
    }
    routine_purple_books = {
        "book_five_thunder_descent",
        "book_prison_break_blade",
        "book_hell_instant_formation",
        "book_meteor_pierce_moon",
        "book_desperate_beast",
        "book_comrade_command",
    }
    guild_bis_purple_books = {
        "book_brahma_true_fire",
        "book_city_felling_strike",
        "book_stratagem_burst",
        "book_bloodthirsty_fury",
    }
    exclusive_books = {"book_dragon_roar", "book_shenyi_poxu", "book_ceyin_heji", "book_qizheng_xiangsheng"}

    specs = [
        ("guild_skill_book_box_blue", all_blue_books, routine_purple_books, Fraction(85, 100), Fraction(15, 100)),
        (
            "guild_skill_book_box_refined",
            routine_purple_books,
            guild_bis_purple_books,
            Fraction(90, 100),
            Fraction(10, 100),
        ),
        (
            "guild_skill_book_box_master",
            routine_purple_books,
            guild_bis_purple_books,
            Fraction(75, 100),
            Fraction(25, 100),
        ),
    ]
    for key, primary_pool, high_pool, primary_odds, high_odds in specs:
        assert not ITEMS[key].get("default_bound", False)
        draws = _draws(key, "skill_book_choices")
        assert len(draws) == 1
        draw = draws[0]
        draw_keys = {entry["item_key"] for entry in draw}
        assert draw_keys == primary_pool | high_pool
        assert draw_keys.isdisjoint(exclusive_books)
        total = sum(entry["weight"] for entry in draw)
        primary_weight = sum(entry["weight"] for entry in draw if entry["item_key"] in primary_pool)
        high_weight = sum(entry["weight"] for entry in draw if entry["item_key"] in high_pool)
        assert Fraction(primary_weight, total) == primary_odds
        assert Fraction(high_weight, total) == high_odds


def test_equipment_boxes_have_exact_tier_odds_and_exclude_exclusive_rewards():
    recipes = yaml.safe_load((DATA / "forge_blueprints.yaml").read_text())["recipes"]
    blueprint_results = {recipe["result_item_key"] for recipe in recipes}
    guild_orange_pool = {"equip_jinsirujia", "equip_shenxingxue", "equip_panlonggun"}
    excluded = {
        item["effect_payload"]["result_item_key"]
        for item in ITEMS.values()
        if (item.get("effect_payload") or {}).get("action") == "synthesize_item"
        and item["key"] in ((item.get("effect_payload") or {}).get("required_items") or {})
    } | {"equip_chiyoujia", "equip_chiyouzhanxue", "equip_longdanqiang", "equip_longhuangguan"}
    for key, expected_rarity_odds in [
        ("guild_gear_box_blue", {"blue": Fraction(85, 100), "purple": Fraction(15, 100), "orange": Fraction(0)}),
        (
            "guild_gear_box_refined_purple",
            {"blue": Fraction(0), "purple": Fraction(95, 100), "orange": Fraction(5, 100)},
        ),
        ("guild_gear_box_master", {"blue": Fraction(0), "purple": Fraction(85, 100), "orange": Fraction(15, 100)}),
    ]:
        assert not ITEMS[key].get("default_bound", False)
        draws = _draws(key, "gear_choices")
        assert len(draws) == 1
        draw = draws[0]
        total = sum(entry["weight"] for entry in draw)
        for rarity, expected_odds in expected_rarity_odds.items():
            rarity_weight = sum(entry["weight"] for entry in draw if ITEMS[entry["item_key"]]["rarity"] == rarity)
            assert Fraction(rarity_weight, total) == expected_odds
        draw_keys = {entry["item_key"] for entry in draw}
        assert not draw_keys & excluded
        assert not draw_keys & blueprint_results
        assert all(not (ITEMS[item_key].get("effect_payload") or {}).get("set_key") for item_key in draw_keys)
        orange_keys = {item_key for item_key in draw_keys if ITEMS[item_key]["rarity"] == "orange"}
        assert orange_keys == (guild_orange_pool if expected_rarity_odds["orange"] > 0 else set())


@pytest.mark.django_db
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize(
    "key,expected_rarities",
    [
        ("guild_skill_book_box_green", ["green"]),
        ("guild_skill_book_box_blue", ["blue"]),
        ("guild_skill_book_box_blue", ["purple"]),
        ("guild_skill_book_box_purple", ["purple"]),
        ("guild_skill_book_box_refined", ["purple"]),
        ("guild_skill_book_box_master", ["purple"]),
        ("guild_gear_box_blue", ["blue"]),
        ("guild_gear_box_blue", ["purple"]),
        ("guild_gear_box_refined_purple", ["purple"]),
        ("guild_gear_box_refined_purple", ["orange"]),
        ("guild_gear_box_master", ["purple"]),
        ("guild_gear_box_master", ["orange"]),
    ],
)
def test_actual_opening_grants_every_draw_and_preserves_binding(
    django_user_model, monkeypatch, key, expected_rarities, bound
):
    field = "skill_book_choices" if key.startswith("guild_skill") else "gear_choices"
    draws = _draws(key, field)
    reward_keys = {entry["item_key"] for draw in draws for entry in draw}
    for item_key in reward_keys | {key}:
        ItemTemplate.objects.update_or_create(key=item_key, defaults=_build_item_defaults(ITEMS[item_key]))
    user = django_user_model.objects.create_user(username="guild_box_opening")
    manor = ensure_manor(user)
    chest = InventoryItem.objects.create(
        manor=manor, template=ItemTemplate.objects.get(key=key), quantity=1, bound_quantity=int(bound)
    )
    desired = iter(expected_rarities)

    def choose(choices, _weights, _rng):
        rarity = next(desired)
        return next(item_key for item_key in choices if ITEMS[item_key]["rarity"] == rarity)

    monkeypatch.setattr(inventory_use, "weighted_random_choice", choose)
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
    monkeypatch.setattr("gameplay.services.equipment_affixes.AFFIX_CHANCE", 0)
    result = inventory_use.use_inventory_item(chest)
    assert len(result["rewards"]) == len(expected_rarities)
    assert sum(
        InventoryItem.objects.filter(manor=manor, template__key__in=reward_keys).values_list("quantity", flat=True)
    ) == len(expected_rarities)
    granted = list(InventoryItem.objects.filter(manor=manor, template__key__in=reward_keys).select_related("template"))
    actual = sorted(row.template.rarity for row in granted for _ in range(row.quantity))
    assert actual == sorted(expected_rarities)
    assert all(row.bound_quantity == (row.quantity if bound else 0) for row in granted)
    assert not InventoryItem.objects.filter(pk=chest.pk).exists()


@pytest.mark.django_db
def test_migration_0047_syncs_existing_guild_gear_boxes_and_preserves_images():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration = import_module("guilds.migrations.0047_sync_guild_gear_box_pools")
    for key in migration.UPDATED_GUILD_GEAR_BOX_KEYS:
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": "旧帮会箱",
                "description": "旧文案",
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "effect_payload": {
                    "gear_chance": 1,
                    "gear_choices": [{"item_key": "equip_longlinzhanjia", "weight": 1}],
                },
                "rarity": "purple",
                "is_usable": True,
                "image": f"items/custom_{key}.webp",
            },
        )

    migration.sync_guild_gear_box_pools(apps, SimpleNamespace(connection=connection))

    for key in migration.UPDATED_GUILD_GEAR_BOX_KEYS:
        tpl = ItemTemplate.objects.get(key=key)
        assert tpl.description == ITEMS[key]["description"]
        assert tpl.effect_payload == ITEMS[key]["effect_payload"]
        assert tpl.image.name == f"items/custom_{key}.webp"
