"""
商铺交易服务
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List

from django.db import transaction
from django.db.models import Case, F, IntegerField, Q, When
from django.utils import timezone

from core.exceptions import (
    InsufficientResourceError,
    InsufficientSilverError,
    InsufficientStockError,
    ItemInsufficientError,
    ItemNotConfiguredError,
    ItemNotFoundError,
    ShopValidationError,
)
from core.game_data.troop_device_bonus_display import format_raw_troop_device_bonus
from core.utils import safe_int, safe_non_negative_int
from gameplay.item_categories import build_item_category_q, normalize_category_filter
from gameplay.models import InventoryItem, ItemTemplate, Manor, ResourceEvent
from gameplay.models.items import get_item_effect_type_label, normalize_item_effect_type
from gameplay.services.inventory.core import add_item_to_inventory_locked, consume_inventory_item_locked
from gameplay.services.resources import grant_resources_locked, spend_resources_locked
from gameplay.utils.template_loader import get_item_templates_by_keys
from trade.models import ShopDailyPurchase, ShopPurchaseLog, ShopSellLog, ShopStock
from trade.services.auction.constants import GOLD_BAR_ITEM_KEY
from trade.services.auction.gold_bars import consume_available_gold_bars_locked
from trade.services.shop_config import (
    calculate_bound_sell_price,
    calculate_buy_price,
    get_sell_price_by_template,
    get_shop_config,
    get_shop_item_config,
)


@dataclass
class ShopItemDisplay:
    """商铺商品展示数据"""

    key: str
    name: str
    description: str
    price: int
    stock: int  # -1 表示无限
    stock_display: str
    available: bool  # 是否可购买
    icon: str  # 图标
    image_url: str  # 图片 URL
    effect_type: str  # 效果类型
    category: str  # 种类显示名称
    rarity: str  # 稀有度
    effect_payload: dict  # 效果数据（装备属性、套装等）
    category_key: str = ""  # 一级展示分类键
    subcategory_key: str = ""  # 二级展示分类键
    full_category: str = ""  # 完整分类名称（一级 · 二级）
    daily_limit: int | None = None  # 单庄园每日限购数量（None 表示不限购）
    daily_purchased: int | None = None  # 当日已购数量
    daily_remaining: int | None = None  # 当日剩余可购数量
    max_purchase_quantity: int | None = None  # 本次最多可购数量（结合全服库存与每日限购）
    unavailable_label: str = "售罄"  # 不可购买时的状态文案

    @property
    def troop_stat_bonus_summary(self) -> str:
        if self.effect_type != "equip_device":
            return ""
        return format_raw_troop_device_bonus(self.effect_payload.get("troop_stat_bonus"))


@dataclass
class SellableItemDisplay:
    """可出售物品展示数据"""

    inventory_item: InventoryItem
    sell_price: int
    binding_mode: str = "unbound"

    @property
    def is_bound(self) -> bool:
        return self.binding_mode == "bound"

    @property
    def quantity(self) -> int:
        if self.is_bound:
            return max(0, int(self.inventory_item.bound_quantity))
        return self.inventory_item.unbound_quantity


def _normalize_mapping(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    return {}


def _normalize_effect_type(effect_type: Any) -> str:
    """统一工具类 effect_type，兼容旧数据。"""
    return normalize_item_effect_type(str(effect_type or "").strip())


def _get_category(effect_type: Any) -> str:
    """获取种类显示名称"""
    return get_item_effect_type_label(str(effect_type or "").strip())


def _get_buy_price_from_config(config: Any, template: ItemTemplate) -> int | None:
    config_buy_price = getattr(config, "buy_price", None)
    if config_buy_price is not None:
        return safe_non_negative_int(config_buy_price, 0)

    base_price = config.price if config.price is not None else template.price
    return calculate_buy_price(base_price)


def _resolve_daily_limit(config: Any) -> int | None:
    raw = getattr(config, "daily_limit", None)
    if raw is None or isinstance(raw, bool):
        return None
    parsed = safe_int(raw, default=0)
    return parsed if parsed > 0 else None


def get_shop_items_for_display(manor: Manor | None = None) -> List[ShopItemDisplay]:
    """
    获取商铺商品列表（用于页面展示）
    """
    config_list = get_shop_config()
    if not config_list:
        return []

    # 批量获取 ItemTemplate
    item_keys = [c.item_key for c in config_list]
    templates = get_item_templates_by_keys(item_keys)

    # 批量获取库存
    stocks = {s.item_key: s.current_stock for s in ShopStock.objects.filter(item_key__in=item_keys)}

    # 批量获取单庄园今日限购已购数量
    limited_keys = [c.item_key for c in config_list if _resolve_daily_limit(c) is not None]
    manor_pk = getattr(manor, "pk", None) if manor is not None else None
    daily_purchased_map: dict[str, int] = (
        {
            item_key: safe_non_negative_int(purchased_qty, 0)
            for item_key, purchased_qty in ShopDailyPurchase.objects.filter(
                manor_id=manor_pk,
                item_key__in=limited_keys,
                purchase_date=timezone.localdate(),
            ).values_list("item_key", "purchased_quantity")
        }
        if manor_pk is not None and limited_keys
        else {}
    )

    result = []
    for config in config_list:
        template = templates.get(config.item_key)
        if not template:
            continue

        price = safe_non_negative_int(_get_buy_price_from_config(config, template), 0)
        daily_limit = _resolve_daily_limit(config)
        daily_purchased = daily_purchased_map.get(config.item_key, 0) if daily_limit is not None else None
        daily_remaining = max(0, daily_limit - int(daily_purchased or 0)) if daily_limit is not None else None

        # 确定库存与限购展示
        if config.is_unlimited:
            stock = -1
            stock_available = True
            stock_cap: int | None = None
        else:
            # 有限库存：从数据库获取当前库存，如果不存在则使用配置的初始值
            current_stock = stocks.get(config.item_key, config.stock)
            current_stock = safe_non_negative_int(current_stock, 0)
            stock = current_stock
            stock_available = current_stock > 0
            stock_cap = current_stock

        if daily_limit is not None and daily_remaining is not None:
            if config.is_unlimited:
                stock_display = f"今日剩余 {daily_remaining}/{daily_limit}"
                max_purchase_quantity: int | None = daily_remaining
            else:
                stock_display = f"{stock}（今日剩余 {daily_remaining}/{daily_limit}）"
                max_purchase_quantity = min(stock_cap if stock_cap is not None else daily_remaining, daily_remaining)
            if not stock_available:
                available = False
                unavailable_label = "售罄"
            elif daily_remaining <= 0:
                available = False
                unavailable_label = "今日已达上限"
            else:
                available = True
                unavailable_label = "售罄"
        else:
            stock_display = "无限" if config.is_unlimited else str(stock)
            max_purchase_quantity = stock_cap
            available = stock_available
            unavailable_label = "售罄"

        result.append(
            ShopItemDisplay(
                key=template.key,
                name=template.name,
                description=template.description,
                price=price,
                stock=stock,
                stock_display=stock_display,
                available=available,
                icon=template.icon or "",
                image_url=template.image.url if template.image else "",
                effect_type=_normalize_effect_type(template.effect_type or ""),
                category=template.category_display,
                rarity=template.rarity or "black",
                effect_payload=_normalize_mapping(template.effect_payload),
                category_key=template.resolved_category,
                subcategory_key=template.resolved_subcategory,
                full_category=template.full_category_display,
                daily_limit=daily_limit,
                daily_purchased=daily_purchased,
                daily_remaining=daily_remaining,
                max_purchase_quantity=max_purchase_quantity,
                unavailable_label=unavailable_label,
            )
        )

    return result


def _build_sell_price_overrides() -> dict[str, int]:
    """
    构建回收价覆盖表，避免在遍历库存时重复线性扫描商店配置。
    """
    overrides: dict[str, int] = {}
    for config in get_shop_config():
        if config.price is None:
            continue
        overrides[config.item_key] = safe_non_negative_int(config.price, 0)
    return overrides


def get_sellable_inventory_queryset(
    manor: Manor,
    category: str | None = None,
    subcategory: str | None = None,
    search_query: str = "",
):
    """
    获取玩家可出售物品的查询集。

    IMPORTANT: Only show WAREHOUSE items since sell_item only operates on WAREHOUSE.

    Args:
        manor: 庄园对象
        category: 一级分类筛选（可选，兼容旧版 effect_type 参数）
        subcategory: 二级分类筛选（可选）
        search_query: 名称关键字筛选（可选）
    """
    items = manor.inventory_items.select_related("template").filter(
        quantity__gt=0, storage_location=InventoryItem.StorageLocation.WAREHOUSE
    )

    normalized_category, normalized_subcategory = normalize_category_filter(category or "all", subcategory or "all")
    category_q = build_item_category_q(normalized_category, normalized_subcategory, prefix="template__")
    if category_q:
        items = items.filter(category_q)

    normalized_search = str(search_query or "").strip()[:64]
    if normalized_search:
        items = items.filter(Q(template__name__icontains=normalized_search))

    return items.order_by(Case(When(template__key="grain", then=0), default=1, output_field=IntegerField()), "pk")


def build_sellable_inventory_display_rows(items: Iterable[InventoryItem]) -> List[SellableItemDisplay]:
    """将库存行按绑定状态拆分为可出售展示行（绑定物品按原价 1/10 回收）。"""
    sell_price_overrides = _build_sell_price_overrides()
    result: List[SellableItemDisplay] = []

    for item in items:
        if item.template.key == "custom_guest_card":
            continue
        sell_price = sell_price_overrides.get(item.template.key)
        if sell_price is None:
            sell_price = safe_non_negative_int(item.template.price, 0)
        if sell_price <= 0:
            continue
        if item.unbound_quantity > 0:
            result.append(SellableItemDisplay(inventory_item=item, sell_price=sell_price, binding_mode="unbound"))
        if item.bound_quantity > 0:
            bound_sell_price = calculate_bound_sell_price(sell_price)
            if bound_sell_price > 0:
                result.append(
                    SellableItemDisplay(inventory_item=item, sell_price=bound_sell_price, binding_mode="bound")
                )

    return result


def get_sellable_inventory(
    manor: Manor,
    category: str | None = None,
    subcategory: str | None = None,
    search_query: str = "",
) -> List[SellableItemDisplay]:
    """
    获取玩家可出售的物品列表

    IMPORTANT: Only show WAREHOUSE items since sell_item only operates on WAREHOUSE.

    Args:
        manor: 庄园对象
        category: 一级分类筛选（可选）
        subcategory: 二级分类筛选（可选）
        search_query: 名称关键字筛选（可选）
    """
    items = get_sellable_inventory_queryset(
        manor,
        category=category,
        subcategory=subcategory,
        search_query=search_query,
    )

    return build_sellable_inventory_display_rows(items)


@transaction.atomic
def buy_item(manor: Manor, item_key: str, quantity: int) -> Dict:
    """
    购买商品

    Lock order: ShopStock -> Manor (via spend_resources) -> ShopDailyPurchase -> InventoryItem
    All code paths must acquire locks in this order to prevent deadlocks.

    Args:
        manor: 庄园对象
        item_key: 商品 key
        quantity: 购买数量

    Returns:
        购买结果字典

    Raises:
        GameError: 购买失败时抛出显式领域异常
    """
    quantity = safe_int(quantity, 0)
    if quantity <= 0:
        raise ShopValidationError(action="buy")

    # 检查商品配置
    config = get_shop_item_config(item_key)
    if config is None:
        raise ItemNotFoundError("商品不存在")

    # 获取物品模板
    try:
        template = ItemTemplate.objects.get(key=item_key)
    except ItemTemplate.DoesNotExist:
        raise ItemNotFoundError("商品不存在")

    unit_price = safe_int(_get_buy_price_from_config(config, template), -1)
    if unit_price < 0:
        raise ItemNotConfiguredError("商品价格配置异常")
    total_cost = unit_price * quantity

    # 检查库存（使用行级锁防止超卖）
    if not config.is_unlimited:
        stock, created = ShopStock.objects.select_for_update().get_or_create(
            item_key=item_key,
            defaults={"current_stock": safe_non_negative_int(config.stock, 0)},
        )
        if stock.current_stock < quantity:
            raise InsufficientStockError(template.name, quantity, int(stock.current_stock), message="库存不足")

    # 锁定庄园并校验每日限购与扣除银两（并发安全）
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    daily_limit = _resolve_daily_limit(config)
    daily_record: ShopDailyPurchase | None = None
    purchase_date = timezone.localdate() if daily_limit is not None else None
    purchased_today = 0
    if daily_limit is not None and purchase_date is not None:
        daily_record = (
            ShopDailyPurchase.objects.select_for_update()
            .filter(
                manor=locked_manor,
                item_key=item_key,
                purchase_date=purchase_date,
            )
            .first()
        )
        purchased_today = int(daily_record.purchased_quantity) if daily_record is not None else 0
        remaining_today = max(0, daily_limit - purchased_today)
        if quantity > remaining_today:
            if remaining_today <= 0:
                raise ShopValidationError(
                    action="buy",
                    message=f"{template.name}今日已达购买上限（每日限购 {daily_limit} 个），请明日再来",
                )
            raise ShopValidationError(
                action="buy",
                message=f"{template.name}今日最多还可购买 {remaining_today} 个（每日限购 {daily_limit} 个）",
            )

    try:
        spend_resources_locked(
            locked_manor,
            {"silver": total_cost},
            f"购买 {template.name} ×{quantity}",
            ResourceEvent.Reason.SHOP_PURCHASE,
        )
    except InsufficientResourceError as exc:
        raise InsufficientSilverError(total_cost, int(locked_manor.silver), message="银两不足") from exc

    # 扣除库存（原子操作，防止并发超卖）
    if not config.is_unlimited:
        # Use atomic update with validation to prevent race conditions
        updated = ShopStock.objects.filter(pk=stock.pk, current_stock__gte=quantity).update(
            current_stock=F("current_stock") - quantity
        )
        if not updated:
            refreshed_stock = ShopStock.objects.filter(pk=stock.pk).values_list("current_stock", flat=True).first() or 0
            raise InsufficientStockError(template.name, quantity, int(refreshed_stock), message="库存不足")

    add_item_to_inventory_locked(locked_manor, template.key, quantity)

    if daily_limit is not None and purchase_date is not None:
        new_purchased = purchased_today + quantity
        if daily_record is None:
            ShopDailyPurchase.objects.create(
                manor=locked_manor,
                item_key=item_key,
                purchase_date=purchase_date,
                purchased_quantity=new_purchased,
            )
        else:
            daily_record.purchased_quantity = new_purchased
            daily_record.save(update_fields=["purchased_quantity", "updated_at"])

    # 记录购买日志
    ShopPurchaseLog.objects.create(
        manor=locked_manor,
        item_key=item_key,
        quantity=quantity,
        unit_price=unit_price,
        total_cost=total_cost,
    )

    return {
        "item_name": template.name,
        "quantity": quantity,
        "total_cost": total_cost,
    }


@transaction.atomic
def sell_item(manor: Manor, item_key: str, quantity: int, *, binding_mode: str = "unbound") -> Dict:
    """
    出售物品

    Lock order: Manor (via grant_resources) -> InventoryItem
    Matches buy_item lock order to prevent deadlocks.

    Args:
        manor: 庄园对象
        item_key: 物品 key
        quantity: 出售数量
        binding_mode: 出售库存分组，"unbound"（默认，原价）或 "bound"（原价 1/10）

    Returns:
        出售结果字典

    Raises:
        GameError: 出售失败时抛出显式领域异常
    """
    quantity = safe_int(quantity, 0)
    if quantity <= 0:
        raise ShopValidationError(action="sell")
    if not isinstance(binding_mode, str) or binding_mode not in {"unbound", "bound"}:
        raise ShopValidationError(action="sell", message="物品绑定类型无效")
    if item_key == "custom_guest_card":
        raise ItemNotConfiguredError("自定义门客卡不可出售")

    # 获取物品模板
    try:
        template = ItemTemplate.objects.only("id", "key", "name", "price", "effect_type").get(key=item_key)
    except ItemTemplate.DoesNotExist:
        raise ItemNotFoundError("物品不存在")

    # 计算回收价（绑定物品按原回收价的 1/10 向下取整）
    base_price = get_sell_price_by_template(template)
    if base_price <= 0:
        raise ItemNotConfiguredError("该物品无法出售")
    is_bound_sale = binding_mode == "bound"
    unit_price = calculate_bound_sell_price(base_price) if is_bound_sale else base_price
    if unit_price <= 0:
        raise ItemNotConfiguredError("该绑定物品无法出售")

    total_income = unit_price * quantity

    # 锁定庄园并发放银两（并发安全）
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    if template.key == GOLD_BAR_ITEM_KEY and not is_bound_sale:
        consume_available_gold_bars_locked(locked_manor, quantity, allow_bound=False)
    else:
        inventory_item = (
            InventoryItem.objects.select_for_update()
            .filter(
                manor=locked_manor,
                template=template,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
            .first()
        )
        if inventory_item is None:
            raise ItemInsufficientError(template.name, quantity, 0, message="你没有该物品")
        if is_bound_sale:
            if inventory_item.bound_quantity < quantity:
                raise ItemInsufficientError(
                    template.name,
                    quantity,
                    inventory_item.bound_quantity,
                    message="绑定物品数量不足",
                )
        elif inventory_item.unbound_quantity < quantity:
            raise ItemInsufficientError(
                template.name,
                quantity,
                inventory_item.unbound_quantity,
                message="非绑定物品数量不足，请切换至绑定条目出售绑定物品",
            )
        inventory_item.template = template
        consume_inventory_item_locked(
            inventory_item,
            quantity,
            allow_bound=is_bound_sale,
            binding_mode=binding_mode,
        )

    display_name = f"{template.name}（绑定）" if is_bound_sale else template.name
    _credited, overflow = grant_resources_locked(
        locked_manor,
        {"silver": total_income},
        f"出售 {display_name} ×{quantity}",
        ResourceEvent.Reason.SHOP_SELL,
        sync_production=False,
    )
    if overflow.get("silver", 0) > 0:
        raise ShopValidationError(action="sell", message="银库空间不足，无法收取全部出售收入")

    # 记录出售日志
    ShopSellLog.objects.create(
        manor=locked_manor,
        item_key=item_key,
        quantity=quantity,
        unit_price=unit_price,
        total_income=total_income,
    )

    return {
        "item_name": display_name,
        "quantity": quantity,
        "total_income": total_income,
    }
