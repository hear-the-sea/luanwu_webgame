"""任务宝箱 P0~P3 掉率上调与迁移 0326 回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_guaranteed_reward,
    assert_random_group_contract,
    reward_item_keys,
)

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0326 = import_module("gameplay.migrations.0326_rebalance_mission_chest_drop_rates")


def _load_items() -> dict[str, dict]:
    payload = load_item_templates_payload((DATA / "item_templates.yaml"))
    return {entry["key"]: entry for entry in payload["items"]}


def _group_by_label(payload: dict, label: str) -> dict:
    return next(group for group in payload["random_item_groups"] if group["label"] == label)


def test_p0_to_p3_mission_chest_drop_rates_match_rebalance_contract():
    items = _load_items()

    # P0: 五虎试阵与姓氏李/张宝箱保持必得奖励与核心随机掉落池结构契约
    wuhu = items["mission_chest_v3_zhanlong_wuhu_shizhen"]["effect_payload"]
    assert_random_group_contract(wuhu, {"zhaoyun_guest_scroll": 1}, quantity=1)
    assert_random_group_contract(
        wuhu, {"blueprint_feiyuan": 1, "blueprint_chixiaojifeng": 1, "blueprint_mojiajiguanren": 1}, quantity=1
    )
    assert_random_group_contract(
        wuhu, {"equip_shuduanbaijinpao": 2, "equip_longdanqiang": 2, "equip_chituma": 1}, quantity=1
    )

    li = items["mission_chest_v3_surname_legend_li"]["effect_payload"]
    assert_guaranteed_reward(li, "li_plum", min_quantity=2)
    assert_fixed_reward(li, "villain_card", 1)
    assert_random_group_contract(li, {"li_clan_card": 1}, quantity=1)
    assert_random_group_contract(li, {"equip_qingshuanglu": 1, "equip_longjingzhu": 1}, quantity=1)
    assert all(group["label"] != "villain_card" for group in li["random_item_groups"])

    zhang = items["mission_chest_v3_surname_legend_zhang"]["effect_payload"]
    assert_guaranteed_reward(zhang, "experience_pineapple", min_quantity=1)
    assert_fixed_reward(zhang, "villain_card", 1)
    assert_random_group_contract(zhang, {"zhang_clan_card": 1}, quantity=1)
    assert all(group["label"] != "villain_card" for group in zhang["random_item_groups"])

    # P1: 逐鹿中原总权重仍为 1000，终局橙装池与战国卡配置完整
    zhuolu_group = _group_by_label(items["mission_chest_v3_zhuolu_zhongyuan"]["effect_payload"], "蚩尤秘藏")
    zhuolu_weights = {c["item_key"]: c["weight"] for c in zhuolu_group["choices"]}
    assert sum(zhuolu_weights.values()) == 1000
    assert {
        "blueprint_chiyoujia",
        "equip_chiyouzhanxue",
        "equip_tuwujian",
        "equip_xuanyuanjian",
        "equip_longhuangguan",
        "chunqiu_coin",
    } <= set(zhuolu_weights)

    for chest_key, label in (
        ("mission_chest_v3_shier_xianyin", "仙印橙饰"),
        ("mission_chest_v3_guandu_zhizhan", "官渡橙色军备"),
        ("mission_chest_v3_hulao_qunying_zhan_lvbu", "飞将名器"),
        ("mission_chest_v3_huashan_lunjian_advanced", "武林橙器"),
        ("mission_chest_v3_zhanlong_yanshan_shizi", "燕山橙珍"),
        ("mission_chest_v3_zhanlong_changban_tuwei", "长坂橙珍"),
        ("mission_chest_v3_zhanlong_changban_duanqiao", "当阳橙珍"),
        ("mission_chest_v3_fengbang_tianmen", "封神至宝"),
        ("mission_chest_v3_fengbang_tianmen", "blueprint_top_orange"),
        ("mission_chest_v3_baimenlou_mingyun_jueze", "diaochan_guest_scroll"),
        ("mission_chest_v3_baimenlou_mingyun_jueze", "白门楼橙色名器"),
    ):
        chance = _group_by_label(items[chest_key]["effect_payload"], label)["chance"]
        assert 0 < chance <= 1, (chest_key, label, chance)

    sengoku_group = _group_by_label(items["mission_chest_v3_sengoku_fenghualu"]["effect_payload"], "战国人物卡")
    assert 1 <= sengoku_group["min_quantity"] <= sengoku_group["max_quantity"]
    assert next(c["weight"] for c in sengoku_group["choices"] if c["item_key"] == "sengoku_card_oda_nobunaga") > 0

    # P2: 四面楚歌被动池、蛮族入侵、追击蛮族与易筋秘境保持结构契约
    simian_books = _group_by_label(items["mission_chest_v3_simian_chuge"]["effect_payload"], "被动秘术")
    assert 0 < simian_books["chance"] <= 1
    assert {c["item_key"] for c in simian_books["choices"]} == {
        "book_last_chance_revival",
        "book_draw_enemy_blades",
        "book_desperate_beast",
    }

    manzu = items["mission_chest_v3_manzu_ruqin"]["effect_payload"]
    assert_random_group_contract(manzu, {"experience_pineapple": 1})
    assert "mission_chest_manzu_ruqin" not in items

    assert (
        0 < _group_by_label(items["mission_chest_v3_zhuiji_manzu"]["effect_payload"], "book_dragon_roar")["chance"] <= 1
    )

    yijin = items["mission_chest_v3_yijin_mijing"]["effect_payload"]
    assert_random_group_contract(yijin, {"xisuidan": 1}, quantity=1)
    assert_random_group_contract(yijin, {"millennium_zhuguo": 1}, quantity=1)
    yijin_books = _group_by_label(yijin, "高级技能书")
    assert 0 < yijin_books["chance"] <= 1
    assert all(items[c["item_key"]]["rarity"] == "purple" for c in yijin_books["choices"])
    assert not (
        {"book_shenyi_poxu", "book_dragon_roar", "book_brahma_true_fire", "book_bloodthirsty_fury"}
        & {c["item_key"] for c in yijin_books["choices"]}
    )

    # P3: 梁祝保留四档额外好人卡随机组（与重阳口径一致）
    liangzhu = items["mission_chest_v3_liangshanbo_zhuyingtai"]["effect_payload"]
    assert_fixed_reward(liangzhu, "haorenka", 1)
    for qty in (1, 2, 4, 10):
        assert_random_group_contract(liangzhu, {"haorenka": 1}, quantity=qty)


@pytest.mark.django_db
def test_migration_0326_is_idempotent_preserves_images_and_opens_updated_chests(django_user_model, monkeypatch):
    items = _load_items()
    unrelated, _ = ItemTemplate.objects.update_or_create(
        key="mig_0326_unrelated",
        defaults={"name": "无关保留道具", "effect_type": "tool", "effect_payload": {"keep": 1}},
    )
    preserved_images: dict[str, str] = {}
    for key in migration_0326.UPDATED_CHEST_KEYS:
        img = f"items/preserved_0326_{key}.webp"
        preserved_images[key] = img
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": items[key]["name"],
                "description": "旧掉率文案",
                "effect_type": "loot_box",
                "rarity": items[key]["rarity"],
                "is_usable": True,
                "storage_space": items[key]["storage_space"],
                "image": img,
                "effect_payload": {"legacy": True},
            },
        )

    for _ in range(2):
        migration_0326.sync_rebalanced_mission_chest_drop_rates(apps, SimpleNamespace(connection=connection))

    unrelated.refresh_from_db()
    assert unrelated.effect_payload == {"keep": 1}

    for key, img in preserved_images.items():
        tpl = ItemTemplate.objects.get(key=key)
        assert str(tpl.image) == img
        assert tpl.effect_payload == items[key]["effect_payload"]
        assert tpl.description == items[key]["description"]

    # 真实开启同步后的梁祝宝箱与李氏宝箱，校验必得恶人卡与额外好人卡正常发放
    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0326_open_tester"))
    for chest_key in ("mission_chest_v3_surname_legend_li", "mission_chest_v3_liangshanbo_zhuyingtai"):
        chest_tpl = ItemTemplate.objects.get(key=chest_key)
        for reward_key in reward_item_keys(chest_tpl.effect_payload):
            entry = items[reward_key]
            ItemTemplate.objects.update_or_create(
                key=reward_key,
                defaults={
                    "name": entry["name"],
                    "effect_type": entry["effect_type"],
                    "rarity": entry.get("rarity", "gray"),
                    "is_usable": bool(entry.get("is_usable", False)),
                    "effect_payload": entry.get("effect_payload") or {},
                },
            )
        inv = InventoryItem.objects.create(manor=manor, template=chest_tpl, quantity=1, bound_quantity=1)
        monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
        monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])
        result = inventory_use.use_inventory_item(inv, manor)
        assert result["rewards"]

    assert InventoryItem.objects.get(manor=manor, template__key="villain_card").quantity == 1
    assert InventoryItem.objects.get(manor=manor, template__key="li_clan_card").quantity == 1
    # 梁祝宝箱：1 必得 + 1 + 2 + 4 + 10 = 18 张好人卡（random 恒为 0.0 全命中）
    assert InventoryItem.objects.get(manor=manor, template__key="haorenka").quantity == 18
