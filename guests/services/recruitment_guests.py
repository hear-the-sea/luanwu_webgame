from __future__ import annotations

import random
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from django.db import transaction

from core.config import GUEST
from core.exceptions import (
    GameError,
    GuestNotFoundError,
    GuestNotIdleError,
    InvalidAllocationError,
    RecruitmentCandidateStateError,
    WorldUniqueGuestError,
)
from core.utils.db_locks import self_lock_targets

from ..models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, RecruitmentCandidate, RecruitmentRecord
from ..utils.name_generator import generate_random_name
from ..utils.recruitment_variance import apply_recruitment_variance
from . import recruitment_batch as _recruitment_batch
from . import recruitment_finalize_helpers as _recruitment_finalize_helpers
from .custom_guest import CUSTOM_GUEST_TEMPLATE_KEYS
from .recruitment_shared import (
    RETAINERS_PER_CANDIDATE,
    get_candidate_expiration_cutoff,
    invalidate_recruitment_hall_cache,
)
from .training import ensure_auto_training, ensure_auto_training_batch
from .world_unique import (
    claim_recruitable_world_unique_guest_locked,
    claim_replacement_recruitable_world_unique_guest_locked,
    is_recruitable_world_unique_template,
)

if TYPE_CHECKING:
    from gameplay.models import Manor

_build_guest_from_candidate = _recruitment_finalize_helpers.build_guest_from_candidate
_create_recruitment_record = _recruitment_finalize_helpers.create_recruitment_record
_delete_processed_candidates = _recruitment_finalize_helpers.delete_processed_candidates
_ensure_candidate_template_available = _recruitment_finalize_helpers.ensure_candidate_template_available
_ensure_guest_capacity_available = _recruitment_finalize_helpers.ensure_guest_capacity_available
_ensure_retainer_capacity_available = _recruitment_finalize_helpers.ensure_retainer_capacity_available
_increment_retainer_count_locked = _recruitment_finalize_helpers.increment_retainer_count_locked
_load_locked_retainer_candidate = _recruitment_finalize_helpers.load_locked_retainer_candidate
_remaining_guest_capacity = _recruitment_finalize_helpers.remaining_guest_capacity
_partition_non_repeatable_candidates = _recruitment_finalize_helpers.partition_non_repeatable_candidates
_save_guest_objects = _recruitment_finalize_helpers.save_guest_objects
_split_candidates_by_capacity = _recruitment_finalize_helpers.split_candidates_by_capacity
_validate_retainer_candidate_identity = _recruitment_finalize_helpers.validate_retainer_candidate_identity
_preload_templates = _recruitment_batch.preload_templates


def _ensure_training_started_for_guests(guests: list[Guest]) -> None:
    if not guests:
        return
    if len(guests) == 1:
        ensure_auto_training(guests[0])
        return
    ensure_auto_training_batch(guests)


def grant_template_skills(guest: Guest) -> None:
    """为门客授予模板预设技能。"""
    initial_skills = list(guest.template.initial_skills.all())
    if not initial_skills:
        return
    existing_skill_ids = set(guest.guest_skills.values_list("skill_id", flat=True))
    capacity_left = int(GUEST.MAX_SKILL_SLOTS) - len(existing_skill_ids)
    if capacity_left <= 0:
        return

    skills_to_create: list[GuestSkill] = []
    for skill in initial_skills:
        if skill.id in existing_skill_ids:
            continue
        if len(skills_to_create) >= capacity_left:
            break
        skills_to_create.append(
            GuestSkill(
                guest=guest,
                skill=skill,
                source=GuestSkill.Source.TEMPLATE,
            )
        )

    if skills_to_create:
        GuestSkill.objects.bulk_create(skills_to_create)


def build_recruitment_custom_name(template: GuestTemplate, rng: random.Random) -> str:
    """为普通黑/灰门客生成玩家招募时使用的正常姓名。"""
    if template.rarity in (GuestRarity.BLACK, GuestRarity.GRAY) and not template.is_hermit:
        return generate_random_name(rng)
    return ""


def create_guest_from_template(
    *,
    manor: Manor,
    template: GuestTemplate,
    rarity: Optional[str] = None,
    archetype: Optional[str] = None,
    custom_name: str = "",
    rng: Optional[random.Random] = None,
    grant_skills: bool = True,
    save: bool = True,
    allow_world_unique: bool = False,
    assign_fallback_avatar: bool = False,
) -> Guest:
    """按模板创建门客（含属性波动、初始HP与技能）。"""
    if template.key in CUSTOM_GUEST_TEMPLATE_KEYS:
        raise GameError("专属门客只能通过自定义门客卡获得")
    if getattr(template, "is_world_unique", False) and not allow_world_unique:
        if getattr(template, "recruitable", False):
            raise WorldUniqueGuestError(
                message=f"{template.name}为全服唯一门客，请通过聚贤庄招募获取",
            )
        raise WorldUniqueGuestError(
            message=f"{template.name}为全服唯一门客，请通过专属召唤道具（卷轴或信物卡）获得",
        )

    rng = rng or random.Random()
    effective_rarity = rarity or template.rarity
    effective_archetype = archetype or template.archetype

    gender_choice = template.default_gender
    if not gender_choice or gender_choice == "unknown":
        gender_choice = rng.choice(["male", "female"])
    morality_value = template.default_morality or rng.randint(30, 100)

    template_attrs = {
        "force": template.base_attack,
        "intellect": template.base_intellect,
        "defense": template.base_defense,
        "agility": template.base_agility,
        "luck": template.base_luck,
    }
    varied_attrs = apply_recruitment_variance(
        template_attrs,
        rarity=effective_rarity,
        archetype=effective_archetype,
        rng=rng,
    )

    avatar_asset_key = ""
    if assign_fallback_avatar:
        from guests.avatar import prepare_guest_avatar_asset, uses_instance_avatar_generation

        should_assign_avatar = not template.avatar or uses_instance_avatar_generation(template.key)
        if should_assign_avatar:
            avatar_asset_key = prepare_guest_avatar_asset(
                archetype=effective_archetype,
                gender=gender_choice,
                rng=rng,
                template_key=template.key,
            )

    initial_hp = max(
        int(GUEST.MIN_HP_FLOOR),
        template.base_hp + varied_attrs["defense"] * int(GUEST.DEFENSE_TO_HP_MULTIPLIER),
    )

    guest = Guest(
        manor=manor,
        template=template,
        custom_name=custom_name,
        avatar_asset_key=avatar_asset_key,
        force=varied_attrs["force"],
        intellect=varied_attrs["intellect"],
        defense_stat=varied_attrs["defense"],
        agility=varied_attrs["agility"],
        luck=varied_attrs["luck"],
        initial_force=varied_attrs["force"],
        initial_intellect=varied_attrs["intellect"],
        initial_defense=varied_attrs["defense"],
        initial_agility=varied_attrs["agility"],
        loyalty=60,
        gender=gender_choice,
        morality=morality_value,
        current_hp=initial_hp,
    )

    if save:
        guest.save()
        if grant_skills:
            grant_template_skills(guest)

    return guest


def _prepare_guest_objects(
    candidates: List[RecruitmentCandidate],
    template_map: Dict[int, GuestTemplate],
    manor: Manor,
    rng: random.Random,
) -> tuple[List[Guest], List[GuestTemplate], List[int]]:
    return _recruitment_batch.prepare_guest_objects(
        candidates,
        template_map,
        manor,
        rng,
        create_guest_func=create_guest_from_template,
    )


def _resolve_bulk_finalize_request(candidates: List[RecruitmentCandidate]) -> tuple[int, list[int]]:
    raw_manor_id = getattr(candidates[0], "manor_id", None)
    if raw_manor_id is None or isinstance(raw_manor_id, bool):
        raise AssertionError(f"invalid recruitment candidate manor id: {raw_manor_id!r}")
    try:
        manor_id = int(raw_manor_id)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid recruitment candidate manor id: {raw_manor_id!r}") from exc
    if manor_id <= 0:
        raise AssertionError(f"invalid recruitment candidate manor id: {raw_manor_id!r}")

    requested_ids: list[int] = []
    seen_candidate_ids: set[int] = set()
    for candidate in candidates:
        raw_candidate_id = getattr(candidate, "id", None)
        raw_candidate_manor_id = getattr(candidate, "manor_id", None)
        if raw_candidate_id is None or isinstance(raw_candidate_id, bool):
            raise AssertionError(f"invalid recruitment candidate id: {raw_candidate_id!r}")
        if raw_candidate_manor_id is None or isinstance(raw_candidate_manor_id, bool):
            raise AssertionError(f"invalid recruitment candidate manor id: {raw_candidate_manor_id!r}")
        try:
            candidate_id = int(raw_candidate_id)
            candidate_manor_id = int(raw_candidate_manor_id)
        except (TypeError, ValueError) as exc:
            raise AssertionError(
                f"invalid recruitment candidate identity: id={raw_candidate_id!r} manor_id={raw_candidate_manor_id!r}"
            ) from exc
        if candidate_id <= 0 or candidate_manor_id <= 0:
            raise AssertionError(
                f"invalid recruitment candidate identity: id={raw_candidate_id!r} manor_id={raw_candidate_manor_id!r}"
            )
        if candidate_manor_id != manor_id:
            raise AssertionError(f"mixed recruitment candidate manor ids: {candidate_manor_id!r} != {manor_id!r}")
        if candidate_id in seen_candidate_ids:
            continue
        requested_ids.append(candidate_id)
        seen_candidate_ids.add(candidate_id)

    return manor_id, requested_ids


def _claim_unique_candidate_locked(
    *,
    manor: Manor,
    candidate: RecruitmentCandidate,
    rng: random.Random,
    owned_template_ids: set[int],
    grant_skills: bool = True,
    had_lock_contention_out: list[bool] | None = None,
) -> tuple[Guest, GuestTemplate] | None:
    """为唯一门客候补执行原子占坑；被抢先接走时静默改招另一位在野同品级名将，0 在野返回 None。"""
    template = candidate.template
    use_custom_name = _recruitment_batch.should_use_candidate_custom_name(candidate, template)
    guest = claim_recruitable_world_unique_guest_locked(
        manor,
        template,
        rarity=candidate.rarity,
        archetype=candidate.archetype,
        custom_name=candidate.display_name if use_custom_name else "",
        rng=rng,
        grant_skills=grant_skills,
        assign_fallback_avatar=True,
    )
    if guest is not None:
        return guest, template

    return claim_replacement_recruitable_world_unique_guest_locked(
        manor,
        rarity=candidate.rarity,
        excluded_template_ids=owned_template_ids | {int(template.id)},
        rng=rng,
        grant_skills=grant_skills,
        assign_fallback_avatar=True,
        min_blocking_template_id=int(template.id),
        had_lock_contention_out=had_lock_contention_out,
    )


@transaction.atomic
def finalize_candidate(candidate: RecruitmentCandidate) -> Guest:
    """确认招募候选门客，将其转为正式门客。"""
    from gameplay.models import Manor

    candidate_id, manor_id = _validate_retainer_candidate_identity(candidate)
    manor = Manor.objects.select_for_update().get(pk=manor_id)
    locked_candidate = (
        RecruitmentCandidate.objects.select_for_update(of=self_lock_targets())
        .select_related("template", "pool")
        .filter(pk=candidate_id, manor_id=manor_id)
        .first()
    )
    if locked_candidate is None:
        raise RecruitmentCandidateStateError()
    if locked_candidate.created_at <= get_candidate_expiration_cutoff():
        raise RecruitmentCandidateStateError(message="该候选门客已超过24小时保留期限，已自动离开")

    _ensure_candidate_template_available(manor, locked_candidate)
    _ensure_guest_capacity_available(manor)
    rng = random.Random()
    if is_recruitable_world_unique_template(locked_candidate.template):
        owned_template_ids = _recruitment_finalize_helpers._get_owned_template_ids_for_finalization(manor)
        contention_flags: list[bool] = []
        claimed = _claim_unique_candidate_locked(
            manor=manor,
            candidate=locked_candidate,
            rng=rng,
            owned_template_ids=owned_template_ids,
            grant_skills=True,
            had_lock_contention_out=contention_flags,
        )
        if claimed is None:
            if contention_flags:
                raise WorldUniqueGuestError(message="全服唯一门客当前正被其他庄园争夺，请稍后重试")
            raise WorldUniqueGuestError(message="当前暂无在野的同品级全服唯一门客，请刷新或放弃该候选")
        guest, _actual_template = claimed
    else:
        guest = _build_guest_from_candidate(
            candidate=locked_candidate,
            manor=manor,
            rng=rng,
            create_guest_func=create_guest_from_template,
            should_use_candidate_custom_name=_recruitment_batch.should_use_candidate_custom_name,
        )
    _create_recruitment_record(
        recruitment_record_model=RecruitmentRecord,
        manor=manor,
        candidate=locked_candidate,
        guest=guest,
    )
    _ensure_training_started_for_guests([guest])
    locked_candidate.delete()
    invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    return guest


@transaction.atomic
def bulk_finalize_candidates(
    candidates: List[RecruitmentCandidate],
) -> Tuple[List[Guest], List[RecruitmentCandidate]]:
    """批量确认招募候选门客，将其转为正式门客。"""
    if not candidates:
        return [], []

    from gameplay.models import Manor

    manor_id, requested_ids = _resolve_bulk_finalize_request(candidates)
    manor = Manor.objects.select_for_update().get(pk=manor_id)

    locked_candidates_map = {
        candidate.id: candidate
        for candidate in RecruitmentCandidate.objects.select_for_update(of=self_lock_targets())
        .select_related("template", "pool")
        .filter(manor_id=manor.id, id__in=requested_ids)
        .order_by("id")
    }
    locked_candidates = [
        locked_candidates_map[candidate_id] for candidate_id in requested_ids if candidate_id in locked_candidates_map
    ]
    cutoff = get_candidate_expiration_cutoff()
    stale_candidates: list[RecruitmentCandidate] = []
    seen_stale_candidate_ids: set[int | None] = set()
    for candidate in candidates:
        candidate_id = getattr(candidate, "id", None)
        if candidate_id in locked_candidates_map or candidate_id in seen_stale_candidate_ids:
            continue
        setattr(candidate, "_failure_reason", "stale")
        stale_candidates.append(candidate)
        seen_stale_candidate_ids.add(candidate_id)
    if not locked_candidates:
        if not stale_candidates:
            for candidate in candidates:
                setattr(candidate, "_failure_reason", "stale")
        return [], stale_candidates or candidates

    expired_candidates: list[RecruitmentCandidate] = []
    active_locked_candidates: list[RecruitmentCandidate] = []
    for candidate in locked_candidates:
        if candidate.created_at <= cutoff:
            setattr(candidate, "_failure_reason", "expired")
            expired_candidates.append(candidate)
        else:
            active_locked_candidates.append(candidate)
    if expired_candidates:
        _delete_processed_candidates(
            recruitment_candidate_model=RecruitmentCandidate,
            candidate_ids_to_delete=[candidate.id for candidate in expired_candidates],
        )
        invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    if not active_locked_candidates:
        return [], stale_candidates + expired_candidates

    eligible_candidates, uniqueness_failed = _partition_non_repeatable_candidates(manor, active_locked_candidates)
    for candidate in uniqueness_failed:
        if not getattr(candidate, "_failure_reason", None):
            setattr(candidate, "_failure_reason", "already_owned")

    available_slots = _remaining_guest_capacity(manor)
    if available_slots <= 0:
        for candidate in eligible_candidates:
            setattr(candidate, "_failure_reason", "capacity_full")
        return [], stale_candidates + expired_candidates + uniqueness_failed + eligible_candidates

    rng = random.Random()
    unique_candidates = [
        candidate for candidate in eligible_candidates if is_recruitable_world_unique_template(candidate.template)
    ]
    normal_candidates = [
        candidate for candidate in eligible_candidates if not is_recruitable_world_unique_template(candidate.template)
    ]

    created_unique_guests: list[Guest] = []
    unique_record_pairs: list[tuple[RecruitmentCandidate, Guest]] = []
    candidate_ids_to_delete: list[int] = []
    world_unique_failed: list[RecruitmentCandidate] = []
    unique_capacity_failed: list[RecruitmentCandidate] = []
    remaining_slots = available_slots

    if unique_candidates:
        owned_template_ids = _recruitment_finalize_helpers._get_owned_template_ids_for_finalization(manor)
        # 两阶段占坑避免 AB-BA 死锁：
        # 阶段 1 严格按 template_id 升序仅尝试主候选原子占坑；
        # 阶段 2 再对撞车候选调用替补占坑（仅对高于阶段 1 最大已锁 ID 的模板阻塞重探），
        # 若因锁序约束跳过则保留候补不删除，避免高并发误删玩家橙色候补。
        ordered_unique_candidates = sorted(unique_candidates, key=lambda item: (int(item.template_id), int(item.id)))
        collided_candidates: list[RecruitmentCandidate] = []
        max_locked_template_id = 0

        for candidate in ordered_unique_candidates:
            if remaining_slots <= 0:
                setattr(candidate, "_failure_reason", "capacity_full")
                unique_capacity_failed.append(candidate)
                continue
            template = candidate.template
            max_locked_template_id = max(max_locked_template_id, int(template.id))
            use_custom_name = _recruitment_batch.should_use_candidate_custom_name(candidate, template)
            guest = claim_recruitable_world_unique_guest_locked(
                manor,
                template,
                rarity=candidate.rarity,
                archetype=candidate.archetype,
                custom_name=candidate.display_name if use_custom_name else "",
                rng=rng,
                grant_skills=True,
                assign_fallback_avatar=True,
            )
            if guest is None:
                collided_candidates.append(candidate)
                continue
            created_unique_guests.append(guest)
            unique_record_pairs.append((candidate, guest))
            candidate_ids_to_delete.append(candidate.id)
            owned_template_ids.add(int(template.id))
            remaining_slots -= 1

        for candidate in collided_candidates:
            if remaining_slots <= 0:
                setattr(candidate, "_failure_reason", "capacity_full")
                unique_capacity_failed.append(candidate)
                continue
            contention_flags: list[bool] = []
            locked_ids: list[int] = []
            claimed = claim_replacement_recruitable_world_unique_guest_locked(
                manor,
                rarity=candidate.rarity,
                excluded_template_ids=owned_template_ids | {int(candidate.template_id)},
                rng=rng,
                grant_skills=True,
                assign_fallback_avatar=True,
                min_blocking_template_id=max_locked_template_id or None,
                had_lock_contention_out=contention_flags,
                locked_template_ids_out=locked_ids,
            )
            if locked_ids:
                max_locked_template_id = max(max_locked_template_id, max(locked_ids))
            if claimed is None:
                if contention_flags:
                    # 存在并发锁竞争，未确认全服 0 在野；保留候补以便玩家稍后重试。
                    setattr(candidate, "_failure_reason", "world_unique_busy")
                    world_unique_failed.append(candidate)
                    continue
                # 全服 0 在野时直接清理已失效候补，不做额外补偿。
                setattr(candidate, "_failure_reason", "world_unique_unavailable")
                world_unique_failed.append(candidate)
                candidate_ids_to_delete.append(candidate.id)
                continue
            guest, actual_template = claimed
            max_locked_template_id = max(max_locked_template_id, int(actual_template.id))
            created_unique_guests.append(guest)
            unique_record_pairs.append((candidate, guest))
            candidate_ids_to_delete.append(candidate.id)
            owned_template_ids.add(int(actual_template.id))
            remaining_slots -= 1

    to_process, normal_capacity_failed = _split_candidates_by_capacity(
        normal_candidates,
        available_slots=remaining_slots,
    )
    for candidate in normal_capacity_failed:
        setattr(candidate, "_failure_reason", "capacity_full")
    failed = (
        stale_candidates
        + expired_candidates
        + uniqueness_failed
        + world_unique_failed
        + unique_capacity_failed
        + normal_capacity_failed
    )

    created_normal_guests: list[Guest] = []
    if to_process:
        template_ids = {candidate.template_id for candidate in to_process}
        template_map = _preload_templates(template_ids)

        guests_to_create, templates_for_guests, normal_candidate_ids = _prepare_guest_objects(
            to_process, template_map, manor, rng
        )
        created_normal_guests = _save_guest_objects(guests_to_create)
        candidate_ids_to_delete.extend(normal_candidate_ids)

        all_skills_to_create = _recruitment_batch.build_template_skill_rows(
            created_guests=created_normal_guests,
            templates_for_guests=templates_for_guests,
            max_guest_skill_slots=int(GUEST.MAX_SKILL_SLOTS),
        )
        if all_skills_to_create:
            GuestSkill.objects.bulk_create(all_skills_to_create)

    records_to_create = [
        RecruitmentRecord(
            manor=manor,
            pool=candidate.pool,
            guest=guest,
            rarity=guest.rarity,
        )
        for candidate, guest in unique_record_pairs
    ]
    if to_process:
        records_to_create.extend(
            _recruitment_batch.build_recruitment_records(
                manor=manor,
                candidates=to_process,
                created_guests=created_normal_guests,
            )
        )
    if records_to_create:
        RecruitmentRecord.objects.bulk_create(records_to_create)

    created_guests = created_unique_guests + created_normal_guests
    if created_guests:
        _ensure_training_started_for_guests(created_guests)
    _delete_processed_candidates(
        recruitment_candidate_model=RecruitmentCandidate,
        candidate_ids_to_delete=candidate_ids_to_delete,
    )
    invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    return created_guests, failed


@transaction.atomic
def discard_candidates(candidates: List[RecruitmentCandidate]) -> int:
    """批量放弃候选门客。"""
    if not candidates:
        return 0

    from gameplay.models import Manor

    manor_id, requested_ids = _resolve_bulk_finalize_request(candidates)
    # 与招募结算/转正式门客/收为家丁保持统一的 Manor -> RecruitmentCandidate 锁序。
    Manor.objects.select_for_update().get(pk=manor_id)
    locked_candidates = list(
        RecruitmentCandidate.objects.select_for_update().filter(manor_id=manor_id, id__in=requested_ids).order_by("id")
    )
    if not locked_candidates:
        return 0

    candidate_ids = [candidate.id for candidate in locked_candidates]
    RecruitmentCandidate.objects.filter(id__in=candidate_ids).delete()
    invalidate_recruitment_hall_cache(manor_id)
    return len(candidate_ids)


def retain_candidates(candidates: List[RecruitmentCandidate]) -> tuple[int, str | None, int]:
    """批量将候选门客转为家丁，自动跳过并清理过期候补，返回 (转化候选数, 错误提示, 实得家丁数)。"""
    if not candidates:
        return 0, None, 0

    # 先校验候选身份是否属于同一庄园；如跨庄园或存在无效对象则退回逐条路径保持一致语义。
    validated_identities: list[tuple[int, int] | None] = []
    manor_ids: set[int] = set()
    for candidate in candidates:
        try:
            identity = _validate_retainer_candidate_identity(candidate)
        except GameError:
            validated_identities.append(None)
            break
        validated_identities.append(identity)
        manor_ids.add(identity[1])

    if len(manor_ids) == 1 and all(item is not None for item in validated_identities):
        from gameplay.models import Manor

        manor_id = next(iter(manor_ids))
        requested_ids = [item[0] for item in validated_identities if item is not None]
        retained = 0
        gained_retainers = 0
        error_message: str | None = None
        converted_ids: list[int] = []
        expired_ids: list[int] = []
        seen_expired: set[int] = set()

        with transaction.atomic():
            manor = Manor.objects.select_for_update().get(pk=manor_id)
            cutoff = get_candidate_expiration_cutoff()
            locked_candidates_by_id = {
                candidate.id: candidate
                for candidate in RecruitmentCandidate.objects.select_for_update()
                .filter(manor_id=manor_id, id__in=requested_ids)
                .order_by("id")
            }
            seen_converted: set[int] = set()
            for candidate_id in requested_ids:
                locked_candidate = locked_candidates_by_id.get(candidate_id)
                if locked_candidate is None or candidate_id in seen_converted:
                    error_message = str(RecruitmentCandidateStateError())
                    break
                if locked_candidate.created_at <= cutoff:
                    if candidate_id not in seen_expired:
                        expired_ids.append(candidate_id)
                        seen_expired.add(candidate_id)
                    continue
                try:
                    remaining = _ensure_retainer_capacity_available(manor)
                except GameError as exc:
                    error_message = str(exc)
                    break
                delta = min(int(RETAINERS_PER_CANDIDATE), remaining)
                manor.retainer_count += delta
                gained_retainers += delta
                retained += 1
                converted_ids.append(candidate_id)
                seen_converted.add(candidate_id)

            if expired_ids:
                expired_notice = (
                    "部分候选门客已超过24小时保留期限，已自动离开"
                    if retained > 0
                    else "所选候选门客已超过24小时保留期限，已自动离开"
                )
                error_message = f"{error_message.rstrip('。；')}；{expired_notice}" if error_message else expired_notice

            if converted_ids:
                manor.save(update_fields=["retainer_count"])
            ids_to_delete = converted_ids + expired_ids
            if ids_to_delete:
                RecruitmentCandidate.objects.filter(id__in=ids_to_delete).delete()
                invalidate_recruitment_hall_cache(manor_id)

        return retained, error_message, gained_retainers

    retained = 0
    gained_retainers = 0
    error_message = None
    for candidate in candidates:
        try:
            gained_retainers += convert_candidate_to_retainer(candidate)
            retained += 1
        except GameError as exc:
            error_message = str(exc)
            break
    return retained, error_message, gained_retainers


@transaction.atomic
def convert_candidate_to_retainer(candidate: RecruitmentCandidate) -> int:
    """将候选门客转为家丁（1 名候选对应 RETAINERS_PER_CANDIDATE 名家丁；不足时直接补满上限、溢出作废）。"""
    candidate_id, manor_id = _validate_retainer_candidate_identity(candidate)

    from gameplay.models import Manor

    manor = Manor.objects.select_for_update().get(pk=manor_id)
    locked_candidate = _load_locked_retainer_candidate(
        recruitment_candidate_model=RecruitmentCandidate,
        candidate_id=candidate_id,
        manor_id=manor_id,
    )
    if locked_candidate is None:
        raise RecruitmentCandidateStateError()
    if locked_candidate.created_at <= get_candidate_expiration_cutoff():
        raise RecruitmentCandidateStateError(message="该候选门客已超过24小时保留期限，已自动离开")

    _ensure_retainer_capacity_available(manor)
    gained = _increment_retainer_count_locked(manor, retainers_to_add=RETAINERS_PER_CANDIDATE)
    locked_candidate.delete()
    invalidate_recruitment_hall_cache(getattr(manor, "id", None))
    return gained


def allocate_attribute_points(guest: Guest, attribute: str, points: int) -> Guest:
    """为门客分配属性点到指定属性。"""
    if not getattr(guest, "pk", None):
        raise GuestNotFoundError()

    with transaction.atomic():
        locked_guest = (
            Guest.objects.select_for_update(of=self_lock_targets())
            .select_related("template")
            .filter(pk=guest.pk)
            .first()
        )
        if not locked_guest:
            raise GuestNotFoundError()
        if locked_guest.status != GuestStatus.IDLE:
            raise GuestNotIdleError(locked_guest)
        if points <= 0:
            raise InvalidAllocationError("zero_points")
        if locked_guest.attribute_points < points:
            raise InvalidAllocationError("insufficient")

        attr_map = {
            "force": "force",
            "intellect": "intellect",
            "defense": "defense_stat",
            "agility": "agility",
        }
        allocated_map = {
            "force": "allocated_force",
            "intellect": "allocated_intellect",
            "defense": "allocated_defense",
            "agility": "allocated_agility",
        }

        target = attr_map.get(attribute)
        allocated_field = allocated_map.get(attribute)
        if not target or not allocated_field:
            raise InvalidAllocationError("unknown_attribute")

        max_attribute_value = 9999
        current_value = getattr(locked_guest, target)
        if current_value + points > max_attribute_value:
            raise InvalidAllocationError("attribute_overflow")

        locked_guest.attribute_points -= points
        updated_fields = ["attribute_points"]

        setattr(locked_guest, target, getattr(locked_guest, target) + points)
        updated_fields.append(target)

        setattr(locked_guest, allocated_field, getattr(locked_guest, allocated_field) + points)
        updated_fields.append(allocated_field)

        if attribute == "defense" and int(locked_guest.current_hp) > 0:
            # 与自动加点口径一致：按体魄血量增量同步抬升 current_hp，避免满血门客加体魄后变残血
            hp_gain = points * int(GUEST.DEFENSE_TO_HP_MULTIPLIER)
            locked_guest.current_hp = min(int(locked_guest.max_hp), int(locked_guest.current_hp) + hp_gain)
            updated_fields.append("current_hp")

        locked_guest.save(update_fields=list(dict.fromkeys(updated_fields)))
    return locked_guest


__all__ = [
    "_prepare_guest_objects",
    "allocate_attribute_points",
    "bulk_finalize_candidates",
    "convert_candidate_to_retainer",
    "build_recruitment_custom_name",
    "create_guest_from_template",
    "discard_candidates",
    "finalize_candidate",
    "grant_template_skills",
    "retain_candidates",
]
