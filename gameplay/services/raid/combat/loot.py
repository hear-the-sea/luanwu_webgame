"""Raid loot calculation/apply helpers (split from legacy combat.py)."""

from __future__ import annotations

import random
from typing import Any, Dict, Sequence, Tuple

from django.db import transaction
from django.db.models import F, Q, QuerySet

from core.utils import safe_positive_int

from ....models import BotProfile, InventoryItem, ItemTemplate, Manor, ResourceEvent
from ...inventory.core import (
    GRAIN_ITEM_KEY,
    add_item_to_inventory_locked,
    consume_inventory_item_locked,
    get_warehouse_grain_quantity_locked,
    set_warehouse_grain_quantity_locked,
)
from ...pvp_runtime.loot import (
    TieredLootCandidate,
    calculate_item_loot_capacity,
    calculate_loot_capacity_multiplier,
    draw_tiered_item_loot_with_grain_fill,
    normalize_positive_int_mapping,
)
from ...resources import log_resource_gain
from ...virtual_player_core.config import load_virtual_player_config
from ...virtual_player_core.virtual_assets import (
    VIRTUAL_RARITY_ORDER,
    VIRTUAL_RARITY_RANK,
    inventory_rarity_cap_for_band,
)
from .config import PVPConstants
from .troops import _extract_raid_troops_lost, _normalize_mapping


def _safe_loot_ratio(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _calculate_resource_loot_cap(
    *,
    guests: Sequence[Any] | None,
    troop_loadout: Dict[str, int] | None,
    battle_report: Any = None,
) -> int:
    max_per_type = safe_positive_int(getattr(PVPConstants, "LOOT_RESOURCE_MAX_PER_TYPE", 30000), 30000)
    full_guest_count = safe_positive_int(getattr(PVPConstants, "LOOT_FULL_GUEST_COUNT", 12), 12)
    full_troop_count = safe_positive_int(getattr(PVPConstants, "LOOT_FULL_TROOP_COUNT", 2400), 2400)
    min_cap_ratio = _safe_loot_ratio(getattr(PVPConstants, "LOOT_MIN_CAP_RATIO", 0.15), 0.15)
    survival_base = _safe_loot_ratio(getattr(PVPConstants, "LOOT_SURVIVAL_BASE_RATIO", 0.35), 0.35)
    survival_scale = _safe_loot_ratio(getattr(PVPConstants, "LOOT_SURVIVAL_SCALING_RATIO", 0.65), 0.65)
    guest_weight = _safe_loot_ratio(getattr(PVPConstants, "LOOT_GUEST_WEIGHT", 0.40), 0.40)
    troop_weight = _safe_loot_ratio(getattr(PVPConstants, "LOOT_TROOP_WEIGHT", 0.60), 0.60)

    if max_per_type <= 0:
        return 0
    if full_guest_count <= 0 or full_troop_count <= 0:
        return max_per_type
    if guests is None and troop_loadout is None and battle_report is None:
        return max_per_type

    normalized_loadout = normalize_positive_int_mapping(troop_loadout)
    deployed_troops = sum(normalized_loadout.values())
    troop_losses = _extract_raid_troops_lost(normalized_loadout, battle_report)
    surviving_troops = max(0, deployed_troops - sum(troop_losses.values()))
    multiplier = calculate_loot_capacity_multiplier(
        guest_count=len(guests or []),
        troop_loadout=normalized_loadout,
        surviving_troop_count=surviving_troops,
        full_guest_count=full_guest_count,
        full_troop_count=full_troop_count,
        min_cap_ratio=min_cap_ratio,
        survival_base_ratio=survival_base,
        survival_scaling_ratio=survival_scale,
        guest_weight=guest_weight,
        troop_weight=troop_weight,
    )
    return int(max_per_type * multiplier)


def _calculate_item_loot_capacity(
    *,
    guests: Sequence[Any] | None,
    troop_loadout: Dict[str, int] | None,
    battle_report: Any = None,
) -> int:
    max_capacity = safe_positive_int(getattr(PVPConstants, "LOOT_ITEM_CAPACITY_MAX", 30000), 30000)
    if guests is None and troop_loadout is None and battle_report is None:
        return max_capacity
    resource_max = safe_positive_int(getattr(PVPConstants, "LOOT_RESOURCE_MAX_PER_TYPE", 2_000_000), 2_000_000)
    if resource_max <= 0:
        return max_capacity

    normalized_loadout = normalize_positive_int_mapping(troop_loadout)
    deployed_troops = sum(normalized_loadout.values())
    troop_losses = _extract_raid_troops_lost(normalized_loadout, battle_report)
    surviving_troop_count = max(0, deployed_troops - sum(troop_losses.values()))
    return calculate_item_loot_capacity(
        max_capacity=max_capacity,
        guest_count=len(guests or []),
        troop_loadout=normalized_loadout,
        surviving_troop_count=surviving_troop_count,
        full_guest_count=PVPConstants.LOOT_FULL_GUEST_COUNT,
        full_troop_count=PVPConstants.LOOT_FULL_TROOP_COUNT,
        min_cap_ratio=PVPConstants.LOOT_MIN_CAP_RATIO,
        survival_base_ratio=PVPConstants.LOOT_SURVIVAL_BASE_RATIO,
        survival_scaling_ratio=PVPConstants.LOOT_SURVIVAL_SCALING_RATIO,
        guest_weight=PVPConstants.LOOT_GUEST_WEIGHT,
        troop_weight=PVPConstants.LOOT_TROOP_WEIGHT,
    )


def _calculate_silver_floor(defender: Manor) -> int:
    """个人银两安全底仓：至少保留 50,000 且不少于银库容量的 10%。"""
    min_floor = safe_positive_int(getattr(PVPConstants, "LOOT_SILVER_FLOOR_MIN", 50_000), 50_000)
    cap_ratio = _safe_loot_ratio(getattr(PVPConstants, "LOOT_SILVER_FLOOR_CAPACITY_RATIO", 0.10), 0.10)
    silver_capacity = safe_positive_int(getattr(defender, "silver_capacity", 0), 0)
    return max(min_floor, int(silver_capacity * max(0.0, cap_ratio)))


def _calculate_resource_loot(
    defender: Manor,
    loot_percent: float,
    *,
    guests: Sequence[Any] | None = None,
    troop_loadout: Dict[str, int] | None = None,
    battle_report: Any = None,
    loot_multiplier: float = 1.0,
) -> Dict[str, int]:
    resolved_multiplier = min(1.0, max(0.0, float(loot_multiplier)))
    if resolved_multiplier <= 0:
        return {}

    loot_resources: Dict[str, int] = {}
    loot_cap = int(
        _calculate_resource_loot_cap(
            guests=guests,
            troop_loadout=troop_loadout,
            battle_report=battle_report,
        )
        * resolved_multiplier
    )

    silver_floor = _calculate_silver_floor(defender)
    lootable_silver = max(0, int(getattr(defender, "silver", 0) or 0) - silver_floor)
    if lootable_silver > 0 and loot_cap > 0:
        loot_silver = min(int(lootable_silver * loot_percent * resolved_multiplier), loot_cap)
        if loot_silver > 0:
            loot_resources["silver"] = loot_silver

    return loot_resources


def _virtual_defender_loot_rarity_cap(defender: Manor) -> str | None:
    prestige_band = (
        BotProfile.objects.filter(manor_id=defender.pk).values_list("current_prestige_band", flat=True).first()
    )
    if not prestige_band:
        return None
    config = load_virtual_player_config()
    band_stage_caps = (config.get("growth") or {}).get("stage_caps") or {}
    band_stage_cap = band_stage_caps.get(prestige_band)
    if band_stage_cap is None:
        return None
    projection = config.get("projection") or {}
    stage_caps = projection.get("inventory_max_rarity_by_stage") or projection.get("gear_max_rarity_by_stage") or {}
    return inventory_rarity_cap_for_band(
        prestige_band=prestige_band,
        growth_stage=int(band_stage_cap),
        stage_caps=stage_caps,
        band_stage_caps=band_stage_caps,
    )


def _build_loot_item_queryset(defender: Manor, *, max_rarity: str | None = None) -> QuerySet[InventoryItem]:
    items = InventoryItem.objects.filter(
        manor=defender,
        template__tradeable=True,
        quantity__gt=F("bound_quantity"),
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    if max_rarity is not None:
        items = items.filter(
            ~Q(template__effect_type__startswith="equip_")
            | Q(template__rarity__in=VIRTUAL_RARITY_ORDER[: VIRTUAL_RARITY_RANK[max_rarity] + 1])
        )
    return items


def _get_defender_frozen_gold_bars(manor: Manor | int | None) -> int:
    if manor is None:
        return 0
    if isinstance(manor, int):
        if manor <= 0:
            return 0
        target: Any = Manor(pk=manor)
    else:
        if not getattr(manor, "pk", None):
            return 0
        target = manor
    from trade.services.auction.gold_bars import get_frozen_gold_bars, get_frozen_gold_bars_locked

    if transaction.get_connection().in_atomic_block:
        return max(0, int(get_frozen_gold_bars_locked(target) or 0))
    return max(0, int(get_frozen_gold_bars(target) or 0))


def _build_tiered_loot_candidates(
    base_qs: QuerySet[InventoryItem],
    *,
    defender: Manor | None = None,
) -> list[TieredLootCandidate]:
    candidates: list[TieredLootCandidate] = []
    rows = base_qs.order_by("id").values(
        "manor_id",
        "quantity",
        "bound_quantity",
        "template__key",
        "template__storage_space",
        "template__rarity",
        "template__effect_type",
        "template__category",
        "template__subcategory",
    )
    frozen_gold_bars_cache: dict[int, int] = {}
    for row in rows:
        item_key = str(row.get("template__key") or "").strip()
        quantity = max(0, safe_positive_int(row.get("quantity"), 0) - safe_positive_int(row.get("bound_quantity"), 0))
        if item_key == "gold_bar" and quantity > 0:
            owner_id = safe_positive_int(getattr(defender, "pk", None) or row.get("manor_id"), 0)
            if owner_id > 0:
                if owner_id not in frozen_gold_bars_cache:
                    target_manor = defender if getattr(defender, "pk", None) == owner_id else owner_id
                    frozen_gold_bars_cache[owner_id] = _get_defender_frozen_gold_bars(target_manor)
                quantity = max(0, quantity - frozen_gold_bars_cache[owner_id])
        if not item_key or quantity <= 0:
            continue
        candidates.append(
            {
                "item_key": item_key,
                "remaining_quantity": quantity,
                "storage_space": safe_positive_int(row.get("template__storage_space"), 1),
                "rarity": str(row.get("template__rarity") or ""),
                "effect_type": str(row.get("template__effect_type") or ""),
                "category": str(row.get("template__category") or ""),
                "subcategory": str(row.get("template__subcategory") or ""),
            }
        )
    return candidates


def _calculate_loot_items(
    base_qs: QuerySet[InventoryItem],
    *,
    rng: random.Random,
    guests: Sequence[Any] | None = None,
    troop_loadout: Dict[str, int] | None = None,
    battle_report: Any = None,
    defender: Manor | None = None,
    loot_multiplier: float = 1.0,
) -> Dict[str, int]:
    resolved_multiplier = min(1.0, max(0.0, float(loot_multiplier)))
    if resolved_multiplier <= 0:
        return {}
    base_capacity = _calculate_item_loot_capacity(
        guests=guests,
        troop_loadout=troop_loadout,
        battle_report=battle_report,
    )
    capacity = int(base_capacity * resolved_multiplier)
    candidates = _build_tiered_loot_candidates(base_qs, defender=defender)
    return draw_tiered_item_loot_with_grain_fill(
        candidates,
        capacity=capacity,
        rng=rng,
        loot_multiplier=resolved_multiplier,
        grain_ratio=PVPConstants.LOOT_ITEM_MAX_QUANTITY_PERCENT,
        basic_min_percent=PVPConstants.LOOT_BASIC_MIN_PERCENT,
        basic_max_percent=PVPConstants.LOOT_BASIC_MAX_PERCENT,
        basic_small_stock_unit_chance=PVPConstants.LOOT_BASIC_SMALL_STOCK_UNIT_CHANCE,
        basic_single_item_capacity_ratio=PVPConstants.LOOT_BASIC_SINGLE_ITEM_CAPACITY_RATIO,
        medium_min_percent=PVPConstants.LOOT_MEDIUM_MIN_PERCENT,
        medium_max_percent=PVPConstants.LOOT_MEDIUM_MAX_PERCENT,
        medium_small_stock_threshold=PVPConstants.LOOT_MEDIUM_SMALL_STOCK_THRESHOLD,
        medium_single_drop_chance=PVPConstants.LOOT_MEDIUM_SINGLE_DROP_CHANCE,
        medium_stack_max_qty=PVPConstants.LOOT_MEDIUM_STACK_MAX_QTY,
        premium_min_percent=PVPConstants.LOOT_PREMIUM_MIN_PERCENT,
        premium_max_percent=PVPConstants.LOOT_PREMIUM_MAX_PERCENT,
        premium_small_stock_threshold=PVPConstants.LOOT_PREMIUM_SMALL_STOCK_THRESHOLD,
        premium_single_unit_chance=PVPConstants.LOOT_PREMIUM_SINGLE_UNIT_CHANCE,
        premium_small_stock_max_chance=PVPConstants.LOOT_PREMIUM_SMALL_STOCK_MAX_CHANCE,
        premium_unique_drop_chance=PVPConstants.LOOT_PREMIUM_UNIQUE_DROP_CHANCE,
        single_raid_unique_item_max_total=PVPConstants.LOOT_SINGLE_RAID_UNIQUE_ITEM_MAX_TOTAL,
        premium_default_stack_max_qty=PVPConstants.LOOT_PREMIUM_DEFAULT_STACK_MAX_QTY,
        premium_item_max_qty=PVPConstants.LOOT_PREMIUM_ITEM_MAX_QTY,
    )


def _calculate_loot(
    defender: Manor,
    *,
    rng: random.Random,
    guests: Sequence[Any] | None = None,
    troop_loadout: Dict[str, int] | None = None,
    battle_report: Any = None,
    loot_multiplier: float = 1.0,
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """
    计算战利品。

    Returns:
        (掠夺的资源, 掠夺的物品)
    """
    resolved_multiplier = min(1.0, max(0.0, float(loot_multiplier)))
    if resolved_multiplier <= 0:
        return {}, {}
    loot_percent = rng.uniform(
        PVPConstants.LOOT_RESOURCE_MIN_PERCENT,
        PVPConstants.LOOT_RESOURCE_MAX_PERCENT,
    )
    loot_resources = _calculate_resource_loot(
        defender,
        loot_percent,
        guests=guests,
        troop_loadout=troop_loadout,
        battle_report=battle_report,
        loot_multiplier=resolved_multiplier,
    )
    loot_items = _calculate_loot_items(
        _build_loot_item_queryset(defender, max_rarity=_virtual_defender_loot_rarity_cap(defender)),
        rng=rng,
        guests=guests,
        troop_loadout=troop_loadout,
        battle_report=battle_report,
        defender=defender,
        loot_multiplier=resolved_multiplier,
    )
    return loot_resources, loot_items


def clamp_loot_to_attacker_storage_capacity(
    attacker: Manor,
    loot_resources: Dict[str, int],
    loot_items: Dict[str, int],
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """按攻击方当前仓储余量裁剪可带走的资源。

    踢馆战斗会先从防守方扣除战利品、返程后再发放给攻击方，因此这里必须
    在扣除前完成容量裁剪；否则攻击方仓储溢出时，防守方会被扣除一份实际
    无法带走的资源。普通物品仓库写入不受容量限制，只有银两和粮食需要处理。
    """
    normalized_resources = normalize_positive_int_mapping(loot_resources)
    normalized_items = normalize_positive_int_mapping(loot_items)

    def _available_capacity(resource_key: str) -> int | None:
        if resource_key == "silver":
            current = max(0, int(getattr(attacker, "silver", 0) or 0))
            capacity = max(0, int(getattr(attacker, "silver_capacity", 0) or 0))
            return max(0, capacity - current)
        if resource_key == GRAIN_ITEM_KEY:
            current = get_warehouse_grain_quantity_locked(attacker)
            capacity = max(0, int(getattr(attacker, "grain_capacity", 0) or 0))
            return max(0, capacity - current)
        return None

    silver_amount = normalized_resources.get("silver", 0)
    if silver_amount > 0:
        available_silver = _available_capacity("silver")
        if available_silver is not None:
            if available_silver <= 0:
                normalized_resources.pop("silver", None)
            else:
                normalized_resources["silver"] = min(silver_amount, available_silver)

    resource_grain = normalized_resources.get(GRAIN_ITEM_KEY, 0)
    item_grain = normalized_items.get(GRAIN_ITEM_KEY, 0)
    if resource_grain > 0 or item_grain > 0:
        available_grain = _available_capacity(GRAIN_ITEM_KEY) or 0
        kept_resource_grain = min(resource_grain, available_grain)
        kept_item_grain = min(item_grain, max(0, available_grain - kept_resource_grain))
        if kept_resource_grain > 0:
            normalized_resources[GRAIN_ITEM_KEY] = kept_resource_grain
        else:
            normalized_resources.pop(GRAIN_ITEM_KEY, None)
        if kept_item_grain > 0:
            normalized_items[GRAIN_ITEM_KEY] = kept_item_grain
        else:
            normalized_items.pop(GRAIN_ITEM_KEY, None)

    return normalized_resources, normalized_items


def _apply_loot(
    defender: Manor, loot_resources: Dict[str, int], loot_items: Dict[str, int], locked_manor: Manor | None = None
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """
    从防守方扣除被掠夺的资源和物品，返回实际扣除量。
    """
    loot_resources = normalize_positive_int_mapping(loot_resources)
    loot_items = normalize_positive_int_mapping(loot_items)
    manor = locked_manor or Manor.objects.select_for_update().get(pk=defender.pk)
    actual_resources: Dict[str, int] = {}
    actual_items: Dict[str, int] = {}
    legacy_grain_requested = loot_resources.pop(GRAIN_ITEM_KEY, 0)
    item_grain_requested = loot_items.pop(GRAIN_ITEM_KEY, 0)

    # 扣除资源（按当前可用量裁剪，避免不足导致回滚）
    for resource_key, amount in loot_resources.items():
        if amount <= 0:
            continue
        current_value = getattr(manor, resource_key, 0)
        deducted = min(current_value, amount)
        if deducted <= 0:
            continue
        setattr(manor, resource_key, current_value - deducted)
        actual_resources[resource_key] = deducted

    # 粮食虽然来自物品池，但仓库粮食行是唯一业务账本；兼容旧记录中的资源粮食字段。
    current_grain = get_warehouse_grain_quantity_locked(manor)
    grain_row = (
        InventoryItem.objects.select_for_update()
        .filter(
            manor=manor,
            template__key=GRAIN_ITEM_KEY,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )
    grain_bound = int(grain_row.bound_quantity) if grain_row is not None else 0
    available_grain = max(0, current_grain - grain_bound)
    legacy_grain_deducted = min(available_grain, legacy_grain_requested)
    remaining_grain = available_grain - legacy_grain_deducted
    item_grain_deducted = min(remaining_grain, item_grain_requested)
    total_grain_deducted = legacy_grain_deducted + item_grain_deducted
    if legacy_grain_deducted > 0:
        actual_resources[GRAIN_ITEM_KEY] = legacy_grain_deducted
    if item_grain_deducted > 0:
        actual_items[GRAIN_ITEM_KEY] = item_grain_deducted
    if total_grain_deducted > 0:
        set_warehouse_grain_quantity_locked(manor, current_grain - total_grain_deducted)
        if grain_row is not None and grain_bound:
            InventoryItem.objects.filter(pk=grain_row.pk).update(bound_quantity=grain_bound)

    resource_deductions = dict(actual_resources)
    if item_grain_deducted > 0:
        resource_deductions[GRAIN_ITEM_KEY] = resource_deductions.get(GRAIN_ITEM_KEY, 0) + item_grain_deducted

    update_fields = set(actual_resources.keys())
    if update_fields:
        manor.save(update_fields=sorted(update_fields))
    if resource_deductions:
        log_resource_gain(
            manor,
            {key: -val for key, val in resource_deductions.items()},
            ResourceEvent.Reason.RAID_LOOT_LOSS,
            note="踢馆被掠夺",
        )

    from core.utils.db_locks import self_lock_targets

    # 扣除物品（按模板键排序锁定并按当前库存裁剪）
    for item_key in sorted(loot_items):
        qty = loot_items[item_key]
        if qty <= 0:
            continue
        try:
            item = InventoryItem.objects.select_for_update(of=self_lock_targets()).get(
                manor=manor,
                template__key=item_key,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            )
        except InventoryItem.DoesNotExist:
            continue
        available = item.unbound_quantity
        if item_key == "gold_bar":
            from trade.services.auction_service import get_frozen_gold_bars_locked

            available = max(0, available - get_frozen_gold_bars_locked(manor))
        deducted = min(available, qty)
        if deducted <= 0:
            continue
        consume_inventory_item_locked(item, deducted, allow_bound=False)
        actual_items[item_key] = deducted

    return actual_resources, actual_items


def _format_loot_description(resources: Dict[str, int], items: Dict[str, int]) -> str:
    """格式化战利品描述"""
    resources = normalize_positive_int_mapping(resources)
    items = normalize_positive_int_mapping(items)
    parts = []

    if resources.get("grain"):
        parts.append(f"粮食 {resources['grain']}")
    if resources.get("silver"):
        parts.append(f"银两 {resources['silver']}")

    if items:
        templates = {t.key: t.name for t in ItemTemplate.objects.filter(key__in=items.keys()).only("key", "name")}
        for key, qty in items.items():
            name = templates.get(key, "未知物品")
            parts.append(f"{name} ×{qty}")

    return "\n".join(parts) if parts else "无"


def _format_battle_rewards_description(battle_rewards: Dict[str, Any]) -> str:
    """格式化战斗通用奖励描述"""
    normalized_rewards = _normalize_mapping(battle_rewards)
    if not normalized_rewards:
        return ""

    parts = []
    exp_fruit = safe_positive_int(normalized_rewards.get("exp_fruit", 0), 0)
    equipment = normalize_positive_int_mapping(normalized_rewards.get("equipment"))

    if exp_fruit > 0:
        parts.append(f"经验果 ×{exp_fruit}")

    if equipment:
        templates = {t.key: t.name for t in ItemTemplate.objects.filter(key__in=equipment.keys()).only("key", "name")}
        for key, qty in equipment.items():
            name = templates.get(key, "未知装备")
            parts.append(f"{name} ×{qty}")

    return "\n".join(parts) if parts else ""


def _format_rescue_description(rescue_payload: Any) -> str:
    if not isinstance(rescue_payload, dict):
        return ""
    name = (rescue_payload.get("guest_name") or "").strip()
    if not name:
        return ""
    level = safe_positive_int(rescue_payload.get("level", 0), 0)
    level_suffix = f"（{level}级）" if level > 0 else ""
    destination = str(rescue_payload.get("destination") or "").strip()
    if destination == "manor":
        return f"{name}{level_suffix}（已成功解救，保留原等级与技能归入聚贤庄）"
    if destination == "xiaoyao":
        return f"{name}{level_suffix}（已成功解救，保留原等级与技能归入逍遥山庄）"
    if destination == "mail":
        return f"{name}{level_suffix}（已成功解救，因门客居所已满，已发往消息附件保留 {int(PVPConstants.JAIL_RETURN_ATTACHMENT_HOLD_HOURS)} 小时）"
    return f"{name}{level_suffix}（已从敌方监牢解救）"


def _format_capture_description(capture_payload: Any) -> str:
    if not isinstance(capture_payload, dict):
        return ""
    name = (capture_payload.get("guest_name") or "").strip()
    if not name:
        return ""
    if capture_payload.get("source") == "rescue_own":
        return _format_rescue_description(capture_payload)
    if capture_payload.get("source") == "enemy_jail":
        return f"{name}（从战败方监牢夺取，已转移至胜利方监牢）"
    returned_gear_count = safe_positive_int(capture_payload.get("returned_gear_count", 0), 0)
    if returned_gear_count > 0:
        return f"{name}（已押入监牢，原穿戴 {returned_gear_count} 件装备已归还仓库）"
    return f"{name}（已押入监牢，未穿戴装备）"


def _format_unique_guest_loss_description(unique_guest_payload: Any) -> str:
    if not isinstance(unique_guest_payload, dict):
        return ""
    name = (unique_guest_payload.get("guest_name") or "").strip()
    if not name:
        return ""
    returned_gear_count = safe_positive_int(unique_guest_payload.get("returned_gear_count", 0), 0)
    gear_text = f"原穿戴 {returned_gear_count} 件装备已归还仓库" if returned_gear_count else "未穿戴装备"
    return f"{name}（战败后回归在野，{gear_text}）"


def _format_unique_guest_march_impact_notice(unique_guest_payload: Any) -> str:
    """格式化仅发送给失去者的行军兵力调整/自动撤回说明，避免向对手泄露行军信息。"""
    if not isinstance(unique_guest_payload, dict):
        return ""
    returned_troop_count = safe_positive_int(unique_guest_payload.get("returned_troop_count", 0), 0)
    recalled_raid_count = safe_positive_int(unique_guest_payload.get("recalled_raid_count", 0), 0)
    if recalled_raid_count > 0 and returned_troop_count > 0:
        return (
            f"其单独带队的 {recalled_raid_count} 支行军队伍已自动撤回，"
            f"涉及的 {returned_troop_count} 名护院已返还庄园或钱庄。"
        )
    if recalled_raid_count > 0:
        return f"其单独带队的 {recalled_raid_count} 支行军队伍已自动撤回。"
    if returned_troop_count > 0:
        return f"出征途中超限的 {returned_troop_count} 名护院已自动返还庄园或钱庄，其余部队将继续行军。"
    return ""


def _grant_loot_items(manor: Manor, items: Dict[str, int]) -> None:
    """批量发放掠夺的物品"""
    if not transaction.get_connection().in_atomic_block:
        with transaction.atomic():
            _grant_loot_items(manor, items)
        return

    items = normalize_positive_int_mapping(items)
    if not items:
        return

    # Direct callers may not already have the raid-finalization lock.  Reusing
    # the same row lock is safe for callers that do, and makes warehouse
    # capacity validation a serialized transition in both paths.
    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)

    from core.utils.template_loader import load_templates_by_key

    templates = load_templates_by_key(ItemTemplate, keys=items.keys(), only_fields=["id", "key", "storage_space"])

    if not templates:
        return

    for key, qty in items.items():
        template = templates.get(key)
        if not template:
            continue
        add_item_to_inventory_locked(locked_manor, key, qty, template=template, is_bound=False)
