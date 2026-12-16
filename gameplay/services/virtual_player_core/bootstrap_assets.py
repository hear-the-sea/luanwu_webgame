from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from common.constants.virtual_players import VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS
from core.config import GUEST
from gameplay.constants import BuildingKeys
from gameplay.services.manor.core import calculate_building_capacity
from guests.growth_engine import RARITY_SKILL_POINT_GAINS, allocate_growth_for_profile
from guests.guest_rules import compute_guest_level_hp_bonus
from guests.services.equipment_payloads import GEAR_EXTRA_STAT_FIELDS
from guests.services.equipment_stats import slot_capacity
from guests.services.skills import NO_ACTIVE_SKILL_PASSIVE_KEYS, UNFORGETTABLE_SKILL_KEYS
from guests.services.training import auto_allocate_guest_attribute_points
from guests.utils.equipment_utils import SET_STAT_FIELD_MAP
from guests.utils.recruitment_utils import HERMIT_RARITY
from guests.utils.recruitment_variance import apply_recruitment_variance

from .asset_policy import (
    VIRTUAL_PLAYER_RETAINER_COUNT,
    VIRTUAL_PLAYER_USEFUL_BUILDING_KEYS,
    filter_virtual_building_focuses,
    useful_virtual_technology_keys,
)
from .bootstrap_catalog import (
    BootstrapCatalog,
    GearCatalogEntry,
    GuestCatalogEntry,
    SkillCatalogEntry,
    TroopCatalogEntry,
)
from .contracts import BotProjectionConfig
from .power_version import arena_power_formula_version
from .projection import (
    BootstrapAssetTargets,
    BootstrapGuestTarget,
    BootstrapInventoryTarget,
    StrengthSummary,
    calculate_guest_arena_power,
)
from .random_context import RandomContext
from .recruitment import _virtual_recruitment_rarity_distribution
from .strategy import BotDevelopmentPlan
from .virtual_assets import (
    VIRTUAL_RARE_COLORS,
    VIRTUAL_RARITY_ORDER,
    VIRTUAL_RARITY_RANK,
    VirtualAssetCandidate,
    VirtualAssetError,
    draw_inventory_batch,
    inventory_rarity_cap_for_band,
)

RARITY_ORDER = VIRTUAL_RARITY_ORDER
RARITY_RANK = VIRTUAL_RARITY_RANK
EMPTY_PAYLOAD_DIGEST = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"

# 模拟正常玩家各声望段位的主力养成结构（最多 5 槽，与满级 5 级结义林保护上限严格对齐）；
# 超出主力槽的替补继续走低高稀有度虚拟概率，避免给踢馆刷将留下溢出。
_BOOTSTRAP_CORE_RARITY_SLOTS_BY_BAND: Mapping[str, tuple[str, ...]] = {
    "newbie": ("green",),
    "junior": ("green", "green"),
    "middle": ("blue", "green", "green"),
    "senior": ("purple", "blue", "blue", "green"),
    "veteran": ("purple", "blue", "blue", "green", "green"),
    "elite": ("purple", "purple", "blue", "blue", "green"),
    "legend": ("purple", "purple", "blue", "blue", "blue"),
    "mythic": ("purple", "purple", "purple", "blue", "blue"),
}


class BootstrapAssetPlanningError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class GuestSeedAttributes:
    force: int
    intellect: int
    defense: int
    agility: int
    luck: int


def guest_random(
    context: RandomContext,
    *,
    ordinal: int,
    template_key: str,
) -> random.Random:
    return context.random(
        domain="roster",
        discriminator={
            "bootstrap_guest_ordinal": int(ordinal),
            "template_key": str(template_key),
        },
    )


def guest_seed_attributes(
    context: RandomContext,
    *,
    ordinal: int,
    template: GuestCatalogEntry,
) -> GuestSeedAttributes:
    rng = guest_random(context, ordinal=ordinal, template_key=template.key)
    if not template.default_gender or template.default_gender == "unknown":
        rng.choice(("male", "female"))
    if not template.default_morality:
        rng.randint(30, 100)
    varied = apply_recruitment_variance(
        {
            "force": template.base_attack,
            "intellect": template.base_intellect,
            "defense": template.base_defense,
            "agility": template.base_agility,
            "luck": template.base_luck,
        },
        rarity=template.rarity,
        archetype=template.archetype,
        rng=rng,
    )
    return GuestSeedAttributes(
        force=int(varied["force"]),
        intellect=int(varied["intellect"]),
        defense=int(varied["defense"]),
        agility=int(varied["agility"]),
        luck=int(varied["luck"]),
    )


def _history_offset(
    context: RandomContext,
    *,
    domain: str,
    discriminator: str | Mapping[str, object],
    historical_age_days: int,
    minimum: int = 0,
) -> int:
    upper = max(0, int(historical_age_days))
    lower = min(upper, max(0, int(minimum)))
    return lower + context.bucket(
        domain=domain,
        discriminator=discriminator,
        bucket_count=upper - lower + 1,
    )


def _configured_max_rarity(
    config: Mapping[str, Any],
    *,
    field: str,
    growth_stage: int,
    fallback: str = "green",
) -> int:
    projection = config.get("projection") or {}
    if not isinstance(projection, Mapping):
        raise BootstrapAssetPlanningError("projection config must be a mapping")
    configured = projection.get(field) or {}
    if not isinstance(configured, Mapping):
        raise BootstrapAssetPlanningError(f"projection.{field} must be a mapping")
    selected = RARITY_RANK[fallback]
    for raw_stage, raw_rarity in configured.items():
        if isinstance(raw_stage, bool):
            continue
        try:
            stage = int(raw_stage)
        except (TypeError, ValueError):
            continue
        rarity = str(raw_rarity)
        if 0 < stage <= int(growth_stage) and rarity in RARITY_RANK:
            selected = max(selected, RARITY_RANK[rarity])
    return selected


_EntryT = TypeVar("_EntryT")


def _digest_ranked(
    context: RandomContext,
    *,
    domain: str,
    discriminator: str,
    values: Sequence[_EntryT],
    key,
) -> list[_EntryT]:
    return sorted(
        values,
        key=lambda value: (
            context.digest(
                domain=domain,
                discriminator={
                    "bootstrap_asset": discriminator,
                    "key": key(value),
                },
            ),
            key(value),
        ),
    )


def bootstrap_guest_max_rarity_rank(
    config: Mapping[str, Any],
    *,
    growth_stage: int,
    prestige_band: str = "",
) -> int:
    """Resolve the shared bootstrap guest rarity ceiling for planner & materializer.

    Uses the higher of the stage cap and the band's configured core-slot rarity
    (never exceeding purple so virtual players stay strictly orange-free).
    """
    stage_cap = _configured_max_rarity(
        config,
        field="guest_max_rarity_by_stage",
        growth_stage=growth_stage,
    )
    core_slots = _BOOTSTRAP_CORE_RARITY_SLOTS_BY_BAND.get(str(prestige_band or "").strip().lower(), ())
    band_core_cap = max((RARITY_RANK.get(rarity, 0) for rarity in core_slots), default=0)
    return min(max(stage_cap, band_core_cap), RARITY_RANK["purple"])


def _building_targets(
    *,
    context: RandomContext,
    plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    target_level: int,
    historical_age_days: int,
    prestige_band: str = "",
) -> tuple[dict[str, int], dict[str, int]]:
    target_level = max(1, int(target_level))
    useful_buildings = set(filter_virtual_building_focuses(plan.building_focuses))
    useful_building_keys = set(VIRTUAL_PLAYER_USEFUL_BUILDING_KEYS)
    ranked = _digest_ranked(
        context,
        domain="buildings",
        discriminator="levels",
        values=catalog.buildings,
        key=lambda entry: entry.key,
    )
    ranked.sort(key=lambda entry: entry.key not in useful_buildings)
    core_keys = {
        BuildingKeys.SILVER_VAULT,
        BuildingKeys.GRANARY,
        BuildingKeys.JUXIAN_ZHUANG,
    }
    anchor = next((entry for entry in ranked if entry.key in core_keys), None)
    if anchor is None:
        raise BootstrapAssetPlanningError("bootstrap catalog has no core building anchor")

    levels: dict[str, int] = {}
    offsets: dict[str, int] = {}
    for index, entry in enumerate(ranked):
        if entry.key == anchor.key:
            level = target_level
        elif entry.key not in useful_building_keys:
            # Keep the complete building catalog materialized for schema
            # compatibility, but do not bootstrap progression into buildings
            # that the V2 runtime never consumes.
            level = 1
        elif entry.key == BuildingKeys.OATH_GROVE:
            # 与正常玩家习惯一致：结义林至少覆盖该段位主力槽数（中后期直接拉满 5 级），绝不超过 target_level。
            core_slot_count = len(
                _BOOTSTRAP_CORE_RARITY_SLOTS_BY_BAND.get(str(prestige_band or "").strip().lower(), ())
            )
            desired_oath_level = target_level if target_level >= 5 else min(target_level, max(1, core_slot_count))
            level = max(1, desired_oath_level)
        else:
            spread = context.bucket(
                domain="buildings",
                discriminator={"level_spread": entry.key},
                bucket_count=min(3, target_level),
            )
            if entry.key in useful_buildings:
                spread = min(spread, 1)
            level = max(1, target_level - spread)
        if entry.max_level is not None:
            level = min(level, entry.max_level)
        levels[entry.key] = level
        offsets[entry.key] = _history_offset(
            context,
            domain="buildings",
            discriminator={"created": entry.key, "level": level, "index": index},
            historical_age_days=historical_age_days,
        )
    if max(levels.values(), default=0) != target_level:
        raise BootstrapAssetPlanningError("building catalog cannot represent the target core building level")
    return levels, offsets


def _technology_targets(
    *,
    context: RandomContext,
    plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    building_level: int,
    historical_age_days: int,
) -> tuple[dict[str, int], dict[str, int]]:
    base_level = max(0, int(building_level) // 3)
    troop_classes = {troop_class for troop_class, _ratio in plan.troop_mix}
    useful_technologies = useful_virtual_technology_keys(troop_classes)
    preferred = set(plan.technology_focuses) & useful_technologies
    levels: dict[str, int] = {}
    offsets: dict[str, int] = {}
    for entry in catalog.technologies:
        if entry.key not in useful_technologies:
            # Keep a zero row so the locked bootstrap catalog remains
            # complete, while preventing unused technologies from appearing
            # as progressed virtual-player assets.
            level = 0
        elif entry.key in preferred:
            level = base_level
        elif entry.troop_class in troop_classes:
            level = max(0, base_level - 1)
        else:
            level = max(0, base_level - 2)
        if entry.troop_class in troop_classes and entry.key.endswith("_recruit"):
            level = max(1, level)
        level = min(level, entry.max_level)
        levels[entry.key] = level
        offsets[entry.key] = _history_offset(
            context,
            domain="technology",
            discriminator={"reached": entry.key, "level": level},
            historical_age_days=historical_age_days,
        )
    return levels, offsets


def _bootstrap_guest_rarity_key(entry: GuestCatalogEntry) -> str:
    return HERMIT_RARITY if entry.is_hermit else str(entry.rarity)


def _is_repeatable_bootstrap_guest(entry: GuestCatalogEntry) -> bool:
    return not entry.is_hermit and str(entry.rarity) in {"black", "gray"}


def _weighted_guest_choice(
    *,
    rng: random.Random,
    candidates: Sequence[GuestCatalogEntry],
    preferred_archetypes: set[str],
    rarity_weights: Mapping[str, int] | None = None,
) -> GuestCatalogEntry:
    pool: Sequence[GuestCatalogEntry] = candidates
    if rarity_weights:
        buckets: dict[str, list[GuestCatalogEntry]] = {}
        for candidate in candidates:
            buckets.setdefault(_bootstrap_guest_rarity_key(candidate), []).append(candidate)
        weighted_buckets = [
            (bucket, int(rarity_weights.get(rarity_key, 0)))
            for rarity_key, bucket in buckets.items()
            if int(rarity_weights.get(rarity_key, 0)) > 0
        ]
        if weighted_buckets:
            bucket_total = sum(weight for _bucket, weight in weighted_buckets)
            bucket_target = rng.uniform(0, bucket_total)
            bucket_cumulative = 0.0
            chosen_bucket = weighted_buckets[-1][0]
            for bucket, weight in weighted_buckets:
                bucket_cumulative += weight
                if bucket_target <= bucket_cumulative:
                    chosen_bucket = bucket
                    break
            pool = chosen_bucket

    weighted = [
        (
            candidate,
            max(1, int(candidate.recruitment_weight)) * (3 if candidate.archetype in preferred_archetypes else 1),
        )
        for candidate in pool
    ]
    total = sum(weight for _candidate, weight in weighted)
    target = rng.uniform(0, total)
    cumulative = 0.0
    for candidate, weight in weighted:
        cumulative += weight
        if target <= cumulative:
            return candidate
    return weighted[-1][0]


def _locked_initial_skills(template: GuestCatalogEntry) -> tuple[str, ...]:
    locked = tuple(dict.fromkeys(key for key in template.initial_skill_keys if key in UNFORGETTABLE_SKILL_KEYS))
    return locked[: int(GUEST.MAX_SKILL_SLOTS)]


class _SimulatedBootstrapGuest:
    """供规划器纯内存复用生产自动加点逻辑的轻量门客替身，不触碰数据库。"""

    __slots__ = (
        "archetype",
        "base_hp",
        "level",
        "force",
        "intellect",
        "defense_stat",
        "agility",
        "luck",
        "hp_bonus",
        "attack_bonus",
        "defense_bonus",
        "troop_capacity_bonus",
        "attribute_points",
        "allocated_force",
        "allocated_intellect",
        "allocated_defense",
        "allocated_agility",
        "current_hp",
        "gear_set_bonus",
    )

    def __init__(
        self,
        *,
        template: GuestCatalogEntry,
        seed: GuestSeedAttributes,
        level: int,
    ) -> None:
        self.archetype = str(template.archetype)
        self.base_hp = int(template.base_hp)
        self.level = max(1, int(level))
        self.force = int(seed.force)
        self.intellect = int(seed.intellect)
        self.defense_stat = int(seed.defense)
        self.agility = int(seed.agility)
        self.luck = int(seed.luck)
        self.hp_bonus = 0
        self.attack_bonus = 0
        self.defense_bonus = 0
        self.troop_capacity_bonus = 0
        self.attribute_points = 0
        self.allocated_force = 0
        self.allocated_intellect = 0
        self.allocated_defense = 0
        self.allocated_agility = 0
        self.gear_set_bonus: dict[str, int] = {}
        self.current_hp = self.max_hp

    @property
    def max_hp(self) -> int:
        base = max(
            int(GUEST.MIN_HP_FLOOR),
            max(0, self.base_hp)
            + max(0, self.hp_bonus)
            + max(0, self.defense_stat) * int(GUEST.DEFENSE_TO_HP_MULTIPLIER),
        )
        return base + compute_guest_level_hp_bonus(self.level, archetype=self.archetype)


def _simulate_leveled_bootstrap_guest(
    *,
    context: RandomContext,
    ordinal: int,
    template: GuestCatalogEntry,
    seed: GuestSeedAttributes,
    level: int,
) -> _SimulatedBootstrapGuest:
    """精确镜像 bootstrap_materializer 的升级属性成长与自由点自动分配，确保规划与物化战力一致。"""
    sim = _SimulatedBootstrapGuest(template=template, seed=seed, level=level)
    effective_levels = max(0, min(sim.level, int(GUEST.MAX_LEVEL)) - 1)
    if effective_levels > 0:
        growth_rng = context.random(
            domain="training",
            discriminator={
                "ordinal": int(ordinal),
                "purpose": "bootstrap-level-growth",
                "template_key": template.key,
            },
        )
        allocation = allocate_growth_for_profile(
            rarity=template.rarity,
            archetype=template.archetype,
            growth_range=list(template.growth_range) if len(template.growth_range) == 2 else None,
            attribute_weights=dict(template.attribute_weights) if template.attribute_weights else None,
            levels=effective_levels,
            rng=growth_rng,
        )
        sim.force += int(allocation["force"])
        sim.intellect += int(allocation["intellect"])
        sim.defense_stat += int(allocation["defense"])
        sim.agility += int(allocation["agility"])
        sim.attribute_points += int(RARITY_SKILL_POINT_GAINS.get(template.rarity, 1)) * effective_levels
        sim.current_hp = sim.max_hp
        auto_allocate_guest_attribute_points(sim, gear_items=())  # type: ignore[arg-type]
    return sim


def _guest_arena_power(
    template: GuestCatalogEntry,
    attributes: GuestSeedAttributes,
    *,
    level: int,
    attack_bonus: int = 0,
    defense_bonus: int = 0,
    skill_keys: Sequence[str] = (),
) -> int:
    return calculate_guest_arena_power(
        force=attributes.force,
        intellect=attributes.intellect,
        defense=attributes.defense + int(defense_bonus),
        defense_stat=attributes.defense,
        agility=attributes.agility,
        hp_bonus=0,
        archetype=str(template.archetype),
        base_hp=int(template.base_hp),
        level=level,
        luck=int(attributes.luck),
        attack_bonus=int(attack_bonus),
        skill_keys=tuple(skill_keys),
        formula_version=arena_power_formula_version(),
    )


def _simulated_guest_arena_power(
    template: GuestCatalogEntry,
    sim: _SimulatedBootstrapGuest,
    *,
    gear_entries: Sequence[GearCatalogEntry] = (),
    skill_keys: Sequence[str] = (),
) -> int:
    """基于升级后门客快照叠加装备主/附加属性与套装加成，计算与物化校验一致的精确战力。"""
    stats: dict[str, int] = {
        "force": sim.force,
        "intellect": sim.intellect,
        "defense_stat": sim.defense_stat,
        "agility": sim.agility,
        "luck": sim.luck,
        "hp_bonus": sim.hp_bonus,
        "attack_bonus": sim.attack_bonus,
        "defense_bonus": sim.defense_bonus,
        "troop_capacity_bonus": sim.troop_capacity_bonus,
    }
    set_counts: dict[str, int] = {}
    set_defs: dict[str, tuple[tuple[int | None, tuple[tuple[str, int], ...]], ...]] = {}
    for entry in gear_entries:
        stats["attack_bonus"] += int(entry.attack_bonus)
        stats["defense_bonus"] += int(entry.defense_bonus)
        for stat_key, stat_val in entry.extra_stats:
            field = GEAR_EXTRA_STAT_FIELDS.get(stat_key)
            if field and stat_val:
                stats[field] = stats.get(field, 0) + int(stat_val)
        if entry.set_key:
            set_counts[entry.set_key] = set_counts.get(entry.set_key, 0) + 1
            if entry.set_key not in set_defs and entry.set_bonus_payload:
                set_defs[entry.set_key] = entry.set_bonus_payload

    for set_key, count in set_counts.items():
        for pieces, bonus_pairs in set_defs.get(set_key, ()):
            required = int(pieces or count or 0)
            if count < required:
                continue
            for stat_key, stat_val in bonus_pairs:
                field = SET_STAT_FIELD_MAP.get(stat_key)
                if field and stat_val:
                    stats[field] = stats.get(field, 0) + int(stat_val)

    return calculate_guest_arena_power(
        force=stats["force"],
        intellect=stats["intellect"],
        defense=stats["defense_stat"] + stats["defense_bonus"],
        defense_stat=stats["defense_stat"],
        agility=stats["agility"],
        hp_bonus=stats["hp_bonus"],
        archetype=str(template.archetype),
        base_hp=int(template.base_hp),
        level=sim.level,
        luck=stats["luck"],
        attack_bonus=stats["attack_bonus"],
        skill_keys=tuple(skill_keys),
        formula_version=arena_power_formula_version(),
    )


def _skill_is_eligible(
    skill: SkillCatalogEntry,
    *,
    level: int,
    attributes: GuestSeedAttributes,
) -> bool:
    return (
        level >= skill.required_level
        and attributes.force >= skill.required_force
        and attributes.intellect >= skill.required_intellect
        and attributes.defense >= skill.required_defense
        and attributes.agility >= skill.required_agility
    )


def _gear_targets(
    *,
    context: RandomContext,
    plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    guest_ordinal: int,
    guest_level: int,
    growth_stage: int,
    config: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    max_rank = _configured_max_rarity(
        config or {},
        field="gear_max_rarity_by_stage",
        growth_stage=growth_stage,
    )
    candidates = [
        entry
        for entry in catalog.gear
        if RARITY_RANK.get(entry.rarity, len(RARITY_ORDER)) <= max_rank and entry.required_level <= guest_level
    ]
    preferred = set(plan.preferred_gear_stats)
    candidates.sort(
        key=lambda entry: (
            -RARITY_RANK.get(entry.rarity, 0),
            -int(
                ("force" in preferred and entry.attack_bonus > 0)
                or ("defense" in preferred and entry.defense_bonus > 0)
            ),
            context.digest(
                domain="gear",
                discriminator={
                    "guest_ordinal": guest_ordinal,
                    "template_key": entry.key,
                },
            ),
            entry.key,
        )
    )
    target_count = min(len(candidates), max(1, 2 + int(guest_level) // 8))
    selected: list[str] = []
    slot_counts: dict[str, int] = {}
    for entry in candidates:
        if len(selected) >= target_count:
            break
        current = slot_counts.get(entry.slot, 0)
        if current >= slot_capacity(entry.slot):
            continue
        selected.append(entry.key)
        slot_counts[entry.slot] = current + 1
    return tuple(selected)


def _pick_guest_at_or_below_rarity(
    *,
    rng: random.Random,
    candidates: Sequence[GuestCatalogEntry],
    preferred_archetypes: set[str],
    desired_rarity: str,
    max_rarity_rank: int,
    preferred_archetype: str | None = None,
) -> GuestCatalogEntry | None:
    target_rank = min(RARITY_RANK.get(desired_rarity, 0), max_rarity_rank)
    for rank in range(target_rank, -1, -1):
        rarity_name = RARITY_ORDER[rank]
        tier_candidates = [entry for entry in candidates if not entry.is_hermit and entry.rarity == rarity_name]
        if not tier_candidates:
            continue
        if preferred_archetype:
            archetype_matches = [entry for entry in tier_candidates if entry.archetype == preferred_archetype]
            if archetype_matches:
                tier_candidates = archetype_matches
        return _weighted_guest_choice(
            rng=rng,
            candidates=tier_candidates,
            preferred_archetypes=preferred_archetypes,
            rarity_weights=None,
        )
    return None


def _rebalance_guests_within_arena_budget(
    *,
    selected: list[GuestCatalogEntry],
    allowed: Sequence[GuestCatalogEntry],
    context: RandomContext,
    rng: random.Random,
    preferred_archetypes: set[str],
    max_guest_level: int,
    target_arena_power: int,
) -> tuple[list[GuestCatalogEntry], tuple[GuestSeedAttributes, ...], tuple[int, ...]]:
    """当低战力预设预算无法容纳全部高阶主力时，逐槽平滑降档以保证预算合法。"""

    def _evaluate(
        entries: Sequence[GuestCatalogEntry],
    ) -> tuple[tuple[GuestSeedAttributes, ...], tuple[int, ...], int, int]:
        attrs = tuple(guest_seed_attributes(context, ordinal=idx + 1, template=tpl) for idx, tpl in enumerate(entries))
        bases = tuple(
            _guest_arena_power(tpl, attr, level=1, skill_keys=_locked_initial_skills(tpl))
            for tpl, attr in zip(entries, attrs)
        )
        rem = target_arena_power - sum(bases)
        first_inc = (
            _simulated_guest_arena_power(
                entries[0],
                _simulate_leveled_bootstrap_guest(
                    context=context,
                    ordinal=1,
                    template=entries[0],
                    seed=attrs[0],
                    level=max_guest_level,
                ),
                skill_keys=_locked_initial_skills(entries[0]),
            )
            - bases[0]
            if entries
            else 0
        )
        return attrs, bases, rem, first_inc

    non_repeatable_used = {entry.key for entry in selected if not _is_repeatable_bootstrap_guest(entry)}
    attrs, bases, remaining_power, first_level_power = _evaluate(selected)

    max_iterations = len(selected) * len(RARITY_ORDER)
    for _ in range(max_iterations):
        if remaining_power >= 0 and first_level_power <= remaining_power:
            break
        # 优先降级靠后的高阶槽位，若 1 号核心位本身超预算再降 1 号位。
        candidate_indices = list(range(len(selected) - 1, -1, -1))
        downgraded = False
        for idx in candidate_indices:
            current = selected[idx]
            current_rank = RARITY_RANK.get(current.rarity, 0)
            if current_rank <= 0 and not current.is_hermit:
                continue
            max_replacement_rank = 0 if current.is_hermit else current_rank - 1
            pool = [
                entry
                for entry in allowed
                if not entry.is_hermit
                and RARITY_RANK.get(entry.rarity, 99) <= max_replacement_rank
                and (_is_repeatable_bootstrap_guest(entry) or entry.key not in non_repeatable_used)
            ]
            if not pool:
                continue
            replacement = _pick_guest_at_or_below_rarity(
                rng=rng,
                candidates=pool,
                preferred_archetypes=preferred_archetypes,
                desired_rarity=RARITY_ORDER[max_replacement_rank],
                max_rarity_rank=max_replacement_rank,
                preferred_archetype=current.archetype,
            )
            if replacement is None:
                continue
            if not _is_repeatable_bootstrap_guest(current):
                non_repeatable_used.discard(current.key)
            if not _is_repeatable_bootstrap_guest(replacement):
                non_repeatable_used.add(replacement.key)
            selected[idx] = replacement
            attrs, bases, remaining_power, first_level_power = _evaluate(selected)
            downgraded = True
            break
        if not downgraded:
            break
    return selected, attrs, bases


def _guest_targets(
    *,
    context: RandomContext,
    plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    config: Mapping[str, Any],
    guest_count: int,
    max_guest_level: int,
    target_arena_power: int,
    growth_stage: int,
    historical_age_days: int,
    prestige_band: str = "",
) -> tuple[BootstrapGuestTarget, ...]:
    if guest_count <= 0:
        return ()
    max_rarity_rank = bootstrap_guest_max_rarity_rank(
        config,
        growth_stage=growth_stage,
        prestige_band=prestige_band,
    )
    allowed = [
        entry
        for entry in catalog.guests
        if entry.recruitable
        and entry.rarity != "orange"
        and RARITY_RANK.get(entry.rarity, len(RARITY_ORDER)) <= max_rarity_rank
    ]
    if not allowed:
        raise BootstrapAssetPlanningError("bootstrap catalog has no guest within the stage rarity cap")
    _virtual_total, virtual_distribution = _virtual_recruitment_rarity_distribution()
    virtual_rarity_weights = {str(rarity): int(weight) for rarity, weight in virtual_distribution}
    # 过滤当前招募权重为 0 的未启用稀有度（如 red 占位模板 base_red_military），避免建号刷出占位门客。
    if virtual_rarity_weights.get("red", 0) <= 0:
        non_red_allowed = [entry for entry in allowed if entry.rarity != "red"]
        if non_red_allowed:
            allowed = non_red_allowed
    preferred = set(plan.preferred_guest_archetypes)
    preferred_archetype_list = tuple(plan.preferred_guest_archetypes)
    selected: list[GuestCatalogEntry] = []
    remaining = list(allowed)
    selection_rng = context.random(
        domain="roster",
        discriminator="bootstrap-weighted-recruitment",
    )

    core_rarity_slots = _BOOTSTRAP_CORE_RARITY_SLOTS_BY_BAND.get(str(prestige_band), ())
    for slot_index, desired_rarity in enumerate(core_rarity_slots):
        if len(selected) >= guest_count or not remaining:
            break
        preferred_archetype: str | None
        if (
            slot_index == 0
            and len(core_rarity_slots) >= 3
            and any(entry.archetype == "military" for entry in remaining)
        ):
            # 高段位庄园无论偏文还是均衡，首号主力位优先保留一名武将压阵，避免纯文官阵容在竞技场完全掉队。
            preferred_archetype = "military"
        else:
            preferred_archetype = (
                preferred_archetype_list[slot_index % len(preferred_archetype_list)]
                if preferred_archetype_list
                else None
            )
        chosen = _pick_guest_at_or_below_rarity(
            rng=selection_rng,
            candidates=remaining,
            preferred_archetypes=preferred,
            desired_rarity=desired_rarity,
            max_rarity_rank=max_rarity_rank,
            preferred_archetype=preferred_archetype,
        )
        if chosen is None:
            continue
        selected.append(chosen)
        if not _is_repeatable_bootstrap_guest(chosen):
            remaining.remove(chosen)

    for archetype in plan.preferred_guest_archetypes:
        if len(selected) >= guest_count:
            break
        candidates = [entry for entry in remaining if entry.archetype == archetype]
        if not candidates:
            continue
        chosen = _weighted_guest_choice(
            rng=selection_rng,
            candidates=candidates,
            preferred_archetypes=preferred,
            rarity_weights=virtual_rarity_weights,
        )
        selected.append(chosen)
        if not _is_repeatable_bootstrap_guest(chosen):
            remaining.remove(chosen)
    while remaining and len(selected) < guest_count:
        chosen = _weighted_guest_choice(
            rng=selection_rng,
            candidates=remaining,
            preferred_archetypes=preferred,
            rarity_weights=virtual_rarity_weights,
        )
        selected.append(chosen)
        if not _is_repeatable_bootstrap_guest(chosen):
            remaining.remove(chosen)
    repeatable = [
        entry for entry in allowed if not entry.is_hermit and RARITY_RANK.get(entry.rarity, 99) <= RARITY_RANK["green"]
    ]
    while repeatable and len(selected) < guest_count:
        selected.append(
            _weighted_guest_choice(
                rng=selection_rng,
                candidates=repeatable,
                preferred_archetypes=preferred,
                rarity_weights=virtual_rarity_weights,
            )
        )
    if len(selected) != guest_count:
        raise BootstrapAssetPlanningError("bootstrap catalog cannot fill the guest target without illegal repeats")

    skill_by_key = {entry.key: entry for entry in catalog.skills}
    gear_by_key = {entry.key: entry for entry in catalog.gear}
    targets: list[BootstrapGuestTarget] = []
    selected, seed_attributes, base_powers = _rebalance_guests_within_arena_budget(
        selected=selected,
        allowed=allowed,
        context=context,
        rng=selection_rng,
        preferred_archetypes=preferred,
        max_guest_level=max_guest_level,
        target_arena_power=target_arena_power,
    )
    remaining_level_power = target_arena_power - sum(base_powers)
    if remaining_level_power < 0:
        raise BootstrapAssetPlanningError("guest catalog minimum strength exceeds the bootstrap arena cap")
    core_count = max(1, math.ceil(guest_count * 0.2))
    secondary_count = max(0, math.ceil(guest_count * 0.35))
    for index, template in enumerate(selected):
        ordinal = index + 1
        if ordinal <= core_count:
            tier = "core"
            level_ratio = 1.0
        elif ordinal <= core_count + secondary_count:
            tier = "secondary"
            level_ratio = 0.75
        else:
            tier = "bench"
            level_ratio = 0.5
        level = max(1, int(max_guest_level * level_ratio))
        if ordinal == 1:
            level = max_guest_level
        attributes = seed_attributes[index]
        locked_skills = _locked_initial_skills(template)
        leveled_sim = _simulate_leveled_bootstrap_guest(
            context=context,
            ordinal=ordinal,
            template=template,
            seed=attributes,
            level=level,
        )
        level_power = _simulated_guest_arena_power(template, leveled_sim, skill_keys=locked_skills) - base_powers[index]
        # Reserve every guest's initial strength before allocating level HP,
        # keeping the first core guest at the requested maximum level.
        if ordinal == 1 and level_power > remaining_level_power:
            raise BootstrapAssetPlanningError("guest maximum level exceeds the bootstrap arena cap")
        while level_power > remaining_level_power and level > 1:
            level -= 1
            leveled_sim = _simulate_leveled_bootstrap_guest(
                context=context,
                ordinal=ordinal,
                template=template,
                seed=attributes,
                level=level,
            )
            level_power = (
                _simulated_guest_arena_power(template, leveled_sim, skill_keys=locked_skills) - base_powers[index]
            )
        remaining_level_power -= level_power

        forbids_active = any(key in NO_ACTIVE_SKILL_PASSIVE_KEYS for key in template.initial_skill_keys)
        eligible_skills = [
            skill
            for skill in catalog.skills
            if _skill_is_eligible(skill, level=level, attributes=attributes)
            and skill.key not in locked_skills
            and (not forbids_active or str(skill.kind or "active").lower() != "active")
        ]
        eligible_skills.sort(
            key=lambda skill: (
                skill.key not in template.initial_skill_keys,
                skill.kind not in set(plan.preferred_skill_kinds),
                context.digest(
                    domain="skills",
                    discriminator={
                        "guest_ordinal": ordinal,
                        "skill_key": skill.key,
                    },
                ),
                skill.key,
            )
        )
        if locked_skills:
            skill_target_count = min(
                int(GUEST.MAX_SKILL_SLOTS),
                max(len(locked_skills), 1 + level // 20),
                len(locked_skills) + len(eligible_skills),
            )
            extra_count = max(0, skill_target_count - len(locked_skills))
            skill_keys = locked_skills + tuple(skill.key for skill in eligible_skills[:extra_count])
        else:
            skill_target_count = min(
                int(GUEST.MAX_SKILL_SLOTS),
                1 + level // 20,
                len(eligible_skills),
            )
            skill_keys = tuple(skill.key for skill in eligible_skills[:skill_target_count])
        if any(key not in skill_by_key and key not in locked_skills for key in skill_keys):
            raise BootstrapAssetPlanningError("bootstrap selected an unknown skill")
        gear_keys = _gear_targets(
            context=context,
            plan=plan,
            catalog=catalog,
            guest_ordinal=ordinal,
            guest_level=level,
            growth_stage=growth_stage,
            config=config,
        )
        naked_level_power = base_powers[index] + level_power

        def _extras_power(g_keys: Sequence[str], s_keys: Sequence[str]) -> int:
            entries = [gear_by_key[key] for key in g_keys if key in gear_by_key]
            return (
                _simulated_guest_arena_power(
                    template,
                    leveled_sim,
                    gear_entries=entries,
                    skill_keys=s_keys,
                )
                - naked_level_power
            )

        trimmed_gear = list(gear_keys)
        trimmed_skills = list(skill_keys)
        extras_power = _extras_power(trimmed_gear, trimmed_skills)
        while extras_power > remaining_level_power and trimmed_gear:
            trimmed_gear.pop()
            extras_power = _extras_power(trimmed_gear, trimmed_skills)
        while extras_power > remaining_level_power and len(trimmed_skills) > len(locked_skills):
            trimmed_skills.pop()
            extras_power = _extras_power(trimmed_gear, trimmed_skills)
        gear_keys = tuple(trimmed_gear)
        skill_keys = tuple(trimmed_skills)
        remaining_level_power = max(0, remaining_level_power - max(0, extras_power))
        created_offset = _history_offset(
            context,
            domain="roster",
            discriminator={"guest_created": ordinal, "template_key": template.key},
            historical_age_days=historical_age_days,
        )
        gear_offsets = tuple(
            _history_offset(
                context,
                domain="gear",
                discriminator={
                    "guest_ordinal": ordinal,
                    "gear_key": gear_key,
                },
                historical_age_days=historical_age_days,
                minimum=created_offset,
            )
            for gear_key in gear_keys
        )
        skill_offsets = tuple(
            _history_offset(
                context,
                domain="skills",
                discriminator={
                    "guest_ordinal": ordinal,
                    "skill_key": skill_key,
                },
                historical_age_days=historical_age_days,
                minimum=created_offset,
            )
            for skill_key in skill_keys
        )
        targets.append(
            BootstrapGuestTarget(
                ordinal=ordinal,
                template_key=template.key,
                level=level,
                investment_tier=tier,
                gear_template_keys=gear_keys,
                skill_keys=skill_keys,
                created_day_offset=created_offset,
                gear_acquired_day_offsets=gear_offsets,
                skill_learned_day_offsets=skill_offsets,
            )
        )
    return tuple(targets)


def _largest_remainder_counts(
    total: int,
    weighted_keys: Sequence[tuple[str, float]],
) -> dict[str, int]:
    if total <= 0 or not weighted_keys:
        return {}
    weight_total = sum(weight for _key, weight in weighted_keys)
    if weight_total <= 0:
        raise BootstrapAssetPlanningError("troop weights must be positive")
    raw = [(key, total * weight / weight_total) for key, weight in weighted_keys]
    result = {key: int(math.floor(value)) for key, value in raw}
    remaining = total - sum(result.values())
    ranked = sorted(raw, key=lambda row: (-(row[1] - math.floor(row[1])), row[0]))
    for key, _value in ranked[:remaining]:
        result[key] += 1
    return {key: count for key, count in result.items() if count > 0}


def _troop_targets(
    *,
    context: RandomContext,
    plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    troop_total: int,
    technology_levels: Mapping[str, int] | None = None,
) -> dict[str, int]:
    if troop_total <= 0:
        return {}
    by_class: dict[str, list[TroopCatalogEntry]] = {}
    for entry in catalog.troops:
        by_class.setdefault(entry.troop_class, []).append(entry)
    weighted_templates: list[tuple[str, float]] = []
    tech_map = dict(technology_levels or {})
    for troop_class, weight in plan.troop_mix:
        if troop_class in VIRTUAL_PLAYER_EXCLUDED_TROOP_KEYS:
            continue
        candidates = by_class.get(troop_class, [])
        if not candidates:
            raise BootstrapAssetPlanningError(f"bootstrap catalog has no troop for class {troop_class!r}")
        if technology_levels is not None:
            unlocked = [
                entry
                for entry in candidates
                if not entry.required_tech_key
                or int(tech_map.get(entry.required_tech_key, 0)) >= int(entry.required_tech_level)
            ]
            if unlocked:
                # 优先选择当前已解锁的最高阶兵种，避免新手出生自带终极兵种
                max_req = max(int(entry.required_tech_level) for entry in unlocked)
                candidates = [entry for entry in unlocked if int(entry.required_tech_level) == max_req]
            else:
                min_req = min(int(entry.required_tech_level) for entry in candidates)
                candidates = [entry for entry in candidates if int(entry.required_tech_level) == min_req]
        ranked = _digest_ranked(
            context,
            domain="troops",
            discriminator=f"class:{troop_class}",
            values=candidates,
            key=lambda entry: entry.key,
        )
        weighted_templates.append((ranked[0].key, float(weight)))
    if not weighted_templates:
        raise BootstrapAssetPlanningError("virtual-player bootstrap troop mix has no allowed troop classes")
    return _largest_remainder_counts(troop_total, weighted_templates)


def _inventory_slot_count(archetype: str, config: Mapping[str, Any]) -> int:
    projection = config.get("projection") or {}
    if not isinstance(projection, Mapping):
        return 0
    configured = projection.get("inventory_template_slots_by_archetype") or {}
    if not isinstance(configured, Mapping):
        return 0
    return max(0, int(configured.get(archetype, 0) or 0))


def _inventory_targets(
    *,
    context: RandomContext,
    archetype: str,
    prestige_band: str,
    growth_stage: int,
    config: Mapping[str, Any],
    catalog: BootstrapCatalog,
    historical_age_days: int,
) -> tuple[BootstrapInventoryTarget, ...]:
    projection = config.get("projection") or {}
    stage_caps = projection.get("inventory_max_rarity_by_stage") or projection.get("gear_max_rarity_by_stage") or {}
    band_stage_caps = (config.get("growth") or {}).get("stage_caps") or {}
    max_rarity = inventory_rarity_cap_for_band(
        prestige_band=prestige_band,
        growth_stage=growth_stage,
        stage_caps=stage_caps,
        band_stage_caps=band_stage_caps,
    )
    # Bootstrap stock stays below the global daily rare-item cap.  Later
    # maintenance actions can supply red, purple and orange items.
    max_rank = min(RARITY_RANK[max_rarity], RARITY_RANK["blue"])
    candidates = tuple(
        entry
        for entry in catalog.inventory
        if entry.tradeable
        and entry.key != "grain"
        and entry.rarity not in VIRTUAL_RARE_COLORS
        and RARITY_RANK.get(entry.rarity, len(RARITY_ORDER)) <= max_rank
    )
    try:
        batch = draw_inventory_batch(
            tuple(
                VirtualAssetCandidate(key=entry.key, kind=entry.effect_type, rarity=entry.rarity, weight=1)
                for entry in candidates
            ),
            archetype=archetype,
            prestige_band=prestige_band,
            growth_stage=growth_stage,
            seed=context.seed(domain="inventory", discriminator={"bootstrap_stock": archetype}),
            requested_quantity=_inventory_slot_count(archetype, config),
            stage_caps=stage_caps,
            band_stage_caps=band_stage_caps,
            color_weights_by_band=projection.get("inventory_color_weights_by_prestige_band") or {},
            rare_colors=(),
        )
    except VirtualAssetError as exc:
        raise BootstrapAssetPlanningError(f"bootstrap inventory selection failed: {exc}") from exc
    targets: list[BootstrapInventoryTarget] = []
    for candidate in batch.candidates:
        key = candidate.key
        quantity = 1 + context.bucket(
            domain="inventory",
            discriminator={"quantity": key},
            bucket_count=3,
        )
        targets.append(
            BootstrapInventoryTarget(
                template_key=key,
                quantity=quantity,
                storage_location="warehouse",
                acquired_day_offset=_history_offset(
                    context,
                    domain="inventory",
                    discriminator={"acquired": key},
                    historical_age_days=historical_age_days,
                ),
            )
        )
    return tuple(targets)


def _resource_targets(
    *,
    context: RandomContext,
    archetype: str,
    config: Mapping[str, Any],
    building_levels: Mapping[str, int],
) -> tuple[int, int]:
    resources = config.get("resources") or {}
    configured = resources.get(archetype) if isinstance(resources, Mapping) else None
    if not isinstance(configured, Sequence) or len(configured) != 2:
        configured = (0.25, 0.55)
    low = max(0.0, min(1.0, float(configured[0])))
    high = max(low, min(1.0, float(configured[1])))
    fill = context.random(
        domain="bootstrap",
        discriminator=f"resources:{archetype}",
    ).uniform(low, high)
    silver_capacity = calculate_building_capacity(
        building_levels[BuildingKeys.SILVER_VAULT],
        is_silver_vault=True,
    )
    grain_capacity = calculate_building_capacity(
        building_levels[BuildingKeys.GRANARY],
        is_silver_vault=False,
    )
    return (
        max(1, min(silver_capacity, int(silver_capacity * fill))),
        max(1, min(grain_capacity, int(grain_capacity * fill))),
    )


def build_bootstrap_asset_targets(
    *,
    context: RandomContext,
    development_plan: BotDevelopmentPlan,
    catalog: BootstrapCatalog,
    config: Mapping[str, Any],
    projection: BotProjectionConfig,
    target_strength: StrengthSummary,
    archetype: str,
    prestige_band: str,
    historical_age_days: int,
) -> BootstrapAssetTargets:
    building_levels, building_offsets = _building_targets(
        context=context,
        plan=development_plan,
        catalog=catalog,
        target_level=int(projection.building_level),
        historical_age_days=historical_age_days,
        prestige_band=str(prestige_band),
    )
    technology_levels, technology_offsets = _technology_targets(
        context=context,
        plan=development_plan,
        catalog=catalog,
        building_level=int(projection.building_level),
        historical_age_days=historical_age_days,
    )
    guests = _guest_targets(
        context=context,
        plan=development_plan,
        catalog=catalog,
        config=config,
        guest_count=int(projection.guest_count),
        max_guest_level=(int(projection.guest_level) if int(projection.guest_count) > 0 else 0),
        target_arena_power=int(target_strength.components.get("arena_lineup_power", 0)),
        growth_stage=max(1, int(projection.building_level)),
        historical_age_days=historical_age_days,
        prestige_band=str(prestige_band),
    )
    troop_counts = _troop_targets(
        context=context,
        plan=development_plan,
        catalog=catalog,
        troop_total=int(projection.troop_count),
        technology_levels=technology_levels,
    )
    inventory = _inventory_targets(
        context=context,
        archetype=str(archetype),
        prestige_band=str(prestige_band),
        growth_stage=max(1, int(projection.building_level)),
        config=config,
        catalog=catalog,
        historical_age_days=historical_age_days,
    )
    inventory_by_key = {entry.key: entry for entry in catalog.inventory}
    inventory_space = sum(inventory_by_key[item.template_key].storage_space * item.quantity for item in inventory)
    if inventory_space > 20_000:
        raise BootstrapAssetPlanningError("bootstrap inventory exceeds the initial storage capacity")
    silver, grain = _resource_targets(
        context=context,
        archetype=str(archetype),
        config=config,
        building_levels=building_levels,
    )
    return BootstrapAssetTargets(
        building_levels=building_levels,
        technology_levels=technology_levels,
        guests=guests,
        retainer_count=VIRTUAL_PLAYER_RETAINER_COUNT,
        troop_counts=troop_counts,
        inventory=inventory,
        silver=silver,
        grain=grain,
        catalog_digest=catalog.digest,
        building_created_day_offsets=building_offsets,
        technology_reached_day_offsets=technology_offsets,
    )


__all__ = [
    "BootstrapAssetPlanningError",
    "GuestSeedAttributes",
    "build_bootstrap_asset_targets",
    "guest_random",
    "guest_seed_attributes",
]
