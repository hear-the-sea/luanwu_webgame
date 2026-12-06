from __future__ import annotations

from pathlib import Path

import yaml

from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group,
    mission_reward_payload,
    reward_item_keys,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
JUNIOR_ORDER = [
    "jingyanggang",
    "huashan_lunjian",
    "fugui_shanzhuang",
    "wulongshan",
    "wagangzhai",
    "biwu_zhaoqin",
    "jiguanshou_chuxian",
    "taozi_fenban",
]
EQUIPMENT_POOLS = {
    "jingyanggang": (
        "jingyang_equipment_pool",
        0.40,
        [
            "equip_caomao",
            "equip_suoyi",
            "equip_caoxie",
            "equip_tiejian",
            "equip_hupixue",
            "equip_chibiao",
            "equip_taxuema",
            "equip_qingcongma",
        ],
    ),
    "huashan_lunjian": (
        "huashan_equipment_pool",
        0.40,
        [
            "equip_xiaomaolv",
            "equip_cubujia",
            "equip_zhubiankui",
            "equip_mabuxue",
            "equip_changbian",
            "equip_qingtengguan",
            "equip_qingzhujia",
            "equip_zhuyelu",
        ],
    ),
    "fugui_shanzhuang": (
        "fugui_equipment_pool",
        0.38,
        [
            "equip_fudai",
            "equip_luopan",
            "equip_qingtongsuanchou",
            "equip_yupei",
            "equip_zhujian",
            "equip_moyuyan",
            "equip_tongjing",
            "equip_taomujian",
        ],
    ),
    "wulongshan": (
        "wulong_equipment_pool",
        0.40,
        [
            "equip_huwenkui",
            "equip_yanlingmao",
            "equip_baoutoukui",
            "equip_tiegugun",
            "equip_shushengzhesan",
            "equip_youxiaxue",
            "equip_tayunxue",
            "equip_mengguma",
        ],
    ),
    "wagangzhai": (
        "wagang_equipment_pool",
        0.40,
        [
            "equip_shanwenjia",
            "equip_tiexianjia",
            "equip_suozijia",
            "equip_xuantiejia",
            "equip_pofengji",
            "equip_tongshanchui",
            "equip_xiliangma",
            "equip_qingzongma",
        ],
    ),
    "biwu_zhaoqin": (
        "biwu_equipment_pool",
        0.40,
        [
            "equip_yemantoukie",
            "equip_yemankandao",
            "equip_jifengxue",
            "equip_nichangyuyi",
            "equip_nichangwuxie",
            "equip_hushenfu",
            "equip_taomupai",
            "equip_tanmunianzhu",
            "equip_tiehufu",
            "equip_yiqiyaopai",
        ],
    ),
    "jiguanshou_chuxian": (
        "机关入门",
        0.30,
        {
            "blueprint_tongchanjiguan": 4,
            "blueprint_xiaoxingjiguanshu": 4,
            "blueprint_jixiemao": 2,
        },
    ),
}


def _missions() -> dict[str, dict]:
    payload = yaml.safe_load((DATA_DIR / "mission_templates.yaml").read_text(encoding="utf-8"))
    return {row["key"]: row for row in payload["missions"]}


def test_junior_missions_follow_the_validated_progression_order_and_entry_difficulty():
    missions = _missions()

    assert [
        key
        for key, _mission in sorted(
            ((key, missions[key]) for key in JUNIOR_ORDER),
            key=lambda row: row[1]["display_order"],
        )
    ] == JUNIOR_ORDER
    assert missions["jingyanggang"]["enemy_technology"]["guest_level"] == 8
    assert missions["huashan_lunjian"]["enemy_technology"] == {
        "level": 2,
        "guest_level": 20,
        "guest_bonus": 0.08,
    }
    assert [row["key"] for row in missions["huashan_lunjian"]["enemy_guests"]] == [
        "task_huashan_jianwang",
        "task_huashan_jianjing",
        "task_huashan_audience_a",
    ]


def test_junior_mission_rewards_use_one_equipment_pick_per_pool():
    missions = _missions()

    for mission_key, (_pool_key, chance, choices) in EQUIPMENT_POOLS.items():
        payload = mission_reward_payload(missions[mission_key])
        assert_random_group(payload, chance, 1, choices if isinstance(choices, dict) else dict.fromkeys(choices, 1))


def test_junior_mission_fixed_rewards_and_attempt_limits_match_balance_budget():
    missions = _missions()
    expected = {
        "jingyanggang": (8000, 3, 3),
        "huashan_lunjian": (9000, 3, 3),
        "fugui_shanzhuang": (14000, 3, 3),
        "wulongshan": (16000, 3, 3),
        "wagangzhai": (20000, 3, 3),
        "biwu_zhaoqin": (20000, 3, 3),
        "jiguanshou_chuxian": (22000, 2, 1),
        "taozi_fenban": (0, 1, 0),
    }

    for mission_key, (silver, daily_limit, card_limit) in expected.items():
        mission = missions[mission_key]
        assert mission["drop_table"].get("silver", 0) == silver
        assert mission["daily_limit"] == daily_limit
        assert mission.get("mission_card_daily_limit", 5) == card_limit


def test_peaches_are_concentrated_in_the_daily_peach_mission_and_biwu_blueprint_is_five_percent():
    missions = _missions()

    for mission_key in JUNIOR_ORDER[:-1]:
        assert "experience_peach" not in reward_item_keys(mission_reward_payload(missions[mission_key]))
    assert_fixed_reward(mission_reward_payload(missions["taozi_fenban"]), "experience_peach", 15)
    assert not any(
        key.startswith("equip_") for key in reward_item_keys(mission_reward_payload(missions["taozi_fenban"]))
    )
    assert "blueprint_jiguanxiong" not in reward_item_keys(mission_reward_payload(missions["biwu_zhaoqin"]))
    assert "blueprint_jiguanxiong" in reward_item_keys(mission_reward_payload(missions["sishui_huaxiong_chengwei"]))


def test_jiguan_chuniao_has_a_separate_target_blueprint_without_duplicate_extra_pool_entries():
    payload = mission_reward_payload(_missions()["jiguan_chuniao"])
    main_key = "blueprint_jiguanchuniao"
    assert_random_group(payload, 0.14, 1, {main_key: 1})
    extra_keys = {"blueprint_jixiemao", "blueprint_kuileimuren", "blueprint_qingji"}
    assert_random_group(payload, 0.14, 1, dict.fromkeys(extra_keys, 1))
    assert main_key not in {row["item_key"] for row in payload["item_rewards"]}
    assert (
        sum(choice["item_key"] == main_key for group in payload["random_item_groups"] for choice in group["choices"])
        == 1
    )
    recipes = yaml.safe_load((DATA_DIR / "forge_blueprints.yaml").read_text(encoding="utf-8"))["recipes"]
    recipe_costs = {row["blueprint_key"]: row["costs"] for row in recipes}
    assert set(payload["blueprint_material_support"]) == extra_keys | {main_key}
    for key, rewards in payload["blueprint_material_support"].items():
        assert {row["item_key"]: row["min_quantity"] for row in rewards} == {
            material: cost // 2 for material, cost in recipe_costs[key].items() if cost // 2 > 0
        }
        assert all(row["min_quantity"] == row["max_quantity"] for row in rewards)
