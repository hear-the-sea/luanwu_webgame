"""终局 5 关难度回调（0314）与真实玩家成长评级模型回归测试。"""

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.technology import get_troop_class_for_key
from gameplay.models import MissionTemplate
from guests.models import GuestTemplate
from scripts.analysis import rate_mission_difficulty as rating_mod

migration_0314 = import_module("gameplay.migrations.0314_rebalance_endgame_mission_difficulty")
DATA = Path(__file__).resolve().parents[1] / "data"


def _yaml(relative_path: str) -> dict:
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_0314_yaml_matches_migration_updates_and_preserves_five_element_closure():
    missions = {row["key"]: row for row in _yaml("mission_templates.yaml")["missions"]}
    kunlun_guests = {row["key"]: row for row in _yaml("guests/kunlun_fengtian.yaml")["heroes"]["orange"]}

    assert set(migration_0314.MISSION_UPDATES) == set(migration_0314.PREVIOUS_MISSION_UPDATES)
    assert len(migration_0314.MISSION_UPDATES) == 7

    migration_0375 = import_module("gameplay.migrations.0375_rebalance_personal_guild_missions")
    for key, updates in migration_0314.MISSION_UPDATES.items():
        mission = missions[key]
        overrides = migration_0375.MISSION_UPDATES.get(key, {})
        for field, expected in updates.items():
            assert mission[field] == overrides.get(field, expected)

    assert "封榜天门之后" not in missions["zhuolu_zhongyuan"]["description"]

    # 昆仑封天坛保留 5800 刀圣精锐与文案一致，仅回调六圣血量与敌将加成
    assert missions["kunlun_fengtian_tan"]["enemy_troops"] == {"dao_sheng": 5800}
    for guest_key, (_old_hp, new_hp) in migration_0314.BOSS_BASE_HP_UPDATES.items():
        assert kunlun_guests[guest_key]["custom_stats"]["base_hp"] == new_hp

    # 五大毕业日常本仍保持单兵种五行闭环
    endgame_classes = {
        get_troop_class_for_key(next(iter(missions[key]["enemy_troops"])))
        for key in (
            "kunlun_fengtian_tan",
            "zhanlong_wuhu_shizhen",
            "baimenlou_mingyun_jueze",
            "fengbang_tianmen",
            "zhuolu_zhongyuan",
        )
    }
    assert endgame_classes == {"dao", "qiang", "gong", "jian", "quan"}


@pytest.mark.django_db
def test_0314_migration_is_idempotent_reversible_and_preserves_unrelated_fields():
    unrelated_mission = MissionTemplate.objects.create(
        key="endgame_0314_unrelated",
        name="保留任务",
        enemy_troops={"dao_ke": 88},
        enemy_technology={"level": 5, "guest_level": 40, "guest_bonus": 0.12},
        drop_table={"silver": 12345},
        daily_limit=9,
    )
    for key, prev in migration_0314.PREVIOUS_MISSION_UPDATES.items():
        MissionTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": key,
                "description": prev.get("description") or f"{key}原描述",
                "enemy_troops": prev.get("enemy_troops") or {"dao_sheng": 5800},
                "enemy_technology": prev.get("enemy_technology")
                or {"level": 10, "guest_level": 100, "guest_bonus": 0.5},
                "drop_table": {"silver": 99999},
                "daily_limit": 1,
            },
        )
    for guest_key, (old_hp, _new_hp) in migration_0314.BOSS_BASE_HP_UPDATES.items():
        GuestTemplate.objects.update_or_create(
            key=guest_key,
            defaults={
                "name": guest_key,
                "rarity": "orange",
                "archetype": "military",
                "base_hp": old_hp,
                "base_agility": 240,
                "avatar": f"guests/{guest_key}_keep.webp",
                "recruitable": False,
            },
        )

    schema = SimpleNamespace(connection=connection)
    for _ in range(2):
        migration_0314.apply_endgame_mission_difficulty(apps, schema)

    for key, expected in migration_0314.MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        for field, value in expected.items():
            assert getattr(row, field) == value
        assert row.drop_table == {"silver": 99999}
        assert row.daily_limit == 1

    for guest_key, (_old_hp, new_hp) in migration_0314.BOSS_BASE_HP_UPDATES.items():
        guest = GuestTemplate.objects.get(key=guest_key)
        assert guest.base_hp == new_hp
        assert guest.base_agility == 240
        assert str(guest.avatar) == f"guests/{guest_key}_keep.webp"

    unrelated_mission.refresh_from_db()
    assert unrelated_mission.enemy_troops == {"dao_ke": 88}
    assert unrelated_mission.enemy_technology == {"level": 5, "guest_level": 40, "guest_bonus": 0.12}
    assert unrelated_mission.drop_table == {"silver": 12345}

    # 反向迁移应准确还原，且可再次正向应用
    migration_0314.revert_endgame_mission_difficulty(apps, schema)
    for key, prev in migration_0314.PREVIOUS_MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        for field, value in prev.items():
            assert getattr(row, field) == value
    for guest_key, (old_hp, _new_hp) in migration_0314.BOSS_BASE_HP_UPDATES.items():
        assert GuestTemplate.objects.get(key=guest_key).base_hp == old_hp

    migration_0314.apply_endgame_mission_difficulty(apps, schema)
    for key, expected in migration_0314.MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        for field, value in expected.items():
            assert getattr(row, field) == value
    for guest_key, (_old_hp, new_hp) in migration_0314.BOSS_BASE_HP_UPDATES.items():
        assert GuestTemplate.objects.get(key=guest_key).base_hp == new_hp


def test_realistic_rating_profiles_follow_green_blue_purple_and_max_three_orange_progression():
    specs = rating_mod.PROFILE_SPECS
    assert len(specs) == len(rating_mod.PROFILES) == len(rating_mod.ICON_VALUES) == 11

    for idx, spec in enumerate(specs):
        assert sum(cnt for _rarity, cnt, _gear in spec.roster) == spec.count
        orange_count = sum(cnt for rarity, cnt, _gear in spec.roster if rarity == "orange")
        purple_count = sum(cnt for rarity, cnt, _gear in spec.roster if rarity == "purple")
        assert orange_count <= 3, f"P{idx + 1} orange_count={orange_count} exceeds realistic cap 3"
        if idx <= 5:
            # P1~P6（前中期）全由绿/蓝门客构成
            assert purple_count == 0 and orange_count == 0
        if idx == 7:
            # P8 后期基准为全紫零橙
            assert purple_count == spec.count and orange_count == 0
    # 最高档 P11 恰好为 17 紫 + 3 橙
    p11_by_rarity = {rarity: cnt for rarity, cnt, _gear in specs[-1].roster}
    assert p11_by_rarity == {"orange": 3, "purple": 17}

    # 终局 5 关难度严格递增，华山论剑低于封榜天门无倒挂；帮会个人任务在 0375 回调至常规初/中/高级梯度
    ratings = json.loads((DATA / "mission_difficulty_ratings.json").read_text(encoding="utf-8"))["ratings"]
    assert (
        ratings["zhanlong_changban_duanqiao"]["value"]
        < ratings["huashan_lunjian_advanced"]["value"]
        < ratings["fengbang_tianmen"]["value"]
        < ratings["baimenlou_mingyun_jueze"]["value"]
        < ratings["zhanlong_wuhu_shizhen"]["value"]
        < ratings["kunlun_fengtian_tan"]["value"]
    )
    assert (
        ratings["guild_personal_zhenlong_qipu"]["value"]
        < ratings["guild_personal_shaolin_night_shadow"]["value"]
        < ratings["guild_personal_yanziwu_secret_letter"]["value"]
    )
