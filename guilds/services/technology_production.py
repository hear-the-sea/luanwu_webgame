from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.models import Manor
from gameplay.services.utils.messages import bulk_create_messages
from gameplay.utils.template_loader import resolve_item_display_names_by_keys
from guests.rarity import GUEST_RARITY_ORDER

from .. import constants as guild_constants
from ..models import Guild, GuildAnnouncement, GuildMember, GuildResourceLog, GuildTechnology, GuildWarehouse
from ..technology_tree import PRODUCTION_TECH_KEYS, TECHNOLOGY_NODE_BY_KEY, resolve_node_production_interval_days
from .warehouse import add_item_to_warehouse, get_item_rarity_map
from .warehouse_config import ProductionItem, get_technology_production_items

logger = logging.getLogger(__name__)

RARITY_RANK = {rarity: rank for rank, rarity in enumerate(GUEST_RARITY_ORDER)}


@dataclass(frozen=True)
class GuildProductionResult:
    due_tech_keys: tuple[str, ...]
    produced_item_count: int
    silver_spent: int
    grain_spent: int
    stopped_item_key: str = ""
    deferred_tech_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ProductionCandidate:
    tech_key: str
    item_key: str
    quantity: int
    contribution_cost: int
    rarity_rank: int


def get_guild_technology_daily_upkeep(guild: Guild) -> dict[str, Decimal]:
    """按当前科技等级与产出周期，计算足额生产所需的日均资源。"""
    daily_contribution = Decimal(0)
    technologies = GuildTechnology.objects.filter(
        guild=guild, tech_key__in=PRODUCTION_TECH_KEYS, level__gt=0
    ).values_list("tech_key", "level")
    for tech_key, level in technologies:
        interval_days = resolve_node_production_interval_days(TECHNOLOGY_NODE_BY_KEY.get(tech_key), level)
        contribution = sum(
            max(0, int(item.quantity or 0)) * max(0, int(item.contribution_cost or 0))
            for item in get_technology_production_items(tech_key, level)
        )
        daily_contribution += Decimal(contribution) / interval_days

    return {
        resource: daily_contribution
        * max(0, int(guild_constants.TECH_PRODUCTION_UPKEEP.get(f"{resource}_per_contribution", 0) or 0))
        for resource in ("silver", "grain")
    }


def _is_technology_production_due(tech: GuildTechnology, now) -> bool:
    last_production_at = tech.last_production_at
    if last_production_at is None:
        return True

    interval_days = resolve_node_production_interval_days(TECHNOLOGY_NODE_BY_KEY.get(tech.tech_key), tech.level)
    elapsed_days = (timezone.localdate(now) - timezone.localdate(last_production_at)).days
    return elapsed_days >= interval_days


def _collect_due_technology_candidates(
    due_techs: list[GuildTechnology],
) -> list[_ProductionCandidate]:
    configured_candidates: list[tuple[str, str, ProductionItem]] = []
    for tech in due_techs:
        for item in get_technology_production_items(tech.tech_key, tech.level):
            quantity = max(0, int(item.quantity or 0))
            if quantity <= 0:
                continue
            configured_candidates.append((tech.tech_key, str(item.item_key), item))

    rarities = get_item_rarity_map(item_key for _tech_key, item_key, _item in configured_candidates)
    candidates = [
        _ProductionCandidate(
            tech_key=tech_key,
            item_key=item_key,
            quantity=max(0, int(item.quantity or 0)),
            contribution_cost=max(0, int(item.contribution_cost or 0)),
            rarity_rank=RARITY_RANK.get(rarities.get(item_key, "gray"), -1),
        )
        for tech_key, item_key, item in configured_candidates
    ]

    # Shuffle first so candidates with equal rarity and exchange cost are randomized.
    random.shuffle(candidates)
    candidates.sort(
        key=lambda candidate: (candidate.rarity_rank, candidate.contribution_cost),
        reverse=True,
    )
    return candidates


def _send_production_shortage_notifications(
    *,
    guild_id: int,
    guild_name: str,
    deferred_tech_labels: list[str],
    stopped_item_label: str,
    silver_spent: int,
    grain_spent: int,
    remaining_silver: int,
    remaining_grain: int,
) -> None:
    """在事务提交后向帮会管理与成员发送欠维护提醒（每日最多一次，避免刷屏）。"""
    tech_text = "、".join(deferred_tech_labels) if deferred_tech_labels else "部分到期科技"
    summary_body = (
        f"帮会【{guild_name}】今日科技产出维护资源不足（缺口物品：{stopped_item_label}；"
        f"本次已消耗银两 {silver_spent:,}、粮食 {grain_spent:,}，"
        f"剩余银两 {remaining_silver:,}、粮食 {remaining_grain:,}）。\n"
        f"以下科技未能完整产出，其冷却时间已保留，待资源补足后将继续结算：{tech_text}。"
    )
    try:
        guild = Guild.objects.filter(pk=guild_id, is_active=True).first()
        if guild is not None:
            GuildAnnouncement.objects.create(
                guild=guild,
                type="system",
                content=f"科技维护资源不足，已保留冷却等待补足：{tech_text}。"[:500],
            )
            manager_user_ids = list(
                GuildMember.objects.filter(
                    guild=guild,
                    is_active=True,
                    position__in=("leader", "admin"),
                ).values_list("user_id", flat=True)
            )
            if manager_user_ids:
                manors = list(Manor.objects.filter(user_id__in=manager_user_ids))
                messages_data = [
                    {
                        "manor": manor,
                        "kind": "system",
                        "title": "【帮会维护提醒】科技产出资源不足",
                        "body": summary_body,
                    }
                    for manor in manors
                ]
                if messages_data:
                    bulk_create_messages(messages_data)
    except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
        logger.exception(
            "Failed to send guild technology production shortage notification: guild_id=%s stopped_item=%s",
            guild_id,
            stopped_item_label,
        )


def process_guild_technology_production(guild_id: int, *, now=None) -> GuildProductionResult:
    """按全帮会统一优先级结算当期科技产出和维护资源。"""
    now = now or timezone.now()
    with transaction.atomic():
        guild = Guild.objects.select_for_update().get(pk=guild_id)
        if not guild.is_active:
            return GuildProductionResult((), 0, 0, 0)

        tech_by_key = {
            tech.tech_key: tech
            for tech in GuildTechnology.objects.select_for_update().filter(
                guild=guild, tech_key__in=PRODUCTION_TECH_KEYS, level__gt=0
            )
        }
        due_techs = [
            tech_by_key[tech_key]
            for tech_key in PRODUCTION_TECH_KEYS
            if tech_key in tech_by_key and _is_technology_production_due(tech_by_key[tech_key], now)
        ]
        if not due_techs:
            return GuildProductionResult((), 0, 0, 0)

        candidates = _collect_due_technology_candidates(due_techs)
        candidates_by_tech: dict[str, list[_ProductionCandidate]] = {}
        for candidate in candidates:
            candidates_by_tech.setdefault(candidate.tech_key, []).append(candidate)

        due_tech_by_key = {tech.tech_key: tech for tech in due_techs}
        ordered_due_techs = [due_tech_by_key[tech_key] for tech_key in candidates_by_tech]
        for tech in due_techs:
            if tech.tech_key not in candidates_by_tech:
                ordered_due_techs.append(tech)

        grain_row = GuildWarehouse.objects.select_for_update().filter(guild=guild, item_key="grain").first()
        remaining_silver = max(0, int(guild.silver or 0))
        remaining_grain = max(0, int(grain_row.quantity or 0)) if grain_row else 0
        silver_per_contribution = max(
            0,
            int(guild_constants.TECH_PRODUCTION_UPKEEP.get("silver_per_contribution", 0) or 0),
        )
        grain_per_contribution = max(
            0,
            int(guild_constants.TECH_PRODUCTION_UPKEEP.get("grain_per_contribution", 0) or 0),
        )

        selected_items: dict[str, tuple[int, int]] = {}
        completed_tech_keys: set[str] = set()
        deferred_tech_keys_set: set[str] = set()
        silver_spent = 0
        grain_spent = 0
        stopped_item_key = ""

        # 按科技原子结算：整项科技全部条目维护资源同时满足才产出并推进冷却，避免部分产出可同日重刷。
        for tech in ordered_due_techs:
            tech_candidates = candidates_by_tech.get(tech.tech_key, ())
            tech_silver_cost = sum(
                candidate.quantity * candidate.contribution_cost * silver_per_contribution
                for candidate in tech_candidates
            )
            tech_grain_cost = sum(
                candidate.quantity * candidate.contribution_cost * grain_per_contribution
                for candidate in tech_candidates
            )
            if remaining_silver < tech_silver_cost or remaining_grain < tech_grain_cost:
                if not stopped_item_key and tech_candidates:
                    stopped_item_key = tech_candidates[0].item_key
                deferred_tech_keys_set.add(tech.tech_key)
                continue

            remaining_silver -= tech_silver_cost
            remaining_grain -= tech_grain_cost
            silver_spent += tech_silver_cost
            grain_spent += tech_grain_cost
            for candidate in tech_candidates:
                previous_quantity, previous_cost = selected_items.get(candidate.item_key, (0, 0))
                selected_items[candidate.item_key] = (
                    previous_quantity + candidate.quantity,
                    max(previous_cost, candidate.contribution_cost),
                )
            completed_tech_keys.add(tech.tech_key)

        if silver_spent:
            updated = Guild.objects.filter(pk=guild.pk, silver__gte=silver_spent).update(
                silver=F("silver") - silver_spent
            )
            if not updated:
                raise RuntimeError("Guild silver changed during locked technology production")

        if grain_spent:
            if grain_row is None:
                raise RuntimeError("Guild grain row disappeared during locked technology production")
            updated = GuildWarehouse.objects.filter(pk=grain_row.pk, quantity__gte=grain_spent).update(
                quantity=F("quantity") - grain_spent
            )
            if not updated:
                raise RuntimeError("Guild grain changed during locked technology production")
            GuildWarehouse.objects.filter(pk=grain_row.pk, quantity=0).delete()

        for item_key, (quantity, contribution_cost) in sorted(selected_items.items()):
            add_item_to_warehouse(guild, item_key, quantity, contribution_cost)

        # 仅推进已完整产出本周期条目的科技冷却；欠维护的科技保留原 last_production_at。
        completed_techs = [tech for tech in due_techs if tech.tech_key in completed_tech_keys]
        deferred_techs = [tech for tech in due_techs if tech.tech_key in deferred_tech_keys_set]
        deferred_tech_keys = tuple(tech.tech_key for tech in deferred_techs)

        local_today = timezone.localdate(now)
        day_start = timezone.make_aware(
            datetime.combine(local_today, time.min),
            timezone.get_current_timezone(),
        )
        shortage_marker = f"资源不足[{local_today.isoformat()}]"
        already_notified_today = False
        if stopped_item_key and deferred_techs:
            already_notified_today = (
                GuildResourceLog.objects.filter(
                    guild=guild,
                    action="production",
                    created_at__gte=day_start,
                    created_at__lt=day_start + timedelta(days=1),
                )
                .filter(Q(note__startswith=shortage_marker) | Q(note__contains="资源不足"))
                .exists()
            )

        produced_item_count = sum(quantity for quantity, _cost in selected_items.values())
        stopped_item_label = "某项产出物品"
        deferred_labels: list[str] = []
        if stopped_item_key and deferred_techs:
            item_names = resolve_item_display_names_by_keys((stopped_item_key,))
            stopped_item_label = str(item_names.get(stopped_item_key) or "某项产出物品")
            deferred_labels = [
                str((TECHNOLOGY_NODE_BY_KEY.get(tech.tech_key) or {}).get("name") or "某项科技")
                for tech in deferred_techs
            ]
            deferred_summary = "、".join(deferred_labels)
            detail = (
                f"，产出{produced_item_count}件，消耗银两{silver_spent:,}、粮食{grain_spent:,}"
                if produced_item_count
                else "，今日未产出"
            )
            note = f"{shortage_marker}；缺口物品：{stopped_item_label}{detail}，保留冷却({len(deferred_tech_keys)})：{deferred_summary}"
        elif produced_item_count:
            note = f"科技产出维护消耗银两{silver_spent:,}、粮食{grain_spent:,}，产出{produced_item_count}件"
        else:
            note = "科技产出无可发放条目"
        if len(note) > 200:
            logger.warning(
                "Guild technology production log note truncated: guild_id=%s local_today=%s deferred_tech_keys=%s",
                guild.pk,
                local_today.isoformat(),
                deferred_tech_keys,
            )
        resource_log = GuildResourceLog.objects.create(
            guild=guild,
            action="production",
            silver_change=-silver_spent,
            grain_change=-grain_spent,
            note=note[:200],
        )
        # 与 day_start / last_production_at 统一使用入参 now 作为时间基准，避免 auto_now_add 与业务日期错位。
        GuildResourceLog.objects.filter(pk=resource_log.pk).update(created_at=now)

        if completed_techs:
            for tech in completed_techs:
                tech.last_production_at = now
            GuildTechnology.objects.bulk_update(completed_techs, ["last_production_at"])

        if stopped_item_key and deferred_techs and not already_notified_today:
            guild_id_snapshot = int(guild.pk)
            guild_name_snapshot = str(guild.name)
            stopped_item_label_snapshot = stopped_item_label
            deferred_labels_snapshot = list(deferred_labels)
            transaction.on_commit(
                lambda: _send_production_shortage_notifications(
                    guild_id=guild_id_snapshot,
                    guild_name=guild_name_snapshot,
                    deferred_tech_labels=deferred_labels_snapshot,
                    stopped_item_label=stopped_item_label_snapshot,
                    silver_spent=silver_spent,
                    grain_spent=grain_spent,
                    remaining_silver=remaining_silver,
                    remaining_grain=remaining_grain,
                ),
                robust=True,
            )

        return GuildProductionResult(
            due_tech_keys=tuple(tech.tech_key for tech in due_techs),
            produced_item_count=produced_item_count,
            silver_spent=silver_spent,
            grain_spent=grain_spent,
            stopped_item_key=stopped_item_key,
            deferred_tech_keys=deferred_tech_keys,
        )
