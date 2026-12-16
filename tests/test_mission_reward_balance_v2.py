from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from core.exceptions import InsufficientStockError
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.equipment_affixes import AFFIX_STAT_KEYS, equipment_affix_key
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor

DATA = Path(__file__).resolve().parents[1] / "data"
ITEMS = {x["key"]: x for x in load_item_templates_payload((DATA / "item_templates.yaml"))["items"]}
MISSIONS = yaml.safe_load((DATA / "mission_templates.yaml").read_text())["missions"]
MISSION_CHEST_MISSIONS = [mission for mission in MISSIONS if "mission_chest_v3_" + mission["key"] in ITEMS]
BOXES = [ITEMS["mission_chest_v3_" + mission["key"]] for mission in MISSION_CHEST_MISSIONS]
TOKENS = [
    x
    for x in ITEMS.values()
    if x.get("effect_payload", {}).get("action") == "synthesize_item"
    and x["key"] in (x.get("effect_payload", {}).get("required_items") or {})
]


def test_v3_has_daily_fengshen_progression_and_bounded_collection_goals():
    assert len(BOXES) == 48 and len(TOKENS) == 7
    assert all(x["effect_payload"]["mission_reward_version"] == 1 for x in BOXES)
    for chest_key, token_key in (
        ("mission_chest_v3_biyou_candeng", "wanyin_flag_fragment"),
        ("mission_chest_v3_shier_xianyin", "yuxu_broken_seal"),
    ):
        assert all(row["item_key"] != token_key for row in ITEMS[chest_key]["effect_payload"]["item_rewards"])
    missions = {mission["key"]: mission for mission in MISSIONS}
    assert missions["biyou_candeng"]["drop_table"].get("wanyin_flag_fragment") == 1
    assert missions["shier_xianyin"]["drop_table"].get("yuxu_broken_seal") == 1
    for token in TOKENS:
        p = token["effect_payload"]
        assert p["required_items"] == {token["key"]: 59}
        assert "collection_cost" not in p
        assert token["tradeable"] is False
        assert ITEMS[p["result_item_key"]]["rarity"] == "orange"
        assert ITEMS[p["result_item_key"]]["effect_type"] != "equip_device"
        assert (
            sum(
                any(
                    r["item_key"] == token["key"] and r["min_quantity"] == r["max_quantity"] == 1
                    for r in b["effect_payload"]["item_rewards"]
                )
                for b in BOXES
            )
            == 1
        )


def test_mission_chests_reference_valid_device_blueprints_without_embedded_recipe_fields():
    recipes = {x["blueprint_key"]: x for x in yaml.safe_load((DATA / "forge_blueprints.yaml").read_text())["recipes"]}
    for box in BOXES:
        payload = box["effect_payload"]
        assert "blueprint_material_support" not in payload
        assert "blueprint_forging_requirements" not in payload
        keys = {r["item_key"] for r in payload["item_rewards"]} | {
            c["item_key"] for g in payload["random_item_groups"] for c in g["choices"]
        }
        for key in keys:
            if key.startswith("blueprint_"):
                assert key in recipes
                assert recipes[key]["result_item_key"] in ITEMS


@pytest.mark.parametrize("token", TOKENS, ids=lambda t: t["key"])
@pytest.mark.django_db
def test_collection_consumes_exact_threshold_and_can_repeat(token, django_user_model):
    manor = ensure_manor(django_user_model.objects.create_user(username=token["key"]))
    payload = token["effect_payload"]
    threshold = payload["required_items"][token["key"]] + 1
    target = ITEMS[payload["result_item_key"]]
    result_template, _ = ItemTemplate.objects.update_or_create(
        key=target["key"],
        defaults={
            "name": target["name"],
            "effect_type": target["effect_type"],
            "rarity": target.get("rarity", "orange"),
        },
    )
    valid_result_keys = {
        result_template.key,
        *(equipment_affix_key(result_template.key, affix) for affix in AFFIX_STAT_KEYS),
    }
    template, _ = ItemTemplate.objects.update_or_create(
        key=token["key"],
        defaults={"name": token["name"], "effect_type": "tool", "is_usable": True, "effect_payload": payload},
    )
    item = InventoryItem.objects.create(manor=manor, template=template, quantity=threshold - 1)
    with pytest.raises(InsufficientStockError):
        inventory_use.use_inventory_item(item, manor)
    item.refresh_from_db()
    assert item.quantity == threshold - 1
    item.quantity = 2 * threshold
    item.save(update_fields=["quantity"])
    inventory_use.use_inventory_item(item, manor)
    item.refresh_from_db()
    assert item.quantity == threshold
    assert (
        sum(
            InventoryItem.objects.filter(manor=manor, template__key__in=valid_result_keys).values_list(
                "quantity", flat=True
            )
        )
        == 1
    )
    inventory_use.use_inventory_item(item, manor)
    assert not InventoryItem.objects.filter(pk=item.pk).exists()
    assert (
        sum(
            InventoryItem.objects.filter(manor=manor, template__key__in=valid_result_keys).values_list(
                "quantity", flat=True
            )
        )
        == 2
    )


@pytest.mark.django_db
def test_opening_chest_with_blueprint_does_not_grant_extra_support_materials(django_user_model, monkeypatch):
    manor = ensure_manor(django_user_model.objects.create_user(username="no_blueprint_support"))
    bp = ItemTemplate.objects.create(key="no_support_blueprint", name="器械图纸", effect_type="tool")
    mat = ItemTemplate.objects.create(key="no_support_material", name="锻造材料")
    box = ItemTemplate.objects.create(
        key="no_support_box",
        name="器械箱",
        effect_type="loot_box",
        is_usable=True,
        effect_payload={
            "mission_reward_version": 1,
            "random_item_groups": [{"chance": 0.4, "choices": [{"item_key": bp.key, "weight": 1}]}],
            # 即使历史数据库 payload 残留旧字段，运行时也不再发放任何图纸配套材料
            "blueprint_material_support": {bp.key: [{"item_key": mat.key, "min_quantity": 3, "max_quantity": 3}]},
        },
    )
    item = InventoryItem.objects.create(manor=manor, template=box, quantity=1)
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.1)
    result = inventory_use.use_inventory_item(item, manor)
    assert InventoryItem.objects.get(manor=manor, template=bp).quantity == 1
    assert not InventoryItem.objects.filter(manor=manor, template=mat).exists()
    assert all("图纸配套材料" not in row for row in result["rewards"])
