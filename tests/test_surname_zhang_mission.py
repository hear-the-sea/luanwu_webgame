"""姓氏传说之“张”任务、凿齿专属技能、张氏宝箱与张挥集卡兑换回归测试。"""

from __future__ import annotations

import json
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
from battle.combatants_pkg.guest_builder import _serialize_skill
from battle.simulation.battle_flow import simulate_battle
from battle.simulation.target_selection import select_attack_targets
from battle.skills import apply_skill_statuses, trigger_skills
from battle.utils.status_effects import capture_active_status_effects, consume_active_status_effects, get_damage_penalty
from core.exceptions import GuestAlreadyOwnedError, GuestCapacityFullError, InsufficientStockError
from core.game_data.item_catalog import load_item_templates_payload
from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels
from core.utils.yaml_validators import validate_guest_skills
from gameplay.item_categories import ItemCategoryKey, ItemSubcategoryKey
from gameplay.models import InventoryItem, ItemTemplate, Manor, MissionTemplate
from gameplay.services.inventory.random_source import inventory_random
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from guests.models import GearTemplate, Guest, GuestTemplate, Skill
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_guaranteed_reward,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)
from tests.test_zhanlong_boss_skills import CATALOG, FixedRng, passives, unit

DATA = Path(__file__).resolve().parents[1] / "data"
migration_0304 = import_module("gameplay.migrations.0304_surname_zhang_mission")
migration_0305 = import_module("gameplay.migrations.0305_rebalance_surname_mission_drops")
migration_0307 = import_module("gameplay.migrations.0307_surname_zhang_huihugong")


def _yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def _zaochi_skill(suffix: str) -> dict:
    payload = next(entry for entry in CATALOG["skills"] if entry["key"] == "surname_zhang_zaochi_" + suffix)
    payload = json.loads(json.dumps(payload))
    fields = {field.name for field in Skill._meta.fields}
    return _serialize_skill(Skill(**{key: value for key, value in payload.items() if key in fields}))


def _zaochi_boss(**overrides):
    return unit(
        skills=[_zaochi_skill("chisel_cleave"), _zaochi_skill("fierce_tide")],
        **overrides,
    )


def test_surname_zhang_yaml_and_difficulty_contract():
    result = validate_guest_skills(CATALOG)
    assert result.is_valid, result

    missions = {row["key"]: row for row in _yaml("mission_templates.yaml")["missions"]}
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    guests = _yaml("guests/surname_zhang.yaml")["heroes"]
    ratings = json.loads((DATA / "mission_difficulty_ratings.json").read_text(encoding="utf-8"))["ratings"]

    mission = missions["surname_legend_zhang"]
    assert mission["name"] == "姓氏传说之“张”"
    assert mission["difficulty"] == "advanced"
    assert mission["display_order"] == 1000
    assert mission["available_weekdays"] == []
    assert mission["daily_limit"] == 3
    assert mission["mission_card_daily_limit"] == 5
    assert mission["base_travel_time"] == 1200
    assert mission["battle_type"] == "task1"
    assert mission["enemy_guests"] == [{"key": "task_surname_zhang_zaochi", "label": "凿齿"}]
    assert mission["drop_table"] == {
        "silver": 40000,
        "mission_chest_v3_surname_legend_zhang": 1,
    }
    assert missions["surname_legend_li"]["drop_table"] == {
        "silver": 40000,
        "mission_chest_v3_surname_legend_li": 1,
    }

    # 难度与“李”接近且略高于“李”（新版真实玩家梯度下 19 -> 26）
    assert ratings["surname_legend_li"]["value"] == 19
    assert ratings["surname_legend_zhang"]["value"] == 26
    assert ratings["surname_legend_zhang"]["label"] == "1个太阳＋2个月亮＋2颗星"
    assert ratings["surname_legend_zhang"]["value"] > ratings["surname_legend_li"]["value"]

    payload = mission_reward_payload(mission, items)
    assert_guaranteed_reward(payload, "experience_pineapple", min_quantity=1)
    assert_fixed_reward(payload, "villain_card", 1)
    assert_random_group_contract(payload, {"zhang_clan_card": 1}, quantity=1)
    assert_random_group_contract(payload, {"book_comrade_command": 1}, quantity=1)
    assert_random_group_contract(payload, {"equip_shuanghuagong": 1, "equip_liekongxue": 1}, quantity=1)
    assert_random_group_contract(payload, {"equip_huihugong": 1}, quantity=1)

    huihugong = items["equip_huihugong"]
    assert huihugong["name"] == "挥弧弓"
    assert huihugong["effect_type"] == "equip_weapon"
    assert (huihugong["category"], huihugong["subcategory"]) == ("equipment", "equip_weapon")
    assert huihugong["rarity"] == "orange"
    assert huihugong["tradeable"] is True
    assert huihugong["price"] == 48000
    assert huihugong["storage_space"] == 200
    assert huihugong["image"] == "surname_zhang/equip_huihugong.webp"
    assert (DATA / "images" / "items" / huihugong["image"]).is_file()
    assert huihugong["effect_payload"] == {
        "required_level": 65,
        "hp": 120,
        "defense": 5,
        "force": 35,
        "agility": 20,
        "troop_capacity": 30,
    }

    li_payload = mission_reward_payload(missions["surname_legend_li"], items)
    assert_guaranteed_reward(li_payload, "li_plum", min_quantity=2)
    assert_fixed_reward(li_payload, "villain_card", 1)
    assert_random_group_contract(li_payload, {"li_clan_card": 1}, quantity=1)
    assert_random_group_contract(li_payload, {"equip_qingshuanglu": 1, "equip_longjingzhu": 1}, quantity=1)

    # 原副本对应紫装与《同袍号令》已移出瘦身
    dongtian_keys = reward_item_keys(mission_reward_payload(missions["dongtian_fudi"], items))
    assert "equip_qingshuanglu" not in dongtian_keys
    assert "equip_longjingzhu" not in dongtian_keys
    simian_keys = reward_item_keys(mission_reward_payload(missions["simian_chuge"], items))
    assert "book_comrade_command" not in simian_keys
    assert "equip_liekongxue" not in simian_keys
    sishui_keys = reward_item_keys(mission_reward_payload(missions["sishui_huaxiong_chengwei"], items))
    assert "equip_shuanghuagong" not in sishui_keys
    yanshan_keys = reward_item_keys(mission_reward_payload(missions["zhanlong_yanshan_shizi"], items))
    assert "equip_shuanghuagong" in yanshan_keys

    assert "zhang_hushi_token" not in items

    card = items["zhang_clan_card"]
    assert card["name"] == "张氏卡"
    assert card["effect_type"] == "tool"
    assert (card["category"], card["subcategory"]) == ("guest_growth", "guest_summon")
    assert card["rarity"] == "purple"
    assert card["tradeable"] is False
    assert card["effect_payload"] == {
        "action": "summon_guest",
        "required_items": {"zhang_clan_card": 49},
        "exclusive_template_keys": ["hero_zhang_hui"],
        "choices": [{"template_key": "hero_zhang_hui", "weight": 1}],
    }

    zhang_hui = next(row for row in guests["purple"] if row["key"] == "hero_zhang_hui")
    assert zhang_hui["name"] == "张挥"
    assert zhang_hui["archetype"] == "military"
    assert zhang_hui["recruitable"] is False
    assert not zhang_hui.get("skills")
    assert zhang_hui["growth_range"] == [6, 12]
    assert len(zhang_hui["flavor"]) >= 120

    zaochi = next(row for row in guests["orange"] if row["key"] == "task_surname_zhang_zaochi")
    assert zaochi["name"] == "凿齿"
    assert zaochi["recruitable"] is False
    assert zaochi["skills"] == [
        "surname_zhang_zaochi_chisel_cleave",
        "surname_zhang_zaochi_fierce_tide",
    ]
    assert len(zaochi["flavor"]) >= 100


@pytest.mark.parametrize("luck", [1, 100, 300, 999])
def test_chisel_cleave_has_fixed_probability_after_serialization(luck):
    actor = _zaochi_boss(luck=luck)
    assert actor.skills[0]["trigger_chance"] == 0.35
    assert any(s["kind"] == "active" for s in trigger_skills(actor, FixedRng(0.349)))
    assert not any(s["kind"] == "active" for s in trigger_skills(actor, FixedRng(0.351)))


def test_chisel_cleave_weakens_target_for_one_action():
    target = unit(side="defender")
    assert apply_skill_statuses([_zaochi_skill("chisel_cleave")], target, FixedRng(0.74)) == ["士气低落"]
    assert get_damage_penalty(target) == pytest.approx(0.3)
    consume_active_status_effects(target, capture_active_status_effects(target))
    assert get_damage_penalty(target) == 0.0
    assert apply_skill_statuses([_zaochi_skill("chisel_cleave")], target, FixedRng(0.76)) == []


@pytest.mark.parametrize("hp,enraged", [(35001, False), (35000, False), (34999, True), (1, True), (0, False)])
@pytest.mark.parametrize("timing", ["hit_taken", "action_before"])
def test_fierce_tide_only_triggers_alive_and_strictly_below_35_percent(hp, enraged, timing):
    actor = _zaochi_boss(hp=hp)
    events = passives(timing, actor, [actor], [])
    assert actor.skills[0]["targets"] == (3 if enraged else 2)
    assert actor.luck == 60
    assert len(events) == int(enraged)


def test_fierce_tide_persists_once_without_mutating_other_units():
    actor, other = _zaochi_boss(hp=34999), _zaochi_boss()
    other.skills = actor.skills
    events = []
    for hp in [34999, 90000, 1]:
        actor.hp = hp
        for timing in ["hit_taken", "action_before"]:
            passives(timing, actor, [actor], [], events)
    assert len(events) == 1
    assert actor.skills[0]["targets"] == 3
    assert other.skills[0]["targets"] == 2


@pytest.mark.parametrize(
    "enraged,remaining,expected",
    [(False, 4, 2), (True, 4, 3), (True, 2, 2), (True, 1, 1)],
)
def test_chisel_cleave_selects_distinct_living_targets(enraged, remaining, expected):
    actor = _zaochi_boss(hp=1 if enraged else 100000)
    passives("action_before", actor, [actor], [])
    enemies = [unit(side="defender", name=f"敌人{i}") for i in range(remaining)]
    enemies.append(unit(side="defender", hp=0))
    selection = select_attack_targets(actor, [actor], enemies, FixedRng(0.1), trigger_skills)
    assert len(selection.engaged_targets) == expected
    assert len({id(target) for target in selection.engaged_targets}) == expected
    assert all(target.hp > 0 for target in selection.engaged_targets)


@pytest.fixture
def surname_zhang_content(db, tmp_path, monkeypatch):
    storage = FileSystemStorage(location=tmp_path / "media")
    monkeypatch.setattr(migration_0304, "default_storage", storage)
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    for key in (
        "experience_pineapple",
        "villain_card",
        "book_comrade_command",
        "equip_shuanghuagong",
        "equip_liekongxue",
    ):
        entry = items[key]
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": entry["name"],
                "description": entry.get("description", ""),
                "effect_type": entry["effect_type"],
                "rarity": entry.get("rarity", "purple"),
                "tradeable": bool(entry.get("tradeable", False)),
                "price": int(entry.get("price") or 0),
                "storage_space": int(entry.get("storage_space") or 1),
                "is_usable": bool(entry.get("is_usable", False)),
                "effect_payload": entry.get("effect_payload") or {},
            },
        )
    migration_0304.sync_surname_zhang_mission(apps, SimpleNamespace(connection=connection))
    return storage


@pytest.mark.django_db
def test_0304_migration_is_idempotent_stores_webp_and_preserves_unrelated(
    surname_zhang_content,
):
    unrelated = MissionTemplate.objects.create(key="surname_zhang_unrelated", name="保留任务", daily_limit=11)
    custom_skill, _ = Skill.objects.update_or_create(
        key="meteor_pierce_moon", defaults={"name": "已定制流星贯月", "base_power": 987}
    )
    counts = (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    for _ in range(2):
        migration_0304.sync_surname_zhang_mission(apps, SimpleNamespace(connection=connection))

    assert counts == (
        MissionTemplate.objects.count(),
        ItemTemplate.objects.count(),
        GuestTemplate.objects.count(),
        Skill.objects.count(),
    )
    unrelated.refresh_from_db()
    custom_skill.refresh_from_db()
    assert (unrelated.name, unrelated.daily_limit) == ("保留任务", 11)
    assert (custom_skill.name, custom_skill.base_power) == ("已定制流星贯月", 987)

    zhang_hui = GuestTemplate.objects.get(key="hero_zhang_hui")
    zaochi = GuestTemplate.objects.get(key="task_surname_zhang_zaochi")
    card = ItemTemplate.objects.get(key="zhang_clan_card")
    chest = ItemTemplate.objects.get(key="mission_chest_v3_surname_legend_zhang")
    assert not ItemTemplate.objects.filter(key="zhang_hushi_token").exists()

    assert list(zhang_hui.initial_skills.values_list("key", flat=True)) == []
    assert set(zaochi.initial_skills.values_list("key", flat=True)) == {
        "surname_zhang_zaochi_chisel_cleave",
        "surname_zhang_zaochi_fierce_tide",
    }
    assert (card.category, card.subcategory) == (
        ItemCategoryKey.GUEST_GROWTH,
        ItemSubcategoryKey.GUEST_SUMMON,
    )
    assert (chest.category, chest.subcategory) == (
        ItemCategoryKey.CHEST_SUPPLY,
        ItemSubcategoryKey.MISSION_CHEST,
    )

    for stored_path in (
        str(zhang_hui.avatar),
        str(zaochi.avatar),
        str(card.image),
        str(chest.image),
    ):
        assert stored_path.endswith(".webp")
        with (
            surname_zhang_content.open(stored_path, "rb") as stream,
            Image.open(stream) as image,
        ):
            assert image.format == "WEBP"
            image.verify()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hit_card,expected_zhang",
    [(True, 1), (False, 0)],
)
def test_zhang_chest_real_use_has_fixed_pineapple_and_independent_card_boundaries(
    surname_zhang_content,
    manor_with_user,
    monkeypatch,
    hit_card,
    expected_zhang,
):
    manor, _ = manor_with_user
    chest_tpl = ItemTemplate.objects.get(key="mission_chest_v3_surname_legend_zhang")
    card_chance = next(
        group["chance"]
        for group in chest_tpl.effect_payload["random_item_groups"]
        if any(choice["item_key"] == "zhang_clan_card" for choice in group["choices"])
    )
    pineapple_cfg = next(
        row for row in chest_tpl.effect_payload["item_rewards"] if row["item_key"] == "experience_pineapple"
    )
    zhang_roll = max(0.0, card_chance - 0.001) if hit_card else card_chance
    box = InventoryItem.objects.create(
        manor=manor,
        template=chest_tpl,
        quantity=1,
        bound_quantity=1,
    )
    rolls = iter([zhang_roll, 0.99, 0.99, 0.99])
    monkeypatch.setattr(inventory_random, "random", lambda: next(rolls))
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)

    use_inventory_item(box, manor)
    assert not InventoryItem.objects.filter(pk=box.pk).exists()
    pineapple_stock = InventoryItem.objects.filter(manor=manor, template__key="experience_pineapple").first()
    assert pineapple_stock is not None
    assert pineapple_cfg["min_quantity"] <= pineapple_stock.quantity <= pineapple_cfg["max_quantity"]
    assert pineapple_stock.bound_quantity == pineapple_stock.quantity
    for key, expected in [
        ("villain_card", 1),
        ("zhang_clan_card", expected_zhang),
        ("book_comrade_command", 0),
        ("equip_huihugong", 0),
    ]:
        stock = InventoryItem.objects.filter(manor=manor, template__key=key).first()
        assert (stock.quantity if stock else 0) == expected
        assert (stock.bound_quantity if stock else 0) == expected
    assert next(rolls, None) is None


@pytest.mark.django_db
def test_zhang_chest_real_use_grants_comrade_command_and_bow_purple_gear(
    surname_zhang_content, manor_with_user, monkeypatch
):
    manor, _ = manor_with_user
    box = InventoryItem.objects.create(
        manor=manor,
        template=ItemTemplate.objects.get(key="mission_chest_v3_surname_legend_zhang"),
        quantity=1,
        bound_quantity=1,
    )
    rolls = iter([0.99, 0.024, 0.14, 0.99])
    monkeypatch.setattr(inventory_random, "random", lambda: next(rolls, 0.9))
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)

    use_inventory_item(box, manor)
    assert next(rolls, None) is None
    assert not InventoryItem.objects.filter(pk=box.pk).exists()
    book_stock = InventoryItem.objects.get(manor=manor, template__key="book_comrade_command")
    assert (book_stock.quantity, book_stock.bound_quantity) == (1, 1)
    gear_rows = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.key in {"equip_shuanghuagong", "equip_liekongxue"}
        or row.template.effect_payload.get("equipment_base_key") in {"equip_shuanghuagong", "equip_liekongxue"}
    ]
    assert sum(row.quantity for row in gear_rows) == 1
    assert sum(row.bound_quantity for row in gear_rows) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("bow_roll,expected_count", [(0.019, 1), (0.02, 0)])
def test_0307_migration_syncs_huihugong_gear_template_webp_and_chest_drop(
    surname_zhang_content, manor_with_user, monkeypatch, bow_roll, expected_count
):
    manor, _ = manor_with_user
    monkeypatch.setattr(migration_0307, "default_storage", surname_zhang_content)

    # 预置旧版张氏宝箱（尚未包含挥弧弓，并带既有图标路径）及无关道具
    chest = ItemTemplate.objects.get(key="mission_chest_v3_surname_legend_zhang")
    preserved_chest_image = "items/preserved_zhang_chest.webp"
    old_payload = dict(chest.effect_payload)
    old_payload["random_item_groups"] = [
        group for group in old_payload.get("random_item_groups", []) if group.get("label") != "弓正橙弓"
    ]
    chest.image = preserved_chest_image
    chest.effect_payload = old_payload
    chest.save(update_fields=["image", "effect_payload"])
    unrelated = ItemTemplate.objects.create(
        key="surname_0307_unrelated",
        name="保留道具",
        effect_payload={"keep": 1},
    )

    for _ in range(2):
        migration_0307.sync_surname_zhang_huihugong(apps, SimpleNamespace(connection=connection))

    chest.refresh_from_db()
    unrelated.refresh_from_db()
    assert str(chest.image) == preserved_chest_image
    assert "equip_huihugong" in reward_item_keys(chest.effect_payload)
    assert "挥弧弓" in chest.description
    assert unrelated.effect_payload == {"keep": 1}

    weapon = ItemTemplate.objects.get(key="equip_huihugong")
    gear = GearTemplate.objects.get(key="equip_huihugong")
    assert weapon.name == "挥弧弓"
    assert weapon.rarity == "orange"
    assert weapon.price == 48000
    assert weapon.storage_space == 200
    assert (weapon.category, weapon.subcategory) == (
        ItemCategoryKey.EQUIPMENT,
        ItemSubcategoryKey.EQUIP_WEAPON,
    )
    assert (gear.slot, gear.rarity, gear.required_level) == ("weapon", "orange", 65)
    assert gear.extra_stats == {
        "hp": 120,
        "defense": 5,
        "force": 35,
        "agility": 20,
        "troop_capacity": 30,
    }
    assert str(weapon.image).endswith(".webp")
    with (
        surname_zhang_content.open(str(weapon.image), "rb") as stream,
        Image.open(stream) as image,
    ):
        assert image.format == "WEBP"
        assert max(image.size) <= 200
        image.verify()

    # 真实开启张氏宝箱验证挥弧弓当前配置的独立掉落边界与绑定继承
    bow_chance = next(
        group["chance"]
        for group in chest.effect_payload["random_item_groups"]
        if any(choice["item_key"] == "equip_huihugong" for choice in group["choices"])
    )
    effective_bow_roll = max(0.0, bow_chance - 0.001) if expected_count else bow_chance
    box = InventoryItem.objects.create(manor=manor, template=chest, quantity=1, bound_quantity=1)
    rolls = iter([0.99, 0.99, 0.99, effective_bow_roll])
    monkeypatch.setattr(inventory_random, "random", lambda: next(rolls, 0.9))
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)

    use_inventory_item(box, manor)
    assert next(rolls, None) is None
    assert not InventoryItem.objects.filter(pk=box.pk).exists()
    bow_rows = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.key == "equip_huihugong"
        or row.template.effect_payload.get("equipment_base_key") == "equip_huihugong"
    ]
    assert sum(row.quantity for row in bow_rows) == expected_count
    assert sum(row.bound_quantity for row in bow_rows) == expected_count


@pytest.mark.django_db
def test_zhang_clan_card_exchange_flow_and_guards(surname_zhang_content, django_user_model, monkeypatch):
    card_tpl = ItemTemplate.objects.get(key="zhang_clan_card")

    # 1. 缺一张张氏卡时拦截且不消耗
    manor = ensure_manor(django_user_model.objects.create_user(username="zhang_exchange_guard"))
    short_cards = InventoryItem.objects.create(manor=manor, template=card_tpl, quantity=49, bound_quantity=49)
    with pytest.raises(InsufficientStockError):
        use_inventory_item(short_cards, manor)
    short_cards.refresh_from_db()
    assert (short_cards.quantity, short_cards.bound_quantity) == (49, 49)
    assert not Guest.objects.filter(manor=manor, template__key="hero_zhang_hui").exists()

    # 2. 满员时拦截且不消耗
    short_cards.quantity = 50
    short_cards.bound_quantity = 50
    short_cards.save(update_fields=["quantity", "bound_quantity"])
    monkeypatch.setattr(Manor, "guest_capacity", property(lambda _manor: 0))
    with pytest.raises(GuestCapacityFullError):
        use_inventory_item(short_cards, manor)
    short_cards.refresh_from_db()
    assert (short_cards.quantity, short_cards.bound_quantity) == (50, 50)
    monkeypatch.undo()

    # 3. 50 张张氏卡兑换紫色武门客张挥（无自带初始技能）
    use_inventory_item(short_cards, manor)
    assert not InventoryItem.objects.filter(pk=short_cards.pk).exists()
    guest = Guest.objects.get(manor=manor, template__key="hero_zhang_hui")
    assert guest.template.rarity == "purple"
    assert guest.template.archetype == "military"
    assert list(guest.skills.values_list("key", flat=True)) == []

    # 4. 已拥有张挥时再次使用拦截且不消耗
    extra_cards = InventoryItem.objects.create(manor=manor, template=card_tpl, quantity=50, bound_quantity=50)
    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(extra_cards, manor)
    extra_cards.refresh_from_db()
    assert (extra_cards.quantity, extra_cards.bound_quantity) == (50, 50)
    assert Guest.objects.filter(manor=manor, template__key="hero_zhang_hui").count() == 1


@pytest.mark.django_db
def test_zaochi_mission_builds_real_troops_and_triggers_enrage_and_weaken(
    surname_zhang_content,
):
    clear_guest_template_cache()
    mission = MissionTemplate.objects.get(key="surname_legend_zhang")
    tech = mission.enemy_technology
    enemies = build_named_ai_guests(mission.enemy_guests, level=tech["guest_level"], rng=Random(13))
    boss_units = build_guest_combatants(enemies, "defender", stat_bonuses=get_guest_stat_bonuses(tech))
    assert len(boss_units) == 1
    boss = boss_units[0]
    assert boss.template_key == "task_surname_zhang_zaochi"
    assert {skill["key"] for skill in boss.skills} == {
        "surname_zhang_zaochi_chisel_cleave",
        "surname_zhang_zaochi_fierce_tide",
    }

    troop_defenders = build_troop_combatants(
        mission.enemy_troops, "defender", tech_levels=resolve_enemy_tech_levels(tech)
    )
    assert sum(unit.initial_troop_strength for unit in troop_defenders) == 1300

    # 验证张挥与凿齿在正式引擎中交战，并触发凶牙狂潮（35%血线转为3目标）与士气低落
    boss.hp = int(boss.max_hp * 0.40)
    players = build_named_ai_guests([{"key": "hero_zhang_hui"}] * 5, level=80, rng=Random(23))
    attackers = build_guest_combatants(players, "attacker")
    for idx, attacker in enumerate(attackers):
        attacker.name = f"张挥{idx}"
        attacker.hp = 120000
        attacker.max_hp = 120000
    assign_agility_based_priorities(attackers, [boss])
    result = simulate_battle(attackers, [boss], Random(7), seed=7, travel_seconds=0, config={}, max_rounds=15)
    assert result.rounds
    all_events = [event for round_row in result.rounds for event in round_row.get("events", [])]
    passive_effects = [event.get("effect") for event in all_events if event.get("type") == "passive"]
    for event in all_events:
        for hit in (event, *(event.get("additional_targets") or [])):
            for nested in hit.get("passive_events_after") or []:
                passive_effects.append(nested.get("effect"))
    assert "凶牙狂潮" in passive_effects
    cleave_skill = next(s for s in boss.skills if s["key"] == "surname_zhang_zaochi_chisel_cleave")
    assert cleave_skill["targets"] == 3
    cleave_hits = [
        event for event in all_events if event.get("actor") == boss.name and "凿牙崩盾" in (event.get("skills") or [])
    ]
    assert cleave_hits
    assert any(1 + len(event.get("additional_targets") or []) == 3 for event in cleave_hits)
    inflicted_statuses = [
        status
        for event in cleave_hits
        for hit in (event, *(event.get("additional_targets") or []))
        for status in (hit.get("status_inflicted") or [])
    ]
    assert "士气低落" in inflicted_statuses


@pytest.mark.django_db
def test_0305_rebalance_surname_drops_syncs_chests_clears_skills_and_preserves_images(
    surname_zhang_content, manor_with_user, monkeypatch
):
    items = {row["key"]: row for row in _yaml("item_templates.yaml")["items"]}
    manor, _ = manor_with_user

    # 预置旧版李氏任务/宝箱、三个待瘦身副本宝箱、所需紫装和带旧初始技能的召唤门客
    li_mission, _ = MissionTemplate.objects.update_or_create(
        key="surname_legend_li",
        defaults={
            "name": "姓氏传说之“李”",
            "drop_table": {"mission_chest_v3_surname_legend_li": 1},
        },
    )
    zhang_mission = MissionTemplate.objects.get(key="surname_legend_zhang")
    zhang_mission.drop_table = {"mission_chest_v3_surname_legend_zhang": 1}
    zhang_mission.save(update_fields=["drop_table"])
    unrelated = MissionTemplate.objects.create(
        key="surname_0305_unrelated", name="保留任务", drop_table={"silver": 123}
    )

    for key in ("li_plum", "li_clan_card", "equip_qingshuanglu", "equip_longjingzhu"):
        entry = items[key]
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": entry["name"],
                "effect_type": entry["effect_type"],
                "rarity": entry.get("rarity", "purple"),
                "is_usable": bool(entry.get("is_usable", False)),
                "effect_payload": entry.get("effect_payload") or {},
            },
        )

    preserved_images = {
        "mission_chest_v3_surname_legend_li": "items/preserved_li_chest.webp",
        "mission_chest_v3_dongtian_fudi": "items/preserved_dongtian.webp",
        "mission_chest_v3_simian_chuge": "items/preserved_simian.webp",
        "mission_chest_v3_sishui_huaxiong_chengwei": "items/preserved_sishui.webp",
    }
    for key, image_path in preserved_images.items():
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": items[key]["name"],
                "effect_type": "loot_box",
                "rarity": "purple",
                "storage_space": 5,
                "is_usable": True,
                "image": image_path,
                "effect_payload": {
                    "mission_reward_version": 1,
                    "item_rewards": [],
                    "random_item_groups": [],
                },
            },
        )

    old_skill, _ = Skill.objects.update_or_create(
        key="stratagem_burst", defaults={"name": "奇策突袭", "base_power": 120}
    )
    li_tpl, _ = GuestTemplate.objects.update_or_create(
        key="hero_li_lizhen",
        defaults={"name": "李利贞", "rarity": "purple", "archetype": "civil"},
    )
    heishan_tpl, _ = GuestTemplate.objects.update_or_create(
        key="hero_heishan_laoyao",
        defaults={"name": "黑山老妖", "rarity": "purple", "archetype": "military"},
    )
    zhang_tpl = GuestTemplate.objects.get(key="hero_zhang_hui")
    for tpl in (li_tpl, heishan_tpl, zhang_tpl):
        tpl.initial_skills.set([old_skill])

    owned_guest = Guest.objects.create(manor=manor, template=li_tpl)
    owned_guest.skills.set([old_skill])

    for _ in range(2):
        migration_0305.sync_surname_mission_drops(apps, SimpleNamespace(connection=connection))

    li_mission.refresh_from_db()
    zhang_mission.refresh_from_db()
    unrelated.refresh_from_db()
    assert li_mission.drop_table == {
        "silver": 40000,
        "mission_chest_v3_surname_legend_li": 1,
    }
    assert zhang_mission.drop_table == {
        "silver": 40000,
        "mission_chest_v3_surname_legend_zhang": 1,
    }
    assert unrelated.drop_table == {"silver": 123}

    for key, image_path in preserved_images.items():
        chest = ItemTemplate.objects.get(key=key)
        assert str(chest.image) == image_path

    li_chest = ItemTemplate.objects.get(key="mission_chest_v3_surname_legend_li")
    assert {"equip_qingshuanglu", "equip_longjingzhu"} <= reward_item_keys(li_chest.effect_payload)
    dongtian_chest = ItemTemplate.objects.get(key="mission_chest_v3_dongtian_fudi")
    assert not ({"equip_qingshuanglu", "equip_longjingzhu"} & reward_item_keys(dongtian_chest.effect_payload))
    simian_chest = ItemTemplate.objects.get(key="mission_chest_v3_simian_chuge")
    assert not ({"book_comrade_command", "equip_liekongxue"} & reward_item_keys(simian_chest.effect_payload))
    sishui_chest = ItemTemplate.objects.get(key="mission_chest_v3_sishui_huaxiong_chengwei")
    assert "equip_shuanghuagong" not in reward_item_keys(sishui_chest.effect_payload)

    # 三位召唤门客模板默认技能已清空，玩家已拥有门客技能和敌将技能保持不变
    for tpl in (li_tpl, heishan_tpl, zhang_tpl):
        assert list(tpl.initial_skills.values_list("key", flat=True)) == []
    assert list(owned_guest.skills.values_list("key", flat=True)) == ["stratagem_burst"]
    zaochi = GuestTemplate.objects.get(key="task_surname_zhang_zaochi")
    assert set(zaochi.initial_skills.values_list("key", flat=True)) == {
        "surname_zhang_zaochi_chisel_cleave",
        "surname_zhang_zaochi_fierce_tide",
    }

    # 真实开启更新后的李氏宝箱，验证可产出木子紫珍装备与必得恶人卡
    plum_cfg = next(row for row in li_chest.effect_payload["item_rewards"] if row["item_key"] == "li_plum")
    gear_chance = next(
        group["chance"]
        for group in li_chest.effect_payload["random_item_groups"]
        if any(choice["item_key"] == "equip_qingshuanglu" for choice in group["choices"])
    )
    box = InventoryItem.objects.create(manor=manor, template=li_chest, quantity=1, bound_quantity=1)
    rolls = iter([0.99, max(0.0, gear_chance - 0.001)])
    monkeypatch.setattr(inventory_random, "random", lambda: next(rolls, 0.9))
    monkeypatch.setattr(inventory_random, "uniform", lambda low, high: low)
    use_inventory_item(box, manor)
    assert next(rolls, None) is None
    plum_qty = InventoryItem.objects.get(manor=manor, template__key="li_plum").quantity
    assert plum_cfg["min_quantity"] <= plum_qty <= plum_cfg["max_quantity"]
    assert InventoryItem.objects.get(manor=manor, template__key="villain_card").quantity == 1
    li_gear_rows = [
        row
        for row in InventoryItem.objects.filter(manor=manor).select_related("template")
        if row.template.key in {"equip_qingshuanglu", "equip_longjingzhu"}
        or row.template.effect_payload.get("equipment_base_key") in {"equip_qingshuanglu", "equip_longjingzhu"}
    ]
    assert sum(row.quantity for row in li_gear_rows) == 1
    assert sum(row.bound_quantity for row in li_gear_rows) == 1
