from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from core.game_data.item_catalog import load_item_templates_payload
from tests.mission_reward_content_helpers import assert_fixed_reward, assert_random_group, mission_reward_payload

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

BLUE_GEAR_KEYS = [
    "equip_hanyuejian",
    "equip_xuanbinggong",
    "equip_xingluoshan",
    "equip_xingshashouchuan",
    "equip_liuyunpei",
    "equip_guanxingdeng",
]
GREEN_SKILL_BOOK_KEYS = [
    "book_ice_curse",
    "book_thunder_control",
    "book_dragon_break_curse",
    "book_endless_chatter",
    "book_taiyi_wind",
    "book_steadfast_planning",
    "book_iron_wall_heart",
]
BLUE_SKILL_BOOK_KEYS = [
    "book_flower_rain",
    "book_soul_erode",
    "book_red_lotus_dance",
    "book_fatal_chain_sword",
    "book_tangseng_sermon",
    "book_thunder_nine_heavens",
]


def _load_yaml(path: Path) -> dict:
    if path.name == "item_templates.yaml":
        return load_item_templates_payload(path)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _items() -> dict[str, dict]:
    payload = _load_yaml(DATA_DIR / "item_templates.yaml")
    return {row["key"]: row for row in payload["items"]}


def _missions() -> dict[str, dict]:
    payload = _load_yaml(DATA_DIR / "mission_templates.yaml")
    return {row["key"]: row for row in payload["missions"]}


def _weighted_choices(keys: list[str]) -> list[dict[str, int | str]]:
    return [{"item_key": key, "weight": 1} for key in keys]


def test_mid_autumn_mission_contract():
    mission = _missions()["mid_autumn_moon_palace_trial"]

    assert mission["name"] == "广寒宫试炼"
    assert mission["difficulty"] == "intermediate"
    assert mission["available_weekdays"] == [2, 4, 6, 7]
    assert mission["daily_limit"] == 3
    assert mission["base_travel_time"] == 1200
    assert mission["battle_type"] == "task1"
    assert [guest["key"] for guest in mission["enemy_guests"]] == [
        "myth_moon_jade_rabbit",
        "myth_moon_wu_gang",
        "hist_xianqin_0413",
    ]
    assert mission["enemy_troops"] == {
        "quan_wang": 1020,
        "jian_hao": 1020,
        "divine_archer": 840,
    }
    assert mission["enemy_technology"] == {
        "level": 8,
        "guest_level": 87,
        "guest_bonus": 0.41,
    }
    assert mission["drop_table"]["silver"] == 40000
    payload = mission_reward_payload(mission)
    assert_fixed_reward(payload, "mid_autumn_mooncake", 1)
    for chance, quantity in ((0.55, 1), (0.25, 2), (0.08, 4), (0.015, 10)):
        assert_random_group(payload, chance, quantity, {"mid_autumn_mooncake": 1})
    for key, chance in (
        ("jade_rabbit_summon_scroll", 0.1),
        ("wu_gang_summon_scroll", 0.08),
        ("chang_e_summon_scroll", 0.05),
    ):
        assert_random_group(payload, chance, 1, {key: 1})


def test_mid_autumn_mooncake_contract():
    mooncake = _items()["mid_autumn_mooncake"]

    assert mooncake["name"] == "月饼"
    assert mooncake["effect_type"] == "loot_box"
    assert mooncake["rarity"] == "green"
    assert mooncake["tradeable"] is True
    assert mooncake["is_usable"] is True
    assert mooncake["image"] == "yuebing.png"
    payload = mooncake["effect_payload"]
    assert payload["resources"] == {"grain": 2000}
    assert payload["silver_min"] == 8000
    assert payload["silver_max"] == 15000
    assert payload["item_rewards"] == [
        {"item_key": "zhixuesan", "min_quantity": 2, "max_quantity": 5},
        {"item_key": "buxuedan", "min_quantity": 1, "max_quantity": 3},
        {"item_key": "experience_fruit", "min_quantity": 3, "max_quantity": 8},
    ]
    assert payload["random_item_groups"] == [
        {
            "chance": 0.60,
            "min_quantity": 1,
            "max_quantity": 2,
            "choices": _weighted_choices(["baicaodan"]),
        },
        {
            "chance": 0.40,
            "min_quantity": 1,
            "max_quantity": 2,
            "choices": _weighted_choices(["experience_peach"]),
        },
        {
            "chance": 0.25,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(["fangdajing"]),
        },
        {
            "chance": 0.25,
            "min_quantity": 1,
            "max_quantity": 2,
            "choices": _weighted_choices(["haorenka"]),
        },
        {
            "chance": 0.08,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(["experience_pineapple"]),
        },
        {
            "chance": 0.0125,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(["mission_card"]),
        },
        {
            "chance": 0.04,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(GREEN_SKILL_BOOK_KEYS),
        },
        {
            "chance": 0.05,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(BLUE_GEAR_KEYS),
        },
        {
            "chance": 0.02,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(BLUE_SKILL_BOOK_KEYS),
        },
        {
            "chance": 0.01,
            "min_quantity": 1,
            "max_quantity": 1,
            "choices": _weighted_choices(["experience_watermelon"]),
        },
    ]


@pytest.mark.parametrize(
    ("key", "name", "rarity", "cost", "guest_key", "image"),
    [
        (
            "jade_rabbit_summon_scroll",
            "玉兔召唤卷轴",
            "green",
            5,
            "myth_moon_jade_rabbit",
            "mawencai_guest_scroll.png",
        ),
        (
            "wu_gang_summon_scroll",
            "吴刚召唤卷轴",
            "blue",
            60,
            "myth_moon_wu_gang",
            "liangshanbo_guest_scroll.png",
        ),
        (
            "chang_e_summon_scroll",
            "嫦娥召唤卷轴",
            "purple",
            120,
            "hist_xianqin_0413",
            "zhuyingtai_guest_scroll.png",
        ),
    ],
)
def test_mid_autumn_scroll_contract(key, name, rarity, cost, guest_key, image):
    scroll = _items()[key]

    assert scroll["name"] == name
    assert scroll["effect_type"] == "tool"
    assert scroll["rarity"] == rarity
    assert scroll["tradeable"] is True
    assert scroll["is_usable"] is True
    assert scroll["image"] == image
    assert scroll["effect_payload"] == {
        "action": "summon_guest",
        "required_items": {"mid_autumn_mooncake": cost},
        "exclusive_template_keys": [guest_key],
        "choices": [{"template_key": guest_key, "weight": 100}],
    }


@pytest.mark.django_db
def test_migration_0337_updates_mid_autumn_scroll_chances_idempotently_and_reversibly():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from gameplay.models import ItemTemplate

    migration_0337 = import_module("gameplay.migrations.0337_mid_autumn_scroll_drop_rates")
    chest, _ = ItemTemplate.objects.update_or_create(
        key=migration_0337.CHEST_KEY,
        defaults={
            "name": "广寒宫试炼宝箱",
            "effect_type": ItemTemplate.EffectType.LOOT_BOX,
            "is_usable": True,
            "effect_payload": {
                "mission_reward_version": 1,
                "item_rewards": [],
                "random_item_groups": [
                    {
                        "label": label,
                        "chance": chance,
                        "min_quantity": 1,
                        "max_quantity": 1,
                        "choices": [{"item_key": label, "weight": 1}],
                    }
                    for label, chance in migration_0337.PREV_SCROLL_CHANCES.items()
                ],
            },
        },
    )
    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0337.apply_mid_autumn_scroll_drop_rates(apps, schema)

    chest.refresh_from_db()
    applied = {g["label"]: g["chance"] for g in chest.effect_payload["random_item_groups"]}
    assert applied == migration_0337.NEW_SCROLL_CHANCES

    migration_0337.revert_mid_autumn_scroll_drop_rates(apps, schema)
    chest.refresh_from_db()
    reverted = {g["label"]: g["chance"] for g in chest.effect_payload["random_item_groups"]}
    assert reverted == migration_0337.PREV_SCROLL_CHANCES
