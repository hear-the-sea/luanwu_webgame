"""Raid guest capture, own-guest rescue, and third-party prisoner steal logic."""

from __future__ import annotations

import logging
import random
from typing import Any, Callable, Dict, List, Optional, ParamSpec

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.utils.db_locks import self_lock_targets
from core.utils.infrastructure import INFRASTRUCTURE_EXCEPTIONS
from gameplay.constants import get_raid_capture_guest_rate, get_raid_third_party_steal_rate
from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate, WorldUniqueGuest
from guests.services.custom_guest import CUSTOM_GUEST_TEMPLATE_KEYS, is_custom_guest
from guests.services.world_unique import (
    WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
    capture_world_unique_guest,
    lock_world_unique_prisoner,
    release_world_unique_guest_after_raid,
    transfer_world_unique_prisoner,
)

from ....models import JailPrisoner, Manor, OathBond, RaidRun
from ...jail_expiration import release_expired_prisoners_for_captor
from ...jail_return import (
    RETURN_DESTINATION_MAIL,
    build_prisoner_guest_snapshot,
    deliver_prisoner_back_to_original_manor_locked,
)
from ...virtual_player_core.selectors import is_bot_manor_id
from ...virtual_player_raids.prisoners import compute_bot_prisoner_execute_at

logger = logging.getLogger(__name__)

ACTIVE_CAPTURE_CANDIDATE_WEIGHT = 2
VACATION_CAPTURE_CANDIDATE_WEIGHT = 1


def _resolve_capture_sides(run: RaidRun, is_attacker_victory: bool) -> tuple[Manor, Manor]:
    winner = run.attacker if is_attacker_victory else run.defender
    loser = run.defender if is_attacker_victory else run.attacker
    return winner, loser


def _can_attempt_capture(winner: Manor, *, losing_side: str, rng: random.Random, now: Any = None) -> bool:
    capacity = int(getattr(winner, "jail_capacity", 0) or 0)
    if capacity <= 0:
        return False

    release_expired_prisoners_for_captor(winner, as_of=now, locked_manors_by_id={winner.pk: winner})
    held_count = JailPrisoner.objects.filter(captor=winner, status=JailPrisoner.Status.HELD).count()
    if held_count >= capacity:
        return False

    capture_rate = get_raid_capture_guest_rate(losing_side=losing_side)
    if capture_rate <= 0:
        return False
    if rng.random() >= capture_rate:
        return False

    return True


def _resolve_bot_execute_at(captor: Manor, captured_at: Any, *, rng: random.Random | None = None) -> Any:
    if not is_bot_manor_id(captor.pk):
        return None
    return compute_bot_prisoner_execute_at(captured_at, rng=rng)


def _reset_transferred_prisoner_state(
    prisoner: JailPrisoner,
    winner: Manor,
    *,
    now: Any,
    rng: random.Random | None = None,
) -> None:
    """第三方俘虏易手给新关押方时重置关押计时与所有招降进度，并留存前任关押记录防过户洗白。"""
    from .anti_farm import append_prior_captor_to_snapshot

    append_prior_captor_to_snapshot(prisoner, now=now, next_captor_id=winner.pk)

    prisoner.captor = winner
    prisoner.captured_at = now
    prisoner.bot_execute_at = _resolve_bot_execute_at(winner, now, rng=rng)
    prisoner.loyalty = int(prisoner.captured_loyalty)
    prisoner.affinity = 0
    prisoner.stance_method = ""
    prisoner.taboo_method = ""
    prisoner.revealed_level = 0
    prisoner.milestone_stage = 0
    prisoner.interaction_date = None
    prisoner.interactions_today = 0
    prisoner.last_method = ""
    prisoner.same_method_streak = 0
    prisoner.observed_at = None
    prisoner.save(
        update_fields=[
            "captor",
            "captured_at",
            "bot_execute_at",
            "guest_snapshot",
            "loyalty",
            "affinity",
            "stance_method",
            "taboo_method",
            "revealed_level",
            "milestone_stage",
            "interaction_date",
            "interactions_today",
            "last_method",
            "same_method_streak",
            "observed_at",
        ]
    )


def _try_rescue_own_prisoner(
    winner: Manor,
    loser: Manor,
    *,
    locked_manors: dict[int, Manor],
    now: Any = None,
) -> Dict[str, Any] | None:
    """进攻获胜时优先 100% 解救敌方监牢中属于进攻方原属的未过期门客（不占牢位）。"""
    release_expired_prisoners_for_captor(loser, as_of=now, locked_manors_by_id=locked_manors)
    prisoner = (
        JailPrisoner.objects.select_for_update(of=self_lock_targets())
        .select_related("guest_template", "captor", "original_manor")
        .filter(
            captor=loser,
            original_manor=winner,
            status=JailPrisoner.Status.HELD,
        )
        .exclude(guest_template__key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY)
        .order_by("captured_at", "pk")
        .first()
    )
    if prisoner is None:
        return None

    result = deliver_prisoner_back_to_original_manor_locked(
        prisoner,
        reason="rescue",
        locked_original_manor=winner,
        send_direct_notice=False,
    )
    snapshot = prisoner.guest_snapshot if isinstance(prisoner.guest_snapshot, dict) else {}
    level = (
        int(result.guest.level)
        if result.guest is not None
        else max(1, int(snapshot.get("level", prisoner.original_level) or 1))
    )
    guest_name = result.guest.display_name if result.guest is not None else prisoner.display_name
    rarity = str(result.guest.rarity) if result.guest is not None else str(prisoner.guest_template.rarity)
    template_key = str(result.guest.template.key) if result.guest is not None else str(prisoner.guest_template.key)
    payload: Dict[str, Any] = {
        "guest_name": guest_name,
        "level": level,
        "rarity": rarity,
        "template_key": template_key,
        "from": "defender",
        "source": "rescue_own",
        "destination": result.destination,
        "prisoner_id": prisoner.pk,
    }
    if result.destination == RETURN_DESTINATION_MAIL and result.expires_at is not None:
        payload["expires_at"] = result.expires_at.isoformat()
    if result.message is not None:
        payload["return_message_id"] = result.message.pk
    return payload


def _try_steal_third_party_prisoner(
    winner: Manor,
    loser: Manor,
    *,
    rng: random.Random,
    locked_manors: dict[int, Manor],
    now: Any = None,
    exclude_raid_run_id: int | None = None,
) -> Dict[str, Any] | None:
    """进攻获胜时独立按概率夺取敌方监牢中的第三方未过期俘虏，并重置其招降与关押状态。"""
    if winner.jail_capacity <= 0:
        return None
    current_time = now or timezone.now()
    release_expired_prisoners_for_captor(winner, as_of=current_time, locked_manors_by_id=locked_manors)
    if JailPrisoner.objects.filter(captor=winner, status=JailPrisoner.Status.HELD).count() >= winner.jail_capacity:
        return None
    release_expired_prisoners_for_captor(loser, as_of=current_time, locked_manors_by_id=locked_manors)
    candidates = list(
        JailPrisoner.objects.select_for_update(of=self_lock_targets())
        .select_related("guest_template", "original_manor")
        .filter(captor=loser, status=JailPrisoner.Status.HELD)
        .exclude(original_manor=winner)
        .exclude(guest_template__key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY)
        .order_by("captured_at", "pk")
    )
    if not candidates:
        return None

    from .anti_farm import can_capture_prisoner_from_origin, can_steal_prisoner_from_captor

    # 与单个候选原主无关的「当前关押方」反过户/同帮冷却在循环外一次性短路判定，避免持锁期间对每个候选重复扫描近 30 天记录。
    if not can_steal_prisoner_from_captor(
        winner,
        loser,
        now=current_time,
        exclude_raid_run_id=exclude_raid_run_id,
    ):
        return None

    prisoner = next(
        (
            cand
            for cand in candidates
            if can_capture_prisoner_from_origin(
                winner,
                cand.original_manor,
                now=current_time,
                exclude_raid_run_id=exclude_raid_run_id,
            )
        ),
        None,
    )
    if prisoner is None:
        return None

    steal_rate = get_raid_third_party_steal_rate()
    if steal_rate <= 0 or rng.random() >= steal_rate:
        return None

    unique_state = lock_world_unique_prisoner(prisoner)
    _reset_transferred_prisoner_state(prisoner, winner, now=current_time, rng=rng)
    transfer_world_unique_prisoner(unique_state, winner)
    return {
        **_capture_guest_payload(
            prisoner.display_name, prisoner.guest_template.rarity, prisoner.guest_template.key, True
        ),
        "source": "enemy_jail",
        "prisoner_id": prisoner.pk,
    }


def _try_take_enemy_prisoner(
    winner: Manor,
    loser: Manor,
    *,
    rng: random.Random | None = None,
) -> Dict[str, Any] | None:
    """兼容旧调用：按锁序优先解救自家门客，否则尝试独立夺取第三方俘虏。"""
    locked_manors = {
        manor.pk: manor
        for manor in Manor.objects.select_for_update().filter(pk__in=sorted({winner.pk, loser.pk})).order_by("pk")
    }
    winner_locked = locked_manors[winner.pk]
    loser_locked = locked_manors[loser.pk]
    rescued = _try_rescue_own_prisoner(winner_locked, loser_locked, locked_manors=locked_manors)
    if rescued:
        return rescued
    return _try_steal_third_party_prisoner(
        winner_locked,
        loser_locked,
        rng=rng or random.Random(),
        locked_manors=locked_manors,
    )


def _collect_losing_guest_ids(report: Any, is_attacker_victory: bool) -> List[int]:
    losing_team = (report.defender_team or []) if is_attacker_victory else (report.attacker_team or [])
    losing_guest_ids: List[int] = []

    for entry in losing_team:
        guest_id = entry.get("guest_id") if isinstance(entry, dict) else None
        if not guest_id:
            continue
        try:
            losing_guest_ids.append(int(guest_id))
        except (TypeError, ValueError):
            continue

    return losing_guest_ids


def _filter_capture_candidates(losing_guest_ids: List[int]) -> List[int]:
    protected_guest_ids = set(
        Guest.objects.filter(
            id__in=losing_guest_ids,
        )
        .filter(Q(template__key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY) | Q(template__key__in=CUSTOM_GUEST_TEMPLATE_KEYS))
        .values_list("id", flat=True)
    )
    oathed_ids = set(OathBond.objects.filter(guest_id__in=losing_guest_ids).values_list("guest_id", flat=True))
    return [
        guest_id for guest_id in losing_guest_ids if guest_id not in oathed_ids and guest_id not in protected_guest_ids
    ]


def _select_capture_target(
    candidates: List[int] | List[tuple[int, int]],
    loser: Manor,
    *,
    rng: random.Random,
) -> Optional[Guest]:
    weighted_candidates = [(candidate, 1) if isinstance(candidate, int) else candidate for candidate in candidates]
    total_weight = sum(weight for _guest_id, weight in weighted_candidates if weight > 0)
    if total_weight <= 0:
        return None

    draw = rng.randrange(total_weight)
    target_guest_id: int | None = None
    for guest_id, weight in weighted_candidates:
        if weight <= 0:
            continue
        if draw < weight:
            target_guest_id = guest_id
            break
        draw -= weight
    if target_guest_id is None:
        return None

    target = (
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template", "manor")
        .filter(pk=target_guest_id, manor=loser)
        .first()
    )
    if not target:
        return None
    if is_custom_guest(target):
        return None

    if OathBond.objects.filter(guest=target).exists():
        return None
    if target.template.key == WORLD_UNIQUE_LUBU_TEMPLATE_KEY:
        return None

    return target


def _find_losing_world_unique_guest_id(report: Any, is_attacker_victory: bool) -> int | None:
    winning_side = "attacker" if is_attacker_victory else "defender"
    if str(getattr(report, "winner", "") or "").strip() != winning_side:
        return None

    losing_team = (report.defender_team or []) if is_attacker_victory else (report.attacker_team or [])
    candidate_ids: list[int] = []
    for entry in losing_team:
        if not isinstance(entry, dict):
            continue
        raw_guest_id = entry.get("guest_id")
        if raw_guest_id is None:
            continue
        try:
            guest_id = int(str(raw_guest_id).strip())
        except (TypeError, ValueError):
            continue
        if guest_id > 0:
            if entry.get("template_key") == WORLD_UNIQUE_LUBU_TEMPLATE_KEY:
                return guest_id
            candidate_ids.append(guest_id)

    if not candidate_ids:
        return None

    # Older battle snapshots may omit template_key. Resolve the live guest by
    # ID so a defeated Lubu still returns to the wild instead of entering jail.
    live_guest_ids = set(
        Guest.objects.filter(
            pk__in=candidate_ids,
            template__key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        ).values_list("pk", flat=True)
    )
    for guest_id in candidate_ids:
        if guest_id in live_guest_ids:
            return guest_id
    return None


def _release_losing_world_unique_guest(
    run: RaidRun,
    report: Any,
    is_attacker_victory: bool,
) -> Dict[str, Any] | None:
    winning_side = "attacker" if is_attacker_victory else "defender"
    if str(getattr(report, "winner", "") or "").strip() != winning_side:
        return None

    if is_attacker_victory:
        # A defeated defending manor loses Lubu even when he is absent from its lineup.
        guest_id = (
            WorldUniqueGuest.objects.filter(
                template__key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
                status=WorldUniqueGuest.Status.SERVING,
                owner_manor_id=run.defender.pk,
            )
            .values_list("owner_guest_id", flat=True)
            .first()
        )
    else:
        guest_id = _find_losing_world_unique_guest_id(report, is_attacker_victory)
    if guest_id is None:
        return None

    _winner, loser = _resolve_capture_sides(run, is_attacker_victory)
    return release_world_unique_guest_after_raid(
        loser,
        guest_id=guest_id,
        template_key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        losing_side="defender" if is_attacker_victory else "attacker",
    )


def _return_captured_guest_gear(run: RaidRun, loser: Manor, target: Guest) -> int | None:
    """门客被俘时将其穿戴的装备完整退回原主仓库，并剥离装备/套装属性加成。

    缺失物品模板（``ItemNotFoundError``）时通过嵌套 savepoint 回滚本次退装并返回
    ``None``，中止该门客的俘获以避免孤儿装备或把装备属性写入快照；数据库与基础设施
    异常直接向外传播，交由外层原子事务回滚或重试。
    """
    from core.exceptions import ItemNotFoundError
    from guests.services import equipment as equipment_service

    try:
        with transaction.atomic():
            locked_loser = Manor.objects.select_for_update().get(pk=loser.pk)
            return int(equipment_service.return_guest_gear_to_inventory_locked(locked_loser, target))
    except ItemNotFoundError as exc:
        logger.warning(
            "failed to return captured guest gear to warehouse (capture aborted): "
            "run_id=%s loser_id=%s guest_id=%s error=%s",
            run.id,
            getattr(loser, "pk", None),
            target.pk,
            exc,
            exc_info=True,
        )
        return None


_CONVERSION_SOURCE_RARITY_BY_TARGET: dict[str, GuestRarity] = {
    GuestRarity.BLUE: GuestRarity.GREEN,
    GuestRarity.PURPLE: GuestRarity.BLUE,
}


def _resolve_capture_template(template: GuestTemplate) -> GuestTemplate:
    """Store the original template when a dynamically converted guest is captured."""
    expected_source_rarity = _CONVERSION_SOURCE_RARITY_BY_TARGET.get(template.rarity)
    if expected_source_rarity is None:
        return template

    template_key = str(template.key or "").strip()
    if not template_key.startswith(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX):
        return template

    conversion_suffix = template_key[len(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX) :]
    target_rarity, separator, source_template_id_text = conversion_suffix.rpartition("_")
    if target_rarity != template.rarity or not separator:
        return template

    try:
        source_template_id = int(source_template_id_text)
    except (TypeError, ValueError):
        return template

    return GuestTemplate.objects.filter(pk=source_template_id, rarity=expected_source_rarity).first() or template


def _capture_guest_payload(
    captured_name: str,
    captured_rarity: str,
    captured_template_key: str,
    is_attacker_victory: bool,
    *,
    returned_gear_count: int = 0,
) -> Dict[str, Any]:
    return {
        "guest_name": captured_name,
        "rarity": captured_rarity,
        "template_key": captured_template_key,
        "from": "defender" if is_attacker_victory else "attacker",
        "into": "jail",
        "returned_gear_count": max(0, int(returned_gear_count or 0)),
    }


def _try_capture_losing_guest(
    run: RaidRun,
    report: Any,
    winner: Manor,
    loser: Manor,
    is_attacker_victory: bool,
    *,
    rng: random.Random,
    now: Any = None,
) -> Optional[Dict[str, Any]]:
    losing_side = "defender" if is_attacker_victory else "attacker"
    can_attempt = (
        _can_attempt_capture(winner, losing_side=losing_side, rng=rng, now=now)
        if now is not None
        else _can_attempt_capture(winner, losing_side=losing_side, rng=rng)
    )
    if not can_attempt:
        return None

    losing_guest_ids = _collect_losing_guest_ids(report, is_attacker_victory)
    active_candidates = _filter_capture_candidates(losing_guest_ids)
    weighted_candidates = [(guest_id, ACTIVE_CAPTURE_CANDIDATE_WEIGHT) for guest_id in active_candidates]

    if is_attacker_victory:
        vacation_guest_ids = list(loser.guests.filter(status=GuestStatus.VACATION).values_list("id", flat=True))
        vacation_candidates = _filter_capture_candidates(vacation_guest_ids)
        weighted_candidates.extend((guest_id, VACATION_CAPTURE_CANDIDATE_WEIGHT) for guest_id in vacation_candidates)

    if not weighted_candidates:
        return None

    target = _select_capture_target(weighted_candidates, loser, rng=rng)
    if not target:
        return None

    captured_name = target.display_name
    captured_template = _resolve_capture_template(target.template)
    captured_rarity = captured_template.rarity
    captured_template_key = captured_template.key

    returned_gear_count = _return_captured_guest_gear(run, loser, target)
    if returned_gear_count is None:
        return None
    guest_snapshot = build_prisoner_guest_snapshot(target)

    capture_now = now or timezone.now()
    bot_execute_at = _resolve_bot_execute_at(winner, capture_now, rng=rng)
    prisoner = JailPrisoner.objects.create(
        captor=winner,
        original_manor=loser,
        guest_template=captured_template,
        original_guest_name=captured_name,
        original_level=target.level,
        rarity_pill_used=(
            target.rarity_pill_used or target.template.key.startswith(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX)
        ),
        guest_snapshot=guest_snapshot,
        loyalty=target.loyalty,
        captured_loyalty=target.loyalty,
        status=JailPrisoner.Status.HELD,
        bot_execute_at=bot_execute_at,
        raid_run=run,
    )

    capture_world_unique_guest(target, prisoner)
    target.delete()

    return _capture_guest_payload(
        captured_name,
        captured_rarity,
        captured_template_key,
        is_attacker_victory,
        returned_gear_count=returned_gear_count,
    )


_EventParams = ParamSpec("_EventParams")


def _settle_capture_event(
    run: RaidRun,
    event: str,
    resolve: Callable[_EventParams, Dict[str, Any] | None],
    /,
    *args: _EventParams.args,
    **kwargs: _EventParams.kwargs,
) -> Dict[str, Any] | None:
    """每项事件使用独立保存点，基础设施异常只回滚当前事件。"""
    try:
        with transaction.atomic():
            return resolve(*args, **kwargs)
    except INFRASTRUCTURE_EXCEPTIONS:
        run_id = getattr(run, "id", None)
        logger.warning(
            "raid capture failed: run_id=%s event=%s",
            run_id,
            event,
            exc_info=True,
            extra={"degraded": True, "component": "raid_capture_reward", "run_id": run_id},
        )
        return None


@transaction.atomic
def _resolve_raid_capture_outcomes(
    run: RaidRun,
    report: Any,
    is_attacker_victory: bool,
    *,
    rng: random.Random,
    allow_new_guest_capture: bool = True,
    allow_third_party_capture: bool = True,
    now: Any = None,
) -> Dict[str, Dict[str, Any]]:
    """
    结算踢馆战后的俘虏相关事件：

    规则：
    1. 进攻获胜时，最高优先 100% 解救敌方监牢中 1 名属于进攻方原属的门客（不占牢位，无视防连掠保护），
       保留原等级与技能直接归还聚贤庄/逍遥山庄，满员则发 24 小时邮件附件。
    2. 常规俘获败方门客（单场最多 1 名，攻败/守败均为 10%）：
       - 失败方出战门客权重 2；防守方战败时逍遥山庄归闲门客权重 1。
       - 结义门客、专属门客、吕布不可被俘；连掠保护、反互刷上限、同帮/近期前同帮或同原主30天限额触发时跳过新增俘获。
       - 被俘时穿戴装备完整退库并保存裸装完整快照。
    3. 进攻获胜时，独立按 10% 概率夺取敌方监牢中 1 名第三方未过期俘虏（不阻断常规抓人，需己方监牢有空位），
       易手时重置关押时间与所有招降进度；受反互刷与同帮/近期前同帮约束。
    """
    winner, loser = _resolve_capture_sides(run, is_attacker_victory)
    winner_pk = getattr(winner, "pk", None)
    loser_pk = getattr(loser, "pk", None)
    if winner_pk is not None and loser_pk is not None:
        locked_manors = {
            manor.pk: manor
            for manor in Manor.objects.select_for_update().filter(pk__in=sorted({winner_pk, loser_pk})).order_by("pk")
        }
        winner_locked = locked_manors.get(winner_pk, winner)
        loser_locked = locked_manors.get(loser_pk, loser)
    else:
        locked_manors = {}
        winner_locked = winner
        loser_locked = loser

    outcomes: Dict[str, Dict[str, Any]] = {}
    confirmed_attacker_victory = (
        is_attacker_victory
        and getattr(report, "winner", "") == "attacker"
        and winner_pk is not None
        and loser_pk is not None
    )

    if confirmed_attacker_victory:
        rescue_payload = _settle_capture_event(
            run,
            "rescue",
            _try_rescue_own_prisoner,
            winner_locked,
            loser_locked,
            locked_manors=locked_manors,
            now=now,
        )
        if rescue_payload:
            outcomes["rescue"] = rescue_payload

    if allow_new_guest_capture:
        capture_payload = _settle_capture_event(
            run,
            "capture",
            _try_capture_losing_guest,
            run,
            report,
            winner_locked,
            loser_locked,
            is_attacker_victory,
            rng=rng,
            now=now,
        )
        if capture_payload:
            outcomes["capture"] = capture_payload

    if confirmed_attacker_victory and allow_third_party_capture:
        third_party_payload = _settle_capture_event(
            run,
            "third_party_capture",
            _try_steal_third_party_prisoner,
            winner_locked,
            loser_locked,
            rng=rng,
            locked_manors=locked_manors,
            now=now,
            exclude_raid_run_id=getattr(run, "pk", None),
        )
        if third_party_payload:
            outcomes["third_party_capture"] = third_party_payload

    return outcomes


@transaction.atomic
def _try_capture_guest(
    run: RaidRun,
    report: Any,
    is_attacker_victory: bool,
    *,
    rng: random.Random,
    allow_new_guest_capture: bool = True,
    allow_third_party_capture: bool = True,
    now: Any = None,
) -> Optional[Dict[str, Any]]:
    """兼容旧单返回入口：返回主俘虏事件（常规俘获 > 自家解救 > 第三方夺俘）。"""
    outcomes = _resolve_raid_capture_outcomes(
        run,
        report,
        is_attacker_victory,
        rng=rng,
        allow_new_guest_capture=allow_new_guest_capture,
        allow_third_party_capture=allow_third_party_capture,
        now=now,
    )
    return outcomes.get("capture") or outcomes.get("rescue") or outcomes.get("third_party_capture")
