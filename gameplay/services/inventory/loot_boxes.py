"""Loot-box parsing, rolling, and batch opening handlers."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

from common.utils.random_utils import weighted_random_choice
from core.exceptions import ItemNotConfiguredError, ItemNotFoundError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.qiannv_rewards import QIANNV_BONUS_CHANCES, QIANNV_CHEST_KEY, WATERMELON, roll_chest_bonuses

from .core import add_item_to_inventory_locked, add_items_to_inventory_locked
from .payload_validation import (
    ItemUseContext,
    format_resource_parts,
    normalize_item_reward_entries,
    normalize_non_empty_string_list,
    normalize_probability,
    normalize_random_item_groups,
    normalize_resource_reward_mapping,
    normalize_weighted_item_choices,
    require_effect_payload_dict,
)

logger = logging.getLogger(__name__)


def parse_loot_box_config(item: InventoryItem) -> dict[str, Any]:
    """解析并校验宝箱配置，批量开启时仅校验和预加载模板一次。"""
    payload = require_effect_payload_dict(item)
    if not payload:
        raise ItemNotConfiguredError()

    strict_rewards = payload.get("mission_reward_version") == 1
    resources = normalize_resource_reward_mapping(payload.get("resources"), field_name="resources")
    item_rewards = normalize_item_reward_entries(payload.get("item_rewards"), field_name="item_rewards")
    random_item_groups = normalize_random_item_groups(
        payload.get("random_item_groups"),
        field_name="random_item_groups",
    )

    # 专属任务宝箱不可静默丢失奖励。先校验全部候选，缺模板时
    # 保留整箱等待配置修复；普通历史宝箱维持原有兼容策略。
    if strict_rewards:
        configured_keys = {str(reward["item_key"]) for reward in item_rewards}
        for group in random_item_groups:
            configured_keys.update(str(choice["item_key"]) for choice in group["choices"])
        if getattr(item.template, "key", None) == QIANNV_CHEST_KEY:
            configured_keys.update(QIANNV_BONUS_CHANCES)
            configured_keys.add(WATERMELON)
        available_keys = set(ItemTemplate.objects.filter(key__in=configured_keys).values_list("key", flat=True))
        if not configured_keys or configured_keys - available_keys:
            raise ItemNotConfiguredError("宝箱奖励配置尚未完整同步，宝箱已保留，请稍后再试")

    silver_min: int | None = None
    silver_max: int | None = None
    silver_min_raw = payload.get("silver_min")
    silver_max_raw = payload.get("silver_max")
    if silver_min_raw is not None or silver_max_raw is not None:
        if isinstance(silver_min_raw, bool) or isinstance(silver_max_raw, bool):
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")
        try:
            silver_min = int(silver_min_raw if silver_min_raw is not None else 0)
            silver_max = int(silver_max_raw if silver_max_raw is not None else silver_min)
        except (TypeError, ValueError):
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")

        if silver_min < 0 or silver_max < 0 or silver_max < silver_min:
            raise ItemNotConfiguredError("silver_min/silver_max 配置异常")

    gear_keys_raw = payload.get("gear_keys")
    gear_keys = (
        normalize_non_empty_string_list(gear_keys_raw, field_name="gear_keys") if gear_keys_raw is not None else []
    )
    gear_choices_raw = payload.get("gear_choices")
    gear_choices = (
        normalize_weighted_item_choices(gear_choices_raw, field_name="gear_choices")
        if gear_choices_raw is not None
        else []
    )
    gear_chance = normalize_probability(payload.get("gear_chance"), field_name="gear_chance")

    skill_book_chance = normalize_probability(payload.get("skill_book_chance"), field_name="skill_book_chance")
    skill_book_keys_raw = payload.get("skill_book_keys")
    skill_book_keys = (
        normalize_non_empty_string_list(skill_book_keys_raw, field_name="skill_book_keys")
        if skill_book_keys_raw is not None
        else []
    )
    skill_book_choices_raw = payload.get("skill_book_choices")
    skill_book_choices = (
        normalize_weighted_item_choices(skill_book_choices_raw, field_name="skill_book_choices")
        if skill_book_choices_raw is not None
        else []
    )

    return {
        "strict_rewards": strict_rewards,
        "resources": resources,
        "item_rewards": item_rewards,
        "random_item_groups": random_item_groups,
        "silver_min": silver_min,
        "silver_max": silver_max,
        "gear_keys": gear_keys,
        "gear_choices": gear_choices,
        "gear_chance": gear_chance,
        "skill_book_chance": skill_book_chance,
        "skill_book_keys": skill_book_keys,
        "skill_book_choices": skill_book_choices,
    }


def _roll_and_grant_single_loot_box(
    item: InventoryItem,
    config: dict[str, Any],
    *,
    source_is_bound: bool,
    rng: Any,
    grant_item_resources_fn: Callable[..., tuple[dict[str, int], dict[str, int]]],
    roll_equipment_reward_items_fn: Callable[..., tuple[dict[str, int], dict[str, Any]]],
    add_items_to_inventory_fn: Callable[..., Any] = add_items_to_inventory_locked,
    add_item_to_inventory_fn: Callable[..., Any] = add_item_to_inventory_locked,
    weighted_random_choice_fn: Callable[..., Any] = weighted_random_choice,
    single_rewards: list[str] | None,
    single_overflow_resources: dict[str, int] | None = None,
    skipped_bonus_items: list[str],
    total_resources: dict[str, int],
    total_overflow_resources: dict[str, int] | None = None,
    total_items: dict[str, int],
    total_gears: dict[str, int],
    total_skill_books: dict[str, int],
) -> int:
    """执行单次宝箱掷骰与发放，返回本次随机银两实际入账值。"""
    manor = item.manor
    strict_rewards: bool = config["strict_rewards"]
    granted_random_silver = 0

    # 1. 固定资源掉落（可选）
    resources: dict[str, int] = config["resources"]
    if resources:
        result, overflow = grant_item_resources_fn(
            manor,
            resources,
            item.template.name,
            is_bound=source_is_bound,
        )
        for res_key, amount in result.items():
            if amount > 0:
                total_resources[res_key] = total_resources.get(res_key, 0) + amount
        for res_key, amount in (overflow or {}).items():
            if amount > 0:
                if total_overflow_resources is not None:
                    total_overflow_resources[res_key] = total_overflow_resources.get(res_key, 0) + amount
                if single_overflow_resources is not None:
                    single_overflow_resources[res_key] = single_overflow_resources.get(res_key, 0) + amount
        if single_rewards is not None:
            parts = format_resource_parts(result)
            if parts:
                single_rewards.append("资源：" + "、".join(parts))

    # 2. 普通物品掉落（随机数量，可选）
    for reward in config["item_rewards"]:
        item_key = str(reward["item_key"])
        quantity = rng.randint(int(reward["min_quantity"]), int(reward["max_quantity"]))
        if quantity <= 0:
            continue
        try:
            actual_items, actual_templates = roll_equipment_reward_items_fn({item_key: quantity}, rng=rng)
            add_items_to_inventory_fn(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_items[name] = total_items.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"物品【{name}】×{amount}")
        except ItemNotFoundError as exc:
            if strict_rewards:
                raise ItemNotConfiguredError("宝箱奖励配置异常，宝箱已保留") from exc
            logger.warning(
                "loot box item reward grant skipped: manor_id=%s loot_box_item_id=%s reward_item_key=%s error=%s",
                manor.id,
                item.id,
                item_key,
                exc,
            )
            skipped_bonus_items.append(item_key)

    # 3. 独立概率物品组（每组命中后按权重选择一种物品）
    for group in config["random_item_groups"]:
        if rng.random() >= float(group["chance"]):
            continue
        choices = group["choices"]
        weights = [float(choice["weight"]) for choice in choices]
        if any("quantity" in choice for choice in choices):
            selected_choice = weighted_random_choice_fn(choices, weights, rng)
            item_key = str(selected_choice["item_key"])
        else:
            # 保留历史宝箱传入物品 key 的调用约定及随机序列。
            item_key = weighted_random_choice_fn([str(choice["item_key"]) for choice in choices], weights, rng)
            selected_choice = {}
        quantity = (
            int(selected_choice["quantity"])
            if "quantity" in selected_choice
            else rng.randint(int(group["min_quantity"]), int(group["max_quantity"]))
        )
        if quantity <= 0:
            continue
        try:
            actual_items, actual_templates = roll_equipment_reward_items_fn({item_key: quantity}, rng=rng)
            add_items_to_inventory_fn(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_items[name] = total_items.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"物品【{name}】×{amount}")
        except ItemNotFoundError as exc:
            if strict_rewards:
                raise ItemNotConfiguredError("宝箱奖励配置异常，宝箱已保留") from exc
            logger.warning(
                "loot box random item group grant skipped: manor_id=%s loot_box_item_id=%s reward_item_key=%s error=%s",
                manor.id,
                item.id,
                item_key,
                exc,
            )
            skipped_bonus_items.append(item_key)

    # 4. 随机银两（可选）
    silver_min = config["silver_min"]
    silver_max = config["silver_max"]
    if silver_min is not None and silver_max is not None:
        rolled_silver = rng.randint(silver_min, silver_max)
        if rolled_silver > 0:
            silver_result, silver_overflow = grant_item_resources_fn(
                manor,
                {"silver": rolled_silver},
                item.template.name,
            )
            granted_random_silver = silver_result.get("silver", 0)
            if granted_random_silver > 0 and single_rewards is not None:
                single_rewards.append(f"银两+{granted_random_silver}")
            for res_key, amount in (silver_overflow or {}).items():
                if amount > 0:
                    if total_overflow_resources is not None:
                        total_overflow_resources[res_key] = total_overflow_resources.get(res_key, 0) + amount
                    if single_overflow_resources is not None:
                        single_overflow_resources[res_key] = single_overflow_resources.get(res_key, 0) + amount

    # 5. 装备掉落（概率，随机一件）
    gear_chance: float = config["gear_chance"]
    gear_choices: list[dict[str, int | str]] = config["gear_choices"]
    gear_keys: list[str] = config["gear_keys"]
    if gear_chance > 0 and (gear_choices or gear_keys) and rng.random() < gear_chance:
        from guests.models import GearTemplate
        from guests.services.equipment import give_gear
        from guests.utils.equipment_utils import EQUIP_SLOT_MAP

        if gear_choices:
            choice_keys = [str(entry["item_key"]) for entry in gear_choices]
            choice_weights = [float(entry["weight"]) for entry in gear_choices]
            gear_key = weighted_random_choice_fn(choice_keys, choice_weights, rng)
        else:
            gear_key = rng.choice(gear_keys)

        item_template = ItemTemplate.objects.filter(key=gear_key).first()
        if item_template and item_template.effect_type in EQUIP_SLOT_MAP:
            actual_items, actual_templates = roll_equipment_reward_items_fn(
                {gear_key: 1}, templates={gear_key: item_template}, rng=rng
            )
            add_items_to_inventory_fn(manor, actual_items, templates=actual_templates, is_bound=source_is_bound)
            for key, amount in actual_items.items():
                name = actual_templates[key].name
                total_gears[name] = total_gears.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"装备【{name}】")
        else:
            gear_template = GearTemplate.objects.filter(key=gear_key).first()
            if gear_template:
                # Keep supporting legacy gear-only keys that do not have an
                # ItemTemplate representation in the warehouse.
                gear = give_gear(manor, gear_template, is_bound=source_is_bound)
                name = gear.template.name
                total_gears[name] = total_gears.get(name, 0) + 1
                if single_rewards is not None:
                    single_rewards.append(f"装备【{name}】")
            else:
                skipped_bonus_items.append(gear_key)

    # 6. 技能书掉落（概率，随机一本）
    skill_book_chance: float = config["skill_book_chance"]
    skill_book_choices: list[dict[str, int | str]] = config["skill_book_choices"]
    skill_book_keys: list[str] = config["skill_book_keys"]
    if skill_book_chance > 0 and (skill_book_choices or skill_book_keys) and rng.random() < skill_book_chance:
        if skill_book_choices:
            choice_keys = [str(entry["item_key"]) for entry in skill_book_choices]
            choice_weights = [float(entry["weight"]) for entry in skill_book_choices]
            book_key = weighted_random_choice_fn(choice_keys, choice_weights, rng)
        else:
            book_key = rng.choice(skill_book_keys)
        try:
            book_template = ItemTemplate.objects.filter(key=book_key).first()
            if book_template is None:
                raise ItemNotFoundError(book_key)
            add_item_to_inventory_fn(
                manor,
                book_key,
                1,
                template=book_template,
                is_bound=source_is_bound,
            )
            book_name = book_template.name or "未知技能书"
            total_skill_books[book_name] = total_skill_books.get(book_name, 0) + 1
            if single_rewards is not None:
                single_rewards.append(f"技能书【{book_name}】")
        except ItemNotFoundError as exc:
            logger.warning(
                "loot box bonus item grant skipped: manor_id=%s loot_box_item_id=%s bonus_item_key=%s error=%s",
                manor.id,
                item.id,
                book_key,
                exc,
            )
            skipped_bonus_items.append(book_key)

    return granted_random_silver


def apply_loot_box_batch(
    item: InventoryItem,
    *,
    quantity: int = 1,
    context: ItemUseContext,
    rng: Any,
    grant_item_resources_fn: Callable[..., tuple[dict[str, int], dict[str, int]]],
    roll_equipment_reward_items_fn: Callable[..., tuple[dict[str, int], dict[str, Any]]],
    add_items_to_inventory_fn: Callable[..., Any] = add_items_to_inventory_locked,
    add_item_to_inventory_fn: Callable[..., Any] = add_item_to_inventory_locked,
    weighted_random_choice_fn: Callable[..., Any] = weighted_random_choice,
) -> Dict[str, Any]:
    """使用一个或多个宝箱类物品，批量开启时聚合展示总奖励。"""
    config = parse_loot_box_config(item)
    single_rewards: list[str] | None = [] if quantity == 1 else None
    single_overflow_resources: dict[str, int] | None = {} if quantity == 1 else None
    skipped_bonus_items: list[str] = []
    total_resources: dict[str, int] = {}
    total_overflow_resources: dict[str, int] = {}
    total_items: dict[str, int] = {}
    total_gears: dict[str, int] = {}
    total_skill_books: dict[str, int] = {}
    total_random_silver = 0

    initial_bound_quantity = int(item.bound_quantity)
    for roll_index in range(quantity):
        roll_source_is_bound = (
            roll_index < initial_bound_quantity
            if quantity > 1 and context.binding_mode is None
            else context.source_is_bound
        )
        total_random_silver += _roll_and_grant_single_loot_box(
            item,
            config,
            source_is_bound=roll_source_is_bound,
            rng=rng,
            grant_item_resources_fn=grant_item_resources_fn,
            roll_equipment_reward_items_fn=roll_equipment_reward_items_fn,
            add_items_to_inventory_fn=add_items_to_inventory_fn,
            add_item_to_inventory_fn=add_item_to_inventory_fn,
            weighted_random_choice_fn=weighted_random_choice_fn,
            single_rewards=single_rewards,
            single_overflow_resources=single_overflow_resources,
            skipped_bonus_items=skipped_bonus_items,
            total_resources=total_resources,
            total_overflow_resources=total_overflow_resources,
            total_items=total_items,
            total_gears=total_gears,
            total_skill_books=total_skill_books,
        )

    if getattr(item.template, "key", None) == QIANNV_CHEST_KEY:
        bonuses = roll_chest_bonuses(item.manor, quantity, rng)
        if bonuses:
            templates = ItemTemplate.objects.in_bulk(bonuses, field_name="key")
            add_items_to_inventory_fn(item.manor, bonuses, templates=templates, is_bound=True)
            for key, amount in bonuses.items():
                name = templates[key].name
                total_items[name] = total_items.get(name, 0) + amount
                if single_rewards is not None:
                    single_rewards.append(f"物品【{name}】×{amount}")

    if quantity == 1:
        rewards = single_rewards if single_rewards is not None else []
        overflow_parts = format_resource_parts(single_overflow_resources or {})
        if rewards:
            reward_text = "、".join(rewards)
            overflow_suffix = f"；因容量上限未获得：{'、'.join(overflow_parts)}" if overflow_parts else ""
            message = f"打开宝箱获得：{reward_text}{overflow_suffix}"
        elif overflow_parts:
            message = f"打开宝箱未能获得资源（因容量上限未获得：{'、'.join(overflow_parts)}）"
        else:
            message = "打开宝箱获得：空"
        return {
            "rewards": rewards,
            "overflow_resources": single_overflow_resources or {},
            "skipped_bonus_items": skipped_bonus_items,
            "_message": message,
        }

    aggregated_rewards: list[str] = []
    if total_resources:
        merged_resources = dict(total_resources)
        if total_random_silver > 0:
            merged_resources["silver"] = merged_resources.get("silver", 0) + total_random_silver
        aggregated_rewards.append("资源：" + "、".join(format_resource_parts(merged_resources)))
    elif total_random_silver > 0:
        aggregated_rewards.append(f"资源：银两+{total_random_silver}")

    for name, amount in total_items.items():
        aggregated_rewards.append(f"物品【{name}】×{amount}")
    for name, amount in total_gears.items():
        aggregated_rewards.append(f"装备【{name}】" if amount == 1 else f"装备【{name}】×{amount}")
    for name, amount in total_skill_books.items():
        aggregated_rewards.append(f"技能书【{name}】" if amount == 1 else f"技能书【{name}】×{amount}")

    overflow_parts = format_resource_parts(total_overflow_resources)
    if aggregated_rewards:
        reward_text = "、".join(aggregated_rewards)
        overflow_suffix = f"；因容量上限未获得：{'、'.join(overflow_parts)}" if overflow_parts else ""
        message = f"开启 {quantity} 个宝箱获得：{reward_text}{overflow_suffix}"
    elif overflow_parts:
        message = f"开启 {quantity} 个宝箱未能获得资源（因容量上限未获得：{'、'.join(overflow_parts)}）"
    else:
        message = f"开启 {quantity} 个宝箱获得：空"
    return {
        "rewards": aggregated_rewards,
        "overflow_resources": total_overflow_resources,
        "skipped_bonus_items": skipped_bonus_items,
        "opened_count": quantity,
        "_message": message,
    }
