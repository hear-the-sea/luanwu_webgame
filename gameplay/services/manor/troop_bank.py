"""
护院钱庄服务
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from random import sample
from typing import Any

from django.db import DatabaseError, transaction
from django.db.models import Sum

from core.exceptions import TradeValidationError, TroopCapacityFullError
from core.utils.db_locks import self_lock_targets

from ...models import Manor, PlayerTroop, TroopBankStorage
from .troop_capacity import (
    MANOR_TROOP_CAPACITY,
    TROOP_BANK_CAPACITY,
    ensure_manor_troop_capacity_locked,
    get_manor_troop_remaining_space,
    get_manor_troop_used_space,
)

logger = logging.getLogger(__name__)


def _normalize_positive_quantity(quantity: int, *, action_label: str) -> int:
    try:
        normalized = int(quantity)
    except (TypeError, ValueError) as exc:
        raise TradeValidationError(f"{action_label}数量须为大于 0 的整数") from exc
    if normalized <= 0:
        raise TradeValidationError(f"{action_label}数量须为大于 0 的整数")
    return normalized


def get_troop_bank_capacity(_manor: Manor | None = None) -> int:
    return TROOP_BANK_CAPACITY


def get_troop_bank_used_space(manor: Manor) -> int:
    try:
        used = TroopBankStorage.objects.filter(manor=manor).aggregate(total=Sum("count")).get("total") or 0
        return max(0, int(used))
    except DatabaseError:
        # 兼容迁移尚未完成/表异常场景：不阻断页面渲染。
        return 0


def get_troop_bank_remaining_space(manor: Manor) -> int:
    return max(0, TROOP_BANK_CAPACITY - get_troop_bank_used_space(manor))


def _normalize_returning_troops(troops: Any) -> dict[str, int]:
    if not isinstance(troops, dict):
        raise AssertionError(f"invalid returning troop loadout: {troops!r}")

    normalized: dict[str, int] = {}
    for raw_key, raw_count in troops.items():
        if not isinstance(raw_key, str) or not raw_key.strip() or isinstance(raw_count, bool):
            raise AssertionError(f"invalid returning troop entry: {(raw_key, raw_count)!r}")
        try:
            count = int(raw_count)
        except (TypeError, ValueError) as exc:
            raise AssertionError(f"invalid returning troop entry: {(raw_key, raw_count)!r}") from exc
        if count < 0:
            raise AssertionError(f"invalid returning troop entry: {(raw_key, raw_count)!r}")
        if count:
            key = raw_key.strip()
            normalized[key] = normalized.get(key, 0) + count
    return normalized


def _take_troops_up_to_capacity(troops: dict[str, int], capacity: int) -> tuple[dict[str, int], dict[str, int]]:
    """优先安置高阶返程护院，同阶按人数均匀随机抽取，避免兵种顺序偏置。"""
    from ..recruitment.templates import get_recruit_config

    remaining_capacity = max(0, int(capacity))
    if sum(troops.values()) <= remaining_capacity:
        return dict(troops), {}
    if not remaining_capacity:
        return {}, dict(troops)

    by_level: dict[int, dict[str, int]] = defaultdict(dict)
    for key, count in troops.items():
        recruit = get_recruit_config(key) or {}
        by_level[int(recruit.get("tech_level", 0))][key] = count

    accepted: dict[str, int] = {}
    for level in sorted(by_level, reverse=True):
        group = by_level[level]
        group_count = sum(group.values())
        if group_count <= remaining_capacity:
            accepted.update(group)
            remaining_capacity -= group_count
        else:
            # counts 参数按每一名护院抽样，只分配容量大小的列表。
            accepted.update(Counter(sample(list(group), remaining_capacity, counts=list(group.values()))))
            remaining_capacity = 0
        if not remaining_capacity:
            break

    overflow = {key: count - accepted.get(key, 0) for key, count in troops.items() if count > accepted.get(key, 0)}
    return accepted, overflow


def _store_returning_troops_in_bank_locked(manor: Manor, troops: dict[str, int]) -> None:
    if not troops:
        return

    from battle.models import TroopTemplate
    from core.utils.template_loader import load_templates_by_key

    templates = load_templates_by_key(TroopTemplate, keys=troops)
    missing_keys = sorted(set(troops) - set(templates))
    if missing_keys:
        raise AssertionError(f"missing troop templates for return: {missing_keys!r}")

    for key, count in troops.items():
        bank_troop, created = TroopBankStorage.objects.get_or_create(
            manor=manor,
            troop_template=templates[key],
            defaults={"count": count},
        )
        if not created:
            bank_troop.count += count
            bank_troop.save(update_fields=["count", "updated_at"])


def _notify_discarded_returning_troops(manor: Manor, discarded: dict[str, int]) -> None:
    """返程护院因庄园与钱庄均满而丢弃时，在事务提交后发送系统提示邮件。"""
    from battle.models import TroopTemplate
    from core.exceptions import MessageError
    from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS, combine_infrastructure_exceptions
    from gameplay.services.utils.messages import create_message

    troop_names = dict(TroopTemplate.objects.filter(key__in=discarded).values_list("key", "name"))
    total_discarded = sum(int(count) for count in discarded.values())
    detail_lines = "\n".join(
        f"- {troop_names.get(key, '未知护院')} ×{int(count):,} 名" for key, count in sorted(discarded.items())
    )
    manor_id = int(manor.pk)
    title = "【护院超额】返程护院未能安置通知"
    body = (
        f"你的出征护院已返程，但因庄园与钱庄护院容量均已满，"
        f"本次返程中共有 {total_discarded:,} 名护院超额未能安置（优先遣散低阶护院）：\n"
        f"{detail_lines}\n\n"
        f"提示：建议提前将庄园护院转入钱庄或预留空位，避免返程护院流失。"
    )
    delivery_exceptions = combine_infrastructure_exceptions(
        MessageError,
        infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    )

    def _send() -> None:
        try:
            target_manor = Manor.objects.filter(pk=manor_id).first()
            if target_manor is None:
                return
            create_message(
                manor=target_manor,
                kind="system",
                title=title,
                body=body,
            )
        except delivery_exceptions:
            logger.exception(
                "failed to send returning troop overflow message: manor_id=%s troops=%s",
                manor_id,
                discarded,
            )

    transaction.on_commit(_send, robust=True)


def return_troops_to_manor_or_bank_locked(
    manor: Manor,
    troops: dict[str, int],
    *,
    add_to_manor: Callable[[Manor, dict[str, int]], None],
) -> dict[str, dict[str, int]]:
    """归还出征护院，庄园容量不足时优先存入钱庄。

    调用方需处于 ``transaction.atomic()`` 并已锁定庄园。存活护院已属于玩家；
    若庄园和钱庄均满，优先丢弃本次返程中的低阶护院，同阶随机丢弃，
    不影响已存放库存，也不阻断结算，并在提交后发送系统邮件提醒。
    """

    normalized = _normalize_returning_troops(troops)
    if not normalized:
        return {"manor": {}, "bank": {}, "discarded": {}}

    from ..resources import settle_resource_production_locked

    settle_resource_production_locked(manor, note="护院归还前结算")

    manor_troops, bank_overflow = _take_troops_up_to_capacity(
        normalized,
        get_manor_troop_remaining_space(manor),
    )
    if manor_troops:
        add_to_manor(manor, manor_troops)

    bank_troops, discarded = _take_troops_up_to_capacity(
        bank_overflow,
        get_troop_bank_remaining_space(manor),
    )
    if bank_troops:
        _store_returning_troops_in_bank_locked(manor, bank_troops)

    if discarded:
        logger.warning(
            "returning_troops_discarded_due_to_full_storage: manor_id=%s troops=%s",
            manor.pk,
            discarded,
            extra={"manor_id": manor.pk, "troops": discarded},
        )
        _notify_discarded_returning_troops(manor, discarded)

    return {"manor": manor_troops, "bank": bank_troops, "discarded": discarded}


def get_troop_bank_rows(manor: Manor) -> list[dict[str, Any]]:
    rows_by_key: dict[str, dict[str, Any]] = {}

    try:
        player_troops = list(
            PlayerTroop.objects.filter(manor=manor, count__gt=0)
            .select_related("troop_template")
            .order_by("troop_template__priority")
        )
    except DatabaseError:
        player_troops = []

    try:
        bank_troops = list(
            TroopBankStorage.objects.filter(manor=manor, count__gt=0)
            .select_related("troop_template")
            .order_by("troop_template__priority")
        )
    except DatabaseError:
        # 钱庄表异常时，仍展示庄园已有护院，避免误导为“暂无可存取护院”。
        bank_troops = []

    for player_troop in player_troops:
        template = player_troop.troop_template
        rows_by_key[template.key] = {
            "key": template.key,
            "name": template.name,
            "avatar": template.avatar.url if template.avatar else "",
            "priority": template.priority,
            "player_count": player_troop.count,
            "bank_count": 0,
        }

    for bank_troop in bank_troops:
        template = bank_troop.troop_template
        row = rows_by_key.setdefault(
            template.key,
            {
                "key": template.key,
                "name": template.name,
                "avatar": template.avatar.url if template.avatar else "",
                "priority": template.priority,
                "player_count": 0,
                "bank_count": 0,
            },
        )
        row["bank_count"] = bank_troop.count

    rows = list(rows_by_key.values())
    from core.game_data.technology import troop_display_sort_key

    rows.sort(key=lambda row: troop_display_sort_key(row["key"]))
    return rows


def _lock_manor(manor: Manor) -> Manor:
    return Manor.objects.select_for_update().get(pk=manor.pk)


@transaction.atomic
def deposit_troops_to_bank(
    manor: Manor,
    troop_key: str,
    quantity: int,
    *,
    _settle: bool = True,
) -> dict[str, Any]:
    quantity = _normalize_positive_quantity(quantity, action_label="存入")

    locked_manor = _lock_manor(manor)
    if _settle:
        from ..resources import settle_resource_production_locked

        settle_resource_production_locked(locked_manor, note="钱庄护院变动前结算")

    player_troop = (
        PlayerTroop.objects.select_for_update(of=self_lock_targets())
        .filter(manor=locked_manor, troop_template__key=troop_key)
        .select_related("troop_template")
        .first()
    )
    if not player_troop:
        raise TradeValidationError("没有该类型的护院")
    if player_troop.count < quantity:
        raise TradeValidationError(f"{player_troop.troop_template.name}数量不足，当前可用 {player_troop.count} 名")

    used = get_troop_bank_used_space(locked_manor)
    if used + quantity > TROOP_BANK_CAPACITY:
        remaining_space = max(0, TROOP_BANK_CAPACITY - used)
        raise TradeValidationError(
            f"钱庄护院容量不足，当前还可存放 {remaining_space} 名（上限 {TROOP_BANK_CAPACITY} 名）"
        )

    bank_troop, _created = TroopBankStorage.objects.get_or_create(
        manor=locked_manor,
        troop_template=player_troop.troop_template,
        defaults={"count": 0},
    )
    bank_troop.count += quantity
    bank_troop.save(update_fields=["count", "updated_at"])

    player_troop.count -= quantity
    player_troop.save(update_fields=["count", "updated_at"])

    return {
        "troop_name": player_troop.troop_template.name,
        "quantity": quantity,
        "used": used + quantity,
        "capacity": TROOP_BANK_CAPACITY,
    }


@transaction.atomic
def withdraw_troops_from_bank(
    manor: Manor,
    troop_key: str,
    quantity: int,
    *,
    _settle: bool = True,
) -> dict[str, Any]:
    quantity = _normalize_positive_quantity(quantity, action_label="取出")

    locked_manor = _lock_manor(manor)
    if _settle:
        from ..resources import settle_resource_production_locked

        settle_resource_production_locked(locked_manor, note="钱庄护院变动前结算")

    bank_troop = (
        TroopBankStorage.objects.select_for_update(of=self_lock_targets())
        .filter(manor=locked_manor, troop_template__key=troop_key)
        .select_related("troop_template")
        .first()
    )
    if not bank_troop:
        raise TradeValidationError("钱庄中没有该类型护院")
    if bank_troop.count < quantity:
        raise TradeValidationError(f"钱庄中{bank_troop.troop_template.name}数量不足，当前仅有 {bank_troop.count} 名")

    try:
        ensure_manor_troop_capacity_locked(locked_manor, quantity)
    except TroopCapacityFullError as exc:
        raise TradeValidationError(
            f"庄园内护院容量不足，当前最多还可容纳{get_manor_troop_remaining_space(locked_manor)}名"
        ) from exc

    player_troop, _created = PlayerTroop.objects.get_or_create(
        manor=locked_manor,
        troop_template=bank_troop.troop_template,
        defaults={"count": 0},
    )
    player_troop.count += quantity
    player_troop.save(update_fields=["count", "updated_at"])

    bank_troop.count -= quantity
    if bank_troop.count <= 0:
        bank_troop.delete()
    else:
        bank_troop.save(update_fields=["count", "updated_at"])

    return {
        "troop_name": player_troop.troop_template.name,
        "quantity": quantity,
        "used": get_troop_bank_used_space(locked_manor),
        "capacity": TROOP_BANK_CAPACITY,
        "manor_used": get_manor_troop_used_space(locked_manor),
        "manor_capacity": MANOR_TROOP_CAPACITY,
    }


@transaction.atomic
def _transfer_available_troops(manor: Manor, *, category: str, deposit: bool) -> dict[str, Any]:
    """在庄园锁内按页面顺序转移当前分类，空间不足时保留来源库存。"""
    from ..technology import get_troop_class_for_key

    category = (category or "all").strip() or "all"
    if category not in {"all", "dao", "qiang", "jian", "quan", "gong", "scout", "other"}:
        raise TradeValidationError("请选择有效的护院分类")

    locked_manor = _lock_manor(manor)
    from ..resources import settle_resource_production_locked

    settle_resource_production_locked(locked_manor, note="钱庄护院变动前结算")
    source_model: type[PlayerTroop] | type[TroopBankStorage] = PlayerTroop if deposit else TroopBankStorage
    source_rows: list[PlayerTroop | TroopBankStorage] = list(
        source_model.objects.select_for_update(of=self_lock_targets())
        .filter(manor=locked_manor, count__gt=0)
        .select_related("troop_template")
        .order_by("troop_template__priority", "troop_template__key")
    )
    if category != "all":
        source_rows = [
            row for row in source_rows if (get_troop_class_for_key(row.troop_template.key) or "other") == category
        ]
    available = sum(row.count for row in source_rows)
    if not available:
        transfer_label = "存入" if deposit else "取出"
        raise TradeValidationError(f"当前分类暂无可{transfer_label}的护院")

    if deposit:
        # 写入路径不能使用页面容错的默认容量，查询失败必须回滚整个批次。
        used = TroopBankStorage.objects.filter(manor=locked_manor).aggregate(total=Sum("count"))["total"] or 0
        remaining_space = max(0, TROOP_BANK_CAPACITY - used)
    else:
        remaining_space = get_manor_troop_remaining_space(locked_manor)
    if not remaining_space:
        message = "钱庄护院已满，暂时无法存入" if deposit else "庄园护院容量已满（含募兵预留），暂时无法取出"
        raise TradeValidationError(message)

    transfer = deposit_troops_to_bank if deposit else withdraw_troops_from_bank
    moved = 0
    for row in source_rows:
        quantity = min(row.count, remaining_space - moved)
        if not quantity:
            break
        transfer(locked_manor, row.troop_template.key, quantity, _settle=False)
        moved += quantity
    return {
        "quantity": moved,
        "remaining": available - moved,
        "target_remaining": remaining_space - moved,
    }


def deposit_available_troops_to_bank(manor: Manor, category: str = "all") -> dict[str, Any]:
    """一键存入当前分类，最多填满钱庄。"""
    return _transfer_available_troops(manor, category=category, deposit=True)


def withdraw_available_troops_from_bank(manor: Manor, category: str = "all") -> dict[str, Any]:
    """一键取出当前分类，保留庄园募兵预留空间。"""
    return _transfer_available_troops(manor, category=category, deposit=False)
