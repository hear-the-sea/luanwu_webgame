"""初级过渡任务「英雄救美」配置、门客卡、非商店装备唯一性与迁移 0336 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.test import override_settings

from core.exceptions import GuestAlreadyOwnedError
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from guests.models import GuestTemplate

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0336 = import_module("gameplay.migrations.0336_yingxiong_jiumei_mission")


def _load_yaml(relative_path: str) -> dict:
    path = DATA / relative_path
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(path)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_yingxiong_jiumei_yaml_contract_and_avatars():
    missions = {row["key"]: row for row in _load_yaml("mission_templates.yaml")["missions"]}
    mission = missions["yingxiong_jiumei"]

    assert mission["name"] == "英雄救美"
    assert mission["difficulty"] == "junior"
    assert mission["display_order"] == 4
    assert mission["guest_only"] is False
    assert mission["enemy_troops"] == {"dao_ke": 100}
    assert mission["enemy_technology"] == {"level": 3, "guest_level": 20, "guest_bonus": 0.05}
    assert mission["enemy_guests"] == [
        {"key": "task_yingxiong_huadan", "label": "花旦"},
        {"key": "task_yingxiong_laosheng", "label": "老生"},
        {"key": "task_yingxiong_wuchou", "label": "武丑"},
    ]
    assert mission["drop_table"] == {"silver": 15000, "mission_chest_v3_yingxiong_jiumei": 1}
    assert mission["daily_limit"] == 3
    assert mission["mission_card_daily_limit"] == 3
    assert len(mission["description"].strip()) >= 200
    assert "宝箱" not in mission["description"]
    assert "百名刀客" not in mission["description"]

    special_green = {row["key"]: row for row in _load_yaml("guests/special.yaml")["heroes"]["green"]}
    for key, avatar in (
        ("task_yingxiong_huadan", "46-03_花旦.png"),
        ("task_yingxiong_laosheng", "46-04_老生.png"),
        ("task_yingxiong_wuchou", "46-06_武丑.png"),
    ):
        entry = special_green[key]
        assert entry["recruitable"] is False
        assert not entry.get("skills")
        assert entry["avatar"] == avatar
        assert (DATA / "images" / "guests" / avatar).is_file()

    original = _load_yaml("guests/original.yaml")["heroes"]
    sun_aniu = next(row for row in original["green"] if row["key"] == "orig_sun_aniu")
    xiaomei = next(row for row in original["blue"] if row["key"] == "orig_xiaomei")

    assert sun_aniu["name"] == "孙阿牛"
    assert sun_aniu["archetype"] == "military"
    assert sun_aniu["recruitable"] is False
    assert sun_aniu["avatar"] == "孙阿牛.png"
    assert sun_aniu["growth_range"] == [5, 7]
    assert sun_aniu["attribute_weights"] == {"force": 42, "intellect": 8, "defense": 30, "agility": 20}
    assert (DATA / "images" / "guests" / sun_aniu["avatar"]).is_file()

    assert xiaomei["name"] == "小美"
    assert xiaomei["archetype"] == "civil"
    assert xiaomei["recruitable"] is False
    assert xiaomei["avatar"] == "xiaomei.png"
    assert xiaomei["growth_range"] == [6, 9]
    assert xiaomei["attribute_weights"] == {"force": 10, "intellect": 45, "defense": 17, "agility": 28}
    assert (DATA / "images" / "guests" / xiaomei["avatar"]).is_file()


def test_junior_mission_equipment_pools_never_sell_in_shop_and_do_not_overlap():
    items = {row["key"]: row for row in _load_yaml("item_templates.yaml")["items"]}
    shop_keys = {row["item_key"] for row in _load_yaml("shop_items.yaml")["items"]}

    junior_equip_chests = (
        "mission_chest_v3_jingyanggang",
        "mission_chest_v3_huashan_lunjian",
        "mission_chest_v3_fugui_shanzhuang",
        "mission_chest_v3_yingxiong_jiumei",
        "mission_chest_v3_wulongshan",
        "mission_chest_v3_wagangzhai",
        "mission_chest_v3_biwu_zhaoqin",
    )
    seen_equipment: dict[str, str] = {}
    for chest_key in junior_equip_chests:
        payload = items[chest_key]["effect_payload"]
        for group in payload.get("random_item_groups") or []:
            for choice in group.get("choices") or []:
                item_key = choice["item_key"]
                item = items[item_key]
                if str(item.get("effect_type") or "").startswith("equip_"):
                    assert item_key not in shop_keys, f"{chest_key} 不应包含商店可买装备 {item_key}"
                    assert (
                        item_key not in seen_equipment
                    ), f"初级任务装备池重复：{item_key} 同时出现在 {seen_equipment[item_key]} 与 {chest_key}"
                    seen_equipment[item_key] = chest_key


@pytest.mark.django_db
def test_migration_0336_syncs_mission_guests_cards_and_is_idempotent_and_reversible(tmp_path, django_user_model):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        # 先预置旧版比武招亲宝箱与旧顺序初级任务，模拟线上真实环境
        biwu_chest, _ = ItemTemplate.objects.update_or_create(
            key="mission_chest_v3_biwu_zhaoqin",
            defaults={
                "name": "比武招亲宝箱",
                "effect_type": ItemTemplate.EffectType.LOOT_BOX,
                "is_usable": True,
                "effect_payload": {
                    "mission_reward_version": 1,
                    "item_rewards": [],
                    "random_item_groups": [
                        {
                            "label": "biwu_equipment_pool",
                            "chance": 0.6,
                            "min_quantity": 1,
                            "max_quantity": 1,
                            "choices": [
                                {"item_key": "equip_jifengxue", "weight": 1},
                                {"item_key": "equip_nichangyuyi", "weight": 1},
                                {"item_key": "equip_nichangwuxie", "weight": 1},
                                {"item_key": "equip_hushenfu", "weight": 1},
                            ],
                        }
                    ],
                },
            },
        )
        for key, (prev_order, _new_order) in migration_0336.SHIFTED_JUNIOR_DISPLAY_ORDER.items():
            MissionTemplate.objects.update_or_create(
                key=key,
                defaults={"name": key, "difficulty": MissionTemplate.Difficulty.JUNIOR, "display_order": prev_order},
            )

        schema = SimpleNamespace(connection=connection)
        for _ in range(2):
            migration_0336.apply_yingxiong_jiumei_mission(apps, schema)

        mission = MissionTemplate.objects.get(key="yingxiong_jiumei")
        assert mission.display_order == 4
        assert mission.enemy_troops == {"dao_ke": 100}
        assert len(mission.enemy_guests) == 3

        for key, (_prev_order, new_order) in migration_0336.SHIFTED_JUNIOR_DISPLAY_ORDER.items():
            assert MissionTemplate.objects.get(key=key).display_order == new_order

        biwu_chest.refresh_from_db()
        biwu_pool_keys = [c["item_key"] for c in biwu_chest.effect_payload["random_item_groups"][0]["choices"]]
        assert biwu_pool_keys == ["equip_jifengxue", "equip_hushenfu"]

        sun_tpl = GuestTemplate.objects.get(key="orig_sun_aniu")
        xiaomei_tpl = GuestTemplate.objects.get(key="orig_xiaomei")
        assert (sun_tpl.rarity, sun_tpl.base_attack, sun_tpl.base_hp) == ("green", 41, 400)
        assert (xiaomei_tpl.rarity, xiaomei_tpl.base_intellect, xiaomei_tpl.base_hp) == ("blue", 40, 600)
        for enemy_key in ("task_yingxiong_huadan", "task_yingxiong_laosheng", "task_yingxiong_wuchou"):
            enemy_tpl = GuestTemplate.objects.get(key=enemy_key)
            assert enemy_tpl.initial_skills.count() == 0

        # 验证两张门客卡在真实仓库使用链路中可正常招募，且重复使用受独占限制拦截
        user = django_user_model.objects.create_user(username="yingxiong_tester", password="pass123")
        manor = ensure_manor(user)
        for card_key, expected_tpl_key in (
            ("sun_aniu_guest_card", "orig_sun_aniu"),
            ("xiaomei_guest_card", "orig_xiaomei"),
        ):
            card_tpl = ItemTemplate.objects.get(key=card_key)
            inv = InventoryItem.objects.create(
                manor=manor,
                template=card_tpl,
                quantity=2,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
            use_inventory_item(inv, manor)
            inv.refresh_from_db()
            assert inv.quantity == 1
            assert manor.guests.filter(template__key=expected_tpl_key).count() == 1

            with pytest.raises(GuestAlreadyOwnedError):
                use_inventory_item(inv, manor)
            inv.refresh_from_db()
            assert inv.quantity == 1

        # 验证可逆迁移恢复原比武招亲掉落与顺序
        migration_0336.revert_yingxiong_jiumei_mission(apps, schema)
        assert not MissionTemplate.objects.filter(key="yingxiong_jiumei").exists()
        for key, (prev_order, _new_order) in migration_0336.SHIFTED_JUNIOR_DISPLAY_ORDER.items():
            assert MissionTemplate.objects.get(key=key).display_order == prev_order
        biwu_chest.refresh_from_db()
        biwu_pool_keys = [c["item_key"] for c in biwu_chest.effect_payload["random_item_groups"][0]["choices"]]
        assert biwu_pool_keys == [
            "equip_jifengxue",
            "equip_nichangyuyi",
            "equip_nichangwuxie",
            "equip_hushenfu",
        ]
