"""增量战斗配置与当前 YAML 一致，更新模板不改玩家资产或画像。"""

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from gameplay.models import MissionTemplate
from guests.models import Guest, GuestTemplate, WorldUniqueGuest

rules = import_module("gameplay.migrations.0227_zhanlong_current_combat_profiles")
base = import_module("gameplay.migrations.0220_zhanlong_quest_chain")
exchange = import_module("gameplay.migrations.0221_chiyou_rewards_and_unique_guests")
card_rules = import_module("gameplay.migrations.0231_zhanlong_mission_cards")
enrage_rules = import_module("gameplay.migrations.0232_caochun_enrage_and_cavalry")
bridge_rules = import_module("gameplay.migrations.0233_bridge_zhangfei_fury")
assault_rules = import_module("gameplay.migrations.0234_zhaoyun_dragon_assault")
progression_rules = import_module("gameplay.migrations.0240_zhanlong_progressive_difficulty")
copy_rules = import_module("gameplay.migrations.0242_player_facing_mission_item_copy")
direct_token_rules = import_module("gameplay.migrations.0273_direct_mission_progression_tokens")
travel_time_rules = import_module("gameplay.migrations.0324_adjust_mission_base_travel_time")
boss_hp_rebalance = import_module("gameplay.migrations.0283_boss_hp_callback")
mission_rebalance_289 = import_module("gameplay.migrations.0289_high_difficulty_mission_rebalance")
mission_rebalance_299 = import_module("gameplay.migrations.0299_rebalance_mission_difficulty_curve")
mission_rebalance_310 = import_module("gameplay.migrations.0310_rebalance_mission_counter_troops")
mission_rebalance_314 = import_module("gameplay.migrations.0314_rebalance_endgame_mission_difficulty")
DATA = Path(__file__).resolve().parents[1] / "data"
STAT_FIELDS = {
    "force": "base_attack",
    "intellect": "base_intellect",
    "defense": "base_defense",
    "agility": "base_agility",
    "luck": "base_luck",
    "base_hp": "base_hp",
}


def test_final_migration_profiles_match_all_four_missions_and_ten_guest_templates():
    missions = {row["key"]: row for row in yaml.safe_load((DATA / "mission_templates.yaml").read_text())["missions"]}
    for key, defaults in base.MISSION_DEFAULTS.items():
        final = {**defaults, **rules.MISSION_UPDATES.get(key, {}), **card_rules.MISSION_UPDATES.get(key, {})}
        final.update(enrage_rules.MISSION_UPDATES.get(key, {}))
        final.update(bridge_rules.MISSION_UPDATES.get(key, {}))
        final.update(assault_rules.MISSION_UPDATES.get(key, {}))
        final.update(progression_rules.MISSION_UPDATES.get(key, {}))
        final.update(copy_rules.MISSION_UPDATES.get(key, {}))
        if key in direct_token_rules.PROGRESSION_DROPS:
            final["drop_table"] = {**final["drop_table"], direct_token_rules.PROGRESSION_DROPS[key]: 1}
        final["base_travel_time"] = travel_time_rules.OFFENSE_MISSION_BASE_TRAVEL_TIME
        final.update(mission_rebalance_289.MISSION_UPDATES.get(key, {}))
        final.update(mission_rebalance_299.MISSION_UPDATES.get(key, {}))
        final.update(mission_rebalance_310.MISSION_UPDATES.get(key, {}))
        final.update(mission_rebalance_314.MISSION_UPDATES.get(key, {}))
        reward_rebalance_overrides = {
            "zhanlong_yanshan_shizi": (110000, 2),
            "zhanlong_changban_tuwei": (130000, 2),
            "zhanlong_changban_duanqiao": (150000, 2),
            "zhanlong_wuhu_shizhen": (180000, 1),
        }
        if key in reward_rebalance_overrides:
            new_silver, new_card_limit = reward_rebalance_overrides[key]
            final["mission_card_daily_limit"] = new_card_limit
            final["drop_table"] = {**final["drop_table"], "silver": new_silver}
        assert {field: missions[key].get(field) for field in final} == final
    all_defaults = {**base.ENEMY_DEFAULTS, **exchange.GUEST_DEFAULTS}
    changed = {}
    for filename in ("zhanlong.yaml", "chiyou_exchange.yaml"):
        data = yaml.safe_load((DATA / "guests" / filename).read_text())["heroes"]
        for roster in data.values():
            for hero in roster:
                defaults = all_defaults[hero["key"]]
                delta = {
                    STAT_FIELDS[stat]: value
                    for stat, value in hero["custom_stats"].items()
                    if defaults[STAT_FIELDS[stat]] != value
                }
                if delta:
                    changed[hero["key"]] = delta
                final = {**defaults, **rules.GUEST_UPDATES.get(hero["key"], {})}
                final.update(bridge_rules.GUEST_UPDATES.get(hero["key"], {}))
                final.update(progression_rules.GUEST_UPDATES.get(hero["key"], {}))
                if hero["key"] in boss_hp_rebalance.BOSS_BASE_HP_UPDATES:
                    final["base_hp"] = boss_hp_rebalance.BOSS_BASE_HP_UPDATES[hero["key"]][1]
                if hero["key"] in mission_rebalance_289.BOSS_BASE_HP_UPDATES:
                    final["base_hp"] = mission_rebalance_289.BOSS_BASE_HP_UPDATES[hero["key"]][1]
                assert {stat: final[field] for stat, field in STAT_FIELDS.items()} == hero["custom_stats"]
    final_updates = {key: dict(value) for key, value in rules.GUEST_UPDATES.items()}
    for key, updates in bridge_rules.GUEST_UPDATES.items():
        final_updates.setdefault(key, {}).update(updates)
    for key, updates in progression_rules.GUEST_UPDATES.items():
        final_updates.setdefault(key, {}).update(updates)
    for key, (_old_hp, new_hp) in boss_hp_rebalance.BOSS_BASE_HP_UPDATES.items():
        if key in all_defaults:
            final_updates.setdefault(key, {})["base_hp"] = new_hp
    for key, (_old_hp, new_hp) in mission_rebalance_289.BOSS_BASE_HP_UPDATES.items():
        if key in all_defaults:
            final_updates.setdefault(key, {})["base_hp"] = new_hp
    final_updates = {
        key: {field: value for field, value in updates.items() if all_defaults[key][field] != value}
        for key, updates in final_updates.items()
    }
    final_updates = {key: updates for key, updates in final_updates.items() if updates}
    assert final_updates == changed


@pytest.mark.django_db
def test_profile_sync_is_repeatable_and_only_updates_explicit_template_fields(manor_factory):
    manor, _ = manor_factory(username="current_zhanlong_profiles")
    for key, updates in rules.GUEST_UPDATES.items():
        GuestTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": key,
                "avatar": "guests/keep_portrait.webp",
                "base_attack": 41,
                "is_world_unique": key.startswith("hero_"),
            },
        )
    for key in rules.MISSION_UPDATES:
        MissionTemplate.objects.update_or_create(key=key, defaults={"name": key, "enemy_troops": {"qiang_wang": 1}})
    template = GuestTemplate.objects.get(key="hero_yang_zheng_purple")
    guest = Guest.objects.create(manor=manor, template=template, luck=12, current_hp=321)
    state, _ = WorldUniqueGuest.objects.update_or_create(
        template=template, defaults={"status": "serving", "owner_guest": guest, "owner_manor": manor, "version": 7}
    )
    guest_before = Guest.objects.filter(pk=guest.pk).values().get()
    state_before = WorldUniqueGuest.objects.filter(pk=state.pk).values().get()
    before = {row["key"]: row for row in GuestTemplate.objects.filter(key__in=rules.GUEST_UPDATES).values()}
    for _ in range(2):
        rules.sync_current_combat_profiles(apps, SimpleNamespace(connection=connection))
    for row in GuestTemplate.objects.filter(key__in=rules.GUEST_UPDATES).values():
        assert row == {**before[row["key"]], **rules.GUEST_UPDATES[row["key"]]}
    for mission in MissionTemplate.objects.filter(key__in=rules.MISSION_UPDATES):
        assert mission.enemy_troops == rules.MISSION_UPDATES[mission.key]["enemy_troops"]
    assert Guest.objects.filter(pk=guest.pk).values().get() == guest_before
    assert WorldUniqueGuest.objects.filter(pk=state.pk).values().get() == state_before
