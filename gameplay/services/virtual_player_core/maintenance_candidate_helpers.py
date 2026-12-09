"""虚拟玩家 V2 投影池加载、库存获取与各领域候选动作构造辅助。"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from django.db import connection, transaction
from django.db.models import IntegerField, Subquery
from django.utils import timezone

from core.exceptions import (
    BuildingConcurrentUpgradeLimitError,
    BuildingMaxLevelError,
    BuildingUpgradingError,
    GuestFullHpError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestMaxLevelError,
    GuestNotIdleError,
    GuestOwnershipError,
    GuestTrainingInProgressError,
    InsufficientSpaceError,
    InsufficientStockError,
    TechnologyConcurrentUpgradeLimitError,
    TechnologyMaxLevelError,
    TechnologyNotFoundError,
    TechnologyUpgradeInProgressError,
    TroopRecruitmentError,
)
from gameplay.constants import BuildingKeys
from gameplay.models import (
    BotInventoryDailyCounter,
    BotProfile,
    Building,
    InventoryItem,
    ItemTemplate,
    Manor,
    PlayerTechnology,
    ResourceType,
)
from gameplay.services.inventory.core import GRAIN_ITEM_KEY, add_items_to_inventory_locked
from gameplay.services.manor.core import BuildingUpgradeQuote, quote_building_upgrade
from gameplay.services.recruitment.recruitment import (
    TroopRecruitmentQuote,
    get_recruitment_options,
    quote_troop_recruitment,
)
from gameplay.services.technology import TechnologyUpgradeQuote, get_troop_classes, quote_technology_upgrade
from guests.models import (
    GearItem,
    GearTemplate,
    Guest,
    GuestArchetype,
    GuestRarity,
    GuestSkill,
    GuestStatus,
    GuestTemplate,
    Skill,
)
from guests.rarity import GUEST_RARITY_ORDER
from guests.services.health import MedicineUseQuote, quote_medicine_item_for_guest
from guests.services.recruitment_finalize_helpers import remaining_guest_capacity
from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
from guests.services.training import project_training_completion

from .asset_policy import VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS
from .config import load_virtual_player_config
from .contracts import (
    ArenaGrowthObjective,
    MaintenanceOutcome,
    MaintenanceScheduleDisposition,
    MaintenanceTriggerPolicy,
)
from .inventory_budget import apply_inventory_daily_caps, inventory_daily_cap_limits
from .maintenance_action_specs import (
    BuildingUpgradeActionSpec,
    EquipmentEquipActionSpec,
    GuestRecruitmentActionSpec,
    InventoryAcquisitionActionSpec,
    SkillLearningActionSpec,
    TechnologyUpgradeActionSpec,
    project_maintenance_action_intent,
)
from .maintenance_models import (
    _GUEST_RARITY_RANK,
    _QUANTITY_PHASE_REPEATABLE_RARITIES,
    _SALARY_SAFE_ACTION_KINDS,
    _TECHNOLOGY_QUOTE_REJECTION_REASONS,
    InventoryAcquisitionUnavailable,
    MaintenancePlan,
    _configured_projection_keys,
    _V2MaintenanceOutcomeError,
    _VirtualProjectionPools,
    resolve_maintenance_hook,
)
from .maintenance_read_models import guest_arena_power as _guest_arena_power
from .maintenance_rules import PrestigeBandGrowthPolicy, next_normal_strength_check_at
from .projection import (
    DevelopmentIntent,
    GuestHealingCandidate,
    StrengthSummary,
    project_guest_healing_development_intent,
    project_training_development_intent,
    project_troop_recruitment_development_intent,
    select_guest_healing_candidate,
)
from .random_context import RandomContext
from .strategy import BotDevelopmentPlan


def _load_virtual_projection_pools(*, planned_at: datetime) -> _VirtualProjectionPools:
    config = load_virtual_player_config()
    projection = (config or {}).get("projection") or {}
    rare_counter_quantity = BotInventoryDailyCounter.objects.filter(
        category="rare",
        counter_date=timezone.localdate(planned_at),
    ).values("quantity")[:1]
    configured_skill_keys = _configured_projection_keys(projection.get("skill_book_template_keys", []))
    skill_books = tuple(
        ItemTemplate.objects.filter(
            effect_type=ItemTemplate.EffectType.SKILL_BOOK,
            **({"key__in": configured_skill_keys} if configured_skill_keys else {}),
        )
        .annotate(
            virtual_rare_inventory_quantity_today=Subquery(
                rare_counter_quantity,
                output_field=IntegerField(),
            )
        )
        .order_by("key", "id")
    )
    # The candidate builder below only admits skills with a player-facing
    # skill-book definition.  Keeping the catalog snapshot complete lets
    # malformed book references fail closed during candidate construction.
    skills = tuple(Skill.objects.order_by("key", "id"))
    configured_gear_keys = _configured_projection_keys(projection.get("gear_template_keys", []))
    gear_templates = tuple(
        GearTemplate.objects.filter(**({"key__in": configured_gear_keys} if configured_gear_keys else {})).order_by(
            "slot", "key", "id"
        )
    )
    inventory_templates = tuple(
        template
        for template in ItemTemplate.objects.filter(tradeable=True)
        .exclude(key=GRAIN_ITEM_KEY)
        .annotate(
            virtual_rare_inventory_quantity_today=Subquery(
                rare_counter_quantity,
                output_field=IntegerField(),
            )
        )
        .order_by("key", "id")
        if bool(template.tradeable) and str(template.key) != GRAIN_ITEM_KEY
    )
    pool_templates = (*skill_books, *inventory_templates)
    rare_inventory_quantity_today = int(
        next(
            (getattr(template, "virtual_rare_inventory_quantity_today", 0) for template in pool_templates),
            0,
        )
        or 0
    )
    return _VirtualProjectionPools(
        skill_books=skill_books,
        skills=skills,
        gear_templates=gear_templates,
        inventory_templates=inventory_templates,
        rare_inventory_quantity_today=rare_inventory_quantity_today,
    )


def _replace_virtual_pool_item(
    items: tuple[Any, ...],
    *,
    item_id: int,
    current: Any | None,
) -> tuple[Any, ...]:
    if current is None:
        return tuple(item for item in items if int(item.id) != int(item_id))
    return tuple(current if int(item.id) == int(item_id) else item for item in items)


def _refresh_virtual_projection_pools_for_plan(
    plan: MaintenancePlan,
    pools: _VirtualProjectionPools,
) -> _VirtualProjectionPools:
    """Refresh only selected catalog rows before lock-time revalidation."""

    spec = plan.action_spec
    if isinstance(spec, EquipmentEquipActionSpec) and spec.source == "virtual":
        gear_template = GearTemplate.objects.select_for_update().filter(pk=int(spec.item_template_id)).first()
        return _VirtualProjectionPools(
            skill_books=pools.skill_books,
            skills=pools.skills,
            gear_templates=_replace_virtual_pool_item(
                pools.gear_templates,
                item_id=spec.item_template_id,
                current=gear_template,
            ),
            inventory_templates=pools.inventory_templates,
            rare_inventory_quantity_today=pools.rare_inventory_quantity_today,
        )
    if isinstance(spec, SkillLearningActionSpec) and spec.source == "virtual":
        template = (
            ItemTemplate.objects.select_for_update()
            .filter(
                pk=int(spec.item_template_id),
                effect_type=ItemTemplate.EffectType.SKILL_BOOK,
            )
            .first()
        )
        skill = Skill.objects.select_for_update().filter(pk=int(spec.skill_id)).first()
        return _VirtualProjectionPools(
            skill_books=_replace_virtual_pool_item(
                pools.skill_books,
                item_id=spec.item_template_id,
                current=template,
            ),
            skills=_replace_virtual_pool_item(
                pools.skills,
                item_id=spec.skill_id,
                current=skill,
            ),
            gear_templates=pools.gear_templates,
            inventory_templates=pools.inventory_templates,
            rare_inventory_quantity_today=pools.rare_inventory_quantity_today,
        )
    if isinstance(spec, InventoryAcquisitionActionSpec) and spec.source == "virtual":
        batch_items = spec.batch_items or ((spec.item_template_id, spec.item_key, spec.daily_caps, spec.quantity),)
        template_ids = tuple(dict.fromkeys(int(entry[0]) for entry in batch_items))
        templates_by_id = {
            int(template.id): template
            for template in ItemTemplate.objects.select_for_update().filter(
                pk__in=template_ids,
                tradeable=True,
            )
        }
        inventory_templates = tuple(
            templates_by_id.get(int(item.id), item)
            for item in pools.inventory_templates
            if int(item.id) not in template_ids or int(item.id) in templates_by_id
        )
        rare_inventory_quantity_today = int(
            BotInventoryDailyCounter.objects.select_for_update()
            .filter(
                category="rare",
                counter_date=timezone.localdate(plan.planned_at),
            )
            .values_list("quantity", flat=True)
            .first()
            or 0
        )
        return _VirtualProjectionPools(
            skill_books=pools.skill_books,
            skills=pools.skills,
            gear_templates=pools.gear_templates,
            inventory_templates=inventory_templates,
            rare_inventory_quantity_today=rare_inventory_quantity_today,
        )
    return pools


def _healable_guests(guests: tuple[Guest, ...]) -> tuple[Guest, ...]:
    return tuple(
        guest
        for guest in guests
        if guest.status in {GuestStatus.IDLE, GuestStatus.INJURED} and int(guest.current_hp) < int(guest.max_hp)
    )


def _available_medicine_items(manor_id: int) -> tuple[InventoryItem, ...]:
    from gameplay.utils.template_loader import get_item_template_ids_by_effect_types

    medicine_template_ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.MEDICINE,))
    if not medicine_template_ids:
        return ()
    return tuple(
        InventoryItem.objects.filter(
            manor_id=manor_id,
            quantity__gt=0,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template_id__in=medicine_template_ids,
        )
        .select_related("template")
        .order_by("template__key", "id")
    )


def _available_warehouse_items(manor_id: int) -> tuple[InventoryItem, ...]:
    # 避免跨表 OR (quantity__gt=0 | template__key='grain') 导致无法命中 inventory_manor_loc_qty_idx 索引范围扫描
    items = list(
        InventoryItem.objects.filter(
            manor_id=manor_id,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity__gt=0,
        )
        .select_related("template")
        .order_by("template__key", "id")
    )
    if not any(item.template.key == GRAIN_ITEM_KEY for item in items):
        zero_grain = (
            InventoryItem.objects.filter(
                manor_id=manor_id,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                template__key=GRAIN_ITEM_KEY,
                quantity=0,
            )
            .select_related("template")
            .first()
        )
        if zero_grain is not None:
            items.append(zero_grain)
            items.sort(key=lambda row: (str(row.template.key), int(row.id)))
    return tuple(items)


def _warehouse_grain_quantity_from_snapshot(
    manor: Manor,
    warehouse_items: tuple[InventoryItem, ...],
) -> int:
    """Read the already-loaded grain row without mutating the Manor instance."""
    grain_item = next((item for item in warehouse_items if item.template.key == GRAIN_ITEM_KEY), None)
    quantity = (
        max(0, int(grain_item.quantity or 0))
        if grain_item is not None
        else max(0, int(getattr(manor, "grain", 0) or 0))
    )
    # The query above deliberately includes zero-quantity grain rows, so a missing
    # row is a complete read of the ledger state rather than an assumption.
    return quantity


def _equipped_gear_items(
    manor_id: int,
    *,
    guest_ids: tuple[int, ...],
) -> tuple[GearItem, ...]:
    if not guest_ids:
        return ()
    return tuple(
        GearItem.objects.filter(
            manor_id=manor_id,
            guest_id__in=guest_ids,
        )
        .select_related("template")
        .order_by("guest_id", "id")
    )


def _guest_skills_for_guests(guests: tuple[Guest, ...]) -> tuple[GuestSkill, ...]:
    guest_ids = tuple(int(guest.id) for guest in guests)
    if not guest_ids:
        return ()
    return tuple(
        GuestSkill.objects.filter(guest_id__in=guest_ids).select_related("skill").order_by("guest_id", "skill_id")
    )


def _skills_for_warehouse_items(
    warehouse_items: tuple[InventoryItem, ...],
) -> tuple[Skill, ...]:
    skill_keys = tuple(
        dict.fromkeys(
            skill_key.strip()
            for item in warehouse_items
            if item.template.effect_type == ItemTemplate.EffectType.SKILL_BOOK
            and isinstance(item.template.effect_payload, dict)
            and isinstance(
                skill_key := item.template.effect_payload.get("skill_key"),
                str,
            )
            and skill_key.strip()
        )
    )
    if not skill_keys:
        return ()
    return tuple(Skill.objects.filter(key__in=skill_keys).order_by("key"))


def _inventory_template_query_keys(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        dict.fromkeys(
            entry.strip()
            for entry in value
            if isinstance(entry, str) and entry.strip() and entry.strip() != GRAIN_ITEM_KEY
        )
    )


def _inventory_templates_for_profile(profile: BotProfile) -> tuple[ItemTemplate, ...]:
    keys = _inventory_template_query_keys(profile.inventory_template_keys)
    if not keys:
        return ()
    return tuple(ItemTemplate.objects.filter(key__in=keys).order_by("key"))


def _lock_virtual_inventory_templates_and_items(
    *,
    manor: Manor,
    template_ids: tuple[int, ...],
) -> tuple[dict[int, ItemTemplate], dict[int, InventoryItem]]:
    """Lock inventory templates and their warehouse rows in one SQL round trip."""

    if not template_ids:
        return {}, {}

    template_table = connection.ops.quote_name(ItemTemplate._meta.db_table or "")
    inventory_table = connection.ops.quote_name(InventoryItem._meta.db_table or "")

    def quoted_column(model, field_name: str) -> str:
        return connection.ops.quote_name(model._meta.get_field(field_name).column or "")

    template_id = quoted_column(ItemTemplate, "id")
    template_tradeable = quoted_column(ItemTemplate, "tradeable")
    inventory_id = quoted_column(InventoryItem, "id")
    inventory_template_id = quoted_column(InventoryItem, "template")
    inventory_manor_id = quoted_column(InventoryItem, "manor")
    inventory_storage_location = quoted_column(InventoryItem, "storage_location")
    inventory_quantity = quoted_column(InventoryItem, "quantity")
    inventory_updated_at = quoted_column(InventoryItem, "updated_at")
    placeholders = ", ".join(["%s"] * len(template_ids))
    lock_clause = " FOR UPDATE" if connection.features.has_select_for_update else ""
    query = (
        f"SELECT template.*, "
        f"inventory.{inventory_id} AS virtual_inventory_id, "
        f"inventory.{inventory_quantity} AS virtual_inventory_quantity, "
        f"inventory.{inventory_updated_at} AS virtual_inventory_updated_at "
        f"FROM {template_table} AS template "
        f"LEFT JOIN {inventory_table} AS inventory "
        f"ON inventory.{inventory_template_id} = template.{template_id} "
        f"AND inventory.{inventory_manor_id} = %s "
        f"AND inventory.{inventory_storage_location} = %s "
        f"WHERE template.{template_id} IN ({placeholders}) "
        f"AND template.{template_tradeable} = %s"
        f"{lock_clause}"
    )
    params = (
        int(manor.id),
        InventoryItem.StorageLocation.WAREHOUSE,
        *template_ids,
        True,
    )
    templates_by_id: dict[int, ItemTemplate] = {}
    existing_by_template_id: dict[int, InventoryItem] = {}
    for template in ItemTemplate.objects.raw(query, params):
        template_id_value = int(template.id)
        templates_by_id[template_id_value] = template
        existing_id = getattr(template, "virtual_inventory_id", None)
        if existing_id is None:
            continue
        updated_at_value = getattr(template, "virtual_inventory_updated_at", None)
        updated_at = updated_at_value if isinstance(updated_at_value, datetime) else timezone.now()
        existing_by_template_id[template_id_value] = InventoryItem(
            id=int(existing_id),
            manor_id=int(manor.id),
            template_id=template_id_value,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity=int(getattr(template, "virtual_inventory_quantity", 0) or 0),
            updated_at=updated_at,
        )
    return templates_by_id, existing_by_template_id


def _apply_inventory_acquisition_locked(
    manor: Manor,
    spec: InventoryAcquisitionActionSpec,
    *,
    now: datetime,
) -> dict[str, int]:
    """Materialize a batch and return only quantities actually granted."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("_apply_inventory_acquisition_locked must run inside transaction.atomic()")
    config = load_virtual_player_config()
    batch_items = spec.batch_items or ((spec.item_template_id, spec.item_key, spec.daily_caps, spec.quantity),)
    template_ids = tuple(dict.fromkeys(int(entry[0]) for entry in batch_items))
    templates_by_id, existing_by_template_id = _lock_virtual_inventory_templates_and_items(
        manor=manor,
        template_ids=template_ids,
    )
    acquisition_grants: dict[str, int] = {}
    acquisition_templates: dict[str, ItemTemplate] = {}
    for item_template_id, item_key, expected_caps, requested_quantity in batch_items:
        template = templates_by_id.get(int(item_template_id))
        if template is None or template.key != item_key or item_key == "grain":
            if spec.batch_items:
                continue
            raise InventoryAcquisitionUnavailable("inventory acquisition template is no longer eligible")
        if (
            inventory_daily_cap_limits(
                template,
                config=config,
            )
            != expected_caps
        ):
            if spec.batch_items:
                continue
            raise InventoryAcquisitionUnavailable("inventory acquisition cap inputs changed")
        existing = existing_by_template_id.get(int(template.id))
        if existing is not None and int(existing.quantity or 0) > 0:
            if spec.batch_items:
                continue
            raise InventoryAcquisitionUnavailable("inventory acquisition target is already stocked")
        allowed = apply_inventory_daily_caps(
            template,
            quantity=requested_quantity,
            config=config,
            now=now,
        )
        if allowed <= 0:
            if spec.batch_items:
                continue
            raise InventoryAcquisitionUnavailable("inventory acquisition daily cap is exhausted")
        if existing is None:
            pending = InventoryItem(
                manor=manor,
                template=template,
                storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                quantity=allowed,
            )
            # Keep duplicate entries in one batch replay-safe: once a template
            # has a positive planned quantity, the later duplicate is skipped
            # exactly as it was when each item was saved immediately.
            existing_by_template_id[int(template.id)] = pending
        else:
            existing.quantity = int(existing.quantity or 0) + allowed
        acquisition_grants[template.key] = acquisition_grants.get(template.key, 0) + int(allowed)
        acquisition_templates[template.key] = template
    if not acquisition_grants:
        raise InventoryAcquisitionUnavailable("inventory acquisition batch has no eligible candidate")
    try:
        inventory_rows = add_items_to_inventory_locked(
            manor,
            acquisition_grants,
            templates=acquisition_templates,
        )
    except InsufficientSpaceError as exc:
        raise InventoryAcquisitionUnavailable("warehouse capacity is full") from exc

    if any(key not in inventory_rows for key in acquisition_grants):
        raise InventoryAcquisitionUnavailable("inventory acquisition batch result disappeared")
    return acquisition_grants


def _guest_investment_tiers(
    guests: tuple[Guest, ...],
    *,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
) -> dict[int, str]:
    if not guests:
        return {}
    power_by_id = {
        int(guest.id): _guest_arena_power(
            guest,
            force=int(guest.force),
            intellect=int(guest.intellect),
            defense=int(guest.defense_stat),
            agility=int(guest.agility),
            skill_keys=(
                None if guest_skill_keys_by_guest is None else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
            ),
        )
        for guest in guests
    }
    ordered = sorted(
        guests,
        key=lambda guest: (-power_by_id[int(guest.id)], int(guest.id)),
    )
    core_count = max(1, math.ceil(len(ordered) * 0.2))
    secondary_count = max(0, math.ceil(len(ordered) * 0.35))
    return {
        int(guest.id): (
            "core" if index < core_count else "secondary" if index < core_count + secondary_count else "bench"
        )
        for index, guest in enumerate(ordered)
    }


def _guest_healing_candidate(
    *,
    manor: Manor,
    prestige_band: str,
    strength_before: StrengthSummary,
    context: RandomContext,
    guests: tuple[Guest, ...],
    medicine_items: tuple[InventoryItem, ...],
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
) -> tuple[DevelopmentIntent | None, Guest | None, MedicineUseQuote | None]:
    healable = _healable_guests(guests)
    if not healable or not medicine_items:
        return None, None, None
    investment_tiers = _guest_investment_tiers(
        guests,
        guest_skill_keys_by_guest=guest_skill_keys_by_guest,
    )
    candidates: list[GuestHealingCandidate] = []
    metadata: dict[str, tuple[Guest, MedicineUseQuote]] = {}
    for guest in healable:
        quotes: list[MedicineUseQuote] = []
        for item in medicine_items:
            try:
                quotes.append(quote_medicine_item_for_guest(manor, guest, item))
            except (
                GuestFullHpError,
                GuestItemConfigurationError,
                GuestItemOwnershipError,
                GuestNotIdleError,
                GuestOwnershipError,
                InsufficientStockError,
            ):
                continue
        if not quotes:
            continue
        quote = min(
            quotes,
            key=lambda candidate_quote: (
                -int(candidate_quote.injury_cured),
                -candidate_quote.healed,
                candidate_quote.heal_amount - candidate_quote.healed,
                candidate_quote.item_key,
                candidate_quote.item_id,
            ),
        )
        candidate = GuestHealingCandidate(
            guest_id=int(guest.id),
            item_id=quote.item_id,
            item_key=quote.item_key,
            investment_tier=investment_tiers[int(guest.id)],
            is_injured=guest.status == GuestStatus.INJURED,
            current_hp=int(guest.current_hp),
            max_hp=int(guest.max_hp),
        )
        candidates.append(candidate)
        metadata[candidate.business_key] = (guest, quote)
    selected = select_guest_healing_candidate(candidates, context=context)
    if selected is None:
        return None, None, None
    intent = project_guest_healing_development_intent(
        candidate=selected,
        prestige_band=prestige_band,
        strength_before=strength_before,
    )
    guest, quote = metadata[selected.business_key]
    return intent, guest, quote


def _normalize_recruitment_rarity_cap(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("recruitment rarity cap must be a string or None")
    normalized = value.strip()
    if normalized not in _GUEST_RARITY_RANK:
        raise _V2MaintenanceOutcomeError(
            MaintenanceOutcome.PAUSED,
            "invalid_recruitment_rarity_cap",
        )
    return normalized


def _growth_parameters_from_objective(
    arena_growth_objective: ArenaGrowthObjective | None,
    *,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    guest_rarity_cap: str | None,
    max_guest_level_step: int | None,
) -> tuple[int | None, int | None, str | None, int | None]:
    if arena_growth_objective is None:
        return (
            minimum_guest_count,
            minimum_guest_level,
            guest_rarity_cap,
            max_guest_level_step,
        )
    if not isinstance(arena_growth_objective, ArenaGrowthObjective):
        raise ValueError("arena_growth_objective must be an ArenaGrowthObjective or None")
    aliases = (
        ("minimum_guest_count", minimum_guest_count, arena_growth_objective.critical_guest_count),
        ("minimum_guest_level", minimum_guest_level, arena_growth_objective.minimum_guest_level),
        ("guest_rarity_cap", guest_rarity_cap, arena_growth_objective.recruitment_rarity_cap),
        ("max_guest_level_step", max_guest_level_step, arena_growth_objective.max_guest_level_step),
    )
    conflicts = [field for field, alias, canonical in aliases if alias is not None and alias != canonical]
    if conflicts:
        raise ValueError("arena growth objective conflicts with compatibility aliases: " + ", ".join(conflicts))
    return (
        arena_growth_objective.critical_guest_count,
        arena_growth_objective.minimum_guest_level,
        arena_growth_objective.recruitment_rarity_cap,
        arena_growth_objective.max_guest_level_step,
    )


def _template_growth_midpoint(template: GuestTemplate) -> float:
    raw_range = getattr(template, "growth_range", None)
    if isinstance(raw_range, (list, tuple)) and len(raw_range) >= 2:
        try:
            low = float(raw_range[0])
            high = float(raw_range[1])
            if low >= 0 and high >= low:
                return (low + high) / 2.0
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _quantity_phase_guest_template(
    *,
    manor: Manor,
    development_plan: BotDevelopmentPlan,
    context: RandomContext,
    current_guest_count: int,
    recruitment_rarity_cap: str | None,
    prefer_cap_rarity: bool = False,
) -> tuple[GuestTemplate, bool] | None:
    """Select a quantity-phase template; prefer cap-tier uniques during arena replenishment."""

    base_queryset = GuestTemplate.objects.filter(recruitable=True, is_hermit=False, is_world_unique=False).exclude(
        rarity=GuestRarity.ORANGE
    )
    effective_cap_rarity: str | None = recruitment_rarity_cap
    if effective_cap_rarity is not None:
        cap_rank = min(_GUEST_RARITY_RANK[effective_cap_rarity], _GUEST_RARITY_RANK[GuestRarity.PURPLE])
        effective_cap_rarity = GUEST_RARITY_ORDER[cap_rank]
        base_queryset = base_queryset.filter(
            rarity__in=GUEST_RARITY_ORDER[: cap_rank + 1],
        )
    base_queryset = base_queryset.order_by(
        "rarity",
        "key",
        "id",
    )
    candidates: tuple[GuestTemplate, ...] = ()
    is_repeatable = True
    max_repeatable_rank = max(_GUEST_RARITY_RANK[rarity] for rarity in _QUANTITY_PHASE_REPEATABLE_RARITIES)
    if (
        prefer_cap_rarity
        and effective_cap_rarity is not None
        and _GUEST_RARITY_RANK[effective_cap_rarity] > max_repeatable_rank
    ):
        owned_template_ids = tuple(manor.guests.values_list("template_id", flat=True))
        quality_pool = tuple(
            base_queryset.exclude(id__in=owned_template_ids).exclude(rarity__in=_QUANTITY_PHASE_REPEATABLE_RARITIES)
        )
        if quality_pool:
            highest_rank = max(_GUEST_RARITY_RANK[str(candidate.rarity)] for candidate in quality_pool)
            candidates = tuple(
                candidate for candidate in quality_pool if _GUEST_RARITY_RANK[str(candidate.rarity)] == highest_rank
            )
            is_repeatable = False
    if not candidates:
        repeatable = tuple(base_queryset.filter(rarity__in=_QUANTITY_PHASE_REPEATABLE_RARITIES))
        candidates = repeatable
        is_repeatable = True
    if not candidates:
        owned_template_ids = tuple(manor.guests.values_list("template_id", flat=True))
        candidates = tuple(base_queryset.exclude(id__in=owned_template_ids))
        is_repeatable = False
    if not candidates:
        return None

    preferred = tuple(
        candidate
        for candidate in candidates
        if str(candidate.archetype) in {str(value) for value in development_plan.preferred_guest_archetypes}
    )
    ranked = preferred or candidates
    if prefer_cap_rarity and not is_repeatable:
        # 竞技场战力补位招募高阶主力时优先挑高成长武将（与真人冲击竞技场排兵布阵一致），
        # 同时保留顶层高成长档位内的多名门客池以维持虚拟庄园阵容多样性。
        military_candidates = tuple(
            candidate for candidate in candidates if str(candidate.archetype) == GuestArchetype.MILITARY
        )
        if military_candidates:
            max_growth = max(_template_growth_midpoint(candidate) for candidate in military_candidates)
            if max_growth > 0:
                upper_tier = tuple(
                    candidate
                    for candidate in military_candidates
                    if _template_growth_midpoint(candidate) >= max_growth - 1.0
                )
                ranked = upper_tier or military_candidates
            else:
                ranked = military_candidates
    index = context.bucket(
        domain="roster",
        discriminator={
            "current_guest_count": int(current_guest_count),
            "purpose": "quantity-phase-template",
            "template_keys": [candidate.key for candidate in ranked],
        },
        bucket_count=len(ranked),
    )
    return ranked[index], is_repeatable


def _guest_recruitment_candidate(
    *,
    manor: Manor,
    prestige_band: str,
    strength_before: StrengthSummary,
    context: RandomContext,
    development_plan: BotDevelopmentPlan,
    minimum_guest_count: int | None,
    recruitment_rarity_cap: str | None,
    guests: tuple[Guest, ...],
    max_quantity: int | None = None,
    allow_instant_recruitment: bool = False,
    prefer_cap_rarity: bool = False,
    target_high_rarity_count: int | None = None,
) -> tuple[
    DevelopmentIntent | None,
    GuestRecruitmentActionSpec | None,
    tuple[int, ...],
]:
    """Build a bounded V2 roster-expansion action for the quantity or arena quality-upgrade phase."""

    if not allow_instant_recruitment or minimum_guest_count is None:
        return None, None, ()
    current_guest_count = len(guests)
    quantity_missing = max(0, int(minimum_guest_count) - current_guest_count)
    quality_missing = 0
    if (
        prefer_cap_rarity
        and target_high_rarity_count is not None
        and recruitment_rarity_cap is not None
        and recruitment_rarity_cap in _GUEST_RARITY_RANK
    ):
        max_repeatable_rank = max(_GUEST_RARITY_RANK[rarity] for rarity in _QUANTITY_PHASE_REPEATABLE_RARITIES)
        effective_cap_rank = min(_GUEST_RARITY_RANK[recruitment_rarity_cap], _GUEST_RARITY_RANK["purple"])
        if effective_cap_rank > max_repeatable_rank:
            qualified_count = sum(
                1 for guest in guests if _GUEST_RARITY_RANK.get(str(guest.rarity), -1) >= effective_cap_rank
            )
            quality_missing = max(0, int(target_high_rarity_count) - qualified_count)
    missing = max(quantity_missing, quality_missing)
    if missing <= 0:
        return None, None, ()
    remaining_capacity = resolve_maintenance_hook("remaining_guest_capacity", remaining_guest_capacity)(manor)
    if remaining_capacity <= 0:
        return None, None, ()
    selected = resolve_maintenance_hook("_quantity_phase_guest_template", _quantity_phase_guest_template)(
        manor=manor,
        development_plan=development_plan,
        context=context,
        current_guest_count=current_guest_count,
        recruitment_rarity_cap=recruitment_rarity_cap,
        prefer_cap_rarity=prefer_cap_rarity,
    )
    if selected is None:
        return None, None, ()
    template, is_repeatable = selected
    if quantity_missing <= 0 and is_repeatable:
        # 总人数已达标时仅用于补强高品质主力，不再扩招黑/灰普通门客。
        return None, None, ()
    quantity = min(
        2 if max_quantity is None else max(1, int(max_quantity)),
        missing,
        remaining_capacity,
    )
    if not is_repeatable:
        quantity = 1
    rng_seed = context.seed(
        domain="roster",
        discriminator={
            "current_guest_count": current_guest_count,
            "minimum_guest_count": int(minimum_guest_count),
            "purpose": "quantity-phase-recruitment",
            "quantity": quantity,
            "template_id": int(template.id),
        },
    )
    projected_guests = list(guests)
    added_power = 0
    projected_guest_powers: list[int] = []
    for ordinal in range(quantity):
        rng = random.Random(rng_seed + ordinal)
        projected = create_guest_from_template(
            manor=manor,
            template=template,
            rarity=str(template.rarity),
            archetype=str(template.archetype),
            custom_name=build_recruitment_custom_name(template, rng),
            rng=rng,
            grant_skills=False,
            save=False,
        )
        projected_guests.append(projected)
        projected_power = _guest_arena_power(
            projected,
            force=int(projected.force),
            intellect=int(projected.intellect),
            defense=int(projected.defense_stat),
            agility=int(projected.agility),
            skill_keys=(),
        )
        projected_guest_powers.append(projected_power)
        added_power += projected_power
    components_after = dict(strength_before.components)
    components_after["guest_count"] = int(components_after["guest_count"]) + quantity
    components_after["max_guest_level"] = max(int(components_after["max_guest_level"]), 1)
    components_after["arena_lineup_power"] = int(components_after["arena_lineup_power"]) + added_power
    strength_after = StrengthSummary(
        composite=float(components_after["arena_lineup_power"] + 2 * components_after["troop_total"]),
        components=components_after,
    )
    spec = GuestRecruitmentActionSpec(
        template_id=int(template.id),
        template_key=str(template.key),
        rarity=str(template.rarity),
        archetype=str(template.archetype),
        quantity=quantity,
        rng_seed=rng_seed,
    )
    intent = project_maintenance_action_intent(
        spec=spec,
        source_prestige_band=prestige_band,
        target_prestige_band=prestige_band,
        strength_before=strength_before,
        strength_after=strength_after,
        utility_score=max(1.0, float(added_power) / max(1, quantity)),
    )
    return intent, spec, tuple(projected_guest_powers)


def _training_candidates(
    *,
    manor: Manor,
    prestige_band: str,
    strength_before: StrengthSummary,
    context: RandomContext,
    development_plan: BotDevelopmentPlan,
    minimum_guest_count: int | None,
    minimum_guest_level: int | None,
    max_guest_level_step: int | None,
    guests: tuple[Guest, ...] | None = None,
    defer_completion: bool = False,
    free_subsidy: bool = False,
    allow_exceed_minimum_level: bool = False,
    max_power_gain: int | None = None,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
    gear_items: tuple[GearItem, ...] | None = None,
    now: datetime | None = None,
) -> tuple[
    tuple[DevelopmentIntent, ...],
    dict[str, tuple[Guest, int, int, tuple[tuple[str, int], ...]]],
]:
    guest_count = int(strength_before.components.get("guest_count", 0))
    if minimum_guest_count is not None and guest_count < minimum_guest_count:
        return (), {}
    _MIN_REDUCIBLE_TRAINING_SECONDS = 3600
    reference_now = now or timezone.now()

    def _can_reduce_active_training(guest: Guest) -> bool:
        if guest.training_complete_at is None:
            return guest.training_remaining_seconds is None
        if not defer_completion:
            return False
        remaining = int((guest.training_complete_at - reference_now).total_seconds())
        return remaining >= _MIN_REDUCIBLE_TRAINING_SECONDS

    candidate_guests = (
        [
            guest
            for guest in guests
            if guest.status == GuestStatus.IDLE
            and (free_subsidy or _can_reduce_active_training(guest))
            and int(guest.current_hp) >= int(guest.max_hp)
        ]
        if guests is not None
        else [
            guest
            for guest in (
                Guest.objects.filter(
                    manor_id=manor.id,
                    status=GuestStatus.IDLE,
                    **({} if (free_subsidy or defer_completion) else {"training_complete_at__isnull": True}),
                )
                .select_related("template")
                .order_by("id")
            )
            if free_subsidy or _can_reduce_active_training(guest)
        ]
    )
    candidate_guests = [guest for guest in candidate_guests if int(guest.current_hp) >= int(guest.max_hp)]
    power_before_by_id = {
        int(guest.id): _guest_arena_power(
            guest,
            force=int(guest.force),
            intellect=int(guest.intellect),
            defense=int(guest.defense_stat),
            agility=int(guest.agility),
            skill_keys=(
                None if guest_skill_keys_by_guest is None else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
            ),
        )
        for guest in candidate_guests
    }
    investment_order = sorted(
        candidate_guests,
        key=lambda guest: (-power_before_by_id[int(guest.id)], int(guest.id)),
    )
    investment_rank = {int(guest.id): index for index, guest in enumerate(investment_order)}
    investment_weights = (0.60, 0.25, 0.10, 0.05)
    equipped_by_guest: dict[int, list[GearItem]] = {}
    if gear_items is not None:
        for gear in gear_items:
            if gear.guest_id is not None:
                equipped_by_guest.setdefault(int(gear.guest_id), []).append(gear)
    candidates: list[DevelopmentIntent] = []
    metadata: dict[str, tuple[Guest, int, int, tuple[tuple[str, int], ...]]] = {}
    for guest in candidate_guests:
        current_level = int(guest.level)
        if minimum_guest_level is not None:
            target_gap = max(0, minimum_guest_level - current_level)
            if target_gap == 0:
                if not allow_exceed_minimum_level:
                    continue
                target_gap = max(1, int(max_guest_level_step) if max_guest_level_step is not None else 1)
        else:
            target_gap = 1
        max_levels = min(
            target_gap,
            (1 if defer_completion else (max_guest_level_step if max_guest_level_step is not None else 1)),
        )
        power_before = power_before_by_id[int(guest.id)]
        rank = investment_rank[int(guest.id)]
        investment_weight = investment_weights[min(rank, len(investment_weights) - 1)]
        role_importance = 1.0 + (
            development_plan.roster_focus
            if str(guest.template.archetype) in development_plan.preferred_guest_archetypes
            else 0.0
        )
        selected: tuple[DevelopmentIntent, int, int, tuple[tuple[str, int], ...]] | None = None
        smallest_projected: (
            tuple[
                DevelopmentIntent,
                int,
                int,
                tuple[tuple[str, int], ...],
            ]
            | None
        ) = None
        for levels in range(max_levels, 0, -1):
            rng_seed = context.seed(
                domain="training",
                discriminator={
                    "guest_id": int(guest.id),
                    "levels": levels,
                },
            )
            try:
                completion = project_training_completion(
                    guest,
                    levels=levels,
                    rng=random.Random(rng_seed),
                    allow_active_training=(free_subsidy or defer_completion),
                    auto_allocate_points=free_subsidy,
                    gear_items=(None if gear_items is None else equipped_by_guest.get(int(guest.id), ())),
                )
            except (
                GuestMaxLevelError,
                GuestNotIdleError,
                GuestTrainingInProgressError,
            ):
                continue
            power_after = _guest_arena_power(
                guest,
                force=completion.force,
                intellect=completion.intellect,
                defense=completion.defense_stat,
                agility=completion.agility,
                level=completion.level,
                skill_keys=(
                    None
                    if guest_skill_keys_by_guest is None
                    else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
                ),
            )
            normalized_cost = max(
                1,
                sum(int(value) for value in completion.quote.resource_cost.values()),
            )
            utility_score = (
                investment_weight
                * max(1, target_gap)
                * role_importance
                * (
                    max(1, power_after - power_before)
                    if not defer_completion
                    else max(1, int(completion.quote.resource_cost.get(ResourceType.SILVER, 0)))
                )
                / normalized_cost
            )
            intent = project_training_development_intent(
                guest_id=int(guest.id),
                prestige_band=prestige_band,
                strength_before=strength_before,
                guest_level_after=(int(guest.level) if defer_completion else completion.level),
                guest_arena_power_before=power_before,
                guest_arena_power_after=(power_before if defer_completion else power_after),
                utility_score=utility_score,
            )
            resource_costs = tuple(
                sorted(
                    (str(resource), int(amount))
                    for resource, amount in completion.quote.resource_cost.items()
                    if int(amount) > 0
                )
            )
            if free_subsidy:
                resource_costs = ()
            smallest_projected = (intent, levels, rng_seed, resource_costs)
            if max_power_gain is not None and not defer_completion and (power_after - power_before) > max_power_gain:
                continue
            selected = (intent, levels, rng_seed, resource_costs)
            break
        if selected is None:
            # Preserve the smallest concrete training intent for assessment.
            # This lets the planner retain the real cap reason when even a
            # one-level step is blocked, instead of degrading to a generic
            # no-candidate/domain result.
            selected = smallest_projected
        if selected is None:
            continue
        intent, levels, rng_seed, resource_costs = selected
        candidates.append(intent)
        metadata[intent.business_key] = (guest, levels, rng_seed, resource_costs)
    return tuple(candidates), metadata


def _building_upgrade_quotes(
    *,
    manor: Manor,
    development_plan: BotDevelopmentPlan,
    buildings: tuple[Building, ...] | None = None,
    technology_levels: dict[str, int] | None = None,
    building_keys: tuple[str, ...] | None = None,
) -> tuple[BuildingUpgradeQuote, ...]:
    resolved_building_keys = (
        development_plan.building_focuses
        if building_keys is None
        else tuple(dict.fromkeys(str(key).strip() for key in building_keys if str(key).strip()))
    )
    building_snapshot = (
        tuple(
            Building.objects.filter(
                manor_id=manor.id,
                building_type__key__in=resolved_building_keys,
            )
            .select_related("building_type")
            .order_by("building_type__key", "id")
        )
        if buildings is None
        else buildings
    )
    buildings_by_key = {
        str(building.building_type.key): building
        for building in building_snapshot
        if str(building.building_type.key) in resolved_building_keys
    }
    quotes: list[BuildingUpgradeQuote] = []
    for building_key in resolved_building_keys:
        building = buildings_by_key.get(building_key)
        if building is None:
            continue
        try:
            quotes.append(
                quote_building_upgrade(
                    manor,
                    building,
                    buildings=buildings,
                    technology_levels=technology_levels,
                )
            )
        except (
            BuildingConcurrentUpgradeLimitError,
            BuildingMaxLevelError,
            BuildingUpgradingError,
        ):
            continue
    return tuple(quotes)


def _capacity_expansion_building_focuses(
    *,
    manor: Manor,
    development_plan: BotDevelopmentPlan,
    buildings: tuple[Building, ...],
    technology_levels: dict[str, int],
) -> tuple[str, ...]:
    """Resolve storage prerequisites before the ordinary roster expansion.

    Waiting for production cannot fund a quote above storage capacity. Follow
    those dependencies using the same quotes as execution, including storage
    upgrades that themselves need more room for another resource.
    """

    storage: dict[str, tuple[int, str]] = {
        ResourceType.SILVER: (int(manor.silver_capacity or 0), BuildingKeys.SILVER_VAULT),
        ResourceType.GRAIN: (int(manor.grain_capacity or 0), BuildingKeys.GRANARY),
    }
    visited: set[str] = set()

    def resolve(building_key: str) -> tuple[str, ...]:
        if building_key in visited:
            return ()
        visited.add(building_key)
        quotes = resolve_maintenance_hook("_building_upgrade_quotes", _building_upgrade_quotes)(
            manor=manor,
            development_plan=development_plan,
            buildings=buildings,
            technology_levels=technology_levels,
            building_keys=(building_key,),
        )
        if not quotes:
            return ()
        prerequisites = tuple(
            storage[resource][1]
            for resource, amount in quotes[0].resource_cost
            if resource in storage and amount > storage[resource][0]
        )
        if not prerequisites:
            return (building_key,)
        return tuple(dict.fromkeys(key for prerequisite in prerequisites for key in resolve(prerequisite)))

    return resolve(BuildingKeys.JUXIAN_ZHUANG)


def _technology_upgrade_quotes(
    *,
    manor: Manor,
    development_plan: BotDevelopmentPlan,
    technologies: tuple[PlayerTechnology, ...] | None = None,
    technology_focuses: tuple[str, ...] | None = None,
    rejection_reasons: dict[str, str] | None = None,
) -> tuple[TechnologyUpgradeQuote, ...]:
    quotes: list[TechnologyUpgradeQuote] = []
    resolved_technology_focuses = (
        development_plan.technology_focuses
        if technology_focuses is None
        else tuple(dict.fromkeys(str(key).strip() for key in technology_focuses if str(key).strip()))
    )
    for technology_key in resolved_technology_focuses:
        try:
            quotes.append(
                resolve_maintenance_hook("quote_technology_upgrade", quote_technology_upgrade)(
                    manor,
                    technology_key,
                    technologies=technologies,
                )
            )
        except (
            TechnologyConcurrentUpgradeLimitError,
            TechnologyMaxLevelError,
            TechnologyNotFoundError,
            TechnologyUpgradeInProgressError,
        ) as exc:
            if rejection_reasons is not None:
                rejection_reasons[str(technology_key)] = next(
                    reason
                    for exception_type, reason in _TECHNOLOGY_QUOTE_REJECTION_REASONS.items()
                    if isinstance(exc, exception_type)
                )
            continue
    return tuple(quotes)


def _building_quote_matches_spec(
    quote: BuildingUpgradeQuote,
    spec: BuildingUpgradeActionSpec,
) -> bool:
    return (
        quote.building_id == spec.building_id
        and quote.building_key == spec.building_key
        and quote.current_level == spec.level_before
        and quote.target_level == spec.level_after
        and quote.resource_cost == spec.resource_costs
    )


def _salary_fallback_action_allowed(plan: MaintenancePlan) -> bool:
    if plan.policy_version == 2 and plan.action_kind == "troop_recruitment":
        # Policy 2 troop projection consumes real silver and grain, so it must
        # remain behind the ordinary wage-runway guard.
        return False
    return plan.action_kind in _SALARY_SAFE_ACTION_KINDS


def _technology_quote_matches_spec(
    quote: TechnologyUpgradeQuote,
    spec: TechnologyUpgradeActionSpec,
) -> bool:
    return (
        quote.technology_key == spec.technology_key
        and quote.current_level == spec.level_before
        and quote.target_level == spec.level_after
        and (("silver", quote.silver_cost),) == spec.resource_costs
    )


def _troop_recruitment_candidates(
    *,
    manor: Manor,
    prestige_band: str,
    strength_before: StrengthSummary,
    development_plan: BotDevelopmentPlan,
    troop_counts: tuple[tuple[str, int], ...],
) -> tuple[
    tuple[DevelopmentIntent, ...],
    dict[str, TroopRecruitmentQuote],
]:
    """按发展计划的目标兵种占比生成可立即执行的单兵恢复候选。"""
    if int(manor.retainer_count or 0) <= 0:
        return (), {}
    class_catalog = resolve_maintenance_hook("get_troop_classes", get_troop_classes)()
    option_by_key = {str(option["key"]): option for option in get_recruitment_options(manor) if option.get("key")}
    troop_class_by_key = {
        str(troop_key): str(troop_class)
        for troop_class, class_info in class_catalog.items()
        if isinstance(class_info, dict)
        for troop_key in (class_info.get("troops") or ())
    }
    counts_by_class: dict[str, int] = {}
    for troop_key, count in troop_counts:
        if troop_key in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
            continue
        troop_class = troop_class_by_key.get(troop_key)
        if troop_class:
            counts_by_class[troop_class] = counts_by_class.get(troop_class, 0) + count
    total_before = max(
        0,
        int(strength_before.components.get("troop_total", 0)),
    )
    target_mix = dict(development_plan.troop_mix)
    denominator_before = max(1, total_before)
    distance_before = sum(
        abs(counts_by_class.get(troop_class, 0) / denominator_before - target_weight)
        for troop_class, target_weight in development_plan.troop_mix
    )

    candidates: list[DevelopmentIntent] = []
    quotes: dict[str, TroopRecruitmentQuote] = {}
    for troop_class, target_weight in development_plan.troop_mix:
        if troop_class in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
            continue
        class_info = class_catalog.get(troop_class)
        if not isinstance(class_info, dict):
            continue
        troop_keys = tuple(
            str(troop_key).strip() for troop_key in (class_info.get("troops") or ()) if str(troop_key).strip()
        )
        quote = None
        for troop_key in reversed(troop_keys):
            if troop_key in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
                continue
            option = option_by_key.get(troop_key)
            if (
                option is None
                or not option.get("is_unlocked")
                or not option.get("can_afford")
                or option.get("is_recruiting")
            ):
                continue
            try:
                quote = quote_troop_recruitment(manor, troop_key, quantity=1)
            except TroopRecruitmentError:
                continue
            break
        if quote is None:
            continue

        counts_after = dict(counts_by_class)
        counts_after[troop_class] = counts_after.get(troop_class, 0) + 1
        denominator_after = total_before + 1
        distance_after = sum(
            abs(counts_after.get(candidate_class, 0) / denominator_after - candidate_weight)
            for candidate_class, candidate_weight in development_plan.troop_mix
        )
        mix_improvement = max(0.0, distance_before - distance_after)
        consumed_units = max(
            1,
            quote.retainer_cost + sum(cost for _item_key, cost in quote.equipment_costs),
        )
        utility_score = (float(target_mix[troop_class]) + mix_improvement) / consumed_units
        intent = project_troop_recruitment_development_intent(
            troop_key=quote.troop_key,
            quantity=quote.quantity,
            prestige_band=prestige_band,
            strength_before=strength_before,
            utility_score=utility_score,
        )
        candidates.append(intent)
        quotes[intent.business_key] = quote
    return tuple(candidates), quotes


def _next_v2_growth_at(
    *,
    profile: BotProfile,
    trigger_policy: MaintenanceTriggerPolicy,
    growth_policy: PrestigeBandGrowthPolicy,
    context: RandomContext,
    prestige_band: str,
    now: datetime,
    preserve_current_schedule: bool = False,
) -> datetime | None:
    if trigger_policy.schedule_disposition is MaintenanceScheduleDisposition.PRESERVE_NORMAL_SCHEDULE:
        return profile.next_growth_at
    if preserve_current_schedule and profile.next_growth_at is not None and profile.next_growth_at > now:
        return profile.next_growth_at
    next_strength_check = resolve_maintenance_hook("next_normal_strength_check_at", next_normal_strength_check_at)(
        policy=growth_policy,
        prestige_band=prestige_band,
        context=context,
        now=now,
    )
    if int(profile.policy_version) == 2:
        return next_strength_check
    next_salary_date = timezone.localdate(now) + timedelta(days=1)
    next_salary_settlement = timezone.make_aware(
        datetime.combine(next_salary_date, datetime.min.time()),
        timezone.get_current_timezone(),
    )
    return min(next_strength_check, next_salary_settlement)
