from importlib import import_module
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import FileSystemStorage
from django.db import connection
from PIL import Image

from core.exceptions import ArenaRewardLimitError
from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.models import ArenaExchangeRecord, InventoryItem, ItemTemplate
from gameplay.services import luanwu_shop
from gameplay.services.arena.core import exchange_arena_reward
from gameplay.services.arena.exchange_helpers import resolve_random_blueprint_grants
from gameplay.services.arena.rewards import ArenaRandomBlueprintPool, ArenaRewardDefinition
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings.blueprint_catalog import ARENA_EXCLUSIVE_BLUEPRINT_KEYS
from gameplay.services.manor.core import ensure_manor
from guests.models import GearTemplate

BASE_DIR = Path(__file__).resolve().parents[1]
migration_0393 = import_module("gameplay.migrations.0393_device_bonuses_and_gladiator_blueprints")

GLADIATOR_DEVICE_BLUEPRINTS = (
    (
        "arena_bronze_gladiator_device",
        "blueprint_qingtongzhijiaodoushi",
        "equip_qingtongzhijiaodoushi",
        "green",
        800,
        2,
        6,
        0,
    ),
    (
        "arena_silver_gladiator_device",
        "blueprint_baiyinzhijiaodoushi",
        "equip_baiyinzhijiaodoushi",
        "blue",
        1200,
        1,
        8,
        0,
    ),
    (
        "arena_gold_gladiator_device",
        "blueprint_huangjinzhijiaodoushi",
        "equip_huangjinzhijiaodoushi",
        "purple",
        2000,
        1,
        10,
        2,
    ),
)


def _items_by_key() -> dict[str, dict]:
    return load_item_templates_by_key(BASE_DIR / "data/item_templates.yaml")


@pytest.mark.parametrize(
    "reward_key,blueprint_key,equip_key,rarity,cost,weekly_limit,forging_lv,gold_bars",
    GLADIATOR_DEVICE_BLUEPRINTS,
)
def test_arena_gladiator_device_blueprint_config_recipe_and_image(
    reward_key, blueprint_key, equip_key, rarity, cost, weekly_limit, forging_lv, gold_bars
):
    rewards = yaml.safe_load((BASE_DIR / "data/arena_rewards.yaml").read_text(encoding="utf-8"))["rewards"]
    reward = next(row for row in rewards if row["key"] == reward_key)
    recipes = {
        row["blueprint_key"]: row
        for row in yaml.safe_load((BASE_DIR / "data/forge_blueprints.yaml").read_text(encoding="utf-8"))["recipes"]
    }
    items = _items_by_key()
    blueprint = items[blueprint_key]
    recipe = recipes[blueprint_key]

    assert reward["cost_coins"] == cost
    assert reward["weekly_limit"] == weekly_limit
    assert reward["rewards"]["items"] == {blueprint_key: 1}
    assert blueprint["effect_type"] == "tool"
    assert blueprint["category"] == "blueprint_fragment"
    assert blueprint["subcategory"] == "forge_blueprint"
    assert blueprint["rarity"] == rarity
    assert blueprint["tradeable"] is True
    assert recipe["result_item_key"] == equip_key
    assert recipe["required_forging"] == forging_lv
    assert recipe["quantity_out"] == 1
    assert recipe["costs"].get("gold_bar", 0) == gold_bars

    image_path = BASE_DIR / "data/images/items" / blueprint["image"]
    assert image_path.is_file()
    with Image.open(image_path) as image:
        assert image.width == image.height
        image.verify()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reward_key,blueprint_key,equip_key,rarity,cost,weekly_limit,forging_lv,gold_bars",
    GLADIATOR_DEVICE_BLUEPRINTS,
)
def test_arena_gladiator_device_blueprint_exchange_enforces_weekly_limit(
    django_user_model, reward_key, blueprint_key, equip_key, rarity, cost, weekly_limit, forging_lv, gold_bars
):
    user = django_user_model.objects.create_user(username=f"exchange_{rarity}_gladiator_bp")
    manor = ensure_manor(user)
    blueprint = _items_by_key()[blueprint_key]
    ItemTemplate.objects.get_or_create(
        key=blueprint_key,
        defaults={
            "name": blueprint["name"],
            "effect_type": blueprint["effect_type"],
            "rarity": rarity,
            "tradeable": True,
            "effect_payload": blueprint.get("effect_payload") or {},
        },
    )
    manor.arena_coins = cost * (weekly_limit + 1)
    manor.save(update_fields=["arena_coins"])

    result = exchange_arena_reward(manor, reward_key, quantity=weekly_limit)

    assert result.total_cost == cost * weekly_limit
    assert result.granted_items == {blueprint_key: weekly_limit}
    assert InventoryItem.objects.get(manor=manor, template__key=blueprint_key).quantity == weekly_limit
    assert ArenaExchangeRecord.objects.get(manor=manor, reward_key=reward_key).quantity == weekly_limit
    with pytest.raises(ArenaRewardLimitError):
        exchange_arena_reward(manor, reward_key, quantity=1)
    manor.refresh_from_db()
    assert manor.arena_coins == cost


@pytest.mark.django_db
def test_migration_0393_idempotent_and_arena_exclusive_blueprints_isolated(tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0393, "default_storage", storage)
    items = _items_by_key()

    # 清理角斗士图纸模板并给既有器械设置哨兵图路径，验证迁移幂等写入且不覆盖线上设备原图
    ItemTemplate.objects.filter(key__in=migration_0393.NEW_GLADIATOR_BLUEPRINT_KEYS).delete()
    for equip_key in migration_0393.ALL_DEVICE_KEYS:
        entry = items[equip_key]
        ItemTemplate.objects.update_or_create(
            key=equip_key,
            defaults={
                "name": entry["name"],
                "effect_type": entry["effect_type"],
                "rarity": entry["rarity"],
                "tradeable": True,
                "image": f"items/keep_0393_{equip_key}.webp",
                "effect_payload": {"required_level": entry["effect_payload"]["required_level"]},
            },
        )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0393.apply_device_bonuses_and_gladiator_blueprints(apps, schema)

    for bp_key in migration_0393.NEW_GLADIATOR_BLUEPRINT_KEYS:
        tpl = ItemTemplate.objects.get(key=bp_key)
        assert tpl.image.name.startswith("items/") and tpl.image.name.endswith(".webp")
        with storage.open(tpl.image.name, "rb") as stream, Image.open(stream) as img:
            assert img.format == "WEBP"
            img.verify()

    for equip_key in migration_0393.ALL_DEVICE_KEYS:
        tpl = ItemTemplate.objects.get(key=equip_key)
        assert tpl.image.name == f"items/keep_0393_{equip_key}.webp"
        assert tpl.effect_payload == items[equip_key]["effect_payload"]
        assert GearTemplate.objects.filter(key=equip_key).exists()

    # 补齐其余图纸模板以校验乱舞商城与竞技场随机蓝/紫图池排除角斗士专属图纸
    forge_config = forge_service.load_forge_blueprint_config()
    for recipe in forge_config["recipes"]:
        for key in (recipe["blueprint_key"], recipe["result_item_key"]):
            if ItemTemplate.objects.filter(key=key).exists():
                continue
            entry = items[key]
            ItemTemplate.objects.create(
                key=key,
                name=entry["name"],
                effect_type=entry["effect_type"],
                rarity=entry["rarity"],
                tradeable=bool(entry.get("tradeable", True)),
            )

    forge_service.clear_forge_blueprint_cache()
    buckets = luanwu_shop._get_device_blueprint_buckets()
    for rarity_keys in buckets.values():
        assert not (set(rarity_keys) & ARENA_EXCLUSIVE_BLUEPRINT_KEYS)

    for rarity in ("blue", "purple"):
        reward = ArenaRewardDefinition(
            key=f"random_{rarity}_bp",
            name=f"随机{rarity}",
            cost_coins=100,
            daily_limit=None,
            weekly_limit=None,
            resources={},
            items={},
            random_items=(),
            random_blueprint_pool=ArenaRandomBlueprintPool(rarity=rarity),
        )
        drawn = resolve_random_blueprint_grants(reward, 200, rng=Random(42))
        assert not (set(drawn) & ARENA_EXCLUSIVE_BLUEPRINT_KEYS)
