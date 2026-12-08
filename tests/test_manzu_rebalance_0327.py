"""蛮族双关难度/掉落调整、蒲巴乙门客卡权重与迁移 0327 回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from tests.mission_reward_content_helpers import assert_random_group_contract, reward_item_keys

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0327 = import_module("gameplay.migrations.0327_rebalance_manzu_missions_and_pubayi_card")


def _load_yaml_by_key(filename: str, root_key: str) -> dict[str, dict]:
    payload = (
        load_item_templates_payload(DATA / filename)
        if filename == "item_templates.yaml"
        else yaml.safe_load((DATA / filename).read_text(encoding="utf-8"))
    )
    return {entry["key"]: entry for entry in payload[root_key]}


def test_0327_snapshots_match_current_yaml_and_preserve_legacy_v2_chests():
    missions = _load_yaml_by_key("mission_templates.yaml", "missions")
    items = _load_yaml_by_key("item_templates.yaml", "items")

    for mission_key, expected_fields in migration_0327.MISSION_UPDATES.items():
        for field_name, expected_value in expected_fields.items():
            assert missions[mission_key][field_name] == expected_value

    cleaned_chest_meta_keys = {
        "mission_key",
        "reward_theme",
        "reward_balance_version",
        "experience_fruit_source",
        "blueprint_material_support",
        "blueprint_forging_requirements",
    }
    for field_name, expected_value in migration_0327.ITEM_UPDATES["pubayi_guest_card"].items():
        assert items["pubayi_guest_card"][field_name] == expected_value
    manzu_payload = items["mission_chest_v3_manzu_ruqin"]["effect_payload"]
    assert not (set(manzu_payload) & cleaned_chest_meta_keys)
    assert manzu_payload["item_rewards"] == (
        migration_0327.ITEM_UPDATES["mission_chest_v3_manzu_ruqin"]["effect_payload"]["item_rewards"]
    )
    assert_random_group_contract(manzu_payload, {"experience_pineapple": 1})
    assert_random_group_contract(manzu_payload, {"pubayi_guest_card": 1}, quantity=1)

    # 追击蛮族宝箱的技能书条目后续由 0328 进一步收紧，蒲巴乙门客卡与基础补给保持 0327 契约
    zhuiji_payload = items["mission_chest_v3_zhuiji_manzu"]["effect_payload"]
    assert_random_group_contract(zhuiji_payload, {"pubayi_guest_card": 1}, quantity=1)
    assert (
        zhuiji_payload["item_rewards"]
        == migration_0327.ITEM_UPDATES["mission_chest_v3_zhuiji_manzu"]["effect_payload"]["item_rewards"]
    )

    choices = {c["template_key"]: c["weight"] for c in items["pubayi_guest_card"]["effect_payload"]["choices"]}
    assert choices == {"pubayi_green": 60, "pubayi_blue": 40}

    assert missions["manzu_ruqin"]["is_defense"] is True
    assert missions["manzu_ruqin"]["base_travel_time"] == 1800

    # 历史 v2 宝箱已从 YAML 清理
    assert "mission_chest_manzu_ruqin" not in items
    assert "mission_chest_zhuiji_manzu" not in items


@pytest.mark.django_db
def test_migration_0327_is_idempotent_reversible_preserves_images_and_opens_chests(django_user_model, monkeypatch):
    items = _load_yaml_by_key("item_templates.yaml", "items")
    schema = SimpleNamespace(connection=connection)

    unrelated_mission, _ = MissionTemplate.objects.update_or_create(
        key="mig_0327_unrelated_mission",
        defaults={"name": "无关保留任务", "difficulty": "advanced", "drop_table": {"silver": 12345}},
    )
    unrelated_item, _ = ItemTemplate.objects.update_or_create(
        key="mig_0327_unrelated_item",
        defaults={"name": "无关保留道具", "effect_type": "tool", "effect_payload": {"keep": 1}},
    )

    for mission_key, prev_fields in migration_0327.PREVIOUS_MISSION_UPDATES.items():
        MissionTemplate.objects.update_or_create(
            key=mission_key,
            defaults={
                "name": mission_key,
                "description": f"保留文案-{mission_key}",
                "is_defense": mission_key == "manzu_ruqin",
                **deepcopy(prev_fields),
            },
        )

    preserved_images: dict[str, str] = {}
    for item_key, prev_fields in migration_0327.PREVIOUS_ITEM_UPDATES.items():
        img = f"items/preserved_0327_{item_key}.webp"
        preserved_images[item_key] = img
        entry = items[item_key]
        ItemTemplate.objects.update_or_create(
            key=item_key,
            defaults={
                "name": entry["name"],
                "description": f"保留道具文案-{item_key}",
                "effect_type": entry["effect_type"],
                "rarity": prev_fields.get("rarity", entry["rarity"]),
                "is_usable": bool(entry.get("is_usable", True)),
                "storage_space": int(entry.get("storage_space", 5)),
                "tradeable": bool(entry.get("tradeable", False)),
                "image": img,
                "effect_payload": deepcopy(prev_fields["effect_payload"]),
            },
        )

    # 正向执行两次验证幂等性
    for _ in range(2):
        migration_0327.apply_manzu_rebalance(apps, schema)

    for mission_key, expected_fields in migration_0327.MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=mission_key)
        assert mission.description == f"保留文案-{mission_key}"
        for field_name, expected_value in expected_fields.items():
            assert getattr(mission, field_name) == expected_value

    for item_key, expected_fields in migration_0327.ITEM_UPDATES.items():
        tpl = ItemTemplate.objects.get(key=item_key)
        assert str(tpl.image) == preserved_images[item_key]
        assert tpl.description == f"保留道具文案-{item_key}"
        for field_name, expected_value in expected_fields.items():
            assert getattr(tpl, field_name) == expected_value

    unrelated_mission.refresh_from_db()
    assert unrelated_mission.drop_table == {"silver": 12345}
    unrelated_item.refresh_from_db()
    assert unrelated_item.effect_payload == {"keep": 1}

    # 真实开启同步后的两个 v3 宝箱，校验蒲巴乙门客卡与迁移后的文系秘术正常发放
    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0327_open_tester"))
    for chest_key in ("mission_chest_v3_manzu_ruqin", "mission_chest_v3_zhuiji_manzu"):
        chest_tpl = ItemTemplate.objects.get(key=chest_key)
        for reward_key in reward_item_keys(chest_tpl.effect_payload):
            if reward_key == "pubayi_guest_card":
                continue
            entry = items[reward_key]
            ItemTemplate.objects.update_or_create(
                key=reward_key,
                defaults={
                    "name": entry["name"],
                    "effect_type": entry["effect_type"],
                    "rarity": entry.get("rarity", "black"),
                    "is_usable": bool(entry.get("is_usable", False)),
                    "effect_payload": deepcopy(entry.get("effect_payload") or {}),
                },
            )
        inv = InventoryItem.objects.create(manor=manor, template=chest_tpl, quantity=1, bound_quantity=1)
        monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
        monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])
        result = inventory_use.use_inventory_item(inv, manor)
        assert result["rewards"]

    assert InventoryItem.objects.get(manor=manor, template__key="pubayi_guest_card").quantity == 2
    assert InventoryItem.objects.get(manor=manor, template__key="book_flower_rain").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="book_five_thunder_descent").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="experience_pineapple").quantity == 17

    # 反向回滚验证
    migration_0327.revert_manzu_rebalance(apps, schema)
    for mission_key, prev_fields in migration_0327.PREVIOUS_MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=mission_key)
        for field_name, prev_value in prev_fields.items():
            assert getattr(mission, field_name) == prev_value
    for item_key, prev_fields in migration_0327.PREVIOUS_ITEM_UPDATES.items():
        tpl = ItemTemplate.objects.get(key=item_key)
        assert str(tpl.image) == preserved_images[item_key]
        for field_name, prev_value in prev_fields.items():
            assert getattr(tpl, field_name) == prev_value
