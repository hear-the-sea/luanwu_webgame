from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace

import pytest
from django.utils import timezone

from battle.models import BattleReport, TroopTemplate
from battle.tasks import _attach_report_to_mission_run, _delete_report_if_unattached, generate_report_task
from gameplay.models import InventoryItem, ItemTemplate, Message, MissionRun, MissionTemplate, PlayerTroop
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions import finalize_mission_run, launch_mission, request_retreat
from gameplay.services.missions_impl import finalization_helpers, launch_resilience, mission_followups
from gameplay.services.missions_impl.finalization_helpers import (
    build_mission_drops_with_salvage,
    extract_report_guest_state,
    return_attacker_troops_after_mission,
)
from guests.models import Guest, GuestStatus, GuestTemplate
from guests.query_utils import guest_template_rarity_rank_case


def test_extract_report_guest_state_rejects_invalid_hp_update_payload():
    report = SimpleNamespace(
        losses={"attacker": {"hp_updates": {"guest-1": "bad"}}},
        attacker_team=[],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report hp update payload"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_invalid_team_entry():
    report = SimpleNamespace(
        losses={},
        attacker_team=[{"guest_id": "x", "remaining_hp": 10}],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report team entry"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_negative_hp_update():
    report = SimpleNamespace(
        losses={"attacker": {"hp_updates": {1: -1}}},
        attacker_team=[],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report hp update payload"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_non_positive_hp_update_guest_id():
    report = SimpleNamespace(
        losses={"attacker": {"hp_updates": {0: 10}}},
        attacker_team=[],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report hp update payload"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_invalid_losses_container():
    report = SimpleNamespace(
        losses="bad-losses",
        attacker_team=[],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report.losses"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_missing_losses_container():
    report = SimpleNamespace(
        losses=None,
        attacker_team=[],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report.losses"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_invalid_team_entries_container():
    report = SimpleNamespace(
        losses={},
        attacker_team="bad-team",
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report.team_entries"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_missing_team_entries_container():
    report = SimpleNamespace(
        losses={},
        attacker_team=None,
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report.team_entries"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_non_mapping_team_entry():
    report = SimpleNamespace(
        losses={},
        attacker_team=["bad-entry"],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report team entry"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_negative_team_entry_hp():
    report = SimpleNamespace(
        losses={},
        attacker_team=[{"guest_id": 1, "remaining_hp": -1}],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report team entry"):
        extract_report_guest_state(report, "attacker")


def test_extract_report_guest_state_rejects_non_positive_team_entry_guest_id():
    report = SimpleNamespace(
        losses={},
        attacker_team=[{"guest_id": 0, "remaining_hp": 10}],
        defender_team=[],
    )

    with pytest.raises(AssertionError, match="invalid mission report team entry"):
        extract_report_guest_state(report, "attacker")


def test_return_attacker_troops_after_mission_rejects_invalid_troop_loadout():
    locked_run = SimpleNamespace(
        mission=SimpleNamespace(is_defense=False),
        troop_loadout="bad-loadout",
        is_retreating=False,
        manor=SimpleNamespace(id=1),
        id=11,
    )

    with pytest.raises(AssertionError, match="invalid mission troop_loadout"):
        return_attacker_troops_after_mission(
            locked_run, report=None, logger=SimpleNamespace(warning=lambda *_a, **_k: None)
        )


def test_return_attacker_troops_after_mission_and_batch_skip_all_zero_loadout_without_warning(caplog):
    from gameplay.services.recruitment import troops as recruitment_troops

    warnings: list[str] = []
    locked_run = SimpleNamespace(
        mission=SimpleNamespace(is_defense=False),
        troop_loadout={"scout": 0, "archer": 0, "arrow_god": 0},
        is_retreating=False,
        manor=SimpleNamespace(id=1),
        id=12,
    )

    with caplog.at_level("WARNING", logger=recruitment_troops.logger.name):
        return_attacker_troops_after_mission(
            locked_run,
            report=SimpleNamespace(losses={"attacker": {"casualties": []}}),
            logger=SimpleNamespace(warning=lambda msg, *_a, **_k: warnings.append(msg)),
        )
        recruitment_troops._return_surviving_troops_batch(
            SimpleNamespace(id=1),
            {"scout": 0, "archer": 0, "arrow_god": 0},
            report=SimpleNamespace(losses={"attacker": {"casualties": []}}),
        )

    assert warnings == []
    assert "没有存活护院需要归还" not in caplog.text


def test_build_mission_drops_with_salvage_rejects_invalid_report_drops():
    locked_run = SimpleNamespace(mission=SimpleNamespace(is_defense=False, drop_table={}), id=12)
    report = SimpleNamespace(drops="bad-drops")

    with pytest.raises(AssertionError, match="invalid mission report.drops"):
        build_mission_drops_with_salvage(
            locked_run,
            report,
            "attacker",
            logger=SimpleNamespace(),
            resolve_defense_drops_if_missing=lambda *_a, **_k: {},
        )


def test_build_mission_drops_with_salvage_rejects_missing_report_drops():
    locked_run = SimpleNamespace(mission=SimpleNamespace(is_defense=False, drop_table={}), id=13)
    report = SimpleNamespace(drops=None)

    with pytest.raises(AssertionError, match="invalid mission report.drops"):
        build_mission_drops_with_salvage(
            locked_run,
            report,
            "attacker",
            logger=SimpleNamespace(),
            resolve_defense_drops_if_missing=lambda *_a, **_k: {},
        )


@pytest.mark.django_db
def test_build_defense_report_if_needed_uses_all_idle_defenders_only(django_user_model):
    user = django_user_model.objects.create_user(username="mission_defense_idle_only", password="pass12345")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key="mission_defense_idle_only_tpl",
        name="防守任务门客",
        archetype="military",
        rarity="green",
        base_attack=120,
        base_intellect=90,
        base_defense=100,
        base_agility=90,
        base_luck=50,
        base_hp=1500,
    )
    idle_guest_1 = Guest.objects.create(
        manor=manor,
        template=template,
        status=GuestStatus.IDLE,
        level=20,
        force=200,
        intellect=90,
        defense_stat=110,
        agility=95,
        current_hp=1200,
    )
    idle_guest_2 = Guest.objects.create(
        manor=manor,
        template=template,
        status=GuestStatus.IDLE,
        level=18,
        force=180,
        intellect=88,
        defense_stat=108,
        agility=92,
        current_hp=1180,
    )
    Guest.objects.create(
        manor=manor,
        template=template,
        status=GuestStatus.WORKING,
        level=22,
        force=210,
        intellect=91,
        defense_stat=109,
        agility=93,
        current_hp=1190,
    )
    Guest.objects.create(
        manor=manor,
        template=template,
        status=GuestStatus.INJURED,
        level=16,
        force=150,
        intellect=80,
        defense_stat=90,
        agility=85,
        current_hp=700,
    )
    troop_template = TroopTemplate.objects.create(key="mission_defense_idle_only_guard", name="守方护院")
    PlayerTroop.objects.create(manor=manor, troop_template=troop_template, count=6)

    mission = SimpleNamespace(is_defense=True, name="防守任务")
    locked_run = SimpleNamespace(
        battle_report=None,
        is_retreating=False,
        mission=mission,
        manor=manor,
        id=99,
        save=lambda **_kwargs: None,
    )
    captured: dict[str, object] = {}

    def _fake_generate_sync_battle_report(**kwargs):
        captured["guest_ids"] = [guest.id for guest in kwargs["guests"]]
        captured["loadout"] = kwargs["loadout"]
        return SimpleNamespace(id=99)

    report = finalization_helpers.build_defense_report_if_needed(
        locked_run,
        guest_template_rarity_rank_case=guest_template_rarity_rank_case,
        generate_sync_battle_report=_fake_generate_sync_battle_report,
    )

    assert report.id == 99
    assert captured["guest_ids"] == [idle_guest_1.id, idle_guest_2.id]
    assert captured["loadout"] == {"mission_defense_idle_only_guard": 6}


def _create_offense_fallback_fixtures(django_user_model, *, username: str):
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    manor = ensure_manor(user)
    manor.action_points = 100
    manor.save(update_fields=["action_points"])

    hero_tpl = GuestTemplate.objects.create(
        key=f"{username}_hero_tpl",
        name="精锐门客",
        archetype="military",
        rarity="purple",
        base_attack=500,
        base_intellect=120,
        base_defense=300,
        base_agility=200,
        base_luck=80,
        base_hp=5000,
    )
    enemy_tpl = GuestTemplate.objects.create(
        key=f"{username}_enemy_tpl",
        name="弱小守卫",
        archetype="military",
        rarity="gray",
        base_attack=10,
        base_intellect=10,
        base_defense=10,
        base_agility=10,
        base_luck=10,
        base_hp=50,
    )
    chest_tpl = ItemTemplate.objects.create(
        key=f"mission_chest_v3_{username}",
        name="测试宝箱",
        effect_type=ItemTemplate.EffectType.TOOL,
    )
    mission = MissionTemplate.objects.create(
        key=f"{username}_offense_mission",
        name="进攻兜底测试任务",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
        is_defense=False,
        guest_only=False,
        enemy_guests=[{"key": enemy_tpl.key}],
        enemy_troops={},
        enemy_technology={"guest_level": 1},
        drop_table={"silver": 12000, chest_tpl.key: 1},
        base_travel_time=600,
        daily_limit=5,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=hero_tpl,
        status=GuestStatus.IDLE,
        level=60,
        force=600,
        intellect=150,
        defense_stat=350,
        agility=240,
        current_hp=5000,
    )
    return manor, mission, guest, hero_tpl, chest_tpl


@pytest.mark.django_db
def test_finalize_offense_mission_without_report_falls_back_sync_using_frozen_snapshot(
    django_user_model, monkeypatch, caplog
):
    manor, mission, guest, _hero_tpl, chest_tpl = _create_offense_fallback_fixtures(
        django_user_model, username="offense_fallback_snapshot"
    )
    silver_before = manor.silver
    queued_report_kwargs: list[dict] = []

    def _capture_async(task, *args, **kwargs):
        if getattr(task, "name", "") == "battle.generate_report":
            queued_report_kwargs.append(dict(kwargs.get("kwargs") or {}))
        return True

    monkeypatch.setattr(launch_resilience, "should_force_sync_launch_report", lambda **_kwargs: False)
    monkeypatch.setattr(mission_followups, "safe_apply_async", _capture_async)

    run = launch_mission(manor, mission, [guest.id], {})
    assert run.battle_report_id is None
    assert len(queued_report_kwargs) == 1
    assert run.guest_snapshots

    # 出征后故意把门客面板大幅削弱，验证返程兜底补算仍严格采用出发冻结快照
    guest.force = 1
    guest.defense_stat = 1
    guest.current_hp = 1
    guest.save(update_fields=["force", "defense_stat", "current_hp"])

    with caplog.at_level("WARNING"):
        assert finalize_mission_run(run, now=timezone.now()) is True

    run.refresh_from_db()
    manor.refresh_from_db()
    guest.refresh_from_db()

    assert run.status == MissionRun.Status.COMPLETED
    assert run.battle_report_id is not None
    assert run.battle_report.winner == "attacker"
    assert run.guest_snapshots == []
    assert guest.status == GuestStatus.IDLE
    assert manor.silver == silver_before + 12000
    assert InventoryItem.objects.get(manor=manor, template=chest_tpl).quantity == 1
    assert Message.objects.filter(manor=manor, battle_report=run.battle_report).exists()
    assert any("进攻战报缺失，执行同步兜底补算" in rec.message for rec in caplog.records)


@pytest.mark.django_db
def test_finalize_offense_fallback_then_immediate_redispatch_and_late_async_report_isolated(
    django_user_model, monkeypatch
):
    manor, mission, guest, _hero_tpl, chest_tpl = _create_offense_fallback_fixtures(
        django_user_model, username="offense_fallback_redispatch"
    )
    queued_report_kwargs: list[dict] = []

    def _capture_async(task, *args, **kwargs):
        if getattr(task, "name", "") == "battle.generate_report":
            queued_report_kwargs.append(dict(kwargs.get("kwargs") or {}))
        return True

    monkeypatch.setattr(launch_resilience, "should_force_sync_launch_report", lambda **_kwargs: False)
    monkeypatch.setattr(mission_followups, "safe_apply_async", _capture_async)

    # 第 1 次出征：异步战报被积压未执行，返程同步兜底补算并正常发箱
    run_1 = launch_mission(manor, mission, [guest.id], {})
    assert run_1.battle_report_id is None
    assert finalize_mission_run(run_1, now=timezone.now()) is True
    run_1.refresh_from_db()
    original_report_id = run_1.battle_report_id
    assert original_report_id is not None
    assert InventoryItem.objects.get(manor=manor, template=chest_tpl).quantity == 1

    # 玩家立刻用同一名门客重新出征第 2 次
    guest.refresh_from_db()
    assert guest.status == GuestStatus.IDLE
    run_2 = launch_mission(manor, mission, [guest.id], {})
    guest.refresh_from_db()
    assert run_2.status == MissionRun.Status.ACTIVE
    assert guest.status == GuestStatus.DEPLOYED

    # 此时第 1 次出征滞后的异步 generate_report_task 才到达：必须静默跳过且零污染第 2 次出征
    report_count_before = BattleReport.objects.count()
    late_result = generate_report_task.run(**queued_report_kwargs[0])
    assert late_result is None
    assert BattleReport.objects.count() == report_count_before

    # 即便异步任务在完成瞬间已产出战报并试图回挂 run_1，也必须被拒绝并清理孤儿战报
    orphan_report = BattleReport.objects.create(
        manor=manor,
        opponent_name=mission.name,
        battle_type="task",
        winner="attacker",
        attacker_team=[],
        defender_team=[],
        losses={},
        drops={},
        starts_at=timezone.now(),
        completed_at=timezone.now(),
    )
    assert _attach_report_to_mission_run(run_1.id, orphan_report.id) is None
    _delete_report_if_unattached(orphan_report.id)
    assert not BattleReport.objects.filter(pk=orphan_report.id).exists()

    run_1.refresh_from_db()
    run_2.refresh_from_db()
    guest.refresh_from_db()
    assert run_1.battle_report_id == original_report_id
    assert run_2.status == MissionRun.Status.ACTIVE
    assert guest.status == GuestStatus.DEPLOYED
    assert InventoryItem.objects.get(manor=manor, template=chest_tpl).quantity == 1


@pytest.mark.django_db
def test_finalize_retreat_without_report_skips_fallback_and_allows_redispatch(django_user_model, monkeypatch):
    manor, mission, guest, _hero_tpl, chest_tpl = _create_offense_fallback_fixtures(
        django_user_model, username="offense_fallback_retreat"
    )
    troop_tpl = TroopTemplate.objects.create(key="offense_fallback_retreat_troop", name="刀客")
    PlayerTroop.objects.create(manor=manor, troop_template=troop_tpl, count=20)
    monkeypatch.setattr(launch_resilience, "should_force_sync_launch_report", lambda **_kwargs: False)
    monkeypatch.setattr(mission_followups, "safe_apply_async", lambda *_a, **_k: True)

    run_1 = launch_mission(manor, mission, [guest.id], {troop_tpl.key: 10})
    assert run_1.battle_report_id is None
    assert PlayerTroop.objects.get(manor=manor, troop_template=troop_tpl).count == 10

    request_retreat(run_1)
    assert finalize_mission_run(run_1, now=timezone.now()) is True
    run_1.refresh_from_db()
    guest.refresh_from_db()
    assert run_1.status == MissionRun.Status.COMPLETED
    assert run_1.battle_report_id is None
    assert guest.status == GuestStatus.IDLE
    assert PlayerTroop.objects.get(manor=manor, troop_template=troop_tpl).count == 20
    assert not InventoryItem.objects.filter(manor=manor, template=chest_tpl).exists()

    # 撤退后立刻重新出征，返程同步兜底正常产出战报与宝箱
    run_2 = launch_mission(manor, mission, [guest.id], {troop_tpl.key: 10})
    assert finalize_mission_run(run_2, now=timezone.now()) is True
    run_2.refresh_from_db()
    assert run_2.battle_report_id is not None
    assert InventoryItem.objects.get(manor=manor, template=chest_tpl).quantity == 1


@pytest.mark.django_db
def test_finalize_offense_fallback_with_concurrent_second_squad_isolated(django_user_model, monkeypatch):
    manor, mission, guest_1, hero_tpl, chest_tpl = _create_offense_fallback_fixtures(
        django_user_model, username="offense_fallback_multi_squad"
    )
    guest_2 = Guest.objects.create(
        manor=manor,
        template=hero_tpl,
        status=GuestStatus.IDLE,
        level=60,
        force=600,
        intellect=150,
        defense_stat=350,
        agility=240,
        current_hp=5000,
    )
    monkeypatch.setattr(launch_resilience, "should_force_sync_launch_report", lambda **_kwargs: False)
    monkeypatch.setattr(mission_followups, "safe_apply_async", lambda *_a, **_k: True)

    run_1 = launch_mission(manor, mission, [guest_1.id], {})
    run_2 = launch_mission(manor, mission, [guest_2.id], {})
    assert run_1.battle_report_id is None
    assert run_2.battle_report_id is None

    assert finalize_mission_run(run_1, now=timezone.now()) is True
    run_1.refresh_from_db()
    run_2.refresh_from_db()
    guest_1.refresh_from_db()
    guest_2.refresh_from_db()

    assert run_1.status == MissionRun.Status.COMPLETED
    assert run_1.battle_report_id is not None
    assert guest_1.status == GuestStatus.IDLE
    assert run_2.status == MissionRun.Status.ACTIVE
    assert run_2.battle_report_id is None
    assert guest_2.status == GuestStatus.DEPLOYED
    assert InventoryItem.objects.get(manor=manor, template=chest_tpl).quantity == 1


@pytest.mark.django_db
def test_build_offense_fallback_uses_started_at_for_jingyanggang_night_bonus(django_user_model):
    manor, mission, guest, _hero_tpl, _chest_tpl = _create_offense_fallback_fixtures(
        django_user_model, username="offense_fallback_night"
    )
    mission.key = "jingyanggang"
    mission.save(update_fields=["key"])

    # 2026-12-09 23:00 CST == 2026-12-09 15:00 UTC（夜间区间 22:00-06:00）
    night_start = datetime(2026, 12, 9, 15, 0, 0, tzinfo=dt_timezone.utc)
    locked_run = SimpleNamespace(
        id=555,
        manor_id=manor.id,
        manor=manor,
        mission=mission,
        battle_report=None,
        is_retreating=False,
        guest_snapshots=[],
        guests=Guest.objects.filter(pk=guest.pk),
        troop_loadout={},
        travel_time=600,
        started_at=night_start,
        save=lambda **_kwargs: None,
    )
    captured: dict[str, object] = {}

    def _fake_generate_sync_battle_report(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id=555)

    report = finalization_helpers.build_defense_report_if_needed(
        locked_run,
        guest_template_rarity_rank_case=guest_template_rarity_rank_case,
        generate_sync_battle_report=_fake_generate_sync_battle_report,
    )
    assert report.id == 555
    assert captured["validate_attacker_troop_capacity"] is False
    assert captured["defender_setup"]["guest_stat_multipliers"] == {"task_jingyang_tiger": {"hp": 2, "attack": 1.5}}
