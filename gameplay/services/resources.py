"""
资源管理服务
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Tuple

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F, Sum
from django.utils import timezone

from core.exceptions import InsufficientResourceError, InsufficientSilverError
from core.utils.cache_resilience import best_effort_cache_get, best_effort_cache_set
from core.utils.time_scale import scale_duration, scale_value

from ..models import (
    Building,
    ItemTemplate,
    Manor,
    ManorResourceProductionBuff,
    PlayerTechnology,
    PlayerTroop,
    ResourceEvent,
    ResourceType,
    TroopBankStorage,
)
from ..utils.resource_calculator import (
    RESOURCE_FIELDS,
    calculate_bank_troop_silver_cost_per_day,
    calculate_bank_troop_silver_cost_per_hour,
    calculate_hourly_rates,
    calculate_personnel_grain_cost_per_hour,
    get_bank_troop_count,
    get_hourly_rates,
    get_personnel_grain_cost_per_hour,
)
from .grain_ledger import (
    GRAIN_ITEM_KEY,
    _load_warehouse_grain_ledger_locked,
    _set_warehouse_grain_quantity_on_locked_item,
    clear_warehouse_grain_projection,
    get_warehouse_grain_quantity,
    get_warehouse_grain_quantity_locked,
    set_warehouse_grain_quantity_locked,
)
from .upkeep_attrition import apply_upkeep_deficit_attrition_locked, compute_silver_settlement_with_bank_upkeep

logger = logging.getLogger(__name__)
_DEFAULT_GET_PERSONNEL_GRAIN_COST_PER_HOUR = get_personnel_grain_cost_per_hour


def _resolve_personnel_grain_cost_per_hour(manor: Manor, *, bank_troop_count: int) -> int:
    """复用已查询的兵站守军数，同时兼容外部或测试对 1 参数版本的 monkeypatch。"""
    if get_personnel_grain_cost_per_hour is _DEFAULT_GET_PERSONNEL_GRAIN_COST_PER_HOUR:
        return get_personnel_grain_cost_per_hour(manor, bank_troop_count=bank_troop_count)
    return get_personnel_grain_cost_per_hour(manor)


@dataclass(frozen=True, slots=True)
class ResourceProductionBasis:
    hourly_rates: tuple[tuple[str, float], ...]
    personnel_grain_cost_per_hour: int
    guest_count: int = 0
    retainer_count: int = 0
    troop_count: int = 0
    bank_troop_count: int = 0
    has_personnel_breakdown: bool = False

    @property
    def bank_troop_silver_cost_per_day(self) -> int:
        return calculate_bank_troop_silver_cost_per_day(self.bank_troop_count)

    @property
    def bank_troop_silver_cost_per_hour(self) -> float:
        return calculate_bank_troop_silver_cost_per_hour(self.bank_troop_count)


@dataclass(frozen=True, slots=True)
class ResourceProductionBuffWindow:
    resource_type: str
    bonus_percent: int
    starts_at: datetime
    expires_at: datetime


def load_resource_production_bases(
    manors: Sequence[Manor],
    *,
    guest_counts: Mapping[int, int] | None = None,
    troop_counts: Mapping[int, int] | None = None,
    retainer_counts: Mapping[int, int] | None = None,
    buildings_by_manor: Mapping[int, Sequence[Building]] | None = None,
    technology_levels: Mapping[int, Mapping[str, int]] | None = None,
) -> dict[int, ResourceProductionBasis]:
    """Load immutable production inputs for multiple persisted Manors."""

    manor_by_id: dict[int, Manor] = {}
    for manor in manors:
        if not getattr(manor, "pk", None):
            raise AssertionError("production basis requires persisted manors")
        manor_by_id[int(manor.pk)] = manor
    manor_ids = tuple(manor_by_id)
    if not manor_ids:
        return {}

    from guilds.services.technology import get_guild_resource_bonuses_for_users

    guild_bonuses_by_user = get_guild_resource_bonuses_for_users(manor.user_id for manor in manor_by_id.values())

    if technology_levels is None:
        resolved_technology_levels: dict[int, dict[str, int]] = defaultdict(dict)
        from .technology import get_resource_production_tech_keys

        resource_tech_keys = get_resource_production_tech_keys()
        if resource_tech_keys:
            for manor_id, tech_key, level in PlayerTechnology.objects.filter(
                manor_id__in=manor_ids,
                tech_key__in=resource_tech_keys,
            ).values_list("manor_id", "tech_key", "level"):
                resolved_technology_levels[int(manor_id)][str(tech_key)] = int(level)
    else:
        resolved_technology_levels = {
            int(manor_id): {str(tech_key): int(level) for tech_key, level in levels.items()}
            for manor_id, levels in technology_levels.items()
            if int(manor_id) in manor_by_id
        }

    if buildings_by_manor is None:
        resolved_buildings_by_manor: dict[int, list[Building]] = defaultdict(list)
        for building in Building.objects.filter(manor_id__in=manor_ids).select_related("building_type"):
            resolved_buildings_by_manor[int(building.manor_id)].append(building)
    else:
        resolved_buildings_by_manor = {
            int(manor_id): list(buildings)
            for manor_id, buildings in buildings_by_manor.items()
            if int(manor_id) in manor_by_id
        }
        if any(
            int(building.manor_id) != manor_id
            for manor_id, buildings in resolved_buildings_by_manor.items()
            for building in buildings
        ):
            raise AssertionError("production basis building belongs to another manor")

    if guest_counts is None:
        from guests.models import Guest

        resolved_guest_counts = {
            int(row["manor_id"]): int(row["total"])
            for row in Guest.objects.filter(manor_id__in=manor_ids).values("manor_id").annotate(total=Count("id"))
        }
    else:
        resolved_guest_counts = {
            int(manor_id): max(0, int(count))
            for manor_id, count in guest_counts.items()
            if int(manor_id) in manor_by_id
        }

    if troop_counts is None:
        troop_totals = {
            int(row["manor_id"]): int(row["total"] or 0)
            for row in PlayerTroop.objects.filter(manor_id__in=manor_ids)
            .values("manor_id")
            .annotate(total=Sum("count"))
        }
    else:
        troop_totals = {
            int(manor_id): max(0, int(count))
            for manor_id, count in troop_counts.items()
            if int(manor_id) in manor_by_id
        }
    if retainer_counts is not None:
        resolved_retainer_counts = {
            int(manor_id): max(0, int(count))
            for manor_id, count in retainer_counts.items()
            if int(manor_id) in manor_by_id
        }
    else:
        from ..models import BotProfile

        v2_bot_manor_ids = set(
            BotProfile.objects.filter(manor_id__in=manor_ids, engine_version=2).values_list("manor_id", flat=True)
        )
        # 统一 V2 虚拟玩家在全局同步与维护期的家丁耗粮口径（V2 不消费家丁，按 0 计）
        resolved_retainer_counts = {
            manor_id: (0 if manor_id in v2_bot_manor_ids else max(0, int(manor.retainer_count or 0)))
            for manor_id, manor in manor_by_id.items()
        }
    bank_troop_totals = {
        int(row["manor_id"]): int(row["total"] or 0)
        for row in TroopBankStorage.objects.filter(manor_id__in=manor_ids)
        .values("manor_id")
        .annotate(total=Sum("count"))
    }

    return {
        manor_id: ResourceProductionBasis(
            hourly_rates=tuple(
                sorted(
                    calculate_hourly_rates(
                        resolved_buildings_by_manor.get(manor_id, ()),
                        resolved_technology_levels.get(manor_id, {}),
                        guild_bonuses=guild_bonuses_by_user.get(manor.user_id, {}),
                    ).items()
                )
            ),
            personnel_grain_cost_per_hour=calculate_personnel_grain_cost_per_hour(
                retainer_count=resolved_retainer_counts.get(manor_id, int(manor.retainer_count or 0)),
                guest_count=resolved_guest_counts.get(manor_id, 0),
                troop_count=troop_totals.get(manor_id, 0),
                bank_troop_count=bank_troop_totals.get(manor_id, 0),
            ),
            guest_count=resolved_guest_counts.get(manor_id, 0),
            retainer_count=resolved_retainer_counts.get(manor_id, int(manor.retainer_count or 0)),
            troop_count=troop_totals.get(manor_id, 0),
            bank_troop_count=bank_troop_totals.get(manor_id, 0),
            has_personnel_breakdown=True,
        )
        for manor_id, manor in manor_by_id.items()
    }


def load_resource_production_basis(
    manor: Manor,
    *,
    guest_count: int | None = None,
    troop_count: int | None = None,
    retainer_count: int | None = None,
    buildings: Sequence[Building] | None = None,
    technology_levels: Mapping[str, int] | None = None,
) -> ResourceProductionBasis:
    if not getattr(manor, "pk", None):
        raise AssertionError("production basis requires a persisted manor")
    if (
        retainer_count is None
        and int(getattr(manor, "retainer_count", 0) or 0) > 0
        and all(value is None for value in (guest_count, troop_count, buildings, technology_levels))
    ):
        from ..models import BotProfile

        # 与批量加载保持一致：V2 虚拟玩家不消费家丁，按 0 计。
        # 通过短 TTL 缓存避免真实玩家每次页面读侧投影都查一次 BotProfile.exists()。
        bot_v2_cache_key = f"manor:bot_v2:{int(manor.pk)}"
        cached_is_v2_bot = best_effort_cache_get(
            cache,
            bot_v2_cache_key,
            logger=logger,
            component="bot_v2_cache",
        )
        if cached_is_v2_bot is None:
            is_v2_bot = BotProfile.objects.filter(manor_id=manor.pk, engine_version=2).exists()
            best_effort_cache_set(
                cache,
                bot_v2_cache_key,
                1 if is_v2_bot else 0,
                timeout=300,
                logger=logger,
                component="bot_v2_cache",
            )
        else:
            is_v2_bot = bool(cached_is_v2_bot)
        if is_v2_bot:
            retainer_count = 0
    if retainer_count is not None and all(
        value is None for value in (guest_count, troop_count, buildings, technology_levels)
    ):
        # Preserve the single-manor production adapter (including test and
        # runtime overrides of get_hourly_rates) while allowing V2 to replace
        # only the retainer component of the personnel cost.
        current_retainer_count = max(0, int(manor.retainer_count or 0))
        bank_troop_count = get_bank_troop_count(manor)
        personnel_cost = _resolve_personnel_grain_cost_per_hour(manor, bank_troop_count=bank_troop_count)
        personnel_cost += max(0, int(retainer_count)) - current_retainer_count
        return ResourceProductionBasis(
            hourly_rates=tuple(sorted(get_hourly_rates(manor).items())),
            personnel_grain_cost_per_hour=max(0, int(personnel_cost)),
            bank_troop_count=bank_troop_count,
        )
    if any(value is not None for value in (guest_count, troop_count, buildings, technology_levels)):
        return load_resource_production_bases(
            (manor,),
            guest_counts=(None if guest_count is None else {int(manor.pk): guest_count}),
            troop_counts=(None if troop_count is None else {int(manor.pk): troop_count}),
            retainer_counts=(None if retainer_count is None else {int(manor.pk): retainer_count}),
            buildings_by_manor=(None if buildings is None else {int(manor.pk): tuple(buildings)}),
            technology_levels=(None if technology_levels is None else {int(manor.pk): dict(technology_levels)}),
        )[int(manor.pk)]
    bank_troop_count = get_bank_troop_count(manor)
    return ResourceProductionBasis(
        hourly_rates=tuple(sorted(get_hourly_rates(manor).items())),
        personnel_grain_cost_per_hour=_resolve_personnel_grain_cost_per_hour(manor, bank_troop_count=bank_troop_count),
        bank_troop_count=bank_troop_count,
    )


def load_resource_production_buff_windows(
    manor_ids: Sequence[int],
) -> dict[int, tuple[ResourceProductionBuffWindow, ...]]:
    normalized_ids = tuple(dict.fromkeys(int(manor_id) for manor_id in manor_ids))
    if not normalized_ids:
        return {}
    result: dict[int, list[ResourceProductionBuffWindow]] = defaultdict(list)
    rows = (
        ManorResourceProductionBuff.objects.filter(manor_id__in=normalized_ids)
        .order_by("manor_id", "resource_type")
        .values_list("manor_id", "resource_type", "bonus_percent", "starts_at", "expires_at")
    )
    for manor_id, resource_type, bonus_percent, starts_at, expires_at in rows:
        result[int(manor_id)].append(
            ResourceProductionBuffWindow(
                resource_type=str(resource_type),
                bonus_percent=int(bonus_percent),
                starts_at=starts_at,
                expires_at=expires_at,
            )
        )
    return {manor_id: tuple(windows) for manor_id, windows in result.items()}


def _require_resource_key(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AssertionError(f"invalid resource key: {raw!r}")
    return raw.strip()


def _require_resource_amount(raw: Any, *, allow_negative: bool = False) -> int:
    if isinstance(raw, bool):
        raise AssertionError(f"invalid resource amount: {raw!r}")
    if not isinstance(raw, int):
        raise AssertionError(f"invalid resource amount: {raw!r}")
    if allow_negative:
        return raw
    if raw < 0:
        raise AssertionError(f"invalid resource amount: {raw!r}")
    return raw


def _normalize_resource_mapping(raw: Any, *, field_name: str, allow_negative: bool = False) -> Dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AssertionError(f"invalid {field_name}: {raw!r}")
    normalized: Dict[str, int] = {}
    for resource, amount in raw.items():
        normalized[_require_resource_key(resource)] = _require_resource_amount(amount, allow_negative=allow_negative)
    return normalized


def _load_warehouse_grain_quantity_locked(
    manor: Manor,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> int:
    return get_warehouse_grain_quantity_locked(
        manor,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )


def _set_warehouse_grain_quantity_locked(
    manor: Manor,
    quantity: int,
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> int:
    return set_warehouse_grain_quantity_locked(
        manor,
        quantity,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )


def _load_warehouse_grain_quantity_for_read(manor: Manor) -> int:
    return get_warehouse_grain_quantity(manor)


def _clear_warehouse_grain_projection(manor: Manor) -> None:
    clear_warehouse_grain_projection(manor)


def _get_resource_capacity(manor: Manor, resource: str) -> Tuple[int, bool]:
    """
    获取指定资源的容量上限。

    DRY 修复：提取重复的容量判断逻辑为辅助函数。

    Args:
        manor: 庄园对象（应该是锁定后的对象以保证事务一致性）
        resource: 资源类型

    Returns:
        (容量值, 是否为有效资源类型)
    """
    if resource == ResourceType.SILVER:
        return manor.silver_capacity, True
    elif resource == ResourceType.GRAIN:
        return manor.grain_capacity, True
    else:
        return 0, False


def _handle_unknown_resource(manor: Manor, resource: str, amount: int) -> None:
    if settings.DEBUG:
        raise AssertionError(f"unknown resource type: {resource}")
    logger.error(
        "未知资源类型被跳过: %s=%s",
        resource,
        amount,
        extra={"manor_id": manor.id, "resource": resource, "amount": amount},
    )


def _current_resource_value(
    manor: Manor,
    resource: str,
    *,
    current_resources: Mapping[str, int] | None = None,
) -> int:
    value = (
        current_resources[resource]
        if current_resources is not None and resource in current_resources
        else getattr(manor, resource, 0)
    )
    return _require_resource_amount(value)


def _calculate_resource_credit(
    manor: Manor,
    resource: str,
    amount: int,
    *,
    current_resources: Mapping[str, int] | None = None,
) -> Tuple[int, int] | None:
    if amount <= 0:
        return None

    capacity, is_valid = _get_resource_capacity(manor, resource)
    if not is_valid:
        _handle_unknown_resource(manor, resource, amount)
        return None

    current_value = _current_resource_value(
        manor,
        resource,
        current_resources=current_resources,
    )
    available_capacity = max(0, capacity - current_value)
    added = min(amount, available_capacity)
    overflowed = amount - added
    return added, overflowed


def _credit_resource(manor: Manor, resource: str, amount: int) -> Tuple[int, int] | None:
    credit_result = _calculate_resource_credit(manor, resource, amount)
    if credit_result is None:
        return None

    added, overflowed = credit_result
    if added > 0:
        setattr(manor, resource, getattr(manor, resource, 0) + added)
    return added, overflowed


def preview_resource_grant(manor: Manor, rewards: Dict[str, int]) -> Tuple[Dict[str, int], Dict[str, int]]:
    """预览资源奖励的实际入账与溢出数量，不修改庄园状态。"""
    current_resources: Dict[str, int] = {
        str(ResourceType.SILVER): _require_resource_amount(manor.silver),
        str(ResourceType.GRAIN): _load_warehouse_grain_quantity_for_read(manor),
    }
    normalized_rewards = _normalize_resource_mapping(rewards, field_name="resource rewards")
    credited: Dict[str, int] = {}
    overflow: Dict[str, int] = {}

    for resource, amount in normalized_rewards.items():
        credit_result = _calculate_resource_credit(
            manor,
            resource,
            amount,
            current_resources=current_resources,
        )
        if credit_result is None:
            continue
        added, overflowed = credit_result
        if added > 0:
            credited[resource] = added
        if overflowed > 0:
            overflow[resource] = overflowed

    return credited, overflow


def _require_atomic_block(name: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"{name} must be called inside transaction.atomic()")


def _raise_insufficient_resource_error(manor: Manor, cost: Dict[str, int]) -> None:
    normalized_cost = _normalize_resource_mapping(cost, field_name="resource cost")
    for resource, required in normalized_cost.items():
        if required <= 0:
            continue
        available = _require_resource_amount(getattr(manor, resource, 0))
        if available >= required:
            continue
        if resource == ResourceType.SILVER:
            raise InsufficientSilverError(required, available)
        raise InsufficientResourceError(resource, required, available)
    raise InsufficientResourceError("unknown", 0, 0, message="资源不足")


@dataclass(frozen=True, slots=True)
class _ProductionSnapshot:
    projected_values: Dict[str, int]
    produced: Dict[str, int]
    should_advance_timestamp: bool
    scaled_elapsed_seconds: float = 0.0
    previous_silver: int = 0
    previous_grain: int = 0
    next_bank_silver_remainder: int = 0
    silver_net_rate_per_hour: float = 0.0
    grain_net_rate_per_hour: float = 0.0
    silver_production_per_hour_at_now: float = 0.0
    grain_production_per_hour_at_now: float = 0.0
    bank_troop_count: int = 0
    manor_troop_count: int | None = None
    guest_count: int | None = None
    retainer_count: int | None = None


def _effective_building_rate_at_now(
    base_rate: float,
    resource: str,
    production_buffs: Sequence[ResourceProductionBuffWindow],
    *,
    now: datetime,
) -> float:
    effective = max(0.0, float(base_rate))
    if effective <= 0.0:
        return 0.0
    bonus_percent = 0
    for buff in production_buffs:
        if buff.resource_type != resource or buff.bonus_percent <= 0:
            continue
        if buff.starts_at <= now < buff.expires_at:
            bonus_percent += int(buff.bonus_percent)
    return effective * (1.0 + bonus_percent / 100.0)


def _evaluate_production_snapshot(
    manor: Manor,
    *,
    now: datetime,
    production_basis: ResourceProductionBasis | None = None,
    production_buffs: Sequence[ResourceProductionBuffWindow] | None = None,
    resource_fields: Sequence[str] | None = None,
    current_resources: Mapping[str, int] | None = None,
) -> _ProductionSnapshot:
    elapsed_seconds = (now - manor.resource_updated_at).total_seconds()
    if elapsed_seconds <= 0:
        return _ProductionSnapshot(projected_values={}, produced={}, should_advance_timestamp=False)

    scaled_elapsed_seconds = scale_value(elapsed_seconds)
    if production_basis is None:
        building_hourly_rates = get_hourly_rates(manor)
        personnel_grain_cost = get_personnel_grain_cost_per_hour(manor)
        bank_troop_count = get_bank_troop_count(manor)
        manor_troop_count: int | None = None
        guest_count: int | None = None
        retainer_count: int | None = None
    else:
        building_hourly_rates = dict(production_basis.hourly_rates)
        personnel_grain_cost = production_basis.personnel_grain_cost_per_hour
        bank_troop_count = max(0, int(production_basis.bank_troop_count))
        if production_basis.has_personnel_breakdown:
            manor_troop_count = max(0, int(production_basis.troop_count))
            guest_count = max(0, int(production_basis.guest_count))
            retainer_count = max(0, int(production_basis.retainer_count))
        else:
            manor_troop_count = None
            guest_count = None
            retainer_count = None

    if production_buffs is None:
        production_buffs = load_resource_production_buff_windows((int(manor.pk),)).get(int(manor.pk), ())

    elapsed_hours = scaled_elapsed_seconds / 3600.0
    previous_silver = _current_resource_value(
        manor,
        ResourceType.SILVER,
        current_resources=current_resources,
    )
    previous_grain = _current_resource_value(
        manor,
        ResourceType.GRAIN,
        current_resources=current_resources,
    )
    previous_bank_remainder = max(0, int(getattr(manor, "bank_silver_upkeep_remainder", 0) or 0))
    next_bank_silver_remainder = previous_bank_remainder if bank_troop_count > 0 else 0

    building_produced: Dict[str, float] = {}
    for res in RESOURCE_FIELDS:
        base_rate = float(building_hourly_rates.get(res, 0.0))
        amount = base_rate * elapsed_hours
        for buff in production_buffs:
            if buff.resource_type != res or buff.bonus_percent <= 0:
                continue
            overlap_start = max(manor.resource_updated_at, buff.starts_at)
            overlap_end = min(now, buff.expires_at)
            active_seconds = (overlap_end - overlap_start).total_seconds()
            if active_seconds <= 0:
                continue
            amount += max(0.0, base_rate) * (buff.bonus_percent / 100.0) * (scale_value(active_seconds) / 3600.0)
        building_produced[res] = amount

    interval_silver_rate = building_produced[ResourceType.SILVER] / elapsed_hours if elapsed_hours > 0 else 0.0
    interval_grain_rate = building_produced[ResourceType.GRAIN] / elapsed_hours if elapsed_hours > 0 else 0.0
    silver_net_rate_per_hour = interval_silver_rate - calculate_bank_troop_silver_cost_per_hour(bank_troop_count)
    grain_net_rate_per_hour = interval_grain_rate - float(personnel_grain_cost)

    projected_values: Dict[str, int] = {}
    produced: Dict[str, int] = {}
    fields = RESOURCE_FIELDS if resource_fields is None else tuple(resource_fields)
    for resource in fields:
        if resource == ResourceType.SILVER:
            delta, next_bank_silver_remainder = compute_silver_settlement_with_bank_upkeep(
                building_silver_produced=building_produced.get(ResourceType.SILVER, 0.0),
                bank_troop_count=bank_troop_count,
                scaled_elapsed_seconds=scaled_elapsed_seconds,
                previous_remainder=previous_bank_remainder,
            )
        elif resource == ResourceType.GRAIN:
            production_amount = building_produced.get(ResourceType.GRAIN, 0.0) - personnel_grain_cost * elapsed_hours
            delta = int(production_amount)
        else:
            per_hour = float(building_hourly_rates.get(resource, 0.0))
            delta = int(per_hour * elapsed_hours)

        if delta == 0:
            continue

        current_value = _current_resource_value(
            manor,
            resource,
            current_resources=current_resources,
        )
        capacity, is_valid = _get_resource_capacity(manor, resource)
        if not is_valid:
            continue

        if delta > 0:
            # A legacy/imported balance may already exceed today's capacity.
            # Natural production must never delete that existing balance or
            # emit a misleading negative ``produce`` event.  Until the
            # balance falls back under capacity, new positive production is
            # discarded rather than increasing the over-cap amount.
            new_value = max(current_value, min(capacity, current_value + delta))
        else:
            new_value = max(0, current_value + delta)
        actual_delta = new_value - current_value
        if actual_delta == 0:
            continue

        projected_values[resource] = new_value
        produced[resource] = actual_delta

    return _ProductionSnapshot(
        projected_values=projected_values,
        produced=produced,
        should_advance_timestamp=True,
        scaled_elapsed_seconds=scaled_elapsed_seconds,
        previous_silver=previous_silver,
        previous_grain=previous_grain,
        next_bank_silver_remainder=next_bank_silver_remainder,
        silver_net_rate_per_hour=silver_net_rate_per_hour,
        grain_net_rate_per_hour=grain_net_rate_per_hour,
        silver_production_per_hour_at_now=_effective_building_rate_at_now(
            float(building_hourly_rates.get(ResourceType.SILVER, 0.0)),
            ResourceType.SILVER,
            production_buffs,
            now=now,
        ),
        grain_production_per_hour_at_now=_effective_building_rate_at_now(
            float(building_hourly_rates.get(ResourceType.GRAIN, 0.0)),
            ResourceType.GRAIN,
            production_buffs,
            now=now,
        ),
        bank_troop_count=bank_troop_count,
        manor_troop_count=manor_troop_count,
        guest_count=guest_count,
        retainer_count=retainer_count,
    )


def _build_production_snapshot(
    manor: Manor,
    *,
    now: datetime,
    production_basis: ResourceProductionBasis | None = None,
    production_buffs: Sequence[ResourceProductionBuffWindow] | None = None,
    resource_fields: Sequence[str] | None = None,
    current_resources: Mapping[str, int] | None = None,
) -> tuple[Dict[str, int], Dict[str, int], bool]:
    snapshot = _evaluate_production_snapshot(
        manor,
        now=now,
        production_basis=production_basis,
        production_buffs=production_buffs,
        resource_fields=resource_fields,
        current_resources=current_resources,
    )
    return snapshot.projected_values, snapshot.produced, snapshot.should_advance_timestamp


def preview_resource_production(
    manor: Manor,
    *,
    now: datetime | None = None,
    production_basis: ResourceProductionBasis | None = None,
    production_buffs: Sequence[ResourceProductionBuffWindow] | None = None,
    current_resources: Mapping[str, int] | None = None,
) -> Dict[str, int]:
    """只读计算截至 ``now`` 的资源产出增量。"""
    resolved_current_resources: Mapping[str, int] = (
        {
            str(ResourceType.SILVER): _require_resource_amount(manor.silver),
            str(ResourceType.GRAIN): _load_warehouse_grain_quantity_for_read(manor),
        }
        if current_resources is None
        else current_resources
    )
    current_time = now or timezone.now()
    _projected_values, produced, _should_advance_timestamp = _build_production_snapshot(
        manor,
        now=current_time,
        production_basis=production_basis,
        production_buffs=production_buffs,
        current_resources=resolved_current_resources,
    )
    return dict(produced)


def _apply_resource_projection(manor: Manor, projected_values: Dict[str, int], *, now: datetime) -> None:
    for resource, value in projected_values.items():
        setattr(manor, resource, value)
        if resource == ResourceType.GRAIN:
            setattr(manor, "warehouse_grain_quantity", value)
    manor.resource_updated_at = now


def settle_resource_production_locked(
    manor: Manor,
    *,
    now: datetime | None = None,
    positive_limits: Dict[str, int] | None = None,
    note: str = "离线产出",
    production_basis: ResourceProductionBasis | None = None,
    production_buffs: Sequence[ResourceProductionBuffWindow] | None = None,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    preserve_truncated_remainder: bool = False,
) -> Dict[str, int]:
    """在 Manor 锁内结算产出，可按资源限制正向增量。"""
    _require_atomic_block("settle_resource_production_locked")
    current_time = now or timezone.now()
    normalized_limits = (
        None
        if positive_limits is None
        else _normalize_resource_mapping(
            positive_limits,
            field_name="resource production positive limits",
        )
    )
    if normalized_limits is not None:
        unknown = set(normalized_limits) - set(RESOURCE_FIELDS)
        if unknown:
            raise AssertionError(f"invalid resource production positive limit keys: {sorted(unknown)!r}")

    _quantity, locked_grain_item, resolved_grain_template = _load_warehouse_grain_ledger_locked(
        manor,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )

    snapshot = _evaluate_production_snapshot(
        manor,
        now=current_time,
        production_basis=production_basis,
        production_buffs=production_buffs,
    )
    if not snapshot.should_advance_timestamp:
        return {}

    settled: Dict[str, int] = {}
    projected_values: Dict[str, int] = {}
    truncation_ratios: list[float] = []
    has_negative_delta = False
    for resource, delta in snapshot.produced.items():
        applied_delta = int(delta)
        if applied_delta < 0:
            has_negative_delta = True
        if applied_delta > 0 and normalized_limits is not None:
            capped = min(applied_delta, normalized_limits.get(resource, 0))
            if capped < applied_delta:
                truncation_ratios.append(capped / applied_delta)
            applied_delta = capped
        if applied_delta == 0:
            continue
        projected_values[resource] = int(getattr(manor, resource)) + applied_delta
        settled[resource] = applied_delta

    effective_updated_at = current_time
    if (
        preserve_truncated_remainder
        and truncation_ratios
        and not has_negative_delta
        and manor.resource_updated_at is not None
        and manor.resource_updated_at < current_time
    ):
        # 按实际入账比例推进时间戳，保留未结算尾数供后续窗口入账而不直接丢弃
        advance_ratio = max(0.0, min(1.0, max(truncation_ratios)))
        elapsed_seconds = (current_time - manor.resource_updated_at).total_seconds()
        effective_updated_at = manor.resource_updated_at + timedelta(seconds=elapsed_seconds * advance_ratio)

    _apply_resource_projection(manor, projected_values, now=effective_updated_at)

    new_silver = int(projected_values.get(ResourceType.SILVER, snapshot.previous_silver))
    new_grain = int(projected_values.get(ResourceType.GRAIN, snapshot.previous_grain))
    next_silver_deficit, next_grain_deficit = apply_upkeep_deficit_attrition_locked(
        manor,
        now=current_time,
        scaled_elapsed_seconds=snapshot.scaled_elapsed_seconds,
        previous_silver=snapshot.previous_silver,
        new_silver=new_silver,
        previous_grain=snapshot.previous_grain,
        new_grain=new_grain,
        silver_net_rate_per_hour=snapshot.silver_net_rate_per_hour,
        grain_net_rate_per_hour=snapshot.grain_net_rate_per_hour,
        silver_production_per_hour_at_now=snapshot.silver_production_per_hour_at_now,
        grain_production_per_hour_at_now=snapshot.grain_production_per_hour_at_now,
        bank_troop_count=snapshot.bank_troop_count,
        manor_troop_count=snapshot.manor_troop_count,
        guest_count=snapshot.guest_count,
        retainer_count=snapshot.retainer_count,
    )
    next_bank_remainder = (
        0 if (new_silver == 0 and snapshot.silver_net_rate_per_hour < 0.0) else snapshot.next_bank_silver_remainder
    )

    update_fields = list(projected_values.keys()) + ["resource_updated_at"]
    if next_bank_remainder != manor.bank_silver_upkeep_remainder:
        manor.bank_silver_upkeep_remainder = next_bank_remainder
        update_fields.append("bank_silver_upkeep_remainder")
    if next_silver_deficit != manor.silver_deficit_seconds:
        manor.silver_deficit_seconds = next_silver_deficit
        update_fields.append("silver_deficit_seconds")
    if next_grain_deficit != manor.grain_deficit_seconds:
        manor.grain_deficit_seconds = next_grain_deficit
        update_fields.append("grain_deficit_seconds")

    manor.save(update_fields=update_fields)
    if int(settled.get(ResourceType.GRAIN, 0) or 0) != 0:
        if locked_grain_item is not None and resolved_grain_template is not None:
            _set_warehouse_grain_quantity_on_locked_item(
                manor,
                int(manor.grain),
                locked_grain_item,
                grain_template=resolved_grain_template,
            )
        else:
            _set_warehouse_grain_quantity_locked(
                manor,
                int(manor.grain),
                grain_template=grain_template,
                grain_template_resolved=grain_template_resolved,
            )

    if settled:
        log_resource_gain(
            manor,
            {str(k): int(v) for k, v in settled.items()},
            ResourceEvent.Reason.PRODUCE,
            note=note,
        )

    return settled


def settle_resource_production_for_users_locked(
    user_ids: Iterable[int],
    *,
    now: datetime | None = None,
    note: str = "帮会资源产出结算",
) -> None:
    """Settle member manor resources before a guild production rate changes."""
    _require_atomic_block("settle_resource_production_for_users_locked")
    normalized_user_ids = tuple(dict.fromkeys(int(user_id) for user_id in user_ids))
    if not normalized_user_ids:
        return

    current_time = now or timezone.now()
    manor_list = list(Manor.objects.select_for_update().filter(user_id__in=normalized_user_ids).order_by("id"))
    if not manor_list:
        return
    bases_by_manor = load_resource_production_bases(manor_list)
    buffs_by_manor = load_resource_production_buff_windows([manor.pk for manor in manor_list])
    grain_template = ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).only("id", "key").first()
    for manor in manor_list:
        settle_resource_production_locked(
            manor,
            now=current_time,
            note=note,
            production_basis=bases_by_manor.get(manor.pk),
            production_buffs=buffs_by_manor.get(manor.pk, ()),
            grain_template=grain_template,
            grain_template_resolved=True,
        )


def _sync_resource_production_locked(
    manor: Manor,
    *,
    now: datetime | None = None,
    production_basis: ResourceProductionBasis | None = None,
    production_buffs: Sequence[ResourceProductionBuffWindow] | None = None,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> Dict[str, int]:
    return settle_resource_production_locked(
        manor,
        now=now,
        production_basis=production_basis,
        production_buffs=production_buffs,
        grain_template=grain_template,
        grain_template_resolved=grain_template_resolved,
    )


def activate_resource_production_boost_locked(
    manor: Manor,
    *,
    resource_type: str,
    bonus_percent: int,
    duration_hours: int,
    now: datetime | None = None,
) -> ManorResourceProductionBuff:
    """Settle existing production, then refresh one resource's timed bonus."""
    _require_atomic_block("activate_resource_production_boost_locked")
    if resource_type not in {ResourceType.GRAIN, ResourceType.SILVER}:
        raise AssertionError(f"invalid resource production boost type: {resource_type!r}")
    if isinstance(bonus_percent, bool) or not 0 < int(bonus_percent) <= 100:
        raise AssertionError(f"invalid resource production boost percent: {bonus_percent!r}")
    if isinstance(duration_hours, bool) or int(duration_hours) <= 0:
        raise AssertionError(f"invalid resource production boost duration: {duration_hours!r}")

    current_time = now or timezone.now()
    expires_at = current_time + timedelta(seconds=scale_duration(int(duration_hours) * 3600))
    settle_resource_production_locked(manor, now=current_time, note="限时资源产出加成生效前结算")
    buff, created = ManorResourceProductionBuff.objects.select_for_update().get_or_create(
        manor=manor,
        resource_type=resource_type,
        defaults={
            "bonus_percent": int(bonus_percent),
            "starts_at": current_time,
            "expires_at": expires_at,
        },
    )
    if not created:
        buff.bonus_percent = int(bonus_percent)
        buff.starts_at = current_time
        buff.expires_at = expires_at
        buff.save(update_fields=["bonus_percent", "starts_at", "expires_at", "updated_at"])
    return buff


def spend_resources_locked(
    manor: Manor,
    cost: Dict[str, int],
    note: str,
    reason: str = ResourceEvent.Reason.UPGRADE_COST,
    *,
    sync_production: bool = True,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> None:
    """
    消耗庄园资源（假设调用方已在 transaction.atomic 中完成所需的并发控制）。

    该函数不会创建新的事务块，也不会额外对 Manor 行加锁；适用于上层服务函数已经
    `select_for_update()` 锁定 manor 行的场景，避免重复锁与嵌套事务的冗余开销。
    """
    normalized_cost = _normalize_resource_mapping(cost, field_name="resource cost")
    if not normalized_cost:
        return
    _require_atomic_block("spend_resources_locked")
    if sync_production:
        _sync_resource_production_locked(
            manor,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )
    elif ResourceType.GRAIN in normalized_cost:
        _load_warehouse_grain_quantity_locked(
            manor,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )

    filters = {f"{key}__gte": value for key, value in normalized_cost.items()}
    updates = {key: F(key) - value for key, value in normalized_cost.items()}
    updated = Manor.objects.filter(pk=manor.pk, **filters).update(**updates)
    if not updated:
        _raise_insufficient_resource_error(manor, normalized_cost)

    for resource, amount in normalized_cost.items():
        setattr(manor, resource, int(getattr(manor, resource)) - amount)
    if normalized_cost.get(ResourceType.GRAIN, 0) > 0:
        _set_warehouse_grain_quantity_locked(
            manor,
            int(manor.grain),
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )
    negative = {key: -val for key, val in normalized_cost.items()}
    log_resource_gain(manor, negative, reason, note)


def grant_resources_locked(
    manor: Manor,
    rewards: Dict[str, int],
    note: str,
    reason: str = ResourceEvent.Reason.TASK_REWARD,
    *,
    sync_production: bool = True,
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """
    发放资源奖励给庄园（假设调用方已在 transaction.atomic 中持有 manor 行锁）。

    该函数不会创建新的事务块，也不会额外对 Manor 行加锁；适用于上层服务函数已经
    `select_for_update()` 锁定 manor 行的场景，避免重复锁与嵌套事务的冗余开销。

    Returns:
        (credited, overflow) - 实际入账资源和溢出资源字典
    """
    normalized_rewards = _normalize_resource_mapping(rewards, field_name="resource rewards")
    if not normalized_rewards:
        return {}, {}
    _require_atomic_block("grant_resources_locked")
    if sync_production:
        _sync_resource_production_locked(manor)
    elif ResourceType.GRAIN in normalized_rewards:
        _load_warehouse_grain_quantity_locked(manor)

    credited: Dict[str, int] = {}
    overflow: Dict[str, int] = {}

    for resource, amount in normalized_rewards.items():
        credit_result = _credit_resource(manor, resource, amount)
        if credit_result is None:
            continue

        added, overflowed = credit_result
        if added <= 0:
            overflow[resource] = amount
            continue

        credited[resource] = added
        if overflowed > 0:
            overflow[resource] = overflowed

    if credited:
        manor.save(update_fields=list(credited.keys()))
        if credited.get(ResourceType.GRAIN, 0) > 0:
            _set_warehouse_grain_quantity_locked(manor, int(manor.grain))
        log_resource_gain(manor, credited, reason, note)

    # 记录溢出情况便于调试
    if overflow:
        logger.debug(
            "资源溢出被丢弃: %s",
            overflow,
            extra={"manor_id": manor.id, "overflow": overflow},
        )

    return credited, overflow


def sync_resource_production(
    manor: Manor,
    *,
    persist: bool = True,
    refresh: bool = True,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
) -> ResourceProductionBasis | None:
    """
    同步庄园资源产出，根据离线时间计算并发放资源。

    `persist=True` 时会在锁内落库并默认刷新传入对象。
    当调用方不会继续使用传入对象时，可传入 `refresh=False` 避免一次无用回读。
    `persist=False` 时仅将计算结果投影到传入对象本身，不写入数据库。
    批量调用方可传入已解析的粮食模板，避免每个庄园重复查询同一模板。

    Uses row-level locking to prevent concurrent race conditions that could
    lead to duplicate resource awards when persistence is enabled.

    Args:
        manor: 庄园对象；仅当 `refresh=True` 时会回读以反映最新状态
        persist: 是否持久化到数据库
        refresh: 持久化后是否回读传入的庄园对象
        grain_template: 可复用的粮食物品模板
        grain_template_resolved: 是否已完成粮食模板解析（包括解析为空）
    """
    now = timezone.now()
    if not persist:
        grain_quantity = _load_warehouse_grain_quantity_for_read(manor)
        # This compatibility API intentionally projects onto the caller's
        # instance. Keep that mutation local and explicit; generic preview
        # helpers remain read-only.
        manor.grain = grain_quantity
        setattr(manor, "warehouse_grain_quantity", grain_quantity)

    min_interval = getattr(settings, "RESOURCE_SYNC_MIN_INTERVAL_SECONDS", 0)
    elapsed_hint = (now - manor.resource_updated_at).total_seconds()
    if min_interval > 0:
        if elapsed_hint < min_interval:
            if persist:
                if refresh:
                    manor.refresh_from_db(fields=RESOURCE_FIELDS + ["resource_updated_at"])
                _clear_warehouse_grain_projection(manor)
            return None

    if not persist:
        production_basis = None
        if elapsed_hint > 0:
            production_basis = load_resource_production_basis(manor)
        projected_values, _produced, should_advance_timestamp = _build_production_snapshot(
            manor,
            now=now,
            production_basis=production_basis,
            resource_fields=(ResourceType.SILVER, ResourceType.GRAIN),
            current_resources={
                ResourceType.SILVER: _require_resource_amount(manor.silver),
                ResourceType.GRAIN: grain_quantity,
            },
        )
        if should_advance_timestamp:
            _apply_resource_projection(manor, projected_values, now=now)
        return production_basis

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        _sync_resource_production_locked(
            locked_manor,
            now=now,
            production_basis=None,
            grain_template=grain_template,
            grain_template_resolved=grain_template_resolved,
        )

    if refresh:
        manor.refresh_from_db(
            fields=RESOURCE_FIELDS
            + [
                "resource_updated_at",
                "bank_silver_upkeep_remainder",
                "silver_deficit_seconds",
                "grain_deficit_seconds",
            ]
        )
    _clear_warehouse_grain_projection(manor)
    return None


def sync_resource_production_batch(
    manor_ids: Sequence[int],
    *,
    grain_template: ItemTemplate | None = None,
    grain_template_resolved: bool = False,
    now: datetime | None = None,
    min_interval_seconds: int | None = None,
) -> int:
    """在一个受控分块事务内结算多个庄园的资源产出。

    调用方只提供候选庄园 ID；锁、生产基准读取和逐庄园账本写入均由资源服务
    负责。生产基准在庄园行锁建立后批量读取，避免每个庄园重复读取建筑、科技、
    门客和兵力统计，同时保留 ``Manor`` 行锁防止重复发放资源。返回本次实际
    进入锁内结算的庄园数量。
    """
    normalized_ids = tuple(dict.fromkeys(int(manor_id) for manor_id in manor_ids))
    if not normalized_ids:
        return 0

    current_time = now or timezone.now()
    configured_min_interval = (
        getattr(settings, "RESOURCE_SYNC_MIN_INTERVAL_SECONDS", 0)
        if min_interval_seconds is None
        else min_interval_seconds
    )
    min_interval = max(0, int(configured_min_interval))
    eligible_before = current_time - timedelta(seconds=min_interval)
    with transaction.atomic():
        eligible_queryset = Manor.objects.filter(pk__in=normalized_ids)
        if min_interval > 0:
            eligible_queryset = eligible_queryset.filter(resource_updated_at__lte=eligible_before)
        locked_manors = list(
            eligible_queryset.select_for_update(skip_locked=True).order_by("resource_updated_at", "id")
        )
        if not locked_manors:
            return 0

        if not grain_template_resolved:
            grain_template = ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).only("id", "key").first()
            grain_template_resolved = True

        production_bases = load_resource_production_bases(locked_manors)
        production_buffs = load_resource_production_buff_windows([int(manor.pk) for manor in locked_manors])
        processed = 0
        for manor in locked_manors:
            production_basis = production_bases.get(int(manor.pk))
            if production_basis is None:
                raise RuntimeError(f"missing resource production basis for manor_id={manor.pk}")
            _sync_resource_production_locked(
                manor,
                now=current_time,
                production_basis=production_basis,
                production_buffs=production_buffs.get(int(manor.pk), ()),
                grain_template=grain_template,
                grain_template_resolved=grain_template_resolved,
            )
            processed += 1

        return processed


def project_resource_production_for_read(manor: Manor) -> ResourceProductionBasis | None:
    """
    在读路径中投影庄园资源状态。

    这是页面读取入口应使用的显式接口，避免调用方直接依赖
    `sync_resource_production(..., persist=False)` 的实现细节。
    """
    return sync_resource_production(manor, persist=False)


def log_resource_gain(manor: Manor, payload: Dict[str, int], reason: str, note: str = "") -> None:
    """
    记录资源变化日志。

    Args:
        manor: 庄园对象
        payload: 资源变化字典 {resource_type: delta}
        reason: 变化原因
        note: 备注信息
    """
    normalized_payload = _normalize_resource_mapping(payload, field_name="resource event payload", allow_negative=True)
    events = [
        ResourceEvent(manor=manor, resource_type=resource, delta=delta, reason=reason, note=note)
        for resource, delta in normalized_payload.items()
        if delta
    ]
    if events:
        ResourceEvent.objects.bulk_create(events)


def spend_resources(
    manor: Manor,
    cost: Dict[str, int],
    note: str,
    reason: str = ResourceEvent.Reason.UPGRADE_COST,
) -> None:
    """
    消耗庄园资源。

    Args:
        manor: 庄园对象
        cost: 资源消耗字典 {resource_type: amount}
        note: 消耗说明
        reason: 消耗原因

    Raises:
        InsufficientResourceError: 资源不足时抛出
    """
    normalized_cost = _normalize_resource_mapping(cost, field_name="resource cost")
    if not normalized_cost:
        return

    with transaction.atomic():
        # 安全修复：正确获取锁定后的 manor 对象并传递给 spend_resources_locked
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        spend_resources_locked(locked_manor, normalized_cost, note=note, reason=reason)

    # 刷新原始 manor 对象以反映最新状态
    manor.refresh_from_db(fields=RESOURCE_FIELDS + ["resource_updated_at"])
    _clear_warehouse_grain_projection(manor)


def grant_resources(
    manor: Manor,
    rewards: Dict[str, int],
    note: str,
    reason: str = ResourceEvent.Reason.TASK_REWARD,
    *,
    sync_production: bool = True,
) -> Dict[str, int]:
    """
    发放资源奖励给庄园。

    Uses row-level locking to ensure thread-safe updates and respects
    storage capacity limits. Rewards beyond capacity are ignored.

    Args:
        manor: 庄园对象
        rewards: 资源奖励字典 {resource_type: amount}
        note: 奖励说明
        reason: 奖励原因

    Returns:
        实际入账资源字典 {resource_type: credited_amount}
    """
    normalized_rewards = _normalize_resource_mapping(rewards, field_name="resource rewards")
    if not normalized_rewards:
        return {}

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        # 修复：正确解构 grant_resources_locked 的返回值
        credited, _overflow = grant_resources_locked(
            locked_manor,
            normalized_rewards,
            note=note,
            reason=reason,
            sync_production=sync_production,
        )

    manor.refresh_from_db(fields=RESOURCE_FIELDS + ["resource_updated_at"])
    _clear_warehouse_grain_projection(manor)
    return credited
