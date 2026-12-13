"""Database-facing adapters for the pure virtual asset projections."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import copy
from types import SimpleNamespace
from typing import Any, cast

from common.constants.virtual_players import VIRTUAL_TROOP_BATCH_MAX_QUANTITY, VIRTUAL_TROOP_BATCH_MIN_QUANTITY
from core.exceptions import GuestNotRequirementError
from gameplay.models import ItemTemplate, Manor
from gameplay.services.recruitment.recruitment import TroopRecruitmentQuote
from gameplay.services.recruitment.templates import get_troop_template
from guests.models import GearItem, GearTemplate, Guest, GuestSkill, GuestStatus, Skill
from guests.services.equipment_payloads import same_base_equipment
from guests.services.equipment_stats import apply_set_bonuses, apply_template_stats_to_guest, slot_capacity
from guests.services.skills import (
    MAX_GUEST_SKILL_SLOTS,
    assert_guest_meets_skill_requirements,
    collect_non_equipment_skill_attributes,
    has_non_equipment_skill_requirements,
)
from guests.utils.equipment_utils import GearSetInfoEntry, resolve_gear_template_set_info_map, template_has_set_info

from .asset_policy import VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS, VIRTUAL_PLAYER_RETAINER_COUNT
from .bootstrap_assets import RARITY_RANK
from .inventory_budget import inventory_daily_cap_limits
from .maintenance_action_specs import (
    EquipmentEquipActionSpec,
    InventoryAcquisitionActionSpec,
    MaintenanceActionSpec,
    SkillLearningActionSpec,
    project_maintenance_action_intent,
)
from .power_version import arena_power_formula_version
from .projection import (
    DevelopmentIntent,
    StrengthSummary,
    calculate_guest_arena_power,
    project_troop_recruitment_development_intent,
)
from .skill_policy import is_virtual_player_skill_allowed
from .strategy import BotDevelopmentPlan
from .virtual_assets import (
    VIRTUAL_RARITY_RANK,
    VirtualAssetCandidate,
    draw_inventory_batch,
    equipment_candidate_weight,
    resolve_skill_book_definition,
    skill_candidate_weight,
)

_VIRTUAL_INVENTORY_RARITIES = frozenset(VIRTUAL_RARITY_RANK)


class VirtualCandidatePoolError(ValueError):
    pass


def _virtual_troop_cost(
    troop: Mapping[str, Any],
    *,
    tier: int,
    config: Mapping[str, Any],
) -> tuple[int, int]:
    """Return the configured-or-safe-default silver/grain projection cost."""

    raw_costs = config.get("virtual_troop_costs") or {}
    if not isinstance(raw_costs, Mapping):
        raw_costs = {}
    base_silver = max(1, int(raw_costs.get("silver_base", 100) or 100))
    silver_step = max(0, int(raw_costs.get("silver_per_tier", 75) or 75))
    base_grain = max(1, int(raw_costs.get("grain_base", 50) or 50))
    grain_step = max(0, int(raw_costs.get("grain_per_tier", 25) or 25))
    attack = max(0, int(troop.get("base_attack", 0) or 0))
    defense = max(0, int(troop.get("base_defense", 0) or 0))
    hp = max(0, int(troop.get("base_hp", 0) or 0))
    return (
        base_silver + tier * silver_step + attack * 5 + defense * 3,
        base_grain + tier * grain_step + hp // 4,
    )


def build_virtual_troop_candidates(
    *,
    manor: Manor,
    prestige_band: str,
    strength_before: StrengthSummary,
    development_plan: BotDevelopmentPlan,
    troop_classes: Mapping[str, Any],
    technology_levels: Mapping[str, int],
    archetype: str,
    config: Mapping[str, Any],
    batch_quantity_by_class: Mapping[str, int] | None = None,
    remaining_troop_capacity: int | None = None,
    capacity_rejection_reasons: tuple[str, str] = (
        "troop_capacity_full",
        "troop_capacity_below_batch_minimum",
    ),
    grain_budget: int | None = None,
    net_grain_rate_per_hour: float | None = None,
    troop_counts: Mapping[str, int] | Sequence[tuple[str, int]] = (),
    rejection_reasons: dict[str, str] | None = None,
) -> tuple[tuple[DevelopmentIntent, ...], dict[str, TroopRecruitmentQuote]]:
    """Build direct PlayerTroop projections without formal recruit prerequisites.

    The selected tier still follows the Manor's completed troop technology.
    This keeps the virtual path independent from equipment/retainer stock while
    preserving the meaningful quality ordering of the real troop catalog.
    """

    if not isinstance(manor, Manor) or not manor.pk:
        raise VirtualCandidatePoolError("virtual troop candidates require a persisted Manor")
    candidates: list[DevelopmentIntent] = []
    quotes: dict[str, TroopRecruitmentQuote] = {}
    normalized_archetype = str(archetype).strip()
    batch_mode = batch_quantity_by_class is not None
    if remaining_troop_capacity is not None:
        remaining_troop_capacity = max(0, int(remaining_troop_capacity))
    if grain_budget is not None:
        grain_budget = max(0, int(grain_budget))
    if len(capacity_rejection_reasons) != 2 or any(
        not isinstance(reason, str) or not reason.strip() for reason in capacity_rejection_reasons
    ):
        raise VirtualCandidatePoolError("capacity rejection reasons must contain two non-empty strings")
    capacity_full_reason, capacity_minimum_reason = (str(reason).strip() for reason in capacity_rejection_reasons)

    def reject(troop_class: str, reason: str) -> None:
        if rejection_reasons is not None:
            rejection_reasons.setdefault(str(troop_class), str(reason))

    troop_count_map = dict(troop_counts) if troop_counts else {}
    existing_total_troops = sum(max(0, int(cnt)) for cnt in troop_count_map.values())
    total_mix_weight = sum(
        max(0.0, float(weight))
        for cls_key, weight in development_plan.troop_mix
        if str(cls_key).strip() not in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS
    )

    for troop_class, target_weight in development_plan.troop_mix:
        if str(troop_class).strip() in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
            continue
        class_info = troop_classes.get(str(troop_class))
        if not isinstance(class_info, Mapping):
            continue
        troop_keys = tuple(
            str(key).strip()
            for key in (class_info.get("troops") or ())
            if str(key).strip() and str(key).strip() not in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS
        )
        if not troop_keys:
            reject(str(troop_class), "troop_no_catalog_candidate")
            continue
        eligible: list[tuple[int, str, dict[str, Any], int]] = []
        for tier, troop_key in enumerate(troop_keys):
            troop = get_troop_template(troop_key)
            if not isinstance(troop, Mapping):
                continue
            recruit = troop.get("recruit") or {}
            if recruit.get("guild_only"):
                continue
            required_tech_key = str(recruit.get("tech_key") or "").strip() or None
            required_level = max(0, int(recruit.get("tech_level") or 0))
            actual_level = max(0, int(technology_levels.get(required_tech_key, 0))) if required_tech_key else 0
            if required_tech_key and actual_level < required_level:
                continue
            eligible.append((tier, troop_key, dict(troop), actual_level))
        if not eligible:
            reject(str(troop_class), "troop_no_unlocked_candidate")
            continue
        selected = eligible[0] if normalized_archetype == "abandoned" else eligible[-1]
        tier, troop_key, troop, actual_tech_level = selected
        unit_silver_cost, unit_grain_cost = _virtual_troop_cost(troop, tier=tier, config=config)
        planned_quantity = 1
        if batch_mode:
            raw_quantity = (batch_quantity_by_class or {}).get(str(troop_class))
            if isinstance(raw_quantity, bool) or not isinstance(raw_quantity, int):
                raise VirtualCandidatePoolError(f"troop batch quantity is invalid for class {troop_class!r}")
            if not VIRTUAL_TROOP_BATCH_MIN_QUANTITY <= raw_quantity <= VIRTUAL_TROOP_BATCH_MAX_QUANTITY:
                raise VirtualCandidatePoolError(
                    f"troop batch quantity is outside "
                    f"{VIRTUAL_TROOP_BATCH_MIN_QUANTITY}-{VIRTUAL_TROOP_BATCH_MAX_QUANTITY} "
                    f"for class {troop_class!r}"
                )
            planned_quantity = raw_quantity
            if remaining_troop_capacity is not None and remaining_troop_capacity < VIRTUAL_TROOP_BATCH_MIN_QUANTITY:
                reject(
                    str(troop_class),
                    capacity_full_reason if remaining_troop_capacity <= 0 else capacity_minimum_reason,
                )
                continue
            if grain_budget is not None:
                if unit_grain_cost <= 0 or grain_budget // unit_grain_cost < VIRTUAL_TROOP_BATCH_MIN_QUANTITY:
                    reject(
                        str(troop_class),
                        "troop_grain_rate_limited" if grain_budget <= 0 else "troop_grain_budget_insufficient",
                    )
                    continue
            quantity_by_grain = (
                planned_quantity if grain_budget is None or unit_grain_cost <= 0 else grain_budget // unit_grain_cost
            )
            quantity_by_capacity = planned_quantity if remaining_troop_capacity is None else remaining_troop_capacity
            # 防止单批募兵后新增 1 粮/兵/小时耗粮将庄园净产粮推入负值触发裁兵震荡
            quantity_by_net_rate = (
                planned_quantity
                if net_grain_rate_per_hour is None
                else max(0, math.floor(max(0.0, float(net_grain_rate_per_hour))))
            )
            planned_quantity = min(planned_quantity, quantity_by_capacity, quantity_by_grain, quantity_by_net_rate)
            if planned_quantity < VIRTUAL_TROOP_BATCH_MIN_QUANTITY:
                reject(
                    str(troop_class),
                    (
                        "troop_grain_rate_limited"
                        if quantity_by_net_rate < VIRTUAL_TROOP_BATCH_MIN_QUANTITY
                        else "troop_batch_below_minimum_after_limits"
                    ),
                )
                continue
        silver_cost = unit_silver_cost * planned_quantity
        grain_cost = unit_grain_cost * planned_quantity
        current_total = max(0, int(strength_before.components.get("troop_total", 0)))
        components_after = dict(strength_before.components)
        components_after["troop_total"] = current_total + planned_quantity
        strength_after = StrengthSummary(
            composite=float(components_after["arena_lineup_power"] + 2 * components_after["troop_total"]),
            components=components_after,
        )
        # 按现役兵力占比相对目标配比的缺口加权，避免恒定只招单一最高权/高阶兵种
        class_existing = sum(max(0, int(troop_count_map.get(k, 0))) for k in troop_keys)
        normalized_target_share = float(target_weight) / total_mix_weight if total_mix_weight > 0 else 1.0
        current_share = class_existing / existing_total_troops if existing_total_troops > 0 else 0.0
        mix_gap_factor = max(0.25, 1.0 + (normalized_target_share - current_share) * 2.0)
        intent = project_troop_recruitment_development_intent(
            troop_key=troop_key,
            quantity=planned_quantity,
            prestige_band=prestige_band,
            strength_before=strength_before,
            utility_score=max(0.001, float(target_weight) * (1 + tier) * mix_gap_factor),
        )
        # The shared troop projection owns the canonical business key and
        # component validation. Replace only its projected post-state with the
        # same state that the direct virtual write will commit.
        intent = DevelopmentIntent(
            business_key=intent.business_key,
            action_kind=intent.action_kind,
            source_prestige_band=intent.source_prestige_band,
            target_prestige_band=intent.target_prestige_band,
            strength_before=intent.strength_before,
            strength_after=strength_after,
            utility_score=intent.utility_score,
            constraint_violations=intent.constraint_violations,
        )
        quote = TroopRecruitmentQuote(
            manor_id=int(manor.id),
            troop_key=troop_key,
            troop_name=str(troop.get("name") or troop_key),
            quantity=planned_quantity,
            equipment_costs=(),
            equipment_stock=(),
            retainer_cost=0,
            retainer_count=VIRTUAL_PLAYER_RETAINER_COUNT,
            tech_key=(str((troop.get("recruit") or {}).get("tech_key") or "").strip() or None),
            tech_level_required=max(0, int((troop.get("recruit") or {}).get("tech_level") or 0)),
            tech_level=actual_tech_level,
            max_quantity=(VIRTUAL_TROOP_BATCH_MAX_QUANTITY if batch_mode else 1),
            training_ground_level=0,
            ancestral_hall_level=0,
            base_duration=0,
            actual_duration=0,
            source="virtual",
            virtual_silver_cost=silver_cost,
            virtual_grain_cost=grain_cost,
        )
        candidates.append(intent)
        quotes[intent.business_key] = quote
    return tuple(candidates), quotes


def _guest_power(
    guest: Guest,
    *,
    force: int | None = None,
    intellect: int | None = None,
    defense: int | None = None,
    agility: int | None = None,
    skill_keys: Sequence[str] | None = None,
) -> int:
    return calculate_guest_arena_power(
        force=int(guest.force if force is None else force),
        intellect=int(guest.intellect if intellect is None else intellect),
        defense=int(guest.defense_stat if defense is None else defense) + int(getattr(guest, "defense_bonus", 0) or 0),
        defense_stat=int(guest.defense_stat if defense is None else defense),
        agility=int(guest.agility if agility is None else agility),
        hp_bonus=int(guest.hp_bonus),
        archetype=str(guest.template.archetype),
        base_hp=int(guest.template.base_hp),
        level=int(guest.level),
        luck=int(getattr(guest, "luck", 0) or 0),
        attack_bonus=int(getattr(guest, "attack_bonus", 0) or 0),
        troop_capacity=int(getattr(guest, "troop_capacity", 0) or 0),
        skill_keys=skill_keys,
        formula_version=arena_power_formula_version(),
    )


def _strength_after_lineup(strength_before: StrengthSummary, delta: int) -> StrengthSummary:
    components = dict(strength_before.components)
    components["arena_lineup_power"] = max(0, int(components["arena_lineup_power"]) + int(delta))
    return StrengthSummary(
        composite=float(components["arena_lineup_power"] + 2 * components["troop_total"]),
        components=components,
    )


def build_virtual_skill_learning_candidates(
    *,
    prestige_band: str,
    strength_before: StrengthSummary,
    development_plan: BotDevelopmentPlan,
    guests: tuple[Guest, ...],
    skill_books: tuple[ItemTemplate, ...],
    skills: tuple[Skill, ...],
    guest_skills: tuple[GuestSkill, ...] = (),
    gear_items: tuple[GearItem, ...] | None = None,
    allow_skill_replacement: bool = False,
    prioritize_power_gain: bool = False,
) -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
    """Build virtual skill actions only from player-facing skill-book definitions."""

    skills_by_key = {str(skill.key): skill for skill in skills}
    books_by_skill: dict[str, ItemTemplate] = {}
    for template in sorted(skill_books, key=lambda item: (str(item.key), int(item.id))):
        try:
            skill = resolve_skill_book_definition(template, skills_by_key)
        except Exception as exc:
            raise VirtualCandidatePoolError(str(exc)) from exc
        skill_key = str(getattr(skill, "key", "")).strip()
        if not skill_key:
            raise VirtualCandidatePoolError("virtual skill book resolved to a skill without a key")
        books_by_skill.setdefault(skill_key, template)

    skills_by_id = {int(skill.id): str(skill.key) for skill in skills}
    learned_by_guest: dict[int, set[int]] = defaultdict(set)
    learned_keys_by_guest: dict[int, list[str]] = defaultdict(list)
    learned_rows_by_guest: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for guest_skill in guest_skills:
        guest_id = int(guest_skill.guest_id)
        learned_by_guest[guest_id].add(int(guest_skill.skill_id))
        resolved_key = skills_by_id.get(int(guest_skill.skill_id))
        if resolved_key is None:
            related_skill = getattr(guest_skill, "skill", None)
            if related_skill is not None and getattr(related_skill, "key", None):
                resolved_key = str(related_skill.key)
        if resolved_key:
            learned_keys_by_guest[guest_id].append(resolved_key)
            learned_rows_by_guest[guest_id].append((int(guest_skill.id), resolved_key))
    candidates: list[DevelopmentIntent] = []
    specs: dict[str, MaintenanceActionSpec] = {}
    preferred_kinds = set(development_plan.preferred_skill_kinds)
    preferred_roles = set(development_plan.preferred_guest_archetypes)
    candidate_skill_keys = set(books_by_skill)
    equipped_by_guest: dict[int, list[GearItem]] = defaultdict(list)
    if gear_items is not None:
        for gear in gear_items:
            if gear.guest_id is not None:
                equipped_by_guest[int(gear.guest_id)].append(gear)
    needs_non_equipment = any(has_non_equipment_skill_requirements(skill) for skill in skills_by_key.values())
    for guest in sorted(guests, key=lambda item: int(item.id)):
        if guest.status != GuestStatus.IDLE:
            continue
        learned = learned_by_guest[int(guest.id)]
        if len(learned) > MAX_GUEST_SKILL_SLOTS:
            continue
        slots_full = len(learned) >= MAX_GUEST_SKILL_SLOTS
        if slots_full and not allow_skill_replacement:
            continue
        learned_keys = tuple(dict.fromkeys(learned_keys_by_guest.get(int(guest.id), ())))
        before_power = _guest_power(guest, skill_keys=learned_keys)
        learned_rows = learned_rows_by_guest.get(int(guest.id), []) if slots_full else []
        if slots_full and not learned_rows:
            continue
        non_equipment_attributes = (
            collect_non_equipment_skill_attributes(
                guest, gear_items=(equipped_by_guest[int(guest.id)] if gear_items is not None else None)
            )
            if needs_non_equipment
            else None
        )
        for skill_key in sorted(candidate_skill_keys):
            if not is_virtual_player_skill_allowed(skill_key):
                continue
            skill = skills_by_key.get(skill_key)
            if skill is None:
                continue
            book_template = books_by_skill.get(skill_key)
            if book_template is None:
                continue
            if int(skill.id) in learned:
                continue
            try:
                assert_guest_meets_skill_requirements(
                    guest,
                    skill,
                    non_equipment_attributes=non_equipment_attributes,
                    learned_skill_keys=learned_keys,
                )
            except GuestNotRequirementError:
                continue
            replace_guest_skill_id: int | None = None
            replace_skill_key: str | None = None
            if slots_full:
                # 枚举最多 3 个已有技能位，寻找替换后综合战力最高的 1 换 1 槽位（例如主动技换更强主动技同时保留被动倍率）。
                from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

                best_after_power = -1
                best_replace: tuple[int, str] | None = None
                for row_id, row_key in learned_rows:
                    if row_key in UNFORGETTABLE_SKILL_KEYS:
                        continue
                    candidate_keys = tuple(key for key in learned_keys if key != row_key) + (skill_key,)
                    candidate_power = _guest_power(guest, skill_keys=candidate_keys)
                    if candidate_power > best_after_power or (
                        candidate_power == best_after_power and best_replace is not None and row_id < best_replace[0]
                    ):
                        best_after_power = candidate_power
                        best_replace = (row_id, row_key)
                if best_replace is None:
                    continue
                replace_guest_skill_id, replace_skill_key = best_replace
                after_power = best_after_power
            else:
                after_power = _guest_power(guest, skill_keys=(*learned_keys, skill_key))
            power_gain = after_power - before_power
            if slots_full:
                # 替换已有技能必须带来严格正战力提升，防止同档技能来回替换震荡。
                if power_gain <= 0:
                    continue
            elif power_gain < 0:
                continue
            elif power_gain == 0:
                # 空技能位禁止跨系零收益纯输出技能（基于真实 damage_formula['ally'] 判断，不误杀辅助/通用技能）
                if str(getattr(skill, "kind", "") or "") == "active":
                    formula = getattr(skill, "damage_formula", None)
                    ally_weights = formula.get("ally") if isinstance(formula, Mapping) else None
                    if isinstance(ally_weights, Mapping) and ally_weights:
                        force_w = float(ally_weights.get("force") or 0) + float(ally_weights.get("attack") or 0)
                        intellect_w = float(ally_weights.get("intellect") or 0)
                        if str(guest.archetype) == "military" and intellect_w > 0 and force_w <= 0:
                            continue
                        if str(guest.archetype) == "civil" and force_w > 0 and intellect_w <= 0:
                            continue
            spec = SkillLearningActionSpec(
                guest_id=int(guest.id),
                inventory_item_id=0,
                item_template_id=int(book_template.id),
                item_key=str(book_template.key),
                item_quantity_before=0,
                skill_id=int(skill.id),
                skill_key=skill_key,
                source="virtual",
                replace_guest_skill_id=replace_guest_skill_id,
                replace_skill_key=replace_skill_key,
            )
            base_weight = skill_candidate_weight(
                skill=skill,
                guest=guest,
                current_skill_count=len(learned),
                preferred_kind=str(skill.kind) in preferred_kinds,
                preferred_role=str(guest.template.archetype) in preferred_roles,
            )
            utility = max(base_weight, float(power_gain)) if prioritize_power_gain and power_gain > 0 else base_weight
            intent = project_maintenance_action_intent(
                spec=spec,
                source_prestige_band=prestige_band,
                target_prestige_band=prestige_band,
                strength_before=strength_before,
                strength_after=(
                    strength_before if power_gain == 0 else _strength_after_lineup(strength_before, power_gain)
                ),
                utility_score=utility,
            )
            candidates.append(intent)
            specs[intent.business_key] = spec
    return tuple(candidates), specs


def _project_virtual_gear_guest(
    guest: Guest,
    template: GearTemplate,
    equipped_items: tuple[GearItem, ...],
    *,
    replaced_item: GearItem | None = None,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
    recompute_set_bonus: bool = True,
) -> Guest:
    """Project the same replacement and set-bonus semantics as real equip."""

    guest_items = tuple(item for item in equipped_items if int(item.guest_id or 0) == int(guest.id))
    slot = str(template.slot)
    same_slot = tuple(item for item in guest_items if str(item.template.slot) == slot)
    if replaced_item is not None:
        items_to_remove: tuple[GearItem, ...] = (replaced_item,)
        projected_items = tuple(item for item in guest_items if int(item.id) != int(replaced_item.id))
    else:
        replacing = slot_capacity(slot) == 1 and bool(same_slot)
        items_to_remove = same_slot if replacing else ()
        projected_items = tuple(item for item in guest_items if not (replacing and str(item.template.slot) == slot))

    projected_guest = copy(guest)
    updates: set[str] = set()
    for item in items_to_remove:
        apply_template_stats_to_guest(projected_guest, item.template, -1, updates)
    apply_template_stats_to_guest(projected_guest, template, +1, updates)

    # The persisted guest already contains the old set bonus.  Passing the
    # projected gear list lets the shared helper remove that old bonus and add
    # the new one without touching the database during planning.
    if recompute_set_bonus:
        apply_set_bonuses(
            projected_guest,
            gear_items=(*projected_items, cast(GearItem, SimpleNamespace(template=template))),
            persist=False,
            base_set_info=base_set_info,
        )
    return projected_guest


def _project_guest_without_gear(
    guest: Guest,
    removed_item: GearItem,
    equipped_items: tuple[GearItem, ...],
    *,
    base_set_info: Mapping[str, GearSetInfoEntry] | None = None,
    recompute_set_bonus: bool = True,
) -> Guest:
    guest_items = tuple(item for item in equipped_items if int(item.guest_id or 0) == int(guest.id))
    remaining_items = tuple(item for item in guest_items if int(item.id) != int(removed_item.id))
    projected_guest = copy(guest)
    updates: set[str] = set()
    apply_template_stats_to_guest(projected_guest, removed_item.template, -1, updates)
    if recompute_set_bonus:
        apply_set_bonuses(
            projected_guest,
            gear_items=remaining_items,
            persist=False,
            base_set_info=base_set_info,
        )
    return projected_guest


def _gear_rarity_cap_for_stage(
    *,
    growth_stage: int,
    stage_caps: Mapping[int | str, str] | None,
) -> int:
    """Resolve the configured gear color ceiling without using item price."""

    if isinstance(growth_stage, bool) or not isinstance(growth_stage, int) or growth_stage < 0:
        raise VirtualCandidatePoolError("growth_stage must be a non-negative integer")
    configured = stage_caps or {
        1: "green",
        7: "blue",
        11: "purple",
        16: "orange",
    }
    if not isinstance(configured, Mapping):
        raise VirtualCandidatePoolError("gear rarity stage caps must be a mapping")
    cap = RARITY_RANK["green"]
    for raw_stage, raw_rarity in configured.items():
        try:
            threshold = int(raw_stage)
        except (TypeError, ValueError):
            continue
        rarity = str(raw_rarity).strip().lower()
        if threshold <= growth_stage and rarity in RARITY_RANK:
            cap = max(cap, RARITY_RANK[rarity])
    return cap


def build_virtual_equipment_candidates(
    *,
    manor_id: int,
    prestige_band: str,
    strength_before: StrengthSummary,
    development_plan: BotDevelopmentPlan,
    guests: tuple[Guest, ...],
    gear_templates: tuple[GearTemplate, ...],
    equipped_items: tuple[GearItem, ...] = (),
    growth_stage: int,
    rarity_stage_caps: Mapping[int | str, str] | None = None,
    minimum_rarity_cap: str | None = None,
    guest_skill_keys_by_guest: Mapping[int, Sequence[str]] | None = None,
    allow_multi_slot_replacement: bool = False,
    prioritize_power_gain: bool = False,
) -> tuple[tuple[DevelopmentIntent, ...], dict[str, MaintenanceActionSpec]]:
    """Build role/slot/power weighted equipment actions from a virtual pool."""

    del manor_id
    rarity_cap = _gear_rarity_cap_for_stage(
        growth_stage=growth_stage,
        stage_caps=rarity_stage_caps,
    )
    if minimum_rarity_cap is not None:
        normalized_floor = str(minimum_rarity_cap).strip().lower()
        if normalized_floor in RARITY_RANK:
            rarity_cap = max(rarity_cap, RARITY_RANK[normalized_floor])
    equipped_by_guest: dict[int, list[GearItem]] = defaultdict(list)
    for gear in equipped_items:
        if gear.guest_id is not None:
            equipped_by_guest[int(gear.guest_id)].append(gear)
    preferred_roles = set(development_plan.preferred_guest_archetypes)
    candidates: list[DevelopmentIntent] = []
    specs: dict[str, MaintenanceActionSpec] = {}
    idle_guests = [guest for guest in sorted(guests, key=lambda item: int(item.id)) if guest.status == GuestStatus.IDLE]
    eligible_templates = [
        template
        for template in sorted(gear_templates, key=lambda item: (str(item.slot), str(item.key), int(item.id)))
        if RARITY_RANK.get(str(template.rarity).strip().lower(), len(RARITY_RANK)) <= rarity_cap
    ]
    if not idle_guests or not eligible_templates:
        return (), {}
    idle_guest_ids = {int(guest.id) for guest in idle_guests}
    involved_templates = [
        *eligible_templates,
        *(item.template for item in equipped_items if int(item.guest_id or 0) in idle_guest_ids),
    ]
    base_set_info = resolve_gear_template_set_info_map(involved_templates)
    template_entries = [(template, template_has_set_info(template, base_set_info)) for template in eligible_templates]
    formula_version = arena_power_formula_version()
    for guest in idle_guests:
        guest_skill_keys = (
            None if guest_skill_keys_by_guest is None else tuple(guest_skill_keys_by_guest.get(int(guest.id), ()))
        )
        guest_items = tuple(equipped_by_guest[int(guest.id)])
        guest_has_set_context = bool(guest.gear_set_bonus) or any(
            template_has_set_info(item.template, base_set_info) for item in guest_items
        )
        before_power = _guest_power(guest, skill_keys=guest_skill_keys)
        same_slot_by_slot: dict[str, list[GearItem]] = defaultdict(list)
        for item in guest_items:
            same_slot_by_slot[str(item.template.slot)].append(item)
        weakest_multi_slot_item: dict[str, GearItem] = {}
        if allow_multi_slot_replacement:
            for slot_key, slot_items in same_slot_by_slot.items():
                if slot_capacity(slot_key) > 1 and len(slot_items) >= slot_capacity(slot_key):
                    weakest_multi_slot_item[slot_key] = max(
                        slot_items,
                        key=lambda existing: (
                            _guest_power(
                                _project_guest_without_gear(
                                    guest,
                                    existing,
                                    guest_items,
                                    base_set_info=base_set_info,
                                    recompute_set_bonus=guest_has_set_context,
                                ),
                                skill_keys=guest_skill_keys,
                            ),
                            -int(existing.id),
                        ),
                    )
        for template, tpl_has_set in template_entries:
            if guest.level < template.required_level:
                continue
            slot = str(template.slot)
            same_slot = same_slot_by_slot.get(slot, [])
            if any(same_base_equipment(item.template, template) for item in same_slot):
                continue
            replaced_item: GearItem | None = None
            if slot_capacity(slot) > 1 and len(same_slot) >= slot_capacity(slot):
                if not allow_multi_slot_replacement:
                    continue
                replaced_item = weakest_multi_slot_item.get(slot)
                if replaced_item is None:
                    continue
            projected_guest = _project_virtual_gear_guest(
                guest,
                template,
                guest_items,
                replaced_item=replaced_item,
                base_set_info=base_set_info,
                recompute_set_bonus=(guest_has_set_context or tpl_has_set),
            )
            after_power = calculate_guest_arena_power(
                force=int(projected_guest.force),
                intellect=int(projected_guest.intellect),
                defense=int(projected_guest.defense_stat) + int(getattr(projected_guest, "defense_bonus", 0) or 0),
                defense_stat=int(projected_guest.defense_stat),
                agility=int(projected_guest.agility),
                hp_bonus=int(projected_guest.hp_bonus),
                archetype=str(projected_guest.template.archetype),
                base_hp=int(projected_guest.template.base_hp),
                level=int(projected_guest.level),
                luck=int(getattr(projected_guest, "luck", 0) or 0),
                attack_bonus=int(getattr(projected_guest, "attack_bonus", 0) or 0),
                troop_capacity=int(getattr(projected_guest, "troop_capacity", 0) or 0),
                skill_keys=guest_skill_keys,
                formula_version=formula_version,
            )
            power_gain = max(0, after_power - before_power)
            if power_gain <= 0:
                continue
            spec = EquipmentEquipActionSpec(
                guest_id=int(guest.id),
                inventory_item_id=0,
                item_template_id=int(template.id),
                item_key=str(template.key),
                item_quantity_before=0,
                slot=slot,
                source="virtual",
                replace_gear_item_id=(None if replaced_item is None else int(replaced_item.id)),
            )
            base_weight = equipment_candidate_weight(
                template=template,
                guest=guest,
                growth_stage=growth_stage,
                preferred_role=str(guest.template.archetype) in preferred_roles,
            )
            utility = max(0.001, float(power_gain)) if prioritize_power_gain else base_weight
            intent = project_maintenance_action_intent(
                spec=spec,
                source_prestige_band=prestige_band,
                target_prestige_band=prestige_band,
                strength_before=strength_before,
                strength_after=_strength_after_lineup(strength_before, power_gain),
                utility_score=utility,
            )
            candidates.append(intent)
            specs[intent.business_key] = spec
    return tuple(candidates), specs


def build_virtual_inventory_batch_candidate(
    *,
    manor_id: int,
    prestige_band: str,
    growth_stage: int,
    archetype: str,
    strength_before: StrengthSummary,
    inventory_templates: tuple[ItemTemplate, ...],
    config: Mapping[str, Any],
    seed: int,
    used_keys: set[str] | None = None,
    rare_count_today: int = 0,
) -> tuple[DevelopmentIntent | None, InventoryAcquisitionActionSpec | None]:
    """Return one inventory-slot candidate containing a deterministic batch."""

    del manor_id
    projection = config.get("projection") or {}
    stage_caps = projection.get("inventory_max_rarity_by_stage") or projection.get("gear_max_rarity_by_stage") or {}
    band_stage_caps = (config.get("growth") or {}).get("stage_caps") or {}
    effect_weights = (
        (projection.get("inventory_effect_type_weights") or {}).get(str(archetype), {})
        if isinstance(projection, Mapping)
        else {}
    )
    candidates = tuple(
        VirtualAssetCandidate(
            key=str(template.key),
            kind=str(template.effect_type),
            weight=(
                max(
                    0.05,
                    (
                        float(effect_weights.get(str(template.effect_type), 1.0))
                        if isinstance(effect_weights, Mapping)
                        else 1.0
                    ),
                )
            ),
            rarity=str(template.rarity or "gray").lower(),
            template_id=int(template.id),
        )
        for template in inventory_templates
        if bool(template.tradeable) and str(template.rarity or "gray").strip().lower() in _VIRTUAL_INVENTORY_RARITIES
    )
    batch = draw_inventory_batch(
        candidates,
        archetype=archetype,
        prestige_band=prestige_band,
        growth_stage=growth_stage,
        seed=seed,
        used_keys=used_keys,
        rare_count_today=rare_count_today,
        rare_daily_cap=int(projection.get("rare_item_daily_global_cap", 20) or 20),
        stage_caps=stage_caps,
        band_stage_caps=band_stage_caps,
        color_weights_by_band=projection.get("inventory_color_weights_by_prestige_band") or {},
        rare_colors=tuple(
            str(color).strip().lower()
            for color in (projection.get("inventory_rare_color_set") or ("red", "purple", "orange"))
            if str(color).strip()
        ),
    )
    if batch.is_no_action:
        return None, None
    templates_by_key = {str(template.key): template for template in inventory_templates}
    batch_items = tuple(
        (
            int(templates_by_key[candidate.key].id),
            candidate.key,
            inventory_daily_cap_limits(
                templates_by_key[candidate.key],
                config=dict(config),
            ),
            1,
        )
        for candidate in batch.candidates
    )
    first_template = templates_by_key[batch.candidates[0].key]
    spec = InventoryAcquisitionActionSpec(
        item_template_id=int(first_template.id),
        item_key=str(first_template.key),
        daily_caps=batch_items[0][2],
        batch_id=f"virtual-inventory-{int(seed)}",
        batch_items=batch_items,
        batch_draws=tuple(
            (
                ordinal,
                candidate.rarity,
                candidate.key,
                float(candidate.weight),
            )
            for ordinal, candidate in enumerate(batch.candidates, start=1)
        ),
        source="virtual",
    )
    intent = project_maintenance_action_intent(
        spec=spec,
        source_prestige_band=prestige_band,
        target_prestige_band=prestige_band,
        strength_before=strength_before,
        strength_after=strength_before,
        utility_score=float(batch.applied_quantity),
    )
    return intent, spec


__all__ = [
    "VirtualCandidatePoolError",
    "VIRTUAL_TROOP_BATCH_MAX_QUANTITY",
    "VIRTUAL_TROOP_BATCH_MIN_QUANTITY",
    "build_virtual_equipment_candidates",
    "build_virtual_inventory_batch_candidate",
    "build_virtual_skill_learning_candidates",
    "build_virtual_troop_candidates",
]
