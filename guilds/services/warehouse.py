# guilds/services/warehouse.py

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

import guilds.constants as guild_constants
from core.exceptions import GuildMembershipError, GuildWarehouseError, InsufficientSpaceError
from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data
from gameplay.models import ItemTemplate, Manor, ResourceEvent
from gameplay.services.inventory.core import add_item_to_inventory_locked
from gameplay.services.resources import grant_resources_locked

from ..models import Guild, GuildExchangeLog, GuildExchangeRequest, GuildExchangeWhitelist, GuildMember, GuildWarehouse
from .utils import lock_active_member_for_guild
from .warehouse_config import (
    get_tech_production,
    get_technology_production_config_key,
    get_technology_production_items,
    get_warehouse_production_item_keys,
    get_weekly_personal_limit,
)

PROJECTED_RESOURCE_KEYS = ("silver",)
REAL_GUILD_RESOURCE_ITEM_KEYS = ("grain", "gold_bar")
MANOR_RESOURCE_ITEM_KEYS = ("silver", "grain")
WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS = PROJECTED_RESOURCE_KEYS + REAL_GUILD_RESOURCE_ITEM_KEYS
PROJECTED_RESOURCE_LABELS = {
    "silver": "银两",
    "grain": "粮食",
    "gold_bar": "金条",
}
WAREHOUSE_ITEM_LABELS = {
    **PROJECTED_RESOURCE_LABELS,
    "red_ruby": "红宝石",
    "bloodthirsty_cavalry": "嗜血铁骑",
}
GUILD_ASSET_STATIC_IMAGE_PATHS = {
    "guild_slave_card": "images/guild_item_icons/guild_slave_card.webp",
    "guild_theft_card": "images/guild_item_icons/guild_theft_card.webp",
    "guild_injury_card": "images/guild_item_icons/guild_injury_card.webp",
    "guild_grain_boost_card": "images/guild_item_icons/guild_grain_boost_card.webp",
    "guild_silver_boost_card": "images/guild_item_icons/guild_silver_boost_card.webp",
    "guild_sheep_wrath": "images/guild_item_icons/guild_sheep_wrath.webp",
    "equip_bailongju": "images/guild_item_icons/equip_bailongju_centered.webp",
    "equip_jinjingbailongju": "images/guild_item_icons/equip_bailongju_centered.webp",
    "equip_zhuidian": "images/guild_item_icons/equip_zhuidian_centered.webp",
    "equip_shandianqiulongju": "images/guild_item_icons/equip_zhuidian_centered.webp",
}

logger = logging.getLogger(__name__)
ITEM_TEMPLATES_PATH = settings.BASE_DIR / "data" / "item_templates.yaml"


@lru_cache(maxsize=1)
def _load_item_display_catalog() -> dict[str, dict[str, Any]]:
    raw = load_yaml_data(ITEM_TEMPLATES_PATH, logger=logger, context="item templates", default={})
    root = ensure_mapping(raw, logger=logger, context="item templates root")
    items = ensure_list(root.get("items"), logger=logger, context="item templates.items")

    catalog: dict[str, dict[str, Any]] = {}
    for entry_raw in items:
        entry = ensure_mapping(entry_raw, logger=logger, context="item templates.item")
        key = str(entry.get("key") or "").strip()
        if not key:
            continue
        catalog[key] = {
            "name": str(entry.get("name") or "未知物品").strip() or "未知物品",
            "description": str(entry.get("description") or "").strip(),
            "effect_type": str(entry.get("effect_type") or ItemTemplate.EffectType.RESOURCE_PACK).strip(),
            "effect_payload": entry.get("effect_payload") or {},
            "icon": str(entry.get("icon") or "").strip(),
            "image": str(entry.get("image") or "").strip(),
            "rarity": str(entry.get("rarity") or "gray").strip(),
            "tradeable": bool(entry.get("tradeable", False)),
            "price": int(entry.get("price", 0) or 0),
            "storage_space": int(entry.get("storage_space", 1) or 1),
            "is_usable": bool(entry.get("is_usable", False)),
        }
    return catalog


def _get_item_display_meta(item_key: str) -> dict[str, Any]:
    if item_key == "bloodthirsty_cavalry":
        from .cavalry import CAVALRY_DESCRIPTION, CAVALRY_NAME

        return {"name": CAVALRY_NAME, "description": CAVALRY_DESCRIPTION, "is_usable": True}
    return _load_item_display_catalog().get(str(item_key or "").strip(), {})


def resolve_warehouse_item_display_meta(item_key: str) -> dict[str, Any]:
    """对外暴露物品展示元信息查询。"""
    return _get_item_display_meta(item_key)


def resolve_warehouse_item_display_name(
    item_key: str,
    template_names: Mapping[str, str] | None = None,
) -> str:
    """解析仓库物品中文显示名称，未知 key 统一回退为未知物品。"""
    normalized_key = str(item_key or "").strip()
    display_meta = _get_item_display_meta(normalized_key)
    candidates = (
        WAREHOUSE_ITEM_LABELS.get(normalized_key),
        display_meta.get("name"),
        (template_names or {}).get(normalized_key),
    )
    return next(
        (
            str(candidate).strip()
            for candidate in candidates
            if candidate and str(candidate).strip() and str(candidate).strip() != normalized_key
        ),
        "未知物品",
    )


def resolve_warehouse_item_display_name_with_db(item_key: str) -> str:
    """单物品名称解析：优先查静态标签与 YAML，缺失时回查 ItemTemplate。"""
    normalized_key = str(item_key or "").strip()
    resolved = resolve_warehouse_item_display_name(normalized_key)
    if resolved != "未知物品" or not normalized_key:
        return resolved
    template_name = ItemTemplate.objects.filter(key=normalized_key).values_list("name", flat=True).first()
    if template_name:
        return resolve_warehouse_item_display_name(normalized_key, {normalized_key: template_name})
    return resolved


def get_item_rarity_map(item_keys: Iterable[str]) -> dict[str, str]:
    """批量读取物品稀有度，优先使用模板数据并回退到 YAML 配置。"""
    normalized_keys = {str(item_key or "").strip() for item_key in item_keys if str(item_key or "").strip()}
    if not normalized_keys:
        return {}

    template_rarities = dict(ItemTemplate.objects.filter(key__in=normalized_keys).values_list("key", "rarity"))
    catalog = _load_item_display_catalog()
    return {
        item_key: str(template_rarities.get(item_key) or catalog.get(item_key, {}).get("rarity") or "gray").strip()
        or "gray"
        for item_key in normalized_keys
    }


@lru_cache(maxsize=512)
def _resolve_fallback_item_image_url(source_name: str, storage_location: str, storage_class_name: str) -> str:
    """缓存回退媒体图标的存在性探测，避免每次帮会仓库渲染对同一文件名重复 stat()。"""
    _ = (storage_location, storage_class_name)
    image_paths = (f"items/{Path(source_name).stem}.webp", f"items/{source_name}")
    for image_path in image_paths:
        if default_storage.exists(image_path):
            try:
                return default_storage.url(image_path)
            except ValueError:
                return ""
    return ""


def get_item_display_image_url(item_key: str, template: ItemTemplate | None, display_meta: Mapping[str, Any]) -> str:
    static_image_path = GUILD_ASSET_STATIC_IMAGE_PATHS.get(item_key)
    if static_image_path:
        try:
            return staticfiles_storage.url(static_image_path)
        except ValueError:
            pass

    image = getattr(template, "image", None)
    if image and getattr(image, "name", ""):
        try:
            return image.url
        except ValueError:
            pass

    image_filename = str(display_meta.get("image") or "").strip()
    if not image_filename and item_key == "silver":
        image_filename = "resource_pack_silver.png"
    if not image_filename:
        return ""

    source_name = Path(image_filename).name
    storage_location = str(getattr(default_storage, "location", "") or "")
    storage_class_name = type(default_storage).__name__
    return _resolve_fallback_item_image_url(source_name, storage_location, storage_class_name)


_get_item_display_image_url = get_item_display_image_url


def get_technology_daily_output_display(tech_key: str, tech_level: int) -> str | None:
    """使用真实仓库产出配置生成科技产出文案。"""
    production_config_key = get_technology_production_config_key(tech_key)
    if production_config_key is None:
        return None

    production = get_tech_production(production_config_key)
    if production is None or not production.levels:
        return "暂无产出"

    display_level = min(max(1, int(tech_level)), max(production.levels))
    items = production.get_items(display_level)
    if not items:
        return "暂无产出"

    output_parts = []
    for item in items:
        display_meta = _get_item_display_meta(item.item_key)
        item_name = str(display_meta.get("name") or item.item_key)
        output_parts.append(f"{item_name} ×{item.quantity}")
    return "、".join(output_parts)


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
    """
    添加物品到帮会仓库

    Args:
        guild: Guild对象
        item_key: 物品key
        quantity: 数量
        contribution_cost: 兑换成本（贡献度）
        count_as_production: 是否计入总产出统计
        preserve_existing_cost: 为 True 且传入 contribution_cost == 0 时保留已有行的兑换成本
    """
    _validate_positive_int_quantity(quantity, "产出数量必须为正整数")
    if isinstance(contribution_cost, bool) or not isinstance(contribution_cost, int) or contribution_cost < 0:
        raise GuildWarehouseError("兑换成本不能为负数")

    # 使用 F() 表达式避免并发下读-改-写丢失更新；当保留已有成本且入库成本为 0 时不覆盖已有正成本
    updates: dict[str, Any] = {
        "quantity": F("quantity") + quantity,
    }
    if not (preserve_existing_cost and contribution_cost == 0):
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

    raise GuildWarehouseError("帮会资产入库并发冲突，请重试")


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


def _is_projected_resource_item(item_key: str) -> bool:
    return item_key in PROJECTED_RESOURCE_KEYS


def _get_projected_resource_quantity(guild: Guild, item_key: str) -> int:
    if item_key not in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS:
        return 0
    return max(0, int(getattr(guild, item_key, 0) or 0))


def _get_projected_resource_exchange_cost(item_key: str) -> int:
    return max(0, int(guild_constants.CONTRIBUTION_RATES.get(item_key, 0) or 0))


def is_resource_exchange_item(item_key: str) -> bool:
    return item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS


def get_resource_exchange_unit(item_key: str) -> int:
    if not is_resource_exchange_item(item_key):
        return 1
    return max(1, int(guild_constants.CONTRIBUTION_UNITS.get(item_key, 1) or 1))


def calculate_resource_exchange_cost(item_key: str, quantity: int) -> int:
    unit = get_resource_exchange_unit(item_key)
    if quantity % unit:
        label = PROJECTED_RESOURCE_LABELS.get(item_key, item_key)
        raise GuildWarehouseError(f"{label}兑换数量必须是{unit}的整数倍")
    return (quantity // unit) * _get_projected_resource_exchange_cost(item_key)


def _is_projected_warehouse_listing_item(item_key: str) -> bool:
    return item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS


def _is_real_guild_resource_item(item_key: str) -> bool:
    return item_key in REAL_GUILD_RESOURCE_ITEM_KEYS


def is_free_guild_battle_reward_item(*, template: Any, contribution_cost: int) -> bool:
    if template is None or max(0, int(contribution_cost or 0)) != 0:
        return False
    effect_type = str(getattr(template, "effect_type", "") or "")
    return str(getattr(template, "key", "") or "") == "experience_fruit" or effect_type.startswith("equip_")


_is_free_guild_battle_reward_item = is_free_guild_battle_reward_item


def _should_exchange_projected_resource_item(*, guild: Guild, item_key: str) -> bool:
    if item_key in PROJECTED_RESOURCE_KEYS:
        return True
    if item_key not in REAL_GUILD_RESOURCE_ITEM_KEYS:
        return False
    if GuildWarehouse.objects.filter(guild=guild, item_key=item_key, quantity__gt=0).exists():
        return False
    return _get_projected_resource_quantity(guild, item_key) > 0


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


def _validate_weekly_personal_limit(member: GuildMember, item_key: str, quantity: int) -> None:
    weekly_limit = get_weekly_personal_limit(item_key)
    if weekly_limit <= 0:
        return
    used_quantity = get_member_weekly_exchange_quantity(member, item_key)
    if used_quantity + quantity <= weekly_limit:
        return
    if used_quantity >= weekly_limit:
        raise GuildWarehouseError(f"本周该物品兑换次数已达上限（{weekly_limit}件）")
    remaining = max(0, weekly_limit - used_quantity)
    raise GuildWarehouseError(f"本周该物品剩余可兑换{remaining}件")


def _grant_exchanged_item_locked(manor: Manor, item_key: str, template: Any, quantity: int) -> None:
    if item_key in MANOR_RESOURCE_ITEM_KEYS:
        credited, _overflow = grant_resources_locked(
            manor,
            {item_key: quantity},
            note="帮会资产兑换",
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

    exchange_log = GuildExchangeLog.objects.create(
        guild=guild_locked,
        member=member_locked,
        item_key=item_key,
        quantity=quantity,
        contribution_cost=total_cost,
        reviewed_by=reviewed_by,
        is_whitelist=is_whitelist,
    )
    return exchange_log


def _exchange_projected_resource_item(
    member: GuildMember,
    item_key: str,
    quantity: int,
    *,
    reviewed_by: Any = None,
    is_whitelist: bool = False,
) -> None:
    with transaction.atomic():
        # 与帮会捐献保持一致的锁顺序，避免资源互转路径死锁。
        manor_locked = Manor.objects.select_for_update().get(user=member.user)
        guild_locked = Guild.objects.select_for_update().get(pk=member.guild_id)
        try:
            member_locked = lock_active_member_for_guild(member, model=GuildMember)
        except GuildMembershipError as exc:
            raise GuildWarehouseError(str(exc)) from exc
        _execute_projected_resource_exchange_locked(
            manor_locked,
            guild_locked,
            member_locked,
            item_key,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )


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

    # 重置每日限制（必须在锁内执行，避免并发下穿透每日上限）
    member_locked.reset_daily_limits()

    if member_locked.daily_exchange_count >= guild_constants.DAILY_EXCHANGE_LIMIT:
        raise GuildWarehouseError(f"今日兑换次数已达上限（{guild_constants.DAILY_EXCHANGE_LIMIT}次）")

    _validate_weekly_personal_limit(member_locked, item_key, quantity)

    # 锁定仓库物品并验证库存
    warehouse_item = (
        GuildWarehouse.objects.select_for_update().filter(guild=member_locked.guild, item_key=item_key).first()
    )

    if not warehouse_item:
        raise GuildWarehouseError("物品不存在")

    if warehouse_item.quantity < quantity:
        raise GuildWarehouseError(f"库存不足，剩余{warehouse_item.quantity}件")

    # 计算总成本并验证贡献度
    total_cost = (
        calculate_resource_exchange_cost(item_key, quantity)
        if is_resource_exchange_item(item_key)
        else warehouse_item.contribution_cost * quantity
    )
    if member_locked.current_contribution < total_cost:
        raise GuildWarehouseError(f"贡献度不足，需要{total_cost}贡献")

    template = None
    if requires_inventory_template:
        # 仅在兑换基础校验通过后物化模板，避免失败兑换留下额外写入。
        template = _get_or_create_item_template_for_exchange(item_key)
        if template is None:
            raise GuildWarehouseError("物品不存在")
        can_claim_free_battle_reward = _is_free_guild_battle_reward_item(
            template=template,
            contribution_cost=warehouse_item.contribution_cost,
        )
        if (
            not _is_real_guild_resource_item(item_key)
            and not template.is_usable
            and not can_claim_free_battle_reward
            and item_key not in get_warehouse_production_item_keys()
        ):
            raise GuildWarehouseError("此物品不可在帮会资产中直接使用")

    # 使用F()表达式扣除贡献度和增加兑换次数
    updated_member = GuildMember.objects.filter(
        pk=member_locked.pk,
        current_contribution__gte=total_cost,
    ).update(
        current_contribution=F("current_contribution") - total_cost,
        daily_exchange_count=F("daily_exchange_count") + 1,
    )

    if not updated_member:
        raise GuildWarehouseError("贡献度扣除失败，请重试")

    # 使用F()表达式扣除仓库库存并记录兑换量
    updated_wh = GuildWarehouse.objects.filter(pk=warehouse_item.pk, quantity__gte=quantity).update(
        quantity=F("quantity") - quantity,
        total_exchanged=F("total_exchanged") + quantity,
    )

    if not updated_wh:
        raise GuildWarehouseError("库存不足，兑换失败")

    # 清理零库存记录（使用条件删除避免竞态条件）
    GuildWarehouse.objects.filter(pk=warehouse_item.pk, quantity=0).delete()

    # 沿用已持有的Manor锁完成发放
    _grant_exchanged_item_locked(manor_locked, item_key, template, quantity)

    exchange_log = GuildExchangeLog.objects.create(
        guild=member_locked.guild,
        member=member_locked,
        item_key=item_key,
        quantity=quantity,
        contribution_cost=total_cost,
        reviewed_by=reviewed_by,
        is_whitelist=is_whitelist,
    )
    return exchange_log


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
    """
    兑换帮会仓库物品（并发安全版本 + 修复字段错误）

    使用数据库行锁和F()表达式确保并发安全：
    - 锁定Manor并与捐赠路径保持一致的共享锁顺序
    - 锁定GuildMember防止贡献度透支
    - 锁定GuildWarehouse防止物品超卖
    - 锁定InventoryItem防止物品发放时的并发冲突

    Args:
        member: GuildMember对象
        item_key: 物品key
        quantity: 兑换数量
        reviewed_by: 审批人（可选，领用审批通过时传入）
        is_whitelist: 是否为白名单免审批发放

    Raises:
        GuildWarehouseError: 验证失败
    """
    if item_key == "bloodthirsty_cavalry":
        from .cavalry import exchange_guild_cavalry

        exchange_guild_cavalry(member, quantity, reviewed_by=reviewed_by, is_whitelist=is_whitelist)
        return
    _validate_positive_int_quantity(quantity, "兑换数量必须为正整数")

    if is_resource_exchange_item(item_key):
        calculate_resource_exchange_cost(item_key, quantity)

    if _should_exchange_projected_resource_item(guild=member.guild, item_key=item_key):
        _exchange_projected_resource_item(
            member,
            item_key,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )
        return

    # 并发安全的事务处理
    # 锁定顺序：Manor -> Guild -> GuildMember -> GuildWarehouse
    with transaction.atomic():
        # 与帮会捐赠保持一致的共享锁顺序，避免 Manor/GuildMember 交叉等待。
        manor_locked = Manor.objects.select_for_update().get(user=member.user)
        guild_locked = Guild.objects.select_for_update().get(pk=member.guild_id)

        # 步骤1：锁定成员并验证兑换次数和贡献度
        try:
            member_locked = lock_active_member_for_guild(member, model=GuildMember)
        except GuildMembershipError as exc:
            raise GuildWarehouseError(str(exc)) from exc
        member_locked.guild = guild_locked

        _execute_warehouse_item_exchange_locked(
            manor_locked,
            guild_locked,
            member_locked,
            item_key,
            quantity,
            reviewed_by=reviewed_by,
            is_whitelist=is_whitelist,
        )


def _produce_items_for_technology(guild: Guild, tech_key: str, tech_level: int) -> None:
    """
    通用科技产出函数（使用YAML配置）

    Args:
        guild: Guild对象
        tech_key: 帮会科技标识符
        tech_level: 科技等级
    """
    items = get_technology_production_items(tech_key, tech_level)
    for item in items:
        add_item_to_warehouse(guild, item.item_key, item.quantity, item.contribution_cost)


def produce_technology_items(guild: Guild, tech_key: str, tech_level: int) -> None:
    """按科技树节点的等级配置产出帮会仓库物品。"""
    _produce_items_for_technology(guild, tech_key, tech_level)


def produce_equipment(guild: Guild, tech_level: int) -> None:
    """
    装备锻造科技产出装备

    Args:
        guild: Guild对象
        tech_level: 科技等级
    """
    _produce_items_for_technology(guild, "equipment_forge", tech_level)


def produce_guard_items(guild: Guild, tech_level: int) -> None:
    """护院军备科技产出护院招募装备箱"""
    _produce_items_for_technology(guild, "guard_armory", tech_level)


def produce_experience_items(guild: Guild, tech_level: int) -> None:
    """
    经验炼制科技产出技能书箱

    Args:
        guild: Guild对象
        tech_level: 科技等级
    """
    _produce_items_for_technology(guild, "experience_refine", tech_level)


def produce_resource_packs(guild: Guild, tech_level: int) -> None:
    """
    资源补给科技产出资源包

    Args:
        guild: Guild对象
        tech_level: 科技等级
    """
    _produce_items_for_technology(guild, "resource_supply", tech_level)


def produce_soul_containers(guild: Guild, tech_level: int) -> None:
    """生产当前神秘学等级解锁的每日道具。"""
    _produce_items_for_technology(guild, "mysticism", tech_level)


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
    """
    获取帮会仓库物品列表，附加ItemTemplate信息（N+1查询优化版本 + 分页）

    Args:
        guild: Guild对象
        page: 当前页码（从1开始）
        per_page: 每页数量，默认50

    Returns:
        dict: 包含分页信息和物品列表的字典
            - items: 当前页物品列表
            - page: 当前页码
            - total_pages: 总页数
            - total_count: 总数量
            - has_previous: 是否有上一页
            - has_next: 是否有下一页
    """
    from django.core.paginator import Paginator

    from gameplay.utils.template_loader import get_item_templates_by_keys

    warehouse_items: list[Any] = list(
        GuildWarehouse.objects.filter(guild=guild, quantity__gt=0)
        .exclude(item_key="red_ruby")
        .order_by("-contribution_cost", "item_key")
    )

    existing_keys = {item.item_key for item in warehouse_items}
    for item_key in WAREHOUSE_LIST_PROJECTED_RESOURCE_KEYS:
        if item_key in existing_keys:
            continue
        projected_item = _build_projected_resource_item(guild, item_key, None)
        if projected_item is not None:
            warehouse_items.append(projected_item)

    warehouse_items.sort(key=lambda item: (-item.contribution_cost, item.item_key))

    paginator = Paginator(warehouse_items, per_page)
    page_obj = paginator.get_page(page)
    page_items = list(page_obj)

    # 查询2：批量预加载当前页需要的ItemTemplate，避免逐个查询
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
    if member is not None and limited_item_keys:
        week_start_at = _get_current_week_start_at()
        limited_set = set(limited_item_keys)
        for req in pending_requests:
            if req.item_key in limited_set and req.created_at >= week_start_at:
                weekly_used_by_key[req.item_key] = weekly_used_by_key.get(req.item_key, 0) + max(
                    0, int(req.quantity or 0)
                )

    # 在内存中关联模板信息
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
        if getattr(item, "is_projected", False):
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
        if getattr(item, "is_projected", False):
            item.is_usable = True
        elif _is_real_guild_resource_item(item.item_key):
            item.is_usable = True
        elif item.item_key in production_item_keys and display_meta:
            # 兑换只负责发到个人物品栏；坐骑、图纸等无需支持直接使用。
            item.is_usable = True
        elif _is_free_guild_battle_reward_item(
            template=item.template,
            contribution_cost=item.contribution_cost,
        ):
            item.is_usable = True
        else:
            # 如果找不到模板，标记为不可用（防止幽灵物品被兑换）
            item.is_usable = item.template.is_usable if item.template else bool(display_meta.get("is_usable", False))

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
            item.exchange_disabled_reason = "库存不足一个完整兑换单位"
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
                item.exchange_disabled_reason = "请先研究训练嗜血铁骑科技"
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
    }


def get_exchange_logs(guild: Guild, limit: int = 50) -> list[GuildExchangeLog]:
    """
    获取兑换日志

    Args:
        guild: Guild对象
        limit: 返回数量

    Returns:
        list[GuildExchangeLog]
    """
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


def submit_exchange_request(
    member: GuildMember,
    item_key: str,
    quantity: int = 1,
    note: str = "",
) -> GuildExchangeRequest | GuildExchangeLog:
    """提交帮会资产领用/兑换申请；命中白名单时免审批直接发放。"""
    from .exchange_requests import submit_exchange_request as _submit_exchange_request

    return _submit_exchange_request(member, item_key, quantity=quantity, note=note)
