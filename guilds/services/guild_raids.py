from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, cast

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from battle.execution import BattleOptions, execute_battle
from battle.random_context import (
    LEGACY_BATTLE_ENGINE_VERSION,
    RNG_STREAM_LOOT,
    BattleRandomContext,
    current_replay_metadata,
)
from battle.replay_audit import audit_battle_replay_metadata
from battle.services import validate_troop_capacity
from core.exceptions import BattlePreparationError, GuildValidationError, InvalidBattleSnapshotError
from core.utils.celery import safe_apply_async
from core.utils.db_locks import self_lock_targets
from gameplay.models import Manor
from gameplay.services.battle_salvage import calculate_battle_salvage
from gameplay.services.battle_snapshots import (
    build_guest_battle_snapshots,
    build_guest_snapshot_proxies,
    validate_battle_troop_loadout,
)
from gameplay.services.manor.core import ensure_manor
from gameplay.services.pvp_runtime.lifecycle import TravelTimeline

from .. import constants as guild_constants
from ..models import Guild, GuildRaidRun
from . import guild_troops
from .guild_dispatch import load_dispatch_lineup_rows, lock_manage_member, normalize_positive_ids
from .guild_raid_failure import fail_guild_raid_and_release_resources
from .guild_raid_loot import grant_guild_raid_battle_rewards, grant_reserved_guild_raid_loot, reserve_guild_raid_loot
from .guild_raid_messages import send_guild_raid_report_messages, send_guild_raid_warning_messages
from .guild_raid_rules import (
    calculate_guild_raid_travel_time,
    can_attack_guild,
    evaluate_guild_raid_anti_farm_policy,
    get_guild_battle_block_reason,
    reset_guild_pvp_counters_if_needed,
)
from .guild_raid_support import apply_guild_defeat_protection as _apply_guild_defeat_protection
from .guild_raid_support import dispatch_countdown_for_run as _dispatch_countdown_for_run
from .guild_raid_support import load_defender_guests as _load_defender_guests
from .guild_raid_support import lock_guild_pair as _lock_guild_pair
from .technology import build_guild_troop_tech_levels, get_guild_dispatch_capacity

logger = logging.getLogger(__name__)


class _InactiveAttackerGuildError(RuntimeError):
    pass


IN_FLIGHT_GUILD_RAID_STATUSES = (
    GuildRaidRun.Status.MARCHING,
    GuildRaidRun.Status.BATTLING,
    GuildRaidRun.Status.RETURNING,
    GuildRaidRun.Status.RETREATED,
)


def schedule_guild_raid_completion(run: GuildRaidRun) -> None:
    from ..tasks import complete_guild_raid_task

    run_id = run.id

    def _dispatch_completion() -> None:
        dispatch_now = timezone.now()
        countdown = _dispatch_countdown_for_run(run)
        dispatched = safe_apply_async(
            complete_guild_raid_task,
            args=[run_id],
            countdown=countdown,
            defer_long_eta=True,
            logger=logger,
            log_message=f"guild raid completion dispatch failed: run_id={run_id}",
        )
        if dispatched:
            return
        if countdown == 0:
            process_due_guild_raid(run, now=dispatch_now)
            return
        logger.error(
            "guild raid completion dispatch returned False; relying on scan_due_guild_raids",
            extra={"task_name": "complete_guild_raid_task", "run_id": run_id},
        )

    transaction.on_commit(_dispatch_completion)


def refresh_due_guild_raids(guild: Guild, *, now=None, include_incoming_marching: bool = False) -> int:
    processed_at = now or timezone.now()
    due_filter = Q(
        attacker_guild=guild,
        status=GuildRaidRun.Status.MARCHING,
        battle_at__isnull=False,
        battle_at__lte=processed_at,
    ) | Q(
        attacker_guild=guild,
        status__in=[GuildRaidRun.Status.RETURNING, GuildRaidRun.Status.RETREATED],
        return_at__isnull=False,
        return_at__lte=processed_at,
    )
    if include_incoming_marching:
        due_filter |= Q(
            defender_guild=guild,
            status=GuildRaidRun.Status.MARCHING,
            battle_at__isnull=False,
            battle_at__lte=processed_at,
        )
    due_runs = list(
        GuildRaidRun.objects.select_related(
            "attacker_guild",
            "attacker_guild__founder",
            "defender_guild",
            "defender_guild__founder",
            "started_by__user",
            "battle_report",
        )
        .filter(due_filter)
        .order_by("battle_at", "return_at", "id")
    )
    processed_count = 0
    for due_run in due_runs:
        if process_due_guild_raid(due_run, now=processed_at):
            processed_count += 1
    return processed_count


def process_due_guild_pvp_activity(guild: Guild, *, now=None, include_incoming_marching: bool = True) -> int:
    return refresh_due_guild_raids(
        guild,
        now=now,
        include_incoming_marching=include_incoming_marching,
    )


def prepare_guild_pvp_read_state(guild: Guild, *, now=None) -> None:
    del guild, now


def _schedule_guild_raid_warning_messages(run: GuildRaidRun) -> None:
    def _send_warning_messages_after_commit() -> None:
        send_guild_raid_warning_messages(run)

    transaction.on_commit(_send_warning_messages_after_commit)


def _schedule_guild_raid_report_messages(run: GuildRaidRun, report: Any) -> None:
    def _send_report_messages_after_commit() -> None:
        send_guild_raid_report_messages(run, report)

    transaction.on_commit(_send_report_messages_after_commit)


def start_guild_raid(
    *,
    guild: Guild,
    defender_guild: Guild,
    operator,
    pool_entry_ids: list[int],
    troop_loadout: dict[str, int],
) -> GuildRaidRun:
    if guild.pk == defender_guild.pk:
        raise GuildValidationError("不能进攻自己的帮会")

    refresh_due_guild_raids(guild)
    return _start_guild_raid_atomic(
        guild=guild,
        defender_guild=defender_guild,
        operator=operator,
        pool_entry_ids=pool_entry_ids,
        troop_loadout=troop_loadout,
    )


@transaction.atomic
def _start_guild_raid_atomic(
    *,
    guild: Guild,
    defender_guild: Guild,
    operator,
    pool_entry_ids: list[int],
    troop_loadout: dict[str, int],
) -> GuildRaidRun:
    locked_guild, locked_defender = _lock_guild_pair(
        attacker_guild_id=guild.pk,
        defender_guild_id=defender_guild.pk,
        require_active=True,
    )

    now = timezone.now()
    today = timezone.localdate(now)
    reset_guild_pvp_counters_if_needed(locked_guild, today=today)
    reset_guild_pvp_counters_if_needed(locked_defender, today=today)
    can_attack, blocked_reason = can_attack_guild(attacker_guild=locked_guild, defender_guild=locked_defender, now=now)
    if not can_attack:
        raise GuildValidationError(blocked_reason or "当前不可发起帮会攻击")

    membership = lock_manage_member(guild=locked_guild, operator=operator, permission_label="发起帮会攻击")

    if (
        GuildRaidRun.objects.select_for_update()
        .filter(
            attacker_guild=locked_guild,
            status__in=IN_FLIGHT_GUILD_RAID_STATUSES,
        )
        .exists()
    ):
        raise GuildValidationError("当前已有帮会对战队伍出征中")

    normalized_pool_entry_ids = normalize_positive_ids(pool_entry_ids)
    if not normalized_pool_entry_ids:
        raise GuildValidationError("请选择至少一名上阵门客")

    lineup_rows = load_dispatch_lineup_rows(guild=locked_guild, pool_entry_ids=normalized_pool_entry_ids)
    dispatch_limit = get_guild_dispatch_capacity(locked_guild)
    if len(lineup_rows) > dispatch_limit:
        raise GuildValidationError(f"本次最多只能派出 {dispatch_limit} 名门客")

    guests = [row.pool_entry.source_guest for row in lineup_rows if row.pool_entry.source_guest is not None]
    guest_snapshots = build_guest_battle_snapshots(guests, include_identity=True)
    attacker_troop_tech_snapshot = build_guild_troop_tech_levels(locked_guild)
    normalized_troops = guild_troops.normalize_guild_troop_loadout(troop_loadout or {})
    try:
        validate_troop_capacity(guests, normalized_troops)
    except BattlePreparationError as exc:
        raise GuildValidationError(str(exc)) from exc
    normalized_troops = guild_troops.deduct_guild_troops(guild=locked_guild, loadout=normalized_troops)
    travel_time = calculate_guild_raid_travel_time(locked_guild, guests, normalized_troops)
    replay_metadata = current_replay_metadata()
    run = GuildRaidRun.objects.create(
        attacker_guild=locked_guild,
        defender_guild=locked_defender,
        started_by=membership,
        status=GuildRaidRun.Status.MARCHING,
        selected_guest_count=len(guests),
        guest_ids=[guest.id for guest in guests],
        guest_snapshots=guest_snapshots,
        troop_loadout=normalized_troops,
        attacker_troop_tech_snapshot=attacker_troop_tech_snapshot,
        travel_time=travel_time,
        started_at=now,
        battle_at=now + timedelta(seconds=travel_time),
        return_at=now + timedelta(seconds=travel_time * 2),
        **replay_metadata,
    )
    locked_guild.silver = max(0, int(locked_guild.silver or 0) - guild_constants.GUILD_PVP_FIXED_ATTACK_COST_SILVER)
    locked_guild.pvp_attack_count_today = int(locked_guild.pvp_attack_count_today or 0) + 1
    # 禁止战败保护期内的帮会通过主动出击 1 次立刻清空自身 12h 战败护盾（防小号帮配合秒清护盾反复被洗）。
    locked_guild.save(update_fields=["silver", "pvp_attack_count_today"])
    locked_defender.pvp_defense_count_today = int(locked_defender.pvp_defense_count_today or 0) + 1
    locked_defender.save(update_fields=["pvp_defense_count_today"])
    schedule_guild_raid_completion(run)
    _schedule_guild_raid_warning_messages(run)
    return run


def _lock_guild_roots_for_raid_run(run_id: int) -> tuple[Guild, Guild] | None:
    guild_ids = GuildRaidRun.objects.filter(pk=run_id).values_list("attacker_guild_id", "defender_guild_id").first()
    if guild_ids is None:
        return None
    return _lock_guild_pair(attacker_guild_id=guild_ids[0], defender_guild_id=guild_ids[1])


def _ensure_guild_raid_replay_metadata(run_id: int) -> None:
    """Persist replay metadata independently from the battle transaction."""

    with transaction.atomic():
        locked_guilds = _lock_guild_roots_for_raid_run(run_id)
        if locked_guilds is None:
            return
        locked_run = GuildRaidRun.objects.select_for_update().filter(pk=run_id).first()
        if locked_run is None or locked_run.status != GuildRaidRun.Status.MARCHING:
            return
        if (
            int(locked_run.base_seed or 0) > 0
            and int(locked_run.rng_version or 0) > 0
            and locked_run.battle_engine_version != LEGACY_BATTLE_ENGINE_VERSION
        ):
            return
        metadata = current_replay_metadata()
        locked_run.base_seed = int(metadata["base_seed"])
        locked_run.rng_version = int(metadata["rng_version"])
        locked_run.battle_engine_version = str(metadata["battle_engine_version"])
        locked_run.save(update_fields=["base_seed", "rng_version", "battle_engine_version"])


def _report_owner_user_id_for_raid_run(run_id: int) -> int | None:
    owner_ids = (
        GuildRaidRun.objects.filter(pk=run_id).values_list("started_by__user_id", "attacker_guild__founder_id").first()
    )
    if owner_ids is None:
        return None
    return owner_ids[0] or owner_ids[1]


def _ensure_report_owner_for_raid_run(run_id: int) -> int | None:
    owner_user_id = _report_owner_user_id_for_raid_run(run_id)
    if owner_user_id is None:
        logger.error("Guild raid report owner is unavailable: run_id=%s", run_id)
        return None
    if Manor.objects.filter(user_id=owner_user_id).exists():
        return owner_user_id

    user = get_user_model().objects.filter(pk=owner_user_id).first()
    if user is None:
        logger.error(
            "Guild raid report owner user is missing: run_id=%s user_id=%s",
            run_id,
            owner_user_id,
        )
        return None
    ensure_manor(user)
    return owner_user_id


def _lock_report_owner_manor_for_raid_run(run_id: int, *, owner_user_id: int) -> Manor | None:
    return Manor.objects.select_for_update().filter(user_id=owner_user_id).first()


def _locked_raid_report_owner_user_id(run: GuildRaidRun) -> int | None:
    started_by = run.started_by
    if started_by is not None:
        return started_by.user_id
    return run.attacker_guild.founder_id


def _refund_defender_daily_defense_count_locked(defender_locked: Guild, *, started_at: Any) -> None:
    """未发生实际战斗即撤退或折返时，若仍处同一统计日则返还防守方今日被攻次数。"""
    started_date = timezone.localdate(started_at) if started_at else None
    if (
        started_date is not None
        and defender_locked.pvp_defense_count_reset_at == started_date
        and int(defender_locked.pvp_defense_count_today or 0) > 0
    ):
        defender_locked.pvp_defense_count_today = int(defender_locked.pvp_defense_count_today) - 1
        defender_locked.save(update_fields=["pvp_defense_count_today"])


def request_retreat(*, run: GuildRaidRun, operator) -> None:
    now = timezone.now()
    overdue_guild: Guild | None = None

    with transaction.atomic():
        locked_guilds = _lock_guild_roots_for_raid_run(run.pk)
        if locked_guilds is None:
            raise GuildValidationError("帮会出征不存在")
        attacker_locked, defender_locked = locked_guilds
        lock_manage_member(guild=attacker_locked, operator=operator, permission_label="撤回帮会攻击")
        locked_run = (
            GuildRaidRun.objects.select_for_update(of=self_lock_targets())
            .select_related("attacker_guild")
            .filter(pk=run.pk)
            .first()
        )
        if locked_run is None:
            raise GuildValidationError("帮会出征不存在")

        if locked_run.status != GuildRaidRun.Status.MARCHING:
            raise GuildValidationError("当前出征不可撤回")

        if locked_run.battle_at is not None and locked_run.battle_at <= now:
            overdue_guild = locked_run.attacker_guild
        else:
            retreat_schedule = TravelTimeline.from_activity(locked_run).retreat_schedule(now=now)
            locked_run.status = GuildRaidRun.Status.RETREATED
            locked_run.blocked_reason = "主动撤回"
            locked_run.return_at = retreat_schedule.return_at
            locked_run.save(update_fields=["status", "blocked_reason", "return_at"])
            # 主动撤回未发生实际战斗，若仍处于同一统计日则返还防守方今日被攻上限，
            # 防止盟友小帮通过“秒出秒撤”低成本刷满目标每日 3 次被攻保护。
            _refund_defender_daily_defense_count_locked(defender_locked, started_at=locked_run.started_at)
            schedule_guild_raid_completion(locked_run)
            return

    if overdue_guild is not None:
        refresh_due_guild_raids(overdue_guild, now=now)
    raise GuildValidationError("当前出征不可撤回")


def process_guild_raid_battle(run: GuildRaidRun, *, now=None) -> bool:
    _ensure_guild_raid_replay_metadata(run.pk)
    owner_user_id = _ensure_report_owner_for_raid_run(run.pk)
    if owner_user_id is None:
        return False
    processed_at = now or timezone.now()
    try:
        return _process_guild_raid_battle_atomic(
            run,
            now=processed_at,
            expected_report_owner_user_id=owner_user_id,
        )
    except InvalidBattleSnapshotError as exc:
        if exc.snapshot_kind == "troop_loadout":
            failure_reason = GuildRaidRun.FailureReason.INVALID_TROOP_LOADOUT
        elif exc.snapshot_kind == "attacker_lineup":
            failure_reason = GuildRaidRun.FailureReason.MISSING_ATTACKER_LINEUP
        else:
            failure_reason = GuildRaidRun.FailureReason.INVALID_GUEST_SNAPSHOT
        return fail_guild_raid_and_release_resources(
            run.pk,
            failure_reason=failure_reason,
            now=processed_at,
            failure_detail=str(exc),
        )
    except _InactiveAttackerGuildError:
        return fail_guild_raid_and_release_resources(
            run.pk,
            failure_reason=GuildRaidRun.FailureReason.INACTIVE_ATTACKER_GUILD,
            now=processed_at,
            failure_detail="attacker guild is inactive before battle",
            audit_event="inactive_guild_raid_blocked",
        )


@transaction.atomic
def _process_guild_raid_battle_atomic(
    run: GuildRaidRun,
    *,
    now=None,
    expected_report_owner_user_id: int,
) -> bool:
    processed_at = now or timezone.now()
    report_owner = _lock_report_owner_manor_for_raid_run(
        run.pk,
        owner_user_id=expected_report_owner_user_id,
    )
    if report_owner is None:
        return False
    locked_guilds = _lock_guild_roots_for_raid_run(run.pk)
    if locked_guilds is None:
        return False
    attacker_locked, defender_locked = locked_guilds
    locked_run = (
        GuildRaidRun.objects.select_for_update(of=self_lock_targets())
        .select_related(
            "attacker_guild",
            "attacker_guild__founder",
            "defender_guild",
            "defender_guild__founder",
            "started_by__user",
        )
        .filter(pk=run.pk)
        .first()
    )
    if locked_run is None or locked_run.status != GuildRaidRun.Status.MARCHING:
        return False
    if locked_run.battle_at is not None and locked_run.battle_at > processed_at:
        return False
    if _locked_raid_report_owner_user_id(locked_run) != expected_report_owner_user_id:
        logger.info(
            "Guild raid report owner changed during settlement; retrying from fresh state: run_id=%s",
            run.pk,
        )
        return False

    locked_run.attacker_guild = attacker_locked
    locked_run.defender_guild = defender_locked
    if not attacker_locked.is_active:
        raise _InactiveAttackerGuildError
    if not defender_locked.is_active:
        retreat_schedule = TravelTimeline.from_activity(locked_run).retreat_schedule(now=processed_at)
        locked_run.status = GuildRaidRun.Status.RETREATED
        locked_run.blocked_reason = "防守帮会已失效"
        locked_run.return_at = retreat_schedule.return_at
        locked_run.save(update_fields=["status", "blocked_reason", "return_at"])
        logger.warning(
            "inactive_guild_raid_blocked: run_id=%s inactive_guild_id=%s role=defender",
            locked_run.pk,
            defender_locked.pk,
            extra={
                "event": "inactive_guild_raid_blocked",
                "run_id": locked_run.pk,
                "guild_id": defender_locked.pk,
                "guild_role": "defender",
                "source_status": GuildRaidRun.Status.MARCHING,
                "target_status": GuildRaidRun.Status.RETREATED,
                "base_seed": locked_run.base_seed,
                "rng_version": locked_run.rng_version,
                "battle_engine_version": locked_run.battle_engine_version,
            },
        )
        schedule_guild_raid_completion(locked_run)
        return True
    blocked_reason = get_guild_battle_block_reason(defender_guild=defender_locked, now=processed_at)
    if blocked_reason:
        retreat_schedule = TravelTimeline.from_activity(locked_run).retreat_schedule(now=processed_at)
        locked_run.status = GuildRaidRun.Status.RETREATED
        locked_run.blocked_reason = blocked_reason
        locked_run.return_at = retreat_schedule.return_at
        locked_run.save(update_fields=["status", "blocked_reason", "return_at"])
        _refund_defender_daily_defense_count_locked(defender_locked, started_at=locked_run.started_at)
        schedule_guild_raid_completion(locked_run)
        return True

    if not isinstance(locked_run.guest_snapshots, list):
        raise InvalidBattleSnapshotError(
            "帮会出征门客快照数据无效",
            field_name="guest_snapshots",
        )
    if not locked_run.guest_snapshots:
        raise InvalidBattleSnapshotError(
            "帮会出征队伍缺少有效门客快照",
            snapshot_kind="attacker_lineup",
            field_name="guest_snapshots",
        )
    validated_troop_loadout = validate_battle_troop_loadout(locked_run.troop_loadout)

    locked_run.status = GuildRaidRun.Status.BATTLING
    locked_run.save(update_fields=["status"])

    guest_models = build_guest_snapshot_proxies(locked_run.guest_snapshots, include_guest_identity=True)
    battle_guest_models = cast(list[Any], guest_models)
    attacker_limit = max(1, int(getattr(locked_run, "selected_guest_count", 0) or len(battle_guest_models)))
    defender_live_guests = _load_defender_guests(defender_locked)
    # 帮会 PVP 使用独立战斗快照：不锁定、不恢复、不修改玩家真实门客的
    # HP、状态或忠诚度。源门客叛逃/删除或成员离会后，门客池清理会使后续阵容消失。
    defender_guest_snapshots = build_guest_battle_snapshots(defender_live_guests, include_identity=True)
    defender_guests = cast(
        list[Any],
        build_guest_snapshot_proxies(defender_guest_snapshots, include_guest_identity=True),
    )
    defender_setup = guild_troops.build_guild_defender_setup(guild=defender_locked)
    attacker_tech_levels = dict(locked_run.attacker_troop_tech_snapshot or {})
    if not attacker_tech_levels:
        attacker_tech_levels = build_guild_troop_tech_levels(attacker_locked)
    defender_limit = max(1, len(defender_guests) if defender_guests else attacker_limit)
    report = execute_battle(
        report_owner,
        battle_guest_models,
        battle_guest_models,
        BattleOptions(
            battle_type="guild_raid",
            seed=locked_run.base_seed,
            rng_version=locked_run.rng_version,
            battle_engine_version=locked_run.battle_engine_version,
            troop_loadout=validated_troop_loadout,
            fill_default_troops=False,
            defender_guests=defender_guests,
            defender_setup=defender_setup,
            opponent_name=defender_locked.name,
            auto_reward=False,
            send_message=False,
            apply_damage=False,
            apply_victory_loyalty=False,
            recover_live_guest_hp=False,
            validate_attacker_troop_capacity=False,
            limit=attacker_limit,
            defender_limit=defender_limit,
            attacker_tech_levels=attacker_tech_levels,
        ),
    )
    audit_battle_replay_metadata(
        locked_run,
        report,
        logger=logger,
        activity_kind="guild_raid_run",
    )
    guild_anti_farm = evaluate_guild_raid_anti_farm_policy(
        attacker_guild=attacker_locked,
        defender_guild=defender_locked,
        exclude_run_id=locked_run.pk,
        now=processed_at,
    )
    if guild_anti_farm["allow_story_progress"]:
        from gameplay.services.qixi_magpie import record_qixi_magpie_progress_from_report

        record_qixi_magpie_progress_from_report(
            report,
            source_key=f"battle_report:{report.pk}" if getattr(report, "pk", None) else f"guild_raid:{locked_run.pk}",
        )
    if defender_setup:
        guild_troops.apply_guild_troop_losses(
            guild=defender_locked,
            loadout=defender_setup.get("troop_loadout", {}),
            report=report,
            side="defender",
        )

    is_attacker_victory = getattr(report, "winner", "") == "attacker"
    loot_silver = 0
    loot_items: dict[str, int] = {}
    loot_item_contribution_costs: dict[str, int] = {}
    if is_attacker_victory:
        random_context = BattleRandomContext.create(
            locked_run.base_seed,
            rng_version=locked_run.rng_version,
        )
        loot_silver, loot_items, loot_item_contribution_costs = reserve_guild_raid_loot(
            attacker_guild=attacker_locked,
            defender_guild=defender_locked,
            guests=battle_guest_models,
            troop_loadout=locked_run.troop_loadout,
            battle_report=report,
            rng=random_context.rng(RNG_STREAM_LOOT),
            loot_multiplier=guild_anti_farm["loot_multiplier"],
        )
        if not guild_anti_farm["block_reason"] or loot_silver > 0 or loot_items:
            _apply_guild_defeat_protection(defender_locked, now=processed_at)

    if guild_anti_farm["allow_salvage_reward"]:
        exp_fruit_count, equipment_recovery = calculate_battle_salvage(report)
        reward_items = dict(equipment_recovery or {})
        if int(exp_fruit_count or 0) > 0:
            reward_items["experience_fruit"] = int(exp_fruit_count)
        winner_guild = attacker_locked if is_attacker_victory else defender_locked
        battle_rewards = grant_guild_raid_battle_rewards(guild=winner_guild, rewards=reward_items)
    else:
        battle_rewards = {}

    locked_run.status = GuildRaidRun.Status.RETURNING
    locked_run.battle_report = report
    locked_run.battle_rewards = battle_rewards
    locked_run.loot_silver = loot_silver
    locked_run.loot_items = loot_items
    locked_run.loot_item_contribution_costs = loot_item_contribution_costs
    locked_run.loot_settled = not is_attacker_victory
    locked_run.is_attacker_victory = is_attacker_victory
    locked_run.blocked_reason = guild_anti_farm["block_reason"]
    locked_run.battle_at = locked_run.battle_at or processed_at
    locked_run.save(
        update_fields=[
            "status",
            "battle_report",
            "battle_rewards",
            "loot_silver",
            "loot_items",
            "loot_item_contribution_costs",
            "loot_settled",
            "is_attacker_victory",
            "blocked_reason",
            "battle_at",
        ]
    )
    schedule_guild_raid_completion(locked_run)
    _schedule_guild_raid_report_messages(locked_run, report)
    return True


@transaction.atomic
def finalize_guild_raid(run: GuildRaidRun, *, now=None) -> bool:
    finalized_at = now or timezone.now()
    locked_guilds = _lock_guild_roots_for_raid_run(run.pk)
    if locked_guilds is None:
        return False
    attacker_locked, defender_locked = locked_guilds
    locked_run = (
        GuildRaidRun.objects.select_for_update(of=self_lock_targets())
        .select_related(
            "attacker_guild",
            "attacker_guild__founder",
            "defender_guild",
            "defender_guild__founder",
            "started_by__user",
            "battle_report",
        )
        .filter(pk=run.pk)
        .first()
    )
    if locked_run is None or locked_run.status not in (GuildRaidRun.Status.RETURNING, GuildRaidRun.Status.RETREATED):
        return False
    if locked_run.return_at is not None and locked_run.return_at > finalized_at:
        return False

    if not attacker_locked.is_active:
        return fail_guild_raid_and_release_resources(
            locked_run.pk,
            failure_reason=GuildRaidRun.FailureReason.INACTIVE_ATTACKER_GUILD,
            now=finalized_at,
            failure_detail="attacker guild is inactive before final settlement",
            audit_event="inactive_guild_raid_blocked",
        )

    if locked_run.status == GuildRaidRun.Status.RETREATED:
        surviving_troops = dict(locked_run.troop_loadout or {})
    else:
        surviving_troops = guild_troops.calculate_surviving_guild_troops(
            locked_run.troop_loadout,
            locked_run.battle_report,
        )
    locked_run.attacker_guild = attacker_locked
    locked_run.defender_guild = defender_locked
    guild_troops.add_guild_troops(guild=attacker_locked, loadout=surviving_troops)

    if locked_run.is_attacker_victory and not locked_run.loot_settled:
        grant_reserved_guild_raid_loot(
            attacker_guild=attacker_locked,
            loot_silver=locked_run.loot_silver,
            loot_items=dict(locked_run.loot_items or {}),
            loot_item_contribution_costs=dict(locked_run.loot_item_contribution_costs or {}),
        )

    locked_run.status = GuildRaidRun.Status.COMPLETED
    locked_run.loot_settled = True
    locked_run.completed_at = finalized_at
    locked_run.save(update_fields=["status", "loot_settled", "completed_at"])
    return True


def process_due_guild_raid(run: GuildRaidRun, *, now=None) -> bool:
    processed_at = now or timezone.now()
    if run.status == GuildRaidRun.Status.MARCHING:
        return process_guild_raid_battle(run, now=processed_at)
    if run.status in (GuildRaidRun.Status.RETURNING, GuildRaidRun.Status.RETREATED):
        return finalize_guild_raid(run, now=processed_at)
    return False
