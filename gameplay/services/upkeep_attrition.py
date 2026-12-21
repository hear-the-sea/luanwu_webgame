"""钱庄护院银两保管费精确扣减与银两/粮食欠费逐批裁减护院服务。"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar

from django.db.models import Sum
from django.db.models.functions import Coalesce

from core.utils.db_locks import self_lock_targets

from ..models import Manor, Message, PlayerTroop, TroopBankStorage
from ..utils.resource_calculator import (
    BANK_TROOP_SILVER_COST_PER_DAY,
    GUEST_GRAIN_COST_PER_HOUR,
    RETAINER_GRAIN_COST_PER_HOUR,
    SECONDS_PER_DAY,
    TROOP_GRAIN_COST_PER_HOUR,
    UPKEEP_ATTRITION_BATCH_RATIO,
    UPKEEP_ATTRITION_INTERVAL_SECONDS,
)

logger = logging.getLogger(__name__)

TroopRowT = TypeVar("TroopRowT", PlayerTroop, TroopBankStorage)


@dataclass(frozen=True, slots=True)
class TroopRowCandidate:
    row: PlayerTroop | TroopBankStorage
    key: str
    name: str
    count: int
    tier: tuple[int, int]
    priority: int


@dataclass(frozen=True, slots=True)
class TroopAttritionRecord:
    key: str
    name: str
    dismissed: int


def compute_silver_settlement_with_bank_upkeep(
    *,
    building_silver_produced: float,
    bank_troop_count: int,
    scaled_elapsed_seconds: float,
    previous_remainder: int,
) -> tuple[int, int]:
    """计算含钱庄护院银两保管费（10 银两/名/天）的净银两增量与余数。

    - 无钱庄护院时保持原有 `int(building_silver_produced)` 行为并清零余数。
    - 有钱庄护院时使用 1/86400 银两整数单位累计净欠额，避免短周期（如 1 分钟）
      轮询把 10/24 银两/小时的小数扣费截断归零；净产出非负时不会因截断误扣。
    """
    normalized_bank = max(0, int(bank_troop_count))
    if normalized_bank <= 0:
        return int(building_silver_produced), 0

    prev_rem = max(0, int(previous_remainder))
    upkeep_units = int(round(normalized_bank * BANK_TROOP_SILVER_COST_PER_DAY * scaled_elapsed_seconds))
    net_silver = building_silver_produced - (upkeep_units / SECONDS_PER_DAY)
    if net_silver >= 0.0:
        adjusted = net_silver - (prev_rem / SECONDS_PER_DAY)
        if adjusted >= 0.0:
            return int(adjusted), 0
        debt_units = int(round(-adjusted * SECONDS_PER_DAY))
        whole_deduct, next_rem = divmod(debt_units, SECONDS_PER_DAY)
        return -whole_deduct, next_rem

    debt_units = prev_rem + int(round(-net_silver * SECONDS_PER_DAY))
    whole_deduct, next_rem = divmod(debt_units, SECONDS_PER_DAY)
    return -whole_deduct, next_rem


def calculate_unpaid_bank_troops_for_silver(
    *,
    bank_troop_count: int,
    silver_production_per_hour: float,
) -> int:
    """计算当前产银速率下，钱庄护院中无法覆盖保管费的未付清名额。"""
    bank_count = max(0, int(bank_troop_count))
    if bank_count <= 0:
        return 0
    affordable = math.floor(max(0.0, float(silver_production_per_hour)) * 24.0 / BANK_TROOP_SILVER_COST_PER_DAY)
    return max(0, bank_count - affordable)


def calculate_unpaid_troops_for_grain(
    *,
    manor_troop_count: int,
    bank_troop_count: int,
    guest_count: int,
    retainer_count: int,
    grain_production_per_hour: float,
) -> int:
    """计算当前产粮速率扣除门客与家丁耗粮后，护院中未付清的名额（不裁门客与家丁）。"""
    total_troops = max(0, int(manor_troop_count)) + max(0, int(bank_troop_count))
    if total_troops <= 0:
        return 0
    fixed_cost = (
        max(0, int(guest_count)) * GUEST_GRAIN_COST_PER_HOUR
        + max(0, int(retainer_count)) * RETAINER_GRAIN_COST_PER_HOUR
    )
    available_for_troops = max(0.0, float(grain_production_per_hour) - fixed_cost)
    affordable = math.floor(available_for_troops / TROOP_GRAIN_COST_PER_HOUR)
    return max(0, total_troops - affordable)


def advance_deficit_clock(
    *,
    previous_deficit_seconds: int,
    current_balance: int,
    new_balance: int,
    net_rate_per_hour: float,
    scaled_elapsed_seconds: float,
    unpaid_troops: int,
) -> tuple[int, int]:
    """推进单类资源的欠费时钟，返回 ``(触发批次数, 结转欠费秒数)``。"""
    if new_balance > 0 or net_rate_per_hour >= 0.0 or unpaid_troops <= 0:
        return 0, 0

    if current_balance <= 0:
        deficit_added = max(0, int(round(scaled_elapsed_seconds)))
    else:
        seconds_to_zero = (float(current_balance) / (-net_rate_per_hour)) * 3600.0
        deficit_added = max(0, int(round(scaled_elapsed_seconds - seconds_to_zero)))

    total_seconds = max(0, int(previous_deficit_seconds)) + deficit_added
    batches, remainder_seconds = divmod(total_seconds, UPKEEP_ATTRITION_INTERVAL_SECONDS)
    return batches, remainder_seconds


def calculate_batch_attrition_total(unpaid_count: int, batches: int) -> tuple[int, int, int]:
    """按每批裁减未付清名额 25%（向上取整，至少 1 名）迭代计算累计裁减人数。

    Returns:
        (total_loss, executed_batches, remaining_unpaid)
    """
    remaining = max(0, int(unpaid_count))
    total_loss = 0
    executed_batches = 0
    for _ in range(max(0, int(batches))):
        if remaining <= 0:
            break
        batch_loss = min(remaining, max(1, math.ceil(remaining * UPKEEP_ATTRITION_BATCH_RATIO)))
        total_loss += batch_loss
        remaining -= batch_loss
        executed_batches += 1
    return total_loss, executed_batches, remaining


def _resolve_troop_tier(troop_key: str) -> tuple[int, int]:
    """返回护院阶位排序键；值越小越先被裁减，帮会专属精骑排在普通兵种之后。"""
    from .recruitment.templates import get_recruit_config

    recruit = get_recruit_config(troop_key) or {}
    guild_tier = 1 if recruit.get("guild_only") else 0
    tech_level = max(0, int(recruit.get("tech_level", 0) or 0))
    return (guild_tier, tech_level)


def allocate_troop_attrition(
    candidates: list[TroopRowCandidate],
    total_loss: int,
) -> dict[str, int]:
    """按低阶优先、同阶最大余数法按人数比例分配裁减名额。"""
    remaining = min(max(0, int(total_loss)), sum(c.count for c in candidates))
    if remaining <= 0:
        return {}

    by_tier: dict[tuple[int, int], list[TroopRowCandidate]] = defaultdict(list)
    for candidate in candidates:
        if candidate.count > 0:
            by_tier[candidate.tier].append(candidate)

    losses: dict[str, int] = {}
    for tier in sorted(by_tier):
        if remaining <= 0:
            break
        tier_rows = sorted(by_tier[tier], key=lambda item: (item.priority, item.key))
        tier_total = sum(item.count for item in tier_rows)
        if remaining >= tier_total:
            for item in tier_rows:
                losses[item.key] = item.count
            remaining -= tier_total
            continue

        # 同阶按人数比例分配（最大余数法），保证严格守恒且结果确定。
        provisional: list[tuple[TroopRowCandidate, int, float]] = []
        allocated_sum = 0
        for item in tier_rows:
            exact = remaining * item.count / tier_total
            base = min(item.count, math.floor(exact))
            provisional.append((item, base, exact - base))
            allocated_sum += base

        leftover = remaining - allocated_sum
        if leftover > 0:
            ranked = sorted(
                range(len(provisional)),
                key=lambda idx: (
                    -provisional[idx][2],
                    -provisional[idx][0].count,
                    provisional[idx][0].priority,
                    provisional[idx][0].key,
                ),
            )
            for idx in ranked:
                if leftover <= 0:
                    break
                item, base, frac = provisional[idx]
                if base < item.count:
                    provisional[idx] = (item, base + 1, frac)
                    leftover -= 1

        for item, amount, _frac in provisional:
            if amount > 0:
                losses[item.key] = amount
        remaining = 0

    return losses


def _dismiss_from_troop_pool_locked(
    manor: Manor,
    model: type[TroopRowT],
    total_loss: int,
    *,
    now: datetime,
    delete_when_empty: bool,
) -> list[TroopAttritionRecord]:
    if total_loss <= 0:
        return []

    rows: list[TroopRowT] = list(
        model.objects.select_for_update(of=self_lock_targets())
        .filter(manor=manor, count__gt=0)
        .select_related("troop_template")
        .order_by("troop_template_id", "pk")
    )
    if not rows:
        return []

    candidates = [
        TroopRowCandidate(
            row=row,
            key=row.troop_template.key,
            name=row.troop_template.name,
            count=int(row.count),
            tier=_resolve_troop_tier(row.troop_template.key),
            priority=int(getattr(row.troop_template, "priority", 0) or 0),
        )
        for row in rows
    ]
    losses = allocate_troop_attrition(candidates, total_loss)
    if not losses:
        return []

    records: list[TroopAttritionRecord] = []
    to_update: list[TroopRowT] = []
    to_delete_ids: list[int] = []
    for row, candidate in zip(rows, candidates):
        dismissed = losses.get(candidate.key, 0)
        if dismissed <= 0:
            continue
        new_count = max(0, candidate.count - dismissed)
        if delete_when_empty and new_count <= 0:
            to_delete_ids.append(int(row.pk))
        else:
            row.count = new_count
            row.updated_at = now
            to_update.append(row)
        records.append(TroopAttritionRecord(key=candidate.key, name=candidate.name, dismissed=dismissed))

    if to_update:
        model.objects.bulk_update(to_update, ["count", "updated_at"])
    if to_delete_ids:
        model.objects.filter(pk__in=to_delete_ids).delete()

    return records


def _format_troop_lines(records: list[TroopAttritionRecord]) -> str:
    return "\n".join(f"- {record.name}：{record.dismissed} 名" for record in records)


def _send_silver_attrition_message(
    manor: Manor,
    *,
    batches: int,
    bank_records: list[TroopAttritionRecord],
) -> None:
    from .utils.messages import create_message
    from .virtual_player_core.selectors import is_bot_manor_id

    if is_bot_manor_id(manor.pk):
        return
    total = sum(record.dismissed for record in bank_records)
    if total <= 0:
        return
    body = (
        f"因庄园银两已归零且产银不足以支付钱庄护院保管费（{BANK_TROOP_SILVER_COST_PER_DAY}银两/名/天），"
        f"本次累计触发 {batches} 批欠费裁减（每 6 小时游戏内时间裁减未付清名额的 25%，向上取整且至少 1 名），"
        f"已按低阶优先原则从钱庄裁减护院共 {total} 名：\n"
        f"{_format_troop_lines(bank_records)}\n\n"
        "提示：请及时补充银两或从钱庄取出部分护院，以免继续产生裁减。"
    )
    create_message(
        manor=manor,
        kind=Message.Kind.SYSTEM,
        title="【钱庄】护院保管费不足裁减通知",
        body=body,
    )


def _send_grain_attrition_message(
    manor: Manor,
    *,
    batches: int,
    manor_records: list[TroopAttritionRecord],
    bank_records: list[TroopAttritionRecord],
) -> None:
    from .utils.messages import create_message
    from .virtual_player_core.selectors import is_bot_manor_id

    if is_bot_manor_id(manor.pk):
        return
    total = sum(record.dismissed for record in manor_records) + sum(record.dismissed for record in bank_records)
    if total <= 0:
        return
    sections: list[str] = []
    if manor_records:
        sections.append(f"庄园护院：\n{_format_troop_lines(manor_records)}")
    if bank_records:
        sections.append(f"钱庄护院：\n{_format_troop_lines(bank_records)}")
    details = "\n".join(sections)
    body = (
        f"因庄园粮食已归零且产粮扣除门客与家丁耗粮后不足以维持当前护院耗粮，"
        f"本次累计触发 {batches} 批缺粮裁减（每 6 小时游戏内时间裁减未付清名额的 25%，向上取整且至少 1 名），"
        f"已按「先庄园后钱庄、低阶优先」原则裁减护院共 {total} 名（本次不会裁减门客与家丁）：\n"
        f"{details}\n\n"
        "提示：请及时补充粮食或调整护院规模，以免继续产生裁减。"
    )
    create_message(
        manor=manor,
        kind=Message.Kind.SYSTEM,
        title="【庄园】粮食不足护院裁减通知",
        body=body,
    )


def _load_manor_personnel_counts(manor: Manor) -> tuple[int, int, int]:
    """在单庄园回退路径按需读取门客、庄园护院与家丁数量。"""
    from guests.models import Guest

    guest_count = int(Guest.objects.filter(manor=manor).count())
    manor_troop_count = int(
        PlayerTroop.objects.filter(manor=manor).aggregate(total=Coalesce(Sum("count"), 0)).get("total") or 0
    )
    retainer_count = max(0, int(getattr(manor, "retainer_count", 0) or 0))
    return guest_count, manor_troop_count, retainer_count


def apply_upkeep_deficit_attrition_locked(
    manor: Manor,
    *,
    now: datetime,
    scaled_elapsed_seconds: float,
    previous_silver: int,
    new_silver: int,
    previous_grain: int,
    new_grain: int,
    silver_net_rate_per_hour: float,
    grain_net_rate_per_hour: float,
    silver_production_per_hour_at_now: float,
    grain_production_per_hour_at_now: float,
    bank_troop_count: int,
    manor_troop_count: int | None = None,
    guest_count: int | None = None,
    retainer_count: int | None = None,
) -> tuple[int, int]:
    """在 Manor 锁内推进银两/粮食欠费时钟，触发满 6 小时的逐批裁减并发送邮件。

    Returns:
        (next_silver_deficit_seconds, next_grain_deficit_seconds)
    """
    current_bank_troops = max(0, int(bank_troop_count))

    # 1. 钱庄护院银两保管费欠费裁减（仅裁钱庄护院）
    unpaid_silver_troops = calculate_unpaid_bank_troops_for_silver(
        bank_troop_count=current_bank_troops,
        silver_production_per_hour=silver_production_per_hour_at_now,
    )
    silver_batches, next_silver_deficit = advance_deficit_clock(
        previous_deficit_seconds=int(getattr(manor, "silver_deficit_seconds", 0) or 0),
        current_balance=previous_silver,
        new_balance=new_silver,
        net_rate_per_hour=silver_net_rate_per_hour,
        scaled_elapsed_seconds=scaled_elapsed_seconds,
        unpaid_troops=unpaid_silver_troops,
    )
    if silver_batches > 0:
        silver_loss, executed_silver_batches, remaining_unpaid_silver = calculate_batch_attrition_total(
            unpaid_silver_troops,
            silver_batches,
        )
        if silver_loss > 0:
            bank_records = _dismiss_from_troop_pool_locked(
                manor,
                TroopBankStorage,
                silver_loss,
                now=now,
                delete_when_empty=True,
            )
            dismissed_bank = sum(record.dismissed for record in bank_records)
            current_bank_troops = max(0, current_bank_troops - dismissed_bank)
            if dismissed_bank > 0:
                _send_silver_attrition_message(
                    manor,
                    batches=executed_silver_batches,
                    bank_records=bank_records,
                )
        if remaining_unpaid_silver <= 0:
            next_silver_deficit = 0

    # 2. 护院耗粮欠费裁减（先裁庄园护院，不足再裁钱庄护院；不动门客与家丁）
    # 仅当粮食已归零且存在净缺口时才按需查询单庄园人数，避免健康庄园产生额外 SQL。
    if new_grain > 0 or grain_net_rate_per_hour >= 0.0:
        return next_silver_deficit, 0

    if manor_troop_count is None or guest_count is None or retainer_count is None:
        loaded_guests, loaded_manor_troops, loaded_retainers = _load_manor_personnel_counts(manor)
        resolved_guest_count = loaded_guests if guest_count is None else max(0, int(guest_count))
        resolved_manor_troops = loaded_manor_troops if manor_troop_count is None else max(0, int(manor_troop_count))
        resolved_retainer_count = loaded_retainers if retainer_count is None else max(0, int(retainer_count))
    else:
        resolved_guest_count = max(0, int(guest_count))
        resolved_manor_troops = max(0, int(manor_troop_count))
        resolved_retainer_count = max(0, int(retainer_count))

    unpaid_grain_troops = calculate_unpaid_troops_for_grain(
        manor_troop_count=resolved_manor_troops,
        bank_troop_count=current_bank_troops,
        guest_count=resolved_guest_count,
        retainer_count=resolved_retainer_count,
        grain_production_per_hour=grain_production_per_hour_at_now,
    )
    grain_batches, next_grain_deficit = advance_deficit_clock(
        previous_deficit_seconds=int(getattr(manor, "grain_deficit_seconds", 0) or 0),
        current_balance=previous_grain,
        new_balance=new_grain,
        net_rate_per_hour=grain_net_rate_per_hour,
        scaled_elapsed_seconds=scaled_elapsed_seconds,
        unpaid_troops=unpaid_grain_troops,
    )
    if grain_batches > 0:
        grain_loss, executed_grain_batches, remaining_unpaid_grain = calculate_batch_attrition_total(
            unpaid_grain_troops,
            grain_batches,
        )
        if grain_loss > 0:
            manor_records = _dismiss_from_troop_pool_locked(
                manor,
                PlayerTroop,
                grain_loss,
                now=now,
                delete_when_empty=False,
            )
            dismissed_manor = sum(record.dismissed for record in manor_records)
            remaining_grain_loss = max(0, grain_loss - dismissed_manor)
            grain_bank_records: list[TroopAttritionRecord] = []
            if remaining_grain_loss > 0 and current_bank_troops > 0:
                grain_bank_records = _dismiss_from_troop_pool_locked(
                    manor,
                    TroopBankStorage,
                    remaining_grain_loss,
                    now=now,
                    delete_when_empty=True,
                )
            if dismissed_manor > 0 or grain_bank_records:
                _send_grain_attrition_message(
                    manor,
                    batches=executed_grain_batches,
                    manor_records=manor_records,
                    bank_records=grain_bank_records,
                )
        if remaining_unpaid_grain <= 0:
            next_grain_deficit = 0

    return next_silver_deficit, next_grain_deficit
