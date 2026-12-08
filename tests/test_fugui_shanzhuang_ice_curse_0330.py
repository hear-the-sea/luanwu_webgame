"""富贵山庄与瓦岗寨宝箱（v3）技能书互换及掉率调整（0330）回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from gameplay.views.mission_helpers import build_chest_reward_preview
from tests.mission_reward_content_helpers import assert_random_group, reward_item_keys

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0330 = import_module("gameplay.migrations.0330_fugui_shanzhuang_ice_curse_drop")


def _load_items_by_key() -> dict[str, dict]:
    payload = load_item_templates_payload((DATA / "item_templates.yaml"))
    return {entry["key"]: entry for entry in payload["items"]}


def test_fugui_and_wagang_v3_chests_swap_skill_books_and_drop_rates():
    items = _load_items_by_key()
    templates = {key: SimpleNamespace(name=entry["name"]) for key, entry in items.items()}

    # 富贵山庄 v3：改为《寒冰咒》秘术 0.5
    fugui_v3 = items["mission_chest_v3_fugui_shanzhuang"]
    fugui_v3_ep = fugui_v3["effect_payload"]
    assert_random_group(fugui_v3_ep, 0.5, 1, {"book_ice_curse": 1})
    assert "book_steadfast_planning" not in reward_item_keys(fugui_v3_ep)
    fugui_preview = build_chest_reward_preview(
        SimpleNamespace(name=fugui_v3["name"], effect_payload=fugui_v3_ep),
        templates,
    )
    assert fugui_preview["possible"][0] == "《寒冰咒》秘术"
    assert "《静水筹谋》秘术" not in fugui_preview["possible"]

    # 瓦岗寨 v3：改为《静水筹谋》秘术 0.3
    wagang_v3 = items["mission_chest_v3_wagangzhai"]
    wagang_v3_ep = wagang_v3["effect_payload"]
    assert_random_group(wagang_v3_ep, 0.3, 1, {"book_steadfast_planning": 1})
    assert "book_ice_curse" not in reward_item_keys(wagang_v3_ep)
    assert "reward_theme" not in wagang_v3_ep
    wagang_preview = build_chest_reward_preview(
        SimpleNamespace(name=wagang_v3["name"], effect_payload=wagang_v3_ep),
        templates,
    )
    assert wagang_preview["possible"][0] == "《静水筹谋》秘术"
    assert "《寒冰咒》秘术" not in wagang_preview["possible"]

    # 历史 v2 宝箱已从 YAML 清理
    assert "mission_chest_fugui_shanzhuang" not in items
    assert "mission_chest_wagangzhai" not in items


@pytest.mark.django_db
def test_migration_0330_is_idempotent_reversible_and_grants_swapped_books(django_user_model, monkeypatch):
    items = _load_items_by_key()
    schema = SimpleNamespace(connection=connection)
    chest_keys = ("mission_chest_v3_fugui_shanzhuang", "mission_chest_v3_wagangzhai")
    preserved_images: dict[str, str] = {}

    for key in chest_keys:
        defaults = _build_item_defaults(items[key])
        img = f"items/preserved_0330_{key}.webp"
        preserved_images[key] = img
        defaults["image"] = img
        ItemTemplate.objects.update_or_create(key=key, defaults=defaults)

    for v2_key in ("mission_chest_fugui_shanzhuang", "mission_chest_wagangzhai"):
        ItemTemplate.objects.update_or_create(
            key=v2_key,
            defaults={
                "name": v2_key,
                "effect_type": "loot_box",
                "effect_payload": {"mission_reward_version": 1, "legacy": v2_key},
            },
        )

    # 先回滚构造 0329 状态快照
    migration_0330.revert_junior_chest_books(apps, schema)
    reverted_payloads = {key: deepcopy(ItemTemplate.objects.get(key=key).effect_payload) for key in chest_keys}
    assert_random_group(reverted_payloads["mission_chest_v3_fugui_shanzhuang"], 0.05, 1, {"book_steadfast_planning": 1})
    assert_random_group(reverted_payloads["mission_chest_v3_wagangzhai"], 0.05, 1, {"book_ice_curse": 1})

    # 连续正向执行两次，验证幂等、保留线上图标且与当前 YAML 完全一致
    for _ in range(2):
        migration_0330.apply_junior_chest_books(apps, schema)

    for key in chest_keys:
        tpl = ItemTemplate.objects.get(key=key)
        assert str(tpl.image) == preserved_images[key]
        assert tpl.effect_payload == items[key]["effect_payload"], key

    for v2_key in ("mission_chest_fugui_shanzhuang", "mission_chest_wagangzhai"):
        assert ItemTemplate.objects.get(key=v2_key).effect_payload == {"mission_reward_version": 1, "legacy": v2_key}

    # 真实开启两个宝箱，验证新掉率阈值下正常发放对应技能书
    all_reward_keys = set()
    for key in chest_keys:
        all_reward_keys |= reward_item_keys(items[key]["effect_payload"])
    for key in all_reward_keys:
        ItemTemplate.objects.update_or_create(key=key, defaults=_build_item_defaults(items[key]))

    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0330_swap_tester"))
    monkeypatch.setattr(inventory_use.inventory_random, "randint", lambda a, b: a)
    monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])

    # 富贵山庄：0.49 < 0.5 命中《寒冰咒》秘术
    fugui_inv = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_fugui_shanzhuang"),
        quantity=1,
    )
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.49)
    assert inventory_use.use_inventory_item(fugui_inv, manor)["rewards"]
    assert InventoryItem.objects.get(manor=manor, template__key="book_ice_curse").quantity == 1

    # 瓦岗寨：0.29 < 0.3 命中《静水筹谋》秘术
    wagang_inv = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_wagangzhai"),
        quantity=1,
    )
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.29)
    assert inventory_use.use_inventory_item(wagang_inv, manor)["rewards"]
    assert InventoryItem.objects.get(manor=manor, template__key="book_steadfast_planning").quantity == 1

    # 再次回滚验证与首次回滚快照完全一致
    migration_0330.revert_junior_chest_books(apps, schema)
    for key in chest_keys:
        tpl = ItemTemplate.objects.get(key=key)
        assert str(tpl.image) == preserved_images[key]
        assert tpl.effect_payload == reverted_payloads[key], key
