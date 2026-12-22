from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import yaml

from battle.active_config import HYBRID_SUPPORT_ACTIVE_EFFECTS, VALID_SUPPORT_PARAMS_BY_EFFECT
from core.game_data.item_catalog import load_item_templates_by_key
from gameplay.services.missions_impl.launch_post_actions import build_defender_setup_and_drop_table
from gameplay.services.missions_impl.prestige_scaling import (
    build_mission_scaling_preview,
    build_mission_scaling_snapshot,
    resolve_mission_prestige_tier,
)
from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

ROOT = Path(__file__).resolve().parent.parent


def _load_yaml(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8")) or {}


def test_christmas_yaml_contracts():
    missions = {row["key"]: row for row in _load_yaml("data/mission_templates.yaml")["missions"]}
    mission = missions["xueye_hongpaoke"]
    assert mission["name"] == "雪夜红袍客"
    assert mission["guest_only"] is True
    assert mission["daily_limit"] == 3
    assert mission["mission_card_daily_limit"] == 3
    tiers = mission["prestige_scaling"]["tiers"]
    assert [t["key"] for t in tiers] == ["t1", "t2", "t3", "t4", "t5"]
    assert tiers[0]["max_prestige"] == 499
    assert tiers[4]["min_prestige"] == 30000
    assert tiers[4]["max_prestige"] is None

    items = load_item_templates_by_key(ROOT / "data/item_templates.yaml")
    bell = items["ruixue_bell"]
    assert bell["tradeable"] is True
    assert bell["default_bound"] is False
    assert bell["is_usable"] is True
    assert bell["effect_payload"]["action"] == "exchange_item"
    options = {opt["key"]: opt for opt in bell["effect_payload"]["exchange_options"]}
    assert options["chunqiu_coin_bound_x1"]["cost"] == 24
    assert options["chunqiu_coin_bound_x1"]["force_bound"] is True
    assert options["chunqiu_coin_bound_x1"]["max_per_manor"] == 10
    assert options["guest_santa_claus"]["cost"] == 600
    assert options["guest_santa_claus"]["exclusive"] is True
    assert options["guest_rudolph"]["cost"] == 60
    assert options["guest_rudolph"]["exclusive"] is True
    assert options["blueprint_ruixue_sleigh"]["cost"] == 200
    assert options["fangdajing_x5"].get("max_per_manor") is None
    assert options["recruitment_card_x1"].get("max_per_manor") is None
    assert options["recruitment_speedup_card_x1"].get("max_per_manor") is None
    assert options["xidianka_x1"].get("max_per_manor") is None

    for key in (
        "equip_christmas_hat",
        "equip_christmas_coat",
        "equip_christmas_boots",
        "equip_christmas_whip",
    ):
        item = items[key]
        assert item["rarity"] == "green"
        assert item["effect_payload"]["set_key"] == "christmas_set"
        assert item["effect_payload"]["required_level"] == 10

    sleigh = items["equip_ruixue_sleigh"]
    assert sleigh["rarity"] == "purple"
    assert sleigh["effect_type"] == "equip_device"
    assert set(sleigh["effect_payload"]["troop_stat_bonus"].keys()) == {
        "dao",
        "qiang",
        "jian",
        "quan",
        "gong",
        "scout",
    }
    assert "blueprint_ruixue_sleigh" in items
    recipes = {r["blueprint_key"]: r for r in _load_yaml("data/forge_blueprints.yaml")["recipes"]}
    assert recipes["blueprint_ruixue_sleigh"]["result_item_key"] == "equip_ruixue_sleigh"
    assert recipes["blueprint_ruixue_sleigh"]["required_forging"] == 8

    for idx, (lo, hi, chance) in enumerate(
        [(2, 4, 0.12), (3, 5, 0.15), (4, 6, 0.18), (5, 8, 0.22), (7, 10, 0.25)],
        start=1,
    ):
        chest = items[f"mission_chest_v3_xueye_hongpaoke_t{idx}"]
        bell_reward = chest["effect_payload"]["item_rewards"][0]
        assert bell_reward == {"item_key": "ruixue_bell", "min_quantity": lo, "max_quantity": hi}
        assert chest["effect_payload"]["random_item_groups"][0]["chance"] == chance

    # 确保全部圣诞专属美术资源已接入（不再使用占位图）
    expected_item_images = {
        "ruixue_bell": "ruixue_bell.png",
        "equip_christmas_hat": "equip_christmas_hat.png",
        "equip_christmas_coat": "equip_christmas_coat.png",
        "equip_christmas_boots": "equip_christmas_boots.png",
        "equip_christmas_whip": "equip_christmas_whip.png",
        "equip_ruixue_sleigh": "equip_ruixue_sleigh.png",
        "blueprint_ruixue_sleigh": "blueprint_ruixue_sleigh.png",
    }
    for key, filename in expected_item_images.items():
        assert items[key]["image"] == filename
        assert (ROOT / "data/images/items" / filename).is_file()

    # 原有被临时借用的装备/图纸图片必须保持不变
    assert items["equip_muniuliuma"]["image"] == "equip_muniuliuma.png"
    assert items["blueprint_muniuliuma"]["image"] == "blueprint_muniuliuma.png"
    assert items["equip_tongling"]["image"] == "equip_tongling.png"

    special_heroes = _load_yaml("data/guests/special.yaml")["heroes"]
    attendant = next(
        row for rows in special_heroes.values() for row in (rows or []) if row["key"] == "task_christmas_attendant"
    )
    assert attendant["avatar"] == "moneky/59-09_鹿蜀乐童.png"
    assert (ROOT / "data/images/guests/moneky/59-09_鹿蜀乐童.png").is_file()

    # 确保老蹬儿提供的原图已接入
    original = _load_yaml("data/guests/original.yaml")["heroes"]
    rudolph = next(row for row in original["green"] if row["key"] == "orig_rudolph")
    santa = next(row for row in original["purple"] if row["key"] == "orig_santa_claus")
    assert rudolph["archetype"] == "military"
    assert rudolph["skills"] == ["rudolph_sleigh_express"]
    assert santa["archetype"] == "military"
    assert santa["skills"] == ["santa_overloaded_delivery"]
    assert rudolph["avatar"] == "鲁道夫.jpeg"
    assert santa["avatar"] == "圣诞老人.jpeg"
    assert (ROOT / "data/images/guests/鲁道夫.jpeg").is_file()
    assert (ROOT / "data/images/guests/圣诞老人.jpeg").is_file()

    assert "santa_snow_gift" not in HYBRID_SUPPORT_ACTIVE_EFFECTS
    assert "rudolph_red_nose_charge" not in HYBRID_SUPPORT_ACTIVE_EFFECTS
    assert "santa_snow_gift" not in VALID_SUPPORT_PARAMS_BY_EFFECT
    assert "rudolph_red_nose_charge" not in VALID_SUPPORT_PARAMS_BY_EFFECT
    assert "santa_overloaded_delivery" in UNFORGETTABLE_SKILL_KEYS
    assert "rudolph_sleigh_express" in UNFORGETTABLE_SKILL_KEYS
    assert "santa_snow_gift" not in UNFORGETTABLE_SKILL_KEYS
    assert "rudolph_red_nose_charge" not in UNFORGETTABLE_SKILL_KEYS

    skills = {row["key"]: row for row in _load_yaml("data/guest_skills.yaml")["skills"]}
    assert skills["santa_overloaded_delivery"]["kind"] == "passive"
    assert skills["santa_overloaded_delivery"]["rarity"] == "purple"
    assert skills["rudolph_sleigh_express"]["kind"] == "passive"
    assert skills["rudolph_sleigh_express"]["rarity"] == "green"
    for tier in tiers:
        for foe in tier.get("enemy_guests") or []:
            assert "santa_snow_gift" not in (foe.get("skills") or [])
            assert "rudolph_red_nose_charge" not in (foe.get("skills") or [])
            assert "rudolph_sleigh_express" not in (foe.get("skills") or [])


def test_prestige_scaling_resolution_snapshot_and_override():
    missions = {row["key"]: row for row in _load_yaml("data/mission_templates.yaml")["missions"]}
    raw = missions["xueye_hongpaoke"]
    mission = SimpleNamespace(
        key=raw["key"],
        is_defense=False,
        enemy_guests=raw["enemy_guests"],
        enemy_troops={},
        enemy_technology=raw["enemy_technology"],
        drop_table=raw["drop_table"],
        prestige_scaling=raw["prestige_scaling"],
    )
    assert resolve_mission_prestige_tier(mission, 0)["key"] == "t1"
    assert resolve_mission_prestige_tier(mission, 499)["key"] == "t1"
    assert resolve_mission_prestige_tier(mission, 500)["key"] == "t2"
    assert resolve_mission_prestige_tier(mission, 1999)["key"] == "t2"
    assert resolve_mission_prestige_tier(mission, 2000)["key"] == "t3"
    assert resolve_mission_prestige_tier(mission, 7999)["key"] == "t3"
    assert resolve_mission_prestige_tier(mission, 8000)["key"] == "t4"
    assert resolve_mission_prestige_tier(mission, 29999)["key"] == "t4"
    assert resolve_mission_prestige_tier(mission, 30000)["key"] == "t5"
    assert resolve_mission_prestige_tier(mission, 999999)["key"] == "t5"

    snapshot = build_mission_scaling_snapshot(mission, SimpleNamespace(prestige=12000))
    assert snapshot["tier_key"] == "t4"
    defender_setup, drop_table = build_defender_setup_and_drop_table(
        mission,
        {},
        normalize_guest_configs=lambda x: list(x),
        normalize_mapping=lambda x: dict(x),
        scaling_snapshot=snapshot,
    )
    assert len(defender_setup["guest_keys"]) == 4
    assert defender_setup["technology"]["guest_level"] == 85
    assert drop_table["mission_chest_v3_xueye_hongpaoke_t4"] == 1

    preview = build_mission_scaling_preview(mission, SimpleNamespace(prestige=120))
    assert preview["current_key"] == "t1"
    assert len(preview["tiers"]) == 5
    assert preview["tiers"][0]["is_current"] is True
    assert preview["tiers"][4]["is_current"] is False


def test_santa_overloaded_delivery_counts_pioneer_round_as_round_one():
    import random

    import pytest

    from battle.combatants_pkg.core import Combatant
    from battle.simulation.battle_flow import resolve_priority_phases
    from battle.simulation.damage_application import _apply_unit_damage
    from battle.support_effects import (
        _combined_support_dr_multiplier,
        apply_support_outgoing_damage,
        check_santa_sack_drop_events,
        get_effective_agility,
    )

    santa = Combatant(
        side="attacker",
        name="圣诞老人",
        kind="guest",
        rarity="purple",
        luck=50,
        troop_strength=0,
        template_key="orig_santa_claus",
        guest_id=1,
        attack=100,
        defense=10,
        agility=100,
        hp=2000,
        max_hp=2000,
        priority=0,
        skills=[{"key": "santa_overloaded_delivery", "name": "超载派送", "kind": "passive"}],
    )
    vanguard = Combatant(
        side="defender",
        name="先攻弓手",
        kind="guest",
        rarity="green",
        luck=50,
        troop_strength=0,
        template_key="dummy_vanguard",
        guest_id=2,
        attack=60,
        defense=10,
        agility=80,
        hp=2000,
        max_hp=2000,
        priority=-1,
        skills=[],
    )

    # 战前快照（current_round=0）不受负重修正影响
    assert santa.current_round == 0
    assert get_effective_agility(santa) == pytest.approx(100.0)
    assert _combined_support_dr_multiplier(santa) == pytest.approx(1.0)

    # 真实经过先攻阶段：先攻回合计第 1 回合
    priority_rounds, next_round_no = resolve_priority_phases([santa], [vanguard], random.Random(42))
    assert len(priority_rounds) == 1
    assert priority_rounds[0]["round"] == 1
    assert next_round_no == 2
    assert santa.current_round == 1

    # 先攻回合（第 1 回合）：敏捷 -10%、减伤 -15%，挨打已可叠「颠礼」
    assert get_effective_agility(santa) == pytest.approx(90.0)
    assert _combined_support_dr_multiplier(santa) == pytest.approx(0.85)
    assert santa.battle_state.get("_santa_delivery_stacks", 0) >= 1

    # 第 2 回合（第 1 常规回合）：继续负重与减伤，继续叠层至上限 3 层且不超过 3
    santa.current_round = 2
    santa.hp = 2000
    santa.battle_state["_santa_delivery_stacks"] = 1
    hit2 = _apply_unit_damage(santa, 50, lambda _u: 100)
    hit3 = _apply_unit_damage(santa, 50, lambda _u: 100)
    hit4 = _apply_unit_damage(santa, 50, lambda _u: 100)
    assert len(hit2.reaction_passive_events) == 1
    assert len(hit3.reaction_passive_events) == 1
    assert hit4.reaction_passive_events == ()
    assert santa.battle_state["_santa_delivery_stacks"] == 3
    assert apply_support_outgoing_damage(santa, vanguard, 100.0) == pytest.approx(118.0)

    # 零伤害不叠层
    santa.battle_state["_santa_delivery_stacks"] = 1
    zero_hit = _apply_unit_damage(santa, 0, lambda _u: 100)
    assert zero_hit.reaction_passive_events == ()
    assert santa.battle_state["_santa_delivery_stacks"] == 1

    # 第 3 回合（第 2 常规回合）：卸袋疾驰，不再减伤/不再叠层，敏捷 +22%，保留已叠「颠礼」增伤
    santa.current_round = 3
    santa.battle_state["_santa_delivery_stacks"] = 2
    drop_events = check_santa_sack_drop_events([santa], [vanguard], round_no=3)
    assert len(drop_events) == 1
    assert drop_events[0]["effect"] == "卸袋疾驰"
    assert check_santa_sack_drop_events([santa], [vanguard], round_no=4) == []
    assert get_effective_agility(santa) == pytest.approx(122.0)
    assert _combined_support_dr_multiplier(santa) == pytest.approx(1.0)
    assert apply_support_outgoing_damage(santa, vanguard, 100.0) == pytest.approx(112.0)
    r3_hit = _apply_unit_damage(santa, 50, lambda _u: 100)
    assert r3_hit.reaction_passive_events == ()
    assert santa.battle_state["_santa_delivery_stacks"] == 2

    # 致命伤害（阵亡）不叠层
    santa.current_round = 1
    santa.battle_state["_santa_delivery_stacks"] = 0
    lethal = _apply_unit_damage(santa, 99999, lambda _u: 100)
    assert lethal.defeated is True
    assert lethal.reaction_passive_events == ()


def test_rudolph_sleigh_express_reduces_mission_and_resource_node_travel(settings):
    from gameplay.services.resource_nodes.yield_math import compute_resource_node_travel_seconds
    from gameplay.utils.resource_calculator import calculate_travel_time

    settings.GAME_TIME_SCALE = 1.0
    plain = SimpleNamespace(agility=0, skills=[])
    rudolph = SimpleNamespace(agility=0, skills=[{"key": "rudolph_sleigh_express"}])

    assert calculate_travel_time(1200, [plain], {}, {}) == 1200
    assert calculate_travel_time(1200, [rudolph], {}, {}) == 1020
    # 两名携带者不叠加
    assert calculate_travel_time(1200, [rudolph, rudolph], {}, {}) == 1020
    # 仍受最小旅行时间 10 秒约束
    assert calculate_travel_time(11, [rudolph], {}, {}) == 10

    rules = SimpleNamespace(base_travel_time_seconds=1800)
    manor_normal = SimpleNamespace(is_under_march_order=False)
    manor_march = SimpleNamespace(is_under_march_order=True)
    assert compute_resource_node_travel_seconds(manor_normal, rules, guests=[plain]) == 1800
    assert compute_resource_node_travel_seconds(manor_normal, rules, guests=[rudolph]) == 1530
    assert compute_resource_node_travel_seconds(manor_march, rules, guests=[plain]) == 1440
    assert compute_resource_node_travel_seconds(manor_march, rules, guests=[rudolph]) == 1224
    # 敏捷减免与行军令、雪夜特急联动（每12点-1%，720 敏封顶 -60% -> 720s -> 576s -> 489s）
    fast = SimpleNamespace(agility=720, skills=[])
    fast_rudolph = SimpleNamespace(agility=720, skills=[{"key": "rudolph_sleigh_express"}])
    mid = SimpleNamespace(agility=360, skills=[])
    assert compute_resource_node_travel_seconds(manor_normal, rules, guests=[mid]) == 1260
    assert compute_resource_node_travel_seconds(manor_normal, rules, guests=[fast]) == 720
    assert compute_resource_node_travel_seconds(manor_march, rules, guests=[fast_rudolph]) == 489
    assert (
        compute_resource_node_travel_seconds(manor_normal, rules, guests=[SimpleNamespace(agility=900, skills=[])])
        == 720
    )


def test_christmas_migration_and_exchange_end_to_end(db, tmp_path, settings):
    import importlib

    import pytest
    from django.contrib.auth import get_user_model
    from django.db import connection

    from core.exceptions import GuestAlreadyOwnedError, ItemNotUsableError
    from gameplay.models import InventoryItem, ItemExchangeRecord, ItemTemplate, Manor, MissionTemplate
    from gameplay.services.inventory.use import use_inventory_item
    from guests.models import GearTemplate, GuestTemplate

    settings.MEDIA_ROOT = str(tmp_path)
    migration = importlib.import_module("gameplay.migrations.0396_christmas_xueye_hongpaoke_event")

    schema_editor = SimpleNamespace(connection=connection)

    # 确保基础被兑换道具存在于测试库
    for key, name in (
        ("fangdajing", "放大镜"),
        ("recruitment_card", "招募卡"),
        ("recruitment_speedup_card", "招募加速卡"),
        ("chunqiu_coin", "春秋币"),
        ("xidianka", "洗点卡"),
    ):
        ItemTemplate.objects.update_or_create(
            key=key,
            defaults={"name": name, "effect_type": "tool", "rarity": "blue", "tradeable": True},
        )

    from django.apps import apps as django_apps

    migration.apply_christmas_event(django_apps, schema_editor)
    migration.apply_christmas_event(django_apps, schema_editor)

    assert MissionTemplate.objects.filter(key="xueye_hongpaoke").exists()
    rudolph_tpl = GuestTemplate.objects.get(key="orig_rudolph")
    santa_tpl = GuestTemplate.objects.get(key="orig_santa_claus")
    assert rudolph_tpl.rarity == "green"
    assert rudolph_tpl.archetype == "military"
    assert list(rudolph_tpl.initial_skills.values_list("key", flat=True)) == ["rudolph_sleigh_express"]
    assert santa_tpl.rarity == "purple"
    assert santa_tpl.archetype == "military"
    assert list(santa_tpl.initial_skills.values_list("key", flat=True)) == ["santa_overloaded_delivery"]
    assert GearTemplate.objects.filter(key__in=migration.EQUIPMENT_KEYS).count() == 5

    user = get_user_model().objects.create_user(username="xmas_tester", password="pw")
    manor = Manor.objects.get(user=user)
    manor.name = "雪夜测试庄园"
    manor.save(update_fields=["name"])
    bell_tpl = ItemTemplate.objects.get(key="ruixue_bell")
    bell_item = InventoryItem.objects.create(
        manor=manor,
        template=bell_tpl,
        quantity=1200,
        bound_quantity=0,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    # 兑换放大镜（无限制、非绑定）
    use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="fangdajing_x5")
    bell_item.refresh_from_db()
    assert bell_item.quantity == 1188
    mag = InventoryItem.objects.get(manor=manor, template__key="fangdajing")
    assert mag.quantity == 5
    assert mag.bound_quantity == 0

    # 兑换 10 枚绑定春秋币，第 11 次被拦截且不扣铃铛
    for _ in range(10):
        use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="chunqiu_coin_bound_x1")
    bell_item.refresh_from_db()
    assert bell_item.quantity == 1188 - 240
    coin = InventoryItem.objects.get(manor=manor, template__key="chunqiu_coin")
    assert coin.quantity == 10
    assert coin.bound_quantity == 10
    assert (
        ItemExchangeRecord.objects.get(
            manor=manor, source_item_key="ruixue_bell", option_key="chunqiu_coin_bound_x1"
        ).exchanged_count
        == 10
    )
    with pytest.raises(ItemNotUsableError):
        use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="chunqiu_coin_bound_x1")
    bell_item.refresh_from_db()
    assert bell_item.quantity == 1188 - 240

    # 兑换鲁道夫（60 铃铛，限 1 位）与圣诞老人（600 铃铛，限 1 位）
    use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="guest_rudolph")
    use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="guest_santa_claus")
    use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="blueprint_ruixue_sleigh")
    bell_item.refresh_from_db()
    assert bell_item.quantity == 1188 - 240 - 60 - 600 - 200
    assert manor.guests.filter(template__key="orig_rudolph").count() == 1
    assert manor.guests.filter(template__key="orig_santa_claus").count() == 1
    assert InventoryItem.objects.get(manor=manor, template__key="blueprint_ruixue_sleigh").quantity == 1

    with pytest.raises(GuestAlreadyOwnedError):
        use_inventory_item(bell_item, manor=manor, binding_mode="unbound", exchange_option="guest_rudolph")
    bell_item.refresh_from_db()
    assert bell_item.quantity == 1188 - 240 - 60 - 600 - 200

    # 混合绑定/非绑定库存严格按所选 binding_mode 扣减，不得跨堆误扣
    bell_item.quantity = 40
    bell_item.bound_quantity = 20
    bell_item.save(update_fields=["quantity", "bound_quantity"])
    with pytest.raises(ItemNotUsableError):
        use_inventory_item(
            bell_item, manor=manor, binding_mode="unbound", exchange_option="recruitment_speedup_card_x1"
        )
    bell_item.refresh_from_db()
    assert bell_item.quantity == 40
    assert bell_item.bound_quantity == 20

    # 验证 0397 图片迁移幂等与可回滚
    img_migration = importlib.import_module("gameplay.migrations.0397_update_christmas_event_images")
    img_migration.apply_christmas_event_images(django_apps, schema_editor)
    img_migration.apply_christmas_event_images(django_apps, schema_editor)
    assert ItemTemplate.objects.get(key="ruixue_bell").image.name == "items/ruixue_bell.webp"
    assert ItemTemplate.objects.get(key="equip_ruixue_sleigh").image.name == "items/equip_ruixue_sleigh.webp"
    assert ItemTemplate.objects.get(key="blueprint_ruixue_sleigh").image.name == "items/blueprint_ruixue_sleigh.webp"
    assert (
        GuestTemplate.objects.get(key="task_christmas_attendant").avatar.name == "guests/task_christmas_attendant.webp"
    )
    img_migration.revert_christmas_event_images(django_apps, schema_editor)
    assert ItemTemplate.objects.get(key="ruixue_bell").image.name == "items/equip_tongling.webp"
    img_migration.apply_christmas_event_images(django_apps, schema_editor)

    # 验证 0398 将雪橇侍童切回鹿蜀乐童
    revert_att_migration = importlib.import_module("gameplay.migrations.0398_revert_attendant_avatar")
    revert_att_migration.apply_revert_attendant_avatar(django_apps, schema_editor)
    assert GuestTemplate.objects.get(key="task_christmas_attendant").avatar.name == "guests/moneky__59-09_鹿蜀乐童.webp"

    # 验证 0399 调整任务排序至富贵山庄(3)与英雄救美(5)之间
    for key, order in (("fugui_shanzhuang", 3), ("yingxiong_jiumei", 4), ("qiuxi_duan_queqiao", 11)):
        MissionTemplate.objects.update_or_create(
            key=key, defaults={"name": key, "difficulty": "junior", "display_order": order}
        )
    reorder_migration = importlib.import_module("gameplay.migrations.0399_reorder_xueye_hongpaoke_display_order")
    reorder_migration.apply_new_order(django_apps, schema_editor)
    assert MissionTemplate.objects.get(key="xueye_hongpaoke").display_order == 4
    assert MissionTemplate.objects.get(key="yingxiong_jiumei").display_order == 5
    assert MissionTemplate.objects.get(key="qiuxi_duan_queqiao").display_order == 12
    reorder_migration.revert_new_order(django_apps, schema_editor)
    assert MissionTemplate.objects.get(key="xueye_hongpaoke").display_order == 12
    assert MissionTemplate.objects.get(key="yingxiong_jiumei").display_order == 4

    # 验证 0400 简介润色迁移幂等、无尾换行且可精确回滚
    desc_migration = importlib.import_module("gameplay.migrations.0400_update_xueye_hongpaoke_description")
    desc_migration.apply_description(django_apps, schema_editor)
    desc_migration.apply_description(django_apps, schema_editor)
    updated_desc = MissionTemplate.objects.get(key="xueye_hongpaoke").description
    assert not updated_desc.endswith("\n")
    assert "守夜送礼人" in updated_desc
    assert "身旁站着只" in updated_desc
    assert "清点礼单" in updated_desc
    assert "蹲着只" not in updated_desc
    assert "清点竹简" not in updated_desc
    assert "{{ selected_mission.description|linebreaksbr }}" in (
        ROOT / "gameplay/templates/gameplay/tasks.html"
    ).read_text(encoding="utf-8")
    desc_migration.revert_description(django_apps, schema_editor)
    assert MissionTemplate.objects.get(key="xueye_hongpaoke").description == desc_migration.OLD_DESCRIPTION

    # 验证可回滚
    migration.revert_christmas_event(django_apps, schema_editor)
    assert not MissionTemplate.objects.filter(key="xueye_hongpaoke").exists()
