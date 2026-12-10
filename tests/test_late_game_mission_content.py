from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from core.game_data.item_catalog import load_item_templates_payload
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group_contract,
    mission_reward_payload,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

GUANDU_GEAR_WEIGHTS = {
    "equip_diwangkui": 1,
    "equip_shangshanfaeling": 1,
    "equip_heshibi": 1,
}

GUANDU_PURPLE_GEAR_KEYS = {
    "equip_jueying",
    "equip_zhaohuangfeidian",
    "equip_xuanjiazhanju",
    "equip_pojunkui",
}

FENGSHEN_PURPLE_POOL_KEYS = {
    "equip_hunyuansan",
    "equip_xuanwuyufu",
    "equip_zhurixue",
    "equip_xuanmingdeng",
    "equip_zijinhulu",
}

FENGSHEN_ORANGE_POOL_KEYS = {
    "equip_zhuxianjian",
    "equip_fengshenbang",
    "equip_shanheshejitu",
    "equip_qiankunshengong",
    "equip_changshengjian",
    "equip_hundunlongpao",
}

FENGSHEN_EQUIPMENT_BOX_GEAR_KEYS = {
    "equip_hunyuansan",
    "equip_xuanmingdeng",
    "equip_zijinhulu",
    "equip_tianyinguqin",
    "equip_qixingjian",
    "equip_guiyuanzhu",
    "equip_xuanwuyufu",
    "equip_zhurixue",
}

HULAO_SCROLL_TARGETS = {
    "lvbu_guest_scroll": "hist_sljnbc_0013",
    "diaochan_guest_scroll": "hist_sljnbc_0425",
}

HULAO_SCROLL_RARITIES = {
    "lvbu_guest_scroll": "orange",
    "diaochan_guest_scroll": "purple",
}

HULAO_SCROLL_DROP_RATES = {
    "lvbu_guest_scroll": 0.05,
    "diaochan_guest_scroll": 0.02,
}


def _load_yaml(path: Path) -> dict:
    if path.name == "item_templates.yaml":
        return load_item_templates_payload(path)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _items() -> dict[str, dict]:
    return {row["key"]: row for row in _load_yaml(DATA_DIR / "item_templates.yaml")["items"]}


def _missions() -> dict[str, dict]:
    return {row["key"]: row for row in _load_yaml(DATA_DIR / "mission_templates.yaml")["missions"]}


def _guest_keys() -> set[str]:
    keys: set[str] = set()
    for path in sorted((DATA_DIR / "guests").glob("*.yaml")):
        payload = _load_yaml(path)
        for entries in (payload.get("heroes") or {}).values():
            keys.update(entry["key"] for entry in entries)
    return keys


def _special_heroes() -> dict[str, dict]:
    payload = _load_yaml(DATA_DIR / "guests" / "special.yaml")
    return {entry["key"]: entry for entries in (payload.get("heroes") or {}).values() for entry in entries}


def test_guandu_is_a_single_yuanshao_endgame_boss_with_orange_gear_drops():
    mission = _missions()["guandu_zhizhan"]
    items = _items()

    assert mission["difficulty"] == "advanced"
    assert mission["daily_limit"] == 1
    assert mission["base_travel_time"] == 1200
    assert mission["enemy_guests"] == [{"key": "task_guandu_yuanshao", "label": "袁绍"}]
    assert mission["enemy_technology"] == {
        "level": 10,
        "guest_level": 100,
        "guest_bonus": 0.68,
        "guest_skills": ["stratagem_burst"],
    }

    payload = mission_reward_payload(mission, items)
    assert all(items[key]["rarity"] == "orange" for key in GUANDU_GEAR_WEIGHTS)
    assert_random_group_contract(payload, GUANDU_GEAR_WEIGHTS, quantity=1)
    assert all(items[key]["rarity"] == "purple" for key in GUANDU_PURPLE_GEAR_KEYS)
    assert_random_group_contract(payload, dict.fromkeys(GUANDU_PURPLE_GEAR_KEYS, 1), quantity=1)
    assert_fixed_reward(payload, "guandu_emperor_fragment", 1)


def test_fengbang_drops_a_random_fengshen_equipment_box():
    missions = _missions()
    mission = missions["fengbang_tianmen"]
    items = _items()
    box = items["fengshen_equipment_box"]
    payload = mission_reward_payload(mission, items)

    # 封榜天门已清退重复紫宝（保留在十二仙印 0.24），改为易筋经、春秋币与少量锻材，橙装 0.06 不变
    assert not FENGSHEN_PURPLE_POOL_KEYS.intersection(
        {choice["item_key"] for group in payload["random_item_groups"] for choice in group["choices"]}
    )
    assert_random_group_contract(
        mission_reward_payload(missions["shier_xianyin"], items),
        dict.fromkeys(FENGSHEN_PURPLE_POOL_KEYS, 1),
        quantity=1,
    )
    assert_random_group_contract(payload, {"yijinjing": 1}, quantity=1)
    assert_random_group_contract(payload, {"chunqiu_coin": 1}, quantity=1)
    assert_random_group_contract(payload, {"xisuidan": 1}, quantity=1)
    assert_random_group_contract(payload, dict.fromkeys(FENGSHEN_ORANGE_POOL_KEYS, 1), quantity=1)
    assert box["effect_type"] == "loot_box"
    assert box["rarity"] == "purple"
    assert box["is_usable"] is True
    assert box["effect_payload"]["gear_chance"] == 1.0
    assert {choice["item_key"] for choice in box["effect_payload"]["gear_choices"]} == FENGSHEN_EQUIPMENT_BOX_GEAR_KEYS
    assert {choice["weight"] for choice in box["effect_payload"]["gear_choices"]} == {1}
    assert (DATA_DIR / "images" / "items" / box["image"]).is_file()


def test_baimenlou_has_direct_recruitment_scrolls():
    mission = _missions()["baimenlou_mingyun_jueze"]
    items = _items()
    guest_keys = _guest_keys()

    assert mission["difficulty"] == "advanced"
    assert mission["daily_limit"] == 1
    assert mission["name"] == "飞将浮沉录：白门楼命运抉择"

    for scroll_key, guest_key in HULAO_SCROLL_TARGETS.items():
        scroll = items[scroll_key]
        assert guest_key in guest_keys
        assert_random_group_contract(mission_reward_payload(mission, items), {scroll_key: 1}, quantity=1)
        assert scroll["effect_type"] == "tool"
        assert scroll["rarity"] == HULAO_SCROLL_RARITIES[scroll_key]
        assert scroll["is_usable"] is True
        assert "白门楼" in scroll["description"]
        assert "虎牢关" not in scroll["description"]
        assert scroll["effect_payload"] == {
            "action": "summon_guest",
            "exclusive_template_keys": [guest_key],
            "choices": [{"template_key": guest_key, "weight": 100}],
        }

    guest_roster = _load_yaml(DATA_DIR / "guests" / "history_sljnbc_01.yaml")["heroes"]
    lvbu = next(entry for entry in guest_roster["orange"] if entry["key"] == "hist_sljnbc_0013")
    assert lvbu["recruitable"] is False
    assert lvbu["is_world_unique"] is True
    assert lvbu["growth_range"] == [14, 14]


def test_baimenlou_drops_the_super_guest_disguise_card():
    mission = _missions()["baimenlou_mingyun_jueze"]
    disguise_card = _items()["super_guest_disguise_card"]

    assert_random_group_contract(mission_reward_payload(mission), {"super_guest_disguise_card": 1}, quantity=1)
    assert disguise_card["effect_type"] == "tool"
    assert disguise_card["rarity"] == "orange"
    assert disguise_card["is_usable"] is True
    assert disguise_card["effect_payload"] == {
        "action": "disguise_guest",
        "avatar_override": "lvbu_monkey",
        "hp": 800,
        "force": 20,
        "agility": 20,
    }


def test_single_bosses_use_task_only_orange_hp_profiles():
    heroes = _special_heroes()

    assert heroes["task_guandu_yuanshao"]["recruitable"] is False
    assert heroes["task_guandu_yuanshao"]["custom_stats"] == {
        "force": 322,
        "intellect": 328,
        "defense": 408,
        "agility": 238,
        "luck": 188,
        "base_hp": 7200,
    }
    assert heroes["task_hulao_lvbu"]["recruitable"] is False
    assert heroes["task_hulao_lvbu"]["custom_stats"] == {
        "force": 468,
        "intellect": 128,
        "defense": 388,
        "agility": 348,
        "luck": 158,
        "base_hp": 160000,
    }


@pytest.mark.django_db
def test_0289_high_difficulty_mission_rebalance_syncs_and_reverts_idempotently():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import MissionTemplate
    from guests.models import GuestTemplate
    from guilds.models import GuildMissionTemplate

    migration_289 = import_module("gameplay.migrations.0289_high_difficulty_mission_rebalance")

    boss, _ = GuestTemplate.objects.update_or_create(
        key="task_hulao_lvbu",
        defaults={"name": "吕布", "base_hp": 7600, "recruitable": False},
    )
    mission, _ = MissionTemplate.objects.update_or_create(
        key="baimenlou_mingyun_jueze",
        defaults={
            "name": "白门楼",
            "enemy_troops": {"dao_sheng": 1800},
            "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.8},
        },
    )
    guild_mission, _ = GuildMissionTemplate.objects.update_or_create(
        key="guild_blackwind_assault",
        defaults={
            "name": "黑风关总攻",
            "enemy_troops": {"qiang_wang": 1700},
            "enemy_technology": {"level": 12, "guest_level": 108, "guest_bonus": 0.96},
        },
    )

    for _ in range(2):
        migration_289.apply_high_difficulty_mission_rebalance(apps, SimpleNamespace(connection=connection))

    boss.refresh_from_db()
    mission.refresh_from_db()
    guild_mission.refresh_from_db()
    assert boss.base_hp == 160000
    assert mission.enemy_technology == {"level": 10, "guest_level": 100, "guest_bonus": 0.75}
    assert mission.enemy_troops == migration_289.MISSION_UPDATES["baimenlou_mingyun_jueze"]["enemy_troops"]
    assert guild_mission.enemy_technology == {"level": 10, "guest_level": 96, "guest_bonus": 0.50}
    assert guild_mission.enemy_troops == migration_289.GUILD_MISSION_UPDATES["guild_blackwind_assault"]["enemy_troops"]

    migration_289.revert_high_difficulty_mission_rebalance(apps, SimpleNamespace(connection=connection))
    boss.refresh_from_db()
    mission.refresh_from_db()
    guild_mission.refresh_from_db()
    assert boss.base_hp == 7600
    assert mission.enemy_technology == {"level": 10, "guest_level": 100, "guest_bonus": 0.8}
    assert guild_mission.enemy_technology == {"level": 12, "guest_level": 108, "guest_bonus": 0.96}
