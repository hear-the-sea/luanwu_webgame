"""Read-only queries and display projections for the guild warehouse."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Sum
from django.utils import timezone

from gameplay.models import ItemTemplate

from ..models import Guild, GuildExchangeLog, GuildExchangeRequest, GuildExchangeWhitelist, GuildMember, GuildWarehouse
from .warehouse_config import get_warehouse_production_item_keys, get_weekly_personal_limit
from .warehouse_display import (
    NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS,
    PROJECTED_RESOURCE_LABELS,
    REAL_GUILD_RESOURCE_ITEM_KEYS,
    WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS,
    _get_item_display_image_url,
    _get_item_display_meta,
    _get_projected_resource_exchange_cost,
    _get_projected_resource_quantity,
    get_resource_exchange_unit,
    is_resource_exchange_item,
    is_warehouse_item_exchangeable,
    resolve_warehouse_item_display_name,
)


def _get_current_week_start_at() -> datetime:
    today = timezone.localdate()
    week_start_date = today - timedelta(days=today.weekday())
    return timezone.make_aware(datetime.combine(week_start_date, datetime.min.time()))


def get_member_weekly_exchange_quantity(member: GuildMember, item_key: str) -> int:
    """统计成员本周已兑换某物品的数量。"""
    total = GuildExchangeLog.objects.filter(
        member=member,
        item_key=item_key,
        exchanged_at__gte=_get_current_week_start_at(),
    ).aggregate(total=Sum("quantity"))["total"]
    return max(0, int(total or 0))


def get_member_weekly_exchange_quantities(member: GuildMember | None, item_keys: Iterable[Any]) -> dict[str, int]:
    """批量统计成员本周已兑换物品数量。"""
    normalized_keys = {str(item_key or "").strip() for item_key in item_keys}
    normalized_keys.discard("")
    if not member or not normalized_keys:
        return {}

    rows = (
        GuildExchangeLog.objects.filter(
            member=member,
            item_key__in=normalized_keys,
            exchanged_at__gte=_get_current_week_start_at(),
        )
        .values("item_key")
        .annotate(total=Sum("quantity"))
    )
    return {str(row["item_key"]): max(0, int(row["total"] or 0)) for row in rows}


def get_guild_material_balances(guild: Guild) -> dict[str, int]:
    warehouse_totals = {
        row["item_key"]: int(row["total"] or 0)
        for row in (
            GuildWarehouse.objects.filter(guild=guild, item_key__in=REAL_GUILD_RESOURCE_ITEM_KEYS)
            .values("item_key")
            .annotate(total=Sum("quantity"))
        )
    }
    return {
        "silver": max(0, int(getattr(guild, "silver", 0) or 0)),
        "grain": warehouse_totals.get("grain", 0),
        "gold_bar": warehouse_totals.get("gold_bar", 0),
    }


def _build_projected_resource_item(guild: Guild, item_key: str, template: Any) -> Any | None:
    quantity = _get_projected_resource_quantity(guild, item_key)
    if quantity <= 0:
        return None
    projected_item: Any = GuildWarehouse(
        guild=guild,
        item_key=item_key,
        quantity=0,
        contribution_cost=_get_projected_resource_exchange_cost(item_key),
        total_produced=0,
        total_exchanged=0,
    )
    projected_item.template = template or ItemTemplate(
        key=item_key,
        name=PROJECTED_RESOURCE_LABELS.get(item_key, "未知资源"),
        is_usable=True,
    )
    projected_item.display_name = PROJECTED_RESOURCE_LABELS.get(item_key, "未知资源")
    projected_item.is_usable = True
    projected_item.display_quantity = quantity
    projected_item.is_projected = True
    projected_item.weekly_personal_limit = get_weekly_personal_limit(item_key)
    projected_item.weekly_exchanged_quantity = 0
    projected_item.weekly_exchange_remaining = projected_item.weekly_personal_limit
    return projected_item


def get_warehouse_items(
    guild: Guild,
    page: int = 1,
    per_page: int = 50,
    member: GuildMember | None = None,
    *,
    cavalry_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """获取帮会仓库物品列表，附加 ItemTemplate 信息（N+1 查询优化版本 + 分页）。"""
    from django.core.paginator import Paginator

    from gameplay.utils.template_loader import get_item_templates_by_keys

    warehouse_items: list[Any] = list(
        GuildWarehouse.objects.filter(guild=guild, quantity__gt=0)
        .exclude(item_key__in=NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS)
        .order_by("-contribution_cost", "item_key")
    )

    existing_keys = {item.item_key for item in warehouse_items}
    for item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS:
        if item_key in existing_keys or item_key in NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS:
            continue
        projected_item = _build_projected_resource_item(guild, item_key, None)
        if projected_item is not None:
            warehouse_items.append(projected_item)

    warehouse_items.sort(key=lambda item: (-item.contribution_cost, item.item_key))

    paginator = Paginator(warehouse_items, per_page)
    page_obj = paginator.get_page(page)
    page_items = list(page_obj)

    item_keys = {item.item_key for item in page_items}
    templates_dict = get_item_templates_by_keys(item_keys)
    whitelisted_item_keys = (
        set(
            GuildExchangeWhitelist.objects.filter(guild=guild, item_key__in=item_keys).values_list(
                "item_key", flat=True
            )
        )
        if item_keys
        else set()
    )

    weekly_limits = {item.item_key: get_weekly_personal_limit(item.item_key) for item in page_items}
    limited_item_keys = [item_key for item_key, limit in weekly_limits.items() if limit > 0]
    weekly_used_by_key = get_member_weekly_exchange_quantities(member, limited_item_keys)
    production_item_keys = get_warehouse_production_item_keys()

    pending_requests = (
        list(
            GuildExchangeRequest.objects.filter(
                guild=guild,
                member=member,
                status="pending",
            ).order_by("created_at", "id")
        )
        if member is not None
        else []
    )
    reserved_contribution = sum(max(0, int(req.contribution_cost or 0)) for req in pending_requests)
    available_contribution = (
        max(0, int(getattr(member, "current_contribution", 0) or 0) - reserved_contribution)
        if member is not None
        else 0
    )
    pending_by_item = {req.item_key: req for req in pending_requests}
    import guilds.constants as guild_constants
    from guilds.services.membership_history import format_wait_duration, get_member_tenure_remaining_seconds

    tenure_wait_seconds = (
        get_member_tenure_remaining_seconds(
            member,
            min_seconds=guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS,
        )
        if member is not None
        else 0
    )
    tenure_min_label = format_wait_duration(guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS)
    tenure_wait_label = format_wait_duration(tenure_wait_seconds) if tenure_wait_seconds > 0 else ""
    tenure_disabled_reason = (
        f"加入帮会满{tenure_min_label}后才可兑换（还需等待{tenure_wait_label}）" if tenure_wait_seconds > 0 else ""
    )
    if member is not None and limited_item_keys:
        week_start_at = _get_current_week_start_at()
        limited_set = set(limited_item_keys)
        for req in pending_requests:
            if req.item_key in limited_set and req.created_at >= week_start_at:
                weekly_used_by_key[req.item_key] = weekly_used_by_key.get(req.item_key, 0) + max(
                    0, int(req.quantity or 0)
                )

    for item in page_items:
        weekly_limit = weekly_limits.get(item.item_key, 0)
        weekly_used = weekly_used_by_key.get(item.item_key, 0) if weekly_limit > 0 else 0
        item.weekly_personal_limit = weekly_limit
        item.weekly_exchanged_quantity = weekly_used
        item.weekly_exchange_remaining = max(0, weekly_limit - weekly_used) if weekly_limit > 0 else 0
        if not getattr(item, "template", None):
            item.template = templates_dict.get(item.item_key)
        display_meta = _get_item_display_meta(item.item_key)
        item.display_image_url = _get_item_display_image_url(item.item_key, item.template, display_meta)
        item.display_rarity = getattr(item.template, "rarity", "") or display_meta.get("rarity") or "gray"
        item.display_icon = getattr(item.template, "icon", "") or display_meta.get("icon", "")
        template_name = (
            item.template.name
            if item.template and item.template.name and item.template.name.strip() != item.item_key
            else None
        )
        item.display_name = getattr(
            item,
            "display_name",
            PROJECTED_RESOURCE_LABELS.get(
                item.item_key,
                display_meta.get("name") or template_name or "未知物品",
            ),
        )
        item.display_description = getattr(
            item,
            "display_description",
            display_meta.get("description")
            or (item.template.description if item.template and item.template.description else None)
            or ("帮会资源实时同步" if getattr(item, "is_projected", False) else "帮会科技每日产出"),
        )
        item.display_quantity = max(0, int(getattr(item, "quantity", 0) or 0))
        is_projected = bool(getattr(item, "is_projected", False))
        if is_projected:
            item.display_quantity = _get_projected_resource_quantity(guild, item.item_key)
            item.contribution_cost = _get_projected_resource_exchange_cost(item.item_key)
        item.is_resource_exchange = is_resource_exchange_item(item.item_key)
        item.exchange_unit = get_resource_exchange_unit(item.item_key)
        item.exchange_unit_cost = (
            _get_projected_resource_exchange_cost(item.item_key)
            if item.is_resource_exchange
            else int(item.contribution_cost)
        )
        if item.item_key == "bloodthirsty_cavalry":
            from .cavalry import get_cavalry_recruitment_config

            item.exchange_unit_cost = get_cavalry_recruitment_config()["contribution_per_unit"]
        item.max_exchange_quantity = (item.display_quantity // item.exchange_unit) * item.exchange_unit
        item.is_usable = is_warehouse_item_exchangeable(
            item.item_key,
            template=item.template,
            display_meta=display_meta,
            contribution_cost=item.contribution_cost,
            is_projected=is_projected,
            production_item_keys=production_item_keys,
            require_display_meta_for_production=True,
        )

        available_quantity = item.max_exchange_quantity
        if item.weekly_personal_limit > 0:
            available_quantity = min(available_quantity, item.weekly_exchange_remaining)
        available_quantity = (available_quantity // item.exchange_unit) * item.exchange_unit

        exchange_max_quantity = available_quantity
        if member and item.exchange_unit_cost > 0:
            affordable_quantity = (available_contribution // item.exchange_unit_cost) * item.exchange_unit
            exchange_max_quantity = min(exchange_max_quantity, affordable_quantity)

        item.exchange_max_quantity = exchange_max_quantity
        item.can_exchange = bool(item.is_usable and exchange_max_quantity > 0)
        if not item.is_usable:
            item.exchange_disabled_reason = "此物品暂不可兑换"
        elif (
            available_quantity <= 0
            and item.weekly_personal_limit > 0
            and item.weekly_exchange_remaining < item.exchange_unit
        ):
            item.exchange_disabled_reason = "本周限购已达上限"
        elif available_quantity <= 0:
            item.exchange_disabled_reason = f"库存不足，无法兑换（每次至少 {item.exchange_unit} 件）"
        elif exchange_max_quantity <= 0:
            item.exchange_disabled_reason = "可用贡献度不足" if reserved_contribution > 0 else "贡献度不足"
        else:
            item.exchange_disabled_reason = ""
        if item.item_key == "bloodthirsty_cavalry":
            from gameplay.services.manor.troop_capacity import get_manor_troop_remaining_space

            from .cavalry import get_guild_cavalry_recruitment_state

            resolved_cavalry_state = (
                cavalry_state if cavalry_state is not None else get_guild_cavalry_recruitment_state(guild, member)
            )
            if not resolved_cavalry_state["is_unlocked"]:
                item.can_exchange = False
                item.exchange_disabled_reason = "请先研究科技「训练嗜血铁骑」"
            item.exchange_max_quantity = min(item.exchange_max_quantity, resolved_cavalry_state["max_batch"])
            if member:
                remaining_space = get_manor_troop_remaining_space(member.user.manor)
                item.exchange_max_quantity = min(item.exchange_max_quantity, remaining_space)
                if remaining_space <= 0:
                    item.can_exchange = False
                    item.exchange_disabled_reason = "庄园护院容量已满（含募兵预留）"

        pending_req = pending_by_item.get(item.item_key)
        item.is_whitelisted = item.item_key in whitelisted_item_keys
        item.pending_request = pending_req
        item.has_pending_request = pending_req is not None
        if pending_req is not None:
            item.can_exchange = False
            item.exchange_disabled_reason = "已提交领用申请，等待审批"
        elif item.is_usable and tenure_wait_seconds > 0:
            item.can_exchange = False
            item.exchange_disabled_reason = tenure_disabled_reason

    return {
        "items": page_items,
        "page": page_obj.number,
        "total_pages": paginator.num_pages,
        "total_count": paginator.count,
        "has_previous": page_obj.has_previous(),
        "has_next": page_obj.has_next(),
        "previous_page": page_obj.previous_page_number() if page_obj.has_previous() else None,
        "next_page": page_obj.next_page_number() if page_obj.has_next() else None,
        "reserved_contribution": reserved_contribution,
        "available_contribution": available_contribution,
        "warehouse_exchange_wait_seconds": tenure_wait_seconds,
        "warehouse_exchange_tenure_label": tenure_min_label,
        "warehouse_exchange_wait_label": tenure_wait_label,
    }


def get_exchange_logs(guild: Guild, limit: int = 50) -> list[GuildExchangeLog]:
    """获取兑换日志。"""
    logs = list(
        GuildExchangeLog.objects.filter(guild=guild)
        .select_related("member__user__manor", "reviewed_by__manor")
        .order_by("-exchanged_at")[:limit]
    )
    item_keys = {str(log.item_key or "").strip() for log in logs}
    template_names = dict(ItemTemplate.objects.filter(key__in=item_keys).values_list("key", "name"))
    for log in logs:
        setattr(
            log,
            "item_display_name",
            resolve_warehouse_item_display_name(log.item_key, template_names),
        )
    return logs
