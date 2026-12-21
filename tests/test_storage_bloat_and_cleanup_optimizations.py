from __future__ import annotations

import copy
import json
import pickle
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from battle.models import BattleReport
from battle.report_compaction import (
    ROUNDS_STORAGE_MAGIC,
    compact_rounds_for_storage,
    compress_rounds_payload,
    decompress_rounds_payload,
    hydrate_event_for_display,
)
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
    assert hydrated["actor_state"]["status_label"] == "生命充沛"
    assert hydrated["target_state"]["status"] == "empty"
    assert hydrated["target_state"]["status_label"] == "生命耗尽"

    display = build_rounds_display(compacted, avatar_map={"zhaoyun": "/static/z.png"})
    display_event = display[0]["attacker_events"][0]
    assert display_event["actor_state"]["status_label"] == "生命充沛"
    assert display_event["target_state"]["status_label"] == "生命耗尽"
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


def test_compact_rounds_omits_null_guest_ids_and_default_charging_message_and_hydrates():
    rounds = [
        {
            "round": 1,
            "priority": -2,
            "events": [
                {
                    "order": 1,
                    "kind": "troop",
                    "side": "attacker",
                    "actor": "箭神",
                    "actor_guest_id": None,
                    "target": "拳王",
                    "target_guest_id": None,
                    "source_guest_id": None,
                    "damage": 120,
                    "applied_damage": 120,
                },
                {
                    "order": 2,
                    "actor": "步兵",
                    "side": "defender",
                    "status": "charging",
                    "message": "冲锋中",
                    "actor_state": {
                        "kind": "troop",
                        "side": "defender",
                        "current": 300,
                        "maximum": 300,
                        "percent": 100,
                        "status": "healthy",
                        "status_label": "状态充足",
                    },
                },
                {
                    "order": 3,
                    "actor": "守将",
                    "side": "defender",
                    "status": "charging",
                    "message": "特殊蓄力中",
                },
            ],
        }
    ]
    compacted = compact_rounds_for_storage(rounds)
    ev0, ev1, ev2 = compacted[0]["events"]

    assert "actor_guest_id" not in ev0
    assert "target_guest_id" not in ev0
    assert "source_guest_id" not in ev0
    assert "message" not in ev1
    assert ev2["message"] == "特殊蓄力中"

    hydrated_charging = hydrate_event_for_display(ev1)
    assert hydrated_charging["message"] == "冲锋中"
    assert hydrated_charging["actor_state"]["status_label"] == "兵力充沛"
    assert hydrate_event_for_display(ev2)["message"] == "特殊蓄力中"


def test_compress_and_decompress_rounds_payload_contracts():
    assert compress_rounds_payload([]) is None
    assert compress_rounds_payload(None) is None
    assert decompress_rounds_payload(None) == []
    assert decompress_rounds_payload(b"") == []

    sample_rounds = [
        {
            "round": r,
            "events": [
                {
                    "order": i,
                    "side": "attacker" if i % 2 == 0 else "defender",
                    "actor": "箭神" if i % 2 == 0 else "拳王",
                    "damage": 100 + i,
                    "actor_state": {
                        "kind": "troop",
                        "side": "attacker",
                        "current": 400,
                        "maximum": 400,
                        "percent": 100,
                    },
                }
                for i in range(1, 25)
            ],
        }
        for r in range(1, 6)
    ]
    raw_bytes = json.dumps(sample_rounds, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = compress_rounds_payload(sample_rounds)
    assert blob is not None
    assert blob.startswith(ROUNDS_STORAGE_MAGIC)
    assert len(blob) < len(raw_bytes) * 0.25
    assert decompress_rounds_payload(blob) == sample_rounds
    assert decompress_rounds_payload(memoryview(blob)) == sample_rounds

    with pytest.raises(ValueError, match="Unsupported compressed battle report rounds header"):
        decompress_rounds_payload(b"BAD!" + blob[4:])


@pytest.mark.django_db
def test_battle_report_transparent_compressed_storage_and_legacy_compatibility(django_user_model):
    user = django_user_model.objects.create_user(username="br_compress_user", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()
    sample_rounds = [{"round": 1, "events": [{"order": 1, "actor": "赵云", "damage": 999}]}]

    # 1. 新建落库：数据库 rounds 列写空数组，rounds_compressed 存 zlib 载荷，内存透明可读
    report = BattleReport.objects.create(
        manor=manor,
        opponent_name="测试敌军",
        battle_type="task1",
        attacker_team=[],
        attacker_troops={},
        defender_team=[],
        defender_troops={},
        rounds=sample_rounds,
        losses={},
        drops={},
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    assert report.rounds == sample_rounds
    raw_rounds, raw_blob = BattleReport.objects.filter(pk=report.pk).values_list("rounds", "rounds_compressed").get()
    assert raw_rounds == []
    assert bytes(raw_blob).startswith(ROUNDS_STORAGE_MAGIC)

    # 2. 重新查询与 refresh_from_db 透明解压，deepcopy 正常
    reloaded = BattleReport.objects.get(pk=report.pk)
    assert reloaded.rounds == sample_rounds
    assert copy.deepcopy(reloaded).rounds == sample_rounds
    reloaded.refresh_from_db()
    assert reloaded.rounds == sample_rounds

    # 3. defer / only 加载与修改无关字段时保留压缩载荷不丢失
    deferred = BattleReport.objects.defer("rounds", "rounds_compressed").get(pk=report.pk)
    deferred.winner = "defender"
    deferred.save(update_fields=["winner"])
    deferred_after = BattleReport.objects.defer("rounds", "rounds_compressed").get(pk=report.pk)
    assert deferred_after.winner == "defender"
    assert deferred_after.rounds == sample_rounds

    # 3b. only("id", "rounds") 未读取 rounds_compressed 时整行 save() 不得清空 deferred 压缩列
    only_rounds = BattleReport.objects.only("id", "rounds").get(pk=report.pk)
    only_rounds.save()
    assert BattleReport.objects.get(pk=report.pk).rounds == sample_rounds

    # 3c. refresh_from_db(fields=["rounds"]) 同步刷新 rounds_compressed，不会残留旧压缩块
    external_rounds = [{"round": 1, "events": [{"order": 1, "actor": "吕布", "damage": 2048}]}]
    external_blob = compress_rounds_payload(external_rounds)
    BattleReport.objects.filter(pk=report.pk).update(rounds=[], rounds_compressed=external_blob)
    reloaded.refresh_from_db(fields=["rounds"])
    assert reloaded.rounds == external_rounds
    assert bytes(reloaded.rounds_compressed) == external_blob

    # 3d. 就地修改 rounds 列表并保存（append & clear）
    reloaded.rounds.append({"round": 2, "events": []})
    reloaded.save()
    assert len(BattleReport.objects.get(pk=report.pk).rounds) == 2
    reloaded.rounds.clear()
    reloaded.save()
    assert BattleReport.objects.get(pk=report.pk).rounds == []
    assert BattleReport.objects.filter(pk=report.pk).values_list("rounds_compressed", flat=True).get() is None

    # 4. 覆盖与清空 rounds 同步更新压缩列（含一次性生成器 update_fields 与 pickle 序列化）
    updated_rounds = [{"round": 1, "events": [{"order": 1, "actor": "关羽", "damage": 1500}]}]
    reloaded.rounds = updated_rounds
    reloaded.save(update_fields=(field for field in ("rounds",)))
    reloaded_from_db = BattleReport.objects.get(pk=report.pk)
    assert reloaded_from_db.rounds == updated_rounds
    assert pickle.loads(pickle.dumps(reloaded_from_db)).rounds == updated_rounds

    reloaded.rounds = []
    reloaded.save()
    empty_raw, empty_blob = BattleReport.objects.filter(pk=report.pk).values_list("rounds", "rounds_compressed").get()
    assert empty_raw == []
    assert empty_blob is None
    assert BattleReport.objects.get(pk=report.pk).rounds == []

    # 5. 向后兼容旧未压缩 JSON 行（rounds_compressed IS NULL）
    legacy_rounds = [{"round": 1, "events": [{"order": 1, "actor": "旧战报将领", "damage": 88}]}]
    BattleReport.objects.filter(pk=report.pk).update(rounds=legacy_rounds, rounds_compressed=None)
    legacy_loaded = BattleReport.objects.get(pk=report.pk)
    assert legacy_loaded.rounds == legacy_rounds

    # 6. 非持久化快照实例零落库、透明可读
    snapshot = BattleReport(
        manor=manor,
        opponent_name="内存快照",
        rounds=sample_rounds,
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    assert snapshot.pk is None
    assert snapshot.rounds == sample_rounds
    assert snapshot.rounds_compressed is None


@pytest.mark.django_db
def test_compress_battle_reports_command_backfills_legacy_rows_idempotently(django_user_model):
    user = django_user_model.objects.create_user(username="br_backfill_user", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()

    legacy_rounds = [
        {
            "round": 1,
            "events": [
                {
                    "order": 1,
                    "actor": "箭神",
                    "actor_guest_id": None,
                    "raw_damage": 500,
                    "applied_damage": 300,
                    "is_crit": False,
                },
                {
                    "order": 2,
                    "actor": "步兵",
                    "status": "charging",
                    "message": "冲锋中",
                },
            ],
        }
    ]
    r_legacy = BattleReport.objects.create(
        manor=manor,
        opponent_name="legacy",
        battle_type="task1",
        rounds=[],
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    BattleReport.objects.filter(pk=r_legacy.pk).update(rounds=legacy_rounds, rounds_compressed=None)

    r_empty = BattleReport.objects.create(
        manor=manor,
        opponent_name="empty",
        battle_type="task1",
        rounds=[],
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )

    out_dry = StringIO()
    call_command("compress_battle_reports", dry_run=True, batch_size=1, stdout=out_dry)
    assert "将压缩战报 1 条" in out_dry.getvalue()
    assert BattleReport.objects.filter(pk=r_legacy.pk).values_list("rounds_compressed", flat=True).get() is None

    out_run = StringIO()
    call_command("compress_battle_reports", batch_size=1, stdout=out_run)
    assert "已压缩战报 1 条" in out_run.getvalue()

    raw_rounds, raw_blob = BattleReport.objects.filter(pk=r_legacy.pk).values_list("rounds", "rounds_compressed").get()
    assert raw_rounds == []
    assert bytes(raw_blob).startswith(ROUNDS_STORAGE_MAGIC)
    reloaded = BattleReport.objects.get(pk=r_legacy.pk)
    assert "raw_damage" not in reloaded.rounds[0]["events"][0]
    assert "actor_guest_id" not in reloaded.rounds[0]["events"][0]
    assert reloaded.rounds[0]["events"][0]["applied_damage"] == 300
    assert hydrate_event_for_display(reloaded.rounds[0]["events"][1])["message"] == "冲锋中"
    assert BattleReport.objects.filter(pk=r_empty.pk).values_list("rounds_compressed", flat=True).get() is None

    # 幂等重跑
    out_again = StringIO()
    call_command("compress_battle_reports", batch_size=10, stdout=out_again)
    assert "已压缩战报 0 条" in out_again.getvalue()

    with pytest.raises(CommandError, match="batch-size must be at least 1"):
        call_command("compress_battle_reports", batch_size=0)
    with pytest.raises(CommandError, match="max-batches must be non-negative"):
        call_command("compress_battle_reports", max_batches=-1)


@pytest.mark.django_db
def test_cleanup_old_data_respects_mission_run_retention_days(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="cleanup_mission_ret_user", password="password123")
    manor = ensure_manor(user)
    mission = MissionTemplate.objects.order_by("id").first() or MissionTemplate.objects.create(
        key="mission_retention_test",
        name="任务保留期测试",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
    )
    now = timezone.now()
    old_run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.COMPLETED,
        completed_at=now - timedelta(days=8),
    )
    fresh_run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.COMPLETED,
        completed_at=now - timedelta(days=5),
    )
    active_run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.ACTIVE,
    )

    monkeypatch.setattr(maintenance, "MISSION_RUN_RETENTION_DAYS", 7)
    maintenance.cleanup_old_data_task.run()

    assert not MissionRun.objects.filter(pk=old_run.pk).exists()
    assert MissionRun.objects.filter(pk=fresh_run.pk).exists()
    assert MissionRun.objects.filter(pk=active_run.pk).exists()


@pytest.mark.django_db
def test_battle_report_detail_view_renders_compressed_compacted_report(client, django_user_model):
    user = django_user_model.objects.create_user(username="br_view_compressed_user", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()
    compacted_rounds = compact_rounds_for_storage(
        [
            {
                "round": 1,
                "priority": -2,
                "events": [
                    {
                        "order": 1,
                        "actor": "步兵",
                        "side": "defender",
                        "status": "charging",
                        "message": "冲锋中",
                        "actor_state": {
                            "kind": "troop",
                            "side": "defender",
                            "current": 300,
                            "maximum": 300,
                            "percent": 100,
                            "status": "healthy",
                            "status_label": "状态充足",
                        },
                    }
                ],
            }
        ]
    )
    report = BattleReport.objects.create(
        manor=manor,
        opponent_name="压缩战报详情验证",
        battle_type="task1",
        attacker_team=[],
        attacker_troops={},
        defender_team=[],
        defender_troops={},
        rounds=compacted_rounds,
        losses={},
        drops={},
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    assert client.login(username="br_view_compressed_user", password="password123")
    response = client.get(reverse("battle:report_detail", args=[report.pk]))
    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert "压缩战报详情验证" in html
    assert "冲锋中" in html


@pytest.mark.django_db
def test_cleanup_old_data_respects_resource_cycle_and_attempt_retention_days(django_user_model, monkeypatch):
    from gameplay.models import BotMaintenanceAttempt, BotMaintenanceCycle, BotProfile, ResourceEvent, ResourceType

    user = django_user_model.objects.create_user(username="cleanup_tier2_ret_user", password="password123")
    manor = ensure_manor(user)
    now = timezone.now()

    old_res = ResourceEvent.objects.create(
        manor=manor, resource_type=ResourceType.SILVER, delta=1, reason=ResourceEvent.Reason.ADMIN_ADJUST
    )
    fresh_res = ResourceEvent.objects.create(
        manor=manor, resource_type=ResourceType.SILVER, delta=1, reason=ResourceEvent.Reason.ADMIN_ADJUST
    )
    ResourceEvent.objects.filter(pk=old_res.pk).update(created_at=now - timedelta(days=8))
    ResourceEvent.objects.filter(pk=fresh_res.pk).update(created_at=now - timedelta(days=5))

    profile = BotProfile.objects.create(
        manor=manor,
        prestige_band="newbie",
        growth_seed=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    old_cycle = BotMaintenanceCycle.objects.create(
        cycle_id="tier2-old-cycle",
        interval_seed="tier2-old-cycle",
        profile=profile,
        cycle_ordinal=1,
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
        max_actions=1,
        action_ordinal=1,
        status=BotMaintenanceCycle.Status.COMPLETED,
        started_at=now - timedelta(days=5),
        completed_at=now - timedelta(days=4),
    )
    fresh_cycle = BotMaintenanceCycle.objects.create(
        cycle_id="tier2-fresh-cycle",
        interval_seed="tier2-fresh-cycle",
        profile=profile,
        cycle_ordinal=2,
        trigger=BotMaintenanceCycle.Trigger.SCHEDULED,
        max_actions=1,
        action_ordinal=1,
        status=BotMaintenanceCycle.Status.COMPLETED,
        started_at=now - timedelta(days=2),
        completed_at=now - timedelta(days=1),
    )
    old_attempt = BotMaintenanceAttempt.objects.create(
        operation_id="tier2-old-attempt",
        profile=profile,
        cycle=None,
        trigger="scheduled",
        attempt_ordinal=1,
        outcome=BotMaintenanceAttempt.Outcome.APPLIED,
        started_at=now - timedelta(days=4),
    )
    BotMaintenanceAttempt.objects.filter(pk=old_attempt.pk).update(completed_at=now - timedelta(days=4))
    fresh_attempt = BotMaintenanceAttempt.objects.create(
        operation_id="tier2-fresh-attempt",
        profile=profile,
        cycle=None,
        trigger="scheduled",
        attempt_ordinal=1,
        outcome=BotMaintenanceAttempt.Outcome.APPLIED,
        started_at=now - timedelta(days=1),
    )
    BotMaintenanceAttempt.objects.filter(pk=fresh_attempt.pk).update(completed_at=now - timedelta(days=1))

    monkeypatch.setattr(maintenance, "RESOURCE_EVENT_RETENTION_DAYS", 7)
    monkeypatch.setattr(maintenance, "BOT_MAINTENANCE_CYCLE_RETENTION_DAYS", 3)
    monkeypatch.setattr(maintenance, "BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS", 3)

    maintenance.cleanup_old_data_task.run()

    assert not ResourceEvent.objects.filter(pk=old_res.pk).exists()
    assert ResourceEvent.objects.filter(pk=fresh_res.pk).exists()
    assert not BotMaintenanceCycle.objects.filter(pk=old_cycle.pk).exists()
    assert BotMaintenanceCycle.objects.filter(pk=fresh_cycle.pk).exists()
    assert not BotMaintenanceAttempt.objects.filter(pk=old_attempt.pk).exists()
    assert BotMaintenanceAttempt.objects.filter(pk=fresh_attempt.pk).exists()


def test_safety_metric_retention_settings_clamp_and_task_drains_multiple_batches(monkeypatch, settings):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import gameplay.tasks.virtual_players as vp_tasks
    from gameplay.services.virtual_player_core.safety_provider import _configured_safety_raw_event_retention

    # 最低保护 3 天，最高不超过 15 天
    settings.BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS = 1
    assert _configured_safety_raw_event_retention() == timedelta(days=3)
    settings.BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS = 3
    assert _configured_safety_raw_event_retention() == timedelta(days=3)
    settings.BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS = 30
    assert _configured_safety_raw_event_retention() == timedelta(days=15)

    # 满批时循环排空，遇到未满批次立即停止
    cutoff = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    batches = iter(
        [
            SimpleNamespace(events_deleted=100, windows_deleted=0, event_cutoff=cutoff, window_cutoff=cutoff),
            SimpleNamespace(events_deleted=100, windows_deleted=0, event_cutoff=cutoff, window_cutoff=cutoff),
            SimpleNamespace(events_deleted=42, windows_deleted=2, event_cutoff=cutoff, window_cutoff=cutoff),
        ]
    )
    calls: list[int] = []
    monkeypatch.setattr(
        vp_tasks,
        "cleanup_safety_metric_retention",
        lambda *, batch_size: calls.append(batch_size) or next(batches),
    )
    settings.CLEANUP_SAFETY_METRICS_MAX_BATCHES = 10
    settings.CLEANUP_TASK_BUDGET_SECONDS = 5.0

    summary = vp_tasks.cleanup_virtual_player_safety_metrics_task.run(batch_size=100)

    assert calls == [100, 100, 100]
    assert summary["events_deleted"] == 242
    assert summary["windows_deleted"] == 2
