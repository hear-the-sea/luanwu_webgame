from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.game_data.item_catalog import load_item_templates_payload

rules = import_module("gameplay.migrations.0201_shenyi_poxu_reward_sources")
ITEMS = {
    row["key"]: row
    for row in load_item_templates_payload((Path(__file__).resolve().parents[1] / "data/item_templates.yaml"))["items"]
}
CHESTS = (*rules.MISSION_CHESTS, rules.GUILD_CHEST)
ACTIVE_CHESTS = tuple(key for key in CHESTS if key in ITEMS)


@pytest.mark.parametrize("key", ACTIVE_CHESTS)
def test_legacy_reward_sources_removed_from_current_yaml_and_only_kunlun_drops_book(key):
    assert "mission_chest_fengbang_tianmen" not in ITEMS
    payload = ITEMS[key]["effect_payload"]
    # 0303 已将《神意破虚》秘笈收敛为昆仑封天坛独占产出，封榜天门与帮会宗师秘匣不再产出
    assert rules.BOOK_KEY not in repr(payload)
    # 0201 历史迁移辅助函数本身仍保持幂等
    added = rules.add_reward_source(key, deepcopy(payload))
    assert rules.add_reward_source(key, deepcopy(added)) == added
    sources = {
        item["key"]
        for item in ITEMS.values()
        if item["key"] != rules.BOOK_KEY and rules.BOOK_KEY in repr(item.get("effect_payload", {}))
    }
    assert sources == {"mission_chest_v3_kunlun_fengtian_tan"}


@pytest.mark.django_db
def test_reward_migration_updates_only_target_chests_and_is_idempotent():
    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate

    for key in CHESTS:
        payload = {"custom": 123, "random_item_groups": [], "skill_book_choices": []}
        ItemTemplate.objects.update_or_create(key=key, defaults={"effect_type": "loot_box", "effect_payload": payload})
    unrelated = ItemTemplate.objects.create(key="unrelated_shenyi_source", effect_payload={"keep": 1})
    for _ in range(2):
        rules.add_shenyi_reward_sources(apps, SimpleNamespace(connection=connection))
    for item in ItemTemplate.objects.filter(key__in=CHESTS):
        assert item.effect_payload["custom"] == 123
        field = "skill_book_choices" if item.key == rules.GUILD_CHEST else "random_item_groups"
        assert item.effect_payload[field] == [
            rules.GUILD_REWARD if item.key == rules.GUILD_CHEST else rules.MISSION_REWARD
        ]
    unrelated.refresh_from_db()
    assert unrelated.effect_payload == {"keep": 1}


@pytest.mark.django_db
@pytest.mark.parametrize("key", ACTIVE_CHESTS)
def test_chests_can_grant_the_new_book_bound_to_source(django_user_model, monkeypatch, key):
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.services.inventory import use as inventory_use
    from gameplay.services.manor.core import ensure_manor

    manor = ensure_manor(django_user_model.objects.create_user(username="shenyi_reward_source"))
    book, _ = ItemTemplate.objects.get_or_create(
        key=rules.BOOK_KEY, defaults={"name": "《神意破虚》秘笈", "effect_type": "skill_book"}
    )
    payload = deepcopy(ITEMS[key]["effect_payload"])
    if key in rules.MISSION_CHESTS:
        payload["item_rewards"] = []
        payload["random_item_groups"] = [rules.MISSION_REWARD]
        payload["blueprint_material_support"] = {}
    else:
        payload = rules.add_reward_source(key, payload)
        for group in payload.get("random_item_groups") or []:
            group["choices"] = [rules.GUILD_REWARD]
    chest = ItemTemplate.objects.create(
        key=key, name="测试宝箱", effect_type="loot_box", is_usable=True, effect_payload=payload
    )
    source = InventoryItem.objects.create(manor=manor, template=chest, quantity=1, bound_quantity=1)
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0)

    def choose(keys, weights, rng):
        assert rules.BOOK_KEY in keys
        return rules.BOOK_KEY

    monkeypatch.setattr(inventory_use, "weighted_random_choice", choose)
    inventory_use.use_inventory_item(source, manor)
    granted = InventoryItem.objects.get(manor=manor, template=book)
    expected_quantity = 3 if key == rules.GUILD_CHEST else 1
    assert granted.quantity == granted.bound_quantity == expected_quantity
