"""个人任务、个人踢馆与个人侦察共享 5 支部队出征上限测试（防守任务不占上限）。"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

import gameplay.services.missions_impl.execution as mission_execution
import gameplay.services.raid.scout as scout_service
from battle.models import TroopTemplate
from core.exceptions import MissionConcurrentLimitError, RaidStartError, ScoutStartError
from gameplay.constants import MAX_CONCURRENT_PERSONAL_EXPEDITIONS, PVPConstants
from gameplay.models import MissionRun, MissionTemplate, PlayerTroop, RaidRun, ScoutRecord
from gameplay.services.expedition_limits import get_active_personal_expedition_count, get_personal_expedition_usage
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions import launch_mission
from gameplay.services.raid.combat import runs as combat_runs
from gameplay.services.raid.combat.travel import get_active_raid_count
from guests.models import Guest, GuestStatus, GuestTemplate


def _make_guest(manor, suffix: str) -> Guest:
    template, _ = GuestTemplate.objects.get_or_create(
        key=f"shared_exp_limit_tpl_{suffix}",
        defaults={
            "name": f"共享上限门客{suffix}",
            "archetype": "military",
            "rarity": "green",
            "base_attack": 100,
            "base_intellect": 80,
            "base_defense": 90,
            "base_agility": 70,
            "base_luck": 50,
            "base_hp": 1200,
        },
    )
    return Guest.objects.create(manor=manor, template=template, level=20, status=GuestStatus.IDLE)


def _make_mission(suffix: str, *, is_defense: bool = False) -> MissionTemplate:
    return MissionTemplate.objects.create(
        key=f"shared_exp_limit_mission_{suffix}_{uuid.uuid4().hex[:6]}",
        name=f"共享上限任务{suffix}",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
        is_defense=is_defense,
        guest_only=True,
        daily_limit=10,
    )


def _give_scouts(manor, count: int) -> PlayerTroop:
    scout_template, _ = TroopTemplate.objects.get_or_create(
        key=PVPConstants.SCOUT_TROOP_KEY,
        defaults={"name": "探子"},
    )
    troop, _ = PlayerTroop.objects.update_or_create(
        manor=manor,
        troop_template=scout_template,
        defaults={"count": count},
    )
    return troop


def _patch_mission_async(monkeypatch) -> None:
    monkeypatch.setattr(
        mission_execution.mission_followups,
        "import_launch_post_action_tasks",
        lambda **_kwargs: (None, None),
    )
    monkeypatch.setattr(
        mission_execution.mission_followups,
        "try_prepare_launch_report",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        mission_execution.mission_followups,
        "dispatch_complete_mission_task",
        lambda *_args, **_kwargs: None,
    )


@pytest.mark.django_db
def test_personal_expedition_usage_counts_all_active_personal_types_and_ignores_finished(django_user_model):
    attacker = ensure_manor(django_user_model.objects.create_user(username="shared_usage_attacker", password="pass123"))
    defender = ensure_manor(django_user_model.objects.create_user(username="shared_usage_defender", password="pass123"))
    other = ensure_manor(django_user_model.objects.create_user(username="shared_usage_other", password="pass123"))
    now = timezone.now()

    offense_mission = _make_mission("offense")
    defense_mission = _make_mission("defense", is_defense=True)

    # 进行中：1 普通任务 + 1 防守任务（不占槽位） + 1 踢馆 + 1 返程侦察 = 3 / 5
    MissionRun.objects.create(manor=attacker, mission=offense_mission, status=MissionRun.Status.ACTIVE)
    MissionRun.objects.create(manor=attacker, mission=defense_mission, status=MissionRun.Status.ACTIVE)
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.BATTLING)
    ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.RETURNING,
        was_retreated=True,
        complete_at=now,
        return_at=now + timedelta(seconds=30),
    )

    # 已结束与其他庄园记录不得计入
    MissionRun.objects.create(manor=attacker, mission=offense_mission, status=MissionRun.Status.COMPLETED)
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.COMPLETED)
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.FAILED)
    ScoutRecord.objects.create(attacker=attacker, defender=defender, status=ScoutRecord.Status.SUCCESS, complete_at=now)
    ScoutRecord.objects.create(attacker=attacker, defender=defender, status=ScoutRecord.Status.FAILED, complete_at=now)
    MissionRun.objects.create(manor=other, mission=offense_mission, status=MissionRun.Status.ACTIVE)

    usage = get_personal_expedition_usage(attacker)
    assert usage.limit == MAX_CONCURRENT_PERSONAL_EXPEDITIONS == 5
    assert usage.missions == 1
    assert usage.raids == 1
    assert usage.scouts == 1
    assert usage.total == 3
    assert usage.remaining == 2
    assert usage.is_full is False
    assert get_active_personal_expedition_count(attacker) == 3
    # 免战牌/迁移依赖的踢馆单系统计数保持仅统计踢馆
    assert get_active_raid_count(attacker) == 1


@pytest.mark.django_db(transaction=True)
def test_mission_raid_and_scout_share_limit_of_five(django_user_model, monkeypatch):
    attacker = ensure_manor(django_user_model.objects.create_user(username="shared_cap_attacker", password="pass123"))
    defender = ensure_manor(django_user_model.objects.create_user(username="shared_cap_defender", password="pass123"))
    attacker.newbie_protection_until = None
    attacker.save(update_fields=["newbie_protection_until"])
    defender.newbie_protection_until = None
    defender.save(update_fields=["newbie_protection_until"])

    _patch_mission_async(monkeypatch)
    monkeypatch.setattr(scout_service, "can_attack_target", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(scout_service, "check_scout_cooldown", lambda *_args, **_kwargs: (False, None))
    monkeypatch.setattr(scout_service, "calculate_scout_success_rate", lambda *_args, **_kwargs: 0.5)
    monkeypatch.setattr(scout_service, "calculate_scout_travel_time", lambda *_args, **_kwargs: 30)
    monkeypatch.setattr(scout_service.scout_followups, "schedule_scout_completion", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_runs, "_send_raid_incoming_message", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_runs, "_dispatch_raid_battle_task", lambda *_args, **_kwargs: None)

    offense_mission = _make_mission("cap_off")
    defense_mission = _make_mission("cap_def", is_defense=True)
    g1 = _make_guest(attacker, "g1")
    g2 = _make_guest(attacker, "g2")
    g3 = _make_guest(attacker, "g3")
    g4 = _make_guest(attacker, "g4")
    g5 = _make_guest(attacker, "g5")
    g6 = _make_guest(attacker, "g6")
    scout_troop = _give_scouts(attacker, 5)

    # 占满 5 个共享槽位：2 个人任务 + 2 个人踢馆 + 1 个人侦察
    mission_run = launch_mission(attacker, offense_mission, [g1.pk], {})
    launch_mission(attacker, offense_mission, [g2.pk], {})
    raid_run = combat_runs.start_raid(attacker, defender, [g3.pk], {})
    combat_runs.start_raid(attacker, defender, [g4.pk], {})
    scout_record = scout_service.start_scout(attacker, defender)
    assert get_active_personal_expedition_count(attacker) == 5

    attacker.refresh_from_db()
    ap_before = attacker.action_points
    scout_troop.refresh_from_db()
    scouts_before = scout_troop.count

    # 第 6 支：普通个人任务被拦，不扣行动力、不部署门客
    with pytest.raises(MissionConcurrentLimitError, match="同时最多进行 5 次出征"):
        launch_mission(attacker, offense_mission, [g5.pk], {})

    # 第 6 支：个人踢馆被拦
    with pytest.raises(RaidStartError, match="同时最多进行 5 次出征"):
        combat_runs.start_raid(attacker, defender, [g5.pk], {})

    # 第 6 支：个人侦察被拦，不扣探子
    with pytest.raises(ScoutStartError, match="同时最多进行 5 次出征"):
        scout_service.start_scout(attacker, defender)

    attacker.refresh_from_db()
    g5.refresh_from_db()
    scout_troop.refresh_from_db()
    assert attacker.action_points == ap_before
    assert g5.status == GuestStatus.IDLE
    assert scout_troop.count == scouts_before
    assert MissionRun.objects.filter(manor=attacker, status=MissionRun.Status.ACTIVE).count() == 2
    assert RaidRun.objects.filter(attacker=attacker).count() == 2
    assert ScoutRecord.objects.filter(attacker=attacker).count() == 1

    # 防守型个人任务不占用出征槽位，满 5 支时仍可直接发起且不增加占用数
    defense_run = launch_mission(attacker, defense_mission, [], {})
    assert defense_run.status == MissionRun.Status.ACTIVE
    assert get_active_personal_expedition_count(attacker) == 5

    # 释放 1 个侦察槽位后（此时仍有进行中的防守任务），占用降为 4 且可再发起踢馆
    scout_record.status = ScoutRecord.Status.SUCCESS
    scout_record.save(update_fields=["status"])
    assert get_active_personal_expedition_count(attacker) == 4

    raid_run_3 = combat_runs.start_raid(attacker, defender, [g6.pk], {})
    assert raid_run_3.pk != raid_run.pk
    assert get_active_personal_expedition_count(attacker) == 5

    # 再次满 5 支后继续拦截普通出征，释放普通任务后恢复可用
    with pytest.raises(MissionConcurrentLimitError, match="同时最多进行 5 次出征"):
        launch_mission(attacker, offense_mission, [g5.pk], {})

    mission_run.status = MissionRun.Status.COMPLETED
    mission_run.save(update_fields=["status"])
    assert get_active_personal_expedition_count(attacker) == 4


@pytest.mark.django_db
def test_tasks_map_and_raid_config_pages_display_shared_expedition_usage(manor_with_user, django_user_model):
    manor, client = manor_with_user
    defender = ensure_manor(django_user_model.objects.create_user(username="shared_ui_defender", password="pass123"))
    manor.newbie_protection_until = None
    manor.save(update_fields=["newbie_protection_until"])
    defender.newbie_protection_until = None
    defender.save(update_fields=["newbie_protection_until"])

    mission = _make_mission("ui_case")
    defense_mission = _make_mission("ui_defense", is_defense=True)
    _make_guest(manor, "ui_guest")
    now = timezone.now()

    # 2 任务 + 1 防守任务（不占名额） + 2 踢馆 + 1 侦察 = 5 / 5（已满）
    MissionRun.objects.create(manor=manor, mission=mission, status=MissionRun.Status.ACTIVE)
    MissionRun.objects.create(manor=manor, mission=mission, status=MissionRun.Status.ACTIVE)
    MissionRun.objects.create(manor=manor, mission=defense_mission, status=MissionRun.Status.ACTIVE)
    RaidRun.objects.create(attacker=manor, defender=defender, status=RaidRun.Status.MARCHING)
    RaidRun.objects.create(attacker=manor, defender=defender, status=RaidRun.Status.RETURNING)
    ScoutRecord.objects.create(
        attacker=manor,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        complete_at=now + timedelta(minutes=2),
    )

    # 任务页与普通任务详情弹窗
    tasks_resp = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")
    assert tasks_resp.status_code == 200
    assert tasks_resp.context["active_expedition_count"] == 5
    assert tasks_resp.context["max_expeditions"] == 5
    assert tasks_resp.context["expedition_limit_reached"] is True
    tasks_body = tasks_resp.content.decode("utf-8")
    assert "data-personal-expedition-usage" not in tasks_body
    assert "data-modal-expedition-usage" not in tasks_body
    assert "出征部队 5 / 5" not in tasks_body
    assert "个人任务、踢馆、侦察共享同时出征上限" not in tasks_body
    assert "出征部队已满（5/5）" in tasks_body

    # 防守任务详情弹窗在 5/5 满额时仍允许直接接受任务
    defense_tasks_resp = client.get(reverse("gameplay:tasks") + f"?mission={defense_mission.key}")
    assert defense_tasks_resp.status_code == 200
    defense_body = defense_tasks_resp.content.decode("utf-8")
    assert "不占出征上限" in defense_body
    assert "接受任务" in defense_body
    assert "出征部队已满（5/5）" not in defense_body

    # 世界地图页
    map_resp = client.get(reverse("gameplay:map"))
    assert map_resp.status_code == 200
    assert map_resp.context["active_expedition_count"] == 5
    assert map_resp.context["expedition_limit_reached"] is True
    map_body = map_resp.content.decode("utf-8")
    assert "出征部队：<strong data-personal-expedition-usage>5 / 5</strong>" in map_body
    assert "出征部队已达上限（5 / 5）" in map_body

    # 踢馆配置页
    raid_cfg_resp = client.get(reverse("gameplay:raid_config", kwargs={"target_id": defender.id}))
    assert raid_cfg_resp.status_code == 200
    assert raid_cfg_resp.context["active_expedition_count"] == 5
    assert raid_cfg_resp.context["expedition_limit_reached"] is True
    raid_cfg_body = raid_cfg_resp.content.decode("utf-8")
    assert 'data-expedition-limit-reached="1"' in raid_cfg_body
    assert "<dd data-personal-expedition-usage>5 / 5</dd>" in raid_cfg_body
    assert "出征部队已达上限（5 / 5）" in raid_cfg_body

    # 侦察 API 在满 5 支时返回 400 和共享上限错误提示
    _give_scouts(manor, 2)
    scout_api_resp = client.post(
        reverse("gameplay:start_scout_api"),
        data=json.dumps({"target_id": defender.id}),
        content_type="application/json",
    )
    assert scout_api_resp.status_code == 400
    payload = scout_api_resp.json()
    assert payload["success"] is False
    assert "同时最多进行 5 次出征" in payload["error"]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_concurrent_mission_and_scout_respect_shared_expedition_limit(django_user_model, monkeypatch):
    if connection.vendor == "sqlite":
        pytest.skip("SQLite does not provide row-level select_for_update semantics for this concurrency scenario")

    attacker = ensure_manor(
        django_user_model.objects.create_user(
            username=f"shared_conc_att_{uuid.uuid4().hex[:8]}",
            password="pass123",
        )
    )
    defender = ensure_manor(
        django_user_model.objects.create_user(
            username=f"shared_conc_def_{uuid.uuid4().hex[:8]}",
            password="pass123",
        )
    )

    mission = _make_mission("conc")
    guest = _make_guest(attacker, f"conc_{uuid.uuid4().hex[:6]}")
    _give_scouts(attacker, 2)
    now = timezone.now()

    # 预先占用 4 个槽位（2 踢馆 + 2 任务），只剩 1 个共享槽位
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.MARCHING)
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.RETURNING)
    MissionRun.objects.create(manor=attacker, mission=mission, status=MissionRun.Status.ACTIVE)
    MissionRun.objects.create(manor=attacker, mission=mission, status=MissionRun.Status.ACTIVE)

    _patch_mission_async(monkeypatch)
    monkeypatch.setattr(scout_service, "can_attack_target", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(scout_service, "check_scout_cooldown", lambda *_args, **_kwargs: (False, None))
    monkeypatch.setattr(scout_service, "calculate_scout_success_rate", lambda *_args, **_kwargs: 0.5)
    monkeypatch.setattr(scout_service, "calculate_scout_travel_time", lambda *_args, **_kwargs: 30)
    monkeypatch.setattr(scout_service.scout_followups, "schedule_scout_completion", lambda *_args, **_kwargs: None)

    barrier = threading.Barrier(2)
    successes: list[str] = []
    errors: list[Exception] = []

    def _mission_worker() -> None:
        try:
            local_manor = type(attacker).objects.get(pk=attacker.pk)
            local_mission = MissionTemplate.objects.get(pk=mission.pk)
            barrier.wait(timeout=5)
            launch_mission(local_manor, local_mission, [guest.pk], {})
            successes.append("mission")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def _scout_worker() -> None:
        try:
            local_attacker = type(attacker).objects.get(pk=attacker.pk)
            local_defender = type(defender).objects.get(pk=defender.pk)
            barrier.wait(timeout=5)
            scout_service.start_scout(local_attacker, local_defender)
            successes.append("scout")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_mission_worker), threading.Thread(target=_scout_worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert now is not None
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], (MissionConcurrentLimitError, ScoutStartError))
    assert "同时最多进行 5 次出征" in str(errors[0])
    assert get_active_personal_expedition_count(attacker) == 5


@pytest.mark.django_db
def test_resource_node_deploy_occupy_and_reinforce_share_action_slots_and_merge_on_arrival(
    django_user_model, client, monkeypatch
):
    from core.exceptions import GameError
    from gameplay.models import MapResourceNode, ResourceNodeOccupation
    from gameplay.services.resource_nodes import (
        deploy_to_resource_node,
        finalize_resource_node_return,
        list_resource_nodes,
        process_resource_node_arrival,
        recall_resource_node_occupation,
    )

    user = django_user_model.objects.create_user(username="shared_rn_player", password="pass123")
    attacker = ensure_manor(user)
    defender = ensure_manor(django_user_model.objects.create_user(username="shared_rn_defender", password="pass123"))
    attacker.newbie_protection_until = None
    attacker.action_points = 500
    attacker.save(update_fields=["newbie_protection_until", "action_points"])
    defender.newbie_protection_until = None
    defender.save(update_fields=["newbie_protection_until"])

    _patch_mission_async(monkeypatch)
    monkeypatch.setattr(scout_service, "can_attack_target", lambda *_args, **_kwargs: (True, ""))
    monkeypatch.setattr(scout_service, "check_scout_cooldown", lambda *_args, **_kwargs: (False, None))
    monkeypatch.setattr(scout_service, "calculate_scout_success_rate", lambda *_args, **_kwargs: 0.5)
    monkeypatch.setattr(scout_service, "calculate_scout_travel_time", lambda *_args, **_kwargs: 30)
    monkeypatch.setattr(scout_service.scout_followups, "schedule_scout_completion", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_runs, "_send_raid_incoming_message", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(combat_runs, "_dispatch_raid_battle_task", lambda *_args, **_kwargs: None)

    now = timezone.now()
    offense_mission = _make_mission("rn_shared_off")
    _give_scouts(attacker, 5)

    # 先占用 3 个其他行动位：1 个人任务 + 1 踢馆 + 1 侦察 = 3/5
    MissionRun.objects.create(manor=attacker, mission=offense_mission, status=MissionRun.Status.ACTIVE)
    RaidRun.objects.create(attacker=attacker, defender=defender, status=RaidRun.Status.MARCHING)
    ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.SCOUTING,
        complete_at=now + timedelta(minutes=5),
    )

    g1 = _make_guest(attacker, "rn_g1")
    g2 = _make_guest(attacker, "rn_g2")
    g3 = _make_guest(attacker, "rn_g3")
    g4 = _make_guest(attacker, "rn_g4")
    for g in (g1, g2, g3, g4):
        g.level = 90
        g.force = 4000
        g.defense_stat = 2000
        g.current_hp = 50_000
        g.save(update_fields=["level", "force", "defense_stat", "current_hp"])

    node = MapResourceNode.objects.create(
        template_key="t1_shallow_silver",
        name="共享行动位银矿",
        tier=1,
        node_kind="silver",
        region="east",
        coordinate_x=120,
        coordinate_y=120,
        status=MapResourceNode.Status.OPEN,
        npc_cleared=True,
        base_hourly_yield={"resources": {"silver": 10_000}, "items": {}},
        initial_pool={"resources": {"silver": 90_000}, "items": {}},
        remaining_pool={"resources": {"silver": 90_000}, "items": {}},
        pool_units_total=900_000,
        pool_units_remaining=900_000,
        expires_at=now + timedelta(hours=20),
    )

    # 1) 出征野外资源点 -> 占用第 4 个行动位（4/5）
    main_occ = deploy_to_resource_node(attacker, node.pk, [g1.pk], {}, now=now)
    usage_marching = get_personal_expedition_usage(attacker)
    assert usage_marching.resource_nodes == 1
    assert usage_marching.total == 4
    assert usage_marching.is_full is False

    # 2) 抵达占领后 -> 仍占用 1 个行动位（4/5）
    arrive_t = main_occ.arrive_at
    assert process_resource_node_arrival(main_occ.pk, now=arrive_t) is True
    main_occ.refresh_from_db()
    assert main_occ.status == ResourceNodeOccupation.Status.OCCUPYING
    usage_occupying = get_personal_expedition_usage(attacker)
    assert usage_occupying.resource_nodes == 1
    assert usage_occupying.total == 4

    # 3) 派出增援 -> 额外占用第 5 个行动位（5/5）
    reinf_t = arrive_t + timedelta(minutes=1)
    reinf_occ = deploy_to_resource_node(attacker, node.pk, [g2.pk], {}, now=reinf_t)
    assert reinf_occ.is_reinforcement is True
    usage_reinf = get_personal_expedition_usage(attacker)
    assert usage_reinf.resource_nodes == 2
    assert usage_reinf.total == 5
    assert usage_reinf.is_full is True

    # 4) 5/5 满额时：个人任务、踢馆、侦察与再次增援均被统一拦截
    with pytest.raises(MissionConcurrentLimitError, match="同时最多进行 5 次出征"):
        launch_mission(attacker, offense_mission, [g3.pk], {})
    with pytest.raises(RaidStartError, match="同时最多进行 5 次出征"):
        combat_runs.start_raid(attacker, defender, [g3.pk], {})
    with pytest.raises(ScoutStartError, match="同时最多进行 5 次出征"):
        scout_service.start_scout(attacker, defender)
    attacker.refresh_from_db()
    ap_before_blocked_reinf = attacker.action_points
    with pytest.raises(GameError, match="同时最多进行 5 次出征"):
        deploy_to_resource_node(attacker, node.pk, [g3.pk], {}, now=reinf_t + timedelta(seconds=10))
    attacker.refresh_from_db()
    assert attacker.action_points == ap_before_blocked_reinf

    # 列表与弹窗读接口同步反映行动位已满
    listed = list_resource_nodes(attacker, now=reinf_t + timedelta(seconds=10))
    node_row = next(r for r in listed["results"] if r["id"] == node.pk)
    assert node_row["can_deploy"] is False
    assert node_row["action_label"] == "出征已满"
    assert listed["summary"]["active_expedition_count"] == 5
    assert listed["summary"]["max_expeditions"] == 5
    assert listed["summary"]["expedition_limit_reached"] is True
    occ_main_row = next(r for r in listed["summary"]["occupations"] if r["id"] == main_occ.pk)
    assert occ_main_row["can_reinforce"] is False

    client.force_login(user)
    blocked_modal = client.get(
        reverse("gameplay:resource_node_deploy", kwargs={"node_id": node.pk}),
        {"modal": "1"},
    )
    assert blocked_modal.status_code == 400
    assert "同时最多进行 5 次出征" in blocked_modal.json()["error"]

    # 5) 增援抵达己方资源点后合并为 1 个行动位 -> 总占用从 5/5 释放回 4/5，可继续发起其他出征
    reinf_arrive_t = reinf_occ.arrive_at
    assert process_resource_node_arrival(reinf_occ.pk, now=reinf_arrive_t) is True
    reinf_occ.refresh_from_db()
    assert reinf_occ.status == ResourceNodeOccupation.Status.COMPLETED
    usage_merged = get_personal_expedition_usage(attacker)
    assert usage_merged.resource_nodes == 1
    assert usage_merged.total == 4
    assert usage_merged.is_full is False

    # 6) 召回返程途中仍占用 1 个行动位，直至归队完成才释放为 0
    recall_t = reinf_arrive_t + timedelta(minutes=1)
    recall_resource_node_occupation(attacker, main_occ.pk, now=recall_t)
    main_occ.refresh_from_db()
    assert main_occ.status == ResourceNodeOccupation.Status.RETURNING
    assert get_personal_expedition_usage(attacker).resource_nodes == 1
    assert get_active_personal_expedition_count(attacker) == 4

    assert finalize_resource_node_return(main_occ.pk, now=main_occ.return_at + timedelta(seconds=1)) is True
    assert get_personal_expedition_usage(attacker).resource_nodes == 0
    assert get_active_personal_expedition_count(attacker) == 3

    # 7) 当 5/5 行动位被其他行动占满时，出征无主野外资源点被拦截且不扣行动力
    MissionRun.objects.create(manor=attacker, mission=offense_mission, status=MissionRun.Status.ACTIVE)
    MissionRun.objects.create(manor=attacker, mission=offense_mission, status=MissionRun.Status.ACTIVE)
    assert get_active_personal_expedition_count(attacker) == 5
    attacker.refresh_from_db()
    ap_before_blocked_open = attacker.action_points
    with pytest.raises(GameError, match="同时最多进行 5 次出征"):
        deploy_to_resource_node(attacker, node.pk, [g4.pk], {}, now=main_occ.return_at + timedelta(seconds=5))
    attacker.refresh_from_db()
    assert attacker.action_points == ap_before_blocked_open
