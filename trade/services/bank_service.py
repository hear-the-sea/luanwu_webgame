"""
钱庄服务

动态汇率机制：
  实时汇率 = 基准价 × 总量系数 × 累进系数

  - 总量系数：基于活跃玩家的金条总量，金条越多价格越高（通胀控制）
  - 累进系数：基于当日个人已兑换数量，越买越贵（软限制）
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from django.core.cache import cache
from django.db import ProgrammingError, transaction
from django.db.models import Sum
from django.utils import timezone

from core.exceptions import InsufficientResourceError, ItemNotFoundError, TradeValidationError
from core.utils import safe_int
from core.utils.cache_lock import release_cache_key_if_owner
from core.utils.cache_resilience import (
    best_effort_cache_add,
    best_effort_cache_delete,
    best_effort_cache_get,
    best_effort_cache_set,
    strict_cache_add,
    strict_cache_get,
)
from core.utils.db_locks import self_lock_targets
from core.utils.infrastructure import (
    CACHE_INFRASTRUCTURE_EXCEPTIONS,
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from gameplay.models import InventoryItem, Manor, ResourceEvent
from gameplay.services.inventory.core import add_item_to_inventory_locked
from gameplay.services.resources import spend_resources_locked
from trade.models import GoldBarExchangeLog, MarketListing

# Pure pricing constants and math functions extracted to bank_pricing.
from .bank_pricing import (  # noqa: F401
    ACTIVE_DAYS_THRESHOLD,
    DEGRADED_PRICING_SOURCES,
    GOLD_BAR_BASE_PRICE,
    GOLD_BAR_FEE_RATE,
    GOLD_BAR_ITEM_KEY,
    GOLD_BAR_MAX_PRICE,
    GOLD_BAR_MIN_PRICE,
    GOLD_BAR_PROGRESSIVE_FACTOR,
    GOLD_BAR_SUPPLY_FACTOR,
    GOLD_BAR_TARGET_SUPPLY,
    SUPPLY_CACHE_KEY,
    SUPPLY_CACHE_TTL,
    SUPPLY_STALE_CACHE_KEY,
    SUPPLY_STALE_CACHE_TTL,
    GoldBarPricingUnavailableError,
    _calculate_supply_factor_from_supply,
    _normalize_positive_quantity,
    calculate_progressive_factor,
)

logger = logging.getLogger(__name__)

BANK_INFRASTRUCTURE_EXCEPTIONS = CACHE_INFRASTRUCTURE_EXCEPTIONS
BANK_QUERY_INFRASTRUCTURE_EXCEPTIONS = DATABASE_INFRASTRUCTURE_EXCEPTIONS
BANK_CACHE_COMPONENT = "bank_cache"
STRICT_SUPPLY_LOCK_WAIT_SECONDS = 2.0
STRICT_SUPPLY_LOCK_POLL_INTERVAL_SECONDS = 0.05
BANK_RATE_DISPLAY_EXCEPTIONS: InfrastructureExceptions = (ProgrammingError,) + combine_infrastructure_exceptions(
    GoldBarPricingUnavailableError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


def _safe_cache_get(key: str, default: Any = None) -> Any:
    return best_effort_cache_get(
        cache,
        key,
        default,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
    )


def _safe_cache_set(key: str, value: Any, timeout: int) -> None:
    best_effort_cache_set(
        cache,
        key,
        value,
        timeout,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
    )


def _safe_cache_add(key: str, value: Any, timeout: int) -> bool:
    return best_effort_cache_add(
        cache,
        key,
        value,
        timeout,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
    )


def _safe_cache_delete(key: str) -> None:
    best_effort_cache_delete(
        cache,
        key,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
    )


def _strict_cache_get(key: str, default: Any = None) -> Any:
    return strict_cache_get(
        cache,
        key,
        default,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
        unavailable_error_factory=GoldBarPricingUnavailableError,
    )


def _strict_cache_add(key: str, value: Any, timeout: int) -> bool:
    return strict_cache_add(
        cache,
        key,
        value,
        timeout,
        logger=logger,
        component=BANK_CACHE_COMPONENT,
        infrastructure_exceptions=BANK_INFRASTRUCTURE_EXCEPTIONS,
        unavailable_error_factory=GoldBarPricingUnavailableError,
    )


def _release_cache_lock_if_owner(lock_key: str, lock_token: str) -> None:
    release_cache_key_if_owner(
        lock_key,
        lock_token=lock_token,
        logger=logger,
        log_context="gold supply cache lock release",
    )


def _normalize_supply_value(raw_value: Any, *, source: str, fail_closed: bool) -> int:
    try:
        return max(0, int(raw_value))
    except (TypeError, ValueError) as exc:
        logger.warning("Invalid gold supply value from %s: %r", source, raw_value, exc_info=True)
        if fail_closed:
            raise GoldBarPricingUnavailableError() from exc
        return GOLD_BAR_TARGET_SUPPLY


def _wait_for_supply_cache_or_lock(
    *,
    cache_get: Callable[[str], Any],
    cache_add: Callable[[str, Any, int], bool],
    lock_key: str,
    lock_token: str,
) -> tuple[Any, bool]:
    """严格模式下短暂轮询等待金条供给缓存回填或锁释放，避免并发缓存失效时立即拒单。"""
    wait_seconds = max(0.0, float(STRICT_SUPPLY_LOCK_WAIT_SECONDS))
    poll_interval = max(0.0, float(STRICT_SUPPLY_LOCK_POLL_INTERVAL_SECONDS))
    deadline = time.monotonic() + wait_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, False
        if poll_interval > 0:
            time.sleep(min(poll_interval, remaining))
        cached = cache_get(SUPPLY_CACHE_KEY)
        if cached is not None:
            return cached, False
        if cache_add(lock_key, lock_token, 10):
            return None, True


def _query_effective_gold_supply() -> int:
    """汇总有效流通金条：活跃玩家库存 + 交易行在售托管 + 活跃帮会仓库。"""
    from guilds.models import GuildWarehouse

    cutoff = timezone.now() - timedelta(days=ACTIVE_DAYS_THRESHOLD)
    inventory_total = max(
        0,
        safe_int(
            InventoryItem.objects.filter(
                template__key=GOLD_BAR_ITEM_KEY,
                manor__user__last_login__gte=cutoff,
            ).aggregate(total=Sum("quantity"))["total"],
            0,
        ),
    )
    escrowed_market_total = max(
        0,
        safe_int(
            MarketListing.objects.filter(
                status=MarketListing.Status.ACTIVE,
                item_template__key=GOLD_BAR_ITEM_KEY,
            ).aggregate(total=Sum("quantity"))["total"],
            0,
        ),
    )
    guild_warehouse_total = max(
        0,
        safe_int(
            GuildWarehouse.objects.filter(
                guild__is_active=True,
                item_key=GOLD_BAR_ITEM_KEY,
            ).aggregate(
                total=Sum("quantity")
            )["total"],
            0,
        ),
    )
    return inventory_total + escrowed_market_total + guild_warehouse_total


def get_effective_gold_supply_data(*, fail_closed: bool = False) -> tuple[int, str]:
    cache_get = _strict_cache_get if fail_closed else _safe_cache_get
    cache_add = _strict_cache_add if fail_closed else _safe_cache_add

    cached = cache_get(SUPPLY_CACHE_KEY)
    if cached is not None:
        return _normalize_supply_value(cached, source="cache", fail_closed=fail_closed), "cache"

    lock_key = f"{SUPPLY_CACHE_KEY}:lock"
    lock_token = uuid.uuid4().hex
    lock_acquired = cache_add(lock_key, lock_token, 10)

    if not lock_acquired and fail_closed:
        waited_cached, lock_acquired = _wait_for_supply_cache_or_lock(
            cache_get=cache_get,
            cache_add=cache_add,
            lock_key=lock_key,
            lock_token=lock_token,
        )
        if waited_cached is not None:
            return _normalize_supply_value(waited_cached, source="cache", fail_closed=True), "cache"

    if not lock_acquired:
        stale = cache_get(SUPPLY_STALE_CACHE_KEY)
        if stale is not None:
            stale_value = _normalize_supply_value(stale, source="stale_cache", fail_closed=fail_closed)
            if fail_closed:
                logger.error("Gold supply strict path rejected stale cache pricing")
                raise GoldBarPricingUnavailableError()
            logger.info("Gold supply cache miss, using stale cache value: %d", stale_value)
            return stale_value, "stale_cache"
        if fail_closed:
            logger.error("Gold supply strict path rejected default pricing fallback")
            raise GoldBarPricingUnavailableError()
        logger.warning("Gold supply cache miss and no stale cache, using default")
        return GOLD_BAR_TARGET_SUPPLY, "default"

    try:
        total = _query_effective_gold_supply()
        _safe_cache_set(SUPPLY_CACHE_KEY, total, SUPPLY_CACHE_TTL)
        _safe_cache_set(SUPPLY_STALE_CACHE_KEY, total, SUPPLY_STALE_CACHE_TTL)
        return total, "db"
    except BANK_QUERY_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning(
            "Failed to query gold supply: %s",
            exc,
            exc_info=True,
            extra={"degraded": True, "component": "bank_gold_supply"},
        )
        if fail_closed:
            raise GoldBarPricingUnavailableError() from exc
        stale = _safe_cache_get(SUPPLY_STALE_CACHE_KEY)
        if stale is not None:
            return _normalize_supply_value(stale, source="stale_cache", fail_closed=False), "stale_cache"
        return GOLD_BAR_TARGET_SUPPLY, "default"
    finally:
        _release_cache_lock_if_owner(lock_key, lock_token)


_get_effective_gold_supply_data = get_effective_gold_supply_data


def get_effective_gold_supply(*, fail_closed: bool = False) -> int:
    return get_effective_gold_supply_data(fail_closed=fail_closed)[0]


def get_today_exchange_count(manor: Manor) -> int:
    """获取今日已兑换金条数量"""
    today = timezone.localdate(timezone.now())
    count = GoldBarExchangeLog.objects.filter(manor=manor, exchange_date=today).aggregate(total=Sum("quantity"))[
        "total"
    ]
    return max(0, safe_int(count, 0))


# ============ 动态汇率计算 ============


def calculate_supply_factor(*, fail_closed: bool = False) -> float:
    """
    计算总量系数

    基于活跃玩家的金条总量，使用对数函数平滑调节：
    - 金条总量 < 基准量：系数 < 1（价格降低，鼓励兑换）
    - 金条总量 > 基准量：系数 > 1（价格上涨，抑制兑换）

    Returns:
        float: 总量系数，范围 0.85 ~ 1.40
    """
    total_supply = get_effective_gold_supply(fail_closed=fail_closed) if fail_closed else get_effective_gold_supply()
    return _calculate_supply_factor_from_supply(total_supply)


def calculate_dynamic_rate(
    manor: Manor,
    *,
    supply_factor: float | None = None,
    today_count: int | None = None,
    fail_closed: bool = False,
) -> int:
    """
    计算当前动态汇率

    公式：实时汇率 = 基准价 × 总量系数 × 累进系数
    """
    if supply_factor is None:
        supply_factor = calculate_supply_factor(fail_closed=fail_closed) if fail_closed else calculate_supply_factor()
    resolved_today_count = get_today_exchange_count(manor) if today_count is None else today_count
    progressive_factor = calculate_progressive_factor(resolved_today_count)

    rate = int(GOLD_BAR_BASE_PRICE * supply_factor * progressive_factor)
    return max(GOLD_BAR_MIN_PRICE, min(GOLD_BAR_MAX_PRICE, rate))


def calculate_next_rate(
    manor: Manor,
    *,
    supply_factor: float | None = None,
    today_count: int | None = None,
    fail_closed: bool = False,
) -> int:
    """计算下一根金条的汇率（用于显示）。"""
    if supply_factor is None:
        supply_factor = calculate_supply_factor(fail_closed=fail_closed) if fail_closed else calculate_supply_factor()
    resolved_today_count = get_today_exchange_count(manor) if today_count is None else today_count
    progressive_factor = calculate_progressive_factor(resolved_today_count + 1)

    rate = int(GOLD_BAR_BASE_PRICE * supply_factor * progressive_factor)
    return max(GOLD_BAR_MIN_PRICE, min(GOLD_BAR_MAX_PRICE, rate))


def calculate_gold_bar_cost(
    manor: Manor,
    quantity: int,
    *,
    supply_factor: float | None = None,
    today_count: int | None = None,
    fail_closed: bool = False,
) -> dict[str, Any]:
    """
    计算兑换金条所需银两（含手续费）

    针对累进系数封顶（12根）后的计算进行数学优化，即使购买 10000 根也能瞬间完成。
    """
    quantity = _normalize_positive_quantity(quantity)
    if supply_factor is None:
        supply_factor = calculate_supply_factor(fail_closed=fail_closed) if fail_closed else calculate_supply_factor()
    resolved_today_count = max(
        0,
        safe_int(get_today_exchange_count(manor) if today_count is None else today_count, 0),
    )

    base_cost = 0
    rate_details: list[int] = []

    calculated_count = 0
    current_idx = 0

    while calculated_count < quantity:
        current_count = resolved_today_count + current_idx
        if current_count >= 12:
            break

        progressive_factor = calculate_progressive_factor(current_count)
        rate = int(GOLD_BAR_BASE_PRICE * supply_factor * progressive_factor)
        rate = max(GOLD_BAR_MIN_PRICE, min(GOLD_BAR_MAX_PRICE, rate))

        base_cost += rate
        if len(rate_details) < 10:
            rate_details.append(rate)

        calculated_count += 1
        current_idx += 1

    remaining = quantity - calculated_count
    if remaining > 0:
        capped_factor = 1.60
        capped_rate = int(GOLD_BAR_BASE_PRICE * supply_factor * capped_factor)
        capped_rate = max(GOLD_BAR_MIN_PRICE, min(GOLD_BAR_MAX_PRICE, capped_rate))

        base_cost += capped_rate * remaining

        if len(rate_details) < 10:
            rate_details.append(capped_rate)

    fee = int(base_cost * GOLD_BAR_FEE_RATE)
    total_cost = base_cost + fee

    return {
        "base_cost": base_cost,
        "fee": fee,
        "total_cost": total_cost,
        "rate_details": rate_details,
        "avg_rate": base_cost // quantity if quantity > 0 else 0,
    }


_DEFAULT_CALCULATE_DYNAMIC_RATE = calculate_dynamic_rate
_DEFAULT_CALCULATE_NEXT_RATE = calculate_next_rate
_DEFAULT_CALCULATE_GOLD_BAR_COST = calculate_gold_bar_cost


# ============ 兑换流程与展示聚合 ============


def _resolve_pricing_status(pricing_source: str) -> tuple[bool, str]:
    if pricing_source == "stale_cache":
        return True, "钱庄牌价暂未更新，当前显示为参考价，已暂时关闭兑换。"
    if pricing_source == "default":
        return True, "钱庄汇率数据暂时不可用，已暂时关闭兑换。"
    return False, ""


def _grant_gold_bars_locked(manor: Manor, quantity: int) -> None:
    try:
        add_item_to_inventory_locked(manor, GOLD_BAR_ITEM_KEY, quantity)
    except ItemNotFoundError as exc:
        raise TradeValidationError("金条数据异常，暂无法兑换，请稍后再试。") from exc


def _spend_exchange_cost_locked(manor: Manor, quantity: int, cost_info: dict[str, Any]) -> int:
    total_cost = int(cost_info["total_cost"])
    try:
        spend_resources_locked(
            manor,
            {"silver": total_cost},
            note=f"兑换金条 ×{quantity}",
            reason=ResourceEvent.Reason.BANK_EXCHANGE,
        )
    except InsufficientResourceError as exc:
        raise TradeValidationError(
            f"银两不足，需要 {total_cost:,} 银两（基础 {cost_info['base_cost']:,} + 手续费 {cost_info['fee']:,}）"
        ) from exc
    return total_cost


def _record_gold_bar_exchange_locked(manor: Manor, quantity: int, total_cost: int) -> None:
    GoldBarExchangeLog.objects.create(
        manor=manor,
        quantity=quantity,
        silver_cost=total_cost,
        exchange_date=timezone.localdate(),
    )


def _build_exchange_result(manor: Manor, quantity: int, cost_info: dict[str, Any]) -> dict[str, Any]:
    # 兑换已经完成，展示汇率不可用不能把成功扣费误报为交易失败。
    try:
        # 隔离可选查询的数据库错误，兼容调用方仍处于外层事务的场景。
        with transaction.atomic():
            next_rate: int | None = calculate_next_rate(manor, fail_closed=True)
    except BANK_RATE_DISPLAY_EXCEPTIONS:
        logger.warning("Bank exchange completed but next rate is unavailable: manor_id=%s", manor.pk, exc_info=True)
        next_rate = None

    return {
        "quantity": quantity,
        "total_cost": cost_info["total_cost"],
        "base_cost": cost_info["base_cost"],
        "fee": cost_info["fee"],
        "avg_rate": cost_info["avg_rate"],
        "rate_details": cost_info["rate_details"],
        "next_rate": next_rate,
    }


def _resolve_bank_low_tier_status(
    manor: Manor,
    *,
    today_count: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """计算庄园在钱庄低档金条兑换保护下的限制状态与剩余额度。"""
    from trade.services.market_service import get_bank_low_tier_rules

    rules = get_bank_low_tier_rules()
    daily_limit = max(0, int(rules.get("daily_limit", 0) or 0))
    min_prestige = max(0, int(rules.get("min_prestige", 0) or 0))
    min_age_days = max(0, int(rules.get("min_account_age_days", 0) or 0))
    used_today = get_today_exchange_count(manor) if today_count is None else max(0, int(today_count))
    if daily_limit <= 0:
        return {
            "is_restricted": False,
            "daily_limit": 0,
            "remaining_limit": None,
            "min_prestige": min_prestige,
            "min_account_age_days": min_age_days,
        }

    current_time = now or timezone.now()
    manor_prestige = max(0, int(getattr(manor, "prestige", 0) or 0))
    user_obj = getattr(manor, "user", None)
    joined_at = getattr(user_obj, "date_joined", None) if user_obj is not None else None
    meets_age = min_age_days <= 0
    if not meets_age and joined_at is not None:
        if timezone.is_naive(joined_at):
            joined_at = timezone.make_aware(joined_at, timezone.get_current_timezone())
        meets_age = (current_time - joined_at).total_seconds() >= min_age_days * 86400

    is_restricted = not (manor_prestige >= min_prestige and meets_age)
    return {
        "is_restricted": is_restricted,
        "daily_limit": daily_limit,
        "remaining_limit": max(0, daily_limit - used_today) if is_restricted else None,
        "min_prestige": min_prestige,
        "min_account_age_days": min_age_days,
    }


def _validate_bank_low_tier_daily_limit_locked(
    manor_locked: Manor,
    quantity: int,
    *,
    now: datetime | None = None,
) -> None:
    """对未达到进阶声望或账龄门槛的庄园限制每日低价金条兑换数量，防止小号套利 1.0x 起始价。"""
    today_count = get_today_exchange_count(manor_locked)
    status = _resolve_bank_low_tier_status(manor_locked, today_count=today_count, now=now)
    if not status["is_restricted"]:
        return
    daily_limit = int(status["daily_limit"])
    if today_count + quantity > daily_limit:
        raise TradeValidationError(
            f"当前账号需声望达到 {status['min_prestige']} 且注册满 {status['min_account_age_days']} 天"
            f"后，每日兑换数量不再受限（当前每日限额 {daily_limit} 根，今日已兑换 {today_count} 根）"
        )


def exchange_gold_bar(manor: Manor, quantity: int) -> dict[str, Any]:
    """
    兑换金条（动态汇率版本）

    安全保障：
    - 在进入 Manor 行锁前预取供给系数，减少锁持有时间
    - 在 transaction.atomic() 内锁定 Manor 行完成个人累进计价与扣款，防止并发低价买入
    - 供给缓存失效推迟到 transaction.on_commit 执行
    """
    quantity = _normalize_positive_quantity(quantity)
    prefetched_supply_factor: float | None = None
    if calculate_gold_bar_cost is _DEFAULT_CALCULATE_GOLD_BAR_COST:
        prefetched_supply_factor = calculate_supply_factor(fail_closed=True)

    with transaction.atomic():
        manor_locked = Manor.objects.select_for_update(of=self_lock_targets()).select_related("user").get(pk=manor.pk)
        _validate_bank_low_tier_daily_limit_locked(manor_locked, quantity)
        if prefetched_supply_factor is not None:
            cost_info = calculate_gold_bar_cost(
                manor_locked,
                quantity,
                supply_factor=prefetched_supply_factor,
                fail_closed=True,
            )
        else:
            cost_info = calculate_gold_bar_cost(manor_locked, quantity, fail_closed=True)
        total_cost = _spend_exchange_cost_locked(manor_locked, quantity, cost_info)
        _grant_gold_bars_locked(manor_locked, quantity)
        _record_gold_bar_exchange_locked(manor_locked, quantity, total_cost)
        transaction.on_commit(lambda: _safe_cache_delete(SUPPLY_CACHE_KEY))

    return _build_exchange_result(manor, quantity, cost_info)


def get_bank_info(manor: Manor) -> dict[str, Any]:
    """获取钱庄信息（动态汇率版本）。"""
    effective_supply, pricing_source = _get_effective_gold_supply_data()
    pricing_degraded, pricing_status_message = _resolve_pricing_status(pricing_source)

    today_count = get_today_exchange_count(manor)
    supply_factor = _calculate_supply_factor_from_supply(effective_supply)
    current_rate = (
        calculate_dynamic_rate(manor, supply_factor=supply_factor, today_count=today_count)
        if calculate_dynamic_rate is _DEFAULT_CALCULATE_DYNAMIC_RATE
        else calculate_dynamic_rate(manor, supply_factor=supply_factor)
    )
    next_rate = (
        calculate_next_rate(manor, supply_factor=supply_factor, today_count=today_count)
        if calculate_next_rate is _DEFAULT_CALCULATE_NEXT_RATE
        else calculate_next_rate(manor, supply_factor=supply_factor)
    )
    progressive_factor = calculate_progressive_factor(today_count)
    cost_info = (
        calculate_gold_bar_cost(manor, 1, supply_factor=supply_factor, today_count=today_count)
        if calculate_gold_bar_cost is _DEFAULT_CALCULATE_GOLD_BAR_COST
        else calculate_gold_bar_cost(manor, 1, supply_factor=supply_factor)
    )

    low_tier_limit = _resolve_bank_low_tier_status(manor, today_count=today_count)
    return {
        "gold_bar_base_price": GOLD_BAR_BASE_PRICE,
        "gold_bar_fee_rate": float(GOLD_BAR_FEE_RATE) * 100,
        "gold_bar_min_price": GOLD_BAR_MIN_PRICE,
        "gold_bar_max_price": GOLD_BAR_MAX_PRICE,
        "current_rate": current_rate,
        "next_rate": next_rate,
        "total_cost_per_bar": cost_info["total_cost"],
        "supply_factor": round(supply_factor, 3),
        "progressive_factor": round(progressive_factor, 3),
        "effective_supply": effective_supply,
        "pricing_source": pricing_source,
        "pricing_degraded": pricing_degraded,
        "pricing_status_message": pricing_status_message,
        "exchange_available": not pricing_degraded,
        "today_count": today_count,
        "manor_silver": manor.silver,
        "low_tier_limit": low_tier_limit,
    }
