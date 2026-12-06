"""首批 8 个核心高难本与洗髓幽谷/易筋秘境（共 10 关）重构为五行主兵种主题阵型的配置与迁移回归测试。"""

from __future__ import annotations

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

migration_0310 = import_module("gameplay.migrations.0310_rebalance_mission_counter_troops")
migration_0314 = import_module("gameplay.migrations.0314_rebalance_endgame_mission_difficulty")
DATA = Path(__file__).resolve().parents[1] / "data"


def _missions_by_key() -> dict[str, dict]:
    rows = yaml.safe_load((DATA / "mission_templates.yaml").read_text(encoding="utf-8"))["missions"]
    return {row["key"]: row for row in rows}


def test_0310_counter_troop_missions_match_yaml_and_cover_five_elements_in_endgame():
    missions = _missions_by_key()
    assert set(migration_0310.MISSION_UPDATES) == set(migration_0310.PREVIOUS_MISSION_STATES)
    assert len(migration_0310.MISSION_UPDATES) == 10

    for key, updates in migration_0310.MISSION_UPDATES.items():
        mission = missions[key]
        troops = mission["enemy_troops"]
        expected_troops = migration_0314.MISSION_UPDATES.get(key, {}).get("enemy_troops", updates["enemy_troops"])
        assert troops == expected_troops
        # 每个重构后的关卡均聚焦单一主兵种以突出五行相克
        assert len(troops) == 1
        troop_key, count = next(iter(troops.items()))
        assert count > 0
        assert get_troop_class_for_key(troop_key) in {"dao", "jian", "quan", "gong", "qiang"}
        if "enemy_technology" in updates:
            expected_tech = migration_0314.MISSION_UPDATES.get(key, {}).get(
                "enemy_technology", updates["enemy_technology"]
            )
            assert mission["enemy_technology"] == expected_tech

    # 五大毕业日常本完整覆盖五行全部五系（刀/枪/弓/剑/拳）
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
def test_0310_migration_is_idempotent_reversible_and_preserves_unrelated_fields():
    unrelated = MissionTemplate.objects.create(
        key="counter_troops_unrelated",
        name="保留任务",
        enemy_troops={"dao_ke": 99},
        drop_table={"silver": 1234},
        daily_limit=7,
    )
    sunwu, _ = GuestTemplate.objects.update_or_create(
        key="task_kunlun_sunwu",
        defaults={
            "name": "兵圣·孙武",
            "rarity": "orange",
            "archetype": "military",
            "flavor": "旧文案：五系十阶护院与嗜血铁骑",
            "avatar": "guests/sunwu_keep.webp",
            "base_hp": 138000,
        },
    )
    for key, prev in migration_0310.PREVIOUS_MISSION_STATES.items():
        MissionTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": key,
                "enemy_troops": prev["enemy_troops"],
                "enemy_technology": prev.get("enemy_technology", {"level": 10, "guest_level": 100, "guest_bonus": 0.5}),
                "drop_table": {"silver": 88888},
                "daily_limit": 3,
            },
        )

    for _ in range(2):
        migration_0310.rebalance_mission_counter_troops(apps, SimpleNamespace(connection=connection))

    for key, expected in migration_0310.MISSION_UPDATES.items():
        row = MissionTemplate.objects.get(key=key)
        assert row.enemy_troops == expected["enemy_troops"]
        if "enemy_technology" in expected:
            assert row.enemy_technology == expected["enemy_technology"]
        assert row.drop_table == {"silver": 88888}
        assert row.daily_limit == 3

    kunlun = MissionTemplate.objects.get(key="kunlun_fengtian_tan")
    assert "五千八百天兵精锐" in kunlun.description
    assert "刀圣" in kunlun.description

    sunwu.refresh_from_db()
    assert "五千八百刀圣精锐" in sunwu.flavor
    assert "嗜血铁骑" not in sunwu.flavor
    assert str(sunwu.avatar) == "guests/sunwu_keep.webp"
    assert sunwu.base_hp == 138000

    unrelated.refresh_from_db()
    assert unrelated.enemy_troops == {"dao_ke": 99}
    assert unrelated.drop_table == {"silver": 1234}
    assert unrelated.daily_limit == 7

    # 验证反向迁移能准确还原，且可再次正向应用
    migration_0310.reverse_rebalance_mission_counter_troops(apps, SimpleNamespace(connection=connection))
    for key, prev in migration_0310.PREVIOUS_MISSION_STATES.items():
        row = MissionTemplate.objects.get(key=key)
        assert row.enemy_troops == prev["enemy_troops"]
        if "enemy_technology" in prev:
            assert row.enemy_technology == prev["enemy_technology"]

    migration_0310.rebalance_mission_counter_troops(apps, SimpleNamespace(connection=connection))
    for key, expected in migration_0310.MISSION_UPDATES.items():
        assert MissionTemplate.objects.get(key=key).enemy_troops == expected["enemy_troops"]
