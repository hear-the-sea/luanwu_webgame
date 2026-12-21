from __future__ import annotations

import pytest
import yaml
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from battle.management.commands.load_troop_templates import Command, _load_avatar_for_troop
from battle.models import TroopTemplate
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import BuildingType, MissionTemplate
from guests.models import GuestTemplate
from guilds.models import GuildMissionTemplate
from guilds.services.personal_missions import PERSONAL_GUILD_MISSION_KEYS
from tests.mission_reward_content_helpers import (
    assert_fixed_reward,
    assert_random_group,
    assert_random_group_contract,
    mission_reward_payload,
    reward_item_keys,
)


def _enemy_guest_key(entry):
    if isinstance(entry, str):
        return entry
    return entry.get("template_key") or entry.get("key") or ""


def _enemy_guest_keys(entries):
    return [_enemy_guest_key(entry) for entry in entries]


def _load_blueprint_sources_by_result() -> dict[str, str]:
    payload_path = settings.BASE_DIR / "data" / "forge_blueprints.yaml"
    payload = yaml.safe_load(payload_path.read_text(encoding="utf-8"))
    recipes = payload.get("recipes") or []
    return {
        str(recipe["result_item_key"]): str(recipe["blueprint_key"])
        for recipe in recipes
        if isinstance(recipe, dict) and recipe.get("result_item_key") and recipe.get("blueprint_key")
    }


def _expected_mission_source_keys(equipment_keys: set[str]) -> set[str]:
    blueprint_by_result = _load_blueprint_sources_by_result()
    return {blueprint_by_result.get(equipment_key, equipment_key) for equipment_key in equipment_keys}


@pytest.mark.django_db
def test_load_building_templates_command_tolerates_invalid_numbers(tmp_path):
    payload_path = tmp_path / "building_templates.yaml"
    payload_path.write_text(
        """
buildings:
  - key: cmd_building_bad_numbers
    name: 脏数据建筑
    resource_type: silver
    base_rate_per_hour: bad
    rate_growth: bad
    rate_curve: bad
    base_upgrade_time: bad
    time_growth: bad
    cost_growth: bad
    base_cost: bad
  - not_a_mapping
""",
        encoding="utf-8",
    )

    call_command("load_building_templates", file=str(payload_path), verbosity=0)

    building = BuildingType.objects.get(key="cmd_building_bad_numbers")
    assert building.base_rate_per_hour == 0
    assert building.rate_growth == 0.0
    assert building.rate_curve == 1.0
    assert building.base_upgrade_time == 60
    assert building.time_growth == 1.25
    assert building.cost_growth == 1.35
    assert building.base_cost == {}


@pytest.mark.django_db
def test_load_mission_templates_command_tolerates_invalid_numbers(tmp_path):
    payload_path = tmp_path / "mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_mission_bad_numbers
    name: 脏数据任务
    is_defense: "true"
    guest_only: "false"
    enemy_guests: bad
    enemy_troops: []
    enemy_technology: []
    drop_table: []
    probability_drop_table: []
    base_travel_time: bad
    daily_limit: 0
    mission_card_daily_limit: -1
""",
        encoding="utf-8",
    )

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    mission = MissionTemplate.objects.get(key="cmd_mission_bad_numbers")
    assert mission.is_defense is True
    assert mission.guest_only is False
    assert mission.enemy_guests == []
    assert mission.enemy_troops == {}
    assert mission.enemy_technology == {}
    assert mission.drop_table == {}
    assert mission.probability_drop_table == {}
    assert mission.display_order == 1000
    assert mission.base_travel_time == 1800
    assert mission.daily_limit == 3
    assert mission.mission_card_daily_limit == 5


@pytest.mark.django_db
def test_load_mission_templates_command_imports_entry_cost(tmp_path):
    payload_path = tmp_path / "mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_mission_entry_cost
    name: 入场消耗任务
    entry_cost:
      wanyin_flag_fragment: 1
      yuxu_broken_seal: 2
""",
        encoding="utf-8",
    )

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    mission = MissionTemplate.objects.get(key="cmd_mission_entry_cost")
    assert mission.entry_cost == {"wanyin_flag_fragment": 1, "yuxu_broken_seal": 2}


@pytest.mark.django_db
def test_load_mission_templates_command_imports_available_weekdays(tmp_path):
    payload_path = tmp_path / "mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_mission_weekdays
    name: 星期开放任务
    available_weekdays:
      - 5
      - 1
      - 7
      - 5
""",
        encoding="utf-8",
    )

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    mission = MissionTemplate.objects.get(key="cmd_mission_weekdays")
    assert mission.available_weekdays == [1, 5, 7]


@pytest.mark.django_db
def test_load_mission_templates_command_imports_display_order(tmp_path):
    payload_path = tmp_path / "mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_mission_display_order
    name: 手动排序任务
    display_order: 17
""",
        encoding="utf-8",
    )

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    mission = MissionTemplate.objects.get(key="cmd_mission_display_order")
    assert mission.display_order == 17


@pytest.mark.django_db
def test_load_mission_templates_command_imports_per_mission_card_limits(tmp_path):
    payload_path = tmp_path / "mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_mission_cards_disabled
    name: 禁用任务卡
    mission_card_daily_limit: 0
  - key: cmd_mission_cards_one
    name: 单张任务卡
    mission_card_daily_limit: 1
""",
        encoding="utf-8",
    )

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    assert MissionTemplate.objects.get(key="cmd_mission_cards_disabled").mission_card_daily_limit == 0
    assert MissionTemplate.objects.get(key="cmd_mission_cards_one").mission_card_daily_limit == 1


@pytest.mark.django_db
def test_default_mission_templates_define_junior_mission_tiering():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    expected_enemy_technology = {
        "huashan_lunjian": {
            "difficulty": "junior",
            "enemy_technology": {"level": 3, "guest_level": 30, "guest_bonus": 0.12},
        },
        "jingyanggang": {
            "difficulty": "junior",
            "enemy_technology": {"level": 2, "guest_level": 36, "guest_bonus": 0.0},
        },
        "wulongshan": {
            "difficulty": "junior",
            "enemy_technology": {"level": 4, "guest_level": 26, "guest_bonus": 0.08},
        },
        "fugui_shanzhuang": {
            "difficulty": "junior",
            "enemy_technology": {"level": 4, "guest_level": 62, "guest_bonus": 0.2},
        },
        "biwu_zhaoqin": {
            "difficulty": "junior",
            "enemy_technology": {"level": 4, "guest_level": 86, "guest_bonus": 0.52},
        },
        "taozi_fenban": {
            "difficulty": "junior",
            "enemy_technology": {"level": 3, "guest_level": 36, "guest_bonus": 0.23},
        },
        "wagangzhai": {
            "difficulty": "junior",
            "enemy_technology": {"level": 5, "guest_level": 38, "guest_bonus": 0.14},
        },
        "wagangzhai_nixi": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 6, "guest_level": 68, "guest_bonus": 0.1},
        },
        "shizipo_heidian": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 7, "guest_level": 86, "guest_bonus": 0.3},
        },
        "shanhaiguan": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 8, "guest_level": 88, "guest_bonus": 0.38},
        },
        "shiren_daochang": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 7, "guest_level": 68, "guest_bonus": 0.26},
        },
        "jiguanshou_chuxian": {
            "difficulty": "junior",
            "enemy_technology": {"level": 3, "guest_level": 25, "guest_bonus": 0.06},
        },
        "tianpeng_dijiao_1": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 8, "guest_level": 66, "guest_bonus": 0.32},
        },
        "jiguan_chuniao": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 8, "guest_level": 72, "guest_bonus": 0.24},
        },
        "jiufeng_feihuan": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 7, "guest_level": 68, "guest_bonus": 0.24},
        },
        "liangshanbo_zhuyingtai": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 8, "guest_level": 88, "guest_bonus": 0.46},
        },
        "tianpeng_dijiao_2": {
            "difficulty": "advanced",
            "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 1.38},
        },
        "dongtian_fudi": {
            "difficulty": "advanced",
            "enemy_technology": {"level": 9, "guest_level": 88, "guest_bonus": 0.36},
        },
        "simian_chuge": {
            "difficulty": "advanced",
            "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.82},
        },
        "manzu_ruqin": {
            "difficulty": "intermediate",
            "enemy_technology": {"level": 8, "guest_level": 80, "guest_bonus": 0.28},
        },
        "zhuiji_manzu": {
            "difficulty": "advanced",
            "enemy_technology": {"level": 10, "guest_level": 100, "guest_bonus": 0.36},
        },
    }

    for mission_key, expected in expected_enemy_technology.items():
        mission = MissionTemplate.objects.get(key=mission_key)
        assert mission.difficulty == expected["difficulty"]
        assert mission.enemy_technology == expected["enemy_technology"]

    jingyanggang = MissionTemplate.objects.get(key="jingyanggang")
    assert jingyanggang.enemy_guests == [{"key": "task_jingyang_tiger", "label": "猛虎"}]

    huashan = MissionTemplate.objects.get(key="huashan_lunjian")
    assert huashan.enemy_guests == [
        {"key": "task_huashan_jianwang", "label": "贱王之王"},
        {"key": "task_huashan_jianjing", "label": "顶级贱精"},
        {"key": "task_huashan_audience_a", "label": "观众甲"},
    ]


@pytest.mark.django_db
def test_default_mission_templates_import_configured_display_order():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    assert list(
        MissionTemplate.objects.filter(difficulty=MissionTemplate.Difficulty.JUNIOR)
        .exclude(key__in=PERSONAL_GUILD_MISSION_KEYS)
        .order_by("display_order", "id")
        .values_list("key", flat=True)
    ) == [
        "jingyanggang",
        "huashan_lunjian",
        "fugui_shanzhuang",
        "xueye_hongpaoke",
        "yingxiong_jiumei",
        "wulongshan",
        "wagangzhai",
        "biwu_zhaoqin",
        "jiguanshou_chuxian",
        "taozi_fenban",
        "yaolu_hujing",
        "qiuxi_duan_queqiao",
    ]


@pytest.mark.django_db
def test_default_mission_templates_cover_configured_equipment_sources():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    intermediate_equipment = {
        "equip_yunwenfayi",
        "equip_wujinjia",
        "equip_linwenzhanjia",
        "equip_xuanjiazhanbao",
        "equip_feiyukui",
        "equip_langyakui",
        "equip_xuantiekui",
        "equip_yunwenkui",
        "equip_hantiekui",
        "equip_zhuifengxue",
        "equip_yingxingxue",
        "equip_pojunxue",
        "equip_jinlinxue",
        "equip_qianliju",
        "equip_juanmaochitu",
        "equip_zhaoyeyushizi",
        "equip_bailongju",
        "equip_zhuidian",
        "equip_hanyuejian",
        "equip_lieyandao",
        "equip_duanhunbian",
        "equip_zhenyuechui",
        "equip_xuanbinggong",
        "equip_xingluoshan",
    }
    flexible_equipment = {
        "equip_fengyuzan",
        "equip_huyaxianglian",
        "equip_linghuzhui",
        "equip_xingshashouchuan",
        "equip_xueyuzhuo",
        "equip_xuantiejie",
        "equip_liuyunpei",
        "equip_zhaoyaojing",
        "equip_qiankunquan",
        "equip_tianjiluopan",
        "equip_lingwenyubi",
        "equip_guanxingdeng",
    }

    intermediate_drop_keys = set()
    mission_drop_keys = set()
    items = {
        row["key"]: row
        for row in load_item_templates_payload((settings.BASE_DIR / "data" / "item_templates.yaml"))["items"]
    }
    for mission in MissionTemplate.objects.exclude(key__in=PERSONAL_GUILD_MISSION_KEYS):
        keys = reward_item_keys(mission_reward_payload(mission, items))
        mission_drop_keys.update(keys)
        if mission.difficulty == "intermediate":
            intermediate_drop_keys.update(keys)

    assert _expected_mission_source_keys(intermediate_equipment) <= intermediate_drop_keys
    assert _expected_mission_source_keys(flexible_equipment) <= mission_drop_keys


@pytest.mark.django_db
def test_default_mission_templates_split_wulongshan_enemy_keys_by_display_name():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    wulongshan = MissionTemplate.objects.get(key="wulongshan")
    assert wulongshan.enemy_guests == [
        {"key": "task_wulong_bandit_chief_zuanshanbao", "label": "钻山豹"},
        {"key": "task_wulong_bandit_chief_zuoshandiao", "label": "座山雕"},
    ]


@pytest.mark.django_db
def test_default_mission_templates_split_shiren_named_enemy_keys_by_display_name():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    shiren = MissionTemplate.objects.get(key="shiren_daochang")
    assert shiren.enemy_guests == [
        "hero_du_sha",
        "hero_li_dazui",
        "hero_hahaer",
        "hero_tu_jiaojiao",
        "hero_yin_jiuyou",
        {"key": "task_shiren_xiaomimi", "label": "萧咪咪"},
        {"key": "task_shiren_xuanyuansanguang", "label": "轩辕三光"},
        {"key": "task_shiren_tiezhan", "label": "铁战"},
        "hero_bai_kaixin",
        {"key": "task_shiren_luoshixiongdi", "label": "罗氏兄弟"},
    ]


@pytest.mark.django_db
def test_default_mission_templates_import_tianpeng_dijiao_2_as_huxian_blueprints():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    tianpeng = MissionTemplate.objects.get(key="tianpeng_dijiao_2")
    payload = mission_reward_payload(tianpeng)
    assert_random_group_contract(
        payload, dict.fromkeys(["blueprint_huxianpao", "blueprint_huxianxie", "blueprint_huxianjian"], 1), quantity=1
    )
    assert not {"equip_huxianjian", "equip_huxianpao", "equip_huxianxie"}.intersection(reward_item_keys(payload))


@pytest.mark.django_db
def test_default_mission_templates_import_wanxian_niming_chain():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    biyou = MissionTemplate.objects.get(key="biyou_candeng")
    assert biyou.name == "封神之战：碧游残灯"
    assert biyou.difficulty == "advanced"
    assert biyou.daily_limit == 3
    assert biyou.entry_cost == {}
    biyou_payload = mission_reward_payload(biyou)
    assert biyou.drop_table.get("wanyin_flag_fragment") == 1
    assert "wanyin_flag_fragment" not in reward_item_keys(biyou_payload)
    assert_random_group_contract(
        biyou_payload,
        dict.fromkeys(
            [
                "equip_baguajing",
                "equip_qixingjian",
                "equip_guiyuanzhu",
                "equip_tianyinguqin",
                "equip_xuanmingdeng",
            ],
            1,
        ),
        quantity=1,
    )
    assert_random_group_contract(
        biyou_payload, dict.fromkeys(["blueprint_kuileiren", "blueprint_muniuliuma"], 1), quantity=1
    )
    assert not {"blueprint_advanced_blue", "blueprint_advanced_purple"}.intersection(reward_item_keys(biyou_payload))

    shanhaiguan = MissionTemplate.objects.get(key="shanhaiguan")
    shanhaiguan_payload = mission_reward_payload(shanhaiguan)
    assert not {
        "blueprint_xiaoweitoukie",
        "blueprint_xiaoweikaijia",
        "blueprint_xiaoweichangxue",
        "blueprint_xiaoweichangjian",
    }.intersection(reward_item_keys(shanhaiguan_payload))
    assert_random_group_contract(shanhaiguan_payload, {"experience_pineapple": 1}, quantity=2)
    assert biyou.enemy_guests == [
        "task_wanxian_nangong_lie",
        "task_wanxian_lu_xuanqing",
        "task_wanxian_baihe_fushi",
        "task_wanxian_zhuxian_canfeng",
        "task_wanxian_yuzhu",
        "task_wanxian_qingsuan_fuzhao",
    ]

    shier = MissionTemplate.objects.get(key="shier_xianyin")
    assert shier.name == "封神之战：十二仙印"
    assert shier.daily_limit == 2
    assert shier.entry_cost == {"wanyin_flag_fragment": 1}
    assert shier.drop_table.get("yuxu_broken_seal") == 1
    assert "yuxu_broken_seal" not in reward_item_keys(mission_reward_payload(shier))

    fengbang = MissionTemplate.objects.get(key="fengbang_tianmen")
    assert fengbang.name == "封神之战：封榜天门"
    assert fengbang.daily_limit == 1
    assert fengbang.entry_cost == {"yuxu_broken_seal": 1}
    fengbang_payload = mission_reward_payload(fengbang)
    assert "fengbang_torn_page" not in reward_item_keys(fengbang_payload)
    assert_random_group_contract(
        fengbang_payload,
        {
            "equip_zhuxianjian": 1,
            "equip_fengshenbang": 1,
            "equip_shanheshejitu": 1,
            "equip_qiankunshengong": 1,
            "equip_changshengjian": 1,
            "equip_hundunlongpao": 1,
        },
        quantity=1,
    )
    assert "equip_zhoutianxingpan" not in reward_item_keys(fengbang_payload)
    assert_fixed_reward(fengbang_payload, "zhuxian_sword_intent", 1)


@pytest.mark.django_db
def test_default_mission_templates_import_zhuolu_zhongyuan():
    payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_mission_templates", file=str(payload_path), verbosity=0)

    mission = MissionTemplate.objects.get(key="zhuolu_zhongyuan")
    assert mission.name == "逐鹿中原"
    assert mission.difficulty == "advanced"
    assert mission.daily_limit == 1
    assert mission.base_travel_time == 1200
    assert mission.enemy_guests == [
        "task_zhuolu_chiyou",
        "task_zhuolu_fengbo",
        "task_zhuolu_yushi",
        "task_zhuolu_shitieshou",
        "task_zhuolu_shitieshou",
        "task_zhuolu_shitieshou",
    ]
    assert mission.enemy_troops == {
        "quan_sheng": 4800,
    }
    assert mission.enemy_technology == {"level": 10, "guest_level": 100, "guest_bonus": 0.62}
    assert mission.drop_table == {"silver": 130000, "mission_chest_v3_zhuolu_zhongyuan": 1}
    payload = mission_reward_payload(mission)
    assert_random_group(
        payload,
        1,
        1,
        {
            "equip_tianshukaijia": 50,
            "equip_tianxuankaijia": 50,
            "equip_tianjikaijia": 50,
            "equip_yaoguangkaijia": 50,
            "equip_tianquankaijia": 50,
            "equip_yuhengkaijia": 50,
            "equip_kaiyangkaijia": 50,
            "blueprint_chiyoujia": 25,
            "equip_chiyouzhanxue": 30,
            "equip_tuwujian": 25,
            "equip_xuanyuanjian": 15,
            "chunqiu_coin": 345,
            "experience_watermelon": 100,
            "yijinjing": 80,
            "xisuidan": 30,
        },
    )
    assert_fixed_reward(payload, "chiyou_card", 1)
    assert_fixed_reward(payload, "xuanyuan_sword_intent", 1)


@pytest.mark.django_db
def test_default_mission_templates_enemy_guest_keys_resolve_to_guest_templates():
    guest_payload_path = settings.BASE_DIR / "data" / "guest_templates.yaml"
    mission_payload_path = settings.BASE_DIR / "data" / "mission_templates.yaml"

    call_command("load_guest_templates", file=str(guest_payload_path), verbosity=0, skip_images=True)
    call_command("load_mission_templates", file=str(mission_payload_path), verbosity=0)

    guest_keys: set[str] = set()
    for mission in MissionTemplate.objects.all():
        for entry in mission.enemy_guests:
            if isinstance(entry, str):
                guest_keys.add(entry)
            else:
                guest_keys.add(entry["key"])

    existing_keys = set(GuestTemplate.objects.filter(key__in=guest_keys).values_list("key", flat=True))
    assert guest_keys == existing_keys


@pytest.mark.django_db
def test_default_guild_mission_templates_use_guild_specific_enemy_templates():
    guest_payload_path = settings.BASE_DIR / "data" / "guest_templates.yaml"
    mission_payload_path = settings.BASE_DIR / "data" / "guild_mission_templates.yaml"

    call_command("load_guest_templates", file=str(guest_payload_path), verbosity=0, skip_images=True)
    call_command("load_guild_mission_templates", file=str(mission_payload_path), verbosity=0)

    patrol = GuildMissionTemplate.objects.get(key="guild_patrol_alpha")
    escort = GuildMissionTemplate.objects.get(key="guild_supply_escort")
    assault = GuildMissionTemplate.objects.get(key="guild_blackwind_assault")

    patrol_keys = _enemy_guest_keys(patrol.enemy_guests)
    escort_keys = _enemy_guest_keys(escort.enemy_guests)
    assault_keys = _enemy_guest_keys(assault.enemy_guests)

    assert patrol_keys == [
        "guild_wulinzhai_zhai_zhu",
        "guild_wulinzhai_junshi",
        "guild_wulinzhai_night_watch",
        "guild_wulinzhai_blade_ambusher",
        "guild_wulinzhai_blade_ambusher",
        "guild_wulinzhai_blade_ambusher",
        "guild_wulinzhai_torch_archer",
        "guild_wulinzhai_torch_archer",
        "guild_wulinzhai_torch_archer",
        "guild_wulinzhai_path_scout",
        "guild_wulinzhai_minion",
        "guild_wulinzhai_minion",
    ]
    assert patrol.enemy_troops == {
        "qiang_hao": 760,
        "jian_hao": 700,
        "fast_archer": 650,
        "dao_jie": 500,
    }
    assert patrol.enemy_technology == {"level": 7, "guest_level": 88, "guest_bonus": 0.36}
    assert patrol.weekly_limit == 3
    assert escort_keys == [
        "guild_bloodflag_head_escort",
        "guild_bloodflag_deputy_escort",
        "guild_bloodflag_rearguard_veteran",
        "guild_bloodflag_blade_guard",
        "guild_bloodflag_blade_guard",
        "guild_bloodflag_blade_guard",
        "guild_bloodflag_blade_guard",
        "guild_bloodflag_bow_guard",
        "guild_bloodflag_bow_guard",
        "guild_bloodflag_bow_guard",
        "guild_bloodflag_bow_guard",
        "guild_bloodflag_pathfinder",
        "guild_bloodflag_pathfinder",
        "guild_bloodflag_escort_master",
        "guild_bloodflag_escort_master",
        "guild_bloodflag_escort_master",
    ]
    assert escort.enemy_troops == {
        "qiang_ba": 960,
        "jian_hao": 800,
        "divine_archer": 880,
        "quan_wang": 700,
    }
    assert escort.enemy_technology == {"level": 9, "guest_level": 96, "guest_bonus": 0.48}
    assert escort.weekly_limit == 3
    assert assault_keys == [
        "guild_blackwind_gate_general",
        "guild_blackwind_gate_overseer",
        "guild_blackwind_iron_guard",
        "guild_blackwind_iron_guard",
        "guild_blackwind_iron_guard",
        "guild_blackwind_bow_captain",
        "guild_blackwind_bow_captain",
        "guild_blackwind_bow_captain",
        "guild_blackwind_assault_blade",
        "guild_blackwind_assault_blade",
        "guild_blackwind_assault_blade",
        "guild_blackwind_assault_blade",
        "guild_blackwind_assault_blade",
        "guild_blackwind_patrol_captain",
        "guild_blackwind_patrol_captain",
        "guild_blackwind_guard_soldier",
        "guild_blackwind_guard_soldier",
        "guild_blackwind_guard_soldier",
        "guild_blackwind_spear_soldier",
        "guild_blackwind_spear_soldier",
        "guild_blackwind_spear_soldier",
        "guild_blackwind_spear_soldier",
    ]
    assert assault.enemy_troops == {
        "qiang_wang": 900,
        "jian_sheng": 800,
        "arrow_god": 900,
        "quan_sheng": 600,
        "dao_sheng": 600,
    }
    assert assault.enemy_technology == {"level": 10, "guest_level": 96, "guest_bonus": 0.50}
    assert assault.weekly_limit == 3

    guest_keys = set(patrol_keys + escort_keys + assault_keys)
    existing_keys = set(GuestTemplate.objects.filter(key__in=guest_keys).values_list("key", flat=True))
    assert guest_keys == existing_keys


@pytest.mark.django_db
def test_load_guild_mission_templates_command_tolerates_invalid_numbers(tmp_path):
    payload_path = tmp_path / "guild_mission_templates.yaml"
    payload_path.write_text(
        """
missions:
  - key: cmd_guild_mission_bad_numbers
    name: 脏数据帮会任务
    enemy_guests: bad
    enemy_troops: []
    enemy_technology: []
    base_duration_seconds: bad
    ruby_reward: -1
    recommended_guest_count: 0
    weekly_limit: -2
    allow_troops: "true"
    is_active: "false"
    sort_weight: bad
""",
        encoding="utf-8",
    )

    call_command("load_guild_mission_templates", file=str(payload_path), verbosity=0)

    mission = GuildMissionTemplate.objects.get(key="cmd_guild_mission_bad_numbers")
    assert mission.enemy_guests == []
    assert mission.enemy_troops == {}
    assert mission.enemy_technology == {}
    assert mission.base_duration_seconds == 600
    assert mission.ruby_reward == 0
    assert mission.recommended_guest_count == 1
    assert mission.weekly_limit == 3
    assert mission.task_type == "troop"
    assert mission.allow_troops is True
    assert mission.is_active is False
    assert mission.sort_weight == 0


@pytest.mark.django_db
def test_load_troop_templates_command_tolerates_invalid_numbers(tmp_path):
    payload_path = tmp_path / "troop_templates.yaml"
    payload_path.write_text(
        """
troops:
  - key: cmd_troop_bad_numbers
    name: 脏数据兵种
    priority: bad
    default_count: -5
  - not_a_mapping
  - key: cmd_troop_missing_name
""",
        encoding="utf-8",
    )

    call_command("load_troop_templates", file=str(payload_path), verbosity=0, skip_images=True)

    troop = TroopTemplate.objects.get(key="cmd_troop_bad_numbers")
    assert troop.priority == 0
    assert troop.default_count == 120
    assert TroopTemplate.objects.filter(key="cmd_troop_missing_name").exists() is False


@pytest.mark.django_db
def test_load_troop_templates_command_fails_when_avatar_dir_missing(tmp_path):
    payload_path = tmp_path / "troop_templates.yaml"
    payload_path.write_text(
        """
troops:
  - key: cmd_troop_avatar_missing_dir
    name: 头像目录缺失兵种
    avatar: sample.png
""",
        encoding="utf-8",
    )

    with override_settings(BASE_DIR=tmp_path):
        with pytest.raises(CommandError, match="Troop avatar directory does not exist"):
            call_command("load_troop_templates", file=str(payload_path), verbosity=0)


@pytest.mark.django_db
def test_load_troop_templates_avatar_programming_error_bubbles_up(tmp_path, monkeypatch):
    troop = TroopTemplate.objects.create(key="cmd_troop_avatar_bug", name="头像契约错误兵种")
    avatar_path = tmp_path / "avatar.png"
    avatar_path.write_bytes(b"not-used")

    command = Command()
    monkeypatch.setattr(
        "battle.management.commands.load_troop_templates.compress_and_resize_image",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("broken troop avatar contract")),
    )

    with pytest.raises(AssertionError, match="broken troop avatar contract"):
        _load_avatar_for_troop(
            command,
            troop,
            {"avatar": "avatar.png"},
            tmp_path,
            0,
        )
