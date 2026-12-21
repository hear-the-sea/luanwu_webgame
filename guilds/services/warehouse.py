# guilds/services/warehouse.py

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from django.db import transaction
from django.db.models import F

import guilds.constants as guild_constants
from core.exceptions import GuildMembershipError, GuildWarehouseError, InsufficientSpaceError
from gameplay.models import ItemTemplate, Manor, ResourceEvent
from gameplay.services.inventory.core import add_item_to_inventory_locked
from gameplay.services.resources import grant_resources_locked

from ..models import Guild, GuildExchangeLog, GuildExchangeRequest, GuildMember, GuildWarehouse
from .utils import lock_active_member_for_guild
from .warehouse_config import get_technology_production_items, get_weekly_personal_limit
from .warehouse_display import (  # noqa: F401
    GUILD_ASSET_STATIC_IMAGE_PATHS,
    ITEM_TEMPLATES_PATH,
    MANOR_RESOURCE_ITEM_KEYS,
    NON_EXCHANGEABLE_GUILD_RESOURCE_KEYS,
    PROJECTED_RESOURCE_KEYS,
    PROJECTED_RESOURCE_LABELS,
    REAL_GUILD_RESOURCE_ITEM_KEYS,
    WAREHOUSE_ITEM_LABELS,
    WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS,
    _get_item_display_image_url,
    _get_item_display_meta,
    _get_projected_resource_exchange_cost,
    _get_projected_resource_quantity,
    _is_free_guild_battle_reward_item,
    _is_projected_resource_item,
    _is_projected_warehouse_listing_item,
    _is_real_guild_resource_item,
    _load_item_display_catalog,
    _resolve_fallback_item_image_url,
    calculate_resource_exchange_cost,
    ensure_guild_item_exchangeable_key,
    get_item_display_image_url,
    get_item_rarity_map,
    get_resource_exchange_unit,
    get_technology_daily_output_display,
    is_free_guild_battle_reward_item,
    is_resource_exchange_item,
    is_warehouse_item_exchangeable,
    resolve_warehouse_item_display_meta,
    resolve_warehouse_item_display_name,
    resolve_warehouse_item_display_name_with_db,
)
from .warehouse_queries import (  # noqa: F401
    _build_projected_resource_item,
    _get_current_week_start_at,
    get_exchange_logs,
    get_guild_material_balances,
    get_member_weekly_exchange_quantities,
    get_member_weekly_exchange_quantity,
    get_warehouse_items,
)

logger = logging.getLogger(__name__)


def _validate_positive_int_quantity(quantity: Any, error_message: str) -> None:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise GuildWarehouseError(error_message)


def add_item_to_warehouse(
    guild: Guild,
    item_key: str,
    quantity: int,
    contribution_cost: int,
    *,
    count_as_production: bool = True,
    preserve_existing_cost: bool = False,
) -> None:
    """添加物品到帮会仓库（使用 F() 表达式并发安全累加）。"""
    _validate_positive_int_quantity(quantity, "产出数量必须为正整数")
    if isinstance(contribution_cost, bool) or not isinstance(contribution_cost, int) or contribution_cost < 0:
        raise GuildWarehouseError("兑换成本不能为负数")

    updates: dict[str, Any] = {
        "quantity": F("quantity") + quantity,
    }
    if not preserve_existing_cost:
        updates["contribution_cost"] = contribution_cost
    if count_as_production:
        updates["total_produced"] = F("total_produced") + quantity

    # 并发消费端可能在 get_or_create 与 update 之间将零库存行删除，检测到 0 行命中后重试
    for _ in range(3):
        try:
            warehouse_item, _created = GuildWarehouse.objects.get_or_create(
                guild=guild,
                item_key=item_key,
                defaults={"contribution_cost": contribution_cost},
            )
        except GuildWarehouse.DoesNotExist:
            continue

        updated = GuildWarehouse.objects.filter(pk=warehouse_item.pk).update(**updates)
        if updated:
            return

    raise GuildWarehouseError("帮会仓库入库并发冲突，请重试")


def _get_or_create_item_template_for_exchange(item_key: str) -> ItemTemplate | None:
    from gameplay.models import ItemTemplate as ItemTemplateModel

    try:
        template = ItemTemplateModel.objects.get(key=item_key)
    except ItemTemplateModel.DoesNotExist:
        template = None

    display_meta = _get_item_display_meta(item_key)
    if template is not None:
        if display_meta:
            update_fields = []
            field_updates = {
                "name": display_meta["name"],
                "description": display_meta.get("description", ""),
                "effect_type": display_meta.get("effect_type", ItemTemplateModel.EffectType.RESOURCE_PACK),
                "effect_payload": display_meta.get("effect_payload", {}),
                "icon": display_meta.get("icon", ""),
                "rarity": display_meta.get("rarity", "gray"),
                "tradeable": bool(display_meta.get("tradeable", False)),
                "price": int(display_meta.get("price", 0) or 0),
                "storage_space": int(display_meta.get("storage_space", 1) or 1),
                "is_usable": bool(display_meta.get("is_usable", False)),
            }
            for field_name, field_value in field_updates.items():
                if getattr(template, field_name) != field_value:
                    setattr(template, field_name, field_value)
                    update_fields.append(field_name)
            if update_fields:
                template.save(update_fields=update_fields)
        return template

    if not display_meta:
        return None

    template, _created = ItemTemplateModel.objects.update_or_create(
        key=item_key,
        defaults={
            "name": display_meta["name"],
            "description": display_meta.get("description", ""),
            "effect_type": display_meta.get("effect_type", ItemTemplateModel.EffectType.RESOURCE_PACK),
            "effect_payload": display_meta.get("effect_payload", {}),
            "icon": display_meta.get("icon", ""),
            "rarity": display_meta.get("rarity", "gray"),
            "tradeable": bool(display_meta.get("tradeable", False)),
            "price": int(display_meta.get("price", 0) or 0),
            "storage_space": int(display_meta.get("storage_space", 1) or 1),
            "is_usable": bool(display_meta.get("is_usable", False)),
        },
    )
    return template


def _should_exchange_projected_resource_item(*, guild: Guild, item_key: str) -> bool:
    if item_key in PROJECTED_RESOURCE_KEYS:
        return True
    if item_key not in REAL_GUILD_RESOURCE_ITEM_KEYS:
        return False
    if GuildWarehouse.objects.filter(guild=guild, item_key=item_key, quantity__gt=0).exists():
        return False
    return _get_projected_resource_quantity(guild, item_key) > 0


def _validate_weekly_personal_limit(member: GuildMember, item_key: str, quantity: int) -> None:
    weekly_limit = get_weekly_personal_limit(item_key)
    if weekly_limit <= 0:
        return
    used_quantity = get_member_weekly_exchange_quantity(member, item_key)
    if used_quantity + quantity <= weekly_limit:
        return
    if used_quantity >= weekly_limit:
        raise GuildWarehouseError(f"本周该物品兑换数量已达上限（{weekly_limit} 件）")
    remaining = max(0, weekly_limit - used_quantity)
    raise GuildWarehouseError(f"本周该物品剩余可兑换{remaining}件")


def _grant_exchanged_item_locked(manor: Manor, item_key: str, template: Any, quantity: int) -> None:
    if item_key in MANOR_RESOURCE_ITEM_KEYS:
        credited, _overflow = grant_resources_locked(
            manor,
            {item_key: quantity},
            note="帮会仓库兑换",
            reason=ResourceEvent.Reason.TASK_REWARD,
            sync_production=False,
        )
        if int(credited.get(item_key, 0) or 0) < quantity:
            raise GuildWarehouseError("庄园容量不足，兑换失败")
        return

    _grant_inventory_item_to_manor_locked(manor, template, quantity)


def _grant_inventory_item_to_manor_locked(manor: Manor, template: Any, quantity: int) -> None:
    try:
        add_item_to_inventory_locked(
            manor,
            template.key,
            quantity,
            template=template,
            is_bound=True,
        )
    except InsufficientSpaceError as exc:
        raise GuildWarehouseError(str(exc)) from exc


def _execute_projected_resource_exchange_locked(
    manor_locked: Manor,
    guild_locked: Guild,
    member_locked: GuildMember,
    item_key: str,
    quantity: int,
    *,
    reviewed_by: Any = None,
    is_whitelist: bool = False,
) -> GuildExchangeLog:
    member_locked.reset_daily_limits()

    if member_locked.daily_exchange_count >= guild_constants.DAILY_EXCHANGE_LIMIT:
        raise GuildWarehouseError(f"今日兑换次数已达上限（{guild_constants.DAILY_EXCHANGE_LIMIT}次）")

    _validate_weekly_personal_limit(member_locked, item_key, quantity)

    available_quantity = _get_projected_resource_quantity(guild_locked, item_key)
    if available_quantity < quantity:
        raise GuildWarehouseError(f"库存不足，剩余{available_quantity}件")

    total_cost = calculate_resource_exchange_cost(item_key, quantity)
    if member_locked.current_contribution < total_cost:
        raise GuildWarehouseError(f"贡献度不足，需要{total_cost}贡献")

    updated_member = GuildMember.objects.filter(
        pk=member_locked.pk,
        current_contribution__gte=total_cost,
    ).update(
        current_contribution=F("current_contribution") - total_cost,
        daily_exchange_count=F("daily_exchange_count") + 1,
    )
    if not updated_member:
        raise GuildWarehouseError("贡献度扣除失败，请重试")

    updated_guild = Guild.objects.filter(pk=guild_locked.pk, **{f"{item_key}__gte": quantity}).update(
        **{item_key: F(item_key) - quantity}
    )
    if not updated_guild:
        raise GuildWarehouseError("库存不足，兑换失败")

    template = None
    if item_key not in MANOR_RESOURCE_ITEM_KEYS:
        try:
            template = ItemTemplate.objects.get(key=item_key)
        except ItemTemplate.DoesNotExist as exc:
            raise GuildWarehouseError("物品不存在") from exc
    _grant_exchanged_item_locked(manor_locked, item_key, template, quantity)

    return GuildExchangeLog.objects.create(
        guild=guild_locked,
        member=member_locked,
        item_key=item_key,
        quantity=quantity,
        contribution_cost=total_cost,
        reviewed_by=reviewed_by,
        is_whitelist=is_whitelist,
    )


def spend_guild_warehouse_items_locked(
    guild: Guild, item_costs: Mapping[str, Any], *, error_prefix: str = "帮会"
) -> dict[str, int]:
    normalized_costs = {
        item_key: max(0, int(quantity or 0)) for item_key, quantity in item_costs.items() if int(quantity or 0) > 0
    }
    if not normalized_costs:
        return {}

    warehouse_rows = {
        row.item_key: row
        for row in GuildWarehouse.objects.select_for_update().filter(guild=guild, item_key__in=normalized_costs.keys())
    }

    for item_key, quantity in normalized_costs.items():
        available = int(getattr(warehouse_rows.get(item_key), "quantity", 0) or 0)
        if available < quantity:
            item_label = WAREHOUSE_ITEM_LABELS.get(item_key, "对应物品")
            raise GuildWarehouseError(f"{error_prefix}{item_label}不足，需要{quantity}")

    for item_key, quantity in normalized_costs.items():
        warehouse_row = warehouse_rows[item_key]
        updated = GuildWarehouse.objects.filter(pk=warehouse_row.pk, quantity__gte=quantity).update(
            quantity=F("quantity") - quantity,
            total_exchanged=F("total_exchanged") + quantity,
        )
        if not updated:
            item_label = WAREHOUSE_ITEM_LABELS.get(item_key, "对应物品")
            raise GuildWarehouseError(f"{error_prefix}{item_label}不足，需要{quantity}")
        GuildWarehouse.objects.filter(pk=warehouse_row.pk, quantity=0).delete()

    return normalized_costs


def _execute_warehouse_item_exchange_locked(
    manor_locked: Manor,
    guild_locked: Guild,
    member_locked: GuildMember,
    item_key: str,
    quantity: int,
    *,
    reviewed_by: Any = None,
    is_whitelist: bool = False,
) -> GuildExchangeLog:
    requires_inventory_template = item_key not in MANOR_RESOURCE_ITEM_KEYS

    member_locked.reset_daily_limits()

    if member_locked.daily_exchange_count >= guild_constants.DAILY_EXCHANGE_LIMIT:
        raise GuildWarehouseError(f"今日兑换次数已达上限（{guild_constants.DAILY_EXCHANGE_LIMIT}次）")

    _validate_weekly_personal_limit(member_locked, item_key, quantity)

    warehouse_item = (
        GuildWarehouse.objects.select_for_update().filter(guild=member_locked.guild, item_key=item_key).first()
    )

    if not warehouse_item:
        raise GuildWarehouseError("物品不存在")

    if warehouse_item.quantity < quantity:
        raise GuildWarehouseError(f"库存不足，剩余{warehouse_item.quantity}件")

    total_cost = (
        calculate_resource_exchange_cost(item_key, quantity)
        if is_resource_exchange_item(item_key)
        else warehouse_item.contribution_cost * quantity
    )
    if member_locked.current_contribution < total_cost:
        raise GuildWarehouseError(f"贡献度不足，需要{total_cost}贡献")

    template = None
    if requires_inventory_template:
        template = _get_or_create_item_template_for_exchange(item_key)
        if template is None:
            raise GuildWarehouseError("物品不存在")
        if not is_warehouse_item_exchangeable(
            item_key,
            template=template,
            contribution_cost=warehouse_item.contribution_cost,
        ):
            raise GuildWarehouseError("此物品暂不可在帮会仓库中兑换")

    updated_member = GuildMember.objects.filter(
        pk=member_locked.pk,
        current_contribution__gte=total_cost,
    ).update(
        current_contribution=F("current_contribution") - total_cost,
        daily_exchange_count=F("daily_exchange_count") + 1,
    )
    if not updated_member:
        raise GuildWarehouseError("贡献度扣除失败，请重试")

    updated_wh = GuildWarehouse.objects.filter(pk=warehouse_item.pk, quantity__gte=quantity).update(
        quantity=F("quantity") - quantity,
        total_exchanged=F("total_exchanged") + quantity,
    )
    if not updated_wh:
        raise GuildWarehouseError("库存不足，兑换失败")

    GuildWarehouse.objects.filter(pk=warehouse_item.pk, quantity=0).delete()
    _grant_exchanged_item_locked(manor_locked, item_key, template, quantity)

    return GuildExchangeLog.objects.create(
        guild=member_locked.guild,
        member=member_locked,
        item_key=item_key,
        quantity=quantity,
        contribution_cost=total_cost,
        reviewed_by=reviewed_by,
        is_whitelist=is_whitelist,
    )


def execute_exchange_locked(
    manor_locked: Manor,
    guild_locked: Guild,
    member_locked: GuildMember,
    item_key: str,
    quantity: int,
    *,
    reviewed_by: Any = None,
    is_whitelist: bool = False,
) -> GuildExchangeLog:
    """在已持 Manor -> Guild -> GuildMember 锁的事务内原子发放任意帮会仓库物品或铁骑。"""
    from guilds.services.membership_history import ensure_member_tenure_eligible

    ensure_member_tenure_eligible(
        member_locked,
        min_seconds=guild_constants.GUILD_WAREHOUSE_EXCHANGE_MIN_MEMBERSHIP_SECONDS,
        action_label="兑换帮会仓库物资",
        error_cls=GuildWarehouseError,
    )
    if item_key == "bloodthirsty_cavalry":
        from .cavalry import execute_cavalry_exchange_locked

        return execute_cavalry_exchange_locked(
            manor_locked,
            guild_locked,
            member_locked,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )
    ensure_guild_item_exchangeable_key(item_key)
    _validate_positive_int_quantity(quantity, "兑换数量必须为正整数")
    if is_resource_exchange_item(item_key):
        calculate_resource_exchange_cost(item_key, quantity)
    if _should_exchange_projected_resource_item(guild=guild_locked, item_key=item_key):
        return _execute_projected_resource_exchange_locked(
            manor_locked,
            guild_locked,
            member_locked,
            item_key,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )
    return _execute_warehouse_item_exchange_locked(
        manor_locked,
        guild_locked,
        member_locked,
        item_key,
        quantity,
        reviewed_by=reviewed_by,
        is_whitelist=is_whitelist,
    )


def exchange_item(
    member: GuildMember,
    item_key: str,
    quantity: int = 1,
    *,
    reviewed_by: Any = None,
    is_whitelist: bool = False,
) -> None:
    """兑换帮会仓库物品（锁定顺序：Manor -> Guild -> GuildMember -> GuildWarehouse）。"""
    if item_key == "bloodthirsty_cavalry":
        from .cavalry import exchange_guild_cavalry

        exchange_guild_cavalry(member, quantity, reviewed_by=reviewed_by, is_whitelist=is_whitelist)
        return
    ensure_guild_item_exchangeable_key(item_key)
    _validate_positive_int_quantity(quantity, "兑换数量必须为正整数")

    if is_resource_exchange_item(item_key):
        calculate_resource_exchange_cost(item_key, quantity)

    with transaction.atomic():
        manor_locked = Manor.objects.select_for_update().get(user=member.user)
        guild_locked = Guild.objects.select_for_update().get(pk=member.guild_id)

        try:
            member_locked = lock_active_member_for_guild(member, model=GuildMember)
        except GuildMembershipError as exc:
            raise GuildWarehouseError(str(exc)) from exc
        member_locked.guild = guild_locked

        execute_exchange_locked(
            manor_locked,
            guild_locked,
            member_locked,
            item_key,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )


def _produce_items_for_technology(guild: Guild, tech_key: str, tech_level: int) -> None:
    items = get_technology_production_items(tech_key, tech_level)
    for item in items:
        add_item_to_warehouse(guild, item.item_key, item.quantity, item.contribution_cost)


def produce_technology_items(guild: Guild, tech_key: str, tech_level: int) -> None:
    """按科技树节点的等级配置产出帮会仓库物品。"""
    _produce_items_for_technology(guild, tech_key, tech_level)


def produce_equipment(guild: Guild, tech_level: int) -> None:
    """装备锻造科技产出装备。"""
    _produce_items_for_technology(guild, "equipment_forge", tech_level)


def produce_experience_items(guild: Guild, tech_level: int) -> None:
    """经验炼制科技产出技能书箱。"""
    _produce_items_for_technology(guild, "experience_refine", tech_level)


def submit_exchange_request(
    member: GuildMember,
    item_key: str,
    quantity: int = 1,
    note: str = "",
) -> GuildExchangeRequest | GuildExchangeLog:
    """提交帮会资产领用/兑换申请；命中白名单时免审批直接发放。"""
    from .exchange_requests import submit_exchange_request as _submit_exchange_request

    return _submit_exchange_request(member, item_key, quantity=quantity, note=note)
