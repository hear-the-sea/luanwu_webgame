from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from gameplay.services.manor.troop_bank import get_troop_bank_remaining_space as _default_get_troop_bank_remaining_space
from gameplay.services.manor.troop_bank import get_troop_bank_rows as _default_get_troop_bank_rows
from gameplay.services.manor.troop_bank import get_troop_bank_used_space as _default_get_troop_bank_used_space
from gameplay.services.manor.troop_capacity import MANOR_TROOP_CAPACITY, TROOP_BANK_CAPACITY
from gameplay.services.manor.troop_capacity import (
    get_manor_troop_remaining_space as _default_get_manor_troop_remaining_space,
)
from gameplay.services.manor.troop_capacity import get_manor_troop_used_space as _default_get_manor_troop_used_space
from gameplay.services.technology import get_troop_class_for_key
from gameplay.utils.resource_calculator import BANK_TROOP_SILVER_COST_PER_DAY, calculate_bank_troop_silver_cost_per_day
from trade.selector_builders import _safe_call, record_trade_issue

_TROOP_CATEGORY_LABELS: dict[str, str] = {
    "dao": "刀系",
    "qiang": "枪系",
    "jian": "剑系",
    "quan": "拳系",
    "gong": "弓系",
    "scout": "探子",
    "other": "其他",
}


def _build_troop_bank_categories(available_classes: set[str]) -> list[dict[str, str]]:
    categories: list[dict[str, str]] = [{"key": "all", "name": "全部"}]
    ordered = ["dao", "qiang", "jian", "quan", "gong", "scout", "other"]
    used = {"all"}

    for class_key in ordered:
        if class_key in available_classes:
            categories.append({"key": class_key, "name": _TROOP_CATEGORY_LABELS.get(class_key, "其他")})
            used.add(class_key)

    for class_key in sorted(available_classes):
        if class_key not in used:
            categories.append({"key": class_key, "name": _TROOP_CATEGORY_LABELS.get(class_key, "其他")})
    return categories


def build_bank_trade_context(
    params: Mapping[str, str],
    manor: Any,
    context: dict[str, Any],
    *,
    get_bank_info: Callable[..., Any],
    get_troop_bank_capacity: Callable[..., Any],
    get_troop_bank_used_space: Callable[..., Any],
    get_troop_bank_remaining_space: Callable[..., Any],
    get_troop_bank_rows: Callable[..., Any],
    get_manor_troop_used_space: Callable[..., Any],
    get_manor_troop_remaining_space: Callable[..., Any],
    get_pending_troop_recruitment_space: Callable[..., Any],
) -> None:
    selected_troop_category = (params.get("troop_category") or "all").strip() or "all"
    manor_id = getattr(manor, "id", None)
    context["bank_info"] = _safe_call(
        get_bank_info,
        manor,
        default={
            "gold_bar_base_price": 0,
            "gold_bar_fee_rate": 0,
            "gold_bar_min_price": 0,
            "gold_bar_max_price": 0,
            "current_rate": 0,
            "next_rate": 0,
            "total_cost_per_bar": 0,
            "supply_factor": 0,
            "progressive_factor": 0,
            "effective_supply": 0,
            "pricing_source": "unavailable",
            "pricing_degraded": True,
            "pricing_status_message": "钱庄汇率数据暂时不可用，已暂时关闭兑换。",
            "exchange_available": False,
            "today_count": 0,
            "manor_silver": getattr(manor, "silver", 0),
        },
        log_message=f"load bank info failed: manor_id={manor_id}",
    )
    if context["bank_info"].get("pricing_degraded"):
        record_trade_issue(
            context,
            section="bank",
            message=context["bank_info"].get("pricing_status_message") or "钱庄部分数据暂时不可用。",
        )

    troop_bank_rows = _safe_call(
        get_troop_bank_rows,
        manor,
        default=[],
        log_message=f"load troop bank rows failed: manor_id={manor_id}",
    )
    rows_from_default = get_troop_bank_rows is _default_get_troop_bank_rows

    context["troop_bank_capacity"] = _safe_call(
        get_troop_bank_capacity,
        manor,
        default=TROOP_BANK_CAPACITY,
        log_message=f"load troop bank capacity failed: manor_id={manor_id}",
    )
    if (
        rows_from_default
        and get_troop_bank_used_space is _default_get_troop_bank_used_space
        and get_troop_bank_remaining_space is _default_get_troop_bank_remaining_space
    ):
        # 复用已查出的钱庄护院行汇总已用空间，避免重复执行聚合查询。
        troop_bank_used = sum(max(0, int(row.get("bank_count", 0) or 0)) for row in troop_bank_rows)
        context["troop_bank_used"] = troop_bank_used
        context["troop_bank_remaining"] = max(0, int(context["troop_bank_capacity"]) - troop_bank_used)
    else:
        context["troop_bank_used"], context["troop_bank_remaining"] = _safe_call(
            lambda: (
                (used := get_troop_bank_used_space(manor)),
                (
                    max(0, int(context["troop_bank_capacity"]) - int(used))
                    if get_troop_bank_remaining_space is _default_get_troop_bank_remaining_space
                    else get_troop_bank_remaining_space(manor)
                ),
            ),
            default=(0, TROOP_BANK_CAPACITY),
            log_message=f"load troop bank usage failed: manor_id={manor_id}",
        )

    context["manor_troop_capacity"] = MANOR_TROOP_CAPACITY
    if (
        rows_from_default
        and get_manor_troop_used_space is _default_get_manor_troop_used_space
        and get_manor_troop_remaining_space is _default_get_manor_troop_remaining_space
    ):
        manor_troop_used = sum(max(0, int(row.get("player_count", 0) or 0)) for row in troop_bank_rows)
        manor_troop_reserved = _safe_call(
            get_pending_troop_recruitment_space,
            manor,
            default=0,
            log_message=f"load manor troop reserved space failed: manor_id={manor_id}",
        )
        context["manor_troop_used"] = manor_troop_used
        context["manor_troop_reserved"] = manor_troop_reserved
        context["manor_troop_remaining"] = max(0, MANOR_TROOP_CAPACITY - manor_troop_used - int(manor_troop_reserved))
    else:
        context["manor_troop_used"], context["manor_troop_reserved"], context["manor_troop_remaining"] = _safe_call(
            lambda: (
                (used := get_manor_troop_used_space(manor)),
                (reserved := get_pending_troop_recruitment_space(manor)),
                (
                    max(0, MANOR_TROOP_CAPACITY - int(used) - int(reserved))
                    if get_manor_troop_remaining_space is _default_get_manor_troop_remaining_space
                    else get_manor_troop_remaining_space(manor)
                ),
            ),
            default=(0, 0, 0),
            log_message=f"load manor troop capacity failed: manor_id={manor_id}",
        )

    available_classes: set[str] = set()
    for row in troop_bank_rows:
        troop_key = str(row.get("key") or "").strip()
        troop_class = get_troop_class_for_key(troop_key) or "other"
        row["troop_class"] = troop_class
        available_classes.add(troop_class)

    troop_bank_categories = _build_troop_bank_categories(available_classes)
    valid_category_keys = {item["key"] for item in troop_bank_categories}
    if selected_troop_category not in valid_category_keys:
        selected_troop_category = "all"
    if selected_troop_category != "all":
        troop_bank_rows = [row for row in troop_bank_rows if row.get("troop_class") == selected_troop_category]

    for row in troop_bank_rows:
        row["deposit_max"] = min(row["player_count"], context["troop_bank_remaining"])
        row["withdraw_max"] = min(row["bank_count"], context["manor_troop_remaining"])
    context["troop_bank_deposit_max"] = min(
        sum(row["player_count"] for row in troop_bank_rows), context["troop_bank_remaining"]
    )
    context["troop_bank_withdraw_max"] = min(
        sum(row["bank_count"] for row in troop_bank_rows), context["manor_troop_remaining"]
    )
    context["troop_bank_category_name"] = next(
        item["name"] for item in troop_bank_categories if item["key"] == selected_troop_category
    )

    context["troop_bank_rows"] = troop_bank_rows
    context["troop_bank_categories"] = troop_bank_categories
    context["troop_bank_current_category"] = selected_troop_category
    context["troop_bank_daily_silver_fee_per_troop"] = BANK_TROOP_SILVER_COST_PER_DAY
    context["troop_bank_daily_silver_cost"] = calculate_bank_troop_silver_cost_per_day(context["troop_bank_used"])
