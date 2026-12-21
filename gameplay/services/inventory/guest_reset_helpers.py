from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from random import Random

from django.db import IntegrityError, transaction

from core.exceptions import (
    GameError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestNotIdleError,
    GuestOwnershipError,
    InsufficientStockError,
    ItemNotFoundError,
)
from gameplay.models import InventoryItem, ItemTemplate, Manor
from guests.avatar import prepare_guest_avatar_asset, uses_instance_avatar_generation
from guests.constants import RARITY_CONVERSION_TEMPLATE_KEY_PREFIX
from guests.growth_rules import get_rarity_base_attribute_profile
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.rarity import GUEST_RARITY_ORDER

from .core import add_item_to_inventory_locked, validate_inventory_item_group

logger = logging.getLogger(__name__)

GUEST_RESET_UPDATE_FIELDS = [
    "level",
    "experience",
    "force",
    "intellect",
    "defense_stat",
    "agility",
    "luck",
    "attribute_points",
    "attack_bonus",
    "defense_bonus",
    "hp_bonus",
    "troop_capacity_bonus",
    "gear_set_bonus",
    "training_target_level",
    "training_complete_at",
    "training_remaining_seconds",
    "status",
    "initial_force",
    "initial_intellect",
    "initial_defense",
    "initial_agility",
    "xisuidan_used",
    "allocated_force",
    "allocated_intellect",
    "allocated_defense",
    "allocated_agility",
    "avatar_override_key",
    "avatar_asset_key",
    "original_avatar_asset_key",
    "use_original_avatar",
    "super_disguise_applied",
]


@dataclass(frozen=True)
class GuestResetPreparation:
    guest_name: str
    old_level: int
    old_rarity_display: str
    unequipped_count: int
    skills_cleared: int


def validate_guest_item_use(
    manor: Manor,
    item: InventoryItem,
    guest_id: int,
    action: str,
    *,
    allowed_statuses: Collection[str] | None = None,
    binding_mode: str | None = None,
) -> tuple[InventoryItem, Guest]:
    """Validate guest-target item usage prerequisites and lock related rows."""
    if not item.pk:
        raise ItemNotFoundError()

    from core.utils.db_locks import self_lock_targets

    lock_targets = self_lock_targets()
    locked_item = (
        InventoryItem.objects.select_for_update(of=lock_targets)
        .select_related("template", "manor")
        .filter(
            pk=item.pk,
            manor=manor,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )
    if not locked_item:
        raise GuestItemOwnershipError()

    payload = locked_item.template.effect_payload
    if not isinstance(payload, dict) or payload.get("action") != action:
        raise GuestItemConfigurationError("物品类型错误")

    if locked_item.quantity <= 0:
        raise InsufficientStockError(locked_item.template.name, 1, locked_item.quantity)

    validate_inventory_item_group(locked_item, 1, binding_mode)
    setattr(
        locked_item,
        "_use_source_is_bound",
        binding_mode == "bound" if binding_mode is not None else locked_item.bound_quantity > 0,
    )

    guest = (
        Guest.objects.select_for_update(of=lock_targets)
        .select_related("template")
        .filter(id=guest_id, manor=manor)
        .first()
    )
    if not guest:
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")
    eligible_statuses = set(allowed_statuses) if allowed_statuses is not None else {GuestStatus.IDLE}
    if guest.status not in eligible_statuses:
        raise GuestNotIdleError(guest, message=f"{guest.display_name} 当前非空闲状态，无法执行该操作")

    return locked_item, guest


def detach_guest_gears_for_reset(guest: Guest, *, action_label: str, manor: Manor | None = None) -> int:
    """Best-effort detach all equipped gears for guest reset-like flows."""
    from guests.services.equipment import unequip_guest_item

    restore_manor = manor or guest.manor
    gear_items = list(guest.gear_items.select_related("template"))
    unequipped_count = 0

    for gear in gear_items:
        try:
            unequip_guest_item(gear, guest)
            unequipped_count += 1
            continue
        except GameError as exc:
            logger.warning(
                "门客%s时常规卸装失败，改为强制卸下: guest_id=%s, gear_id=%s, error=%s",
                action_label,
                guest.pk,
                gear.pk,
                exc,
            )
        updated = guest.gear_items.filter(pk=gear.pk, guest_id=guest.pk).update(guest=None)
        if updated:
            if restore_gear_to_warehouse(restore_manor, gear.template.key, is_bound=gear.is_bound):
                gear.inventory_backed = True
                gear.save(update_fields=["inventory_backed"])
            unequipped_count += 1
        else:
            logger.warning(
                "门客%s时强制卸装未命中: guest_id=%s, gear_id=%s",
                action_label,
                guest.pk,
                gear.pk,
            )

    return unequipped_count


def restore_gear_to_warehouse(manor: Manor, gear_template_key: str, *, is_bound: bool = False) -> bool:
    item_template = ItemTemplate.objects.filter(key=gear_template_key).first()
    if not item_template:
        logger.warning("强制卸装后未找到回仓模板: manor_id=%s, gear_key=%s", manor.pk, gear_template_key)
        return False

    add_item_to_inventory_locked(
        manor,
        item_template.key,
        1,
        template=item_template,
        is_bound=is_bound,
    )
    return True


def prepare_guest_for_reset(
    guest: Guest,
    *,
    action_label: str,
    manor: Manor | None = None,
) -> GuestResetPreparation:
    from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

    unequipped_count = detach_guest_gears_for_reset(guest, action_label=action_label, manor=manor)
    clearable_skills = guest.guest_skills.exclude(skill__key__in=UNFORGETTABLE_SKILL_KEYS)
    skills_count = clearable_skills.count()
    clearable_skills.delete()
    return GuestResetPreparation(
        guest_name=guest.display_name,
        old_level=guest.level,
        old_rarity_display=guest.template.get_rarity_display(),
        unequipped_count=unequipped_count,
        skills_cleared=skills_count,
    )


def _normalize_guest_rarity(raw_value: object, *, field_name: str) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise GuestItemConfigurationError(f"{field_name}配置错误")

    rarity = raw_value.strip()
    valid_rarities = {value for value, _label in GuestRarity.choices}
    if rarity not in valid_rarities:
        raise GuestItemConfigurationError(f"{field_name}配置错误")
    return rarity


def _require_higher_rarity(source_rarity: str, target_rarity: str) -> None:
    try:
        source_rank = GUEST_RARITY_ORDER.index(source_rarity)
        target_rank = GUEST_RARITY_ORDER.index(target_rarity)
    except ValueError as exc:
        raise GuestItemConfigurationError("稀有度配置错误") from exc
    if source_rank >= target_rank:
        raise GuestItemConfigurationError("目标稀有度必须高于来源稀有度")


RARITY_CONVERSION_BASE_STAT_FIELDS = (
    "base_attack",
    "base_intellect",
    "base_defense",
    "base_agility",
    "base_luck",
    "base_hp",
)


def _resolve_rarity_conversion_base_stats(source_template: GuestTemplate, *, target_rarity: str) -> dict[str, int]:
    """Resolve target rarity standard base attributes for rarity-pill conversion."""
    profile = get_rarity_base_attribute_profile(target_rarity, source_template.archetype)
    if profile is not None:
        return profile
    return {field: int(getattr(source_template, field) or 0) for field in RARITY_CONVERSION_BASE_STAT_FIELDS}


def _sync_conversion_template_base_stats(
    template: GuestTemplate,
    base_stats: dict[str, int],
    *,
    source_avatar: str = "",
    source_initial_skill_ids: list[int] | None = None,
) -> GuestTemplate:
    from django.core.cache import cache

    changed_fields: list[str] = []
    for field in RARITY_CONVERSION_BASE_STAT_FIELDS:
        target_value = int(base_stats[field])
        if int(getattr(template, field) or 0) != target_value:
            setattr(template, field, target_value)
            changed_fields.append(field)
    current_avatar = template.avatar.name if template.avatar else ""
    if source_avatar and current_avatar != source_avatar:
        template.avatar = source_avatar
        changed_fields.append("avatar")
    if changed_fields:
        template.save(update_fields=changed_fields)
    skills_changed = False
    if source_initial_skill_ids is not None:
        current_skill_ids = set(template.initial_skills.values_list("id", flat=True))
        if current_skill_ids != set(source_initial_skill_ids):
            template.initial_skills.set(source_initial_skill_ids)
            skills_changed = True
    if changed_fields or skills_changed:
        transaction.on_commit(lambda: cache.delete("battle:guest_templates"), robust=True)
    return template


def _get_or_create_rarity_conversion_template(guest: Guest, *, target_rarity: str) -> GuestTemplate:
    """Create one non-recruitable target template per source template and target rarity.

    调用方必须已在事务内持有 Manor 行锁；同 source template 的并发创建会由
    source template 行锁串行化，这里再补一层唯一约束冲突重试作为防御。
    """
    source_template = GuestTemplate.objects.get(pk=guest.template_id)
    source_rarity = _normalize_guest_rarity(source_template.rarity, field_name="来源稀有度")
    normalized_target_rarity = _normalize_guest_rarity(target_rarity, field_name="目标稀有度")
    _require_higher_rarity(source_rarity, normalized_target_rarity)
    target_base_stats = _resolve_rarity_conversion_base_stats(source_template, target_rarity=normalized_target_rarity)
    conversion_key = f"{RARITY_CONVERSION_TEMPLATE_KEY_PREFIX}{normalized_target_rarity}_{source_template.pk}"
    source_avatar = source_template.avatar.name if source_template.avatar else ""
    source_initial_skill_ids = list(source_template.initial_skills.values_list("id", flat=True))
    target_template = GuestTemplate.objects.select_for_update().filter(key=conversion_key).first()
    if target_template:
        if target_template.rarity != normalized_target_rarity:
            raise GuestItemConfigurationError("目标稀有度模板配置错误")
        return _sync_conversion_template_base_stats(
            target_template,
            target_base_stats,
            source_avatar=source_avatar,
            source_initial_skill_ids=source_initial_skill_ids,
        )

    source_attribute_weights = source_template.attribute_weights
    if not isinstance(source_attribute_weights, dict):
        source_attribute_weights = {}

    try:
        # 嵌套 atomic 提供 savepoint：唯一约束冲突回滚到 savepoint 后，
        # 外层事务仍可继续查询，不会因 PG 事务中止而失败。
        with transaction.atomic():
            created = GuestTemplate.objects.create(
                key=conversion_key,
                name=source_template.name,
                archetype=source_template.archetype,
                rarity=normalized_target_rarity,
                base_attack=target_base_stats["base_attack"],
                base_intellect=target_base_stats["base_intellect"],
                base_defense=target_base_stats["base_defense"],
                base_agility=target_base_stats["base_agility"],
                base_luck=target_base_stats["base_luck"],
                base_hp=target_base_stats["base_hp"],
                avatar=source_avatar,
                flavor=source_template.flavor,
                default_gender=source_template.default_gender,
                default_morality=source_template.default_morality,
                recruitable=False,
                is_hermit=source_template.is_hermit,
                # Empty means the target rarity's default range is used by the growth engine.
                growth_range=[],
                attribute_weights=dict(source_attribute_weights),
            )
            if source_initial_skill_ids:
                created.initial_skills.set(source_initial_skill_ids)
            return created
    except IntegrityError:
        # 另一个事务先创建了同 key 模板；重新读取并返回，保持幂等。
        existing = GuestTemplate.objects.select_for_update().filter(key=conversion_key).first()
        if existing is None:
            raise
        if existing.rarity != normalized_target_rarity:
            raise GuestItemConfigurationError("目标稀有度模板配置错误")
        return _sync_conversion_template_base_stats(
            existing,
            target_base_stats,
            source_avatar=source_avatar,
            source_initial_skill_ids=source_initial_skill_ids,
        )


def get_rarity_conversion_block_reason(guest: Guest) -> str | None:
    if guest.rarity_pill_used or guest.template.key.startswith(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX):
        return "该门客已使用过升阶丹药，每名门客仅限使用一次"
    if guest.template.is_world_unique:
        return "唯一门客无法使用升阶丹药"
    if not guest.template.recruitable:
        return "非招募门客无法使用升阶丹药"
    return None


def resolve_rarity_upgrade_target(guest: Guest, *, payload: object) -> GuestTemplate:
    if not isinstance(payload, dict):
        raise GuestItemConfigurationError("升阶道具配置错误")

    source_template_key = str(getattr(getattr(guest, "template", None), "key", "") or "").strip()
    if not source_template_key:
        raise GuestItemConfigurationError("门客模板异常")

    target_template_map = payload.get("target_template_map")
    if target_template_map is not None:
        if not isinstance(target_template_map, dict):
            raise GuestItemConfigurationError("升阶道具配置错误")

        target_template_key = str(target_template_map.get(source_template_key) or "").strip()
        if not target_template_key:
            raise GuestItemConfigurationError("该门客无法使用此升阶道具")

        target_template = GuestTemplate.objects.select_for_update().filter(key=target_template_key).first()
        if not target_template:
            raise GuestItemConfigurationError("目标稀有度模板不存在")
        source_rarity = _normalize_guest_rarity(guest.template.rarity, field_name="来源稀有度")
        target_rarity = _normalize_guest_rarity(target_template.rarity, field_name="目标稀有度")
        _require_higher_rarity(source_rarity, target_rarity)
        return target_template

    block_reason = get_rarity_conversion_block_reason(guest)
    if block_reason:
        raise GuestItemConfigurationError(block_reason)

    source_rarity = _normalize_guest_rarity(payload.get("source_rarity"), field_name="来源稀有度")
    target_rarity = _normalize_guest_rarity(payload.get("target_rarity"), field_name="目标稀有度")
    if guest.template.rarity != source_rarity:
        raise GuestItemConfigurationError("该门客无法使用此升阶道具")
    _require_higher_rarity(source_rarity, target_rarity)

    return _get_or_create_rarity_conversion_template(guest, target_rarity=target_rarity)


def roll_guest_template_attributes(template: GuestTemplate, *, rng: Random) -> dict[str, int]:
    from guests.utils.recruitment_variance import apply_recruitment_variance

    template_attrs = {
        "force": template.base_attack,
        "intellect": template.base_intellect,
        "defense": template.base_defense,
        "agility": template.base_agility,
        "luck": template.base_luck,
    }
    varied_attrs = apply_recruitment_variance(
        template_attrs,
        rarity=template.rarity,
        archetype=template.archetype,
        rng=rng,
    )
    return {
        "force": int(varied_attrs["force"]),
        "intellect": int(varied_attrs["intellect"]),
        "defense": int(varied_attrs["defense"]),
        "agility": int(varied_attrs["agility"]),
        "luck": int(varied_attrs["luck"]),
    }


def sync_unforgettable_initial_skills(
    guest: Guest,
    *,
    previous_template: GuestTemplate | None,
    target_template: GuestTemplate,
) -> tuple[list[str], list[Skill]]:
    """同步模板自带的不可遗忘专属技能（升阶切换模板时自动替换旧阶专属技能），返回 (被替换的旧key列表, 新授予技能列表)。"""
    from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

    target_skills = list(target_template.initial_skills.filter(key__in=UNFORGETTABLE_SKILL_KEYS).order_by("id"))
    target_keys = {skill.key for skill in target_skills}

    replaced_keys: list[str] = []
    if previous_template is not None and previous_template.pk != target_template.pk:
        previous_unforgettable_keys = set(
            previous_template.initial_skills.filter(key__in=UNFORGETTABLE_SKILL_KEYS).values_list("key", flat=True)
        )
        obsolete_keys = sorted(previous_unforgettable_keys - target_keys)
        if obsolete_keys:
            deleted_count, _ = guest.guest_skills.filter(skill__key__in=obsolete_keys).delete()
            if deleted_count > 0:
                replaced_keys = obsolete_keys

    if not target_skills:
        return replaced_keys, []

    existing_skill_ids = set(guest.guest_skills.values_list("skill_id", flat=True))
    missing_skills = [skill for skill in target_skills if skill.pk not in existing_skill_ids]
    if missing_skills:
        GuestSkill.objects.bulk_create(
            [GuestSkill(guest=guest, skill=skill, source=GuestSkill.Source.TEMPLATE) for skill in missing_skills],
            ignore_conflicts=True,
        )
    return replaced_keys, missing_skills


def apply_guest_template_reset(
    guest: Guest,
    *,
    target_template: GuestTemplate,
    varied_attrs: dict[str, int],
    include_template: bool = False,
) -> tuple[list[str], list[Skill]]:
    had_generated_avatar = bool(guest.avatar_asset_key)
    previous_template = guest.template if include_template else None
    if include_template:
        guest.template = target_template

    guest.level = 1
    guest.experience = 0
    guest.force = varied_attrs["force"]
    guest.intellect = varied_attrs["intellect"]
    guest.defense_stat = varied_attrs["defense"]
    guest.agility = varied_attrs["agility"]
    guest.luck = varied_attrs["luck"]
    guest.attribute_points = 0
    guest.attack_bonus = 0
    guest.defense_bonus = 0
    guest.hp_bonus = 0
    guest.troop_capacity_bonus = 0
    guest.gear_set_bonus = {}
    guest.training_target_level = 0
    guest.training_complete_at = None
    guest.training_remaining_seconds = None
    guest.status = GuestStatus.IDLE
    guest.initial_force = varied_attrs["force"]
    guest.initial_intellect = varied_attrs["intellect"]
    guest.initial_defense = varied_attrs["defense"]
    guest.initial_agility = varied_attrs["agility"]
    guest.allocated_force = 0
    guest.allocated_intellect = 0
    guest.allocated_defense = 0
    guest.allocated_agility = 0
    guest.xisuidan_used = 0
    guest.avatar_override_key = ""
    guest.avatar_asset_key = ""
    guest.original_avatar_asset_key = None
    guest.use_original_avatar = False
    if had_generated_avatar and (not target_template.avatar or uses_instance_avatar_generation(target_template.key)):
        guest.avatar_asset_key = prepare_guest_avatar_asset(
            archetype=target_template.archetype,
            gender=guest.gender,
            rng=Random(),
            template_key=target_template.key,
        )
    guest.super_disguise_applied = False

    update_fields = list(GUEST_RESET_UPDATE_FIELDS)
    if include_template:
        update_fields.insert(0, "template")
    guest.save(update_fields=update_fields)
    guest.restore_full_hp()
    return sync_unforgettable_initial_skills(
        guest,
        previous_template=previous_template,
        target_template=target_template,
    )


def build_reset_extra_parts(
    *,
    unequipped_count: int,
    skills_cleared: int,
    base_parts: list[str] | None = None,
) -> list[str]:
    extras = list(base_parts or [])
    if unequipped_count > 0:
        extras.append(f"装备已卸下（{unequipped_count}件）")
    if skills_cleared > 0:
        extras.append(f"技能已清空（{skills_cleared}个）")
    return extras
