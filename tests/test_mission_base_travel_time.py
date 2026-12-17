"""个人任务默认行军耗时（进攻往返 40 分钟、防守 30 分钟）回归测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from gameplay.models import MissionTemplate
from gameplay.models.missions import DEFAULT_DEFENSE_MISSION_BASE_TRAVEL_TIME, DEFAULT_OFFENSE_MISSION_BASE_TRAVEL_TIME
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions import launch_mission
from guests.models import Guest, GuestTemplate

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
migration_0324 = import_module("gameplay.migrations.0324_adjust_mission_base_travel_time")


def test_mission_templates_yaml_uses_40m_roundtrip_offense_and_30m_defense():
    missions = yaml.safe_load((DATA_DIR / "mission_templates.yaml").read_text(encoding="utf-8"))["missions"]
    assert missions
    defense_keys = []
    for entry in missions:
        is_defense = bool(entry.get("is_defense", False))
        raw_travel = entry.get("base_travel_time")
        if is_defense:
            defense_keys.append(entry["key"])
            assert raw_travel == DEFAULT_DEFENSE_MISSION_BASE_TRAVEL_TIME == 1800
        else:
            effective_travel = DEFAULT_OFFENSE_MISSION_BASE_TRAVEL_TIME if raw_travel is None else raw_travel
            assert effective_travel == DEFAULT_OFFENSE_MISSION_BASE_TRAVEL_TIME == 1200
    assert set(defense_keys) == {"wagangzhai_nixi", "manzu_ruqin", "tiangong_weicheng"}


@pytest.mark.django_db
def test_migration_0324_updates_offense_and_defense_base_travel_time():
    offense = MissionTemplate.objects.create(
        key="travel_time_offense_legacy",
        name="旧进攻任务",
        is_defense=False,
        base_travel_time=2400,
    )
    defense = MissionTemplate.objects.create(
        key="travel_time_defense_legacy",
        name="旧防守任务",
        is_defense=True,
        base_travel_time=2400,
    )

    migration_0324.apply_mission_base_travel_time(apps, SimpleNamespace(connection=connection))

    offense.refresh_from_db()
    defense.refresh_from_db()
    assert offense.base_travel_time == 1200
    assert defense.base_travel_time == 1800


@pytest.mark.django_db
def test_launch_mission_default_roundtrip_40m_and_defense_30m(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="mission_travel_check", password="pass123")
    manor = ensure_manor(user)
    guest_tpl = GuestTemplate.objects.create(
        key="travel_zero_agility_guest",
        name="零敏测试门客",
        rarity="blue",
        archetype="military",
        base_attack=10,
        base_defense=10,
        base_intellect=10,
        base_agility=0,
        base_luck=10,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=guest_tpl,
        level=1,
        agility=0,
    )
    offense_mission = MissionTemplate.objects.create(
        key="travel_default_offense",
        name="默认进攻任务",
        is_defense=False,
        guest_only=True,
    )
    defense_mission = MissionTemplate.objects.create(
        key="travel_default_defense",
        name="默认防守任务",
        is_defense=True,
        base_travel_time=DEFAULT_DEFENSE_MISSION_BASE_TRAVEL_TIME,
    )

    monkeypatch.setattr(
        "gameplay.services.missions_impl.mission_followups.try_prepare_launch_report",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "gameplay.services.missions_impl.mission_followups.dispatch_complete_mission_task",
        lambda *args, **kwargs: None,
    )

    offense_run = launch_mission(manor, offense_mission, [guest.id], {})
    assert offense_run.travel_time == 1200
    offense_total_seconds = round((offense_run.return_at - offense_run.started_at).total_seconds())
    assert 2395 <= offense_total_seconds <= 2405

    defense_run = launch_mission(manor, defense_mission, [], {})
    assert defense_run.travel_time == 1800
    defense_total_seconds = round((defense_run.return_at - defense_run.started_at).total_seconds())
    assert 1795 <= defense_total_seconds <= 1805
