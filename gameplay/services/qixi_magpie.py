"""七夕鹊桥搭桥进度累计与织女召唤服务。"""

from __future__ import annotations

import logging
import random
from collections.abc import Iterable, Mapping
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from core.exceptions import GuestAlreadyOwnedError, GuestError, GuestNotFoundError
from gameplay.models import Manor, QixiMagpieProgress, QixiMagpieProgressLog
from gameplay.services.inventory.guest_summon import ensure_guest_capacity
from guests.constants import NING_KEY, RARITY_CONVERSION_TEMPLATE_KEY_PREFIX

logger = logging.getLogger(__name__)
QIUXI_MISSION_KEY = "qiuxi_duan_queqiao"
NIULANG_TEMPLATE_KEY = "orig_niulang"
ZHINV_TEMPLATE_KEY = "orig_zhinv"
NIULANG_SKILL_KEY = "niulang_star_magpie"
NIULANG_SKILL_NAME = "星河唤鹊"
ZHINV_SKILL_KEY = "zhinv_cloud_brocade"

QIXI_MAGPIE_TARGET_PROGRESS = 500
QIXI_MAGPIE_MAX_TRIGGERS_PER_BATTLE = 3
QIXI_MAGPIE_QIUXI_PER_TRIGGER = 2
QIXI_MAGPIE_DEFAULT_PER_TRIGGER = 1


def _resolve_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _story_skill_triggers(
    report: Any,
    *,
    attacker_manor_id: int | None = None,
    defender_manor_id: int | None = None,
    owner_entry_manor_map: Mapping[int, int] | None = None,
    allowed_sides: Iterable[str] | None = None,
) -> tuple[dict[int, int], dict[int, int]]:
    """一次扫描战报，分别统计「星河唤鹊」与「浩然正气」。

    按每个顶层行动事件计数，确保多目标技能单次发动只计 1 次，且均未发动时零数据库查询。
    """

    rounds = getattr(report, "rounds", None)
    if not isinstance(rounds, list) or not rounds:
        return {}, {}

    allowed_side_set = set(allowed_sides) if allowed_sides is not None else None
    matched_events: list[tuple[str, int | None, int | None, bool]] = []
    guest_ids_to_lookup: set[int] = set()

    for round_data in rounds:
        if not isinstance(round_data, Mapping):
            continue
        events = round_data.get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, Mapping):
                continue
            actor_template_key = str(event.get("actor_template_key") or "")
            skills = event.get("skills")
            if not isinstance(skills, (list, tuple)):
                continue
            if actor_template_key == NING_KEY:
                is_ning = True
                if "浩然正气" not in skills:
                    continue
            elif actor_template_key == NIULANG_TEMPLATE_KEY:
                is_ning = False
                if NIULANG_SKILL_NAME not in skills:
                    continue
            elif actor_template_key.startswith(RARITY_CONVERSION_TEMPLATE_KEY_PREFIX):
                if "浩然正气" in skills:
                    is_ning = True
                elif NIULANG_SKILL_NAME in skills:
                    is_ning = False
                else:
                    continue
            else:
                continue
            side = str(event.get("side") or "")
            if allowed_side_set is not None and side not in allowed_side_set:
                continue
            owner_entry_id = _resolve_positive_int(event.get("actor_owner_entry_id"))
            guest_id = _resolve_positive_int(event.get("actor_guest_id"))
            if owner_entry_id is None or owner_entry_manor_map is None or owner_entry_id not in owner_entry_manor_map:
                if guest_id is not None:
                    guest_ids_to_lookup.add(guest_id)
            matched_events.append((side, owner_entry_id, guest_id, is_ning))

    if not matched_events:
        return {}, {}

    guest_manor_map: dict[int, int] = {}
    if guest_ids_to_lookup:
        from guests.models import Guest

        for guest_pk, manor_pk in Guest.objects.filter(pk__in=guest_ids_to_lookup).values_list("pk", "manor_id"):
            if manor_pk:
                guest_manor_map[int(guest_pk)] = int(manor_pk)

    magpies: dict[int, int] = {}
    energy: dict[int, int] = {}
    for side, owner_entry_id, guest_id, is_ning in matched_events:
        resolved_manor_id: int | None = None
        if owner_entry_id is not None and owner_entry_manor_map is not None:
            resolved_manor_id = _resolve_positive_int(owner_entry_manor_map.get(owner_entry_id))
        if resolved_manor_id is None and guest_id is not None:
            resolved_manor_id = guest_manor_map.get(guest_id)
        if resolved_manor_id is None:
            if side == "attacker":
                resolved_manor_id = _resolve_positive_int(attacker_manor_id)
            elif side == "defender":
                resolved_manor_id = _resolve_positive_int(defender_manor_id)
        if resolved_manor_id is None:
            continue
        counts = energy if is_ning else magpies
        counts[resolved_manor_id] = counts.get(resolved_manor_id, 0) + 1

    return magpies, energy


def extract_niulang_skill_triggers_from_report(report: Any, **kwargs) -> dict[int, int]:
    return _story_skill_triggers(report, **kwargs)[0]


def _get_or_create_progress_locked(manor_id: int) -> QixiMagpieProgress:
    existing = QixiMagpieProgress.objects.select_for_update().filter(manor_id=manor_id).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            return QixiMagpieProgress.objects.create(manor_id=manor_id, progress=0)
    except IntegrityError:
        return QixiMagpieProgress.objects.select_for_update().get(manor_id=manor_id)


def record_qixi_magpie_progress_from_report(
    report: Any,
    *,
    per_trigger: int = QIXI_MAGPIE_DEFAULT_PER_TRIGGER,
    energy_multiplier: int = 1,
    source_key: str | None = None,
    attacker_manor_id: int | None = None,
    defender_manor_id: int | None = None,
    owner_entry_manor_map: Mapping[int, int] | None = None,
    allowed_sides: Iterable[str] | None = None,
) -> dict[int, int]:
    """根据正式战斗战报累加各参战庄园的鹊桥进度。

    规则：
    - 仅统计牛郎发动「星河唤鹊」次数，单场最多计 3 次；
    - 《秋夕断鹊桥》每次 +2，其余战斗每次 +1；
    - 已持有织女的庄园或已达 500 上限时不再累加；
    - 传入 source_key 时通过唯一约束保证同战报幂等。
    """

    if per_trigger <= 0:
        return {}

    triggers_by_manor, energy = _story_skill_triggers(
        report,
        attacker_manor_id=attacker_manor_id,
        defender_manor_id=defender_manor_id,
        owner_entry_manor_map=owner_entry_manor_map,
        allowed_sides=allowed_sides,
    )
    if energy:
        from .qiannv import record_energy

        record_energy(energy, source_key, energy_multiplier)
    if not triggers_by_manor:
        return {}

    from guests.models import Guest

    normalized_source = (source_key or "").strip()[:96] or None
    manor_ids = sorted(triggers_by_manor.keys())
    owned_zhinv_manor_ids = set(
        Guest.objects.filter(manor_id__in=manor_ids)
        .filter(Q(template__key=ZHINV_TEMPLATE_KEY) | Q(guest_skills__skill__key=ZHINV_SKILL_KEY))
        .values_list("manor_id", flat=True)
    )
    existing_manor_ids = set(Manor.objects.filter(pk__in=manor_ids).values_list("pk", flat=True))

    applied: dict[int, int] = {}
    with transaction.atomic():
        for manor_id in manor_ids:
            if manor_id not in existing_manor_ids or manor_id in owned_zhinv_manor_ids:
                continue
            effective_triggers = min(int(triggers_by_manor[manor_id]), QIXI_MAGPIE_MAX_TRIGGERS_PER_BATTLE)
            delta = effective_triggers * int(per_trigger)
            if delta <= 0:
                continue

            progress_obj = _get_or_create_progress_locked(manor_id)
            if progress_obj.progress >= QIXI_MAGPIE_TARGET_PROGRESS:
                continue

            if normalized_source is not None:
                try:
                    with transaction.atomic():
                        QixiMagpieProgressLog.objects.create(
                            manor_id=manor_id,
                            source_key=normalized_source,
                            triggers=effective_triggers,
                            delta=delta,
                        )
                except IntegrityError:
                    continue

            new_progress = min(QIXI_MAGPIE_TARGET_PROGRESS, int(progress_obj.progress) + delta)
            actual_delta = new_progress - int(progress_obj.progress)
            if actual_delta <= 0:
                continue
            progress_obj.progress = new_progress
            progress_obj.save(update_fields=["progress", "updated_at"])
            applied[manor_id] = actual_delta

    return applied


def _is_niulang_guest(guest: Any) -> bool:
    template = getattr(guest, "template", None)
    if template is not None and str(getattr(template, "key", "") or "") == NIULANG_TEMPLATE_KEY:
        return True
    guest_skills = getattr(guest, "guest_skills", None)
    if guest_skills is not None:
        return any(str(getattr(record.skill, "key", "") or "") == NIULANG_SKILL_KEY for record in guest_skills.all())
    return False


def get_qixi_magpie_skill_panel_context(manor: Manor, guest: Any) -> dict[str, Any] | None:
    """返回牛郎门客详情页技能区展示的鹊桥进度与召唤状态上下文。"""

    if not _is_niulang_guest(guest):
        return None

    has_zhinv = (
        manor.guests.filter(Q(template__key=ZHINV_TEMPLATE_KEY) | Q(guest_skills__skill__key=ZHINV_SKILL_KEY))
        .distinct()
        .exists()
    )
    progress_obj = QixiMagpieProgress.objects.filter(manor=manor).first()
    current = min(QIXI_MAGPIE_TARGET_PROGRESS, int(progress_obj.progress)) if progress_obj is not None else 0
    summoned_count = int(progress_obj.summoned_count) if progress_obj is not None else 0

    return {
        "skill_key": NIULANG_SKILL_KEY,
        "progress": current,
        "target": QIXI_MAGPIE_TARGET_PROGRESS,
        "percent": min(100, int(current * 100 // QIXI_MAGPIE_TARGET_PROGRESS)),
        "has_zhinv": has_zhinv,
        "can_summon": (not has_zhinv) and current >= QIXI_MAGPIE_TARGET_PROGRESS,
        "summoned_count": summoned_count,
    }


def summon_zhinv_from_magpie_bridge(manor: Manor, niulang_guest_id: int) -> Any:
    """在鹊桥进度满 500 时，于牛郎技能处手动召唤紫色门客「织女」。"""

    from guests.models import GuestTemplate
    from guests.services.recruitment_guests import build_recruitment_custom_name, create_guest_from_template
    from guests.services.training import ensure_auto_training

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().filter(pk=manor.pk).first()
        if locked_manor is None:
            raise GuestNotFoundError("未找到庄园")

        niulang = (
            locked_manor.guests.select_related("template")
            .filter(pk=niulang_guest_id)
            .filter(Q(template__key=NIULANG_TEMPLATE_KEY) | Q(guest_skills__skill__key=NIULANG_SKILL_KEY))
            .distinct()
            .first()
        )
        if niulang is None:
            raise GuestNotFoundError("未找到牛郎门客")
        if not niulang.guest_skills.filter(skill__key=NIULANG_SKILL_KEY).exists():
            raise GuestError("牛郎尚未掌握「星河唤鹊」，无法召唤织女")

        zhinv_template = GuestTemplate.objects.filter(key=ZHINV_TEMPLATE_KEY).first()
        if zhinv_template is None:
            logger.error("Qixi Zhinv guest template missing: key=%s", ZHINV_TEMPLATE_KEY)
            raise GuestError("织女暂未开放召唤，请稍后重试或联系客服")

        if (
            locked_manor.guests.filter(
                Q(template__key=ZHINV_TEMPLATE_KEY) | Q(guest_skills__skill__key=ZHINV_SKILL_KEY)
            )
            .distinct()
            .exists()
        ):
            raise GuestAlreadyOwnedError(zhinv_template)

        progress_obj = _get_or_create_progress_locked(locked_manor.pk)
        if int(progress_obj.progress) < QIXI_MAGPIE_TARGET_PROGRESS:
            raise GuestError(
                f"鹊桥进度尚未攒满（当前 {progress_obj.progress}/{QIXI_MAGPIE_TARGET_PROGRESS}），暂不可召唤织女"
            )

        ensure_guest_capacity(locked_manor)

        summon_rng = random.Random()
        custom_name = build_recruitment_custom_name(zhinv_template, summon_rng)
        zhinv = create_guest_from_template(
            manor=locked_manor,
            template=zhinv_template,
            custom_name=custom_name,
            rng=summon_rng,
            assign_fallback_avatar=True,
        )
        ensure_auto_training(zhinv)

        progress_obj.progress = 0
        progress_obj.summoned_count = int(progress_obj.summoned_count) + 1
        progress_obj.last_summoned_at = timezone.now()
        progress_obj.save(update_fields=["progress", "summoned_count", "last_summoned_at", "updated_at"])
        QixiMagpieProgressLog.objects.filter(manor=locked_manor).delete()

        return zhinv
