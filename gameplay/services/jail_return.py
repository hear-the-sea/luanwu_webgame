"""监牢门客快照保存、原样归还原主与 24 小时邮件附件领取/过期服务。"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db import connection, transaction
from django.utils import timezone

from core.config import GUEST
from core.exceptions import GameError, JailError
from core.utils.db_locks import self_lock_targets
from gameplay.constants import PVPConstants
from gameplay.models import BotProfile, JailPrisoner, Manor, Message
from gameplay.models.items import message_has_protected_attachments
from gameplay.services.qiannv_rewards import release_qiannv_guest_obtained_for_manor_ids
from gameplay.services.utils.messages import create_message
from guests.constants import SUPER_GUEST_DISGUISE_HP_BONUS
from guests.growth_engine import allocate_growth_for_profile
from guests.growth_rules import RARITY_SKILL_POINT_GAINS
from guests.guest_rules import compute_guest_level_hp_bonus
from guests.models import Guest, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.recruitment_guests import grant_template_skills
from guests.services.template_identity import (
    get_non_repeatable_family_template_ids,
    get_owned_non_repeatable_template_ids,
)
from guests.services.training import ensure_auto_training
from guests.services.world_unique import (
    is_world_unique_template,
    lock_world_unique_prisoner,
    recruit_world_unique_prisoner,
    release_world_unique_prisoners,
    transfer_world_unique_prisoner,
)

SNAPSHOT_VERSION = 1
RETURN_DESTINATION_MANOR = "manor"
RETURN_DESTINATION_XIAOYAO = "xiaoyao"
RETURN_DESTINATION_MAIL = "mail"
RETURN_DESTINATION_RELEASED_BOT = "released_bot"


@dataclass(frozen=True)
class PrisonerReturnResult:
    prisoner: JailPrisoner
    destination: str
    guest: Guest | None = None
    message: Message | None = None
    expires_at: datetime | None = None


def _normalize_utc(value: datetime | None = None) -> datetime:
    resolved = timezone.now() if value is None else value
    if timezone.is_naive(resolved):
        raise ValueError("datetime must be timezone-aware")
    return resolved.astimezone(UTC)


def build_prisoner_guest_snapshot(guest: Guest) -> dict[str, Any]:
    """在退装并剥离装备/套装加成后，保存门客完整裸装养成快照。"""
    skills: list[dict[str, str]] = [
        {
            "skill_key": str(gs.skill.key),
            "source": str(gs.source or GuestSkill.Source.TEMPLATE),
        }
        for gs in guest.guest_skills.select_related("skill").order_by("id")
    ]
    return {
        "version": SNAPSHOT_VERSION,
        "template_id": int(guest.template_id),
        "template_key": str(guest.template.key),
        "level": max(1, int(guest.level or 1)),
        "experience": max(0, int(guest.experience or 0)),
        "custom_name": str(guest.custom_name or ""),
        "avatar_override_key": str(guest.avatar_override_key or ""),
        "avatar_asset_key": str(guest.avatar_asset_key or ""),
        "super_disguise_applied": bool(guest.super_disguise_applied),
        "hp_bonus": max(0, int(guest.hp_bonus or 0)),
        "original_avatar_asset_key": guest.original_avatar_asset_key,
        "use_original_avatar": bool(guest.use_original_avatar),
        "force": max(0, int(guest.force or 0)),
        "intellect": max(0, int(guest.intellect or 0)),
        "defense_stat": max(0, int(guest.defense_stat or 0)),
        "agility": max(0, int(guest.agility or 0)),
        "luck": max(0, int(guest.luck or 0)),
        "loyalty": max(0, min(100, int(guest.loyalty or 0))),
        "attribute_points": max(0, int(guest.attribute_points or 0)),
        "initial_force": max(0, int(guest.initial_force or 0)),
        "initial_intellect": max(0, int(guest.initial_intellect or 0)),
        "initial_defense": max(0, int(guest.initial_defense or 0)),
        "initial_agility": max(0, int(guest.initial_agility or 0)),
        "allocated_force": max(0, int(guest.allocated_force or 0)),
        "allocated_intellect": max(0, int(guest.allocated_intellect or 0)),
        "allocated_defense": max(0, int(guest.allocated_defense or 0)),
        "allocated_agility": max(0, int(guest.allocated_agility or 0)),
        "xisuidan_used": max(0, int(guest.xisuidan_used or 0)),
        "rarity_pill_used": bool(guest.rarity_pill_used),
        "gender": str(guest.gender or "unknown"),
        "morality": max(0, min(100, int(guest.morality or 50))),
        "skills": skills,
    }


def resolve_return_template(prisoner: JailPrisoner) -> GuestTemplate:
    snapshot = prisoner.guest_snapshot if isinstance(prisoner.guest_snapshot, dict) else {}
    template_id = snapshot.get("template_id")
    if isinstance(template_id, int) and not isinstance(template_id, bool) and template_id > 0:
        found = GuestTemplate.objects.filter(pk=template_id).first()
        if found is not None:
            return found
    template_key = str(snapshot.get("template_key") or "").strip()
    if template_key:
        found = GuestTemplate.objects.filter(key=template_key).first()
        if found is not None:
            return found
    return prisoner.guest_template


def has_non_repeatable_duplicate_guest(manor: Manor, template: GuestTemplate) -> bool:
    family_ids = get_non_repeatable_family_template_ids((int(template.id),))
    if not family_ids:
        return False
    return bool(get_owned_non_repeatable_template_ids(int(manor.id)) & family_ids)


def _snapshot_skill_names(snapshot: dict[str, Any], template: GuestTemplate) -> list[str]:
    from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

    raw_skills = snapshot.get("skills")
    if isinstance(raw_skills, list) and raw_skills:
        keys = [str(entry.get("skill_key") or "").strip() for entry in raw_skills if isinstance(entry, dict)]
        keys = [key for key in keys if key]
        for tpl_key in template.initial_skills.values_list("key", flat=True):
            if tpl_key in UNFORGETTABLE_SKILL_KEYS and tpl_key not in keys:
                keys.insert(0, tpl_key)
        if keys:
            name_map = dict(Skill.objects.filter(key__in=keys).values_list("key", "name"))
            return [name_map[key] for key in keys if key in name_map]
    return list(template.initial_skills.values_list("name", flat=True))


def _restore_guest_skills_from_snapshot(guest: Guest, snapshot: dict[str, Any]) -> None:
    raw_skills = snapshot.get("skills")
    if not isinstance(raw_skills, list):
        grant_template_skills(guest)
        return
    valid_sources = {choice for choice, _label in GuestSkill.Source.choices}
    ordered_entries: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for entry in raw_skills:
        if not isinstance(entry, dict):
            continue
        skill_key = str(entry.get("skill_key") or "").strip()
        if not skill_key or skill_key in seen_keys:
            continue
        seen_keys.add(skill_key)
        source = str(entry.get("source") or GuestSkill.Source.TEMPLATE).strip()
        if source not in valid_sources:
            source = GuestSkill.Source.TEMPLATE
        ordered_entries.append((skill_key, source))

    from guests.services.skills import UNFORGETTABLE_SKILL_KEYS

    # 强制合并模板当前自带的不可遗忘专属技能，避免被俘期间新增的专属技能迁移导致门客出狱后永久缺失。
    for tpl_skill_key in guest.template.initial_skills.values_list("key", flat=True).order_by("id"):
        if tpl_skill_key in UNFORGETTABLE_SKILL_KEYS and tpl_skill_key not in seen_keys:
            seen_keys.add(tpl_skill_key)
            ordered_entries.insert(0, (tpl_skill_key, GuestSkill.Source.TEMPLATE))

    max_slots = int(GUEST.MAX_SKILL_SLOTS)
    if not ordered_entries:
        return
    # 不可遗忘专属技能优先恢复，且允许存量 4 技能（3 旧技 + 1 专属）完整无损归还。
    unforgettable_entries = [item for item in ordered_entries if item[0] in UNFORGETTABLE_SKILL_KEYS]
    regular_entries = [item for item in ordered_entries if item[0] not in UNFORGETTABLE_SKILL_KEYS]
    effective_limit = max_slots + len(unforgettable_entries) if unforgettable_entries else max_slots
    selected_entries = (unforgettable_entries + regular_entries)[:effective_limit]

    skills_by_key = {skill.key: skill for skill in Skill.objects.filter(key__in=[key for key, _ in selected_entries])}
    rows = [
        GuestSkill(guest=guest, skill=skills_by_key[skill_key], source=source)
        for skill_key, source in selected_entries
        if skill_key in skills_by_key
    ]
    if rows:
        GuestSkill.objects.bulk_create(rows, ignore_conflicts=True)


def _build_guest_kwargs_from_snapshot(
    locked_manor: Manor,
    prisoner: JailPrisoner,
    template: GuestTemplate,
    *,
    target_status: str,
) -> tuple[dict[str, Any], bool]:
    snapshot = prisoner.guest_snapshot if isinstance(prisoner.guest_snapshot, dict) else {}
    has_snapshot = bool(snapshot and snapshot.get("version"))
    if has_snapshot:
        level = max(1, min(int(snapshot.get("level", prisoner.original_level) or 1), int(GUEST.MAX_LEVEL)))
        force = max(0, int(snapshot.get("force", template.base_attack) or 0))
        intellect = max(0, int(snapshot.get("intellect", template.base_intellect) or 0))
        defense_stat = max(0, int(snapshot.get("defense_stat", template.base_defense) or 0))
        agility = max(0, int(snapshot.get("agility", template.base_agility) or 0))
        luck = max(0, int(snapshot.get("luck", template.base_luck) or 0))
        loyalty = max(0, min(100, int(snapshot.get("loyalty", prisoner.captured_loyalty) or 0)))
        super_disguise_applied = bool(snapshot.get("super_disguise_applied", False))
        if "hp_bonus" in snapshot:
            hp_bonus = max(0, int(snapshot.get("hp_bonus") or 0))
        elif super_disguise_applied:
            hp_bonus = int(SUPER_GUEST_DISGUISE_HP_BONUS)
        else:
            hp_bonus = 0
        initial_hp = max(
            int(GUEST.MIN_HP_FLOOR),
            int(template.base_hp) + hp_bonus + defense_stat * int(GUEST.DEFENSE_TO_HP_MULTIPLIER),
        ) + compute_guest_level_hp_bonus(level, archetype=str(template.archetype))
        return (
            {
                "manor": locked_manor,
                "template": template,
                "level": level,
                "experience": max(0, int(snapshot.get("experience", 0) or 0)),
                "custom_name": str(snapshot.get("custom_name") or ""),
                "avatar_override_key": str(snapshot.get("avatar_override_key") or ""),
                "avatar_asset_key": str(snapshot.get("avatar_asset_key") or ""),
                "super_disguise_applied": super_disguise_applied,
                "hp_bonus": hp_bonus,
                "original_avatar_asset_key": snapshot.get("original_avatar_asset_key"),
                "use_original_avatar": bool(snapshot.get("use_original_avatar", False)),
                "force": force,
                "intellect": intellect,
                "defense_stat": defense_stat,
                "agility": agility,
                "luck": luck,
                "loyalty": loyalty,
                "attribute_points": max(0, int(snapshot.get("attribute_points", 0) or 0)),
                "initial_force": max(0, int(snapshot.get("initial_force", template.base_attack) or 0)),
                "initial_intellect": max(0, int(snapshot.get("initial_intellect", template.base_intellect) or 0)),
                "initial_defense": max(0, int(snapshot.get("initial_defense", template.base_defense) or 0)),
                "initial_agility": max(0, int(snapshot.get("initial_agility", template.base_agility) or 0)),
                "allocated_force": max(0, int(snapshot.get("allocated_force", 0) or 0)),
                "allocated_intellect": max(0, int(snapshot.get("allocated_intellect", 0) or 0)),
                "allocated_defense": max(0, int(snapshot.get("allocated_defense", 0) or 0)),
                "allocated_agility": max(0, int(snapshot.get("allocated_agility", 0) or 0)),
                "xisuidan_used": max(0, int(snapshot.get("xisuidan_used", 0) or 0)),
                "rarity_pill_used": bool(snapshot.get("rarity_pill_used", prisoner.rarity_pill_used)),
                "gender": str(snapshot.get("gender") or template.default_gender or "unknown"),
                "morality": max(0, min(100, int(snapshot.get("morality", template.default_morality or 50) or 50))),
                "status": target_status,
                "current_hp": initial_hp,
            },
            True,
        )

    # 兼容历史存量无快照囚徒：按原等级与模板基础属性重建。
    level = max(1, min(int(prisoner.original_level or 1), int(GUEST.MAX_LEVEL)))
    levels_gained = max(0, level - 1)
    force = int(template.base_attack)
    intellect = int(template.base_intellect)
    defense_stat = int(template.base_defense)
    agility = int(template.base_agility)
    attribute_points = 0
    if levels_gained > 0:
        growth = allocate_growth_for_profile(
            rarity=str(template.rarity),
            archetype=str(template.archetype),
            growth_range=getattr(template, "growth_range", None),
            attribute_weights=getattr(template, "attribute_weights", None),
            levels=levels_gained,
            rng=random.Random(int(prisoner.pk or 1)),
        )
        force += int(growth.get("force", 0))
        intellect += int(growth.get("intellect", 0))
        defense_stat += int(growth.get("defense", 0))
        agility += int(growth.get("agility", 0))
        attribute_points = int(RARITY_SKILL_POINT_GAINS.get(str(template.rarity), 1)) * levels_gained

    initial_hp = max(
        int(GUEST.MIN_HP_FLOOR),
        int(template.base_hp) + defense_stat * int(GUEST.DEFENSE_TO_HP_MULTIPLIER),
    ) + compute_guest_level_hp_bonus(level, archetype=str(template.archetype))

    custom_name = ""
    prisoner_name = (prisoner.original_guest_name or "").strip()
    if prisoner_name and prisoner_name != template.name:
        custom_name = prisoner_name

    gender_choice = template.default_gender
    if not gender_choice or gender_choice == "unknown":
        gender_choice = "male"

    return (
        {
            "manor": locked_manor,
            "template": template,
            "level": level,
            "experience": 0,
            "custom_name": custom_name,
            "force": force,
            "intellect": intellect,
            "defense_stat": defense_stat,
            "agility": agility,
            "luck": int(template.base_luck),
            "loyalty": max(0, min(100, int(prisoner.captured_loyalty or prisoner.loyalty or 60))),
            "attribute_points": attribute_points,
            "initial_force": int(template.base_attack),
            "initial_intellect": int(template.base_intellect),
            "initial_defense": int(template.base_defense),
            "initial_agility": int(template.base_agility),
            "rarity_pill_used": bool(prisoner.rarity_pill_used),
            "gender": gender_choice,
            "morality": int(template.default_morality or 50),
            "status": target_status,
            "current_hp": initial_hp,
        },
        False,
    )


def restore_guest_from_prisoner_locked(
    locked_manor: Manor,
    prisoner: JailPrisoner,
    *,
    target_status: str,
) -> Guest:
    """在持有原主庄园与囚徒行锁的事务内，按快照完整重建门客并流转唯一身份。"""
    template = resolve_return_template(prisoner)
    unique_state = lock_world_unique_prisoner(prisoner)
    guest_kwargs, has_snapshot = _build_guest_kwargs_from_snapshot(
        locked_manor,
        prisoner,
        template,
        target_status=target_status,
    )
    guest = Guest.objects.create(**guest_kwargs)
    if has_snapshot:
        _restore_guest_skills_from_snapshot(guest, prisoner.guest_snapshot)
    else:
        grant_template_skills(guest)

    if target_status == GuestStatus.IDLE:
        ensure_auto_training(guest)

    prisoner.status = JailPrisoner.Status.RETURNED
    prisoner.return_expires_at = None
    prisoner.save(update_fields=["status", "return_expires_at"])
    recruit_world_unique_prisoner(unique_state, guest)
    return guest


def _build_return_mail_copy(
    *,
    reason: str,
    guest_name: str,
    level: int,
    captor_name: str,
    expires_at: datetime | None,
    is_unique: bool,
    duplicate_blocked: bool,
) -> tuple[str, str]:
    if reason == "rescue":
        title = "门客营救归还（待领取）"
        lead = f"你方已从庄园「{captor_name}」的监牢中成功解救门客「{guest_name}」（{level}级），其原等级与技能均已完整保留。"
    else:
        title = "门客释放归还（待领取）"
        lead = f"庄园「{captor_name}」已释放你方门客「{guest_name}」（{level}级），其原等级与技能均已完整保留。"

    if duplicate_blocked:
        reason_note = f"因庄园当前已拥有同名或同系门客「{guest_name}」，暂无法直接入驻，已通过消息附件暂存。"
    elif is_unique:
        reason_note = "因聚贤庄位置已满（全服唯一门客不可入驻逍遥山庄），已通过消息附件暂存。"
    else:
        reason_note = "因聚贤庄与逍遥山庄均已满员，已通过消息附件暂存。"

    hold_hours = int(PVPConstants.JAIL_RETURN_ATTACHMENT_HOLD_HOURS)
    action_hint = "先处理重复门客后再领取附件" if duplicate_blocked else "腾出空位并领取附件"
    if expires_at is not None:
        expires_display = timezone.localtime(expires_at).strftime("%Y-%m-%d %H:%M")
        expiry_note = f"请于 {expires_display}（{hold_hours}小时内）{action_hint}；逾期未领将自动释放" + (
            "并重归在野。" if is_unique else "。"
        )
    else:
        expiry_note = f"请于 {hold_hours} 小时内{action_hint}；逾期未领将自动释放" + (
            "并重归在野。" if is_unique else "。"
        )
    return title, f"{lead}\n\n{reason_note}{expiry_note}"


def _send_direct_return_notice(
    manor: Manor,
    *,
    reason: str,
    guest_name: str,
    level: int,
    captor_name: str,
    destination: str,
) -> Message:
    place = "聚贤庄" if destination == RETURN_DESTINATION_MANOR else "逍遥山庄"
    if reason == "rescue":
        title = "门客营救归还通知"
        body = f"你方已从庄园「{captor_name}」的监牢中成功解救门客「{guest_name}」（{level}级），原等级与技能完整保留，现已自动归入你的{place}。"
    else:
        title = "门客释放归还通知"
        body = f"庄园「{captor_name}」已释放你方门客「{guest_name}」（{level}级），原等级与技能完整保留，现已自动归入你的{place}。"
    return create_message(
        manor=manor,
        kind=Message.Kind.SYSTEM,
        title=title,
        body=body,
    )


def deliver_prisoner_back_to_original_manor_locked(
    prisoner: JailPrisoner,
    *,
    reason: str,
    now: datetime | None = None,
    locked_original_manor: Manor | None = None,
    skip_locked_original_manor: bool = False,
    send_direct_notice: bool = True,
) -> PrisonerReturnResult:
    """将关押中的俘虏按「聚贤庄 -> 逍遥山庄 -> 邮件附件」归还原主。

    调用方必须已在 ``transaction.atomic()`` 内锁定 ``prisoner``。
    """
    current_time = _normalize_utc(now)
    captor_name = getattr(getattr(prisoner, "captor", None), "display_name", "对手")
    if BotProfile.objects.filter(manor_id=prisoner.original_manor_id).exists():
        prisoner.status = JailPrisoner.Status.RELEASED
        prisoner.return_expires_at = None
        prisoner.save(update_fields=["status", "return_expires_at"])
        release_world_unique_prisoners([prisoner.pk])
        return PrisonerReturnResult(prisoner=prisoner, destination=RETURN_DESTINATION_RELEASED_BOT)

    target_manor = locked_original_manor
    if target_manor is None:
        manor_qs = Manor.objects.filter(pk=prisoner.original_manor_id)
        if skip_locked_original_manor and connection.features.has_select_for_update_skip_locked:
            target_manor = manor_qs.select_for_update(skip_locked=True).first()
        else:
            target_manor = manor_qs.select_for_update().first()

    template = resolve_return_template(prisoner)
    is_unique = is_world_unique_template(template)
    duplicate_blocked = False
    if target_manor is not None:
        duplicate_blocked = has_non_repeatable_duplicate_guest(target_manor, template)
        if not duplicate_blocked:
            if target_manor.active_guest_count < target_manor.guest_capacity:
                guest = restore_guest_from_prisoner_locked(
                    target_manor,
                    prisoner,
                    target_status=GuestStatus.IDLE,
                )
                notice = (
                    _send_direct_return_notice(
                        target_manor,
                        reason=reason,
                        guest_name=guest.display_name,
                        level=guest.level,
                        captor_name=captor_name,
                        destination=RETURN_DESTINATION_MANOR,
                    )
                    if send_direct_notice
                    else None
                )
                return PrisonerReturnResult(
                    prisoner=prisoner,
                    destination=RETURN_DESTINATION_MANOR,
                    guest=guest,
                    message=notice,
                )
            if (
                not is_unique
                and target_manor.guests.filter(status=GuestStatus.VACATION).count() < target_manor.xiaoyao_capacity
            ):
                guest = restore_guest_from_prisoner_locked(
                    target_manor,
                    prisoner,
                    target_status=GuestStatus.VACATION,
                )
                notice = (
                    _send_direct_return_notice(
                        target_manor,
                        reason=reason,
                        guest_name=guest.display_name,
                        level=guest.level,
                        captor_name=captor_name,
                        destination=RETURN_DESTINATION_XIAOYAO,
                    )
                    if send_direct_notice
                    else None
                )
                return PrisonerReturnResult(
                    prisoner=prisoner,
                    destination=RETURN_DESTINATION_XIAOYAO,
                    guest=guest,
                    message=notice,
                )

    original_manor = target_manor or prisoner.original_manor
    unique_state = lock_world_unique_prisoner(prisoner)
    expires_at = current_time + timedelta(hours=int(PVPConstants.JAIL_RETURN_ATTACHMENT_HOLD_HOURS))
    snapshot = prisoner.guest_snapshot if isinstance(prisoner.guest_snapshot, dict) else {}
    level = max(1, int(snapshot.get("level", prisoner.original_level) or 1))
    guest_name = (
        str(snapshot.get("custom_name") or prisoner.original_guest_name or template.name).strip() or template.name
    )
    skill_names = _snapshot_skill_names(snapshot, template)
    title, body = _build_return_mail_copy(
        reason=reason,
        guest_name=guest_name,
        level=level,
        captor_name=captor_name,
        expires_at=expires_at,
        is_unique=is_unique,
        duplicate_blocked=duplicate_blocked,
    )
    attachment_payload = {
        "guest_return": {
            "prisoner_id": int(prisoner.pk),
            "guest_name": guest_name,
            "level": level,
            "rarity": str(template.rarity),
            "rarity_label": str(template.get_rarity_display()),
            "template_key": str(template.key),
            "skills": skill_names,
            "is_world_unique": is_unique,
            "reason": reason,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "expired": False,
        }
    }
    mail_message = create_message(
        manor=original_manor,
        kind=Message.Kind.SYSTEM,
        title=title,
        body=body,
        attachments=attachment_payload,
    )
    from gameplay.services.raid.combat.anti_farm import append_prior_captor_to_snapshot

    snapshot_updated = append_prior_captor_to_snapshot(prisoner, now=current_time)
    prisoner.captor = original_manor
    prisoner.status = JailPrisoner.Status.PENDING_RETURN
    prisoner.return_expires_at = expires_at
    prisoner.return_message = mail_message
    update_fields = ["captor", "status", "return_expires_at", "return_message"]
    if snapshot_updated:
        update_fields.append("guest_snapshot")
    prisoner.save(update_fields=update_fields)
    transfer_world_unique_prisoner(unique_state, original_manor)
    return PrisonerReturnResult(
        prisoner=prisoner,
        destination=RETURN_DESTINATION_MAIL,
        message=mail_message,
        expires_at=expires_at,
    )


def mark_return_message_expired_locked(message: Message | None) -> None:
    if message is None:
        return
    attachments = dict(message.attachments or {})
    guest_return = attachments.get("guest_return")
    if isinstance(guest_return, dict):
        if not guest_return.get("expired"):
            updated_guest_return = {**guest_return, "expired": True}
            attachments["guest_return"] = updated_guest_return
            message.attachments = attachments
            message.is_deletion_protected = message_has_protected_attachments(
                attachments,
                is_claimed=message.is_claimed,
            )
            message.save(update_fields=["attachments", "is_deletion_protected"])


def expire_pending_return_prisoner_locked(
    prisoner: JailPrisoner,
    *,
    now: datetime | None = None,
    locked_message: Message | None = None,
) -> bool:
    """将已超过 24 小时保留期的待领取归还囚徒自动释放。"""
    if prisoner.status != JailPrisoner.Status.PENDING_RETURN:
        return False
    current_time = _normalize_utc(now)
    if prisoner.return_expires_at is None or _normalize_utc(prisoner.return_expires_at) > current_time:
        return False

    prisoner.status = JailPrisoner.Status.RELEASED
    prisoner.save(update_fields=["status"])
    release_world_unique_prisoners([prisoner.pk])
    release_qiannv_guest_obtained_for_manor_ids([(int(prisoner.original_manor_id), str(prisoner.guest_template.key))])
    if prisoner.return_message_id:
        if locked_message is not None and int(locked_message.pk) == int(prisoner.return_message_id):
            mark_return_message_expired_locked(locked_message)
        else:
            msg_qs = Message.objects.filter(pk=prisoner.return_message_id)
            if connection.features.has_select_for_update_skip_locked:
                msg_qs = msg_qs.select_for_update(skip_locked=True)
            else:
                msg_qs = msg_qs.select_for_update()
            mark_return_message_expired_locked(msg_qs.first())
    return True


def expire_pending_return_for_message_if_needed(message_id: int, *, now: datetime | None = None) -> bool:
    """在独立事务中检查并落地已过期的门客归还附件，避免外层异常回滚过期状态。"""
    current_time = _normalize_utc(now)
    with transaction.atomic():
        locked_msg = Message.objects.select_for_update().filter(pk=message_id).first()
        if locked_msg is None or locked_msg.is_claimed:
            return False
        attachments = locked_msg.attachments if isinstance(locked_msg.attachments, dict) else {}
        guest_return = attachments.get("guest_return")
        if not isinstance(guest_return, dict):
            return False
        if guest_return.get("expired"):
            return True
        raw_prisoner_id = guest_return.get("prisoner_id")
        if isinstance(raw_prisoner_id, bool) or not isinstance(raw_prisoner_id, int) or raw_prisoner_id <= 0:
            return False
        prisoner = (
            JailPrisoner.objects.select_for_update(of=self_lock_targets())
            .select_related("guest_template")
            .filter(pk=raw_prisoner_id)
            .first()
        )
        if prisoner is None:
            mark_return_message_expired_locked(locked_msg)
            return True
        if prisoner.status == JailPrisoner.Status.RELEASED:
            mark_return_message_expired_locked(locked_msg)
            return True
        if prisoner.status == JailPrisoner.Status.PENDING_RETURN:
            if prisoner.return_expires_at is not None and _normalize_utc(prisoner.return_expires_at) <= current_time:
                prisoner.status = JailPrisoner.Status.RELEASED
                prisoner.save(update_fields=["status"])
                release_world_unique_prisoners([prisoner.pk])
                release_qiannv_guest_obtained_for_manor_ids(
                    [(int(prisoner.original_manor_id), str(prisoner.guest_template.key))]
                )
                mark_return_message_expired_locked(locked_msg)
                return True
        return False


def claim_pending_return_prisoner_locked(
    locked_manor: Manor,
    prisoner_id: int,
    *,
    now: datetime | None = None,
) -> tuple[Guest, str]:
    """在已锁定 Manor 与 Message 的事务内领取暂存的归还门客。"""
    current_time = _normalize_utc(now)
    prisoner = (
        JailPrisoner.objects.select_for_update(of=self_lock_targets())
        .select_related("guest_template")
        .filter(pk=prisoner_id, original_manor=locked_manor)
        .first()
    )
    if prisoner is None:
        raise JailError("归还门客记录不存在或已失效")
    if prisoner.status == JailPrisoner.Status.RETURNED:
        raise JailError("该门客已领取归队")
    if prisoner.status != JailPrisoner.Status.PENDING_RETURN:
        raise JailError("该归还记录已失效，无法领取")
    if prisoner.return_expires_at is not None and _normalize_utc(prisoner.return_expires_at) <= current_time:
        raise JailError(f"归还附件已超过 {int(PVPConstants.JAIL_RETURN_ATTACHMENT_HOLD_HOURS)} 小时，门客已自动释放")

    template = resolve_return_template(prisoner)
    is_unique = is_world_unique_template(template)
    if has_non_repeatable_duplicate_guest(locked_manor, template):
        raise JailError(f"庄园已拥有同名或同系门客「{prisoner.display_name}」，请先处理重复门客后再领取")

    if locked_manor.active_guest_count < locked_manor.guest_capacity:
        guest = restore_guest_from_prisoner_locked(
            locked_manor,
            prisoner,
            target_status=GuestStatus.IDLE,
        )
        return guest, RETURN_DESTINATION_MANOR

    if (
        not is_unique
        and locked_manor.guests.filter(status=GuestStatus.VACATION).count() < locked_manor.xiaoyao_capacity
    ):
        guest = restore_guest_from_prisoner_locked(
            locked_manor,
            prisoner,
            target_status=GuestStatus.VACATION,
        )
        return guest, RETURN_DESTINATION_XIAOYAO

    if is_unique:
        raise GameError("聚贤庄位置已满（全服唯一门客不可入驻逍遥山庄），请先腾出空位后再领取")
    raise GameError("聚贤庄与逍遥山庄均已满员，请先腾出空位后再领取")


PERMANENT_BAN_APPEAL_HOLD_DAYS = 14


def _load_currently_banned_manor_ids(manor_ids: set[int], *, now: datetime) -> set[int]:
    """返回临时封禁中或处于申诉窗（默认 14 天）内永久封禁的收件庄园 ID。

    超过申诉窗的永久封禁账号照常释放待归还门客，避免全服唯一门客被永久锁死。
    """
    if not manor_ids:
        return set()
    banned_ids: set[int] = set()
    permanent_manor_by_user_id: dict[int, int] = {}
    for manor in (
        Manor.objects.filter(pk__in=manor_ids)
        .select_related("user")
        .only("pk", "user_id", "user__is_staff", "user__is_superuser", "user__ban_status", "user__banned_until")
    ):
        owner = manor.user
        if owner is None or owner.is_staff or owner.is_superuser:
            continue
        if not (hasattr(owner, "is_currently_banned") and owner.is_currently_banned(now=now)):
            continue
        if owner.ban_status == owner.BanStatus.TEMPORARY:
            banned_ids.add(int(manor.pk))
        elif owner.ban_status == owner.BanStatus.PERMANENT and owner.pk:
            permanent_manor_by_user_id[int(owner.pk)] = int(manor.pk)

    if permanent_manor_by_user_id:
        from accounts.models import AccountSanction

        appeal_cutoff = now - timedelta(days=PERMANENT_BAN_APPEAL_HOLD_DAYS)
        recent_perm_user_ids = set(
            AccountSanction.objects.filter(
                user_id__in=permanent_manor_by_user_id.keys(),
                status=AccountSanction.Status.ACTIVE,
                action_type__in=(
                    AccountSanction.ActionType.ALT_BAN,
                    AccountSanction.ActionType.MANUAL_BAN,
                ),
                expires_at__isnull=True,
                starts_at__gt=appeal_cutoff,
            ).values_list("user_id", flat=True)
        )
        for user_id in recent_perm_user_ids:
            banned_ids.add(permanent_manor_by_user_id[int(user_id)])
    return banned_ids


def cleanup_expired_pending_return_prisoners(
    *,
    as_of: datetime | None = None,
    batch_size: int = 100,
    max_batches: int = 100,
) -> int:
    """定时清理超过 24 小时未领取的待归还门客附件并释放唯一身份。

    严格遵循 ``Message(pk ASC) -> JailPrisoner(pk ASC)`` 锁序（全局
    ``Manor -> Message(pk ASC) -> JailPrisoner(pk ASC)`` 的子序），避免与
    邮件领取和详情过期检查形成 AB-BA 死锁。
    """
    current_time = _normalize_utc(as_of)
    normalized_batch_size = max(1, int(batch_size))
    use_skip_locked = connection.features.has_select_for_update_skip_locked
    total_released = 0
    last_prisoner_id = 0
    for _ in range(max(1, int(max_batches))):
        candidate_rows = list(
            JailPrisoner.objects.filter(
                status=JailPrisoner.Status.PENDING_RETURN,
                return_expires_at__lte=current_time,
                pk__gt=last_prisoner_id,
            )
            .order_by("pk")
            .values_list("pk", "return_message_id", "original_manor_id")[:normalized_batch_size]
        )
        if not candidate_rows:
            break
        last_prisoner_id = int(candidate_rows[-1][0])
        banned_manor_ids = _load_currently_banned_manor_ids(
            {int(manor_id) for _pid, _msg_id, manor_id in candidate_rows if manor_id is not None},
            now=current_time,
        )
        active_candidate_rows = [
            (pid, msg_id)
            for pid, msg_id, manor_id in candidate_rows
            if manor_id is None or int(manor_id) not in banned_manor_ids
        ]
        if not active_candidate_rows:
            if len(candidate_rows) < normalized_batch_size:
                break
            continue
        candidate_message_ids = sorted({int(msg_id) for _pid, msg_id in active_candidate_rows if msg_id is not None})

        with transaction.atomic():
            existing_message_ids: set[int] = set()
            locked_messages_by_id: dict[int, Message] = {}
            if candidate_message_ids:
                existing_message_ids = set(
                    Message.objects.filter(pk__in=candidate_message_ids).values_list("pk", flat=True)
                )
                if existing_message_ids:
                    msg_qs = Message.objects.filter(pk__in=sorted(existing_message_ids)).order_by("pk")
                    msg_qs = (
                        msg_qs.select_for_update(skip_locked=True) if use_skip_locked else msg_qs.select_for_update()
                    )
                    locked_messages_by_id = {int(msg.pk): msg for msg in msg_qs}

            eligible_prisoner_ids = sorted(
                int(prisoner_id)
                for prisoner_id, msg_id in active_candidate_rows
                if msg_id is None or int(msg_id) not in existing_message_ids or int(msg_id) in locked_messages_by_id
            )
            if eligible_prisoner_ids:
                prisoner_qs = (
                    JailPrisoner.objects.filter(
                        pk__in=eligible_prisoner_ids,
                        status=JailPrisoner.Status.PENDING_RETURN,
                        return_expires_at__lte=current_time,
                    )
                    .select_related("guest_template")
                    .order_by("pk")
                )
                prisoner_qs = (
                    prisoner_qs.select_for_update(of=self_lock_targets(), skip_locked=True)
                    if use_skip_locked
                    else prisoner_qs.select_for_update(of=self_lock_targets())
                )
                prisoners = list(prisoner_qs)
                if prisoners:
                    released_ids = [int(prisoner.pk) for prisoner in prisoners]
                    qiannv_by_id = {
                        int(prisoner.pk): (int(prisoner.original_manor_id), str(prisoner.guest_template.key))
                        for prisoner in prisoners
                    }
                    released_count = int(
                        JailPrisoner.objects.filter(
                            pk__in=released_ids,
                            status=JailPrisoner.Status.PENDING_RETURN,
                        ).update(status=JailPrisoner.Status.RELEASED)
                    )
                    if released_count > 0:
                        actual_released_ids = (
                            released_ids
                            if released_count == len(released_ids)
                            else list(
                                JailPrisoner.objects.filter(
                                    pk__in=released_ids,
                                    status=JailPrisoner.Status.RELEASED,
                                ).values_list("pk", flat=True)
                            )
                        )
                        actual_released_id_set = {int(prisoner_id) for prisoner_id in actual_released_ids}
                        release_world_unique_prisoners(actual_released_ids)
                        release_qiannv_guest_obtained_for_manor_ids(
                            entry
                            for prisoner_id, entry in qiannv_by_id.items()
                            if prisoner_id in actual_released_id_set
                        )
                    for msg_id in sorted(
                        {
                            int(prisoner.return_message_id)
                            for prisoner in prisoners
                            if prisoner.return_message_id is not None
                            and int(prisoner.return_message_id) in locked_messages_by_id
                        }
                    ):
                        msg = locked_messages_by_id[msg_id]
                        if not msg.is_claimed:
                            mark_return_message_expired_locked(msg)
                    total_released += released_count

        if len(candidate_rows) < normalized_batch_size:
            break
    return total_released
