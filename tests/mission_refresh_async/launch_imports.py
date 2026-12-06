from __future__ import annotations

from types import SimpleNamespace

import pytest

import gameplay.services.missions_impl.execution as mission_execution
import gameplay.services.missions_impl.launch_post_actions as mission_launch_post_actions
from tests.mission_refresh_async.support import missing_module_error, patch_import


def test_import_launch_post_action_tasks_falls_back_on_import_error(monkeypatch):
    patch_import(
        monkeypatch,
        lambda name, globals, locals, fromlist, level, original_import: (
            (_ for _ in ()).throw(missing_module_error(name))
            if name in {"battle.tasks", "gameplay.tasks"}
            else original_import(name, globals, locals, fromlist, level)
        ),
    )

    generate_report_task, complete_mission_task = mission_launch_post_actions.import_launch_post_action_tasks(
        logger=mission_execution.logger
    )

    assert generate_report_task is None
    assert complete_mission_task is None


def test_import_launch_post_action_tasks_nested_import_error_bubbles_up(monkeypatch):
    patch_import(
        monkeypatch,
        lambda name, globals, locals, fromlist, level, original_import: (
            (_ for _ in ()).throw(missing_module_error("celery", target="celery"))
            if name == "battle.tasks"
            else original_import(name, globals, locals, fromlist, level)
        ),
    )

    with pytest.raises(ModuleNotFoundError, match="celery"):
        mission_launch_post_actions.import_launch_post_action_tasks(logger=mission_execution.logger)


def test_import_launch_post_action_tasks_unexpected_import_error_bubbles_up(monkeypatch):
    def _handler(name, globals, locals, fromlist, level, original_import):
        if name == "battle.tasks":
            return SimpleNamespace(generate_report_task=object())
        if name == "gameplay.tasks":
            raise RuntimeError("broken gameplay task import")
        return original_import(name, globals, locals, fromlist, level)

    patch_import(monkeypatch, _handler)

    with pytest.raises(RuntimeError, match="broken gameplay task import"):
        mission_launch_post_actions.import_launch_post_action_tasks(logger=mission_execution.logger)


@pytest.mark.django_db
def test_attach_run_report_if_empty_deletes_unattached_duplicate_report(django_user_model):
    from django.utils import timezone

    from battle.models import BattleReport
    from gameplay.models import MissionRun, MissionTemplate
    from gameplay.services.manor.core import ensure_manor

    user = django_user_model.objects.create_user(username="mission_attach_cas_user", password="pass")
    manor = ensure_manor(user)
    mission = MissionTemplate.objects.create(key="m_attach_cas", name="CAS任务", guest_only=True)
    now = timezone.now()
    existing_report = BattleReport.objects.create(
        manor=manor, opponent_name="d", winner="attacker", starts_at=now, completed_at=now
    )
    duplicate_report = BattleReport.objects.create(
        manor=manor, opponent_name="d", winner="attacker", starts_at=now, completed_at=now
    )
    run = MissionRun.objects.create(manor=manor, mission=mission, battle_report=existing_report)

    mission_launch_post_actions.attach_run_report_if_empty(run, duplicate_report, mission_run_model=MissionRun)
    assert not BattleReport.objects.filter(pk=duplicate_report.pk).exists()
    assert BattleReport.objects.filter(pk=existing_report.pk).exists()

    # Re-attaching the report already bound to the run must not delete it.
    mission_launch_post_actions.attach_run_report_if_empty(run, existing_report, mission_run_model=MissionRun)
    assert BattleReport.objects.filter(pk=existing_report.pk).exists()


@pytest.mark.django_db
def test_mission_victory_loyalty_granted_once_on_completion_and_not_on_retreat(django_user_model):
    from django.utils import timezone

    from battle.models import BattleReport
    from gameplay.models import MissionRun, MissionTemplate
    from gameplay.services.manor.core import ensure_manor
    from gameplay.services.missions_impl.sync_report import generate_sync_battle_report
    from guests.models import Guest, GuestStatus, GuestTemplate

    user = django_user_model.objects.create_user(username="mission_loyalty_user", password="pass")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key="mission_loyalty_tpl",
        name="忠诚测试门客",
        archetype="military",
        rarity="blue",
        base_attack=200,
        base_intellect=100,
        base_defense=150,
        base_agility=100,
        base_luck=50,
        base_hp=2000,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        level=50,
        force=800,
        defense_stat=500,
        current_hp=2000,
        loyalty=50,
        status=GuestStatus.DEPLOYED,
    )
    mission = MissionTemplate.objects.create(key="m_loyalty_offense", name="讨伐忠诚", guest_only=True)

    # Pre-generating a winning report must NOT grant loyalty early.
    pregenerated = generate_sync_battle_report(
        manor=manor,
        mission=mission,
        guests=[guest],
        loadout={},
        defender_setup={"guest_keys": [], "troop_loadout": {}},
        travel_seconds=60,
        seed=7,
    )
    assert pregenerated.winner == "attacker"
    guest.refresh_from_db(fields=["loyalty"])
    assert guest.loyalty == 50

    # Retreating with a pre-generated victory report must NOT grant loyalty.
    retreat_run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        battle_report=pregenerated,
        is_retreating=True,
        return_at=timezone.now(),
    )
    retreat_run.guests.add(guest)
    assert mission_execution.finalize_mission_run(retreat_run) is True
    guest.refresh_from_db(fields=["loyalty", "status"])
    assert guest.loyalty == 50
    assert guest.status == GuestStatus.IDLE

    # Defeat must NOT grant loyalty.
    now = timezone.now()
    loss_report = BattleReport.objects.create(
        manor=manor,
        opponent_name=mission.name,
        battle_type="task",
        winner="defender",
        attacker_team=[{"guest_id": guest.id, "remaining_hp": 0}],
        defender_team=[],
        losses={"attacker": {"hp_updates": {str(guest.id): 0}}, "defender": {}},
        drops={},
        starts_at=now,
        completed_at=now,
    )
    loss_run = MissionRun.objects.create(manor=manor, mission=mission, battle_report=loss_report, return_at=now)
    loss_run.guests.add(guest)
    assert mission_execution.finalize_mission_run(loss_run) is True
    guest.refresh_from_db(fields=["loyalty"])
    assert guest.loyalty == 50

    # Terminal victory grants +1 loyalty exactly ONCE (idempotent on repeat finalize).
    guest.status = GuestStatus.DEPLOYED
    guest.save(update_fields=["status"])
    win_report = BattleReport.objects.create(
        manor=manor,
        opponent_name=mission.name,
        battle_type="task",
        winner="attacker",
        attacker_team=[{"guest_id": guest.id, "remaining_hp": 1500}],
        defender_team=[],
        losses={"attacker": {"hp_updates": {str(guest.id): 1500}}, "defender": {}},
        drops={},
        starts_at=now,
        completed_at=now,
    )
    win_run = MissionRun.objects.create(manor=manor, mission=mission, battle_report=win_report, return_at=now)
    win_run.guests.add(guest)
    assert mission_execution.finalize_mission_run(win_run) is True
    assert mission_execution.finalize_mission_run(win_run) is False
    guest.refresh_from_db(fields=["loyalty"])
    assert guest.loyalty == 51

    # Defense victory also defers loyalty until terminal settlement and grants +1 once.
    weak_enemy_tpl = GuestTemplate.objects.create(
        key="mission_loyalty_weak_enemy",
        name="弱敌",
        archetype="military",
        rarity="gray",
        base_attack=1,
        base_intellect=1,
        base_defense=1,
        base_agility=1,
        base_luck=1,
        base_hp=10,
    )
    defense_mission = MissionTemplate.objects.create(
        key="m_loyalty_defense",
        name="守城忠诚",
        is_defense=True,
        enemy_guests=[{"key": weak_enemy_tpl.key}],
        enemy_troops={},
        enemy_technology={"guest_level": 1},
    )
    defense_report = generate_sync_battle_report(
        manor=manor,
        mission=defense_mission,
        guests=[guest],
        loadout={},
        defender_setup={},
        travel_seconds=0,
        seed=9,
    )
    assert defense_report.winner == "defender"
    guest.refresh_from_db(fields=["loyalty"])
    assert guest.loyalty == 51
    defense_run = MissionRun.objects.create(
        manor=manor,
        mission=defense_mission,
        battle_report=defense_report,
        return_at=now,
    )
    assert mission_execution.finalize_mission_run(defense_run) is True
    assert mission_execution.finalize_mission_run(defense_run) is False
    guest.refresh_from_db(fields=["loyalty"])
    assert guest.loyalty == 52
