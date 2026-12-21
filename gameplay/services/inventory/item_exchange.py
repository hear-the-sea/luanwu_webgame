"""仓库通用多选兑换处理器（支持道具、强制绑定与限次、以及每庄园唯一门客）。"""

from __future__ import annotations

from typing import Any, Callable, Dict

from core.exceptions import GuestAlreadyOwnedError, ItemNotConfiguredError, ItemNotUsableError
from gameplay.models import InventoryItem, ItemExchangeRecord, ItemTemplate

from .guest_summon import ensure_guest_capacity
from .payload_validation import (
    ItemUseContext,
    normalize_non_empty_string,
    normalize_positive_config_int,
    require_effect_payload_dict,
)

EXCHANGE_ITEM_ACTION = "exchange_item"


def _normalize_exchange_option(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ItemNotConfiguredError("exchange_options 配置异常")
    option_key = normalize_non_empty_string(raw.get("key"), field_name="exchange_options.key")
    label = normalize_non_empty_string(raw.get("label"), field_name="exchange_options.label")
    cost = normalize_positive_config_int(raw.get("cost"), field_name="exchange_options.cost")
    target_type = normalize_non_empty_string(raw.get("target_type"), field_name="exchange_options.target_type")
    if target_type not in {"item", "guest"}:
        raise ItemNotConfiguredError("exchange_options.target_type 配置异常")

    max_per_manor_raw = raw.get("max_per_manor")
    max_per_manor = (
        normalize_positive_config_int(max_per_manor_raw, field_name="exchange_options.max_per_manor")
        if max_per_manor_raw is not None
        else None
    )

    normalized: dict[str, Any] = {
        "key": option_key,
        "label": label,
        "description": str(raw.get("description") or ""),
        "cost": cost,
        "target_type": target_type,
        "max_per_manor": max_per_manor,
    }
    if target_type == "item":
        normalized["item_key"] = normalize_non_empty_string(raw.get("item_key"), field_name="exchange_options.item_key")
        normalized["quantity"] = normalize_positive_config_int(
            raw.get("quantity", 1),
            field_name="exchange_options.quantity",
        )
        normalized["force_bound"] = bool(raw.get("force_bound", False))
    else:
        normalized["template_key"] = normalize_non_empty_string(
            raw.get("template_key"),
            field_name="exchange_options.template_key",
        )
        normalized["exclusive"] = bool(raw.get("exclusive", True))
    return normalized


def parse_exchange_options(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_options = payload.get("exchange_options")
    if not isinstance(raw_options, list) or not raw_options:
        raise ItemNotConfiguredError("exchange_options 配置异常")
    options = [_normalize_exchange_option(entry) for entry in raw_options]
    keys = [entry["key"] for entry in options]
    if len(keys) != len(set(keys)):
        raise ItemNotConfiguredError("exchange_options.key 存在重复")
    return options


def build_exchange_modal_config(item: InventoryItem, *, manor: Any) -> dict[str, Any]:
    """为仓库兑换弹窗装配选项状态（实时读取库存、限兑余量与门客已拥有状态）。"""
    from guests.models import GuestTemplate
    from guests.services.template_identity import get_owned_non_repeatable_template_ids

    payload = require_effect_payload_dict(item)
    options = parse_exchange_options(payload)
    stock = int(getattr(item, "display_quantity", item.quantity) or 0)

    item_keys = [opt["item_key"] for opt in options if opt["target_type"] == "item"]
    guest_keys = [opt["template_key"] for opt in options if opt["target_type"] == "guest"]
    limited_option_keys = [opt["key"] for opt in options if opt["max_per_manor"] is not None]

    item_templates = (
        {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=item_keys).only("key", "name", "rarity", "image")}
        if item_keys
        else {}
    )
    guest_templates = (
        {
            tpl.key: tpl
            for tpl in GuestTemplate.objects.filter(key__in=guest_keys).only(
                "id", "key", "name", "rarity", "avatar", "growth_range", "flavor"
            )
        }
        if guest_keys
        else {}
    )

    exchanged_counts: dict[str, int] = {}
    if limited_option_keys and manor is not None:
        exchanged_counts = dict(
            ItemExchangeRecord.objects.filter(
                manor_id=manor.id,
                source_item_key=item.template.key,
                option_key__in=limited_option_keys,
            ).values_list("option_key", "exchanged_count")
        )

    owned_guest_keys: set[str] = set()
    if guest_keys and manor is not None:
        owned_guest_keys.update(
            manor.guests.filter(template__key__in=guest_keys).values_list("template__key", flat=True)
        )
        owned_non_repeat_ids = get_owned_non_repeatable_template_ids(manor.id)
        for key, tpl in guest_templates.items():
            if tpl.id in owned_non_repeat_ids:
                owned_guest_keys.add(key)

    rendered_options: list[dict[str, Any]] = []
    for opt in options:
        cost = opt["cost"]
        has_enough = stock >= cost
        max_per_manor = opt["max_per_manor"]
        used_count = exchanged_counts.get(opt["key"], 0)
        limit_reached = max_per_manor is not None and used_count >= max_per_manor
        if opt["target_type"] == "item":
            item_tpl = item_templates.get(opt["item_key"])
            icon_url = item_tpl.image.url if item_tpl and item_tpl.image else ""
            rarity = item_tpl.rarity if item_tpl else ""
            tpl_exists = item_tpl is not None
            already_owned = False
            if limit_reached:
                status_text = f"已达上限（{used_count}/{max_per_manor}）"
            elif max_per_manor is not None:
                status_text = (
                    f"需 {cost} 个 · 剩 {max_per_manor - used_count}/{max_per_manor}"
                    if has_enough
                    else f"数量不足（需 {cost} 个 · 剩 {max_per_manor - used_count}/{max_per_manor}）"
                )
            else:
                status_text = f"需 {cost} 个" if has_enough else f"数量不足（需 {cost} 个）"
        else:
            guest_tpl = guest_templates.get(opt["template_key"])
            icon_url = guest_tpl.avatar.url if guest_tpl and guest_tpl.avatar else ""
            rarity = guest_tpl.rarity if guest_tpl else ""
            tpl_exists = guest_tpl is not None
            already_owned = bool(opt["exclusive"] and opt["template_key"] in owned_guest_keys)
            if already_owned:
                status_text = "已拥有（限 1 位）"
            elif not has_enough:
                status_text = f"数量不足（需 {cost} 个）"
            else:
                status_text = f"需 {cost} 个 · 限 1 位" if opt["exclusive"] else f"需 {cost} 个"
        rendered_options.append(
            {
                **opt,
                "icon_url": icon_url,
                "rarity": rarity,
                "has_enough": has_enough,
                "already_owned": already_owned,
                "limit_reached": limit_reached,
                "is_available": bool(tpl_exists and has_enough and not already_owned and not limit_reached),
                "status_text": status_text,
            }
        )

    return {
        "title": str(payload.get("exchange_title") or f"{item.template.name}兑换"),
        "hint": str(payload.get("exchange_hint") or f"当前持有 {stock} 个{item.template.name}，请选择要兑换的奖励。"),
        "submit_text": str(payload.get("exchange_submit_text") or "确认兑换"),
        "stock": stock,
        "options": rendered_options,
        "has_any_available": any(opt["is_available"] for opt in rendered_options),
    }


def apply_item_exchange(
    item: InventoryItem,
    *,
    context: ItemUseContext,
    rng: Any,
    consume_required_items_fn: Callable[..., int],
    add_item_to_inventory_fn: Callable[..., Any],
) -> Dict[str, Any]:
    """执行仓库通用兑换：校验库存、限兑次数与唯一门客限制后扣除额外数量并发放奖励。"""
    payload = require_effect_payload_dict(item)
    options = parse_exchange_options(payload)
    selected_key = context.selected_exchange_option
    option_map = {entry["key"]: entry for entry in options}
    option = option_map.get(selected_key or "")
    if option is None:
        raise ItemNotUsableError(item.template.name, message="请选择有效的兑换项")

    cost = int(option["cost"])
    if context.binding_mode == "bound":
        available_stock = int(item.bound_quantity or 0)
    elif context.binding_mode == "unbound":
        available_stock = int(item.unbound_quantity or 0)
    else:
        available_stock = int(item.quantity or 0)
    if available_stock < cost:
        raise ItemNotUsableError(item.template.name, message=f"{item.template.name}数量不足，需要 {cost} 个")

    manor = item.manor
    max_per_manor = option["max_per_manor"]
    record: ItemExchangeRecord | None = None
    if max_per_manor is not None:
        record, _ = ItemExchangeRecord.objects.select_for_update().get_or_create(
            manor=manor,
            source_item_key=item.template.key,
            option_key=option["key"],
            defaults={"exchanged_count": 0},
        )
        if record.exchanged_count >= max_per_manor:
            raise ItemNotUsableError(
                item.template.name,
                message=f"「{option['label']}」已达兑换上限（{max_per_manor} 次）",
            )

    extra_cost = cost - 1
    if option["target_type"] == "item":
        target_template = ItemTemplate.objects.filter(key=option["item_key"]).first()
        if target_template is None:
            raise ItemNotConfiguredError(f"兑换目标道具不存在: {option['item_key']}")
        bound_used = (
            consume_required_items_fn(item, extra_cost, binding_mode=context.binding_mode) if extra_cost > 0 else 0
        )
        grant_bound = bool(option["force_bound"] or context.source_is_bound or bound_used > 0)
        quantity = int(option["quantity"])
        add_item_to_inventory_fn(
            manor,
            target_template.key,
            quantity,
            template=target_template,
            is_bound=grant_bound,
        )
        if record is not None:
            record.exchanged_count += 1
            record.save(update_fields=["exchanged_count", "updated_at"])
        bound_suffix = "（绑定）" if option["force_bound"] else ""
        return {
            "exchange_option": option["key"],
            "items": {target_template.key: quantity},
            "_message": f"消耗 {cost} 个{item.template.name}，兑换获得 {target_template.name}{bound_suffix} ×{quantity}",
        }

    from guests.models import GuestTemplate
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.template_identity import get_owned_non_repeatable_template_ids
    from guests.services.training import ensure_auto_training

    template = GuestTemplate.objects.filter(key=option["template_key"]).first()
    if template is None:
        raise ItemNotConfiguredError(f"兑换目标门客不存在: {option['template_key']}")

    ensure_guest_capacity(manor)
    if option["exclusive"]:
        owned_ids = get_owned_non_repeatable_template_ids(manor.id)
        if manor.guests.filter(template=template).exists() or template.id in owned_ids:
            raise GuestAlreadyOwnedError(template)

    if extra_cost > 0:
        consume_required_items_fn(item, extra_cost, binding_mode=context.binding_mode)

    summon_rng = rng.Random()
    custom_name = build_recruitment_custom_name(template, summon_rng)
    guest = create_guest_from_template(
        manor=manor,
        template=template,
        custom_name=custom_name,
        rng=summon_rng,
        assign_fallback_avatar=True,
    )
    ensure_auto_training(guest)
    if record is not None:
        record.exchanged_count += 1
        record.save(update_fields=["exchanged_count", "updated_at"])
    rarity_display = template.get_rarity_display()
    return {
        "exchange_option": option["key"],
        "guest_id": guest.id,
        "template_key": template.key,
        "_message": f"消耗 {cost} 个{item.template.name}，兑换获得门客 {guest.display_name}（{rarity_display}）",
    }
