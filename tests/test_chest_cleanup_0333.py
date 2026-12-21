"""任务宝箱瘦身（清理 32 个废弃 v2 宝箱与图纸配方字段、取消器械图纸送材料）与迁移 0333 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from tests.mission_reward_content_helpers import assert_random_group

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0333 = import_module("gameplay.migrations.0333_strip_chest_blueprint_support_fields")


def _load_items_by_key() -> dict[str, dict]:
    return load_item_templates_by_key(DATA / "item_templates.yaml")


def test_item_templates_cleaned_of_v2_chests_and_blueprint_recipe_fields():
    raw_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in [DATA / "item_templates.yaml", *sorted((DATA / "items").glob("*.yaml"))]
    )
    items = _load_items_by_key()

    # 1. 不再残留历史 v2 任务宝箱与宝箱内嵌图纸配方字段
    assert not any(key.startswith("mission_chest_") and not key.startswith("mission_chest_v3_") for key in items)
    # 含后续新增的 5 个圣诞活动宝箱（mission_chest_v3_xueye_hongpaoke_t1..t5）
    assert sum(1 for key in items if key.startswith("mission_chest_v3_")) == 53
    assert "blueprint_material_support" not in raw_text
    assert "blueprint_forging_requirements" not in raw_text

    # 2. 保留既有独立旧箱与现役跨玩法宝箱
    for kept_key in (
        "fengshen_equipment_box",
        "civil_skill_book_box",
        "saiwai_equipment_box",
        "huashan_wulin_chest",
        "passive_skill_book_box",
    ):
        assert kept_key in items, kept_key

    # 3. 此前误改到旧 v2 宝箱的 4 处技能书掉率已迁移至现役 v3 宝箱
    assert_random_group(
        items["mission_chest_v3_huashan_lunjian"]["effect_payload"], 0.5, 1, {"book_thunder_control": 1}
    )
    assert_random_group(
        items["mission_chest_v3_wagangzhai_nixi"]["effect_payload"], 0.2, 1, {"book_fatal_chain_sword": 1}
    )
    assert_random_group(
        items["mission_chest_v3_shanhaiguan"]["effect_payload"],
        0.25,
        1,
        {"book_iron_wall_heart": 5, "book_last_chance_revival": 4},
    )
    assert_random_group(
        items["mission_chest_v3_shiren_daochang"]["effect_payload"],
        0.6,
        1,
        {"book_taiyi_wind": 1, "book_flower_rain": 1},
    )


@pytest.mark.django_db
def test_migration_0333_strips_blueprint_support_fields_and_opening_device_chest_grants_no_materials(
    django_user_model, monkeypatch
):
    items = _load_items_by_key()
    schema = SimpleNamespace(connection=connection)
    chest_key = "mission_chest_v3_jiguan_chuniao"
    preserved_image = "items/preserved_0333_chuniao.webp"

    defaults = _build_item_defaults(items[chest_key])
    defaults["image"] = preserved_image
    defaults["effect_payload"] = {
        **defaults["effect_payload"],
        "blueprint_material_support": {
            "blueprint_jiguanchuniao": [{"item_key": "tong", "min_quantity": 25, "max_quantity": 25}]
        },
        "blueprint_forging_requirements": {"blueprint_jiguanchuniao": 8},
    }
    ItemTemplate.objects.update_or_create(key=chest_key, defaults=defaults)

    # 历史 v2 数据库行（如老玩家仓库存量）不受 0333 影响
    legacy_payload = {"mission_reward_version": 1, "blueprint_material_support": {"bp": []}}
    ItemTemplate.objects.update_or_create(
        key="mission_chest_legacy_keep",
        defaults={"name": "旧箱", "effect_type": "loot_box", "effect_payload": legacy_payload},
    )

    for _ in range(2):
        migration_0333.strip_chest_blueprint_support_fields(apps, schema)

    chest = ItemTemplate.objects.get(key=chest_key)
    assert chest.image.name == preserved_image
    assert "blueprint_material_support" not in chest.effect_payload
    assert "blueprint_forging_requirements" not in chest.effect_payload
    assert chest.effect_payload == items[chest_key]["effect_payload"]
    assert ItemTemplate.objects.get(key="mission_chest_legacy_keep").effect_payload == legacy_payload

    # 真实开启机关雏鸟宝箱并命中图纸，仅发放图纸与常规固定奖励，不附赠图纸配套材料
    reward_keys = {r["item_key"] for r in chest.effect_payload["item_rewards"]} | {
        c["item_key"] for g in chest.effect_payload["random_item_groups"] for c in g["choices"]
    }
    for key in reward_keys:
        ItemTemplate.objects.update_or_create(key=key, defaults=_build_item_defaults(items[key]))
    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0333_chuniao"))
    inv = InventoryItem.objects.create(manor=manor, template=chest, quantity=1)
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
    monkeypatch.setattr(inventory_use.inventory_random, "randint", lambda a, b: a)
    monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])
    result = inventory_use.use_inventory_item(inv, manor)
    assert InventoryItem.objects.get(manor=manor, template__key="blueprint_jiguanchuniao").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="tong").quantity == 8
    assert all("图纸配套材料" not in row for row in result["rewards"])
