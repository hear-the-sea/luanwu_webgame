from __future__ import annotations

import copy
import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from battle.models import BattleReport
from battle.report_compaction import compact_rounds_for_storage, hydrate_event_for_display
from battle.report_presentation import build_rounds_display
from gameplay.models import Message, MissionRun, MissionTemplate
from gameplay.services.arena.coop_damage import aggregate_event_damage
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions_impl.execution_adapters import mark_run_completed
from gameplay.services.virtual_player_core.recruitment import _compact_terminal_pool_snapshot
from gameplay.tasks import maintenance


def test_compact_rounds_for_storage_shrinks_payload_and_preserves_display_and_metrics():
    original_rounds = [
        {
            "round": 1,
            "priority": 0,
            "lineups": {
                "attacker": {
                    "guests": [
                        {
                            "name": "赵云",
                            "template_key": "zhaoyun",
                            "guest_id": 10,
                            "current_hp": 800,
                            "max_hp": 1000,
                            "agility": 50,
                            "avatar_url": "",
                        }
                    ],
                    "city_defenses": [],
                    "troops": [{"name": "长枪兵", "template_key": "qiang_t1", "count": 200}],
                },
                "defender": {
                    "guests": [
                        {
                            "name": "敌将",
                            "template_key": "boss",
                            "guest_id": None,
                            "current_hp": 500,
                            "max_hp": 1000,
                        }
                    ],
                    "city_defenses": [],
                    "troops": [],
                },
            },
            "events": [
                {
                    "order": 1,
                    "type": "attack",
                    "side": "attacker",
                    "kind": "guest",
                    "actor": "赵云",
                    "actor_guest_id": 10,
                    "actor_owner_entry_id": 99,
                    "actor_combatant_slot": None,
                    "target": "敌将",
                    "target_template_key": "boss",
                    "target_is_boss": True,
                    "target_owner_entry_id": None,
                    "target_combatant_slot": None,
                    "damage": 1200,
                    "raw_damage": 1200,
                    "applied_damage": 500,
                    "overkill_damage": 700,
                    "target_hp_before": 500,
                    "target_hp_after": 0,
                    "target_strength_before": 0,
                    "target_strength_after": 0,
                    "agility": 50,
                    "index": 0,
                    "kills": 0,
                    "is_crit": False,
                    "is_dodge": False,
                    "is_double_strike": False,
                    "actor_defeated": False,
                    "target_defeated": True,
                    "skills": [],
                    "status_inflicted": [],
                    "additional_targets": [],
                    "additional_attacks": [],
                    "passive_events_before": [],
                    "passive_events_after": [],
                    "reflect_damage": 0,
                    "reflect_effect": "",
                    "reflect_applied_damage": 0,
                    "reflect_overkill_damage": 0,
                    "reflect_kills": 0,
                    "reflect_defeated": False,
                    "counter_damage": 0,
                    "counter_effect": "",
                    "counter_applied_damage": 0,
                    "counter_overkill_damage": 0,
                    "counter_kills": 0,
                    "counter_defeated": False,
                    "actor_state": {
                        "kind": "guest",
                        "side": "attacker",
                        "current": 800,
                        "maximum": 1000,
                        "percent": 80,
                        "status": "healthy",
                        "status_label": "状态充足",
                    },
                    "target_state": {
                        "kind": "guest",
                        "side": "defender",
                        "current": 0,
                        "maximum": 1000,
                        "percent": 0,
                        "status": "empty",
                        "status_label": "状态耗尽",
                    },
                }
            ],
        }
    ]
    snapshot_before = copy.deepcopy(original_rounds)

    compacted = compact_rounds_for_storage(original_rounds)

    # 不修改原内存对象
    assert original_rounds == snapshot_before
    # 体积大幅下降
    assert len(json.dumps(compacted, ensure_ascii=False)) < len(json.dumps(original_rounds, ensure_ascii=False)) * 0.6

    # 非零业务统计字段保留，合战伤害聚合结果完全一致
    assert aggregate_event_damage(compacted, boss_template_key="boss") == aggregate_event_damage(
        original_rounds, boss_template_key="boss"
    )
    event = compacted[0]["events"][0]
    assert event["applied_damage"] == 500
    assert "raw_damage" not in event
    assert "reflect_damage" not in event
    assert "status_label" not in event["actor_state"]
    assert "status" not in event["target_state"]

    # 展示层无损还原 status 与 status_label
    hydrated = hydrate_event_for_display(event)
    assert hydrated["actor_state"]["status"] == "healthy"
    assert hydrated["actor_state"]["status_label"] == "状态充足"
    assert hydrated["target_state"]["status"] == "empty"
    assert hydrated["target_state"]["status_label"] == "状态耗尽"

    display = build_rounds_display(compacted, avatar_map={"zhaoyun": "/static/z.png"})
    display_event = display[0]["attacker_events"][0]
    assert display_event["actor_state"]["status_label"] == "状态充足"
    assert display_event["target_state"]["status_label"] == "状态耗尽"
    assert display[0]["lineups"]["defender"]["troops"] == []


@pytest.mark.django_db
def test_mark_run_completed_clears_guest_snapshots(django_user_model):
    user = django_user_model.objects.create_user(username="mission_clear_snap_user", password="password123")
    manor = ensure_manor(user)
    mission = MissionTemplate.objects.order_by("id").first()
    if mission is None:
        mission = MissionTemplate.objects.create(
            key="test_clear_snap_mission",
            name="快照释放测试任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
        )
    now = timezone.now()
    run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.ACTIVE,
        guest_snapshots=[{"guest_id": 1, "display_name": "测试门客", "troop_device_bonuses": {"gong": {"attack": 5}}}],
    )

    mark_run_completed(run, now)
    run.refresh_from_db()

    assert run.status == MissionRun.Status.COMPLETED
    assert run.completed_at == now
    assert run.guest_snapshots == []


def test_compact_terminal_pool_snapshot_strips_template_lists_only():
    raw = {
        "snapshot_version": 1,
        "pool": {"key": "standard", "draw_count": 1, "cost": {"silver": 100}},
        "rarity": {"policy_version": 2, "distribution": {"green": 0.8, "blue": 0.2}},
        "entries": [{"template_id": i, "rarity": "green"} for i in range(500)],
        "template_ids_by_rarity": {"green": list(range(500)), "blue": list(range(500, 1000))},
        "candidate_preview": {"count": 1000},
    }
    compacted = _compact_terminal_pool_snapshot(raw)
    assert "entries" not in compacted
    assert "template_ids_by_rarity" not in compacted
    assert compacted["snapshot_version"] == 1
    assert compacted["pool"] == raw["pool"]
    assert compacted["rarity"] == raw["rarity"]
    assert compacted["candidate_preview"] == raw["candidate_preview"]


@pytest.mark.django_db
def test_cleanup_old_data_deletes_battle_reports_in_small_batches_without_loading_rounds(
    django_user_model, monkeypatch, settings
):
    user = django_user_model.objects.create_user(username="cleanup_br_small_batch", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()
    old_at = now - timedelta(days=maintenance.BATTLE_REPORT_RETENTION_DAYS + 1)

    reports = [
        BattleReport.objects.create(
            manor=manor,
            opponent_name=f"old-{idx}",
            battle_type="skirmish",
            attacker_team=[],
            attacker_troops={},
            defender_team=[],
            defender_troops={},
            rounds=[{"round": 1, "events": [{"actor": "big" * 200}]}],
            losses={},
            drops={},
            winner="attacker",
            starts_at=old_at,
            completed_at=old_at,
        )
        for idx in range(3)
    ]
    BattleReport.objects.filter(pk__in=[r.pk for r in reports]).update(created_at=old_at)
    msg = Message.objects.create(
        manor=manor, kind=Message.Kind.SYSTEM, title="old report msg", battle_report=reports[0]
    )
    Message.objects.filter(pk=msg.pk).update(created_at=old_at)

    monkeypatch.setattr(maintenance, "CLEANUP_BATTLE_REPORT_BATCH_SIZE", 2)
    settings.CLEANUP_TASK_MAX_BATCHES = 1

    with CaptureQueriesContext(connection) as queries:
        maintenance.cleanup_old_data_task.run()

    # 限制 1 批且战报批次为 2：删掉 2 条，剩余 1 条
    assert BattleReport.objects.filter(pk__in=[r.pk for r in reports]).count() == 1
    # 过期消息应先被删，随后再删战报
    assert not Message.objects.filter(pk=msg.pk).exists()
    # 删除战报时 Collector 使用 .only("pk")，不得 SELECT rounds 大字段
    br_table = BattleReport._meta.db_table.lower()
    for query in queries:
        sql = query["sql"].lower()
        if sql.lstrip().startswith("select") and br_table in sql:
            assert "rounds" not in sql
