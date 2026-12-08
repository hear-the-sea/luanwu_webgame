"""九九重阳斗瘟神任务、重阳除瘟宝箱、恒景召唤卷轴与茱萸叶掉落归位回归测试。"""

from __future__ import annotations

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

from battle.combatants_pkg import (
    assign_agility_based_priorities,
    build_guest_combatants,
    build_named_ai_guests,
    build_troop_combatants,
    clear_guest_template_cache,
)
from battle.simulation.battle_flow import simulate_battle
from core.exceptions import GuestAlreadyOwnedError, GuestCapacityFullError, InsufficientStockError
from core.game_data.item_catalog import load_item_templates_payload
from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels
from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey
from gameplay.models import InventoryItem, ItemTemplate, Manor, MissionTemplate
from gameplay.services.inventory.random_source import inventory_random
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestTemplate, Skill
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0301 = import_module("gameplay.migrations.0301_chongyang_plague_mission")


def _yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_chongyang_mission_and_drop_migration_yaml_contract():
    missions = {row["key"]: row for row in _yaml("mission_templates.yaml")["missions"]}
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    guests = _yaml("guests/chongyang.yaml")["heroes"]

    mission = missions["chongyang_plague_god"]
    assert mission["name"] == "九九重阳斗瘟神"
    assert mission["difficulty"] == "advanced"
    assert mission["display_order"] == 1000
    assert mission["available_weekdays"] == [2, 4, 6, 7]
    assert mission["daily_limit"] == 3
    assert mission["mission_card_daily_limit"] == 3
    assert mission["base_travel_time"] == 1200
    assert mission["battle_type"] == "task1"
    assert mission["enemy_guests"] == [{"key": "task_chongyang_plague_god", "label": "汝河瘟神"}]
    assert mission["drop_table"] == {
        "silver": 55000,
        "mission_chest_v3_chongyang_plague_god": 1,
    }

    payload = mission_reward_payload(mission, items)
    assert_fixed_reward(payload, "haorenka", 1)
    assert_fixed_reward(payload, "buxuedan", 4)
    for quantity in (1, 2, 4, 10):
        assert_random_group_contract(payload, {"haorenka": 1}, quantity=quantity)
    assert_random_group_contract(payload, {"equip_zhuyuye": 1}, quantity=1)
    assert_random_group_contract(payload, {"hengjing_guest_scroll": 1}, quantity=1)

    # 茱萸叶仅由九九重阳斗瘟神产出，不再出现在洞天福地或其他活跃 v3 任务宝箱中
    v3_zhuyuye_sources = [
        m_key
        for m_key in missions
        if f"mission_chest_v3_{m_key}" in items
        and "equip_zhuyuye" in reward_item_keys(mission_reward_payload(missions[m_key], items))
    ]
    assert v3_zhuyuye_sources == ["chongyang_plague_god"]

    # 洞天福地原茱萸叶空位替换为紫金葫芦，碧游残灯移出冗余紫金葫芦精简为 5 件
    dongtian_payload = mission_reward_payload(missions["dongtian_fudi"], items)
    assert "equip_zhuyuye" not in reward_item_keys(dongtian_payload)
    assert "equip_zijinhulu" in reward_item_keys(dongtian_payload)
    biyou_payload = mission_reward_payload(missions["biyou_candeng"], items)
    assert "equip_zijinhulu" not in reward_item_keys(biyou_payload)

    # 恒景召唤卷轴配置
    scroll = items["hengjing_guest_scroll"]
    assert scroll["name"] == "恒景召唤卷轴"
    assert scroll["effect_type"] == "tool"
    assert (scroll["category"], scroll["subcategory"]) == ("guest_growth", "guest_summon")
    assert scroll["rarity"] == "purple"
    assert scroll["tradeable"] is True
    assert scroll["storage_space"] == 150
    assert scroll["is_usable"] is True
    assert scroll["image"] == "zhuyingtai_guest_scroll.png"
    assert scroll["effect_payload"]["action"] == "summon_guest"
    assert scroll["effect_payload"]["required_items"] == {"haorenka": 360}
    assert scroll["effect_payload"]["exclusive_template_keys"] == ["hero_heng_jing"]
    assert scroll["effect_payload"]["choices"] == [{"template_key": "hero_heng_jing", "weight": 100}]
    assert "360" in scroll["effect_payload"]["confirm_text"]

    # 门客模板配置
    heng_jing = next(row for row in guests["purple"] if row["key"] == "hero_heng_jing")
    assert heng_jing["name"] == "恒景"
    assert heng_jing["archetype"] == "military"
    assert heng_jing["recruitable"] is False
    assert heng_jing["avatar"] == "monkey_wu_male6.png"
    assert heng_jing["growth_range"] == [7, 12]
    assert not heng_jing.get("skills")
    assert len(heng_jing["flavor"]) >= 100

    plague_god = next(row for row in guests["orange"] if row["key"] == "task_chongyang_plague_god")
    assert plague_god["name"] == "汝河瘟神"
    assert plague_god["recruitable"] is False
    assert plague_god["avatar"] == "monkey/任务/阴九幽.png"
    assert plague_god["skills"] == ["chongyang_plague_miasma", "chongyang_plague_aura"]
    assert len(plague_god["flavor"]) >= 100


@pytest.fixture
def chongyang_content(db, tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0301, "default_storage", storage)
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    # 预先写入依赖道具（好人卡、茱萸叶、基础补给、待更新的洞天/碧游旧宝箱）
    for key in ("haorenka", "equip_zhuyuye", "buxuedan", "tong", "xi", "tie"):
        entry = items[key]
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": entry["name"],
                "description": entry.get("description", ""),
                "effect_type": entry["effect_type"],
                "rarity": entry.get("rarity", "gray"),
                "tradeable": bool(entry.get("tradeable", False)),
                "price": int(entry.get("price") or 0),
                "storage_space": int(entry.get("storage_space") or 1),
                "is_usable": bool(entry.get("is_usable", False)),
                "effect_payload": entry.get("effect_payload") or {},
            },
        )
    ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_dongtian_fudi",
        defaults={
            "name": "洞天福地宝箱",
            "effect_type": "loot_box",
            "rarity": "purple",
            "storage_space": 5,
            "is_usable": True,
            "image": "items/preserved_dongtian.webp",
            "effect_payload": {
                "mission_key": "dongtian_fudi",
                "random_item_groups": [
                    {"label": "破军紫备", "chance": 0.25, "choices": [{"item_key": "equip_zhuyuye", "weight": 1}]}
                ],
            },
        },
    )
    ItemTemplate.objects.update_or_create(
        key="mission_chest_v3_biyou_candeng",
        defaults={
            "name": "碧游残灯宝箱",
            "effect_type": "loot_box",
            "rarity": "purple",
            "storage_space": 5,
            "is_usable": True,
            "image": "items/preserved_biyou.webp",
            "effect_payload": {
                "mission_key": "biyou_candeng",
                "random_item_groups": [
                    {"label": "道门紫宝", "chance": 0.26, "choices": [{"item_key": "equip_zijinhulu", "weight": 1}]}
                ],
            },
        },
    )
    migration_0301.sync_chongyang_plague_mission(apps, SimpleNamespace(connection=connection))
    return storage


@pytest.mark.django_db
def test_0301_migration_is_idempotent_stores_webp_and_preserves_unrelated(chongyang_content):
    unrelated = MissionTemplate.objects.create(key="chongyang_unrelated", name="保留任务", daily_limit=9)
    counts = (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    for _ in range(2):
        migration_0301.sync_chongyang_plague_mission(apps, SimpleNamespace(connection=connection))

    assert counts == (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    unrelated.refresh_from_db()
    assert (unrelated.name, unrelated.daily_limit) == ("保留任务", 9)

    heng_jing = GuestTemplate.objects.get(key="hero_heng_jing")
    plague_god = GuestTemplate.objects.get(key="task_chongyang_plague_god")
    scroll = ItemTemplate.objects.get(key="hengjing_guest_scroll")
    chest = ItemTemplate.objects.get(key="mission_chest_v3_chongyang_plague_god")
    assert list(heng_jing.initial_skills.values_list("key", flat=True)) == []
    assert set(plague_god.initial_skills.values_list("key", flat=True)) == {
        "chongyang_plague_miasma",
        "chongyang_plague_aura",
    }
    assert (scroll.category, scroll.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    assert (chest.category, chest.subcategory) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )

    for stored_path in (str(heng_jing.avatar), str(plague_god.avatar), str(scroll.image), str(chest.image)):
        assert stored_path.endswith(".webp")
        with chongyang_content.open(stored_path, "rb") as stream, Image.open(stream) as image:
            assert image.format == "WEBP"
            image.verify()

    dongtian = ItemTemplate.objects.get(key="mission_chest_v3_dongtian_fudi")
    biyou = ItemTemplate.objects.get(key="mission_chest_v3_biyou_candeng")
    assert str(dongtian.image) == "items/preserved_dongtian.webp"
    assert str(biyou.image) == "items/preserved_biyou.webp"
    assert "equip_zhuyuye" not in reward_item_keys(dongtian.effect_payload)
    assert "equip_zijinhulu" in reward_item_keys(dongtian.effect_payload)
    assert "equip_zijinhulu" not in reward_item_keys(biyou.effect_payload)


@pytest.mark.django_db
def test_chongyang_chest_real_use_grants_random_haorenka_zhuyuye_and_scroll(
    chongyang_content, manor_with_user, monkeypatch
):
    manor, _ = manor_with_user
    box = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_chongyang_plague_god"),
        quantity=1,
    )
    # 命中 +1、+2、不中 +4、命中 +10、命中茱萸叶、命中恒景召唤卷轴
    rolls = iter([0.1, 0.2, 0.5, 0.01, 0.05, 0.02])
    monkeypatch.setattr(inventory_random, "random", lambda: next(rolls))
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)

    use_inventory_item(box, manor)
    assert not InventoryItem.objects.filter(pk=box.pk).exists()
    assert InventoryItem.objects.get(manor=manor, template__key="haorenka").quantity == 1 + 1 + 2 + 10
    assert InventoryItem.objects.get(manor=manor, template__key="buxuedan").quantity == 4
    assert InventoryItem.objects.get(manor=manor, template__key="hengjing_guest_scroll").quantity == 1
    zhuyuye_rows = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.key == "equip_zhuyuye"
        or row.template.effect_payload.get("equipment_base_key") == "equip_zhuyuye"
    ]
    assert sum(row.quantity for row in zhuyuye_rows) == 1
    assert next(rolls, None) is None


@pytest.mark.django_db
def test_hengjing_scroll_summon_flow_and_guards(chongyang_content, django_user_model, monkeypatch):
    scroll_tpl = ItemTemplate.objects.get(key="hengjing_guest_scroll")
    haorenka_tpl = ItemTemplate.objects.get(key="haorenka")

    # 1. 缺一张好人卡时拦截且不消耗任何物品
    manor = ensure_manor(django_user_model.objects.create_user(username="hengjing_short"))
    scroll = InventoryItem.objects.create(manor=manor, template=scroll_tpl, quantity=1)
    cards = InventoryItem.objects.create(manor=manor, template=haorenka_tpl, quantity=359)
    with pytest.raises(InsufficientStockError):
        use_inventory_item(scroll, manor)
    scroll.refresh_from_db()
    cards.refresh_from_db()
    assert (scroll.quantity, cards.quantity) == (1, 359)
    assert not Guest.objects.filter(manor=manor, template__key="hero_heng_jing").exists()

    # 2. 满员时拦截且不消耗任何物品
    cards.quantity = 360
    cards.save(update_fields=["quantity"])
    monkeypatch.setattr(Manor, "guest_capacity", property(lambda _manor: 0))
    with pytest.raises(GuestCapacityFullError):
        use_inventory_item(scroll, manor)
    scroll.refresh_from_db()
    cards.refresh_from_db()
    assert (scroll.quantity, cards.quantity) == (1, 360)
    monkeypatch.undo()

    # 3. 满足 360 张好人卡与 1 张卷轴时成功召唤紫色门客恒景（无自带技能）
    payload = use_inventory_item(scroll, manor)
    assert payload["获得门客"] == "恒景"
    assert not InventoryItem.objects.filter(pk=scroll.pk).exists()
    assert not InventoryItem.objects.filter(pk=cards.pk).exists()
    guest = Guest.objects.get(manor=manor, template__key="hero_heng_jing")
    assert guest.template.rarity == "purple"
    assert guest.template.archetype == "military"
    assert guest.skills.count() == 0

    # 4. 已拥有恒景时再次使用卷轴拦截且不消耗卷轴与好人卡
    scroll_again = InventoryItem.objects.create(manor=manor, template=scroll_tpl, quantity=1)
    cards_again = InventoryItem.objects.create(manor=manor, template=haorenka_tpl, quantity=360)
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(scroll_again, manor)
    scroll_again.refresh_from_db()
    cards_again.refresh_from_db()
    assert (scroll_again.quantity, cards_again.quantity) == (1, 360)
    assert Guest.objects.filter(manor=manor, template__key="hero_heng_jing").count() == 1


@pytest.mark.django_db
def test_chongyang_plague_god_skills_enrage_and_weaken_in_real_battle(chongyang_content):
    clear_guest_template_cache()
    mission = MissionTemplate.objects.get(key="chongyang_plague_god")
    tech = mission.enemy_technology
    enemies = build_named_ai_guests(mission.enemy_guests, level=tech["guest_level"], rng=Random(13))
    boss_units = build_guest_combatants(enemies, "defender", stat_bonuses=get_guest_stat_bonuses(tech))
    assert len(boss_units) == 1
    boss = boss_units[0]
    assert boss.template_key == "task_chongyang_plague_god"
    assert {skill["key"] for skill in boss.skills} == {"chongyang_plague_miasma", "chongyang_plague_aura"}

    troop_defenders = build_troop_combatants(
        mission.enemy_troops, "defender", tech_levels=resolve_enemy_tech_levels(tech)
    )
    assert sum(unit.initial_troop_strength for unit in troop_defenders) == 2160

    # 验证恒景与汝河瘟神能在正式引擎中完整交战，并触发疫气弥漫（35%血线转为3目标）与瘟瘴侵蚀
    boss.hp = int(boss.max_hp * 0.40)
    players = build_named_ai_guests([{"key": "hero_heng_jing"}] * 5, level=100, rng=Random(23))
    attackers = build_guest_combatants(players, "attacker")
    for idx, attacker in enumerate(attackers):
        attacker.name = f"恒景{idx}"
        attacker.hp = 120000
        attacker.max_hp = 120000
    assign_agility_based_priorities(attackers, [boss])
    result = simulate_battle(attackers, [boss], Random(7), seed=7, travel_seconds=0, config={}, max_rounds=15)
    assert result.rounds
    all_events = [event for round_row in result.rounds for event in round_row.get("events", [])]
    passive_effects = [event.get("effect") for event in all_events if event.get("type") == "passive"]
    assert "疫气弥漫" in passive_effects
    miasma_skill = next(s for s in boss.skills if s["key"] == "chongyang_plague_miasma")
    assert miasma_skill["targets"] == 3
    miasma_hits = [
        event for event in all_events if event.get("actor") == boss.name and "瘟瘴侵蚀" in (event.get("skills") or [])
    ]
    assert miasma_hits
    assert any(1 + len(event.get("additional_targets") or []) == 3 for event in miasma_hits)
    inflicted_statuses = [
        status
        for event in miasma_hits
        for hit in (event, *(event.get("additional_targets") or []))
        for status in (hit.get("status_inflicted") or [])
    ]
    assert "士气低落" in inflicted_statuses
