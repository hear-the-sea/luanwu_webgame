"""战龙配置快照、增量同步与真实开箱链路回归。"""

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from tests.test_player_facing_copy import CURRENT_ITEM_COPY_OVERRIDES

rules = import_module("gameplay.migrations.0220_zhanlong_quest_chain")
reward_rules = import_module("gameplay.migrations.0221_chiyou_rewards_and_unique_guests")
equipment_rules = import_module("gameplay.migrations.0222_zhaoyun_equipment_rewards")
profile_rules = import_module("gameplay.migrations.0227_zhanlong_current_combat_profiles")
alignment_rules = import_module("gameplay.migrations.0229_personal_guild_guest_profile_alignment")
armor_luck_rules = import_module("gameplay.migrations.0230_chiyou_armor_luck")
card_rules = import_module("gameplay.migrations.0231_zhanlong_mission_cards")
enrage_rules = import_module("gameplay.migrations.0232_caochun_enrage_and_cavalry")
bridge_rules = import_module("gameplay.migrations.0233_bridge_zhangfei_fury")
assault_rules = import_module("gameplay.migrations.0234_zhaoyun_dragon_assault")
merged_rules = import_module("gameplay.migrations.0235_bridge_roar_without_dust_passive")
progression_rules = import_module("gameplay.migrations.0240_zhanlong_progressive_difficulty")
copy_rules = import_module("gameplay.migrations.0242_player_facing_mission_item_copy")
progression_token_rules = import_module("gameplay.migrations.0273_direct_mission_progression_tokens")
calibration_275 = import_module("gameplay.migrations.0275_equipment_balance_calibration")
luck_278 = import_module("gameplay.migrations.0278_equipment_luck_progression")
callback_279 = import_module("gameplay.migrations.0279_equipment_callback_rebalance")
travel_time_324 = import_module("gameplay.migrations.0324_adjust_mission_base_travel_time")
luck_rebalance_284 = import_module("gameplay.migrations.0284_equipment_luck_rebalance")
tier_rebalance_287 = import_module("gameplay.migrations.0287_equipment_tier_and_standalone_rebalance")
slot_rebalance_288 = import_module("gameplay.migrations.0288_equipment_slot_role_rebalance")
mission_rebalance_289 = import_module("gameplay.migrations.0289_high_difficulty_mission_rebalance")
mission_rebalance_299 = import_module("gameplay.migrations.0299_rebalance_mission_difficulty_curve")
mission_rebalance_310 = import_module("gameplay.migrations.0310_rebalance_mission_counter_troops")
mission_rebalance_314 = import_module("gameplay.migrations.0314_rebalance_endgame_mission_difficulty")
DATA = Path(__file__).resolve().parents[1] / "data"


def _catalog(filename, section):
    payload = (
        load_item_templates_payload(DATA / filename)
        if filename == "item_templates.yaml"
        else yaml.safe_load((DATA / filename).read_text())
    )
    return {row["key"]: row for row in payload[section]}


def test_frozen_migration_matches_current_chain_and_skill_configuration():
    for filename, section, snapshots in (
        ("mission_templates.yaml", "missions", rules.MISSION_DEFAULTS),
        ("guest_skills.yaml", "skills", rules.SKILL_DEFAULTS),
    ):
        entries = _catalog(filename, section)
        for key, defaults in snapshots.items():
            final_defaults = {**defaults, **profile_rules.MISSION_UPDATES.get(key, {})}
            if filename == "mission_templates.yaml":
                final_defaults.update(card_rules.MISSION_UPDATES.get(key, {}))
                final_defaults.update(enrage_rules.MISSION_UPDATES.get(key, {}))
                final_defaults.update(bridge_rules.MISSION_UPDATES.get(key, {}))
                final_defaults.update(assault_rules.MISSION_UPDATES.get(key, {}))
                final_defaults.update(progression_rules.MISSION_UPDATES.get(key, {}))
                final_defaults.update(copy_rules.MISSION_UPDATES.get(key, {}))
                final_defaults["base_travel_time"] = travel_time_324.OFFENSE_MISSION_BASE_TRAVEL_TIME
                final_defaults.update(mission_rebalance_289.MISSION_UPDATES.get(key, {}))
                final_defaults.update(mission_rebalance_299.MISSION_UPDATES.get(key, {}))
                final_defaults.update(mission_rebalance_310.MISSION_UPDATES.get(key, {}))
                final_defaults.update(mission_rebalance_314.MISSION_UPDATES.get(key, {}))
                token_key = progression_token_rules.PROGRESSION_DROPS.get(key)
                if token_key:
                    final_defaults = {
                        **final_defaults,
                        "drop_table": {**final_defaults["drop_table"], token_key: 1},
                    }
                reward_rebalance_overrides = {
                    "zhanlong_yanshan_shizi": (110000, 2),
                    "zhanlong_changban_tuwei": (130000, 2),
                    "zhanlong_changban_duanqiao": (150000, 2),
                    "zhanlong_wuhu_shizhen": (180000, 1),
                }
                if key in reward_rebalance_overrides:
                    new_silver, new_card_limit = reward_rebalance_overrides[key]
                    final_defaults = {
                        **final_defaults,
                        "mission_card_daily_limit": new_card_limit,
                        "drop_table": {**final_defaults["drop_table"], "silver": new_silver},
                    }
                if key == "zhanlong_wuhu_shizhen":
                    final_defaults["description"] = (
                        final_defaults["description"]
                        .replace("蛇矛能聚力", "蛇矛伺机重击")
                        .replace("快马压迫全阵", "快马横扫三人")
                    )
            elif filename == "guest_skills.yaml":
                final_defaults.update(enrage_rules.SKILL_UPDATES.get(key, {}))
                final_defaults.update(bridge_rules.SKILL_UPDATES.get(key, {}))
                if key == "zhanlong_tiger_dragon_roar":
                    final_defaults["description"] = final_defaults["description"].replace(
                        "造成极高伤害", "造成2.3倍伤害"
                    )
            assert {field: value for field, value in entries[key].items() if field != "key"} == final_defaults
    items = _catalog("item_templates.yaml", "items")
    for key, defaults in {**rules.ITEM_DEFAULTS, **reward_rules.ITEM_DEFAULTS, **equipment_rules.ITEM_DEFAULTS}.items():
        expected = {
            field: value for field, value in items[key].items() if field not in {"key", "category", "subcategory"}
        }
        image_sources = (
            equipment_rules.IMAGE_SOURCES
            if key in equipment_rules.ITEM_DEFAULTS
            else reward_rules.IMAGE_SOURCES if key in reward_rules.ITEM_DEFAULTS else rules.IMAGE_SOURCES
        )
        assert image_sources[defaults["image"]] == "items/" + expected["image"]
        expected["image"] = defaults["image"]
        final_defaults = {**defaults, **alignment_rules.ITEM_STORAGE_OVERRIDES.get(key, {})}
        if key in armor_luck_rules.EQUIPMENT_PAYLOAD_OVERRIDES:
            final_defaults["effect_payload"] = {
                **final_defaults["effect_payload"],
                **armor_luck_rules.EQUIPMENT_PAYLOAD_OVERRIDES[key],
            }
        final_defaults.update(copy_rules.ITEM_UPDATES.get(key, {}))
        if key == "mission_chest_v3_zhanlong_wuhu_shizhen":
            final_defaults["description"] = CURRENT_ITEM_COPY_OVERRIDES[key]
        token_key = progression_token_rules.CHEST_TOKENS.get(key)
        if token_key:
            payload = {
                **final_defaults["effect_payload"],
                "item_rewards": [
                    row for row in final_defaults["effect_payload"]["item_rewards"] if row["item_key"] != token_key
                ],
            }
            text_update = progression_token_rules.CHEST_TEXT_UPDATES[key]
            payload["reward_theme"] = text_update["reward_theme"]
            final_defaults["effect_payload"] = payload
            if "description" in text_update:
                final_defaults["description"] = text_update["description"]
        if key in calibration_275.EQUIPMENT_PAYLOADS:
            final_defaults["effect_payload"] = dict(calibration_275.EQUIPMENT_PAYLOADS[key])
        if key in luck_278.EQUIPMENT_PAYLOAD_OVERRIDES:
            final_defaults["effect_payload"] = {
                **final_defaults["effect_payload"],
                **luck_278.EQUIPMENT_PAYLOAD_OVERRIDES[key],
            }
        if key in callback_279.EQUIPMENT_PAYLOADS:
            final_defaults["effect_payload"] = dict(callback_279.EQUIPMENT_PAYLOADS[key])
        if key in luck_rebalance_284.EQUIPMENT_PAYLOADS:
            final_defaults["effect_payload"] = dict(luck_rebalance_284.EQUIPMENT_PAYLOADS[key])
        if key in tier_rebalance_287.EQUIPMENT_STAT_UPDATES:
            final_defaults["effect_payload"] = tier_rebalance_287.merge_stat_payload(
                final_defaults["effect_payload"], tier_rebalance_287.EQUIPMENT_STAT_UPDATES[key]
            )
        if key in slot_rebalance_288.EQUIPMENT_STAT_UPDATES:
            final_defaults["effect_payload"] = slot_rebalance_288.merge_stat_payload(
                final_defaults["effect_payload"], slot_rebalance_288.EQUIPMENT_STAT_UPDATES[key]
            )
        polish_376 = import_module("gameplay.migrations.0376_polish_item_descriptions")
        if key in polish_376.ITEM_DESCRIPTION_UPDATES:
            final_defaults["description"] = polish_376.ITEM_DESCRIPTION_UPDATES[key][1]
        price_fixes_383 = import_module("gameplay.migrations.0383_sync_item_sell_price_fixes")
        if key in price_fixes_383.ITEM_PRICE_UPDATES:
            final_defaults["price"] = price_fixes_383.ITEM_PRICE_UPDATES[key][1]
        if key == "equip_chiyoujia":
            final_defaults["description"] = final_defaults["description"].replace("七曜星甲", "北斗七星甲")
        if key.startswith("mission_chest_v3_"):
            for field in ("name", "effect_type", "rarity", "tradeable", "is_usable", "storage_space", "image"):
                assert expected[field] == final_defaults[field]
            assert expected["effect_payload"]["mission_reward_version"] == 1
        else:
            if key == "chiyou_card":
                final_defaults = {
                    **final_defaults,
                    "effect_payload": {
                        **final_defaults["effect_payload"],
                        "choices": [
                            {k: v for k, v in choice.items() if k != "label"}
                            for choice in final_defaults["effect_payload"]["choices"]
                        ],
                    },
                }
            assert expected == final_defaults
    for source in rules.IMAGE_SOURCES.values():
        assert (DATA / "images" / source).is_file()


@pytest.fixture
def synced_chain(db, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    rules.sync_zhanlong_missions(apps, SimpleNamespace(connection=connection))
    reward_rules.sync_chiyou_rewards(apps, SimpleNamespace(connection=connection))
    equipment_rules.sync_zhaoyun_equipment_rewards(apps, SimpleNamespace(connection=connection))
    profile_rules.sync_current_combat_profiles(apps, SimpleNamespace(connection=connection))
    card_rules.enable_zhanlong_mission_cards(apps, SimpleNamespace(connection=connection))
    enrage_rules.sync_caochun_enrage_and_cavalry(apps, SimpleNamespace(connection=connection))
    bridge_rules.sync_bridge_zhangfei_fury(apps, SimpleNamespace(connection=connection))
    assault_rules.sync_zhaoyun_dragon_assault(apps, SimpleNamespace(connection=connection))
    merged_rules.merge_bridge_roar(apps, SimpleNamespace(connection=connection))
    progression_rules.sync_zhanlong_progression(apps, SimpleNamespace(connection=connection))


@pytest.mark.django_db
def test_sync_is_repeatable_preserves_other_content_and_stores_images(
    settings, tmp_path, django_capture_on_commit_callbacks
):
    from django.core.cache import cache
    from django.core.files.storage import default_storage

    from gameplay.models import ItemTemplate, MissionTemplate
    from guests.models import GuestTemplate, Skill

    settings.MEDIA_ROOT = tmp_path
    unrelated = MissionTemplate.objects.create(key="zhanlong_unrelated", name="保留任务", daily_limit=7)
    hero = GuestTemplate.objects.create(key="zhanlong_existing_hero", name="保留英雄", base_attack=123)
    draw, _ = Skill.objects.update_or_create(
        key="draw_enemy_blades", defaults={"name": "已有引敌技能", "passive_config": {"preserve": True}}
    )
    cache.set("battle:guest_templates", [hero.key])
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(2):
            rules.sync_zhanlong_missions(apps, SimpleNamespace(connection=connection))
    assert cache.get("battle:guest_templates") is None
    assert MissionTemplate.objects.filter(key__in=rules.MISSION_DEFAULTS).count() == 4
    assert GuestTemplate.objects.filter(key__in=rules.ENEMY_DEFAULTS).count() == 8
    assert ItemTemplate.objects.filter(key__in=rules.ITEM_DEFAULTS).count() == 7
    for key, defaults in rules.ENEMY_DEFAULTS.items():
        enemy = GuestTemplate.objects.get(key=key)
        assert not enemy.recruitable
        assert enemy.base_attack == defaults["base_attack"]
        assert set(enemy.initial_skills.values_list("key", flat=True)) == set(rules.ENEMY_SKILLS[key])
        assert default_storage.exists(str(enemy.avatar))
    for key in rules.ITEM_DEFAULTS:
        assert default_storage.exists(str(ItemTemplate.objects.get(key=key).image))
    draw.refresh_from_db()
    assert draw.passive_config == {"preserve": True}
    unrelated.refresh_from_db()
    hero.refresh_from_db()
    assert unrelated.daily_limit == 7 and hero.base_attack == 123


@pytest.mark.django_db
@pytest.mark.parametrize("roll", [0.0, 0.999])
def test_real_mission_chests_supply_each_next_entry_and_independent_scroll(
    synced_chain, django_user_model, monkeypatch, roll
):
    from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
    from gameplay.services.inventory import use as inventory_use
    from gameplay.services.inventory.core import get_item_quantity
    from gameplay.services.manor.core import ensure_manor
    from gameplay.services.missions_impl.drops import award_mission_drops
    from gameplay.views.mission_helpers import build_entry_cost_list
    from tests.mission_reward_content_helpers import reward_item_keys

    manor = ensure_manor(django_user_model.objects.create_user(username="zhanlong_chain"))
    items = _catalog("item_templates.yaml", "items")
    # 同步四箱实际引用的既有奖励，避免依赖测试库预装配置。
    model_fields = {field.name for field in ItemTemplate._meta.fields} - {"id", "key", "image"}
    for defaults in {**rules.ITEM_DEFAULTS, **reward_rules.ITEM_DEFAULTS, **equipment_rules.ITEM_DEFAULTS}.values():
        payload = defaults.get("effect_payload", {})
        reward_keys = reward_item_keys(payload)
        reward_keys.update(
            row["item_key"] for entries in payload.get("blueprint_material_support", {}).values() for row in entries
        )
        for key in reward_keys:
            entry = items[key]
            ItemTemplate.objects.get_or_create(
                key=key,
                defaults={field: deepcopy(value) for field, value in entry.items() if field in model_fields},
            )
    monkeypatch.setattr(inventory_use.inventory_random, "random", lambda: roll)
    monkeypatch.setattr(inventory_use.inventory_random, "randint", lambda minimum, maximum: minimum)
    monkeypatch.setattr(inventory_use, "weighted_random_choice", lambda keys, weights, rng: keys[0])
    ordered_keys = list(rules.MISSION_DEFAULTS)
    for index, key in enumerate(ordered_keys):
        mission = MissionTemplate.objects.get(key=key)
        assert mission.mission_card_daily_limit == 5
        award_mission_drops(manor, mission.drop_table, "战龙演武胜利")
        chest = InventoryItem.objects.get(manor=manor, template__key="mission_chest_v3_" + key)
        inventory_use.use_inventory_item(chest, manor)
        assert not InventoryItem.objects.filter(pk=chest.pk).exists()
        if index < len(ordered_keys) - 1:
            next_mission = MissionTemplate.objects.get(key=ordered_keys[index + 1])
            templates = {row.key: row for row in ItemTemplate.objects.filter(key__in=next_mission.entry_cost)}
            _costs, can_afford = build_entry_cost_list(
                next_mission, templates, manor, get_item_quantity_func=get_item_quantity
            )
            assert can_afford
    assert InventoryItem.objects.filter(manor=manor, template__key="zhaoyun_guest_scroll").exists() == (roll == 0)


@pytest.mark.django_db
@pytest.mark.parametrize("mission_key", list(rules.MISSION_DEFAULTS))
def test_synced_bosses_execute_in_formal_engine_with_only_real_troops(synced_chain, mission_key):
    from battle.combatants_pkg import (
        assign_agility_based_priorities,
        build_guest_combatants,
        build_named_ai_guests,
        build_troop_combatants,
        clear_guest_template_cache,
    )
    from battle.simulation.battle_flow import simulate_battle
    from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels

    clear_guest_template_cache()
    mission = _catalog("mission_templates.yaml", "missions")[mission_key]
    tech = mission["enemy_technology"]
    enemy_guests = build_named_ai_guests(mission["enemy_guests"], level=tech["guest_level"], rng=Random(13))
    defenders = build_guest_combatants(enemy_guests, "defender", stat_bonuses=get_guest_stat_bonuses(tech))
    for enemy in defenders:
        expected_skills = bridge_rules.GUEST_SKILLS.get(enemy.template_key, rules.ENEMY_SKILLS[enemy.template_key])
        expected_skills = assault_rules.GUEST_SKILLS.get(enemy.template_key, expected_skills)
        expected_skills = merged_rules.GUEST_SKILLS.get(enemy.template_key, expected_skills)
        assert {skill["key"] for skill in enemy.skills} == set(expected_skills)
    defenders += build_troop_combatants(
        mission["enemy_troops"], "defender", tech_levels=resolve_enemy_tech_levels(tech)
    )
    assert sum(unit.initial_troop_strength for unit in defenders) == sum(mission["enemy_troops"].values())
    players = build_named_ai_guests(
        rules.MISSION_DEFAULTS["zhanlong_wuhu_shizhen"]["enemy_guests"], level=100, rng=Random(23)
    )
    attackers = build_guest_combatants(players, "attacker", stat_bonuses={"attack": 1, "defense": 1, "hp": 1})
    assign_agility_based_priorities(attackers, defenders)
    result = simulate_battle(attackers, defenders, Random(31), seed=31, travel_seconds=0, config={}, max_rounds=8)
    assert result.rounds
    assert all(unit.hp >= 0 for unit in attackers + defenders)
    if mission_key == "zhanlong_changban_duanqiao":
        dust = [event for row in result.rounds for event in row.get("events", []) if event.get("effect") == "疑兵扬尘"]
        assert dust == []


@pytest.mark.django_db
def test_direct_progression_token_migration_moves_tokens_out_of_chests(synced_chain):
    from gameplay.models import ItemTemplate, MissionTemplate

    progression_token_rules.apply_direct_progression_tokens(apps, SimpleNamespace(connection=connection))

    pairs = {
        "zhanlong_yanshan_shizi": "zhanlong_white_horse_token",
        "zhanlong_changban_tuwei": "zhanlong_changban_guard_token",
        "zhanlong_changban_duanqiao": "zhanlong_dangyang_valor_letter",
    }
    for mission_key, token_key in pairs.items():
        mission = MissionTemplate.objects.get(key=mission_key)
        assert mission.drop_table[token_key] == 1
        chest = ItemTemplate.objects.get(key="mission_chest_v3_" + mission_key)
        assert all(row["item_key"] != token_key for row in chest.effect_payload["item_rewards"])

    chest = ItemTemplate.objects.get(key="mission_chest_v3_zhanlong_yanshan_shizi")
    assert chest.effect_payload["reward_theme"] == "燕山识英雄：必得行军补给"
    assert chest.description == "燕山护民之行的任务宝箱，内有行军补给。"
