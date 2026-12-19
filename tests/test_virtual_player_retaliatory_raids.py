"""虚拟玩家主动反制踢馆、城墙沙盘匹配、48小时偏差处决与退役保护测试。"""

from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.utils import timezone

from battle.models import TroopTemplate
from core.utils.yaml_validators import validate_all_configs, validate_virtual_player_raids
from gameplay import tasks as gameplay_tasks
from gameplay.constants import BuildingKeys, PVPConstants
from gameplay.models import (
    ArenaTournament,
    ArenaVirtualDemand,
    ArenaVirtualReserveMember,
    BotProfile,
    BotRetaliationPlan,
    Building,
    BuildingType,
    JailPrisoner,
    Manor,
    Message,
    PlayerTroop,
    QiannvProgress,
    RaidRun,
    ScoutRecord,
)
from gameplay.services.jail import cleanup_virtual_player_jail
from gameplay.services.manor.core import ensure_manor
from gameplay.services.raid.combat import capture as capture_service
from gameplay.services.virtual_player_core.maintenance_lifecycle import (
    is_virtual_profile_raid_or_jail_protected,
    retire_locked_virtual_player_if_unprotected,
)
from gameplay.services.virtual_player_raids import (
    VirtualPlayerPrisonerExecutionConfig,
    VirtualPlayerRaidConfig,
    VirtualPlayerRaidMatchmakingConfig,
    calculate_provocation_score,
    compute_bot_prisoner_execute_at,
    evaluate_virtual_player_retaliation_for_raid,
    execute_due_virtual_player_prisoners,
    load_virtual_player_raid_config,
    process_due_virtual_player_raids,
    select_bot_raid_match,
)
from gameplay.tasks import virtual_players as virtual_player_tasks
from guests.models import Guest, GuestStatus, GuestTemplate

pytestmark = pytest.mark.django_db


def _make_mature_manor(user, *, prestige: int = 2000, region: str = "central") -> Manor:
    manor = ensure_manor(user)
    manor.prestige = prestige
    manor.region = region
    manor.newbie_protection_until = timezone.now() - timedelta(days=1)
    manor.peace_shield_until = None
    manor.save(update_fields=["prestige", "region", "newbie_protection_until", "peace_shield_until"])
    return manor


def _make_bot(
    user,
    *,
    prestige: int = 2000,
    region: str = "central",
    archetype: str = BotProfile.Archetype.DOJO,
    state: str = BotProfile.State.ACTIVE,
    is_ladder_dedicated: bool = False,
) -> tuple[Manor, BotProfile]:
    now = timezone.now()
    manor = _make_mature_manor(user, prestige=prestige, region=region)
    profile = BotProfile.objects.create(
        manor=manor,
        archetype=archetype,
        state=state,
        prestige_band="mid",
        target_prestige_band="mid",
        current_prestige_band="mid",
        growth_seed=101,
        growth_stage=3,
        next_growth_at=now + timedelta(hours=2),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
        is_ladder_dedicated=is_ladder_dedicated,
    )
    return manor, profile


def _ensure_troop_templates() -> tuple[TroopTemplate, TroopTemplate]:
    scout_tpl, _ = TroopTemplate.objects.get_or_create(
        key=PVPConstants.SCOUT_TROOP_KEY,
        defaults={"name": "探子", "base_attack": 1, "base_defense": 1, "base_hp": 10},
    )
    combat_tpl, _ = TroopTemplate.objects.get_or_create(
        key="dao_ke",
        defaults={"name": "刀客", "base_attack": 22, "base_defense": 18, "base_hp": 120},
    )
    return scout_tpl, combat_tpl


def _set_building(manor: Manor, key: str, level: int, name: str) -> None:
    bt, _ = BuildingType.objects.get_or_create(key=key, defaults={"name": name})
    Building.objects.update_or_create(manor=manor, building_type=bt, defaults={"level": level})
    manor.invalidate_building_cache()


def _create_guest(
    manor: Manor,
    tpl: GuestTemplate,
    *,
    level: int = 30,
    force: int = 120,
    defense: int = 100,
    agility: int = 80,
    hp: int = 2400,
    status: str = GuestStatus.IDLE,
) -> Guest:
    return Guest.objects.create(
        manor=manor,
        template=tpl,
        level=level,
        force=force,
        intellect=40,
        defense_stat=defense,
        agility=agility,
        luck=20,
        current_hp=hp,
        status=status,
    )


def test_virtual_player_raids_yaml_validates_cleanly():
    config = load_virtual_player_raid_config()
    assert config.enabled is True
    assert config.provocation_window_hours == 48
    assert config.trigger_probability_for_score(2.5) == 0.0
    assert config.trigger_probability_for_score(3.0) == pytest.approx(0.15)
    assert config.trigger_probability_for_score(5.0) == pytest.approx(0.50)
    assert config.trigger_probability_for_score(8.0) == pytest.approx(0.85)
    assert config.prisoner_execution.hold_hours == 48
    assert config.prisoner_execution.jitter_minutes_max == 120

    all_result = validate_all_configs(Path(settings.BASE_DIR) / "data")
    assert all_result.is_valid, all_result.format_report()

    bad = validate_virtual_player_raids({"enabled": "yes", "delay_minutes_min": 50, "delay_minutes_max": 10})
    assert not bad.is_valid


def test_48h_provocation_curve_capture_bonus_and_cooldown(django_user_model):
    now = timezone.now()
    real_manor = _make_mature_manor(django_user_model.objects.create_user(username="prov_real"), prestige=3000)
    bot_manor, _ = _make_bot(django_user_model.objects.create_user(username="prov_bot"), prestige=3000)

    # 1 场超过 48 小时的旧胜场不应计入。
    old_run = RaidRun.objects.create(
        attacker=real_manor,
        defender=bot_manor,
        is_attacker_victory=True,
        status=RaidRun.Status.COMPLETED,
    )
    RaidRun.objects.filter(pk=old_run.pk).update(started_at=now - timedelta(hours=50))

    # 1 场失败不计入。
    RaidRun.objects.create(
        attacker=real_manor,
        defender=bot_manor,
        is_attacker_victory=False,
        status=RaidRun.Status.COMPLETED,
    )

    # 2 场普通胜场 -> 挑衅度 2.0，低于门槛 3.0，不触发。
    for _ in range(2):
        run = RaidRun.objects.create(
            attacker=real_manor,
            defender=bot_manor,
            is_attacker_victory=True,
            status=RaidRun.Status.COMPLETED,
        )
    assert calculate_provocation_score(real_manor, now=now) == pytest.approx(2.0)
    assert evaluate_virtual_player_retaliation_for_raid(run.pk, now=now, rng=random.Random(1)) is None

    # 再赢 1 场并抓人 -> 2.0 + 1.5 = 3.5，达到 3 次门槛 (15%)。
    third_run = RaidRun.objects.create(
        attacker=real_manor,
        defender=bot_manor,
        is_attacker_victory=True,
        status=RaidRun.Status.COMPLETED,
        battle_rewards={"capture": {"guest_name": "测试俘虏"}},
    )
    assert calculate_provocation_score(real_manor, now=now) == pytest.approx(3.5)

    # 固定随机数确保命中概率触发。
    class _AlwaysHitRng(random.Random):
        def random(self) -> float:
            return 0.05

        def randint(self, a: int, b: int) -> int:
            return a

    plan = evaluate_virtual_player_retaliation_for_raid(third_run.pk, now=now, rng=_AlwaysHitRng())
    assert plan is not None
    assert plan.target_manor_id == real_manor.pk
    assert plan.status == BotRetaliationPlan.Status.SCHEDULED
    assert plan.provocation_score == pytest.approx(3.5)
    assert now + timedelta(minutes=40) <= plan.scheduled_action_at <= now + timedelta(minutes=480)

    # 已有活跃反制计划时不得重复排期。
    assert evaluate_virtual_player_retaliation_for_raid(third_run.pk, now=now, rng=_AlwaysHitRng()) is None

    # 计划结束并进入冷却期后，同样不得重复触发。
    plan.status = BotRetaliationPlan.Status.COMPLETED
    plan.cooldown_until = now + timedelta(hours=36)
    plan.save(update_fields=["status", "cooldown_until"])
    assert evaluate_virtual_player_retaliation_for_raid(third_run.pk, now=now, rng=_AlwaysHitRng()) is None


def test_wall_aware_matchmaking_and_empty_garrison_anti_bullying(django_user_model):
    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="mm_warrior_tpl",
        name="校场武士",
        rarity="purple",
        archetype="military",
        base_attack=120,
        base_defense=100,
        base_hp=2000,
        base_agility=80,
    )

    target = _make_mature_manor(django_user_model.objects.create_user(username="mm_target"), prestige=4000)
    _set_building(target, BuildingKeys.WALL, 4, "城墙")
    _set_building(target, BuildingKeys.ARROW_TOWER, 3, "箭塔")
    _create_guest(target, tpl, level=35, force=150, defense=130, agility=90, hp=3000)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=40)

    # 弱机器人：面对城墙+箭塔必败，应被淘汰。
    weak_bot, _ = _make_bot(django_user_model.objects.create_user(username="mm_weak_bot"), prestige=4000)
    _create_guest(weak_bot, tpl, level=5, force=30, defense=25, agility=30, hp=600)
    PlayerTroop.objects.create(manor=weak_bot, troop_template=combat_tpl, count=5)

    # 适中强敌机器人：能突破城防并与防守方打得有来有回。
    fair_bot, _ = _make_bot(django_user_model.objects.create_user(username="mm_fair_bot"), prestige=4000)
    _create_guest(fair_bot, tpl, level=45, force=220, defense=180, agility=100, hp=4500)
    _create_guest(fair_bot, tpl, level=40, force=200, defense=160, agility=95, hp=4000)
    PlayerTroop.objects.create(manor=fair_bot, troop_template=combat_tpl, count=140)

    # 排位专属宿敌绝不可被选入大地图反制。
    ladder_bot, _ = _make_bot(
        django_user_model.objects.create_user(username="mm_ladder_bot"),
        prestige=4000,
        is_ladder_dedicated=True,
    )
    _create_guest(ladder_bot, tpl, level=45, force=220, defense=180, agility=100, hp=4500)
    PlayerTroop.objects.create(manor=ladder_bot, troop_template=combat_tpl, count=140)

    cfg = VirtualPlayerRaidConfig(
        matchmaking=VirtualPlayerRaidMatchmakingConfig(
            target_win_rate_min=0.40,
            target_win_rate_max=0.70,
            min_acceptable_win_rate=0.20,
            max_acceptable_win_rate=0.85,
            simulation_trials=5,
        )
    )
    match = select_bot_raid_match(target, now=now, config=cfg, rng=random.Random(7))
    assert match is not None
    assert match.attacker_manor.pk == fair_bot.pk
    assert match.attacker_manor.pk != ladder_bot.pk
    assert match.estimated_win_rate is not None
    assert 0.20 <= match.estimated_win_rate <= 0.85

    # 空城无城防防欺负测试：玩家仅有一名低战外出门客，超级巨无霸机器人不得趁虚欺负。
    empty_target = _make_mature_manor(django_user_model.objects.create_user(username="mm_empty_target"), prestige=1000)
    _set_building(empty_target, BuildingKeys.WALL, 0, "城墙")
    _set_building(empty_target, BuildingKeys.ARROW_TOWER, 0, "箭塔")
    _create_guest(empty_target, tpl, level=5, force=30, defense=25, agility=20, hp=500, status=GuestStatus.DEPLOYED)

    whale_bot, _ = _make_bot(django_user_model.objects.create_user(username="mm_whale_bot"), prestige=1000)
    _create_guest(whale_bot, tpl, level=80, force=800, defense=700, agility=200, hp=20000)
    PlayerTroop.objects.create(manor=whale_bot, troop_template=combat_tpl, count=300)

    blocked_match = select_bot_raid_match(empty_target, now=now, config=cfg, rng=random.Random(7))
    assert blocked_match is None


def test_executor_scout_then_raid_and_direct_raid_flows(django_user_model, monkeypatch):
    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="exec_warrior_tpl",
        name="反制先锋",
        rarity="blue",
        archetype="military",
        base_attack=100,
        base_defense=80,
        base_hp=1800,
        base_agility=70,
    )

    target = _make_mature_manor(django_user_model.objects.create_user(username="exec_target"), prestige=2500)
    _set_building(target, BuildingKeys.WALL, 0, "城墙")
    _set_building(target, BuildingKeys.ARROW_TOWER, 0, "箭塔")
    bot, _ = _make_bot(django_user_model.objects.create_user(username="exec_bot"), prestige=2500)
    bot_guest = _create_guest(bot, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
    PlayerTroop.objects.create(manor=bot, troop_template=combat_tpl, count=60)
    # 玩家无城防且有同等战力门客外出，配对空城兵力封顶（0.55 * 60 = 33）vs 20 防守兵力，胜率稳定落于挑战区间。
    _create_guest(target, tpl, level=25, force=110, defense=90, agility=70, hp=2000, status=GuestStatus.DEPLOYED)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=20)

    # 避免测试中真正向 Celery broker 投递异步任务。
    monkeypatch.setattr("gameplay.services.raid.scout_followups.schedule_scout_completion", lambda *a, **k: None)
    monkeypatch.setattr("gameplay.services.raid.scout_followups.schedule_scout_return_completion", lambda *a, **k: None)
    monkeypatch.setattr("gameplay.services.raid.combat.runs._dispatch_raid_battle_task", lambda *a, **k: None)

    plan = BotRetaliationPlan.objects.create(
        target_manor=target,
        status=BotRetaliationPlan.Status.SCHEDULED,
        behavior_mode=BotRetaliationPlan.BehaviorMode.SCOUT_THEN_RAID,
        provocation_score=4.0,
        scheduled_action_at=now - timedelta(minutes=1),
    )

    # 第一步：自动补 1 名探子并走真实侦察流程。
    res1 = process_due_virtual_player_raids(now=now, rng=random.Random(3))
    assert res1["scouted"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.SCOUTING
    assert plan.attacker_manor_id == bot.pk
    assert plan.scout_record_id is not None
    assert ScoutRecord.objects.filter(pk=plan.scout_record_id, attacker=bot, defender=target).exists()

    # 第二步：侦察完成后到达延迟时间，同一名虚拟玩家发起真实踢馆并向玩家发「敌军来袭」警报。
    after_scout = plan.scheduled_action_at + timedelta(minutes=1)
    res2 = process_due_virtual_player_raids(now=after_scout, rng=random.Random(3))
    assert res2["launched"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.MARCHING
    assert plan.raid_run_id is not None
    assert plan.cooldown_until is not None and plan.cooldown_until > after_scout
    assert RaidRun.objects.filter(pk=plan.raid_run_id, attacker=bot, defender=target).exists()
    assert Message.objects.filter(manor=target, title__contains="敌军来袭").exists()
    bot_guest.refresh_from_db()
    assert bot_guest.status == GuestStatus.DEPLOYED

    # 踢馆结束后再次扫描自动将计划收敛为 COMPLETED。
    RaidRun.objects.filter(pk=plan.raid_run_id).update(status=RaidRun.Status.COMPLETED)
    res3 = process_due_virtual_player_raids(now=after_scout + timedelta(hours=2), rng=random.Random(3))
    assert res3["synced"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.COMPLETED


def test_bot_capture_sets_48h_jitter_and_auto_executes_with_notice_and_qiannv_reset(django_user_model, settings):
    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    real_owner = _make_mature_manor(django_user_model.objects.create_user(username="exec_real_owner"), prestige=3000)
    bot_manor, _ = _make_bot(django_user_model.objects.create_user(username="exec_bot_captor"), prestige=3000)
    _set_building(bot_manor, BuildingKeys.JAIL, 5, "监牢")

    yan_tpl, _ = GuestTemplate.objects.get_or_create(
        key="orig_yan_chixia",
        defaults={"name": "燕赤霞", "rarity": "orange", "archetype": "military"},
    )
    progress = QiannvProgress.objects.create(manor=real_owner, yan_obtained=True)
    guest = _create_guest(real_owner, yan_tpl, level=40)

    run = RaidRun.objects.create(attacker=bot_manor, defender=real_owner)
    report = SimpleNamespace(
        winner="attacker",
        defender_team=[{"guest_id": guest.pk}],
        attacker_team=[],
    )
    outcomes = capture_service._resolve_raid_capture_outcomes(run, report, True, rng=random.Random(5))
    assert "capture" in outcomes

    prisoner = JailPrisoner.objects.get(captor=bot_manor, original_manor=real_owner, guest_template=yan_tpl)
    assert prisoner.bot_execute_at is not None
    delta = prisoner.bot_execute_at - prisoner.captured_at
    assert timedelta(hours=48) <= delta <= timedelta(hours=50)

    # 49 小时但尚未到随机偏差处决点时：旧 cleanup_virtual_player_jail 不会抢先静默销毁它。
    before_exec = prisoner.bot_execute_at - timedelta(minutes=5)
    cleanup_result = cleanup_virtual_player_jail(cutoff=before_exec)
    assert cleanup_result.released == 0
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.HELD

    # 到达 bot_execute_at 后，自动处决任务执行原生处决、发「门客被处决通知」并重置原主倩女获取标记。
    exec_result = execute_due_virtual_player_prisoners(now=prisoner.bot_execute_at + timedelta(minutes=1))
    assert exec_result["executed"] == 1
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.EXECUTED
    assert Message.objects.filter(manor=real_owner, title="门客被处决通知").exists()
    progress.refresh_from_db()
    assert progress.yan_obtained is False


def test_bot_retirement_deferred_while_holding_prisoner_or_raiding(django_user_model):
    now = timezone.now()
    real_owner = _make_mature_manor(django_user_model.objects.create_user(username="retire_real"), prestige=2000)
    bot_manor, profile = _make_bot(django_user_model.objects.create_user(username="retire_bot"), prestige=2000)
    profile.retire_at = now - timedelta(minutes=5)
    profile.save(update_fields=["retire_at"])

    tpl = GuestTemplate.objects.create(key="retire_guard_tpl", name="被押门客", rarity="green")
    prisoner = JailPrisoner.objects.create(
        captor=bot_manor,
        original_manor=real_owner,
        guest_template=tpl,
        original_guest_name="被押门客",
        original_level=20,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.HELD,
        bot_execute_at=compute_bot_prisoner_execute_at(
            now,
            config=VirtualPlayerRaidConfig(
                prisoner_execution=VirtualPlayerPrisonerExecutionConfig(
                    hold_hours=48, jitter_minutes_min=10, jitter_minutes_max=10
                )
            ),
        ),
    )

    assert is_virtual_profile_raid_or_jail_protected(manor_id=bot_manor.pk) is True
    assert retire_locked_virtual_player_if_unprotected(profile, now=now) is False
    profile.refresh_from_db()
    assert profile.state != BotProfile.State.RETIRED
    assert profile.next_growth_at == now + timedelta(hours=1)

    # 囚徒结清后允许正常退役。
    prisoner.status = JailPrisoner.Status.EXECUTED
    prisoner.save(update_fields=["status"])
    assert is_virtual_profile_raid_or_jail_protected(manor_id=bot_manor.pk) is False
    assert retire_locked_virtual_player_if_unprotected(profile, now=now) is True
    profile.refresh_from_db()
    assert profile.state == BotProfile.State.RETIRED


def test_scout_only_and_post_scout_peace_shield_abort(django_user_model, monkeypatch):
    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="scout_only_tpl",
        name="试探先锋",
        rarity="blue",
        archetype="military",
        base_attack=100,
        base_defense=80,
        base_hp=1800,
        base_agility=70,
    )
    target = _make_mature_manor(django_user_model.objects.create_user(username="so_target"), prestige=2500)
    _set_building(target, BuildingKeys.WALL, 0, "城墙")
    _set_building(target, BuildingKeys.ARROW_TOWER, 0, "箭塔")
    bot, _ = _make_bot(django_user_model.objects.create_user(username="so_bot"), prestige=2500)
    _create_guest(bot, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
    PlayerTroop.objects.create(manor=bot, troop_template=combat_tpl, count=60)
    _create_guest(target, tpl, level=25, force=110, defense=90, agility=70, hp=2000, status=GuestStatus.DEPLOYED)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=20)

    monkeypatch.setattr("gameplay.services.raid.scout_followups.schedule_scout_completion", lambda *a, **k: None)
    monkeypatch.setattr("gameplay.services.raid.scout_followups.schedule_scout_return_completion", lambda *a, **k: None)
    monkeypatch.setattr("gameplay.services.raid.combat.runs._dispatch_raid_battle_task", lambda *a, **k: None)
    # 固定沙盘胜率，避免移除死闪避 RNG 后 5 场镜像试算波动干扰状态机验证。
    monkeypatch.setattr(
        "gameplay.services.virtual_player_raids.matchmaking.simulate_matchup_win_rate",
        lambda **_kwargs: 0.55,
    )

    # 1. SCOUT_ONLY：侦察完后直接退却，不发兵。
    scout_only_plan = BotRetaliationPlan.objects.create(
        target_manor=target,
        status=BotRetaliationPlan.Status.SCHEDULED,
        behavior_mode=BotRetaliationPlan.BehaviorMode.SCOUT_ONLY,
        provocation_score=3.0,
        scheduled_action_at=now - timedelta(minutes=1),
    )
    assert process_due_virtual_player_raids(now=now, rng=random.Random(11))["scouted"] == 1
    scout_only_plan.refresh_from_db()
    assert scout_only_plan.status == BotRetaliationPlan.Status.SCOUTING
    after = scout_only_plan.scheduled_action_at + timedelta(minutes=1)
    assert process_due_virtual_player_raids(now=after, rng=random.Random(11))["completed"] == 1
    scout_only_plan.refresh_from_db()
    assert scout_only_plan.status == BotRetaliationPlan.Status.COMPLETED
    assert scout_only_plan.cancel_reason == "scout_only_retreat"
    assert scout_only_plan.raid_run_id is None

    # 2. SCOUT_THEN_RAID 侦察期间玩家开启免战牌 -> 计划中止，不强行发兵。
    shielded_plan = BotRetaliationPlan.objects.create(
        target_manor=target,
        attacker_manor=bot,
        status=BotRetaliationPlan.Status.SCOUTING,
        behavior_mode=BotRetaliationPlan.BehaviorMode.SCOUT_THEN_RAID,
        provocation_score=5.0,
        scheduled_action_at=after - timedelta(minutes=1),
    )
    target.peace_shield_until = after + timedelta(hours=8)
    target.save(update_fields=["peace_shield_until"])
    assert process_due_virtual_player_raids(now=after, rng=random.Random(11))["cancelled"] == 1
    shielded_plan.refresh_from_db()
    assert shielded_plan.status == BotRetaliationPlan.Status.CANCELLED
    assert shielded_plan.cancel_reason == "target_protected_after_scout"


def test_qiannv_prisoner_30d_and_return_mail_expiry_reset_obtained(django_user_model):
    from gameplay.services.jail_expiration import release_expired_prisoner_if_needed
    from gameplay.services.jail_return import (
        deliver_prisoner_back_to_original_manor_locked,
        expire_pending_return_prisoner_locked,
    )

    now = timezone.now()
    owner = _make_mature_manor(django_user_model.objects.create_user(username="qn_exp_owner"), prestige=2000)
    captor = _make_mature_manor(django_user_model.objects.create_user(username="qn_exp_captor"), prestige=2000)
    ning_tpl, _ = GuestTemplate.objects.get_or_create(
        key="orig_ning_caichen",
        defaults={"name": "宁采臣", "rarity": "purple", "archetype": "civil"},
    )
    xiaoqian_tpl, _ = GuestTemplate.objects.get_or_create(
        key="orig_nie_xiaoqian",
        defaults={"name": "聂小倩", "rarity": "orange", "archetype": "civil"},
    )
    progress = QiannvProgress.objects.create(manor=owner, ning_obtained=True, xiaoqian_obtained=True)

    # 1. 满 30 天自动释放后复位原主宁采臣标记。
    p1 = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=ning_tpl,
        original_guest_name="宁采臣",
        original_level=20,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p1.pk).update(captured_at=now - timedelta(days=31))
    p1.refresh_from_db()
    assert release_expired_prisoner_if_needed(p1, as_of=now) is True
    p1.refresh_from_db()
    assert p1.status == JailPrisoner.Status.RELEASED
    progress.refresh_from_db()
    assert progress.ning_obtained is False

    # 2. 放归进入返还邮件附件（有 24h 有效期），逾期未领失效后复位原主聂小倩标记。
    filler_tpl = GuestTemplate.objects.create(key="qn_filler_tpl", name="占位门客", rarity="green")
    for _ in range(owner.guest_capacity):
        Guest.objects.create(manor=owner, template=filler_tpl, level=1, status=GuestStatus.IDLE)
    for _ in range(owner.xiaoyao_capacity):
        Guest.objects.create(manor=owner, template=filler_tpl, level=1, status=GuestStatus.VACATION)

    p2 = JailPrisoner.objects.create(
        captor=captor,
        original_manor=owner,
        guest_template=xiaoqian_tpl,
        original_guest_name="聂小倩",
        original_level=30,
        loyalty=50,
        captured_loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    return_result = deliver_prisoner_back_to_original_manor_locked(p2, reason="release", now=now)
    assert return_result.expires_at is not None
    p2.refresh_from_db()
    assert p2.status == JailPrisoner.Status.PENDING_RETURN
    assert expire_pending_return_prisoner_locked(p2, now=return_result.expires_at + timedelta(minutes=1)) is True
    p2.refresh_from_db()
    assert p2.status == JailPrisoner.Status.RELEASED
    progress.refresh_from_db()
    assert progress.xiaoqian_obtained is False


def test_scale_loadout_scales_by_squad_capacity_not_raw_stock(django_user_model):
    from gameplay.services.virtual_player_raids.matchmaking import _scale_loadout_for_squad

    manor = _make_mature_manor(django_user_model.objects.create_user(username="scale_cap_u"), prestige=2000)
    tpl = GuestTemplate.objects.create(key="scale_cap_tpl", name="带兵测试", rarity="blue", archetype="military")
    guest = _create_guest(manor, tpl, level=10, force=50, defense=50, agility=50, hp=1000)

    # 庄园囤了 5000 兵，远超门客带兵上限；降档 0.50 与 0.25 必须按实际可带上限真实缩放。
    big_stock = {"dao_ke": 3000, "dao_sheng": 2000}
    unit_powers = {"dao_ke": 80.0, "dao_sheng": 260.0}
    full = _scale_loadout_for_squad(big_stock, [guest], 1.0, troop_unit_powers=unit_powers)
    half = _scale_loadout_for_squad(big_stock, [guest], 0.5, troop_unit_powers=unit_powers)
    quarter = _scale_loadout_for_squad(big_stock, [guest], 0.25, troop_unit_powers=unit_powers)
    assert sum(full.values()) > sum(half.values()) > sum(quarter.values()) > 0
    assert sum(half.values()) == pytest.approx(sum(full.values()) * 0.5, abs=2)


def test_matchmaking_empty_garrison_with_wall_uses_recallable_roster_and_skips_zero_guest_manor(django_user_model):
    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="recall_wall_tpl",
        name="外出主力",
        rarity="purple",
        archetype="military",
        base_attack=120,
        base_defense=100,
        base_hp=2000,
        base_agility=80,
    )

    # 玩家有 4 级城墙 + 3 级箭塔，但主力全部外出（0 空闲驻防）；应按可召回主力阵容匹配，不可卡出永久免疫。
    target = _make_mature_manor(django_user_model.objects.create_user(username="recall_target"), prestige=4000)
    _set_building(target, BuildingKeys.WALL, 4, "城墙")
    _set_building(target, BuildingKeys.ARROW_TOWER, 3, "箭塔")
    _create_guest(target, tpl, level=35, force=150, defense=130, agility=90, hp=3000, status=GuestStatus.DEPLOYED)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=40)

    fair_bot, _ = _make_bot(django_user_model.objects.create_user(username="recall_fair_bot"), prestige=4000)
    _create_guest(fair_bot, tpl, level=45, force=220, defense=180, agility=100, hp=4500)
    _create_guest(fair_bot, tpl, level=40, force=200, defense=160, agility=95, hp=4000)
    PlayerTroop.objects.create(manor=fair_bot, troop_template=combat_tpl, count=140)

    cfg = VirtualPlayerRaidConfig(
        matchmaking=VirtualPlayerRaidMatchmakingConfig(
            target_win_rate_min=0.40,
            target_win_rate_max=0.70,
            min_acceptable_win_rate=0.20,
            max_acceptable_win_rate=0.85,
            simulation_trials=5,
            empty_garrison_max_power_ratio=3.5,
        )
    )
    match = select_bot_raid_match(target, now=now, config=cfg, rng=random.Random(9))
    assert match is not None
    assert match.attacker_manor.pk == fair_bot.pk
    assert match.is_empty_garrison_fallback is True
    assert match.estimated_win_rate is not None

    # 庄园彻底 0 门客（刚被清空/纯萌新）时绝不趁火打劫。
    empty_manor = _make_mature_manor(django_user_model.objects.create_user(username="zero_guest_target"), prestige=4000)
    assert select_bot_raid_match(empty_manor, now=now, config=cfg, rng=random.Random(9)) is None


@pytest.mark.django_db(transaction=True)
def test_matchmaking_never_calls_select_for_update_outside_transaction(django_user_model, monkeypatch):
    from django.db.models.query import QuerySet

    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="no_sfu_tpl",
        name="只读校检",
        rarity="blue",
        archetype="military",
        base_attack=100,
        base_defense=80,
        base_hp=1800,
        base_agility=70,
    )
    target = _make_mature_manor(django_user_model.objects.create_user(username="no_sfu_target"), prestige=2500)
    bot, _ = _make_bot(django_user_model.objects.create_user(username="no_sfu_bot"), prestige=2500)
    _create_guest(target, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
    _create_guest(bot, tpl, level=25, force=115, defense=92, agility=72, hp=2100)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=40)
    PlayerTroop.objects.create(manor=bot, troop_template=combat_tpl, count=60)

    def _forbid_select_for_update(self, *args, **kwargs):
        raise AssertionError("select_for_update must not be called in read-only matchmaking")

    monkeypatch.setattr(QuerySet, "select_for_update", _forbid_select_for_update)
    match = select_bot_raid_match(target, now=now, rng=random.Random(5))
    assert match is None or match.attacker_manor.pk == bot.pk


def test_executor_defers_under_incoming_raid_or_repeat_loot_cooldown(django_user_model):
    from battle.models import BattleReport

    now = timezone.now()
    target = _make_mature_manor(django_user_model.objects.create_user(username="pile_target"), prestige=3000)
    other_real = _make_mature_manor(django_user_model.objects.create_user(username="pile_real_att"), prestige=3000)

    # 1. 目标当前已有其他真人敌军来袭 -> 延后执行，不集火围殴。
    incoming = RaidRun.objects.create(
        attacker=other_real,
        defender=target,
        status=RaidRun.Status.MARCHING,
    )
    plan = BotRetaliationPlan.objects.create(
        target_manor=target,
        status=BotRetaliationPlan.Status.SCHEDULED,
        behavior_mode=BotRetaliationPlan.BehaviorMode.DIRECT_RAID,
        provocation_score=4.0,
        scheduled_action_at=now - timedelta(minutes=1),
    )
    res1 = process_due_virtual_player_raids(now=now, rng=random.Random(2))
    assert res1["deferred"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.SCHEDULED
    assert plan.scheduled_action_at >= now + timedelta(minutes=60)

    # 2. 真人来袭结束且玩家刚刚战败（处于 60 分钟免掠冷却期）-> 继续顺延。
    report1 = BattleReport.objects.create(
        manor=other_real,
        opponent_name=target.display_name,
        battle_type="raid",
        winner="attacker",
        starts_at=now - timedelta(minutes=11),
        completed_at=now - timedelta(minutes=10),
    )
    BattleReport.objects.filter(pk=report1.pk).update(created_at=now - timedelta(minutes=10))
    RaidRun.objects.filter(pk=incoming.pk).update(
        status=RaidRun.Status.COMPLETED,
        is_attacker_victory=True,
        battle_report=report1,
    )
    plan.scheduled_action_at = now - timedelta(minutes=1)
    plan.save(update_fields=["scheduled_action_at"])
    res2 = process_due_virtual_player_raids(now=now, rng=random.Random(2))
    assert res2["deferred"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.SCHEDULED
    assert plan.scheduled_action_at > now + timedelta(minutes=50)

    # 3. 玩家 24h 内已防守战败 2 次（达到每日免掠/免抓上限）-> 取消本次计划不再补刀。
    report2 = BattleReport.objects.create(
        manor=other_real,
        opponent_name=target.display_name,
        battle_type="raid",
        winner="attacker",
        starts_at=now - timedelta(hours=3, minutes=1),
        completed_at=now - timedelta(hours=3),
    )
    BattleReport.objects.filter(pk=report2.pk).update(created_at=now - timedelta(hours=3))
    RaidRun.objects.create(
        attacker=other_real,
        defender=target,
        status=RaidRun.Status.COMPLETED,
        is_attacker_victory=True,
        battle_report=report2,
    )
    BattleReport.objects.filter(pk=report1.pk).update(created_at=now - timedelta(hours=2))
    plan.scheduled_action_at = now - timedelta(minutes=1)
    plan.save(update_fields=["scheduled_action_at"])
    res3 = process_due_virtual_player_raids(now=now, rng=random.Random(2))
    assert res3["cancelled"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.CANCELLED
    assert plan.cancel_reason == "target_repeat_loot_daily_limit"


def test_virtual_player_raid_celery_tasks_registered():
    assert gameplay_tasks.process_virtual_player_raids_task is virtual_player_tasks.process_virtual_player_raids_task
    assert (
        gameplay_tasks.execute_due_virtual_player_prisoners_task
        is virtual_player_tasks.execute_due_virtual_player_prisoners_task
    )
    assert "gameplay.process_virtual_player_raids" in settings.CELERY_TIMER_MAINTENANCE_TASKS
    assert "gameplay.execute_due_virtual_player_prisoners" in settings.CELERY_TIMER_MAINTENANCE_TASKS
    assert "process-virtual-player-raids" in settings.CELERY_BEAT_SCHEDULE
    assert "execute-due-virtual-player-prisoners" in settings.CELERY_BEAT_SCHEDULE


def test_matchmaking_excludes_retired_abandoned_arena_reserve_and_injured_guests(django_user_model, monkeypatch):
    now = timezone.now()
    _scout_tpl, combat_tpl = _ensure_troop_templates()
    tpl = GuestTemplate.objects.create(
        key="guard_filter_tpl",
        name="准入校验武士",
        rarity="blue",
        archetype="military",
        base_attack=100,
        base_defense=80,
        base_hp=1800,
        base_agility=70,
    )
    target = _make_mature_manor(django_user_model.objects.create_user(username="gf_target"), prestige=2500)
    _set_building(target, BuildingKeys.WALL, 0, "城墙")
    _set_building(target, BuildingKeys.ARROW_TOWER, 0, "箭塔")
    _create_guest(target, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
    PlayerTroop.objects.create(manor=target, troop_template=combat_tpl, count=100)

    # 1. RETIRED、ABANDONED 与竞技场后备租约中的虚拟玩家均不可被选为反制进攻方。
    retired_bot, _ = _make_bot(
        django_user_model.objects.create_user(username="gf_retired"),
        prestige=2500,
        state=BotProfile.State.RETIRED,
    )
    abandoned_bot, _ = _make_bot(
        django_user_model.objects.create_user(username="gf_abandoned"),
        prestige=2500,
        state=BotProfile.State.ABANDONED,
    )
    reserve_bot, reserve_profile = _make_bot(
        django_user_model.objects.create_user(username="gf_reserve"),
        prestige=2500,
        state=BotProfile.State.ACTIVE,
    )
    tournament = ArenaTournament.objects.create()
    demand = ArenaVirtualDemand.objects.create(tournament=tournament)
    ArenaVirtualReserveMember.objects.create(demand=demand, profile=reserve_profile)

    for ineligible in (retired_bot, abandoned_bot, reserve_bot):
        _create_guest(ineligible, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
        PlayerTroop.objects.create(manor=ineligible, troop_template=combat_tpl, count=60)

    assert select_bot_raid_match(target, now=now, rng=random.Random(13)) is None

    # 2. 加入一名正常 ACTIVE 候选者后可正常匹配，且在空城回退下遵守 empty_garrison_troop_ratio 兵力封顶。
    active_bot, _ = _make_bot(
        django_user_model.objects.create_user(username="gf_active"),
        prestige=2500,
        state=BotProfile.State.ACTIVE,
    )
    active_guest = _create_guest(active_bot, tpl, level=25, force=110, defense=90, agility=70, hp=2000)
    PlayerTroop.objects.create(manor=active_bot, troop_template=combat_tpl, count=200)

    # 目标门客全部转为 INJURED 时，不可作为可召回战力参与空城回退。
    target.guests.update(status=GuestStatus.INJURED)
    assert select_bot_raid_match(target, now=now, rng=random.Random(13)) is None

    # 目标门客为 DEPLOYED 时，空城回退生效，且攻方兵力严格受 empty_garrison_troop_ratio 封顶。
    target.guests.update(status=GuestStatus.DEPLOYED)
    cfg = VirtualPlayerRaidConfig(
        matchmaking=VirtualPlayerRaidMatchmakingConfig(
            target_win_rate_min=0.35,
            target_win_rate_max=0.75,
            min_acceptable_win_rate=0.20,
            max_acceptable_win_rate=0.85,
            simulation_trials=5,
            troop_ratio_steps=(1.0, 0.85, 0.70, 0.55, 0.40, 0.25),
            empty_garrison_troop_ratio=0.50,
            empty_garrison_max_power_ratio=1.50,
        )
    )
    # 固定沙盘胜率，避免移除死闪避 RNG 后 5 场镜像试算波动干扰空城兵力上限验证。
    monkeypatch.setattr(
        "gameplay.services.virtual_player_raids.matchmaking.simulate_matchup_win_rate",
        lambda **_kwargs: 0.55,
    )
    match = select_bot_raid_match(target, now=now, config=cfg, rng=random.Random(13))
    assert match is not None
    assert match.attacker_manor.pk == active_bot.pk
    assert match.is_empty_garrison_fallback is True
    from guests.guest_combat_stats import resolve_guest_combat_stats

    effective_max = min(int(resolve_guest_combat_stats(active_guest).troop_capacity), 200)
    assert sum(match.troop_loadout.values()) <= int(round(effective_max * 0.50))


def test_validate_virtual_player_raids_strict_checks():
    bad_win_rates = validate_virtual_player_raids(
        {
            "matchmaking": {
                "min_acceptable_win_rate": 0.60,
                "target_win_rate_min": 0.45,
                "target_win_rate_max": 0.65,
                "max_acceptable_win_rate": 0.75,
            }
        }
    )
    assert not bad_win_rates.is_valid

    bad_steps = validate_virtual_player_raids({"matchmaking": {"troop_ratio_steps": [0.5, 0.8]}})
    assert not bad_steps.is_valid

    bad_nan = validate_virtual_player_raids({"scout_behavior_weights": {"scout_then_raid": float("nan")}})
    assert not bad_nan.is_valid

    bad_unknown_only = validate_virtual_player_raids({"scout_behavior_weights": {"unknown_mode": 1.0}})
    assert not bad_unknown_only.is_valid

    bad_archetypes = validate_virtual_player_raids({"preferred_archetypes": ["unknown_arch"]})
    assert not bad_archetypes.is_valid

    bad_dup_probs = validate_virtual_player_raids({"trigger_probabilities": {"3": 0.15, "3.0": 0.25}})
    assert not bad_dup_probs.is_valid

    bad_empty_ratio = validate_virtual_player_raids({"matchmaking": {"empty_garrison_troop_ratio": 0.01}})
    assert not bad_empty_ratio.is_valid


@pytest.mark.django_db
def test_rescue_victory_does_not_trigger_retaliation_and_executor_retry_handles_mutated_status(
    django_user_model, monkeypatch
):
    from django.db import DatabaseError
    from django.db.models import BigIntegerField, F
    from django.db.models.functions import Abs, Cast

    from gameplay.services.virtual_player_raids import executor as raid_executor

    now = timezone.now()
    player = _make_mature_manor(django_user_model.objects.create_user(username="retal_rescue_p"), prestige=5000)
    bot, _ = _make_bot(django_user_model.objects.create_user(username="retal_rescue_b"), prestige=4000)

    # 先制造足够挑衅度，随后玩家发兵解救自家俘虏获胜，不得借救人战触发反制排期。
    for idx in range(3):
        RaidRun.objects.create(
            attacker=player,
            defender=bot,
            status=RaidRun.Status.COMPLETED,
            is_attacker_victory=True,
            battle_at=now - timedelta(hours=idx + 1),
            return_at=now - timedelta(hours=idx + 1),
            completed_at=now - timedelta(hours=idx + 1),
            battle_rewards={"loot": {"silver": 100}},
        )
    rescue_run = RaidRun.objects.create(
        attacker=player,
        defender=bot,
        status=RaidRun.Status.COMPLETED,
        is_attacker_victory=True,
        battle_at=now,
        return_at=now,
        completed_at=now,
        battle_rewards={"rescue": {"rescued_count": 1}},
    )
    cfg = VirtualPlayerRaidConfig(
        enabled=True,
        trigger_probabilities=((1.0, 1.0),),
    )
    assert (
        evaluate_virtual_player_retaliation_for_raid(rescue_run.pk, now=now, config=cfg, rng=random.Random(1)) is None
    )

    # 验证声望差值排序显式执行 Cast(..., BigIntegerField())，防止 MySQL UNSIGNED 减法触发 1690 溢出。
    qs = BotProfile.objects.annotate(_prestige_gap=Abs(Cast(F("manor__prestige"), BigIntegerField()) - 5000))
    assert "CAST(" in str(qs.query).upper()

    # 验证 _process_scheduled_plan 先修改内存 plan.status 后保存失败时，重试计数仍能准确递增并在达上限后取消。
    plan = BotRetaliationPlan.objects.create(
        target_manor=player,
        status=BotRetaliationPlan.Status.SCHEDULED,
        behavior_mode=BotRetaliationPlan.BehaviorMode.DIRECT_RAID,
        scheduled_action_at=now - timedelta(minutes=1),
        provocation_score=4.0,
    )

    def _mutate_and_fail(target_plan, **_kwargs):
        target_plan.status = BotRetaliationPlan.Status.MARCHING
        raise DatabaseError("simulated save error after in-memory status mutation")

    monkeypatch.setattr(raid_executor, "_process_scheduled_plan", _mutate_and_fail)

    for expected_retry in range(1, raid_executor.MAX_PLAN_EXECUTION_RETRIES):
        plan.scheduled_action_at = now - timedelta(minutes=1)
        plan.save(update_fields=["scheduled_action_at"])
        raid_executor.process_due_virtual_player_raids(now=now, config=cfg, rng=random.Random(2))
        plan.refresh_from_db()
        assert plan.status == BotRetaliationPlan.Status.SCHEDULED
        assert plan.cancel_reason == f"exec_error_retry:{expected_retry}"

    plan.scheduled_action_at = now - timedelta(minutes=1)
    plan.save(update_fields=["scheduled_action_at"])
    raid_executor.process_due_virtual_player_raids(now=now, config=cfg, rng=random.Random(2))
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.CANCELLED
    assert plan.cancel_reason == "exec_error_max_retries"


def test_retaliation_after_commit_degrades_on_operational_error_and_reconciles_orphan_dispatch(
    django_user_model, monkeypatch
):
    from django.db import OperationalError

    from gameplay.services import runtime_configs
    from gameplay.services.virtual_player_raids import config as vp_raid_config
    from gameplay.services.virtual_player_raids import executor as raid_executor
    from gameplay.services.virtual_player_raids import provocation

    # 1. after_commit 回调遇到瞬态 OperationalError 降级不冒泡
    monkeypatch.setattr(
        provocation,
        "evaluate_virtual_player_retaliation_for_raid",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OperationalError("lock wait timeout")),
    )
    provocation.schedule_retaliation_evaluation_after_commit(999999)

    # 2. 孤儿活跃踢馆幂等认领：不重复调用 start_raid
    now = timezone.now()
    player = _make_mature_manor(django_user_model.objects.create_user(username="reconcile_player"), prestige=5000)
    bot, _profile = _make_bot(django_user_model.objects.create_user(username="reconcile_bot"), prestige=5000)
    plan = BotRetaliationPlan.objects.create(
        target_manor=player,
        status=BotRetaliationPlan.Status.SCHEDULED,
        behavior_mode=BotRetaliationPlan.BehaviorMode.DIRECT_RAID,
        scheduled_action_at=now - timedelta(minutes=1),
        provocation_score=4.0,
    )
    orphan_run = RaidRun.objects.create(
        attacker=bot,
        defender=player,
        status=RaidRun.Status.MARCHING,
        started_at=plan.created_at + timedelta(seconds=1),
        battle_at=now + timedelta(minutes=20),
        return_at=now + timedelta(minutes=40),
    )
    monkeypatch.setattr(
        raid_executor,
        "start_raid",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not dispatch duplicate raid")),
    )
    cfg = VirtualPlayerRaidConfig(enabled=True)
    counts = raid_executor.process_due_virtual_player_raids(now=now, config=cfg, rng=random.Random(3))
    assert counts["launched"] == 1
    plan.refresh_from_db()
    assert plan.status == BotRetaliationPlan.Status.MARCHING
    assert plan.raid_run_id == orphan_run.pk

    # 3. reload_runtime_configs 刷新虚拟玩家反制配置缓存
    calls: list[str] = []
    monkeypatch.setattr(vp_raid_config, "clear_virtual_player_raid_config_cache", lambda: calls.append("clear"))
    summary = runtime_configs.reload_runtime_configs()
    assert calls == ["clear"]
    assert summary["virtual_player_raid_tiers"] >= 1
    assert "virtual_player_raid_tiers=" in runtime_configs.format_runtime_config_summary(summary)
