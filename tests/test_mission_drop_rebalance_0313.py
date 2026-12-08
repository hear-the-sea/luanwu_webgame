"""中高难任务装备掉落梯度校准与迁移 0313 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0313 = import_module("gameplay.migrations.0313_rebalance_high_difficulty_mission_drops")


def _load_yaml(filename: str) -> dict:
    if filename == "item_templates.yaml":
        return load_item_templates_payload(DATA / filename)
    return yaml.safe_load((DATA / filename).read_text(encoding="utf-8"))


def _choice_keys(payload: dict) -> set[str]:
    return {
        choice["item_key"]
        for group in (payload.get("random_item_groups") or [])
        for choice in (group.get("choices") or [])
    }


def _orange_drop_rates(items: dict[str, dict], recipes: dict[str, dict], chest_key: str) -> dict[str, float]:
    payload = items[chest_key]["effect_payload"]
    rates: dict[str, float] = {}
    for group in payload.get("random_item_groups") or []:
        chance = float(group["chance"])
        total_weight = sum(float(choice["weight"]) for choice in group["choices"])
        for choice in group["choices"]:
            item_key = choice["item_key"]
            result_key = recipes[item_key]["result_item_key"] if item_key in recipes else item_key
            target = items[result_key]
            if target["effect_type"].startswith("equip_") and target["rarity"] == "orange":
                rates[item_key] = round(rates.get(item_key, 0.0) + chance * float(choice["weight"]) / total_weight, 6)
    return rates


def test_drop_tier_alignment_and_zero_orange_inflation():
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    recipes = {entry["blueprint_key"]: entry for entry in _load_yaml("forge_blueprints.yaml")["recipes"]}

    # 1. 初级英雄救美承接霓裳绿装，比武招亲严守纯绿装（不掺蓝装）
    yingxiong_keys = _choice_keys(items["mission_chest_v3_yingxiong_jiumei"]["effect_payload"])
    assert {"equip_nichangyuyi", "equip_nichangwuxie"} <= yingxiong_keys
    biwu_keys = _choice_keys(items["mission_chest_v3_biwu_zhaoqin"]["effect_payload"])
    assert not ({"equip_nichangyuyi", "equip_nichangwuxie"} & biwu_keys)
    assert all(items[k]["rarity"] == "green" for k in biwu_keys if items[k]["effect_type"].startswith("equip_"))

    # 2. 十人道场补齐霓裳剑（严守纯蓝装，衔接 P4 比武招亲的霓裳绿装）；
    #    中级梁祝、广寒月饼不再掉落绿装；山海关不再掉落校尉蓝图纸
    daochang_keys = _choice_keys(items["mission_chest_v3_shiren_daochang"]["effect_payload"])
    assert "equip_nichangjian" in daochang_keys
    assert all(items[k]["rarity"] == "blue" for k in daochang_keys if items[k]["effect_type"].startswith("equip_"))

    liangzhu_keys = _choice_keys(items["mission_chest_v3_liangshanbo_zhuyingtai"]["effect_payload"])
    assert not any(items[k]["rarity"] == "green" for k in liangzhu_keys if items[k]["effect_type"].startswith("equip_"))
    assert "equip_nichangjian" in liangzhu_keys

    mooncake_keys = _choice_keys(items["mid_autumn_mooncake"]["effect_payload"])
    assert not any(items[k]["rarity"] == "green" for k in mooncake_keys if items[k]["effect_type"].startswith("equip_"))

    shanhaiguan_keys = _choice_keys(items["mission_chest_v3_shanhaiguan"]["effect_payload"])
    assert not (
        {
            "blueprint_xiaoweitoukie",
            "blueprint_xiaoweikaijia",
            "blueprint_xiaoweichangxue",
            "blueprint_xiaoweichangjian",
        }
        & shanhaiguan_keys
    )
    assert "experience_pineapple" in shanhaiguan_keys

    # 2b. 战国风华录宝箱：织田信长人物卡权重上调至 90（总权重 990），每次掉落 2~4 张
    sengoku_card_group = next(
        g
        for g in items["mission_chest_v3_sengoku_fenghualu"]["effect_payload"]["random_item_groups"]
        if g["label"] == "战国人物卡"
    )
    assert (sengoku_card_group["min_quantity"], sengoku_card_group["max_quantity"]) == (2, 4)
    sengoku_weights = {c["item_key"]: c["weight"] for c in sengoku_card_group["choices"]}
    assert sengoku_weights["sengoku_card_oda_nobunaga"] == 90
    assert sum(sengoku_weights.values()) == 990

    # 3. 洞天福地去玄武图纸/破军紫备，承接华山武林紫器（含天蚕宝衣稳住 P8 紫甲供给）+ 饕餮鼎图纸
    dongtian_keys = _choice_keys(items["mission_chest_v3_dongtian_fudi"]["effect_payload"])
    assert {
        "equip_tulongdao",
        "equip_ziweiruanjian",
        "equip_xiuhuazhen",
        "equip_yuxiao",
        "equip_tiancanbaoyi",
        "equip_zijinhulu",
        "blueprint_taotieding",
    } <= dongtian_keys
    assert not ({"blueprint_xuanwukui", "equip_pojunzhanjia", "equip_pojunhufu", "equip_wuqiaojian"} & dongtian_keys)

    # 4. 汜水关承接破军虎符并保留乌鞘剑；战龙1补充的卢与破军虎符；天蓬二层升为 14 经验西瓜
    sishui_keys = _choice_keys(items["mission_chest_v3_sishui_huaxiong_chengwei"]["effect_payload"])
    assert {"equip_pojunhufu", "equip_wuqiaojian"} <= sishui_keys
    yanshan_group = next(
        g
        for g in items["mission_chest_v3_zhanlong_yanshan_shizi"]["effect_payload"]["random_item_groups"]
        if g["label"] == "燕山紫锐"
    )
    assert yanshan_group["chance"] == 0.25
    assert {"equip_dilu", "equip_pojunhufu"} <= {c["item_key"] for c in yanshan_group["choices"]}
    tianpeng_xp = next(
        g
        for g in items["mission_chest_v3_tianpeng_dijiao_2"]["effect_payload"]["random_item_groups"]
        if g["label"] == "experience_watermelon"
    )
    assert (tianpeng_xp["chance"], tianpeng_xp["min_quantity"], tianpeng_xp["max_quantity"]) == (0.95, 14, 14)

    # 5. 终局 P11 四关与战龙三关不再产出基础紫装；终局资源收口到易筋经/春秋币/洗髓丹，
    #    仅在产出橙色器械图纸的两关保留轻量 10%(1~1) 锻材；全部橙装概率严格不涨
    for chest_key in (
        "mission_chest_v3_huashan_lunjian_advanced",
        "mission_chest_v3_fengbang_tianmen",
        "mission_chest_v3_baimenlou_mingyun_jueze",
        "mission_chest_v3_zhanlong_wuhu_shizhen",
        "mission_chest_v3_zhanlong_changban_duanqiao",
    ):
        keys = _choice_keys(items[chest_key]["effect_payload"])
        assert not any(
            items[k]["effect_type"].startswith("equip_") and items[k]["rarity"] != "orange" for k in keys
        ), f"{chest_key} still contains non-orange equipment"
        assert {"yijinjing", "chunqiu_coin"} <= keys

    for chest_key in (
        "mission_chest_v3_huashan_lunjian_advanced",
        "mission_chest_v3_baimenlou_mingyun_jueze",
        "mission_chest_v3_zhanlong_changban_duanqiao",
        "mission_chest_v3_zhanlong_changban_tuwei",
        "mission_chest_v3_zhuolu_zhongyuan",
    ):
        assert "xuan_tie_essence" not in _choice_keys(items[chest_key]["effect_payload"])

    for chest_key in (
        "mission_chest_v3_fengbang_tianmen",
        "mission_chest_v3_zhanlong_wuhu_shizhen",
    ):
        forge_group = next(
            g
            for g in items[chest_key]["effect_payload"]["random_item_groups"]
            if any(c["item_key"] == "xuan_tie_essence" for c in g["choices"])
        )
        assert 0 < forge_group["chance"] <= 1
        assert forge_group["min_quantity"] == forge_group["max_quantity"] == 1

    # 高难副本橙装/橙图单件掉落池成员完整且单件期望概率均在合理稀有区间 (0, 0.25]
    expected_orange_pools = {
        "mission_chest_v3_huashan_lunjian_advanced": {
            "equip_xuantiechongjian",
            "equip_yitianjian",
            "equip_dagoubang",
            "equip_ruanweijia",
            "equip_shendiao",
        },
        "mission_chest_v3_fengbang_tianmen": {
            "equip_zhuxianjian",
            "equip_fengshenbang",
            "equip_shanheshejitu",
            "equip_qiankunshengong",
            "equip_taiqingyuce",
            "equip_hundunlongpao",
            "blueprint_feiyuan",
            "blueprint_chixiaojifeng",
            "blueprint_mojiajiguanren",
        },
        "mission_chest_v3_baimenlou_mingyun_jueze": {
            "equip_fangtianhuaji",
            "equip_longlinzhanjia",
            "equip_chituma",
            "equip_shufazijinkuan",
            "equip_lvbuzhanxue",
        },
        "mission_chest_v3_zhanlong_wuhu_shizhen": {
            "equip_shuduanbaijinpao",
            "equip_longdanqiang",
            "equip_chituma",
            "blueprint_feiyuan",
            "blueprint_chixiaojifeng",
            "blueprint_mojiajiguanren",
        },
        "mission_chest_v3_zhuolu_zhongyuan": {
            "blueprint_chiyoujia",
            "equip_chiyouzhanxue",
            "equip_tuwujian",
            "equip_xuanyuanjian",
            "equip_longhuangguan",
        },
    }
    for chest_key, expected_keys in expected_orange_pools.items():
        rates = _orange_drop_rates(items, recipes, chest_key)
        assert set(rates) == expected_keys, chest_key
        assert all(0 < rate <= 0.25 for rate in rates.values()), (chest_key, rates)


@pytest.mark.django_db
def test_migration_0313_is_idempotent_preserves_images_and_real_open_grants_materials(django_user_model, monkeypatch):
    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    unrelated, _ = ItemTemplate.objects.update_or_create(
        key="mig_0313_unrelated",
        defaults={"name": "无关保留道具", "effect_type": "tool", "effect_payload": {"keep": 1}},
    )
    preserved_images: dict[str, str] = {}
    for key in migration_0313.UPDATED_CHEST_KEYS:
        img = f"items/preserved_{key}.webp"
        preserved_images[key] = img
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": items[key]["name"],
                "description": "旧文案",
                "effect_type": "loot_box",
                "rarity": items[key]["rarity"],
                "is_usable": True,
                "storage_space": items[key]["storage_space"],
                "image": img,
                "effect_payload": {"legacy": True},
            },
        )

    for _ in range(2):
        migration_0313.sync_rebalanced_mission_drops(apps, SimpleNamespace(connection=connection))

    unrelated.refresh_from_db()
    assert unrelated.effect_payload == {"keep": 1}

    for key, img in preserved_images.items():
        tpl = ItemTemplate.objects.get(key=key)
        assert str(tpl.image) == img
        assert tpl.effect_payload == items[key]["effect_payload"]
        assert tpl.description == items[key]["description"]

    # 真实开启同步后的洞天福地宝箱，验证饕餮鼎图纸正常发放
    dongtian_tpl = ItemTemplate.objects.get(key="mission_chest_v3_dongtian_fudi")
    payload = dongtian_tpl.effect_payload
    needed = {r["item_key"] for r in payload["item_rewards"]} | {
        c["item_key"] for g in payload["random_item_groups"] for c in g["choices"]
    }
    for k in needed:
        entry = items[k]
        ItemTemplate.objects.update_or_create(
            key=k,
            defaults={
                "name": entry["name"],
                "effect_type": entry["effect_type"],
                "rarity": entry.get("rarity", "gray"),
                "is_usable": bool(entry.get("is_usable", False)),
                "effect_payload": entry.get("effect_payload") or {},
            },
        )
    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0313_open_dongtian"))
    inv = InventoryItem.objects.create(manor=manor, template=dongtian_tpl, quantity=1, bound_quantity=1)
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
    monkeypatch.setattr(inventory_use.inventory_random, "randint", lambda a, b: a)
    inventory_use.use_inventory_item(inv, manor)
    assert "blueprint_material_support" not in payload
    assert InventoryItem.objects.get(manor=manor, template__key="blueprint_taotieding").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="tong").quantity == 12
    assert InventoryItem.objects.get(manor=manor, template__key="xi").quantity == 8
    assert InventoryItem.objects.get(manor=manor, template__key="tie").quantity == 5
