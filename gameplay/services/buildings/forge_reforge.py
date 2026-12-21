"""铁匠铺装备前缀重铸服务层。"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping
from typing import Any

from django.db import transaction

from core.exceptions import ForgeOperationError, GameError, InsufficientStockError
from core.utils.db_locks import self_lock_targets
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.models import Manor as ManorModel
from trade.services.auction.constants import GOLD_BAR_ITEM_KEY
from trade.services.auction.gold_bars import get_frozen_gold_bars, get_frozen_gold_bars_locked

from ..equipment_affixes import (
    AFFIX_FIELD,
    AFFIX_LABELS,
    BASE_KEY_FIELD,
    build_equipment_affix_payload,
    equipment_affix_key,
    equipment_can_gain_affix,
    roll_equipment_reward_items_locked,
)
from ..inventory.core import (
    add_items_to_inventory_locked,
    consume_inventory_item_locked,
    get_item_quantity,
    validate_inventory_binding_mode,
)

REFORGEABLE_EFFECT_TYPES = frozenset({"equip_helmet", "equip_armor", "equip_shoes", "equip_weapon"})


def get_reforge_available_gold_bars(manor: Any, *, total_gold_bars: int | None = None) -> int:
    """获取可用于个人重铸的未冻结金条数量（含绑定与非绑定，扣除拍卖冻结份额）。"""
    total = get_item_quantity(manor, GOLD_BAR_ITEM_KEY) if total_gold_bars is None else int(total_gold_bars)
    if total <= 0:
        return 0
    frozen = get_frozen_gold_bars(manor)
    return max(0, total - frozen)


def _has_any_valid_affix_candidate(base_template: ItemTemplate) -> bool:
    return any(build_equipment_affix_payload(base_template, affix) is not None for affix in AFFIX_LABELS)


def resolve_reforge_base_template(
    template: ItemTemplate,
    *,
    supported_rarities: set[str],
    base_templates: Mapping[str, ItemTemplate] | None = None,
) -> tuple[ItemTemplate, str] | None:
    """解析装备对应的基础模板与当前前缀 key；不符合前缀重铸条件时返回 None。"""
    effect_type = str(template.effect_type or "")
    if effect_type not in REFORGEABLE_EFFECT_TYPES:
        return None
    if template.rarity not in supported_rarities:
        return None

    payload = template.effect_payload
    if not isinstance(payload, dict):
        return None

    base_key = payload.get(BASE_KEY_FIELD)
    affix = payload.get(AFFIX_FIELD)
    if base_key or affix:
        if (
            not isinstance(base_key, str)
            or not base_key.strip()
            or not isinstance(affix, str)
            or affix not in AFFIX_LABELS
        ):
            return None
        normalized_base_key = base_key.strip()
        if equipment_affix_key(normalized_base_key, affix) != template.key:
            return None
        base_template = (
            base_templates.get(normalized_base_key)
            if base_templates is not None
            else ItemTemplate.objects.filter(key=normalized_base_key).first()
        )
        if base_template is None:
            return None
        if base_template.effect_type != template.effect_type or base_template.rarity != template.rarity:
            return None
        current_affix = affix
    else:
        base_template = template
        current_affix = ""

    if not equipment_can_gain_affix(base_template):
        return None
    if not _has_any_valid_affix_candidate(base_template):
        return None
    return base_template, current_affix


def get_reforge_equipment_options(
    manor: Any,
    category: str | None = None,
    *,
    config: dict[str, Any],
    infer_equipment_category: Callable[[str, str | None], str | None],
    to_decompose_category: Callable[[str | None], str | None],
    category_labels: Mapping[str, str],
) -> list[dict[str, Any]]:
    """获取玩家仓库中可重铸前缀的装备列表及对应消耗状态。"""
    supported_rarities = set(config["supported_rarities"])
    rarity_labels: dict[str, str] = config["rarity_labels"]
    rarity_order: dict[str, int] = config["rarity_order"]
    costs_by_rarity: dict[str, dict[str, int]] = config["costs_by_rarity"]

    warehouse_items = list(
        InventoryItem.objects.filter(
            manor=manor,
            quantity__gt=0,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__effect_type__in=REFORGEABLE_EFFECT_TYPES,
            template__rarity__in=supported_rarities,
        )
        .select_related("template")
        .order_by("template__name", "id")
    )
    if not warehouse_items:
        return []

    referenced_base_keys: set[str] = set()
    for item in warehouse_items:
        payload = item.template.effect_payload
        if isinstance(payload, dict):
            raw_base_key = payload.get(BASE_KEY_FIELD)
            if isinstance(raw_base_key, str) and raw_base_key.strip():
                referenced_base_keys.add(raw_base_key.strip())

    base_templates: dict[str, ItemTemplate] = (
        {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=referenced_base_keys)}
        if referenced_base_keys
        else {}
    )

    eligible_rows: list[tuple[InventoryItem, ItemTemplate, str, str]] = []
    used_rarities: set[str] = set()
    for item in warehouse_items:
        resolved = resolve_reforge_base_template(
            item.template,
            supported_rarities=supported_rarities,
            base_templates=base_templates,
        )
        if resolved is None:
            continue
        base_template, current_affix = resolved
        item_category = infer_equipment_category(base_template.key, base_template.effect_type)
        reforge_category = to_decompose_category(item_category)
        if category and reforge_category != category:
            continue
        if item.template.rarity not in costs_by_rarity:
            continue
        eligible_rows.append((item, base_template, current_affix, reforge_category or ""))
        used_rarities.add(item.template.rarity)

    if not eligible_rows:
        return []

    material_keys: set[str] = {
        mat_key for rarity in used_rarities for mat_key in (costs_by_rarity.get(rarity) or {}).keys()
    }
    material_templates = {
        tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=material_keys).only("key", "name")
    }
    material_quantities: dict[str, int] = {}
    for mat_key, qty in InventoryItem.objects.filter(
        manor=manor,
        template__key__in=material_keys,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        quantity__gt=0,
    ).values_list("template__key", "quantity"):
        material_quantities[str(mat_key)] = material_quantities.get(str(mat_key), 0) + int(qty or 0)

    if GOLD_BAR_ITEM_KEY in material_keys:
        material_quantities[GOLD_BAR_ITEM_KEY] = get_reforge_available_gold_bars(
            manor,
            total_gold_bars=material_quantities.get(GOLD_BAR_ITEM_KEY, 0),
        )

    options: list[dict[str, Any]] = []
    for item, base_template, current_affix, reforge_category in eligible_rows:
        rarity = item.template.rarity
        raw_costs = costs_by_rarity[rarity]
        costs: list[dict[str, Any]] = []
        can_afford = True
        for mat_key, required_amount in raw_costs.items():
            current_amount = material_quantities.get(mat_key, 0)
            if current_amount < required_amount:
                can_afford = False
            costs.append(
                {
                    "key": mat_key,
                    "name": getattr(material_templates.get(mat_key), "name", mat_key),
                    "required": required_amount,
                    "current": current_amount,
                }
            )
        cost_summary = "、".join(f"{cost['name']}×{cost['required']}" for cost in costs)
        bound_qty = int(item.bound_quantity)
        unbound_qty = max(0, int(item.quantity) - bound_qty)
        options.append(
            {
                "key": item.template.key,
                "name": item.template.name,
                "base_key": base_template.key,
                "base_name": base_template.name,
                "current_affix": current_affix,
                "current_affix_label": AFFIX_LABELS[current_affix] if current_affix else "无前缀",
                "has_affix": bool(current_affix),
                "effect_summary": str(getattr(item.template, "equipment_effect_summary", "") or ""),
                "rarity": rarity,
                "rarity_label": rarity_labels.get(rarity, rarity),
                "quantity": int(item.quantity),
                "bound_quantity": bound_qty,
                "unbound_quantity": unbound_qty,
                "has_mixed_binding": bound_qty > 0 and unbound_qty > 0,
                "default_binding_mode": "bound" if bound_qty > 0 else "unbound",
                "effect_type": item.template.effect_type,
                "category": reforge_category,
                "category_name": category_labels.get(reforge_category, reforge_category) if reforge_category else "",
                "image_url": item.template.image.url if item.template.image else "",
                "costs": costs,
                "cost_summary": cost_summary,
                "can_afford": can_afford,
            }
        )

    options.sort(key=lambda row: (-rarity_order.get(row["rarity"], 0), row["name"]))
    return options


def reforge_equipment_affix(
    manor: Any,
    equipment_key: str,
    *,
    binding_mode: str | None = None,
    config: dict[str, Any],
    rng: random.Random | Any | None = None,
) -> dict[str, Any]:
    """按品质消耗对应锻造材料（紫/橙额外消耗 1 根金条），按首次产出概率重新随机一件装备的前缀。

    锁定顺序：Manor -> InventoryItem(id ASC) -> FrozenGoldBar(pk ASC)，避免与拍卖并发形成死锁。
    """
    normalized_key = str(equipment_key or "").strip()
    if not normalized_key:
        raise ForgeOperationError("请选择要重铸的装备")

    normalized_binding_mode = (binding_mode or "").strip() or None
    try:
        validate_inventory_binding_mode(normalized_binding_mode)
    except GameError as exc:
        raise ForgeOperationError(str(exc)) from exc

    target_template = ItemTemplate.objects.filter(key=normalized_key).first()
    if target_template is None:
        raise ForgeOperationError("仓库中没有该装备")

    supported_rarities = set(config["supported_rarities"])
    costs_by_rarity: dict[str, dict[str, int]] = config["costs_by_rarity"]
    resolved = resolve_reforge_base_template(target_template, supported_rarities=supported_rarities)
    if resolved is None:
        raise ForgeOperationError("该装备不支持前缀重铸")
    base_template, _current_affix = resolved

    costs = costs_by_rarity.get(target_template.rarity)
    if not costs:
        raise ForgeOperationError("重铸配置缺失，请联系管理员", rarity=target_template.rarity)
    if normalized_key in costs:
        raise AssertionError("reforge equipment key cannot overlap with material costs")

    cost_template_names = {
        tpl.key: tpl.name for tpl in ItemTemplate.objects.filter(key__in=costs.keys()).only("key", "name")
    }
    keys_to_lock = {normalized_key, *costs.keys()}

    with transaction.atomic():
        locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)
        locked_items = {
            item.template.key: item
            for item in InventoryItem.objects.select_for_update(of=self_lock_targets())
            .select_related("template")
            .filter(
                manor=locked_manor,
                template__key__in=keys_to_lock,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
            .order_by("id")
        }

        locked_equipment = locked_items.get(normalized_key)
        if locked_equipment is None or locked_equipment.quantity < 1:
            raise ForgeOperationError("仓库中没有该装备")
        if normalized_binding_mode == "bound" and locked_equipment.bound_quantity < 1:
            raise ForgeOperationError(f"仓库中没有可重铸的绑定「{locked_equipment.template.name}」")
        if normalized_binding_mode == "unbound" and locked_equipment.unbound_quantity < 1:
            raise ForgeOperationError(f"仓库中没有可重铸的非绑定「{locked_equipment.template.name}」")

        frozen_gold_bars = get_frozen_gold_bars_locked(locked_manor) if GOLD_BAR_ITEM_KEY in costs else 0
        for mat_key, required_amount in costs.items():
            mat_item = locked_items.get(mat_key)
            have_total = int(mat_item.quantity) if mat_item is not None else 0
            if mat_key == GOLD_BAR_ITEM_KEY:
                available_gold = max(0, have_total - frozen_gold_bars)
                if available_gold < required_amount:
                    if frozen_gold_bars > 0:
                        raise ForgeOperationError(
                            f"可用金条不足，需要 {required_amount} 根"
                            f"（当前可用 {available_gold} 根，{frozen_gold_bars} 根正被拍卖冻结）"
                        )
                    raise ForgeOperationError(f"可用金条不足，需要 {required_amount} 根（当前 {available_gold} 根）")
            elif have_total < required_amount:
                mat_name = cost_template_names.get(mat_key, "所需材料")
                raise ForgeOperationError(f"{mat_name}不足，需要 {required_amount} 个（当前 {have_total} 个）")

        try:
            bound_used = consume_inventory_item_locked(
                locked_equipment,
                1,
                binding_mode=normalized_binding_mode,
            )
            for mat_key, required_amount in costs.items():
                mat_item = locked_items[mat_key]
                consume_inventory_item_locked(
                    mat_item,
                    required_amount,
                    allow_frozen_gold_bars=(mat_key == GOLD_BAR_ITEM_KEY),
                    allow_bound=True,
                )
        except InsufficientStockError as exc:
            raise ForgeOperationError(str(exc)) from exc

        output_is_bound = bound_used > 0
        rolled_items, rolled_templates = roll_equipment_reward_items_locked(
            {base_template.key: 1},
            templates={base_template.key: base_template},
            rng=rng,
        )
        add_items_to_inventory_locked(
            locked_manor,
            rolled_items,
            templates=rolled_templates,
            is_bound=output_is_bound,
        )

    result_key = next(iter(rolled_items))
    result_template = rolled_templates[result_key]
    result_payload = result_template.effect_payload if isinstance(result_template.effect_payload, dict) else {}
    raw_result_affix = result_payload.get(AFFIX_FIELD)
    result_affix = raw_result_affix if isinstance(raw_result_affix, str) and raw_result_affix in AFFIX_LABELS else ""

    return {
        "source_key": normalized_key,
        "source_name": target_template.name,
        "base_key": base_template.key,
        "result_key": result_template.key,
        "result_name": result_template.name,
        "result_affix": result_affix,
        "result_affix_label": AFFIX_LABELS[result_affix] if result_affix else "无前缀",
        "result_effect_summary": str(getattr(result_template, "equipment_effect_summary", "") or ""),
        "is_bound": output_is_bound,
        "costs": dict(costs),
    }
