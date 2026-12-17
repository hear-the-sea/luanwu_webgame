"""MySQL 8 与 Redis 7 真实环境下的残余风险专项集成测试。

覆盖以下生产关键不变量：
1. GuildWeeklyBossInstance 使用 FOR UPDATE OF 仅锁实例行，不阻塞持有全局周期行锁的事务；
2. claim_all_message_attachments 并发安全、零死锁，且按主键精确加锁不产生 InnoDB 二级索引 Gap Lock 阻塞并发发信；
3. ArenaTrial 锁外多波模拟 + 短事务提交的并发防超扣、防双奖，以及 0 点跨周期结算时的 ACTIVE 周期复核；
4. ArenaWheel / ArenaCoop 锁外预模拟并发执行时零重复结算、零死锁；
5. 关键热点 SQL 在真实 MySQL 8.4 上的 EXPLAIN 执行计划命中预期索引；
6. 门客套装目录缓存（GEAR_SET_CATALOG_CACHE_KEY）在真实 Redis 7 上的跨连接复用、非污染拷贝与事务提交后失效一致性。
"""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache, caches
from django.db import close_old_connections, connection, transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from battle.models import BattleReport
from core.exceptions import ActionPointsInsufficientError, ArenaGuestSelectionError
from gameplay.models import (
    ArenaCoopEntry,
    ArenaCoopEntryGuest,
    ArenaCoopEvent,
    ArenaTrialAttempt,
    ArenaTrialCycle,
    ArenaTrialProgress,
    ArenaWheelBout,
    ArenaWheelEntry,
    ArenaWheelEntryGuest,
    ArenaWheelEvent,
    BotProfile,
    InventoryItem,
    ItemTemplate,
    Manor,
    Message,
    ResourceEvent,
    ResourceType,
)
from gameplay.services.arena import coop_core, wheel_core
from gameplay.services.arena.coop_battle import resolve_boss_initial_hp
from gameplay.services.arena.coop_lifecycle import build_event_snapshots
from gameplay.services.arena.snapshots import build_entry_guest_snapshot
from gameplay.services.arena.trial_core import (
    ARENA_TRIAL_ACTION_POINT_COST,
    challenge_arena_trial_floor,
    get_or_create_active_trial_cycle,
)
from gameplay.services.equipment_template_sync import (
    GEAR_SET_CATALOG_CACHE_KEY,
    get_gear_set_catalog,
    invalidate_gear_set_catalog_cache,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.utils import messages as message_service
from gameplay.services.utils.messages import (
    claim_all_message_attachments,
    claim_message_attachments,
    create_message,
    delete_messages,
    mark_messages_read,
)
from guests.models import Guest, GuestStatus, GuestTemplate
from guests.views.roster import _build_gear_set_context
from guilds.models import Guild, GuildMember, GuildWeeklyBossCycle
from guilds.services.weekly_boss import (
    execute_weekly_boss_attack,
    get_or_create_active_weekly_boss_cycle,
    get_or_create_guild_weekly_boss_instance,
)
from tests.guilds.test_guild_weekly_boss import _create_boss_guests, _seed_weekly_boss_templates
from tests.test_arena_trial import _seed_trial_templates

pytestmark = [pytest.mark.integration]


def _require_mysql() -> None:
    if connection.vendor != "mysql" or not connection.features.has_select_for_update_of:
        pytest.skip("Requires real MySQL 8 with FOR UPDATE OF support")


def _require_redis_cache() -> None:
    default_cache = caches["default"]
    backend = f"{default_cache.__class__.__module__}.{default_cache.__class__.__name__}"
    if "redis" not in backend.lower():
        pytest.skip(f"Requires real Redis cache backend (current: {backend})")


@pytest.mark.django_db(transaction=True)
def test_mysql_weekly_boss_attack_does_not_block_on_cycle_lock(django_user_model):
    """持有全局 GuildWeeklyBossCycle 排他锁时，帮会出刀因 FOR UPDATE OF 仅锁实例行，应毫秒级完成不阻塞。"""
    _require_mysql()
    _seed_weekly_boss_templates()

    suffix = uuid.uuid4().hex[:8]
    user = django_user_model.objects.create_user(username=f"wb_of_lock_{suffix}", password="pass123")
    manor = ensure_manor(user)
    guild = Guild.objects.create(name=f"周常锁隔离帮_{suffix}", founder=user, is_active=True)
    member = GuildMember.objects.create(guild=guild, user=user, position="leader", is_active=True)
    guests = _create_boss_guests(manor, count=2, prefix=f"wbof_{suffix}")

    now = timezone.now()
    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    # 预先创建本帮实例（外键创建阶段会短暂申请父表 S 锁；后续全周出刀只更新实例行，完全无需碰 cycle 锁）
    get_or_create_guild_weekly_boss_instance(guild=guild, now=now)

    cycle_locked = threading.Event()
    attack_finished = threading.Event()
    errors: list[BaseException] = []
    attack_ids: list[int] = []

    def _hold_cycle_lock() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                GuildWeeklyBossCycle.objects.select_for_update().get(pk=cycle.pk)
                cycle_locked.set()
                assert attack_finished.wait(timeout=15), "weekly boss attack blocked on GuildWeeklyBossCycle lock!"
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            close_old_connections()

    def _run_attack() -> None:
        close_old_connections()
        try:
            assert cycle_locked.wait(timeout=10)
            local_member = GuildMember.objects.select_related("guild", "user").get(pk=member.pk)
            attack = execute_weekly_boss_attack(
                member=local_member,
                guest_ids=[g.pk for g in guests],
                now=now,
            )
            attack_ids.append(attack.pk)
            attack_finished.set()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
            attack_finished.set()
        finally:
            close_old_connections()

    t_lock = threading.Thread(target=_hold_cycle_lock)
    t_attack = threading.Thread(target=_run_attack)
    t_lock.start()
    t_attack.start()
    t_lock.join(timeout=20)
    t_attack.join(timeout=20)

    assert not t_lock.is_alive() and not t_attack.is_alive()
    assert errors == []
    assert len(attack_ids) == 1


@pytest.mark.django_db(transaction=True)
def test_mysql_claim_all_messages_concurrent_safety_and_no_gap_lock_on_insert(django_user_model, monkeypatch):
    """验证一键领取并发安全（无死锁、资产严禁双发）以及不因二级索引 Gap Lock 阻塞同庄园并发写信/删普通信。"""
    _require_mysql()

    suffix = uuid.uuid4().hex[:8]
    user = django_user_model.objects.create_user(username=f"bulk_claim_mysql_{suffix}", password="pass123")
    manor = ensure_manor(user)
    manor.silver = 0
    manor.silver_capacity = 100000
    manor.save(update_fields=["silver", "silver_capacity"])

    tpl = ItemTemplate.objects.create(key=f"bulk_mysql_item_{suffix}", name="并发批领测试道具")
    reward_msgs = [
        Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title=f"批领测试邮件-{idx}-{suffix}",
            attachments={"resources": {"silver": 100}, "items": {tpl.key: 2}},
        )
        for idx in range(6)
    ]
    plain_msg_delete = Message.objects.create(
        manor=manor,
        kind=Message.Kind.BATTLE,
        title=f"普通战报-删除-{suffix}",
        attachments={},
    )
    plain_msg_read = Message.objects.create(
        manor=manor,
        kind=Message.Kind.BATTLE,
        title=f"普通战报-已读-{suffix}",
        attachments={},
    )

    # 1) 验证持主键记录锁期间（事务尚未提交），同庄园无关普通战报的并发删除与已读更新不被锁阻塞
    # （若旧实现直接对 (manor_id, is_claimed=0) 做 FOR UPDATE 范围扫描，会锁定全部未领行并卡住下述操作）
    claim_locked_messages = threading.Event()
    concurrent_ops_done = threading.Event()
    gap_errors: list[BaseException] = []
    deleted_plain_counts: list[int] = []

    orig_grant = message_service.grant_resources_locked
    observed_message_lock_indexes: list[str] = []

    def _pausing_grant(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT INDEX_NAME FROM performance_schema.data_locks "
                "WHERE OBJECT_NAME = %s AND LOCK_TYPE = 'RECORD'",
                ["gameplay_message"],
            )
            observed_message_lock_indexes.extend(str(row[0]) for row in cursor.fetchall())
        result = orig_grant(*args, **kwargs)
        claim_locked_messages.set()
        if not concurrent_ops_done.wait(timeout=10):
            raise AssertionError("concurrent delete/read of unrelated plain messages blocked by secondary index lock!")
        return result

    monkeypatch.setattr(message_service, "grant_resources_locked", _pausing_grant)

    def _bulk_claim_worker() -> None:
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            res = claim_all_message_attachments(local_manor)
            assert res.claimed_count == 6
        except BaseException as exc:  # pragma: no cover
            gap_errors.append(exc)
        finally:
            close_old_connections()

    def _concurrent_plain_ops_worker() -> None:
        close_old_connections()
        try:
            assert claim_locked_messages.wait(timeout=10)
            local_manor = Manor.objects.get(pk=manor.pk)
            # 在一键领取持主键记录锁尚未提交期间，并发删除同庄园无关普通战报
            # （不涉父表外键 S 锁，也不应撞上二级索引锁，必须毫秒级通过）
            del_res = delete_messages(local_manor, [plain_msg_delete.pk])
            deleted_plain_counts.append(del_res.deleted_count)
            concurrent_ops_done.set()
        except BaseException as exc:  # pragma: no cover
            gap_errors.append(exc)
            concurrent_ops_done.set()
        finally:
            close_old_connections()

    t1 = threading.Thread(target=_bulk_claim_worker)
    t2 = threading.Thread(target=_concurrent_plain_ops_worker)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not t1.is_alive() and not t2.is_alive()
    assert gap_errors == []
    assert deleted_plain_counts == [1]
    # 实证 InnoDB 仅对 gameplay_message 的 PRIMARY 主键加记录锁，零二级索引锁
    assert observed_message_lock_indexes and set(observed_message_lock_indexes) == {"PRIMARY"}

    # 恢复正常 grant，再测六方高并发竞争（双 bulk claim + single claim + delete + create_message + mark_read）
    monkeypatch.setattr(message_service, "grant_resources_locked", orig_grant)
    race_msgs = [
        Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title=f"六方竞争-{idx}-{suffix}",
            attachments={"resources": {"silver": 50}, "items": {tpl.key: 1}},
        )
        for idx in range(4)
    ]

    barrier = threading.Barrier(6)
    race_errors: list[BaseException] = []
    bulk_claimed_total = 0
    single_claimed = 0
    created_concurrent_ids: list[int] = []
    guard = threading.Lock()

    def _bulk_racer() -> None:
        nonlocal bulk_claimed_total
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            barrier.wait(timeout=10)
            res = claim_all_message_attachments(local_manor)
            with guard:
                bulk_claimed_total += res.claimed_count
        except BaseException as exc:  # pragma: no cover
            with guard:
                race_errors.append(exc)
        finally:
            close_old_connections()

    def _single_racer() -> None:
        nonlocal single_claimed
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                claim_message_attachments(Message(pk=race_msgs[0].pk))
                with guard:
                    single_claimed += 1
            except Exception as exc:
                from core.exceptions import AttachmentAlreadyClaimedError, MessageNotFoundError

                # 合法线性化顺序 bulk_claim -> delete_messages -> single_claim 时，
                # 已被领完并删除的邮件会抛出 MessageNotFoundError；未领保护由下方资产总额断言兜底。
                if not isinstance(exc, (AttachmentAlreadyClaimedError, MessageNotFoundError)):
                    raise
        except BaseException as exc:  # pragma: no cover
            with guard:
                race_errors.append(exc)
        finally:
            close_old_connections()

    def _delete_racer() -> None:
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            barrier.wait(timeout=10)
            delete_messages(local_manor, [m.pk for m in race_msgs])
        except BaseException as exc:  # pragma: no cover
            with guard:
                race_errors.append(exc)
        finally:
            close_old_connections()

    def _create_racer() -> None:
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            barrier.wait(timeout=10)
            msg = create_message(
                manor=local_manor,
                kind=Message.Kind.BATTLE,
                title=f"并发写入新战报-{suffix}",
                body="并发写入无死锁",
            )
            with guard:
                created_concurrent_ids.append(msg.pk)
        except BaseException as exc:  # pragma: no cover
            with guard:
                race_errors.append(exc)
        finally:
            close_old_connections()

    def _mark_read_racer() -> None:
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            barrier.wait(timeout=10)
            mark_messages_read(local_manor, [plain_msg_read.pk])
        except BaseException as exc:  # pragma: no cover
            with guard:
                race_errors.append(exc)
        finally:
            close_old_connections()

    racers = [
        threading.Thread(target=_bulk_racer),
        threading.Thread(target=_bulk_racer),
        threading.Thread(target=_single_racer),
        threading.Thread(target=_delete_racer),
        threading.Thread(target=_create_racer),
        threading.Thread(target=_mark_read_racer),
    ]
    for thread in racers:
        thread.start()
    for thread in racers:
        thread.join(timeout=20)

    assert all(not t.is_alive() for t in racers)
    assert race_errors == []
    assert len(created_concurrent_ids) == 1
    assert Message.objects.get(pk=plain_msg_read.pk).is_read is True
    assert bulk_claimed_total + single_claimed == 4
    manor.refresh_from_db()
    # 第一轮 6*100=600 + 第二轮 4*50=200 = 800
    assert manor.silver == 800
    inv = InventoryItem.objects.get(
        manor=manor,
        template=tpl,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    # 第一轮 6*2=12 + 第二轮 4*1=4 = 16
    assert inv.quantity == 16
    assert ResourceEvent.objects.filter(manor=manor, resource_type=ResourceType.SILVER).count() >= 2
    assert all(Message.objects.get(pk=m.pk).is_claimed for m in reward_msgs)


@pytest.mark.django_db(transaction=True)
def test_mysql_arena_trial_concurrent_ap_and_cycle_settlement_guard(django_user_model, monkeypatch):
    """验证演武秘境锁外模拟+短事务提交在 MySQL 8 下：
    1) 并发挑战不超扣行动力、不双发首通奖；
    2) 模拟期间周期被结算为 SETTLED 时，提交阶段安全拒绝且不写脏进度。
    """
    _require_mysql()
    _seed_trial_templates()

    suffix = uuid.uuid4().hex[:8]
    user = django_user_model.objects.create_user(username=f"trial_mysql_{suffix}", password="pass123")
    manor = ensure_manor(user)
    now = timezone.now()
    manor.action_points = ARENA_TRIAL_ACTION_POINT_COST
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    tpl, _ = GuestTemplate.objects.get_or_create(
        key=f"trial_mysql_hero_{suffix}",
        defaults={
            "name": "演武并发强将",
            "archetype": "military",
            "rarity": "orange",
            "base_attack": 320,
            "base_intellect": 200,
            "base_defense": 260,
            "base_agility": 220,
            "base_luck": 100,
            "base_hp": 6000,
        },
    )
    guest = Guest.objects.create(
        manor=manor,
        template=tpl,
        level=120,
        force=4000,
        intellect=2000,
        defense_stat=3000,
        agility=2600,
        luck=800,
    )
    cycle = get_or_create_active_trial_cycle(now=now)

    # 1) 双线程并发抢同一层挑战（仅够 1 次行动力）
    barrier = threading.Barrier(2)
    successes: list[int] = []
    ap_errors: list[BaseException] = []
    other_errors: list[BaseException] = []
    guard = threading.Lock()

    def _challenger() -> None:
        close_old_connections()
        try:
            local_manor = Manor.objects.get(pk=manor.pk)
            barrier.wait(timeout=10)
            attempt = challenge_arena_trial_floor(
                manor=local_manor,
                floor=1,
                team_guest_ids=[[guest.pk]],
                now=now,
                cycle=cycle,
            )
            with guard:
                successes.append(attempt.pk)
        except ActionPointsInsufficientError as exc:
            with guard:
                ap_errors.append(exc)
        except BaseException as exc:  # pragma: no cover
            with guard:
                other_errors.append(exc)
        finally:
            close_old_connections()

    threads = [threading.Thread(target=_challenger) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert all(not t.is_alive() for t in threads)
    assert other_errors == []
    assert len(successes) == 1
    assert len(ap_errors) == 1
    manor.refresh_from_db()
    assert manor.action_points == 0
    assert ArenaTrialAttempt.objects.filter(cycle=cycle, manor=manor, floor=1).count() == 1

    # 2) 锁外模拟期间周期被结算 -> 事务提交时必须拒绝写入且不扣行动力
    manor.action_points = ARENA_TRIAL_ACTION_POINT_COST
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    from gameplay.services.arena import trial_core

    orig_exec = trial_core.execute_battle

    def _settle_mid_simulation(*args, **kwargs):
        report = orig_exec(*args, **kwargs)
        ArenaTrialCycle.objects.filter(pk=cycle.pk).update(
            status=ArenaTrialCycle.Status.SETTLED,
            settled_at=now,
        )
        return report

    monkeypatch.setattr(trial_core, "execute_battle", _settle_mid_simulation)
    with pytest.raises(ArenaGuestSelectionError, match="周期已结算"):
        challenge_arena_trial_floor(
            manor=manor,
            floor=1,
            team_guest_ids=[[guest.pk]],
            now=now,
            cycle=cycle,
        )
    manor.refresh_from_db()
    assert manor.action_points == ARENA_TRIAL_ACTION_POINT_COST
    assert ArenaTrialAttempt.objects.filter(cycle=cycle, manor=manor, floor=1).count() == 1


@pytest.mark.django_db(transaction=True)
def test_mysql_wheel_and_coop_presimulation_concurrent_workers(django_user_model, monkeypatch):
    """验证车轮战与光明顶共斗锁外预模拟确实命中且在双 worker 并发争抢时仅推进一次，零死锁零重复战报。"""
    _require_mysql()

    from gameplay.services.arena import coop_battle as coop_battle_module

    orig_wheel_sim = wheel_core.simulate_report
    orig_coop_sim = coop_battle_module.simulate_report
    sim_persist_flags: list[tuple[str, bool]] = []
    sim_guard = threading.Lock()

    def _spy_wheel_sim(*args, **kwargs):
        with sim_guard:
            sim_persist_flags.append(("wheel", bool(kwargs.get("persist_report", True))))
        return orig_wheel_sim(*args, **kwargs)

    def _spy_coop_sim(*args, **kwargs):
        with sim_guard:
            sim_persist_flags.append(("coop", bool(kwargs.get("persist_report", True))))
        return orig_coop_sim(*args, **kwargs)

    monkeypatch.setattr(wheel_core, "simulate_report", _spy_wheel_sim)
    monkeypatch.setattr(coop_battle_module, "simulate_report", _spy_coop_sim)

    suffix = uuid.uuid4().hex[:8]
    now = timezone.now()
    tpl = GuestTemplate.objects.create(
        key=f"wc_mysql_tpl_{suffix}",
        name="并发擂台门客",
        archetype="military",
        rarity="blue",
        base_attack=180,
        base_intellect=120,
        base_defense=150,
        base_agility=140,
        base_luck=80,
        base_hp=2400,
    )

    # --- A) 金羽车轮战 RUNNING 阶段双 worker 并发 ---
    wheel_manors = []
    for idx in range(6):
        u = django_user_model.objects.create_user(username=f"wheel_c_{idx}_{suffix}", password="pass123")
        wheel_manors.append(ensure_manor(u))
    wheel_event = ArenaWheelEvent.objects.create(
        status=ArenaWheelEvent.Status.RUNNING,
        player_limit=6,
        guest_limit_per_entry=10,
        current_bout_number=0,
        **wheel_core.current_replay_metadata(),
    )
    wheel_entries: list[ArenaWheelEntry] = []
    for idx, m in enumerate(wheel_manors):
        team = ArenaWheelEvent.Team.A if idx < 3 else ArenaWheelEvent.Team.B
        order = (idx % 3) + 1
        entry = ArenaWheelEntry.objects.create(
            event=wheel_event,
            manor=m,
            team=team,
            team_order=order,
            status=ArenaWheelEntry.Status.ACTIVE if order == 1 else ArenaWheelEntry.Status.REGISTERED,
        )
        guest = Guest.objects.create(
            manor=m,
            template=tpl,
            custom_name=f"轮战{idx}",
            level=40,
            force=400,
            intellect=250,
            defense_stat=300,
            agility=280,
            status=GuestStatus.ARENA,
        )
        ArenaWheelEntryGuest.objects.create(
            entry=entry,
            guest=guest,
            slot_index=0,
            snapshot=build_entry_guest_snapshot(guest),
        )
        wheel_entries.append(entry)
    wheel_event.team_a_active_entry_id = wheel_entries[0].pk
    wheel_event.team_b_active_entry_id = wheel_entries[3].pk
    wheel_event.save(update_fields=["team_a_active_entry_id", "team_b_active_entry_id"])

    barrier_w = threading.Barrier(2)
    wheel_processed: list[int] = []
    wheel_errors: list[BaseException] = []
    guard = threading.Lock()

    def _wheel_worker() -> None:
        close_old_connections()
        try:
            barrier_w.wait(timeout=10)
            count = wheel_core.run_due_arena_wheel_events(now=now, limit=10)
            with guard:
                wheel_processed.append(count)
        except BaseException as exc:  # pragma: no cover
            with guard:
                wheel_errors.append(exc)
        finally:
            close_old_connections()

    w_threads = [threading.Thread(target=_wheel_worker) for _ in range(2)]
    for t in w_threads:
        t.start()
    for t in w_threads:
        t.join(timeout=30)

    assert all(not t.is_alive() for t in w_threads)
    assert wheel_errors == []
    assert sorted(wheel_processed) == [0, 1]
    assert ArenaWheelBout.objects.filter(event=wheel_event).count() == 1

    # --- B) 光明顶共斗 PREPARING 到期双 worker 并发 ---
    for boss_key, boss_name in (
        ("arena_gl_top_zhang_wuji_boss", "张无忌"),
        ("arena_gl_top_yang_xiao_guard", "杨逍"),
        ("arena_gl_top_wei_yixiao_guard", "韦一笑"),
    ):
        GuestTemplate.objects.get_or_create(
            key=boss_key,
            defaults={
                "name": boss_name,
                "archetype": "military",
                "rarity": "orange",
                "base_attack": 220,
                "base_intellect": 160,
                "base_defense": 180,
                "base_agility": 160,
                "base_luck": 90,
                "base_hp": 3600,
            },
        )
    coop_manors = wheel_manors[:5]
    enemy_snapshot, reward_snapshot, daily_rule_snapshot = build_event_snapshots(coop_core.ARENA_COOP_RULES)
    boss_initial_hp = resolve_boss_initial_hp(enemy_snapshot)
    coop_event = ArenaCoopEvent.objects.create(
        status=ArenaCoopEvent.Status.PREPARING,
        player_limit=5,
        guest_limit_per_entry=3,
        prepare_ends_at=now - timedelta(seconds=5),
        boss_name=str(enemy_snapshot.get("name") or "张无忌"),
        boss_initial_hp=boss_initial_hp,
        boss_remaining_hp=boss_initial_hp,
        enemy_snapshot=enemy_snapshot,
        reward_snapshot=reward_snapshot,
        daily_rule_snapshot=daily_rule_snapshot,
        base_seed=123456,
        rng_version=2,
        battle_engine_version="v11",
    )
    for idx, m in enumerate(coop_manors):
        entry = ArenaCoopEntry.objects.create(
            event=coop_event,
            manor=m,
            status=ArenaCoopEntry.Status.REGISTERED,
        )
        guest = Guest.objects.create(
            manor=m,
            template=tpl,
            custom_name=f"共斗{idx}",
            level=45,
            force=450,
            intellect=260,
            defense_stat=320,
            agility=290,
            status=GuestStatus.ARENA,
        )
        ArenaCoopEntryGuest.objects.create(
            entry=entry,
            guest=guest,
            slot_index=0,
            snapshot=build_entry_guest_snapshot(guest),
        )

    barrier_c = threading.Barrier(2)
    coop_processed: list[int] = []
    coop_errors: list[BaseException] = []

    def _coop_worker() -> None:
        close_old_connections()
        try:
            barrier_c.wait(timeout=10)
            count = coop_core.run_due_arena_coop_events(now=now, limit=10)
            with guard:
                coop_processed.append(count)
        except BaseException as exc:  # pragma: no cover
            with guard:
                coop_errors.append(exc)
        finally:
            close_old_connections()

    c_threads = [threading.Thread(target=_coop_worker) for _ in range(2)]
    for t in c_threads:
        t.start()
    for t in c_threads:
        t.join(timeout=30)

    assert all(not t.is_alive() for t in c_threads)
    assert coop_errors == []
    assert sorted(coop_processed) == [0, 1]
    coop_event.refresh_from_db()
    assert coop_event.status == ArenaCoopEvent.Status.COMPLETED
    assert coop_event.battle_report_id is not None
    # 实证车轮战与光明顶共斗均 100% 命中锁外预模拟（persist_report=False），从未回落到锁内模拟
    assert ("wheel", False) in sim_persist_flags
    assert ("wheel", True) not in sim_persist_flags
    assert ("coop", False) in sim_persist_flags
    assert ("coop", True) not in sim_persist_flags


@pytest.mark.django_db(transaction=True)
def test_mysql_hotspot_queries_explain_plans_use_expected_indexes(django_user_model):
    """在灌入真实样本数据并 ANALYZE TABLE 后，校验 MySQL 8 EXPLAIN 执行计划使用目标索引、无临时表退化。"""
    _require_mysql()

    suffix = uuid.uuid4().hex[:8]
    now = timezone.now()
    user = django_user_model.objects.create_user(username=f"explain_user_{suffix}", password="pass123")
    manor = ensure_manor(user)

    # 1) 造样本数据用于 Message / ArenaTrialAttempt / ArenaTrialProgress / ArenaWheelEvent
    report = BattleReport.objects.create(
        manor=manor,
        battle_type="mission",
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    Message.objects.bulk_create(
        [
            Message(manor=manor, kind=Message.Kind.BATTLE, title=f"m{i}", battle_report=report if i == 0 else None)
            for i in range(40)
        ]
    )

    cycle = get_or_create_active_trial_cycle(now=now)
    ArenaTrialAttempt.objects.bulk_create(
        [
            ArenaTrialAttempt(
                cycle=cycle,
                manor=manor,
                floor=(i % 5) + 1,
                passed=True,
                total_rounds=3,
            )
            for i in range(60)
        ]
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=manor,
        highest_cleared_floor=5,
        total_clear_rounds=15,
        best_cleared_at=now,
    )
    bot_user = django_user_model.objects.create_user(username=f"explain_bot_{suffix}", password="pass123")
    bot_manor = ensure_manor(bot_user)
    BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="mid",
        growth_seed=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=bot_manor,
        highest_cleared_floor=10,
        total_clear_rounds=20,
        best_cleared_at=now,
    )

    wheel_event = ArenaWheelEvent.objects.create(
        status=ArenaWheelEvent.Status.RUNNING,
        current_bout_number=1,
    )
    e_a = ArenaWheelEntry.objects.create(event=wheel_event, manor=manor, team="A", team_order=1)
    e_b = ArenaWheelEntry.objects.create(event=wheel_event, manor=bot_manor, team="B", team_order=1)
    ArenaWheelBout.objects.create(
        event=wheel_event,
        bout_number=1,
        team_a_entry=e_a,
        team_b_entry=e_b,
    )

    with connection.cursor() as cursor:
        for table in (
            "gameplay_message",
            "gameplay_arenatrialattempt",
            "gameplay_arenatrialprogress",
            "gameplay_botprofile",
            "gameplay_arenawheelevent",
            "gameplay_arenawheelbout",
        ):
            cursor.execute(f"ANALYZE TABLE `{table}`")

    # 校验 A: BattleReportDetailView 收件人 EXISTS 走 battle_report 索引且无 filesort
    with CaptureQueriesContext(connection) as msg_ctx:
        assert Message.objects.filter(battle_report_id=report.pk, manor_id=manor.pk).exists() is True
    msg_exists_sql = msg_ctx[-1]["sql"]
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN {msg_exists_sql}")
        cols = [col[0] for col in cursor.description]
        msg_plan_rows = [dict(zip(cols, row)) for row in cursor.fetchall()]
    assert msg_plan_rows[0]["type"] in {"ref", "const", "eq_ref"}
    msg_plan_key = str(msg_plan_rows[0]["key"])
    assert msg_plan_key == "msg_report_manor_cr_idx" or "battle_report_id" in msg_plan_key
    assert "Using filesort" not in str(msg_plan_rows[0]["Extra"] or "")

    # 校验 B: ArenaWheelEvent 10s 扫描 Exists 内表走唯一索引 eq_ref，无 Using temporary
    due_latest_bout = ArenaWheelBout.objects.filter(
        event_id=OuterRef("pk"),
        bout_number=OuterRef("current_bout_number"),
        created_at__lte=now - timedelta(seconds=300),
    )
    wheel_qs = (
        ArenaWheelEvent.objects.alias(_has_due_bout=Exists(due_latest_bout))
        .filter(
            Q(status=ArenaWheelEvent.Status.PREPARING, prepare_ends_at__lte=now)
            | Q(status=ArenaWheelEvent.Status.RUNNING, current_bout_number=0)
            | Q(status=ArenaWheelEvent.Status.RUNNING, current_bout_number__gt=0, _has_due_bout=True)
        )
        .order_by("updated_at", "id")
    )
    wheel_plan_text = wheel_qs.explain(format="traditional")
    assert "unique_arena_wheel_bout_number" in wheel_plan_text
    assert "eq_ref" in wheel_plan_text
    assert "Using temporary" not in wheel_plan_text

    # 校验 C: ArenaTrialAttempt 每层最新尝试聚合走 arena_trial_floor_latest_idx 覆盖索引
    trial_attempt_plan = (
        ArenaTrialAttempt.objects.filter(cycle=cycle, manor=manor)
        .values("floor")
        .annotate(latest_id=Max("id"))
        .explain(format="traditional")
    )
    assert "arena_trial_floor_latest_idx" in trial_attempt_plan
    assert "Using index" in trial_attempt_plan

    # 校验 D: ArenaTrialProgress 排行反连接走 gameplay_botprofile eq_ref + Not exists
    trial_rank_plan = (
        ArenaTrialProgress.objects.select_related("manor")
        .filter(cycle=cycle, highest_cleared_floor__gt=0, manor__bot_profile__isnull=True)
        .order_by("-highest_cleared_floor", "total_clear_rounds", "best_cleared_at", "manor_id")[:50]
        .explain(format="traditional")
    )
    assert "gameplay_botprofile" in trial_rank_plan
    assert "Not exists" in trial_rank_plan


@pytest.mark.django_db(transaction=True)
def test_redis_gear_set_catalog_cross_connection_cache_and_invalidation():
    """验证套装目录缓存在真实 Redis 7 下的序列化复用、返回值隔离以及事务提交后的双阶段失效一致性。"""
    _require_redis_cache()
    invalidate_gear_set_catalog_cache()

    suffix = uuid.uuid4().hex[:8]
    set_key = f"redis_set_{suffix}"
    payload = {
        "set_key": set_key,
        "set_description": "Redis 实测套装",
        "set_bonus": {"pieces": 2, "bonus": {"force": 50}},
    }
    ItemTemplate.objects.create(
        key=f"equip_redis_helmet_{suffix}",
        name="云霄头盔",
        effect_type="equip_helmet",
        rarity="purple",
        effect_payload=payload,
    )

    # 1) 首次回源查库并写入真实 Redis 7
    sets_by_key, _base_keys = get_gear_set_catalog()
    assert set_key in sets_by_key
    assert cache.get(GEAR_SET_CATALOG_CACHE_KEY) is not None

    # 2) 二次读取命中 Redis 7：0 SQL，且修改返回字典不会污染 Redis 缓存
    equipped = SimpleNamespace(key=f"equip_redis_helmet_{suffix}", set_key=set_key)
    with CaptureQueriesContext(connection) as cached_ctx:
        gear_sets_1, set_map_1 = _build_gear_set_context([SimpleNamespace(template=equipped)])
    assert len(cached_ctx) == 0
    assert len(gear_sets_1) == 1
    gear_sets_1[0]["bonus"]["pieces"] = 999
    set_map_1[set_key]["members"][0]["equipped"] = False

    with CaptureQueriesContext(connection) as cached_ctx_2:
        gear_sets_2, set_map_2 = _build_gear_set_context([SimpleNamespace(template=equipped)])
    assert len(cached_ctx_2) == 0
    assert gear_sets_2[0]["bonus"]["pieces"] == 2
    assert set_map_2[set_key]["members"][0]["equipped"] is True

    # 3) 模拟经典跨 worker 并发竞态：事务修改 ItemTemplate 尚未 commit 时，
    # 另一 worker 回源并把旧目录写回 Redis；事务 commit 时 on_commit 回调必须再次清掉旧缓存。
    new_key = f"equip_redis_armor_{suffix}"
    with transaction.atomic():
        ItemTemplate.objects.create(
            key=new_key,
            name="云霄战甲",
            effect_type="equip_armor",
            rarity="purple",
            effect_payload=payload,
        )
        # 模拟另一 worker 在事务提交前读库（隔离级别下读不到未提交新行）并回填旧快照进 Redis
        cache.set(GEAR_SET_CATALOG_CACHE_KEY, (sets_by_key, _base_keys), 300)
        assert cache.get(GEAR_SET_CATALOG_CACHE_KEY) is not None

    # 事务 commit 后 on_commit 钩子应已清理掉刚才被并发回填的旧缓存
    assert cache.get(GEAR_SET_CATALOG_CACHE_KEY) is None

    _gear_sets_3, set_map_3 = _build_gear_set_context([SimpleNamespace(template=equipped)])
    assert [m["key"] for m in set_map_3[set_key]["members"]] == [new_key, f"equip_redis_helmet_{suffix}"]
