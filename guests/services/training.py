"""
门客训练系统服务
"""

from __future__ import annotations

import logging
import random
from collections.abc import Sequence
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Dict, TypedDict

from django.db import transaction
from django.utils import timezone

from core.config import GUEST
from core.exceptions import (
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestMaxLevelError,
    GuestNotIdleError,
    GuestOwnershipError,
    GuestTrainingInProgressError,
    GuestTrainingUnavailableError,
    InsufficientStockError,
)
from core.utils.celery import safe_apply_async_with_dedup
from core.utils.db_locks import self_lock_targets
from core.utils.imports import is_missing_target_import
from gameplay.services.inventory import core as inventory_core
from gameplay.services.resources import spend_resources_locked

if TYPE_CHECKING:
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.models import Manor

from ..growth_engine import GrowthAllocator, allocate_level_up_attributes, apply_training_completion
from ..models import GearItem, Guest, GuestArchetype, GuestStatus, TrainingLog
from ..utils.training_calculator import get_level_up_cost, get_training_duration
from ..utils.training_timer import (
    ensure_training_timer,
    guest_training_eta_max_seconds,
    remaining_training_seconds,
    training_completion_dedup_key,
)
from .skills import collect_non_equipment_skill_attributes
from .status import pause_guest_training

logger = logging.getLogger(__name__)
MAX_GUEST_LEVEL = int(GUEST.MAX_LEVEL)
EXPERIENCE_FRUIT_KEY = "experience_fruit"
EXPERIENCE_FRUIT_MIN_BLOCKED_LEVEL = 50


class GuestTrainingReductionResult(TypedDict):
    time_reduced: int
    applied_levels: int
    next_eta: datetime | None


@dataclass(frozen=True, slots=True)
class TrainingQuote:
    guest_id: int
    current_level: int
    target_level: int
    levels: int
    resource_cost: dict[str, int]


@dataclass(frozen=True, slots=True)
class TrainingCompletionProjection:
    quote: TrainingQuote
    level: int
    force: int
    intellect: int
    defense_stat: int
    agility: int
    attribute_points: int
    experience: int
    current_hp: int
    allocated_force: int = 0
    allocated_intellect: int = 0
    allocated_defense: int = 0
    allocated_agility: int = 0


def quote_training(
    guest: Guest,
    levels: int = 1,
    *,
    allow_active_training: bool = False,
) -> TrainingQuote:
    """按当前领域规则计算培养资格与成本，不写入状态。"""
    if not getattr(guest, "pk", None):
        raise AssertionError("quote_training requires a persisted guest")
    normalized_levels = _normalize_positive_training_seconds(
        levels,
        contract_name="guest training levels",
    )
    if guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(guest)
    if guest.level >= MAX_GUEST_LEVEL:
        raise GuestMaxLevelError(guest, max_level=MAX_GUEST_LEVEL)
    if type(allow_active_training) is not bool:
        raise TypeError("allow_active_training must be a boolean")
    if not allow_active_training and (guest.training_complete_at or guest.training_remaining_seconds is not None):
        raise GuestTrainingInProgressError(guest)
    levels_to_apply = min(normalized_levels, MAX_GUEST_LEVEL - int(guest.level))
    return TrainingQuote(
        guest_id=int(guest.id),
        current_level=int(guest.level),
        target_level=int(guest.level) + levels_to_apply,
        levels=levels_to_apply,
        resource_cost=get_level_up_cost(guest, levels_to_apply),
    )


# 紫色高阶绝学（倾城一击 / 梵天真火）70% 非装备敏捷硬门槛，以及 60 级起适度体魄底线。
_AUTO_ALLOCATE_MILITARY_NON_EQUIP_AGILITY_FLOOR = 123
_AUTO_ALLOCATE_CIVIL_NON_EQUIP_AGILITY_FLOOR = 112
_AUTO_ALLOCATE_AGILITY_MIN_LEVEL = 60
_AUTO_ALLOCATE_DEFENSE_FLOOR = 160


def auto_allocate_guest_attribute_points(
    guest: Guest,
    *,
    gear_items: Sequence[GearItem] | None = None,
) -> bool:
    """自动分配门客剩余自由属性点：全等级平滑补敏捷、60 级起兼顾适度体魄，其余投入主攻属性。"""
    if int(guest.attribute_points) <= 0:
        return False
    is_military = str(guest.archetype) == GuestArchetype.MILITARY
    changed = False
    level = max(1, int(guest.level))
    base_agility_floor = (
        _AUTO_ALLOCATE_MILITARY_NON_EQUIP_AGILITY_FLOOR if is_military else _AUTO_ALLOCATE_CIVIL_NON_EQUIP_AGILITY_FLOOR
    )
    # 60 级前按等级平滑追赶敏捷底线（避免低中级 0 敏捷失先手），60 级起确保不低于紫色绝学敏捷门槛
    target_agility_floor = (
        base_agility_floor
        if level >= _AUTO_ALLOCATE_AGILITY_MIN_LEVEL
        else max(0, (level * base_agility_floor) // _AUTO_ALLOCATE_AGILITY_MIN_LEVEL)
    )
    non_equip_attrs = collect_non_equipment_skill_attributes(guest, gear_items=gear_items)
    non_equip_agility = int(non_equip_attrs["agility"])
    agility_gap = max(0, target_agility_floor - non_equip_agility)
    agility_budget = (
        int(guest.attribute_points)
        if level >= _AUTO_ALLOCATE_AGILITY_MIN_LEVEL
        else max(1, int(guest.attribute_points) // 3)
    )
    agility_points = min(
        int(guest.attribute_points),
        agility_budget,
        agility_gap,
        max(0, 9999 - int(guest.agility)),
    )
    if agility_points > 0:
        guest.agility = int(guest.agility) + agility_points
        guest.allocated_agility = int(guest.allocated_agility) + agility_points
        guest.attribute_points = int(guest.attribute_points) - agility_points
        changed = True
    # 60 级起若非装备体魄偏低，适度投入不超过剩余 15%（补齐体魄底线），改善高阶生存并解锁防系技能
    if level >= _AUTO_ALLOCATE_AGILITY_MIN_LEVEL and int(guest.attribute_points) > 0:
        non_equip_defense = int(non_equip_attrs["defense"])
        defense_gap = max(0, _AUTO_ALLOCATE_DEFENSE_FLOOR - non_equip_defense)
        if defense_gap > 0:
            defense_budget = max(1, (int(guest.attribute_points) * 15) // 100)
            defense_points = min(
                int(guest.attribute_points),
                defense_budget,
                defense_gap,
                max(0, 9999 - int(guest.defense_stat)),
            )
            if defense_points > 0:
                guest.defense_stat = int(guest.defense_stat) + defense_points
                guest.allocated_defense = int(guest.allocated_defense) + defense_points
                guest.attribute_points = int(guest.attribute_points) - defense_points
                # 同步按体魄血量增量抬升 current_hp，避免存量满血高阶门客补体魄后变残血阻塞练功或触发额外治疗开销
                hp_gain = defense_points * int(GUEST.DEFENSE_TO_HP_MULTIPLIER)
                guest.current_hp = min(int(guest.max_hp), int(guest.current_hp) + hp_gain)
                changed = True
    if int(guest.attribute_points) > 0:
        if is_military:
            points_to_spend = min(int(guest.attribute_points), max(0, 9999 - int(guest.force)))
            if points_to_spend > 0:
                guest.force = int(guest.force) + points_to_spend
                guest.allocated_force = int(guest.allocated_force) + points_to_spend
                guest.attribute_points = int(guest.attribute_points) - points_to_spend
                changed = True
        else:
            points_to_spend = min(int(guest.attribute_points), max(0, 9999 - int(guest.intellect)))
            if points_to_spend > 0:
                guest.intellect = int(guest.intellect) + points_to_spend
                guest.allocated_intellect = int(guest.allocated_intellect) + points_to_spend
                guest.attribute_points = int(guest.attribute_points) - points_to_spend
                changed = True
    return changed


def auto_allocate_bot_manor_guest_points_locked(manor: Manor) -> int:
    """在已持庄园锁事务内为虚拟玩家门客批量补加积压的自由属性点。"""
    from core.utils.db_locks import self_lock_targets

    guests = list(
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .prefetch_related("gear_items__template")
        .filter(manor=manor, attribute_points__gt=0)
        .order_by("id")
    )
    dirty_guests: list[Guest] = []
    for guest in guests:
        if auto_allocate_guest_attribute_points(guest):
            dirty_guests.append(guest)
    if dirty_guests:
        Guest.objects.bulk_update(
            dirty_guests,
            [
                "force",
                "intellect",
                "defense_stat",
                "agility",
                "allocated_force",
                "allocated_intellect",
                "allocated_defense",
                "allocated_agility",
                "attribute_points",
                "current_hp",
            ],
        )
    return len(dirty_guests)


def project_training_completion(
    guest: Guest,
    *,
    levels: int = 1,
    rng: random.Random,
    allow_active_training: bool = False,
    auto_allocate_points: bool = False,
    gear_items: Sequence[GearItem] | None = None,
    allocate_level_up_attributes_func: GrowthAllocator = allocate_level_up_attributes,
) -> TrainingCompletionProjection:
    """使用正式培养规则预测同步完成结果，不修改传入实例或数据库。"""
    if not isinstance(rng, random.Random):
        raise TypeError("rng must be random.Random")
    quote = quote_training(
        guest,
        levels=levels,
        allow_active_training=allow_active_training,
    )
    projected_guest = copy(guest)
    projected_guest._state = copy(guest._state)
    apply_training_completion(
        projected_guest,
        levels_gained=quote.levels,
        allocate_level_up_attributes_func=lambda current, gained, _rng: (
            allocate_level_up_attributes_func(current, gained, rng)
        ),
    )
    if auto_allocate_points and int(projected_guest.attribute_points) > 0:
        auto_allocate_guest_attribute_points(projected_guest, gear_items=gear_items)
    if int(projected_guest.level) != quote.target_level:
        raise RuntimeError("training projection did not reach its quoted target level")
    return TrainingCompletionProjection(
        quote=quote,
        level=int(projected_guest.level),
        force=int(projected_guest.force),
        intellect=int(projected_guest.intellect),
        defense_stat=int(projected_guest.defense_stat),
        agility=int(projected_guest.agility),
        attribute_points=int(projected_guest.attribute_points),
        experience=int(projected_guest.experience),
        current_hp=int(projected_guest.current_hp),
        allocated_force=int(projected_guest.allocated_force),
        allocated_intellect=int(projected_guest.allocated_intellect),
        allocated_defense=int(projected_guest.allocated_defense),
        allocated_agility=int(projected_guest.allocated_agility),
    )


def apply_training_locked(
    manor: Manor,
    guest_id: int,
    *,
    levels: int = 1,
    rng: random.Random,
    sync_production: bool = True,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    free_subsidy: bool = False,
    auto_allocate_points: bool = False,
    allocate_level_up_attributes_func: GrowthAllocator = allocate_level_up_attributes,
    _locked_guest: Guest | None = None,
) -> Guest:
    """在调用方已锁定 Manor 的事务内同步完成一次培养。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("apply_training_locked must be called inside transaction.atomic()")
    if not isinstance(rng, random.Random):
        raise TypeError("rng must be random.Random")
    from core.utils.db_locks import self_lock_targets

    locked_guest = (
        _locked_guest
        if _locked_guest is not None
        else Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(pk=guest_id, manor=manor)
        .first()
    )
    if locked_guest is None or int(locked_guest.id) != int(guest_id) or int(locked_guest.manor_id) != int(manor.id):
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

    return _apply_training_to_locked_guest(
        manor,
        locked_guest,
        levels=levels,
        rng=rng,
        sync_production=sync_production,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
        free_subsidy=free_subsidy,
        auto_allocate_points=auto_allocate_points,
        allocate_level_up_attributes_func=allocate_level_up_attributes_func,
    )


def _apply_training_to_locked_guest(
    manor: Manor,
    locked_guest: Guest,
    *,
    levels: int = 1,
    rng: random.Random,
    sync_production: bool = True,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    free_subsidy: bool = False,
    auto_allocate_points: bool = False,
    allocate_level_up_attributes_func: GrowthAllocator = allocate_level_up_attributes,
) -> Guest:
    """同步培养由调用方锁定且属于已锁定 Manor 的门客。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("_apply_training_to_locked_guest must be called inside transaction.atomic()")
    if not isinstance(rng, random.Random):
        raise TypeError("rng must be random.Random")
    if not getattr(locked_guest, "pk", None) or int(locked_guest.manor_id) != int(manor.pk):
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

    projection = project_training_completion(
        locked_guest,
        levels=levels,
        rng=rng,
        allow_active_training=free_subsidy,
        auto_allocate_points=auto_allocate_points,
        allocate_level_up_attributes_func=allocate_level_up_attributes_func,
    )
    quote = projection.quote
    from gameplay.models import ResourceEvent

    if not free_subsidy:
        spend_resources_locked(
            manor,
            quote.resource_cost,
            note=f"培养 {locked_guest.template.name}",
            reason=ResourceEvent.Reason.TRAINING_COST,
            sync_production=sync_production,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )
    TrainingLog.objects.create(
        manor=manor,
        guest=locked_guest,
        delta_level=quote.levels,
        resource_cost=quote.resource_cost,
    )
    locked_guest.level = projection.level
    locked_guest.force = projection.force
    locked_guest.intellect = projection.intellect
    locked_guest.defense_stat = projection.defense_stat
    locked_guest.agility = projection.agility
    locked_guest.allocated_force = projection.allocated_force
    locked_guest.allocated_intellect = projection.allocated_intellect
    locked_guest.allocated_defense = projection.allocated_defense
    locked_guest.allocated_agility = projection.allocated_agility
    locked_guest.attribute_points = projection.attribute_points
    locked_guest.experience = projection.experience
    locked_guest.current_hp = projection.current_hp
    locked_guest.training_target_level = 0
    locked_guest.training_complete_at = None
    locked_guest.training_remaining_seconds = None
    locked_guest.save(
        update_fields=[
            "level",
            "force",
            "intellect",
            "defense_stat",
            "agility",
            "allocated_force",
            "allocated_intellect",
            "allocated_defense",
            "allocated_agility",
            "attribute_points",
            "experience",
            "current_hp",
            "training_target_level",
            "training_complete_at",
            "training_remaining_seconds",
        ]
    )
    return locked_guest


def _normalize_positive_training_seconds(raw_value: Any, *, contract_name: str) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    try:
        parsed_seconds = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}") from exc
    if parsed_seconds <= 0:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return parsed_seconds


def _normalize_non_negative_training_int(raw_value: Any, *, contract_name: str) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}") from exc
    if parsed_value < 0:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return parsed_value


def _normalize_training_datetime(raw_value: Any, *, contract_name: str) -> datetime | None:
    if raw_value is None:
        return None
    if not isinstance(raw_value, datetime):
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return raw_value


def _try_enqueue_complete_guest_training(guest: Guest, *, countdown: int, source: str) -> None:
    try:
        from guests.tasks import complete_guest_training
    except ImportError as exc:
        if not is_missing_target_import(exc, "guests.tasks"):
            raise
        logger.warning(
            "Failed to import celery task; deferring guest training completion to periodic scan",
            extra={"guest_id": guest.id, "source": source},
            exc_info=True,
        )
        return

    # Training timers can be touched by several request/task paths at once
    # (initial auto-training, time reduction and periodic reconciliation).
    # Keep one broker message per guest and completion window; otherwise a
    # burst of duplicate ETA messages can fill Redis before the worker gets
    # a chance to consume them.
    eta_limit = guest_training_eta_max_seconds()
    if int(countdown) > eta_limit:
        logger.debug(
            "Guest training completion deferred to timer scan",
            extra={
                "guest_id": int(guest.id),
                "countdown": int(countdown),
                "eta_limit": eta_limit,
                "source": source,
            },
        )
        return

    dispatched = safe_apply_async_with_dedup(
        complete_guest_training,
        dedup_key=training_completion_dedup_key(guest.id, guest.training_complete_at),
        dedup_timeout=max(int(countdown) + 60, 60),
        args=[guest.id],
        countdown=countdown,
        logger=logger,
        log_message="guest training task dispatch failed",
        log_extra={"guest_id": int(guest.id), "source": source},
    )
    if not dispatched:
        logger.warning(
            "Failed to enqueue guest training task; deferring guest training completion to periodic scan",
            extra={"guest_id": guest.id, "countdown": countdown, "source": source},
        )


def ensure_auto_training(guest: Guest, now: datetime | None = None) -> bool:
    """
    如果没有训练计划且门客未达到最高等级，则自动开始训练到下一级。
    """
    if not getattr(guest, "pk", None):
        return False
    try:
        return bool(ensure_auto_training_batch([guest], now=now))
    except Guest.DoesNotExist:
        return False


def ensure_auto_training_batch(guests: Sequence[Guest], now: datetime | None = None) -> int:
    """批量锁定门客并启动缺失的训练计划，提交成功后再派发任务。"""
    if not guests:
        return 0
    if any(not getattr(guest, "pk", None) for guest in guests):
        raise ValueError("ensure_auto_training_batch requires persisted guests")
    guest_ids = {guest.pk for guest in guests}
    current_time = now or timezone.now()
    from gameplay.services.virtual_player_core.selectors import (
        auto_training_excluded_virtual_guest_expression,
        virtual_guest_owner_expression,
    )

    virtual_owner = virtual_guest_owner_expression()
    excluded_virtual_owner = auto_training_excluded_virtual_guest_expression()
    with transaction.atomic():
        locked_guests_qs = (
            Guest.objects.select_related("template")
            .annotate(
                _virtual_timer_owner=virtual_owner,
                _is_auto_training_excluded_virtual=excluded_virtual_owner,
            )
            .filter(pk__in=guest_ids)
            .order_by("pk")
        )
        locked_guests_qs = locked_guests_qs.select_for_update(of=self_lock_targets())
        locked_guests = list(locked_guests_qs)
        if len(locked_guests) != len(guest_ids):
            raise Guest.DoesNotExist("One or more guests no longer exist")

        scheduled: list[tuple[Guest, int]] = []
        for locked_guest in locked_guests:
            # 排位专属宿敌与休眠/失效虚拟玩家严禁进入全局自动修炼，避免绕过战力护栏或造成空转负载
            if getattr(locked_guest, "_is_auto_training_excluded_virtual", False):
                continue
            if locked_guest.level >= MAX_GUEST_LEVEL or locked_guest.status != GuestStatus.IDLE:
                continue
            if locked_guest.training_complete_at or locked_guest.training_remaining_seconds is not None:
                continue
            duration = get_training_duration(locked_guest, levels=1)
            locked_guest.training_target_level = min(MAX_GUEST_LEVEL, locked_guest.level + 1)
            locked_guest.training_complete_at = current_time + timedelta(seconds=duration)
            scheduled.append((locked_guest, duration))
        if scheduled:
            writes = Guest.objects.all()
            if any(getattr(guest, "_virtual_timer_owner", False) for guest, _ in scheduled):
                from gameplay.services.virtual_player_core.training_gate import virtual_auto_training_write_guard

                human = ~virtual_owner
                writes = writes.filter(human | virtual_auto_training_write_guard(now=current_time))
            updated = writes.bulk_update(
                [guest for guest, _duration in scheduled],
                ["training_target_level", "training_complete_at"],
            )
            if updated != len(scheduled):
                # A virtual timer may be fenced while human timers in the same
                # batch succeed. Do not enqueue or expose uncommitted timers.
                persisted = {guest.pk: guest for guest in Guest.objects.filter(pk__in=guest_ids)}
                scheduled = [
                    (guest, duration)
                    for guest, duration in scheduled
                    if persisted[guest.pk].training_complete_at == guest.training_complete_at
                    and persisted[guest.pk].training_target_level == guest.training_target_level
                ]
                locked_guests = list(persisted.values())
        locked_by_id = {guest.pk: guest for guest in locked_guests}
        for guest in guests:
            locked_guest = locked_by_id[guest.pk]
            guest.training_target_level = locked_guest.training_target_level
            guest.training_complete_at = locked_guest.training_complete_at
            guest.training_remaining_seconds = locked_guest.training_remaining_seconds

        for locked_guest, duration in scheduled:
            transaction.on_commit(
                partial(
                    _try_enqueue_complete_guest_training,
                    locked_guest,
                    countdown=max(0, int(duration)),
                    source="ensure_auto_training",
                )
            )
    return len(scheduled)


def _reduce_guest_training_once(
    guest: Guest,
    remaining_seconds: int,
    *,
    now: datetime | None = None,
) -> tuple[int, int, bool]:
    """单步缩减训练时间。

    Returns:
        (实际减少秒数, 消耗后的剩余秒数, 是否影响了训练进度)
    """
    current_time = now or timezone.now()
    remaining = remaining_training_seconds(guest, now=current_time)
    if remaining <= 0:
        finalized = finalize_guest_training(guest, now=current_time)
        if finalized:
            guest.refresh_from_db()
        return 0, remaining_seconds, finalized

    consume = min(remaining_seconds, remaining)
    if consume >= remaining:
        finalize_guest_training(
            guest,
            now=guest.training_complete_at,
            next_timer_now=current_time,
        )
        guest.refresh_from_db()
        if guest.level < MAX_GUEST_LEVEL and not guest.training_complete_at:
            ensure_auto_training(guest, now=current_time)
            guest.refresh_from_db()
    else:
        training_complete_at = guest.training_complete_at
        assert training_complete_at is not None
        guest.training_complete_at = training_complete_at - timedelta(seconds=consume)
        guest.save(update_fields=["training_complete_at"])
    return consume, remaining_seconds - consume, consume > 0


def _reschedule_guest_training_if_needed(
    guest: Guest,
    source: str,
    *,
    now: datetime | None = None,
) -> None:
    current_time = now or timezone.now()
    finalize_guest_training(guest, now=current_time)
    if guest.level < MAX_GUEST_LEVEL and not guest.training_complete_at:
        ensure_auto_training(guest, now=current_time)
        guest.refresh_from_db()
    if not guest.training_complete_at:
        return

    countdown = max(0, int((guest.training_complete_at - current_time).total_seconds()))

    def enqueue_training() -> None:
        _try_enqueue_complete_guest_training(
            guest,
            countdown=countdown,
            source=source,
        )

    transaction.on_commit(enqueue_training)


def _load_locked_experience_item(manor: Manor, item_id: int) -> InventoryItem:
    from core.utils.db_locks import self_lock_targets
    from gameplay.models import InventoryItem, ItemTemplate

    locked_item = (
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(
            pk=item_id,
            manor=manor,
            template__effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )
    if not locked_item:
        raise GuestItemOwnershipError()
    if locked_item.quantity <= 0:
        raise InsufficientStockError(locked_item.template.name, 1, locked_item.quantity)
    return locked_item


@transaction.atomic
def use_experience_item_for_guest(manor: Manor, guest: Guest, item_id: int, reduce_seconds: int) -> Dict[str, Any]:
    """
    对单个门客使用经验道具（原子化版本）。

    关键保证：
    - 缩短训练进度与道具扣减在同一事务中完成
    - 任一步失败都会整体回滚，避免“先生效后扣失败”导致状态不一致
    - 锁顺序统一为 Manor -> InventoryItem -> Guest
    """
    normalized_reduce_seconds = _normalize_positive_training_seconds(
        reduce_seconds,
        contract_name="guest training reduce_seconds",
    )

    from core.utils.db_locks import self_lock_targets
    from gameplay.models import Manor as ManorModel

    ManorModel.objects.select_for_update().get(pk=manor.pk)
    locked_item = _load_locked_experience_item(manor, item_id)

    locked_guest = (
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(pk=guest.pk, manor=manor)
        .first()
    )
    if not locked_guest:
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")
    if locked_guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(locked_guest)
    if locked_guest.training_remaining_seconds is not None:
        raise GuestTrainingInProgressError(
            locked_guest,
            f"{locked_guest.display_name} 的修炼计时正在同步，请稍后刷新页面重试",
        )
    if locked_item.template.key == EXPERIENCE_FRUIT_KEY and locked_guest.level >= EXPERIENCE_FRUIT_MIN_BLOCKED_LEVEL:
        raise GuestItemConfigurationError("门客已达50级及以上，无法使用经验果")

    result = reduce_training_time_for_guest(locked_guest, normalized_reduce_seconds)
    inventory_core.consume_inventory_item_locked(locked_item, 1)

    remaining_quantity = 0
    if locked_item.pk:
        remaining_quantity = _normalize_non_negative_training_int(
            locked_item.quantity,
            contract_name="guest training remaining_item_quantity",
        )

    return {
        "time_reduced": _normalize_non_negative_training_int(
            result.get("time_reduced"),
            contract_name="guest training reduction result time_reduced",
        ),
        "applied_levels": _normalize_non_negative_training_int(
            result.get("applied_levels"),
            contract_name="guest training reduction result applied_levels",
        ),
        "next_eta": _normalize_training_datetime(
            result.get("next_eta"),
            contract_name="guest training reduction result next_eta",
        ),
        "new_level": _normalize_positive_training_seconds(
            locked_guest.level,
            contract_name="guest training new_level",
        ),
        "current_hp": _normalize_non_negative_training_int(
            locked_guest.current_hp,
            contract_name="guest training current_hp",
        ),
        "max_hp": _normalize_positive_training_seconds(
            locked_guest.max_hp,
            contract_name="guest training max_hp",
        ),
        "remaining_item_quantity": remaining_quantity,
    }


def reduce_training_time(manor: Manor, seconds: int, now: datetime | None = None) -> Dict[str, int]:
    """
    缩短庄园所有门客的训练时间。多余的时间会顺延到下一级。

    Args:
        manor: 庄园对象
        seconds: 要缩短的秒数

    Returns:
        包含缩短的总时间和影响的门客数量的字典

    Raises:
        GuestTrainingUnavailableError: 所有门客已达等级上限时抛出
    """
    normalized_seconds = _normalize_positive_training_seconds(
        seconds,
        contract_name="guest training seconds",
    )
    total_reduced = 0
    applied = 0
    now = now or timezone.now()
    remaining_seconds = normalized_seconds

    with transaction.atomic():
        candidate_ids = list(
            manor.guests.filter(level__lt=MAX_GUEST_LEVEL, status=GuestStatus.IDLE)
            .order_by("training_complete_at", "id")
            .values_list("id", flat=True)
        )
        if not candidate_ids:
            raise GuestTrainingUnavailableError()

        locked_guests_qs = (
            Guest.objects.select_related("template")
            .filter(
                id__in=candidate_ids,
                manor=manor,
                level__lt=MAX_GUEST_LEVEL,
                status=GuestStatus.IDLE,
            )
            .order_by("id")
        )
        locked_guests_qs = locked_guests_qs.select_for_update(of=self_lock_targets())

        locked_guests_by_id = {guest.id: guest for guest in locked_guests_qs}
        touched_guest_ids: set[int] = set()

        for guest_id in candidate_ids:
            guest = locked_guests_by_id.get(guest_id)
            if guest is None:
                continue
            if not ensure_training_timer(guest, now=now):
                continue

            guest_touched = False
            while remaining_seconds > 0 and guest.training_complete_at and guest.level < MAX_GUEST_LEVEL:
                reduced, remaining_seconds, touched = _reduce_guest_training_once(
                    guest,
                    remaining_seconds,
                    now=now,
                )
                total_reduced += reduced
                if touched:
                    applied += 1
                    guest_touched = True
            if guest_touched and guest.id not in touched_guest_ids:
                touched_guest_ids.add(guest.id)
                _reschedule_guest_training_if_needed(guest, source="reduce_training_time", now=now)
            if remaining_seconds <= 0:
                break

    return {"time_reduced": total_reduced, "applied_guests": applied}


def reduce_training_time_for_guest(
    guest: Guest,
    seconds: int,
    now: datetime | None = None,
) -> GuestTrainingReductionResult:
    """
    缩短单个门客的训练时间。多余的时间继续用于后续等级。

    Args:
        guest: 门客对象
        seconds: 要缩短的秒数

    Returns:
        包含缩短的总时间、影响的等级数和下次完成时间的字典

    Raises:
        GuestMaxLevelError: 门客已达等级上限时抛出
    """
    normalized_seconds = _normalize_positive_training_seconds(
        seconds,
        contract_name="guest training seconds",
    )
    if guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(guest)
    now = now or timezone.now()
    if not ensure_training_timer(guest, now=now):
        if guest.level >= MAX_GUEST_LEVEL:
            raise GuestMaxLevelError(guest, max_level=MAX_GUEST_LEVEL)

    remaining_seconds = normalized_seconds
    total_reduced = 0
    levels_applied = 0

    while remaining_seconds > 0 and guest.level < MAX_GUEST_LEVEL:
        if not ensure_training_timer(guest, now=now):
            break
        reduced, remaining_seconds, touched = _reduce_guest_training_once(
            guest,
            remaining_seconds,
            now=now,
        )
        total_reduced += reduced
        if touched:
            levels_applied += 1

    _reschedule_guest_training_if_needed(guest, source="reduce_training_time_for_guest", now=now)
    return {
        "time_reduced": total_reduced,
        "applied_levels": levels_applied,
        "next_eta": guest.training_complete_at,
    }


_DEFAULT_ENSURE_AUTO_TRAINING = ensure_auto_training


def _try_prepare_next_auto_training_inline(
    locked_guest: Guest,
    *,
    is_bot_manor: bool,
    schedule_now: datetime,
) -> int | None:
    """在同一事务内为已锁门客准备下一级自动修炼字段，避免二次 SAVEPOINT 与二次 UPDATE。"""
    if locked_guest.level >= MAX_GUEST_LEVEL or locked_guest.status != GuestStatus.IDLE:
        return None
    if is_bot_manor:
        from gameplay.services.virtual_player_core.selectors import auto_training_excluded_virtual_guest_expression
        from gameplay.services.virtual_player_core.training_gate import virtual_auto_training_write_guard

        can_schedule = (
            Guest.objects.filter(pk=locked_guest.pk)
            .filter(~auto_training_excluded_virtual_guest_expression())
            .filter(virtual_auto_training_write_guard(now=schedule_now))
            .exists()
        )
        if not can_schedule:
            return None
    duration = get_training_duration(locked_guest, levels=1)
    locked_guest.training_target_level = min(MAX_GUEST_LEVEL, locked_guest.level + 1)
    locked_guest.training_complete_at = schedule_now + timedelta(seconds=duration)
    return duration


def finalize_guest_training(
    guest: Guest,
    now: datetime | None = None,
    *,
    next_timer_now: datetime | None = None,
) -> bool:
    """
    完成门客训练，提升等级并随机增加属性。

    Args:
        guest: 门客对象
        now: 当前时间（可选）
        next_timer_now: 下一级训练计时的起始基准时间；未指定时沿用 ``now``

    Returns:
        是否成功完成训练
    """
    now = now or timezone.now()
    schedule_now = now if next_timer_now is None else next_timer_now
    if not getattr(guest, "pk", None):
        return False

    from core.utils.db_locks import self_lock_targets

    with transaction.atomic():
        locked_guest = (
            Guest.objects.select_for_update(of=self_lock_targets())
            .select_related("manor", "template")
            .filter(pk=guest.pk)
            .first()
        )
        if locked_guest is None:
            return False
        if locked_guest.status != GuestStatus.IDLE:
            if locked_guest.training_complete_at:
                pause_guest_training(locked_guest, now=now)
                locked_guest.save(
                    update_fields=[
                        "training_complete_at",
                        "training_remaining_seconds",
                    ]
                )
            return False
        if not locked_guest.training_complete_at or locked_guest.training_complete_at > now:
            return False

        target_level = min(
            MAX_GUEST_LEVEL,
            max(locked_guest.level, locked_guest.training_target_level or locked_guest.level),
        )
        levels_gained = max(0, target_level - locked_guest.level)

        apply_training_completion(locked_guest, levels_gained=levels_gained)
        from gameplay.services.virtual_player_core.selectors import is_bot_manor_id

        is_bot_manor = is_bot_manor_id(locked_guest.manor_id)
        allocated_bot_points = False
        if int(locked_guest.attribute_points) > 0 and is_bot_manor:
            allocated_bot_points = auto_allocate_guest_attribute_points(locked_guest)

        locked_guest.training_complete_at = None
        locked_guest.training_remaining_seconds = None
        locked_guest.training_target_level = 0

        use_inline_reschedule = (
            locked_guest.level < MAX_GUEST_LEVEL and ensure_auto_training is _DEFAULT_ENSURE_AUTO_TRAINING
        )
        next_duration: int | None = None
        if use_inline_reschedule:
            next_duration = _try_prepare_next_auto_training_inline(
                locked_guest,
                is_bot_manor=is_bot_manor,
                schedule_now=schedule_now,
            )

        update_fields = [
            "level",
            "force",  # 新增：属性会改变
            "intellect",  # 新增：属性会改变
            "defense_stat",  # 新增：属性会改变
            "agility",  # 新增：属性会改变
            "training_complete_at",
            "training_remaining_seconds",
            "training_target_level",
            "attribute_points",
            "experience",
            "current_hp",
        ]
        if allocated_bot_points:
            update_fields.extend(["allocated_force", "allocated_intellect", "allocated_defense", "allocated_agility"])
        locked_guest.save(update_fields=update_fields)

        if next_duration is not None:
            transaction.on_commit(
                partial(
                    _try_enqueue_complete_guest_training,
                    locked_guest,
                    countdown=max(0, int(next_duration)),
                    source="ensure_auto_training",
                )
            )
        elif locked_guest.level < MAX_GUEST_LEVEL and not use_inline_reschedule:
            # 保留对单测 monkeypatch ensure_auto_training 的完整兼容。
            ensure_auto_training(locked_guest, now=schedule_now)

    return True
