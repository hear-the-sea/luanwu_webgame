"""
门客招募系统服务。

保留历史导入入口，同时将查询/门客创建与结算逻辑拆分到专门模块，
降低单文件复杂度并保持现有 monkeypatch/导入兼容性。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, List

from django.db import transaction
from django.utils import timezone

from core.exceptions import InsufficientStockError, RecruitmentError, RecruitmentItemOwnershipError

if TYPE_CHECKING:
    from gameplay.models import Manor

from gameplay.services.action_points import (
    ACTION_POINT_EXPEDITION_COST,
    consume_action_points_for_expedition,
    restore_action_points,
)
from gameplay.services.inventory import core as inventory_core
from gameplay.services.resources import grant_resources_locked, spend_resources

from ..models import GuestRecruitment, RecruitmentCandidate, RecruitmentPity, RecruitmentPool
from ..utils.name_generator import generate_random_name
from . import recruitment_candidates as _recruitment_candidates
from . import recruitment_flow as _recruitment_flow
from . import recruitment_followups as _recruitment_followups
from . import recruitment_queries as _recruitment_queries
from . import recruitment_quota as _recruitment_quota
from . import recruitment_shared as _recruitment_shared
from . import recruitment_templates as _recruitment_templates
from .world_unique import get_soft_reserved_world_unique_template_ids

logger = logging.getLogger(__name__)
RECRUITMENT_SPEEDUP_CARD_KEY = "recruitment_speedup_card"


def reveal_candidate_rarity(manor: Manor) -> int:
    """使用放大镜显示所有有效期内候选门客的稀有度。"""
    cutoff = _recruitment_shared.get_candidate_expiration_cutoff()
    candidates = manor.candidates.filter(rarity_revealed=False, created_at__gt=cutoff)
    count = candidates.update(rarity_revealed=True)
    if count > 0:
        _recruitment_shared.invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    return count


@transaction.atomic
def use_magnifying_glass_for_candidates(manor: Manor, item_id: int) -> int:
    """
    使用放大镜显示所有未显现候选门客稀有度（原子化版本）。

    关键保证：
    - 稀有度显现与道具扣减在同一事务中完成
    - 任一步失败都会整体回滚，避免“显现成功但扣道具失败”导致可重复白嫖
    - 锁顺序统一为 Manor -> InventoryItem -> RecruitmentCandidate
    """
    from core.utils.db_locks import self_lock_targets
    from gameplay.models import InventoryItem
    from gameplay.models import Manor as ManorModel

    ManorModel.objects.select_for_update().get(pk=manor.pk)

    locked_item = (
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(
            pk=item_id,
            manor=manor,
            template__key="fangdajing",
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )
    if not locked_item:
        raise RecruitmentItemOwnershipError()
    if locked_item.quantity <= 0:
        raise InsufficientStockError(locked_item.template.name, 1, locked_item.quantity)

    cutoff = _recruitment_shared.get_candidate_expiration_cutoff()
    count = manor.candidates.filter(rarity_revealed=False, created_at__gt=cutoff).update(rarity_revealed=True)
    if count <= 0:
        return 0

    inventory_core.consume_inventory_item_locked(locked_item, 1)
    _recruitment_shared.invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    return int(count)


@transaction.atomic
def recruit_guest(manor: Manor, pool: RecruitmentPool, seed: int | None = None) -> List[RecruitmentCandidate]:
    """
    从指定卡池招募门客。

    如果卡池未配置 entries，会从所有 recruitable=True 的模板中按稀有度随机选择。
    """
    cost = _recruitment_flow.resolve_recruitment_cost(pool)
    if cost:
        from gameplay.models import ResourceEvent

        spend_resources(
            manor,
            cost,
            note=f"卡池：{pool.name}",
            reason=ResourceEvent.Reason.RECRUIT_COST,
        )

    return _build_recruitment_candidates(
        manor,
        pool,
        seed=seed,
        total_draw_count=_recruitment_candidates.resolve_candidate_draw_count(
            pool=pool, manor=manor, total_draw_count=None
        ),
        clear_existing=True,
    )


@transaction.atomic
def _build_recruitment_candidates(
    manor: Manor,
    pool: RecruitmentPool,
    *,
    seed: int | None = None,
    total_draw_count: int | None = None,
    clear_existing: bool = True,
    require_pks: bool = True,
) -> List[RecruitmentCandidate]:
    """生成候选门客（不处理资源扣除）。"""
    from gameplay.models import Manor as ManorModel

    # 所有生成入口先锁庄园；计数、候选与批次状态在同一事务提交，并读取加锁后的最新声望。
    locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)
    pity, _ = RecruitmentPity.objects.select_for_update().get_or_create(manor_id=locked_manor.pk)
    if clear_existing:
        _recruitment_flow.clear_manor_candidates(locked_manor)

    context = _recruitment_candidates.load_candidate_generation_context(
        manor=locked_manor,
        pool=pool,
        seed=seed,
        total_draw_count=total_draw_count,
        get_recruitable_templates_by_rarity=_recruitment_templates._get_recruitable_templates_by_rarity,
        get_hermit_templates=_recruitment_templates._get_hermit_templates,
        get_excluded_template_ids=_recruitment_queries.get_excluded_template_ids,
        include_world_unique=True,
        get_soft_excluded_template_ids=get_soft_reserved_world_unique_template_ids,
    )
    candidates_to_create = _recruitment_candidates.build_candidate_batch(
        manor=locked_manor,
        pool=pool,
        pool_entries=context["pool_entries"],
        resolved_draw_count=context["resolved_draw_count"],
        excluded_ids=context["excluded_ids"],
        rng=context["rng"],
        choose_template_from_entries=_recruitment_templates.choose_template_from_entries,
        templates_by_rarity=context["templates_by_rarity"],
        hermit_templates=context["hermit_templates"],
        generate_random_name=generate_random_name,
        non_repeatable_rarities=_recruitment_shared.NON_REPEATABLE_RARITIES,
        pity=pity,
        soft_excluded_ids=context["soft_excluded_ids"],
        prestige=context["manor_prestige"],
    )

    candidates = _recruitment_candidates.persist_candidate_batch(
        recruitment_candidate_model=RecruitmentCandidate,
        manor=locked_manor,
        candidates_to_create=candidates_to_create,
        invalidate_cache=_recruitment_shared.invalidate_recruitment_hall_cache,
        require_pks=require_pks,
    )
    pity.save(update_fields=["purple_misses", "orange_misses"])
    return candidates


def _schedule_guest_recruitment_completion(recruitment: GuestRecruitment, eta_seconds: int) -> None:
    """调度门客招募完成任务。"""
    _recruitment_followups.schedule_guest_recruitment_completion(recruitment, eta_seconds, logger=logger)


def _refund_failed_recruitment_locked(
    locked_manor: Manor,
    recruitment: GuestRecruitment,
    *,
    current_time: datetime,
    reason: str,
) -> None:
    """真人门客招募结算失败时，在同一锁内原路退还银两与行动力并通知玩家。"""
    if getattr(recruitment, "source", GuestRecruitment.Source.PLAYER) != GuestRecruitment.Source.PLAYER:
        return

    from common.constants.resources import ResourceType
    from gameplay.models import Message, ResourceEvent
    from gameplay.services.utils.messages import create_message

    pool_name = recruitment.pool.name if recruitment.pool else "门客招募"
    pool_label = f"「{pool_name}」招募" if recruitment.pool else "门客招募"
    raw_cost = recruitment.cost if isinstance(recruitment.cost, dict) else {}
    refund_cost: dict[str, int] = {}
    for resource_key, amount in raw_cost.items():
        if isinstance(amount, bool):
            continue
        try:
            normalized_amount = int(amount)
        except (TypeError, ValueError):
            continue
        if normalized_amount > 0:
            refund_cost[str(resource_key)] = normalized_amount

    credited_resources: dict[str, int] = {}
    overflow_resources: dict[str, int] = {}
    if refund_cost:
        credited_resources, overflow_resources = grant_resources_locked(
            locked_manor,
            refund_cost,
            note=f"门客招募失败退还：{pool_name}",
            reason=ResourceEvent.Reason.RECRUIT_COST,
            sync_production=False,
        )
        if overflow_resources:
            logger.warning(
                "Recruitment failure refund overflowed manor storage capacity: "
                "recruitment_id=%s manor_id=%s credited=%s overflow=%s",
                recruitment.pk,
                locked_manor.pk,
                credited_resources,
                overflow_resources,
            )
    restore_action_points(locked_manor, ACTION_POINT_EXPEDITION_COST, now=current_time)

    manor_id = int(locked_manor.pk)
    resource_labels = dict(ResourceType.choices)
    refund_parts = [f"行动力 {ACTION_POINT_EXPEDITION_COST}"]
    for resource_key, amount in credited_resources.items():
        credited_amount = int(amount or 0)
        if credited_amount > 0:
            label = resource_labels.get(resource_key, "资源")
            refund_parts.append(f"{label} {credited_amount}")
    refund_summary = "、".join(refund_parts)

    overflow_parts: list[str] = []
    for resource_key, amount in overflow_resources.items():
        overflow_amount = int(amount or 0)
        if overflow_amount > 0:
            label = resource_labels.get(resource_key, "资源")
            overflow_parts.append(f"{overflow_amount} {label}")
    overflow_note = f"（另有 {'、'.join(overflow_parts)}因库容已满未能入账，请注意预留容量）" if overflow_parts else ""

    def _send_failure_message() -> None:
        from gameplay.models import Manor as ManorModel

        try:
            target_manor = ManorModel.objects.filter(pk=manor_id).first()
            if target_manor is None:
                return
            create_message(
                manor=target_manor,
                kind=Message.Kind.SYSTEM,
                title=f"{pool_label}退还通知",
                body=f"本次{pool_label}结算未成功（原因：{reason}），已原路退还{refund_summary}{overflow_note}。",
            )
        except Exception:
            logger.warning(
                "Failed to send recruitment failure refund notice: recruitment_id=%s manor_id=%s",
                recruitment.pk,
                manor_id,
                exc_info=True,
            )

    transaction.on_commit(_send_failure_message)


def _mark_recruitment_failed_locked(
    recruitment: GuestRecruitment,
    *,
    current_time: datetime,
    reason: str,
    locked_manor: Manor | None = None,
) -> None:
    _recruitment_flow.mark_recruitment_failed_locked(
        recruitment,
        current_time=current_time,
        reason=reason,
        invalidate_cache=_recruitment_shared.invalidate_recruitment_hall_cache,
    )
    if locked_manor is not None:
        _refund_failed_recruitment_locked(
            locked_manor,
            recruitment,
            current_time=current_time,
            reason=reason,
        )


def _mark_recruitment_completed_locked(
    recruitment: GuestRecruitment,
    *,
    current_time: datetime,
    result_count: int,
) -> None:
    _recruitment_flow.mark_recruitment_completed_locked(
        recruitment,
        current_time=current_time,
        result_count=result_count,
        invalidate_cache=_recruitment_shared.invalidate_recruitment_hall_cache,
    )


def _send_recruitment_completion_notification(
    *,
    manor: Manor,
    pool: RecruitmentPool,
    candidate_count: int,
    recruitment_id: int | None = None,
) -> None:
    _recruitment_followups.send_recruitment_completion_notification(
        manor=manor,
        pool=pool,
        candidate_count=candidate_count,
        logger=logger,
        recruitment_id=recruitment_id,
    )


@transaction.atomic
def start_guest_recruitment(manor: Manor, pool: RecruitmentPool, seed: int | None = None) -> GuestRecruitment:
    """启动异步门客招募：立即扣资源，进入倒计时，完成后生成候选。"""
    from gameplay.models import Manor as ManorModel
    from gameplay.models import ResourceEvent

    locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)

    current_time = timezone.now()
    _recruitment_flow.validate_recruitment_start_allowed(
        locked_manor=locked_manor,
        pool=pool,
        current_time=current_time,
        has_active_guest_recruitment=_recruitment_queries.has_active_guest_recruitment,
        daily_limit=(
            _recruitment_queries._get_pool_daily_draw_limit()
            + _recruitment_quota.get_recruitment_extra_attempts(
                locked_manor,
                pool,
                target_date=timezone.localdate(current_time),
            )
        ),
        count_pool_draws_today=_recruitment_queries._count_pool_draws_today,
    )

    resolved_seed = _recruitment_flow.resolve_recruitment_seed(seed)
    draw_count = _recruitment_candidates.resolve_candidate_draw_count(
        pool=pool, manor=locked_manor, total_draw_count=None
    )
    duration_seconds = _recruitment_queries.get_pool_recruitment_duration_seconds(pool)
    cost = _recruitment_flow.resolve_recruitment_cost(pool)

    consume_action_points_for_expedition(locked_manor)

    _recruitment_flow.spend_recruitment_cost_if_needed(
        manor=locked_manor,
        cost=cost,
        pool_name=pool.name,
        spend_resources=spend_resources,
        recruit_cost_reason=ResourceEvent.Reason.RECRUIT_COST,
    )

    _recruitment_flow.clear_manor_candidates(locked_manor)

    recruitment = _recruitment_flow.create_pending_recruitment(
        recruitment_model=GuestRecruitment,
        manor=locked_manor,
        pool=pool,
        current_time=current_time,
        cost=cost,
        draw_count=draw_count,
        duration_seconds=duration_seconds,
        seed=resolved_seed,
    )
    _schedule_guest_recruitment_completion(recruitment, duration_seconds)
    _recruitment_shared.invalidate_recruitment_hall_cache(getattr(locked_manor, "id", None))
    return recruitment


def finalize_guest_recruitment(
    recruitment: GuestRecruitment,
    *,
    now: datetime | None = None,
    send_notification: bool = False,
) -> bool:
    """完成门客招募：生成候选并更新队列状态。"""
    recruitment_id = getattr(recruitment, "pk", None)
    if recruitment_id is None or isinstance(recruitment_id, bool):
        raise AssertionError("finalize_guest_recruitment requires a persisted recruitment")
    try:
        recruitment_id = int(recruitment_id)
    except (TypeError, ValueError) as exc:
        raise AssertionError("finalize_guest_recruitment requires a persisted recruitment") from exc
    if recruitment_id <= 0:
        raise AssertionError("finalize_guest_recruitment requires a persisted recruitment")

    current_time = now or timezone.now()
    if getattr(recruitment, "source", GuestRecruitment.Source.PLAYER) == GuestRecruitment.Source.VIRTUAL:
        from gameplay.services.virtual_player_core.recruitment import finalize_virtual_guest_recruitment

        return finalize_virtual_guest_recruitment(recruitment_id, now=current_time)

    manor: Manor | None = None
    pool: RecruitmentPool | None = None
    candidate_count = 0

    with transaction.atomic():
        from core.utils.db_locks import self_lock_targets
        from gameplay.models import Manor as ManorModel

        manor_id = GuestRecruitment.objects.filter(pk=recruitment_id).values_list("manor_id", flat=True).first()
        if manor_id is None:
            return False
        locked_manor = ManorModel.objects.select_for_update().filter(pk=manor_id).first()
        if locked_manor is None:
            return False
        locked = (
            GuestRecruitment.objects.select_for_update(of=self_lock_targets())
            .select_related("manor", "manor__user", "pool")
            .filter(pk=recruitment_id)
            .first()
        )
        if not locked or locked.status != GuestRecruitment.Status.PENDING:
            return False
        if locked.complete_at > current_time:
            return False
        if not locked.pool_id:
            _mark_recruitment_failed_locked(
                locked,
                current_time=current_time,
                reason="该招募档位不存在",
                locked_manor=locked_manor,
            )
            return False
        locked_pool = locked.pool
        if locked_pool is None:
            _mark_recruitment_failed_locked(
                locked,
                current_time=current_time,
                reason="该招募档位不存在",
                locked_manor=locked_manor,
            )
            return False

        try:
            candidates = _build_recruitment_candidates(
                locked_manor,
                locked_pool,
                seed=locked.seed,
                total_draw_count=locked.draw_count,
                clear_existing=True,
                require_pks=False,
            )
        except RecruitmentError as exc:
            logger.warning(
                "Guest recruitment finalized as FAILED due to known recruitment error: recruitment_id=%s error=%s",
                locked.id,
                exc,
            )
            _mark_recruitment_failed_locked(
                locked,
                current_time=current_time,
                reason=str(exc),
                locked_manor=locked_manor,
            )
            return False

        _mark_recruitment_completed_locked(locked, current_time=current_time, result_count=len(candidates))
        manor = locked.manor
        pool = locked.pool
        candidate_count = len(candidates)

    if send_notification and pool and manor is not None:
        _send_recruitment_completion_notification(
            manor=manor,
            pool=pool,
            candidate_count=candidate_count,
            recruitment_id=recruitment_id,
        )
    return True


def refresh_guest_recruitments(manor: Manor, limit: int = 20) -> int:
    """兜底刷新门客招募状态（用于 worker 中断场景）。"""
    if limit is None or isinstance(limit, bool):
        raise AssertionError(f"invalid guest recruitment refresh limit: {limit!r}")
    try:
        resolved_limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid guest recruitment refresh limit: {limit!r}") from exc
    if resolved_limit <= 0:
        raise AssertionError(f"invalid guest recruitment refresh limit: {limit!r}")

    now = timezone.now()
    completed = 0
    recruitments = (
        manor.guest_recruitments.filter(status=GuestRecruitment.Status.PENDING, complete_at__lte=now)
        .select_related("pool", "manor", "manor__user")
        .order_by("complete_at")[:resolved_limit]
    )
    for recruitment in recruitments:
        if finalize_guest_recruitment(recruitment, now=now, send_notification=True):
            completed += 1
    return completed


def complete_active_guest_recruitment_locked(
    manor: Manor,
    *,
    now: datetime | None = None,
    send_notification: bool = True,
) -> tuple[GuestRecruitment, int]:
    """在已持庄园行锁的事务内立即完成当前进行中的真人门客招募。"""
    from core.utils.db_locks import self_lock_targets

    current_time = now or timezone.now()
    locked = (
        GuestRecruitment.objects.select_for_update(of=self_lock_targets())
        .select_related("manor", "manor__user", "pool")
        .filter(
            manor=manor,
            status=GuestRecruitment.Status.PENDING,
            source=GuestRecruitment.Source.PLAYER,
        )
        .order_by("complete_at", "id")
        .first()
    )
    if locked is None:
        raise RecruitmentError("当前没有正在进行的门客招募")
    locked_pool = locked.pool
    if locked_pool is None:
        raise RecruitmentError("该招募档位不存在")

    candidates = _build_recruitment_candidates(
        locked.manor,
        locked_pool,
        seed=locked.seed,
        total_draw_count=locked.draw_count,
        clear_existing=True,
        require_pks=False,
    )
    candidate_count = len(candidates)
    _mark_recruitment_completed_locked(locked, current_time=current_time, result_count=candidate_count)
    if send_notification:
        completed_manor = locked.manor
        completed_recruitment_id = int(locked.pk)
        transaction.on_commit(
            lambda: _send_recruitment_completion_notification(
                manor=completed_manor,
                pool=locked_pool,
                candidate_count=candidate_count,
                recruitment_id=completed_recruitment_id,
            )
        )
    return locked, candidate_count


@transaction.atomic
def use_recruitment_speedup_card(manor: Manor, *, now: datetime | None = None) -> dict[str, object]:
    """消耗 1 张仓库中的招募加速卡，仅在聚贤庄原子完成当前正在进行的门客招募。

    若当前招募已经到达完成时间，则免费为其结算而不消耗招募加速卡，避免因定时任务延迟白扣道具。
    """
    from core.utils.db_locks import self_lock_targets
    from gameplay.models import Manor as ManorModel

    current_time = now or timezone.now()
    locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)
    locked_recruitment = (
        GuestRecruitment.objects.select_for_update(of=self_lock_targets())
        .select_related("pool")
        .filter(
            manor=locked_manor,
            status=GuestRecruitment.Status.PENDING,
            source=GuestRecruitment.Source.PLAYER,
        )
        .order_by("complete_at", "id")
        .first()
    )
    if locked_recruitment is None:
        raise RecruitmentError("当前没有正在进行的门客招募")

    already_due = bool(locked_recruitment.complete_at is not None and locked_recruitment.complete_at <= current_time)
    if not already_due:
        inventory_core.consume_inventory_item_for_manor_locked(locked_manor, RECRUITMENT_SPEEDUP_CARD_KEY, 1)

    recruitment, candidate_count = complete_active_guest_recruitment_locked(
        locked_manor,
        now=current_time,
        send_notification=True,
    )
    pool_name = recruitment.pool.name if recruitment.pool else "门客招募"
    pool_label = f"「{pool_name}」招募" if recruitment.pool else "门客招募"
    if already_due:
        message = f"{pool_label}已到完成时间，已免费为你结算（未消耗招募加速卡），迎来{candidate_count}名候选门客。"
    else:
        message = f"{pool_label}已立即完成，迎来{candidate_count}名候选门客。"
    return {
        "recruitment_id": int(recruitment.pk),
        "pool_name": pool_name,
        "candidate_count": int(candidate_count),
        "card_consumed": not already_due,
        "_message": message,
    }


__all__ = [
    "RECRUITMENT_SPEEDUP_CARD_KEY",
    "_build_recruitment_candidates",
    "complete_active_guest_recruitment_locked",
    "finalize_guest_recruitment",
    "recruit_guest",
    "refresh_guest_recruitments",
    "reveal_candidate_rarity",
    "start_guest_recruitment",
    "use_magnifying_glass_for_candidates",
    "use_recruitment_speedup_card",
]
