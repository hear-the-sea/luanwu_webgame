from __future__ import annotations

import random
from typing import TYPE_CHECKING, Callable, TypedDict

from django.db import connections, transaction

from ..models import GuestRarity, GuestTemplate, RecruitmentCandidate, RecruitmentPity
from ..utils.recruitment_utils import can_recruit_orange_with_prestige, entry_rarity
from .recruitment_pity import apply_candidate_pity
from .template_identity import get_non_repeatable_family_template_ids_by_id

if TYPE_CHECKING:
    from gameplay.models import Manor

    from ..models import RecruitmentPool, RecruitmentPoolEntry

ChooseTemplateFunc = Callable[..., GuestTemplate]
GenerateNameFunc = Callable[[random.Random], str]


class CandidateGenerationContext(TypedDict):
    pool_entries: list[RecruitmentPoolEntry]
    rng: random.Random
    templates_by_rarity: dict[str, list[GuestTemplate]]
    hermit_templates: list[GuestTemplate]
    resolved_draw_count: int
    excluded_ids: set[int]
    soft_excluded_ids: set[int]
    manor_prestige: int


def _normalize_rng_seed(seed: int | None) -> int | None:
    if seed is None:
        return None
    if isinstance(seed, bool):
        raise AssertionError(f"invalid recruitment seed: {seed!r}")
    try:
        normalized_seed = int(seed)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid recruitment seed: {seed!r}") from exc
    if normalized_seed <= 0:
        raise AssertionError(f"invalid recruitment seed: {seed!r}")
    return normalized_seed


def resolve_candidate_draw_count(*, pool: RecruitmentPool, manor: Manor, total_draw_count: int | None) -> int:
    resolved_draw_count = total_draw_count
    if resolved_draw_count is None:
        resolved_draw_count = pool.draw_count + manor.tavern_recruitment_bonus
    try:
        normalized_draw_count = int(resolved_draw_count)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid recruitment draw count: {resolved_draw_count!r}") from exc
    if normalized_draw_count <= 0:
        raise AssertionError(f"invalid recruitment draw count: {resolved_draw_count!r}")
    return normalized_draw_count


def build_candidate_display_name(
    template: GuestTemplate,
    rng: random.Random,
    *,
    generate_random_name: GenerateNameFunc,
) -> str:
    if template.rarity in (GuestRarity.BLACK, GuestRarity.GRAY) and not template.is_hermit:
        return generate_random_name(rng)
    return template.name


def should_reveal_candidate_rarity(template: GuestTemplate) -> bool:
    return template.rarity in (GuestRarity.RED, GuestRarity.GRAY)


def should_exclude_candidate_template(template: GuestTemplate, *, non_repeatable_rarities: frozenset[str]) -> bool:
    return template.rarity in non_repeatable_rarities or (template.rarity == GuestRarity.BLACK and template.is_hermit)


def build_candidate_batch(
    *,
    manor: Manor,
    pool: RecruitmentPool,
    pool_entries: list[RecruitmentPoolEntry],
    resolved_draw_count: int,
    excluded_ids: set[int],
    rng: random.Random,
    choose_template_from_entries: ChooseTemplateFunc,
    templates_by_rarity: dict[str, list[GuestTemplate]],
    hermit_templates: list[GuestTemplate],
    generate_random_name: GenerateNameFunc,
    non_repeatable_rarities: frozenset[str],
    pity: RecruitmentPity | None = None,
    soft_excluded_ids: set[int] | None = None,
    prestige: int | None = None,
) -> list[RecruitmentCandidate]:
    candidates_to_create: list[RecruitmentCandidate] = []
    resolved_prestige = int(getattr(manor, "prestige", 0) or 0) if prestige is None else int(prestige)
    allow_orange = can_recruit_orange_with_prestige(resolved_prestige)
    effective_pool_entries = (
        pool_entries if allow_orange else [entry for entry in pool_entries if entry_rarity(entry) != GuestRarity.ORANGE]
    )
    effective_templates_by_rarity = (
        templates_by_rarity
        if allow_orange
        else {
            rarity: ([] if rarity == GuestRarity.ORANGE else list(items))
            for rarity, items in templates_by_rarity.items()
        }
    )
    template_ids = {entry.template_id for entry in effective_pool_entries if entry.template_id}
    template_ids.update(template.id for templates in effective_templates_by_rarity.values() for template in templates)
    template_ids.update(template.id for template in hermit_templates)
    template_families = get_non_repeatable_family_template_ids_by_id(template_ids)
    for _ in range(resolved_draw_count):
        template = choose_template_from_entries(
            effective_pool_entries,
            rng=rng,
            excluded_ids=excluded_ids,
            templates_by_rarity=effective_templates_by_rarity,
            hermit_templates=hermit_templates,
            soft_excluded_ids=soft_excluded_ids,
            prestige=resolved_prestige,
        )
        pity_rarity = ""
        if pity is not None:
            template, pity_rarity = apply_candidate_pity(
                template,
                pity=pity,
                templates_by_rarity=effective_templates_by_rarity,
                excluded_ids=excluded_ids,
                rng=rng,
            )
        candidates_to_create.append(
            RecruitmentCandidate(
                manor=manor,
                pool=pool,
                template=template,
                display_name=build_candidate_display_name(
                    template,
                    rng,
                    generate_random_name=generate_random_name,
                ),
                rarity=template.rarity,
                archetype=template.archetype,
                rarity_revealed=should_reveal_candidate_rarity(template),
                pity_rarity=pity_rarity,
            )
        )
        if should_exclude_candidate_template(template, non_repeatable_rarities=non_repeatable_rarities):
            excluded_ids.add(template.id)
            excluded_ids.update(template_families.get(template.id, set()))
    return candidates_to_create


def load_candidate_generation_context(
    *,
    manor: Manor,
    pool: RecruitmentPool,
    seed: int | None,
    total_draw_count: int | None,
    get_recruitable_templates_by_rarity: Callable[..., dict[str, list[GuestTemplate]]],
    get_hermit_templates: Callable[[], list[GuestTemplate]],
    get_excluded_template_ids: Callable[[Manor], set[int]],
    include_world_unique: bool = False,
    get_soft_excluded_template_ids: Callable[..., set[int]] | None = None,
) -> CandidateGenerationContext:
    manor_prestige = int(getattr(manor, "prestige", 0) or 0)
    allow_orange = can_recruit_orange_with_prestige(manor_prestige)
    if include_world_unique:
        templates_by_rarity = get_recruitable_templates_by_rarity(include_world_unique=True)
    else:
        templates_by_rarity = get_recruitable_templates_by_rarity()
    if not allow_orange and GuestRarity.ORANGE in templates_by_rarity:
        templates_by_rarity = {
            rarity: ([] if rarity == GuestRarity.ORANGE else list(items))
            for rarity, items in templates_by_rarity.items()
        }
    soft_excluded_ids = (
        get_soft_excluded_template_ids(exclude_manor_id=getattr(manor, "pk", None))
        if get_soft_excluded_template_ids is not None
        else set()
    )
    pool_entries = list(pool.entries.select_related("template"))
    if not allow_orange:
        pool_entries = [entry for entry in pool_entries if entry_rarity(entry) != GuestRarity.ORANGE]
    return {
        "pool_entries": pool_entries,
        "rng": random.Random(_normalize_rng_seed(seed)),
        "templates_by_rarity": templates_by_rarity,
        "hermit_templates": get_hermit_templates(),
        "resolved_draw_count": resolve_candidate_draw_count(pool=pool, manor=manor, total_draw_count=total_draw_count),
        "excluded_ids": get_excluded_template_ids(manor),
        "soft_excluded_ids": soft_excluded_ids,
        "manor_prestige": manor_prestige,
    }


@transaction.atomic
def persist_candidate_batch(
    *,
    recruitment_candidate_model: type[RecruitmentCandidate],
    manor: Manor,
    candidates_to_create: list[RecruitmentCandidate],
    invalidate_cache: Callable[[int | None], None],
) -> list[RecruitmentCandidate]:
    if not candidates_to_create:
        invalidate_cache(getattr(manor, "id", None))
        return []

    connection = connections[recruitment_candidate_model.objects.db]
    can_return_bulk_rows = bool(getattr(connection.features, "can_return_rows_from_bulk_insert", False))

    if can_return_bulk_rows:
        candidates = recruitment_candidate_model.objects.bulk_create(candidates_to_create)
    else:
        candidates = []
        for candidate in candidates_to_create:
            candidate.save(force_insert=True)
            candidates.append(candidate)
    invalidate_cache(getattr(manor, "id", None))
    return candidates
