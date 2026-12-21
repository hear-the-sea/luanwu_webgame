"""正式模拟证据、评级覆盖和个人任务页面的集成契约。"""

import json
from pathlib import Path

import pytest
import yaml
from django.urls import reverse

from gameplay.models import MissionTemplate
from gameplay.services.mission_difficulty import load_mission_difficulty_ratings
from guests.templatetags.guest_extras import attribute_icons
from scripts.analysis.rate_mission_difficulty import (
    build_city_defense_benchmark,
    calculate_difficulty_score,
    describe_difficulty,
)

ROOT = Path(__file__).resolve().parents[1]


def test_current_ratings_cover_all_missions_and_zhanlong_difficulty_increases():
    payload = json.loads((ROOT / "data/mission_difficulty_ratings.json").read_text())
    ratings = payload["ratings"]
    missions = yaml.safe_load((ROOT / "data/mission_templates.yaml").read_text())["missions"]
    assert len(ratings) == len(missions) == 52
    assert set(ratings) == {mission["key"] for mission in missions}
    assert ratings["fugui_shanzhuang"]["value"] <= ratings["yingxiong_jiumei"]["value"] < ratings["wulongshan"]["value"]
    assert (
        ratings["shanhaiguan"]["value"]
        < ratings["mid_autumn_moon_palace_trial"]["value"]
        < ratings["liangshanbo_zhuyingtai"]["value"]
        < ratings["sengoku_fenghualu"]["value"]
        < ratings["zhuiji_manzu"]["value"]
    )
    assert ratings["surname_legend_zhang"]["value"] > ratings["surname_legend_li"]["value"]
    assert ratings["kunlun_fengtian_tan"]["value"] == 128
    assert ratings["kunlun_fengtian_tan"]["ceiling_exceeded"] is True
    keys = (
        "zhanlong_yanshan_shizi",
        "zhanlong_changban_tuwei",
        "zhanlong_changban_duanqiao",
        "zhanlong_wuhu_shizhen",
    )
    scores = [ratings[key]["value"] for key in keys]
    assert 1 <= scores[0] < scores[1] < scores[2] < scores[3] <= 128


@pytest.mark.parametrize("value", range(1, 129))
def test_difficulty_icons_use_base_four_with_mixed_digits(value):
    html = str(attribute_icons(value))
    counts = {icon: html.count(f'attr-{icon}"') for icon in ("star", "moon", "sun", "crown")}
    assert (
        sum(counts[icon] * weight for icon, weight in (("star", 1), ("moon", 4), ("sun", 16), ("crown", 64))) == value
    )
    assert all(counts[icon] <= 3 for icon in ("star", "moon", "sun"))
    assert counts["crown"] <= 2


@pytest.mark.parametrize(
    "wins,expected",
    [
        ([40] * 11, 1),
        ([0] * 11, 128),
        ([0] * 4 + [40] * 7, 7),
        ([0] * 7 + [40] * 4, 28),
        ([0] * 9 + [20, 40], 90),
    ],
)
def test_simulation_win_rates_map_to_interpolated_scores(wins, expected):
    cells = [{"wins": count, "trials": 40} for count in wins]
    assert calculate_difficulty_score(cells) == expected


def test_mixed_difficulty_label_matches_sprite_weights():
    assert describe_difficulty(21) == "1个太阳＋1个月亮＋1颗星"
    assert describe_difficulty(85) == "1个皇冠＋1个太阳＋1个月亮＋1颗星"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key,difficulty,tab",
    [
        ("jingyanggang", "junior", "junior"),
        ("jiguanshou_chuxian", "intermediate", "intermediate"),
        ("zhuolu_zhongyuan", "advanced", "advanced"),
        ("zhanlong_wuhu_shizhen", "advanced", "series"),
        ("guild_personal_zhenlong_qipu", "junior", "guild"),
    ],
)
def test_task_board_attaches_simulated_rating_in_every_category(manor_with_user, key, difficulty, tab):
    _manor, client = manor_with_user
    MissionTemplate.objects.update_or_create(
        key=key, defaults={"name": "难度展示演练", "difficulty": difficulty, "available_weekdays": []}
    )
    response = client.get(reverse("gameplay:tasks"), {"tab": tab})
    assert response.status_code == 200
    context_key = "guild_personal_mission_data" if tab == "guild" else "mission_data"
    item = next(item for item in response.context[context_key] if item["mission"].key == key)
    rating = load_mission_difficulty_ratings()[key]
    assert item["difficulty_rating"] == rating
    body = response.content.decode()
    assert f'aria-label="任务难度 {rating["value"]}"' in body
    assert "data-task-difficulty" not in body
    assert 'class="tw-mission-difficulty-col text-center">任务难度' in body
    assert "css/tasks-difficulty.css" in body
    assert "js/tasks-difficulty.js" not in body


@pytest.mark.django_db
def test_unknown_task_displays_pending_rating_without_inventing_difficulty(manor_with_user):
    _manor, client = manor_with_user
    mission = MissionTemplate.objects.create(key="new_unrated_mission", name="尚未模拟的任务")
    response = client.get(reverse("gameplay:tasks"))
    assert response.status_code == 200
    item = next(item for item in response.context["mission_data"] if item["mission"].key == mission.key)
    assert item["difficulty_rating"] is None
    assert "待评估" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("difficulty", ["junior", "intermediate", "advanced"])
def test_normal_task_categories_sort_by_score_unless_order_is_explicit(manor_with_user, monkeypatch, difficulty):
    _manor, client = manor_with_user
    keys = [f"sort_{difficulty}_{suffix}" for suffix in ("hard", "easy", "tie", "fixed", "unrated")]
    for key in keys:
        MissionTemplate.objects.create(
            key=key, name=key, difficulty=difficulty, display_order=1 if key.endswith("fixed") else 1000
        )
    monkeypatch.setattr(
        "gameplay.views.mission_page_context.load_mission_difficulty_ratings",
        lambda: {key: {"value": value} for key, value in zip(keys, (128, 1, 1, 128))},
    )
    response = client.get(reverse("gameplay:tasks"), {"tab": difficulty})
    assert response.status_code == 200
    actual = [item["mission"].key for item in response.context["mission_data"] if item["mission"].key in keys]
    assert actual == [keys[3], keys[1], keys[2], keys[0], keys[4]]


@pytest.mark.django_db
def test_order_reset_migration_only_changes_intermediate_and_advanced_regular_tasks():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    rules = import_module("gameplay.migrations.0239_clear_regular_mission_order")
    cases = [
        ("wagangzhai_nixi", "intermediate", 7, 1000),
        ("xisui_yougu", "intermediate", 9, 1000),
        ("yijin_mijing", "advanced", 9, 1000),
        ("huashan_lunjian_advanced", "advanced", 1100, 1000),
        ("jingyanggang", "junior", 1, 1),
        ("sishui_huaxiong_chengwei", "advanced", 1001, 1001),
        ("guild_personal_shaolin_night_shadow", "intermediate", 1302, 1302),
    ]
    for key, difficulty, original_order, _expected in cases:
        MissionTemplate.objects.update_or_create(
            key=key, defaults={"name": key, "difficulty": difficulty, "display_order": original_order}
        )
    for _ in range(2):
        rules.clear_regular_mission_order(apps, SimpleNamespace(connection=connection))
    for key, _difficulty, _original, expected in cases:
        assert MissionTemplate.objects.get(key=key).display_order == expected


def test_defense_benchmark_and_endgame_rating_hierarchy():
    assert build_city_defense_benchmark(0) == []
    lv10 = {unit.template_key: unit for unit in build_city_defense_benchmark(10, side="defender")}
    assert set(lv10) == {"wall", "arrow_tower"}
    assert lv10["wall"].max_hp == 30_000
    assert lv10["wall"].battle_modifiers["wall_intercept_chance"] == 0.80
    assert lv10["arrow_tower"].max_hp == 15_000
    assert lv10["arrow_tower"].attack == 1_500
    assert lv10["arrow_tower"].battle_modifiers["city_defense_attack_targets"] == 3

    ratings = load_mission_difficulty_ratings()
    assert "城墙与箭塔" in ratings["wagangzhai_nixi"]["summary"]
    assert "城墙与箭塔" in ratings["manzu_ruqin"]["summary"]
    assert "城墙与箭塔" in ratings["tiangong_weicheng"]["summary"]
    # v16 城墙防御常数调整为 K=400 后，防守本梯度仍保持 瓦岗寨逆袭(14) < 蛮族入侵(19) < 追击蛮族(27) < 天工围城(80)
    assert ratings["wagangzhai_nixi"]["value"] <= 14
    assert ratings["wagangzhai_nixi"]["value"] < ratings["manzu_ruqin"]["value"] < ratings["zhuiji_manzu"]["value"]
    assert ratings["manzu_ruqin"]["value"] == 19
    assert (
        ratings["guandu_zhizhan"]["value"]
        < ratings["tiangong_weicheng"]["value"]
        < ratings["huashan_lunjian_advanced"]["value"]
    )
    assert ratings["tiangong_weicheng"]["value"] == 80
    assert ratings["yijin_mijing"]["value"] > ratings["xisui_yougu"]["value"] > ratings["yaolu_hujing"]["value"]
    assert (
        ratings["fengbang_tianmen"]["value"]
        < ratings["baimenlou_mingyun_jueze"]["value"]
        < ratings["zhanlong_wuhu_shizhen"]["value"]
    )


@pytest.mark.django_db
def test_0299_mission_difficulty_curve_migration_is_idempotent_and_reversible():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guests.models import GuestTemplate

    migration_299 = import_module("gameplay.migrations.0299_rebalance_mission_difficulty_curve")
    tiger, _ = GuestTemplate.objects.update_or_create(
        key="task_jingyang_tiger",
        defaults={
            "name": "猛虎",
            "base_attack": 55,
            "base_defense": 30,
            "base_agility": 50,
            "base_hp": 1000,
            "recruitable": False,
        },
    )
    seeded = {}
    for key, prev_fields in migration_299.PREVIOUS_MISSION_UPDATES.items():
        seeded[key], _ = MissionTemplate.objects.update_or_create(
            key=key,
            defaults={"name": key, **prev_fields},
        )
    unrelated = MissionTemplate.objects.create(
        key="unrelated_0299_mission",
        name="保留任务",
        enemy_technology={"level": 4, "guest_level": 25, "guest_bonus": 0.05},
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_299.apply_mission_difficulty_curve(apps, schema)

    tiger.refresh_from_db()
    assert (tiger.base_attack, tiger.base_defense, tiger.base_agility, tiger.base_hp) == (34, 18, 32, 420)
    for key, fields in migration_299.MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, expected in fields.items():
            assert getattr(mission, field) == expected
    unrelated.refresh_from_db()
    assert unrelated.enemy_technology == {"level": 4, "guest_level": 25, "guest_bonus": 0.05}

    migration_299.revert_mission_difficulty_curve(apps, schema)
    tiger.refresh_from_db()
    assert (tiger.base_attack, tiger.base_defense, tiger.base_agility, tiger.base_hp) == (55, 30, 50, 1000)
    for key, prev_fields in migration_299.PREVIOUS_MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, expected in prev_fields.items():
            assert getattr(mission, field) == expected


@pytest.mark.django_db
def test_0302_plan_a_mission_difficulty_migration_is_idempotent_and_reversible():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration_302 = import_module("gameplay.migrations.0302_rebalance_mission_difficulty_plan_a")
    migration_310 = import_module("gameplay.migrations.0310_rebalance_mission_counter_troops")
    migration_312 = import_module("gameplay.migrations.0312_sengoku_fenghualu_mission")
    migration_394 = import_module("gameplay.migrations.0394_rebalance_junior_missions_and_chests")
    rebalanced_in_312 = set(migration_312.REBALANCED_INTERMEDIATE_MISSION_KEYS)
    yaml_missions = {
        row["key"]: row
        for row in yaml.safe_load((ROOT / "data/mission_templates.yaml").read_text(encoding="utf-8"))["missions"]
    }
    assert set(migration_302.MISSION_UPDATES) == set(migration_302.PREVIOUS_MISSION_UPDATES)
    assert len(migration_302.MISSION_UPDATES) == 25

    for key, prev_fields in migration_302.PREVIOUS_MISSION_UPDATES.items():
        MissionTemplate.objects.update_or_create(key=key, defaults={"name": key, **prev_fields})
        if key in rebalanced_in_312:
            continue
        for field, expected in migration_302.MISSION_UPDATES[key].items():
            final_expected = migration_310.MISSION_UPDATES.get(key, {}).get(field, expected)
            final_expected = migration_394.MISSION_UPDATES.get(key, {}).get(field, final_expected)
            assert yaml_missions[key][field] == final_expected

    unrelated = MissionTemplate.objects.create(
        key="unrelated_0302_mission",
        name="保留任务",
        enemy_troops={"dao_sheng": 77},
        enemy_technology={"level": 5, "guest_level": 42, "guest_bonus": 0.15},
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_302.apply_plan_a_difficulty(apps, schema)

    for key, fields in migration_302.MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, expected in fields.items():
            assert getattr(mission, field) == expected
    unrelated.refresh_from_db()
    assert unrelated.enemy_troops == {"dao_sheng": 77}
    assert unrelated.enemy_technology == {"level": 5, "guest_level": 42, "guest_bonus": 0.15}

    migration_302.revert_plan_a_difficulty(apps, schema)
    for key, prev_fields in migration_302.PREVIOUS_MISSION_UPDATES.items():
        mission = MissionTemplate.objects.get(key=key)
        for field, expected in prev_fields.items():
            assert getattr(mission, field) == expected


@pytest.mark.django_db
def test_0349_jingyanggang_difficulty_migration_is_idempotent_and_reversible():
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guests.models import GuestTemplate

    migration_349 = import_module("gameplay.migrations.0349_rebalance_jingyanggang_difficulty")
    yaml_special_guests = {
        row["key"]: row
        for entries in yaml.safe_load((ROOT / "data/guests/special.yaml").read_text(encoding="utf-8"))[
            "heroes"
        ].values()
        for row in entries
    }

    tiger_stats = yaml_special_guests["task_jingyang_tiger"]["custom_stats"]
    assert migration_349.GUEST_STAT_UPDATES["task_jingyang_tiger"] == {
        "base_attack": tiger_stats["force"],
        "base_defense": tiger_stats["defense"],
        "base_agility": tiger_stats["agility"],
        "base_hp": tiger_stats["base_hp"],
    }
    assert migration_349.MISSION_UPDATES["jingyanggang"]["enemy_technology"] == {
        "level": 2,
        "guest_level": 15,
        "guest_bonus": 0.0,
    }

    tiger, _ = GuestTemplate.objects.update_or_create(
        key="task_jingyang_tiger",
        defaults={
            "name": "猛虎",
            "base_attack": 34,
            "base_defense": 18,
            "base_agility": 32,
            "base_hp": 420,
            "recruitable": False,
        },
    )
    jingyanggang, _ = MissionTemplate.objects.update_or_create(
        key="jingyanggang",
        defaults={
            "name": "景阳冈",
            "enemy_technology": {"level": 1, "guest_level": 8, "guest_bonus": 0.0},
        },
    )
    unrelated_mission = MissionTemplate.objects.create(
        key="unrelated_0349_mission",
        name="保留任务",
        enemy_technology={"level": 4, "guest_level": 25, "guest_bonus": 0.05},
    )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_349.apply_jingyanggang_difficulty(apps, schema)

    tiger.refresh_from_db()
    assert (tiger.base_attack, tiger.base_defense, tiger.base_agility, tiger.base_hp) == (112, 64, 66, 2550)
    jingyanggang.refresh_from_db()
    assert jingyanggang.enemy_technology == {"level": 2, "guest_level": 15, "guest_bonus": 0.0}
    unrelated_mission.refresh_from_db()
    assert unrelated_mission.enemy_technology == {"level": 4, "guest_level": 25, "guest_bonus": 0.05}

    migration_349.revert_jingyanggang_difficulty(apps, schema)
    tiger.refresh_from_db()
    assert (tiger.base_attack, tiger.base_defense, tiger.base_agility, tiger.base_hp) == (34, 18, 32, 420)
    jingyanggang.refresh_from_db()
    assert jingyanggang.enemy_technology == {"level": 1, "guest_level": 8, "guest_bonus": 0.0}
