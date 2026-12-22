from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING

from django.db import transaction

from core.config import GUEST
from core.exceptions import (
    GuestError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestNotFoundError,
    GuestNotIdleError,
    GuestNotRequirementError,
    GuestSkillAlreadyLearnedError,
    GuestSkillNotFoundError,
    InsufficientStockError,
    SkillSlotFullError,
)

from ..constants import QIANNV_GUEST_KEYS
from ..models import GearItem, Guest, GuestSkill, GuestStatus, Skill
from .equipment_payloads import normalize_active_set_bonus, normalize_extra_stats

if TYPE_CHECKING:
    from gameplay.models import InventoryItem, Manor

MAX_GUEST_SKILL_SLOTS = int(GUEST.MAX_SKILL_SLOTS)
UNFORGETTABLE_SKILL_KEYS = frozenset(
    {
        "niulang_star_magpie",
        "zhinv_cloud_brocade",
        "santa_overloaded_delivery",
        "rudolph_sleigh_express",
        "qn_haoran",
        "qn_bailing",
        "qn_qiankun",
        "liang_shanbo_pavilion_escort",
        "zhu_yingtai_butterfly_transcendence",
        "wu_gang_axe_cleave",
        "sun_aniu_bull_charge",
        "xiaomei_weak_point_assault",
        "pan_feng_kaishan_liejia",
        "pan_feng_kaishan_liejia_purple",
        "xing_daorong_shengqi_lingren",
        "xing_daorong_shengqi_lingren_purple",
        "aladdin_genie_three_wishes",
        "aladdin_jintong_work_silver",
        "aladdin_yunv_work_chest",
        "diaochan_biyue",
        "shinchan_butt_hula",
        "edward_tempered_alchemy_armor_blue",
        "edward_tempered_alchemy_armor_purple",
    }
)
NO_ACTIVE_SKILL_PASSIVE_KEYS = frozenset({"wu_gang_axe_cleave"})
TIANDI_REQUIREMENT = "仅宁采臣、聂小倩、燕赤霞可学习「天地无极」"


def _violates_tiandi_requirement(guest: Guest, skill: Skill) -> bool:
    return skill.key == "qn_tiandi" and guest.template.key not in QIANNV_GUEST_KEYS


def is_unforgettable_skill(skill: Skill | str | None) -> bool:
    """判断技能是否为门客专属不可遗忘技能。"""
    if skill is None:
        return False
    key = skill if isinstance(skill, str) else str(getattr(skill, "key", "") or "")
    return key.strip() in UNFORGETTABLE_SKILL_KEYS


def guest_forbids_active_skills(
    guest: Guest | None,
    *,
    learned_skill_keys: Iterable[str] | None = None,
) -> bool:
    """判断门客是否携带「伐桂」等禁止释放/学习主动技能的专属被动。"""
    if guest is None:
        return False
    if learned_skill_keys is not None:
        return any(str(key or "").strip() in NO_ACTIVE_SKILL_PASSIVE_KEYS for key in learned_skill_keys)
    if getattr(guest, "pk", None) is not None:
        return guest.guest_skills.filter(skill__key__in=NO_ACTIVE_SKILL_PASSIVE_KEYS).exists()
    template = getattr(guest, "template", None)
    if template is not None and hasattr(template, "initial_skills"):
        return template.initial_skills.filter(key__in=NO_ACTIVE_SKILL_PASSIVE_KEYS).exists()
    return False


SKILL_REQUIREMENT_FIELDS = (
    ("level", "required_level", "level", "等级"),
    ("force", "required_force", "force", "武力"),
    ("intellect", "required_intellect", "intellect", "智力"),
    ("defense", "required_defense", "defense_stat", "防御"),
    ("agility", "required_agility", "agility", "敏捷"),
)
SKILL_NON_EQUIPMENT_PERCENT = {"green": 60, "blue": 65, "purple": 70}
SKILL_ATTRIBUTE_FIELDS = SKILL_REQUIREMENT_FIELDS[1:]


def _non_equipment_minimum(skill: Skill, required: int) -> int:
    percent = SKILL_NON_EQUIPMENT_PERCENT.get(str(skill.rarity), 0)
    return (required * percent + 99) // 100 if percent else 0


def has_non_equipment_skill_requirements(skill: Skill) -> bool:
    return any(
        _non_equipment_minimum(skill, int(getattr(skill, field, 0) or 0)) for _, field, _, _ in SKILL_ATTRIBUTE_FIELDS
    )


def collect_non_equipment_skill_attributes(
    guest: Guest, *, gear_items: Iterable[GearItem] | None = None
) -> dict[str, int]:
    """Return guest attributes after excluding equipped gear and active set bonuses."""
    equipment_bonus = {requirement_type: 0 for requirement_type, *_ in SKILL_ATTRIBUTE_FIELDS}
    if gear_items is None:
        gear_items = guest.gear_items.select_related("template")
    for gear in gear_items:
        extra_stats = normalize_extra_stats(gear.template.extra_stats)
        for requirement_type in equipment_bonus:
            equipment_bonus[requirement_type] += int(extra_stats.get(requirement_type, 0))

    set_bonus = normalize_active_set_bonus(guest.gear_set_bonus)
    return {
        requirement_type: max(
            0,
            int(getattr(guest, guest_field, 0) or 0)
            - equipment_bonus[requirement_type]
            - int(set_bonus.get(requirement_type, 0)),
        )
        for requirement_type, _skill_field, guest_field, _label in SKILL_ATTRIBUTE_FIELDS
    }


def _iter_skill_requirements(guest: Guest | None, skill: Skill) -> Iterator[tuple[str, str, int, int | None]]:
    for requirement_type, skill_field, guest_field, label in SKILL_REQUIREMENT_FIELDS:
        required = int(getattr(skill, skill_field, 0) or 0)
        if required <= 0:
            continue
        actual = None if guest is None else int(getattr(guest, guest_field, 0) or 0)
        yield requirement_type, label, required, actual


def collect_skill_requirements(
    skill: Skill | None,
    *,
    guest: Guest | None = None,
    non_equipment_attributes: Mapping[str, int] | None = None,
) -> list[str]:
    if skill is None:
        return []
    if guest is not None and non_equipment_attributes is None and has_non_equipment_skill_requirements(skill):
        non_equipment_attributes = collect_non_equipment_skill_attributes(guest)
    requirements: list[str] = []
    if skill.key == "qn_tiandi":
        requirements.append(TIANDI_REQUIREMENT)
    for requirement_type, label, required, actual in _iter_skill_requirements(guest, skill):
        current = f"（当前 {actual}）" if actual is not None else ""
        requirements.append(f"{label}需 ≥ {required}{current}")
        minimum = _non_equipment_minimum(skill, required) if requirement_type != "level" else 0
        if minimum:
            current = (
                f"（当前 {int(non_equipment_attributes[requirement_type])}）"
                if guest is not None and non_equipment_attributes is not None
                else ""
            )
            requirements.append(f"{label}（不含装备与套装加成）需 ≥ {minimum}{current}")
    return requirements


def collect_unmet_skill_requirements(
    guest: Guest,
    skill: Skill | None,
    *,
    non_equipment_attributes: Mapping[str, int] | None = None,
    learned_skill_keys: Iterable[str] | None = None,
) -> list[str]:
    if skill is None:
        return []
    unmet: list[str] = []
    if _violates_tiandi_requirement(guest, skill):
        unmet.append(TIANDI_REQUIREMENT)
    if str(getattr(skill, "kind", "active") or "active") == "active" and guest_forbids_active_skills(
        guest, learned_skill_keys=learned_skill_keys
    ):
        unmet.append("已携带专属被动「伐桂」，无法学习主动技能")
    requirements = list(_iter_skill_requirements(guest, skill))
    if non_equipment_attributes is None and any(
        requirement_type != "level" and _non_equipment_minimum(skill, required)
        for requirement_type, _label, required, _actual in requirements
    ):
        non_equipment_attributes = collect_non_equipment_skill_attributes(guest)
    for requirement_type, label, required, actual in requirements:
        if actual is not None and actual < required:
            unmet.append(f"{label}需 ≥ {required}（当前 {actual}）")
        minimum = _non_equipment_minimum(skill, required) if requirement_type != "level" else 0
        if minimum and non_equipment_attributes is not None:
            current = int(non_equipment_attributes[requirement_type])
            if current < minimum:
                unmet.append(f"{label}（不含装备与套装加成）需 ≥ {minimum}（当前 {current}）")
    return unmet


def assert_guest_meets_skill_requirements(
    guest: Guest,
    skill: Skill,
    *,
    non_equipment_attributes: Mapping[str, int] | None = None,
    learned_skill_keys: Iterable[str] | None = None,
) -> None:
    if _violates_tiandi_requirement(guest, skill):
        raise GuestNotRequirementError(guest, "template", 0, 0, message=TIANDI_REQUIREMENT)
    if str(getattr(skill, "kind", "active") or "active") == "active" and guest_forbids_active_skills(
        guest, learned_skill_keys=learned_skill_keys
    ):
        raise GuestNotRequirementError(
            guest,
            "skill_kind",
            0,
            0,
            message=f"{guest.display_name} 已携带专属被动「伐桂」，无法学习主动技能",
        )
    requirements = list(_iter_skill_requirements(guest, skill))
    for requirement_type, _label, required, actual in requirements:
        if actual is not None and actual < required:
            raise GuestNotRequirementError(guest, requirement_type, required, actual)

    for requirement_type, label, required, _actual in requirements:
        if requirement_type == "level":
            continue
        minimum = _non_equipment_minimum(skill, required)
        if not minimum:
            continue
        if non_equipment_attributes is None:
            non_equipment_attributes = collect_non_equipment_skill_attributes(guest)
        current = int(non_equipment_attributes[requirement_type])
        if current < minimum:
            raise GuestNotRequirementError(
                guest,
                requirement_type,
                minimum,
                current,
                message=f"{guest.display_name} {label}（不含装备与套装加成）不足，需要 {minimum}，当前 {current}",
            )


def _require_atomic_block(name: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"{name} must be called inside transaction.atomic()")


def learn_guest_skill_locked(
    manor: "Manor",
    locked_guest: Guest,
    inventory_item_id: int,
    *,
    expected_skill_id: int | None = None,
) -> GuestSkill:
    """在已锁 Manor -> Guest 的事务内学习并消费一本仓库技能书。"""
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.services.inventory.core import consume_inventory_item_locked

    _require_atomic_block("learn_guest_skill_locked")
    if not manor.pk or not locked_guest.pk or locked_guest.manor_id != manor.pk:
        raise GuestItemOwnershipError(message="门客不存在或不属于你的庄园")
    if locked_guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(locked_guest)

    from core.utils.db_locks import self_lock_targets

    locked_item = (
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(
            pk=inventory_item_id,
            manor_id=manor.pk,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        )
        .first()
    )
    if locked_item is None:
        raise GuestItemOwnershipError(message="技能书不存在或不属于你的庄园")
    if locked_item.quantity < 1:
        raise InsufficientStockError(
            locked_item.template.name,
            1,
            locked_item.quantity,
        )

    payload = locked_item.template.effect_payload
    if not isinstance(payload, dict):
        raise GuestItemConfigurationError("该技能书信息异常，暂不可使用，请联系管理员")
    raw_skill_key = payload.get("skill_key")
    if not isinstance(raw_skill_key, str) or not raw_skill_key.strip():
        raise GuestItemConfigurationError("该技能书信息异常，暂不可使用，请联系管理员")
    skill = Skill.objects.filter(key=raw_skill_key.strip()).first()
    if skill is None or (expected_skill_id is not None and skill.pk != expected_skill_id):
        raise GuestItemConfigurationError("该技能书信息异常，暂不可使用，请联系管理员")

    if locked_guest.guest_skills.count() >= MAX_GUEST_SKILL_SLOTS:
        raise SkillSlotFullError(f"技能位已满（上限{MAX_GUEST_SKILL_SLOTS}个），请先遗忘其他非专属技能")
    if locked_guest.guest_skills.filter(skill=skill).exists():
        raise GuestSkillAlreadyLearnedError(locked_guest, skill)
    assert_guest_meets_skill_requirements(locked_guest, skill)

    guest_skill = GuestSkill.objects.create(
        guest=locked_guest,
        skill=skill,
        source=GuestSkill.Source.BOOK,
    )
    consume_inventory_item_locked(locked_item)
    return guest_skill


def learn_guest_skill_from_virtual_book_locked(
    manor: "Manor",
    locked_guest: Guest,
    item_template_id: int,
    *,
    expected_skill_id: int | None = None,
    expected_item_key: str | None = None,
    replace_guest_skill_id: int | None = None,
) -> GuestSkill:
    """Learn from a validated virtual skill-book definition without inventory."""

    from gameplay.models import ItemTemplate

    _require_atomic_block("learn_guest_skill_from_virtual_book_locked")
    if not manor.pk or not locked_guest.pk or locked_guest.manor_id != manor.pk:
        raise GuestItemOwnershipError(message="门客不存在或不属于你的庄园")
    if locked_guest.status != GuestStatus.IDLE:
        raise GuestNotIdleError(locked_guest)
    template = ItemTemplate.objects.filter(
        pk=int(item_template_id),
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
    ).first()
    if template is None or (expected_item_key is not None and str(template.key) != str(expected_item_key)):
        raise GuestItemConfigurationError("技能书信息已发生变化，请刷新后重试")
    payload = template.effect_payload
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("skill_key"), str)
        or not payload["skill_key"].strip()
    ):
        raise GuestItemConfigurationError("该技能书信息异常，暂不可使用，请联系管理员")
    skill = Skill.objects.filter(key=payload["skill_key"].strip()).first()
    if skill is None or (expected_skill_id is not None and int(skill.pk) != int(expected_skill_id)):
        raise GuestItemConfigurationError("该技能书信息异常，暂不可使用，请联系管理员")
    if locked_guest.guest_skills.filter(skill=skill).exists():
        raise GuestSkillAlreadyLearnedError(locked_guest, skill)
    assert_guest_meets_skill_requirements(locked_guest, skill)
    current_skill_count = locked_guest.guest_skills.count()
    if current_skill_count > MAX_GUEST_SKILL_SLOTS:
        # 存量迁移补授专属技后超出常规 3 槽上限的门客，1 换 1 删掉旧技后仍满槽，禁止再通过虚拟书替换。
        raise SkillSlotFullError(f"技能位已满（上限{MAX_GUEST_SKILL_SLOTS}个），请先遗忘其他非专属技能")
    if current_skill_count >= MAX_GUEST_SKILL_SLOTS:
        if replace_guest_skill_id is None:
            raise SkillSlotFullError(f"技能位已满（上限{MAX_GUEST_SKILL_SLOTS}个），请先遗忘其他非专属技能")
        from core.utils.db_locks import self_lock_targets

        replaced_skill = (
            GuestSkill.objects.select_for_update(of=self_lock_targets())
            .select_related("skill")
            .filter(pk=int(replace_guest_skill_id), guest=locked_guest)
            .first()
        )
        if replaced_skill is None:
            raise GuestItemConfigurationError("待替换的门客技能已发生变化，请刷新后重试")
        if is_unforgettable_skill(replaced_skill.skill):
            raise GuestError(f"专属技能「{replaced_skill.skill.name}」不可遗忘或替换")
        replaced_skill.delete()
    elif replace_guest_skill_id is not None:
        raise GuestItemConfigurationError("技能位未满，门客技能状态已发生变化，请刷新后重试")
    return GuestSkill.objects.create(
        guest=locked_guest,
        skill=skill,
        source=GuestSkill.Source.VIRTUAL,
    )


def learn_guest_skill(
    guest: Guest,
    skill: Skill,
    inventory_item: "InventoryItem",
) -> GuestSkill:
    from gameplay.models import Manor

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().filter(pk=guest.manor_id).first()
        if locked_manor is None:
            raise GuestNotFoundError()
        locked_guest = Guest.objects.select_for_update().filter(pk=guest.pk, manor_id=locked_manor.pk).first()
        if locked_guest is None:
            raise GuestNotFoundError()
        return learn_guest_skill_locked(
            locked_manor,
            locked_guest,
            inventory_item.pk,
            expected_skill_id=skill.pk,
        )


def forget_guest_skill(guest: Guest, guest_skill_id: int) -> str:
    from core.utils.db_locks import self_lock_targets

    with transaction.atomic():
        locked_guest = (
            Guest.objects.select_for_update(of=self_lock_targets())
            .select_related("template")
            .filter(pk=guest.pk)
            .first()
        )
        if locked_guest is None:
            raise GuestNotFoundError()
        if locked_guest.status != GuestStatus.IDLE:
            raise GuestNotIdleError(locked_guest)

        locked_guest_skill = locked_guest.guest_skills.select_related("skill").filter(pk=guest_skill_id).first()
        if locked_guest_skill is None:
            raise GuestSkillNotFoundError("未找到要遗忘的技能")
        if is_unforgettable_skill(locked_guest_skill.skill):
            raise GuestError(f"专属技能「{locked_guest_skill.skill.name}」不可遗忘")

        skill_name = locked_guest_skill.skill.name
        locked_guest_skill.delete()
        return skill_name
