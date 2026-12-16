"""Guest summon and super guest summon item usage handlers."""

from __future__ import annotations

from typing import Any, Callable, Dict, List

from core.exceptions import (
    GuestAlreadyOwnedError,
    GuestCapacityFullError,
    ItemNotConfiguredError,
    ItemNotUsableError,
    NoTemplateAvailableError,
)
from gameplay.models import InventoryItem, Manor
from gameplay.services.qiannv_rewards import NING_KEY, record_ning_summon

from .payload_validation import (
    ItemUseContext,
    collect_weighted_template_choices,
    normalize_non_empty_string_list,
    require_effect_payload_dict,
)


def ensure_guest_capacity(manor: Manor) -> None:
    if manor.active_guest_count >= manor.guest_capacity:
        raise GuestCapacityFullError()


def _weighted_choose_template_key(template_keys: List[str], weights: List[int], *, rng: Any) -> str:
    total_weight = sum(weights)
    roll = rng.random() * total_weight
    chosen_key = template_keys[-1]
    cumulative = 0
    for template_key, weight in zip(template_keys, weights):
        cumulative += weight
        if roll < cumulative:
            chosen_key = template_key
            break
    return chosen_key


def apply_guest_summon(
    item: InventoryItem,
    *,
    context: ItemUseContext,
    rng: Any,
    consume_required_items_fn: Callable[..., bool],
) -> Dict[str, Any]:
    """使用门客召唤卡：按权重随机获得一个门客模板并直接加入聚贤庄。"""
    payload = require_effect_payload_dict(item)
    choices = payload.get("choices")
    if not isinstance(choices, list):
        raise ItemNotConfiguredError("choices 配置异常")

    template_keys, weights = collect_weighted_template_choices(choices)
    if not template_keys:
        raise ItemNotConfiguredError("choices 配置异常")

    player_choice = payload.get("player_choice", False)
    if not isinstance(player_choice, bool):
        raise ItemNotConfiguredError("player_choice 配置异常")
    selected_key = context.selected_guest_template_key
    if player_choice:
        if not isinstance(selected_key, str) or selected_key not in template_keys:
            raise ItemNotUsableError(item.template.name, message="请选择有效的兑换门客")
        chosen_key = selected_key
    else:
        if selected_key is not None:
            raise ItemNotUsableError(item.template.name, message="此物品不支持选择兑换门客")
        chosen_key = _weighted_choose_template_key(template_keys, weights, rng=rng)

    manor = item.manor
    ensure_guest_capacity(manor)

    from guests.models import GuestTemplate
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.template_identity import get_owned_non_repeatable_template_ids
    from guests.services.training import ensure_auto_training
    from guests.services.world_unique import (
        claim_world_unique_guest_from_scroll,
        is_world_unique_summon_source,
        is_world_unique_template,
    )

    template = GuestTemplate.objects.filter(key=chosen_key).first()
    if not template:
        raise ItemNotConfiguredError(f"门客模板不存在: {chosen_key}")

    if is_world_unique_template(template) and not is_world_unique_summon_source(item.template.key, template.key):
        raise ItemNotUsableError(
            template.name,
            message="全服唯一门客只能通过专属召唤卷轴获得",
        )

    exclusive_template_keys_raw = payload.get("exclusive_template_keys")
    normalized_exclusive_keys: list[str] = []
    if exclusive_template_keys_raw is not None:
        normalized_exclusive_keys = normalize_non_empty_string_list(
            exclusive_template_keys_raw,
            field_name="exclusive_template_keys",
        )
        if normalized_exclusive_keys:
            exclusive_template_ids = set(
                GuestTemplate.objects.filter(key__in=normalized_exclusive_keys).values_list("id", flat=True)
            )
            if manor.guests.filter(
                template__key__in=normalized_exclusive_keys
            ).exists() or exclusive_template_ids & get_owned_non_repeatable_template_ids(manor.id):
                raise GuestAlreadyOwnedError(template)

    if template.key == NING_KEY:
        record_ning_summon(manor, template)
    consume_required_items_fn(manor, payload, source_item=item, context=context)

    summon_rng = rng.Random()
    custom_name = build_recruitment_custom_name(template, summon_rng)
    if is_world_unique_template(template):
        guest = claim_world_unique_guest_from_scroll(
            manor,
            item.template.key,
            template,
            custom_name=custom_name,
            rng=summon_rng,
        )
    else:
        guest = create_guest_from_template(
            manor=manor,
            template=template,
            custom_name=custom_name,
            rng=summon_rng,
            assign_fallback_avatar=True,
        )
        ensure_auto_training(guest)

    rarity_display = template.get_rarity_display()
    cleared_peace_shield = bool(getattr(guest, "_cleared_peace_shield", False))
    message = f"获得门客 {guest.display_name}（{rarity_display}）"
    if cleared_peace_shield:
        message += "，已自动解除当前免战保护"
    result: Dict[str, Any] = {
        "获得门客": guest.display_name,
        "稀有度": rarity_display,
        "全服唯一": is_world_unique_template(template),
        "_message": message,
    }
    if cleared_peace_shield:
        result["已解除免战"] = True
    return result


def apply_super_guest_summon(item: InventoryItem, *, rng: Any) -> Dict[str, Any]:
    """从当前在野且本庄园尚未拥有的可招募橙色门客中随机召唤一名。"""
    from guests.models import GuestRarity
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.recruitment_templates import _get_recruitable_templates_by_rarity
    from guests.services.template_identity import get_owned_non_repeatable_template_ids
    from guests.services.training import ensure_auto_training
    from guests.services.world_unique import (
        claim_recruitable_world_unique_guest_locked,
        get_occupied_world_unique_template_ids,
        is_world_unique_template,
    )

    manor = item.manor
    ensure_guest_capacity(manor)

    templates_by_rarity = _get_recruitable_templates_by_rarity(include_world_unique=True)
    recruitable_orange_templates = [
        template
        for template in templates_by_rarity.get(GuestRarity.ORANGE, [])
        if template.recruitable and not template.is_hermit
    ]
    owned_template_ids = get_owned_non_repeatable_template_ids(manor.id)
    occupied_unique_ids = get_occupied_world_unique_template_ids()
    available_templates = [
        template
        for template in recruitable_orange_templates
        if template.id not in owned_template_ids and template.id not in occupied_unique_ids
    ]
    if not available_templates:
        raise NoTemplateAvailableError("当前全服已无在野的可招募橙色门客")

    summon_rng = rng.Random()
    remaining_templates = list(available_templates)
    skipped_unique_templates: list[Any] = []
    guest = None
    chosen_template = None
    # 首轮随机探测使用 skip_locked=True，避免并发随机顺序探测 WorldUniqueGuest 行产生 AB-BA 死锁。
    while remaining_templates:
        template = rng.choice(remaining_templates)
        if is_world_unique_template(template):
            claimed = claim_recruitable_world_unique_guest_locked(
                manor,
                template,
                custom_name=build_recruitment_custom_name(template, summon_rng),
                rng=summon_rng,
                grant_skills=True,
                assign_fallback_avatar=True,
                skip_locked=True,
            )
            if claimed is not None:
                guest = claimed
                chosen_template = template
                break
            skipped_unique_templates.append(template)
            remaining_templates = [candidate for candidate in remaining_templates if candidate.id != template.id]
            continue

        guest = create_guest_from_template(
            manor=manor,
            template=template,
            custom_name=build_recruitment_custom_name(template, summon_rng),
            rng=summon_rng,
            assign_fallback_avatar=True,
        )
        chosen_template = template
        break

    # 若首轮因并发锁跳过而未命中，按 template_id 升序做一次稳定阻塞兜底，杜绝锁序交叉与误报空池。
    if guest is None and skipped_unique_templates:
        for template in sorted(skipped_unique_templates, key=lambda item_tpl: int(item_tpl.id)):
            claimed = claim_recruitable_world_unique_guest_locked(
                manor,
                template,
                custom_name=build_recruitment_custom_name(template, summon_rng),
                rng=summon_rng,
                grant_skills=True,
                assign_fallback_avatar=True,
                skip_locked=False,
            )
            if claimed is not None:
                guest = claimed
                chosen_template = template
                break

    if guest is None or chosen_template is None:
        raise NoTemplateAvailableError("当前全服已无在野的可招募橙色门客")

    ensure_auto_training(guest)

    rarity_display = chosen_template.get_rarity_display()
    result: Dict[str, Any] = {
        "获得门客": guest.display_name,
        "稀有度": rarity_display,
        "_message": f"获得门客 {guest.display_name}（{rarity_display}）",
    }
    if is_world_unique_template(chosen_template):
        result["全服唯一"] = True
    return result
