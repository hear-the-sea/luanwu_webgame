"""技能书分层分布、毕业书稀缺度约束与迁移 0328 回归测试。"""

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
from gameplay.management.commands.load_item_templates import _build_item_defaults
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from guests.models import Skill
from tests.mission_reward_content_helpers import assert_random_group_contract, reward_item_keys

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0328 = import_module("gameplay.migrations.0328_rebalance_skill_book_distribution")

ALL_GREEN_BOOKS = {
    "book_ice_curse",
    "book_thunder_control",
    "book_dragon_break_curse",
    "book_endless_chatter",
    "book_taiyi_wind",
    "book_steadfast_planning",
    "book_iron_wall_heart",
}
ALL_BLUE_BOOKS = {
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_last_chance_revival",
    "book_draw_enemy_blades",
    "book_tangseng_sermon",
    "book_thunder_nine_heavens",
}
ROUTINE_PURPLE_BOOKS = {
    "book_five_thunder_descent",
    "book_prison_break_blade",
    "book_hell_instant_formation",
    "book_meteor_pierce_moon",
    "book_desperate_beast",
    "book_comrade_command",
}
GUILD_BIS_PURPLE_BOOKS = {
    "book_brahma_true_fire",
    "book_city_felling_strike",
    "book_stratagem_burst",
    "book_bloodthirsty_fury",
}
EXCLUSIVE_BIS_PURPLE_BOOKS = {
    "book_dragon_roar",
    "book_shenyi_poxu",
    "book_ceyin_heji",
    "book_qizheng_xiangsheng",
}
ALL_BIS_PURPLE_BOOKS = GUILD_BIS_PURPLE_BOOKS | EXCLUSIVE_BIS_PURPLE_BOOKS


def _load_yaml_by_key(filename: str, root_key: str) -> dict[str, dict]:
    payload = (
        load_item_templates_payload(DATA / filename)
        if filename == "item_templates.yaml"
        else yaml.safe_load((DATA / filename).read_text(encoding="utf-8"))
    )
    return {entry["key"]: entry for entry in payload[root_key]}


def test_skill_book_prices_schema_and_tier_separation():
    items = _load_yaml_by_key("item_templates.yaml", "items")
    skills = _load_yaml_by_key("guest_skills.yaml", "skills")
    missions = _load_yaml_by_key("mission_templates.yaml", "missions")

    # 1. dragon_roar 显式声明 kind: active
    assert skills["dragon_roar"]["kind"] == "active"

    # 2. 技能书定价严格按品质单调递增（无跨档倒挂）
    books = [entry for entry in items.values() if entry.get("effect_type") == "skill_book"]
    assert len(books) == 32
    green_prices = [b["price"] for b in books if b["rarity"] == "green"]
    blue_prices = [b["price"] for b in books if b["rarity"] == "blue"]
    purple_prices = [b["price"] for b in books if b["rarity"] == "purple"]
    assert max(green_prices) == 80000 < min(blue_prices)
    assert max(blue_prices) == 300000 < min(purple_prices)
    assert items["book_meteor_pierce_moon"]["price"] == 660000

    # 3. 帮会书箱严格按新 3 级体系分层（1级蓝85%+常规紫15%，2级常规紫90%+毕业紫10%，3级常规紫75%+毕业紫25%）
    blue_payload = items["guild_skill_book_box_blue"]["effect_payload"]
    assert "random_item_groups" not in blue_payload
    blue_choices = blue_payload["skill_book_choices"]
    assert {c["item_key"] for c in blue_choices} == ALL_BLUE_BOOKS | ROUTINE_PURPLE_BOOKS
    assert sum(c["weight"] for c in blue_choices) == 200
    assert sum(c["weight"] for c in blue_choices if c["item_key"] in ALL_BLUE_BOOKS) == 170
    assert sum(c["weight"] for c in blue_choices if c["item_key"] in ROUTINE_PURPLE_BOOKS) == 30

    purple_choices = items["guild_skill_book_box_purple"]["effect_payload"]["skill_book_choices"]
    assert {c["item_key"] for c in purple_choices} == ROUTINE_PURPLE_BOOKS
    assert sum(c["weight"] for c in purple_choices) == 100

    refined_payload = items["guild_skill_book_box_refined"]["effect_payload"]
    assert "random_item_groups" not in refined_payload
    refined_choices = refined_payload["skill_book_choices"]
    assert sum(c["weight"] for c in refined_choices) == 200
    assert {c["item_key"] for c in refined_choices} == ROUTINE_PURPLE_BOOKS | GUILD_BIS_PURPLE_BOOKS
    assert sum(c["weight"] for c in refined_choices if c["item_key"] in ALL_BIS_PURPLE_BOOKS) == 20

    master_payload = items["guild_skill_book_box_master"]["effect_payload"]
    assert "random_item_groups" not in master_payload
    master_choices = master_payload["skill_book_choices"]
    assert sum(c["weight"] for c in master_choices) == 400
    assert {c["item_key"] for c in master_choices} == ROUTINE_PURPLE_BOOKS | GUILD_BIS_PURPLE_BOOKS
    assert sum(c["weight"] for c in master_choices if c["item_key"] in ALL_BIS_PURPLE_BOOKS) == 100

    # 4. 4 本独占毕业书不进任何帮会箱、打工箱或月饼
    for box_key in (
        "guild_skill_book_box_green",
        "guild_skill_book_box_blue",
        "guild_skill_book_box_purple",
        "guild_skill_book_box_refined",
        "guild_skill_book_box_master",
        "work_chest_small",
        "work_chest_medium",
        "work_chest_large",
        "mid_autumn_mooncake",
    ):
        ep = items[box_key]["effect_payload"]
        pool_keys = (
            set(ep.get("skill_book_keys") or [])
            | {c["item_key"] for c in ep.get("skill_book_choices") or []}
            | {c["item_key"] for g in ep.get("random_item_groups") or [] for c in g.get("choices") or []}
        )
        assert EXCLUSIVE_BIS_PURPLE_BOOKS.isdisjoint(pool_keys), box_key

    # 5. 高级打工箱：去绿书、无毕业紫书，8 蓝 (96%) + 2 常规紫 (4%)
    large_ep = items["work_chest_large"]["effect_payload"]
    assert "skill_book_keys" not in large_ep
    large_choices = large_ep["skill_book_choices"]
    assert sum(c["weight"] for c in large_choices) == 100
    assert {c["item_key"] for c in large_choices} == ALL_BLUE_BOOKS | {
        "book_five_thunder_descent",
        "book_prison_break_blade",
    }
    assert sum(c["weight"] for c in large_choices if items[c["item_key"]]["rarity"] == "purple") == 4

    # 6. 全部 7 本绿书均有直接初级任务来源（0330 互换并上调：富贵山庄《寒冰咒》50%、瓦岗寨《静水筹谋》30%，其余保持 5%）
    direct_junior_books: dict[str, float] = {}
    for mission in missions.values():
        if (
            mission["difficulty"] != "junior"
            or mission["key"].startswith("guild_personal_")
            or mission["key"] == "xueye_hongpaoke"
        ):
            continue
        chest_ep = items["mission_chest_v3_" + mission["key"]]["effect_payload"]
        for group in chest_ep["random_item_groups"]:
            if len(group["choices"]) == 1:
                key = group["choices"][0]["item_key"]
                if key.startswith("book_"):
                    direct_junior_books[key] = group["chance"]
    assert set(direct_junior_books) == ALL_GREEN_BOOKS
    assert all(0 < chance <= 1 for chance in direct_junior_books.values())

    # 7. 低门槛高级关不掉梵天/嗜血，高难关承接
    zhuiji_ep = items["mission_chest_v3_zhuiji_manzu"]["effect_payload"]
    assert "book_brahma_true_fire" not in reward_item_keys(zhuiji_ep)
    assert_random_group_contract(zhuiji_ep, {"book_dragon_roar": 1}, quantity=1)
    assert_random_group_contract(zhuiji_ep, {"book_five_thunder_descent": 1}, quantity=1)

    simian_ep = items["mission_chest_v3_simian_chuge"]["effect_payload"]
    assert "book_bloodthirsty_fury" not in reward_item_keys(simian_ep)
    assert_random_group_contract(
        simian_ep,
        {"book_last_chance_revival": 1, "book_draw_enemy_blades": 1, "book_desperate_beast": 1},
        quantity=1,
    )

    assert_random_group_contract(
        items["mission_chest_v3_sishui_huaxiong_chengwei"]["effect_payload"], {"book_comrade_command": 1}, quantity=1
    )
    assert_random_group_contract(
        items["mission_chest_v3_guandu_zhizhan"]["effect_payload"], {"book_brahma_true_fire": 1}, quantity=1
    )
    fengbang_ep = items["mission_chest_v3_fengbang_tianmen"]["effect_payload"]
    assert "book_five_thunder_descent" not in reward_item_keys(fengbang_ep)
    assert_random_group_contract(fengbang_ep, {"book_brahma_true_fire": 1}, quantity=1)

    # 历史 v2 官渡宝箱已从 YAML 清理
    assert "mission_chest_guandu_zhizhan" not in items


@pytest.mark.django_db
def test_migration_0328_is_idempotent_reversible_and_opens_updated_boxes(django_user_model, monkeypatch):
    items = _load_yaml_by_key("item_templates.yaml", "items")
    schema = SimpleNamespace(connection=connection)

    target_keys = (
        tuple(migration_0328.BOOK_PRICE_UPDATES)
        + tuple(migration_0328.GUILD_BOX_UPDATES)
        + ("work_chest_large", "mid_autumn_mooncake")
        + migration_0328.MISSION_CHEST_KEYS
    )
    preserved_images: dict[str, str] = {}
    for key in target_keys:
        defaults = _build_item_defaults(items[key])
        img = f"items/preserved_0328_{key}.webp"
        preserved_images[key] = img
        defaults["image"] = img
        ItemTemplate.objects.update_or_create(key=key, defaults=defaults)

    dragon, _ = Skill.objects.update_or_create(key="dragon_roar", defaults={"name": "龙吟破阵", "rarity": "purple"})

    # 先回滚构造 0327 状态快照
    migration_0328.revert_skill_book_distribution(apps, schema)
    reverted_state = {
        key: (tpl.price, tpl.description, deepcopy(tpl.effect_payload))
        for key in target_keys
        for tpl in [ItemTemplate.objects.get(key=key)]
    }
    assert reverted_state["book_meteor_pierce_moon"][0] == 240000
    assert reverted_state["book_taiyi_wind"][0] == 200000
    assert "skill_book_keys" in reverted_state["work_chest_large"][2]
    assert "skill_book_choices" not in reverted_state["work_chest_large"][2]
    assert "book_brahma_true_fire" in reward_item_keys(reverted_state["mission_chest_v3_zhuiji_manzu"][2])
    assert "book_brahma_true_fire" not in reward_item_keys(reverted_state["mission_chest_v3_guandu_zhizhan"][2])

    # 连续正向执行两次，验证幂等且与当前 YAML 结构与池子契约一致
    migration_0328.apply_skill_book_distribution(apps, schema)
    first_applied_payloads = {key: deepcopy(ItemTemplate.objects.get(key=key).effect_payload) for key in target_keys}
    migration_0328.apply_skill_book_distribution(apps, schema)

    def _strip_group_chances(payload: dict) -> dict:
        copied = deepcopy(payload)
        for group in copied.get("random_item_groups") or []:
            if "chance" in group:
                assert 0 < float(group["chance"]) <= 1
                group["chance"] = None
        return copied

    polish_376 = import_module("gameplay.migrations.0376_polish_item_descriptions")
    rebalance_392 = import_module("gameplay.migrations.0392_rebalance_blue_skill_book_prices")
    superseded_by_0052 = {
        "guild_skill_book_box_blue",
        "guild_skill_book_box_refined",
        "guild_skill_book_box_master",
    }
    for key in target_keys:
        tpl = ItemTemplate.objects.get(key=key)
        assert tpl.effect_payload == first_applied_payloads[key], key
        assert str(tpl.image) == preserved_images[key]
        if key in rebalance_392.NEW_PRICES:
            # 历史迁移 0328 的两本蓝书定价已由 gameplay/0392 校准，这里核对 0328 自身快照与当前 YAML。
            assert tpl.price == rebalance_392.PREVIOUS_PRICES[key], key
            assert int(items[key].get("price") or 0) == rebalance_392.NEW_PRICES[key], key
        else:
            assert tpl.price == int(items[key].get("price") or 0), key
        if key in superseded_by_0052:
            # 历史迁移 0328 的三档帮会书箱已由 guilds/0052 演进至新 3 级体系，这里验证 0328 自身目标快照一致。
            expected_0328 = migration_0328.GUILD_BOX_UPDATES[key]
            assert tpl.description == expected_0328["description"], key
            assert tpl.effect_payload == expected_0328["effect_payload"], key
        else:
            if key in migration_0328.GUILD_BOX_UPDATES and key in polish_376.ITEM_DESCRIPTION_UPDATES:
                assert tpl.description == polish_376.ITEM_DESCRIPTION_UPDATES[key][0], key
                assert items[key]["description"] == polish_376.ITEM_DESCRIPTION_UPDATES[key][1], key
            else:
                assert tpl.description == items[key]["description"], key
            assert _strip_group_chances(tpl.effect_payload) == _strip_group_chances(items[key]["effect_payload"]), key

    dragon.refresh_from_db()
    assert dragon.kind == "active"

    # 真实开启高级打工宝箱与帮会中级蓝箱（全命中）
    for book_key in ALL_BLUE_BOOKS | ROUTINE_PURPLE_BOOKS | GUILD_BIS_PURPLE_BOOKS:
        ItemTemplate.objects.update_or_create(key=book_key, defaults=_build_item_defaults(items[book_key]))
    for extra_key in ("fangdajing", "shuiqumu", "tiemu", "gaolu", "chunqiu_coin", "equip_caomao"):
        if extra_key in items:
            ItemTemplate.objects.update_or_create(key=extra_key, defaults=_build_item_defaults(items[extra_key]))
    manor = ensure_manor(django_user_model.objects.create_user(username="mig_0328_open_tester"))
    large_inv = InventoryItem.objects.create(
        manor=manor, template=ItemTemplate.objects.get(key="work_chest_large"), quantity=1
    )
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: 0.0)
    monkeypatch.setattr(inventory_use.inventory_random, "randint", lambda a, b: a)
    monkeypatch.setattr(inventory_use.inventory_random, "choice", lambda seq: seq[0])
    monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])
    res = inventory_use.use_inventory_item(large_inv, manor)
    assert res["rewards"]
    assert InventoryItem.objects.get(manor=manor, template__key="book_flower_rain").quantity == 1

    # 再次回滚验证与第一次回滚快照完全一致
    migration_0328.revert_skill_book_distribution(apps, schema)
    for key in target_keys:
        tpl = ItemTemplate.objects.get(key=key)
        assert (tpl.price, tpl.description, tpl.effect_payload) == reverted_state[key], key
        assert str(tpl.image) == preserved_images[key]
