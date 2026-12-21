from __future__ import annotations

from copy import copy
from typing import Any
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count, F, Q

from gameplay.item_categories import (
    CATEGORY_RANK,
    ITEM_RARITY_FILTER_OPTIONS,
    ITEM_RARITY_RANK,
    SUBCATEGORY_RANK,
    build_item_category_q,
    build_item_rarity_q,
    normalize_category_filter,
    normalize_rarity_filter,
    primary_category_options,
    subcategory_options,
)
from guests.avatar import get_guest_disguise_avatar_options
from guests.models import GuestStatus, GuestTemplate
from guests.services.world_unique import (
    SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS,
    WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
    get_world_unique_guest_statuses,
    get_world_unique_scroll_target_key,
)

from ..models import InventoryItem, ItemTemplate
from ..services.inventory.aladdin_lamp import ALADDIN_WISH_LAMP_ACTION, build_aladdin_lamp_modal_config
from ..services.inventory.core import get_warehouse_grain_quantity
from ..services.inventory.guest_item_selector import GUEST_MODAL_TOOL_ACTIONS, build_guest_item_selection_context
from ..services.inventory.use import (
    BATCH_USABLE_EFFECT_TYPES,
    MAX_LOOT_BOX_BATCH_OPEN,
    resolve_required_item_pool_auto_priority,
)
from ..services.manor.treasury import get_treasury_capacity, get_treasury_deposit_block_reason, get_treasury_used_space

# 每页显示的物品数量
WAREHOUSE_PAGE_SIZE = 20
GRAIN_ITEM_KEY = "grain"

WAREHOUSE_SORT_OPTIONS: tuple[dict[str, str], ...] = (
    {"key": "default", "label": "默认（分类与稀有度）"},
    {"key": "recent", "label": "最近变动"},
    {"key": "rarity", "label": "稀有度从高到低"},
    {"key": "quantity", "label": "数量从多到少"},
    {"key": "price", "label": "参考价从高到低"},
)
VALID_WAREHOUSE_SORTS: frozenset[str] = frozenset(option["key"] for option in WAREHOUSE_SORT_OPTIONS)

WAREHOUSE_BINDING_OPTIONS: tuple[dict[str, str], ...] = (
    {"key": "all", "label": "全部状态"},
    {"key": "unbound", "label": "仅看非绑定"},
    {"key": "bound", "label": "仅看已绑定"},
)
VALID_WAREHOUSE_BINDINGS: frozenset[str] = frozenset(option["key"] for option in WAREHOUSE_BINDING_OPTIONS)


def _distinct_effect_types(items):
    """Return distinct effect types without inheriting potentially expensive/invalid ordering."""
    return items.order_by().values_list("template__effect_type", flat=True).distinct()


def _normalize_warehouse_tab(raw_tab: str | None) -> str:
    return "treasury" if str(raw_tab or "").strip() == "treasury" else "warehouse"


def _normalize_warehouse_sort(raw_sort: str | None) -> str:
    sort_key = str(raw_sort or "default").strip()
    return sort_key if sort_key in VALID_WAREHOUSE_SORTS else "default"


def _normalize_binding_filter(raw_binding: str | None) -> str:
    binding_key = str(raw_binding or "all").strip()
    return binding_key if binding_key in VALID_WAREHOUSE_BINDINGS else "all"


def _normalize_search_query(raw_query: str | None) -> str:
    return str(raw_query or "").strip()[:64]


def _build_warehouse_url(
    *,
    tab: str,
    category: str = "all",
    subcategory: str = "all",
    search_query: str = "",
    rarity: str = "all",
    binding: str = "all",
    usable_only: bool = False,
    sort_by: str = "default",
) -> str:
    params: dict[str, str] = {"tab": tab}
    if category != "all":
        params["category"] = category
    if subcategory != "all":
        params["subcategory"] = subcategory
    if search_query:
        params["q"] = search_query
    if rarity != "all":
        params["rarity"] = rarity
    if binding != "all":
        params["binding"] = binding
    if usable_only and tab == "warehouse":
        params["usable"] = "1"
    if sort_by != "default":
        params["sort"] = sort_by
    return f"?{urlencode(params)}"


def _build_legacy_grain_item(manor, quantity: int):
    grain_template = ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).first()
    if not grain_template:
        return None

    legacy_item = InventoryItem(
        manor=manor,
        template=grain_template,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity=quantity,
    )
    setattr(legacy_item, "display_quantity", quantity)
    return legacy_item


def _matches_warehouse_filters(
    item: InventoryItem,
    *,
    selected_category: str,
    selected_subcategory: str,
    search_query: str,
    selected_rarity: str,
    binding_filter: str,
    usable_only: bool,
) -> bool:
    template = item.template
    if selected_category != "all" and template.resolved_category != selected_category:
        return False
    if selected_subcategory != "all" and template.resolved_subcategory != selected_subcategory:
        return False
    if search_query and search_query.lower() not in (template.name or "").lower():
        return False
    if selected_rarity != "all":
        rarity = (template.rarity or "").lower()
        if selected_rarity == "common":
            if rarity not in {"black", "gray"}:
                return False
        elif rarity != selected_rarity:
            return False
    if usable_only and not template.is_usable:
        return False
    if binding_filter == "bound" and item.bound_quantity <= 0:
        return False
    if binding_filter == "unbound" and item.unbound_quantity <= 0:
        return False
    return True


def _ensure_warehouse_grain_item(
    items,
    manor,
    *,
    current_tab: str,
    selected_category: str,
    selected_subcategory: str,
    search_query: str,
    selected_rarity: str,
    binding_filter: str,
    usable_only: bool,
):
    items_list = list(items)
    if current_tab != "warehouse":
        return items_list, None, None, False

    grain_item = next((item for item in items_list if item.template.key == GRAIN_ITEM_KEY), None)
    resolved_grain_quantity: int | None = None
    injected_legacy_grain = False
    if grain_item is None:
        resolved_grain_quantity = get_warehouse_grain_quantity(manor)
        if resolved_grain_quantity > 0:
            legacy_item = _build_legacy_grain_item(manor, resolved_grain_quantity)
            if legacy_item is not None:
                injected_legacy_grain = True
                if _matches_warehouse_filters(
                    legacy_item,
                    selected_category=selected_category,
                    selected_subcategory=selected_subcategory,
                    search_query=search_query,
                    selected_rarity=selected_rarity,
                    binding_filter=binding_filter,
                    usable_only=usable_only,
                ):
                    items_list.append(legacy_item)
                    grain_item = legacy_item
    if grain_item is None:
        return items_list, None, resolved_grain_quantity, injected_legacy_grain

    display_qty = max(0, int(getattr(grain_item, "quantity", 0) or 0))
    setattr(grain_item, "display_quantity", display_qty)
    if resolved_grain_quantity is None:
        resolved_grain_quantity = (
            get_warehouse_grain_quantity(manor) if hasattr(manor, "warehouse_grain_quantity") else display_qty
        )
    return items_list, grain_item, resolved_grain_quantity, injected_legacy_grain


def _annotate_world_unique_scroll_use_status(items: list, *, manor=None) -> None:
    target_key_by_item_id: dict[int, str] = {}
    required_material_keys: set[str] = set()
    scroll_items_with_requirements: list[tuple[Any, dict[str, int]]] = []

    for item in items:
        payload = item.template.effect_payload
        is_player_choice = isinstance(payload, dict) and payload.get("player_choice") is True
        if not is_player_choice:
            target_key = get_world_unique_scroll_target_key(item.template.key)
            if target_key:
                target_key_by_item_id[id(item)] = target_key

        if (
            manor is not None
            and isinstance(payload, dict)
            and payload.get("action") == "summon_guest"
            and not is_player_choice
            and isinstance(payload.get("required_items"), dict)
            and payload["required_items"]
        ):
            req_map = {
                str(req_key): int(req_qty)
                for req_key, req_qty in payload["required_items"].items()
                if isinstance(req_key, str)
                and req_key
                and isinstance(req_qty, int)
                and not isinstance(req_qty, bool)
                and req_qty > 0
            }
            if req_map:
                scroll_items_with_requirements.append((item, req_map))
                required_material_keys.update(req_map)

    if target_key_by_item_id:
        statuses = get_world_unique_guest_statuses(target_key_by_item_id.values())
        for item in items:
            target_key = target_key_by_item_id.get(id(item))
            if not target_key:
                continue
            status = statuses[target_key]
            # 仅供点击“使用”时的确认弹窗读取，仓库物品提示不展示唯一门客状态。
            item.world_unique_use_guest_name = status["guest_name"]
            item.world_unique_use_status_summary = status["summary"]
            item.world_unique_use_is_available = bool(status["is_available"])
            if manor is not None and item.template.key == WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY:
                if getattr(manor, "is_under_newbie_protection", False):
                    item.world_unique_use_extra_notice = "提示：当前处于新手保护期，保护期结束后方可召唤吕布。"
                elif getattr(manor, "is_under_peace_shield", False):
                    item.world_unique_use_extra_notice = "注意：召唤吕布将立即解除你当前的免战牌保护状态！"

    if manor is not None and scroll_items_with_requirements:
        owned_by_key = dict(
            InventoryItem.objects.filter(
                manor=manor,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                template__key__in=required_material_keys,
            ).values_list("template__key", "quantity")
        )
        name_by_key = dict(ItemTemplate.objects.filter(key__in=required_material_keys).values_list("key", "name"))
        for item, req_map in scroll_items_with_requirements:
            parts = []
            for req_key, req_qty in req_map.items():
                display_req_qty = req_qty + 1 if req_key == item.template.key else req_qty
                parts.append(
                    f"{name_by_key.get(req_key, '未知材料')}：{int(owned_by_key.get(req_key, 0) or 0)} / {display_req_qty} 张"
                )
            item.summon_required_items_summary = "、".join(parts)


def _annotate_required_item_pool_scrolls(items: list, *, manor) -> None:
    """为需要从材料池任选凑满数量的召唤卷轴注入当前库存与对应唯一门客仕官提示。"""
    pool_entries: list[tuple[Any, dict[str, Any], int, list[str]]] = []
    all_pool_keys: set[str] = set()
    for item in items:
        payload = item.template.effect_payload
        if not isinstance(payload, dict) or payload.get("action") != "summon_guest":
            continue
        pool = payload.get("required_item_pool")
        if not isinstance(pool, dict):
            continue
        total_quantity = pool.get("total_quantity")
        raw_keys = pool.get("item_keys")
        if (
            isinstance(total_quantity, bool)
            or not isinstance(total_quantity, int)
            or total_quantity <= 0
            or not isinstance(raw_keys, list)
        ):
            continue
        item_keys = list(dict.fromkeys(str(key) for key in raw_keys if isinstance(key, str) and key))
        if not item_keys:
            continue
        pool_entries.append((item, payload, total_quantity, item_keys))
        all_pool_keys.update(item_keys)

    if not pool_entries:
        return

    templates_by_key = {template.key: template for template in ItemTemplate.objects.filter(key__in=all_pool_keys)}
    owned_by_key = dict(
        InventoryItem.objects.filter(
            manor=manor,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__key__in=all_pool_keys,
        ).values_list("template__key", "quantity")
    )
    related_unique_template_keys = {
        SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS[key]
        for key in all_pool_keys
        if key in SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS
    }
    unique_statuses = (
        get_world_unique_guest_statuses(related_unique_template_keys) if related_unique_template_keys else {}
    )

    for item, payload, total_quantity, item_keys in pool_entries:
        options = []
        total_owned = 0
        for key in item_keys:
            template = templates_by_key.get(key)
            owned = max(0, int(owned_by_key.get(key, 0) or 0))
            total_owned += owned
            rarity = template.rarity if template else "purple"
            unique_tpl_key = SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS.get(key)
            unique_status = unique_statuses.get(unique_tpl_key) if unique_tpl_key else None
            if unique_status is not None:
                if unique_status["is_available"]:
                    status_badge = "对应唯一紫：在野"
                else:
                    status_badge = f"对应唯一紫：{unique_status['summary']}（建议优先消耗）"
            elif rarity == "orange":
                status_badge = "非唯一橙卡（最后消耗）"
            else:
                status_badge = ""
            auto_priority = resolve_required_item_pool_auto_priority(
                rarity=rarity,
                unique_status=unique_status,
            )
            options.append(
                {
                    "item_key": key,
                    "name": template.name if template else "未知材料",
                    "rarity": rarity,
                    "owned": owned,
                    "status_badge": status_badge,
                    "auto_priority": auto_priority,
                }
            )
        item.required_item_pool_config = {
            "total_quantity": total_quantity,
            "total_owned": total_owned,
            "missing_quantity": max(0, total_quantity - total_owned),
            "has_enough": total_owned >= total_quantity,
            "confirm_title": str(payload.get("confirm_title") or item.template.name),
            "confirm_text": str(payload.get("confirm_text") or f"请选择合计 {total_quantity} 张材料"),
            "confirm_ok_text": str(payload.get("confirm_ok_text") or "确认召唤"),
            "options": options,
        }


def _annotate_player_choice_guest_cards(items: list) -> None:
    """读取自选兑换的真实门客模板及唯一状态，不创建全服状态记录。"""
    cards = []
    choice_keys = set()
    for item in items:
        payload = item.template.effect_payload
        if (
            not isinstance(payload, dict)
            or payload.get("action") != "summon_guest"
            or payload.get("player_choice") is not True
        ):
            continue
        choices = payload.get("choices", [])
        entries = choices if isinstance(choices, list) else []
        raw_keys = [entry.get("template_key") for entry in entries if isinstance(entry, dict)]
        keys = list(dict.fromkeys(str(key) for key in raw_keys if isinstance(key, str) and key))
        cards.append((item, payload, keys))
        choice_keys.update(keys)
    if not cards:
        return
    templates = {template.key: template for template in GuestTemplate.objects.filter(key__in=choice_keys)}
    unique_keys = [key for key, template in templates.items() if template.is_world_unique]
    statuses = get_world_unique_guest_statuses(unique_keys) if unique_keys else {}
    for item, payload, keys in cards:
        options = []
        for key in keys:
            template = templates.get(key)
            status = statuses.get(key)
            options.append(
                {
                    "template_key": key,
                    "name": template.name if template else "门客暂不可用",
                    "rarity": template.rarity if template else "",
                    "rarity_label": template.get_rarity_display() if template else "",
                    "flavor": template.flavor if template else "",
                    "avatar_url": template.avatar.url if template and template.avatar else "",
                    "growth_range": template.growth_range if template else [],
                    "is_world_unique": bool(template and template.is_world_unique),
                    "status_summary": status["summary"] if status else "可招募" if template else "配置缺失",
                    "is_available": bool(template and (status is None or status["is_available"])),
                }
            )
        requirements = payload.get("required_items")
        own_cost = requirements.get(item.template.key, 0) if isinstance(requirements, dict) else 0
        own_cost = own_cost if isinstance(own_cost, int) and not isinstance(own_cost, bool) and own_cost >= 0 else 0
        item.player_choice_options = options
        item.player_choice_cost = 1 + own_cost
        item.player_choice_has_stock = item.quantity >= item.player_choice_cost
        item.player_choice_has_available_guest = any(option["is_available"] for option in options)


def _annotate_aladdin_wish_lamps(items: list, *, manor) -> None:
    """为阿拉丁神灯注入随使用次数演变的开场对话与四大愿望选项。"""
    lamp_items = [
        item
        for item in items
        if isinstance(item.template.effect_payload, dict)
        and item.template.effect_payload.get("action") == ALADDIN_WISH_LAMP_ACTION
    ]
    if not lamp_items:
        return
    modal_config = build_aladdin_lamp_modal_config(manor)
    for item in lamp_items:
        item.aladdin_lamp_modal_config = modal_config
        item.aladdin_lamp_has_stock = int(getattr(item, "display_quantity", item.quantity) or 0) >= 1


def _annotate_exchange_items(items: list, *, manor) -> None:
    """为支持通用多选兑换的道具（如瑞雪铃铛）装配兑换选项与实时状态。"""
    from ..services.inventory.item_exchange import EXCHANGE_ITEM_ACTION, build_exchange_modal_config

    for item in items:
        payload = item.template.effect_payload
        if not isinstance(payload, dict) or payload.get("action") != EXCHANGE_ITEM_ACTION:
            continue
        item.exchange_modal_config = build_exchange_modal_config(item, manor=manor)


def _split_inventory_display_rows(items: list, *, frozen_gold: int, binding_filter: str = "all") -> list:
    """按绑定状态投影仓库行，保留同一库存 ID，不修改库存账本。"""
    rows = []
    for item in items:
        modes = (
            (("bound", item.bound_quantity),)
            if binding_filter == "bound"
            else (
                (("unbound", item.unbound_quantity),)
                if binding_filter == "unbound"
                else (("bound", item.bound_quantity), ("unbound", item.unbound_quantity))
            )
        )
        for binding_mode, quantity in modes:
            if quantity <= 0:
                continue
            row = copy(item)
            row.binding_mode = binding_mode
            row.display_is_bound = binding_mode == "bound"
            row.display_quantity = quantity
            row.transferable_quantity = 0 if row.display_is_bound else quantity
            if item.template.key == "gold_bar" and not row.display_is_bound:
                row.display_quantity = max(0, quantity - frozen_gold)
                row.transferable_quantity = row.display_quantity
            rows.append(row)
    return rows


def _sort_warehouse_rows(rows: list, *, sort_by: str) -> list:
    def _rarity_score(row) -> int:
        return ITEM_RARITY_RANK.get(str(row.template.rarity or "").lower(), -1)

    def _cat_rank(row) -> int:
        return CATEGORY_RANK.get(row.template.resolved_category, len(CATEGORY_RANK))

    def _sub_rank(row) -> int:
        return SUBCATEGORY_RANK.get(row.template.resolved_subcategory, len(SUBCATEGORY_RANK))

    def _updated_ts(row) -> float:
        updated_at = getattr(row, "updated_at", None)
        return updated_at.timestamp() if updated_at is not None else 0.0

    def _binding_order(row) -> int:
        return 0 if getattr(row, "display_is_bound", False) else 1

    if sort_by == "recent":
        return sorted(
            rows,
            key=lambda row: (
                -_updated_ts(row),
                -_rarity_score(row),
                row.template.name,
                _binding_order(row),
                row.id or 0,
            ),
        )
    if sort_by == "rarity":
        return sorted(
            rows,
            key=lambda row: (
                -_rarity_score(row),
                _cat_rank(row),
                _sub_rank(row),
                row.template.name,
                _binding_order(row),
                row.id or 0,
            ),
        )
    if sort_by == "quantity":
        return sorted(
            rows,
            key=lambda row: (
                -int(getattr(row, "display_quantity", 0) or 0),
                -_rarity_score(row),
                row.template.name,
                _binding_order(row),
                row.id or 0,
            ),
        )
    if sort_by == "price":
        return sorted(
            rows,
            key=lambda row: (
                -int(getattr(row.template, "price", 0) or 0),
                -_rarity_score(row),
                row.template.name,
                _binding_order(row),
                row.id or 0,
            ),
        )
    return sorted(
        rows,
        key=lambda row: (
            _cat_rank(row),
            _sub_rank(row),
            -_rarity_score(row),
            0 if row.template.is_usable else 1,
            row.template.name,
            _binding_order(row),
            row.id or 0,
        ),
    )


def _compute_taxonomy_counts(
    *,
    all_items,
    warehouse_items: list,
    has_item_filters: bool,
    injected_legacy_grain: bool,
    current_tab: str,
    manor,
) -> tuple[dict[str, int], dict[str, int]]:
    category_counts: dict[str, int] = {}
    subcategory_counts: dict[str, int] = {}

    if not has_item_filters:
        for item in warehouse_items:
            cat = item.template.resolved_category
            sub = item.template.resolved_subcategory
            category_counts[cat] = category_counts.get(cat, 0) + 1
            subcategory_counts[sub] = subcategory_counts.get(sub, 0) + 1
        return category_counts, subcategory_counts

    grouped_rows = (
        all_items.order_by().values("template__category", "template__subcategory").annotate(row_count=Count("id"))
    )
    for row in grouped_rows:
        cat = str(row["template__category"] or "")
        sub = str(row["template__subcategory"] or "")
        count = int(row["row_count"] or 0)
        if not cat or not sub:
            continue
        category_counts[cat] = category_counts.get(cat, 0) + count
        subcategory_counts[sub] = subcategory_counts.get(sub, 0) + count

    if current_tab == "warehouse" and injected_legacy_grain:
        grain_tpl = (
            ItemTemplate.objects.filter(key=GRAIN_ITEM_KEY).only("category", "subcategory", "effect_type").first()
        )
        if grain_tpl is not None:
            cat = grain_tpl.resolved_category
            sub = grain_tpl.resolved_subcategory
            category_counts[cat] = category_counts.get(cat, 0) + 1
            subcategory_counts[sub] = subcategory_counts.get(sub, 0) + 1

    return category_counts, subcategory_counts


def _collect_page_guest_modal_tools(items: list) -> tuple[set[str], list[object]]:
    """收集当前页实际展示且可在仓库中打开门客选择弹窗的道具 action 与 payload。"""
    actions: set[str] = set()
    payloads: list[object] = []
    for item in items:
        if not getattr(item, "can_use_in_warehouse", False):
            continue
        payload = item.template.effect_payload
        if not isinstance(payload, dict):
            continue
        action = payload.get("action")
        if isinstance(action, str) and action in GUEST_MODAL_TOOL_ACTIONS:
            actions.add(action)
            payloads.append(payload)
    return actions, payloads


def get_warehouse_context(
    manor,
    current_tab: str,
    selected_category: str = "all",
    page: int = 1,
    *,
    selected_subcategory: str = "all",
    search_query: str = "",
    selected_rarity: str = "all",
    binding_filter: str = "all",
    usable_only: bool = False,
    sort_by: str = "default",
) -> dict:
    # Get frozen gold bars for display adjustment
    from trade.services.auction_service import get_frozen_gold_bars

    normalized_tab = _normalize_warehouse_tab(current_tab)
    normalized_category, normalized_subcategory = normalize_category_filter(selected_category, selected_subcategory)
    normalized_search = _normalize_search_query(search_query)
    normalized_rarity = normalize_rarity_filter(selected_rarity)
    normalized_binding = _normalize_binding_filter(binding_filter)
    normalized_usable_only = bool(usable_only) and normalized_tab == "warehouse"
    normalized_sort = _normalize_warehouse_sort(sort_by)

    context = {
        "manor": manor,
        "frozen_gold_bars": 0,
        "current_tab": normalized_tab,
    }

    # 第一阶段延迟加载大文本/大 JSON 列，仅对分页后的 20 条补拉完整 ItemTemplate
    _deferred_template_fields = ("template__description", "template__effect_payload", "template__image")

    if normalized_tab == "treasury":
        all_items = (
            manor.inventory_items.filter(
                storage_location=InventoryItem.StorageLocation.TREASURY,
                quantity__gt=0,
            )
            .select_related("template")
            .defer(*_deferred_template_fields)
        )

        treasury_capacity = get_treasury_capacity(manor)
        treasury_used = get_treasury_used_space(manor)
        space_delta = treasury_capacity - treasury_used
        context["treasury_capacity"] = treasury_capacity
        context["treasury_used"] = treasury_used
        context["treasury_remaining"] = max(0, space_delta)
        context["treasury_over_capacity"] = max(0, -space_delta)
        context["treasury_usage_percent"] = (
            min(100, int(treasury_used * 100 / treasury_capacity)) if treasury_capacity > 0 else 0
        )
    else:
        all_items = (
            manor.inventory_items.filter(
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                quantity__gt=0,
            )
            .select_related("template")
            .defer(*_deferred_template_fields)
        )

    items = all_items
    if normalized_category != "all" or normalized_subcategory != "all":
        items = items.filter(build_item_category_q(normalized_category, normalized_subcategory, prefix="template__"))
    if normalized_search:
        items = items.filter(Q(template__name__icontains=normalized_search))
    if normalized_rarity != "all":
        items = items.filter(build_item_rarity_q(normalized_rarity, prefix="template__"))
    if normalized_usable_only:
        items = items.filter(template__is_usable=True)
    if normalized_binding == "bound":
        items = items.filter(bound_quantity__gt=0)
    elif normalized_binding == "unbound":
        items = items.filter(quantity__gt=F("bound_quantity"))

    has_item_filters = any(
        (
            normalized_category != "all",
            normalized_subcategory != "all",
            bool(normalized_search),
            normalized_rarity != "all",
            normalized_usable_only,
            normalized_binding != "all",
        )
    )

    warehouse_items, _warehouse_grain_item, resolved_grain_quantity, injected_legacy_grain = (
        _ensure_warehouse_grain_item(
            items,
            manor,
            current_tab=normalized_tab,
            selected_category=normalized_category,
            selected_subcategory=normalized_subcategory,
            search_query=normalized_search,
            selected_rarity=normalized_rarity,
            binding_filter=normalized_binding,
            usable_only=normalized_usable_only,
        )
    )

    # 仅在仓库标签且实际存在未绑定金条时查询冻结金条，避免无金条/藏宝阁访问的无效聚合查询
    has_unbound_gold_bar = normalized_tab == "warehouse" and any(
        item.template.key == "gold_bar" and item.unbound_quantity > 0 for item in warehouse_items
    )
    frozen_gold = get_frozen_gold_bars(manor) if has_unbound_gold_bar else 0
    context["frozen_gold_bars"] = frozen_gold

    category_counts, subcategory_counts = _compute_taxonomy_counts(
        all_items=all_items,
        warehouse_items=warehouse_items,
        has_item_filters=has_item_filters,
        injected_legacy_grain=injected_legacy_grain,
        current_tab=normalized_tab,
        manor=manor,
    )

    categories = primary_category_options(include_all=True, counts=category_counts)
    for cat in categories:
        cat["url"] = _build_warehouse_url(
            tab=normalized_tab,
            category=cat["key"],
            subcategory="all",
            search_query=normalized_search,
            rarity=normalized_rarity,
            binding=normalized_binding,
            usable_only=normalized_usable_only,
            sort_by=normalized_sort,
        )

    subcategories = (
        subcategory_options(normalized_category, include_all=True, counts=subcategory_counts)
        if normalized_category != "all"
        else []
    )
    for sub in subcategories:
        sub["url"] = _build_warehouse_url(
            tab=normalized_tab,
            category=normalized_category,
            subcategory=sub["key"],
            search_query=normalized_search,
            rarity=normalized_rarity,
            binding=normalized_binding,
            usable_only=normalized_usable_only,
            sort_by=normalized_sort,
        )

    warehouse_rows = _split_inventory_display_rows(
        warehouse_items,
        frozen_gold=frozen_gold,
        binding_filter=normalized_binding,
    )
    warehouse_rows = _sort_warehouse_rows(warehouse_rows, sort_by=normalized_sort)

    paginator = Paginator(warehouse_rows, WAREHOUSE_PAGE_SIZE)
    page_obj = paginator.get_page(page)
    items_list = list(page_obj)
    # 第二阶段：仅为当前页展示的 <=20 条物品批量补全完整 ItemTemplate（含 description/effect_payload/image）
    page_template_ids = tuple(
        dict.fromkeys(
            int(item.template_id)
            for item in items_list
            if getattr(item, "template_id", None) is not None and item.template.get_deferred_fields()
        )
    )
    if page_template_ids:
        hydrated_templates = ItemTemplate.objects.in_bulk(page_template_ids)
        for item in items_list:
            hydrated = hydrated_templates.get(int(item.template_id))
            if hydrated is not None:
                item.template = hydrated
    if normalized_tab == "warehouse":
        _annotate_world_unique_scroll_use_status(items_list, manor=manor)
        _annotate_player_choice_guest_cards(items_list)
        _annotate_aladdin_wish_lamps(items_list, manor=manor)
        _annotate_exchange_items(items_list, manor=manor)
        _annotate_required_item_pool_scrolls(items_list, manor=manor)
        from gameplay.services.inventory.guest_item_selector import _extract_rarity_upgrade_payload_source_keys

        for item in items_list:
            upgrade_source_keys = _extract_rarity_upgrade_payload_source_keys(item.template.effect_payload)
            item.rarity_upgrade_source_keys_csv = ",".join(upgrade_source_keys)
    for item in items_list:
        deposit_block_reason = get_treasury_deposit_block_reason(item.template)
        item.treasury_deposit_blocked = deposit_block_reason is not None
        item.treasury_deposit_hint = deposit_block_reason
        display_qty = int(getattr(item, "display_quantity", 0) or 0)
        if (
            normalized_tab == "warehouse"
            and getattr(item, "can_use_in_warehouse", False)
            and item.template.effect_type in BATCH_USABLE_EFFECT_TYPES
            and display_qty >= 1
        ):
            item.supports_batch_use = True
            item.loot_box_batch_max = min(display_qty, MAX_LOOT_BOX_BATCH_OPEN)
        else:
            item.supports_batch_use = False
            item.loot_box_batch_max = 1

    # 仅在当前页实际存在需要选择门客的道具时，才查询门客表并构建对应的弹窗候选列表，
    # 避免无门客道具的普通仓库页/藏宝阁页额外查表并渲染上百 KB 隐藏弹窗 HTML。
    page_guest_actions, page_tool_payloads = (
        _collect_page_guest_modal_tools(items_list) if normalized_tab == "warehouse" else (set(), [])
    )
    if page_guest_actions:
        all_guests = list(manor.guests.select_related("template").order_by("-level", "template__name", "id"))
        eligible_guests = [guest for guest in all_guests if guest.status == GuestStatus.IDLE]
        guest_item_selection = build_guest_item_selection_context(
            manor,
            eligible_guests=eligible_guests,
            disguise_guests=all_guests,
            soul_fusion_guests=all_guests,
            tool_payloads=page_tool_payloads,
            required_actions=page_guest_actions,
        )
        context["guests_for_rebirth"] = guest_item_selection.guests_for_rebirth
        context["guests_for_xisuidan"] = guest_item_selection.guests_for_xisuidan
        context["guests_for_xidianka"] = guest_item_selection.guests_for_xidianka
        context["guests_for_soul_fusion"] = guest_item_selection.guests_for_soul_fusion
        context["guests_for_rarity_upgrade"] = guest_item_selection.guests_for_rarity_upgrade
        context["guests_for_disguise"] = guest_item_selection.guests_for_disguise
        context["guests_for_avatar_disguise"] = guest_item_selection.guests_for_avatar_disguise
        context["guest_disguise_avatar_options"] = (
            get_guest_disguise_avatar_options()
            if (guest_item_selection.has_guest_avatar_disguise_card and guest_item_selection.guests_for_avatar_disguise)
            else []
        )
    else:
        context["guests_for_rebirth"] = []
        context["guests_for_xisuidan"] = []
        context["guests_for_xidianka"] = []
        context["guests_for_soul_fusion"] = []
        context["guests_for_rarity_upgrade"] = []
        context["guests_for_disguise"] = []
        context["guests_for_avatar_disguise"] = []
        context["guest_disguise_avatar_options"] = []

    base_filter_query = _build_warehouse_url(
        tab=normalized_tab,
        category=normalized_category,
        subcategory=normalized_subcategory,
        search_query=normalized_search,
        rarity=normalized_rarity,
        binding=normalized_binding,
        usable_only=normalized_usable_only,
        sort_by=normalized_sort,
    ).lstrip("?")

    context["inventory_items"] = items_list
    context["warehouse_grain_quantity"] = (
        resolved_grain_quantity if resolved_grain_quantity is not None else get_warehouse_grain_quantity(manor)
    )
    context["categories"] = categories
    context["subcategories"] = subcategories
    context["selected_category"] = normalized_category
    context["selected_subcategory"] = normalized_subcategory
    context["search_query"] = normalized_search
    context["selected_rarity"] = normalized_rarity
    context["rarity_options"] = ITEM_RARITY_FILTER_OPTIONS
    context["binding_filter"] = normalized_binding
    context["binding_options"] = WAREHOUSE_BINDING_OPTIONS
    context["usable_only"] = normalized_usable_only
    context["sort_by"] = normalized_sort
    context["sort_options"] = WAREHOUSE_SORT_OPTIONS
    context["has_active_filters"] = has_item_filters or normalized_sort != "default"
    context["reset_filters_url"] = f"?tab={normalized_tab}"
    context["pagination_query"] = base_filter_query

    # 分页信息
    context["pagination"] = {
        "page": page_obj.number,
        "total_pages": paginator.num_pages,
        "total_count": paginator.count,
        "has_previous": page_obj.has_previous(),
        "has_next": page_obj.has_next(),
        "previous_page": page_obj.previous_page_number() if page_obj.has_previous() else None,
        "next_page": page_obj.next_page_number() if page_obj.has_next() else None,
    }

    return context
