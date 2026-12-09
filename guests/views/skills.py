"""
门客技能视图：学习技能、遗忘技能
"""

from __future__ import annotations

import logging
from typing import Tuple

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.config import GUEST
from core.exceptions import GameError, GuestItemConfigurationError, GuestSkillNotFoundError
from core.utils.rate_limit import rate_limit_redirect
from core.utils.validation import safe_positive_int, safe_redirect_url, sanitize_error_message

from ..models import Guest, GuestStatus, Skill
from ..services.skills import collect_unmet_skill_requirements, forget_guest_skill, learn_guest_skill

logger = logging.getLogger(__name__)
MAX_GUEST_SKILL_SLOTS = int(GUEST.MAX_SKILL_SLOTS)


def _get_guest_and_next_url(request, pk: int):
    from gameplay.services.manor.core import get_manor

    manor = get_manor(request.user)
    guest = get_object_or_404(Guest.objects.for_manor(manor).with_template(), pk=pk)
    default_url = reverse("guests:detail", args=[guest.pk])
    next_url = safe_redirect_url(request, request.POST.get("next"), default_url)
    return manor, guest, next_url


def _get_skill_book_inventory_item(manor, item_id: int):
    from gameplay.models import InventoryItem, ItemTemplate

    return get_object_or_404(
        manor.inventory_items.select_related("template"),
        pk=item_id,
        template__effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )


def _resolve_skill_from_inventory_item(inventory_item) -> Skill | None:
    payload = inventory_item.template.effect_payload
    if not isinstance(payload, dict):
        raise GuestItemConfigurationError("技能书配置有误")
    raw_skill_key = payload.get("skill_key", "")
    if not isinstance(raw_skill_key, str):
        raise GuestItemConfigurationError("技能书配置有误")
    skill_key = raw_skill_key.strip()
    if not skill_key:
        return None
    return Skill.objects.filter(key=skill_key).first()


def _validate_learn_skill_preconditions(guest: Guest, skill: Skill) -> Tuple[str, str] | None:
    if guest.status != GuestStatus.IDLE:
        return "error", f"{guest.display_name} 当前非空闲状态，无法学习技能"

    if guest.guest_skills.filter(skill=skill).exists():
        return "warning", f"{guest.display_name} 已掌握 {skill.name}"

    if guest.guest_skills.count() >= MAX_GUEST_SKILL_SLOTS:
        return "error", "技能位已满"

    unmet = collect_unmet_skill_requirements(guest, skill)
    if unmet:
        return "error", f"学习条件不足：{'，'.join(unmet)}"

    return None


def _persist_skill_learning(guest: Guest, skill: Skill, inventory_item) -> None:
    learn_guest_skill(guest, skill, inventory_item)


def _persist_skill_forget(guest: Guest, guest_skill_id: int) -> str:
    return forget_guest_skill(guest, guest_skill_id)


@login_required
@require_POST
@rate_limit_redirect("guest_skill_learn", limit=60, window_seconds=60)
def learn_skill_view(request, pk: int):
    """
    学习技能视图

    由于有大量验证逻辑，保持手动错误处理以保持代码清晰
    但使用 manager 方法简化查询
    """
    manor, guest, next_url = _get_guest_and_next_url(request, pk)

    item_id = request.POST.get("item_id")
    item_id_int = safe_positive_int(item_id, default=None)
    if item_id_int is None:
        messages.error(request, "请选择技能书")
        return redirect(next_url)

    inventory_item = _get_skill_book_inventory_item(manor, item_id_int)
    try:
        skill = _resolve_skill_from_inventory_item(inventory_item)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
        return redirect(next_url)
    if skill is None:
        messages.error(request, "技能书配置有误")
        return redirect(next_url)

    precondition_error = _validate_learn_skill_preconditions(guest, skill)
    if precondition_error is not None:
        level, message = precondition_error
        if level == "warning":
            messages.warning(request, message)
        else:
            messages.error(request, message)
        return redirect(next_url)

    try:
        _persist_skill_learning(guest, skill, inventory_item)
        messages.success(request, f"{guest.display_name} 习得 {skill.name}")
    except GameError as exc:
        logger.warning(
            "Skill learn rejected: manor_id=%s user_id=%s guest_id=%s item_id=%s skill_key=%s error=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            getattr(guest, "id", None),
            item_id_int,
            getattr(skill, "key", None),
            exc,
        )
        messages.error(request, sanitize_error_message(exc))
    except DatabaseError as exc:
        logger.exception(
            "Unexpected skill learn database error: manor_id=%s user_id=%s guest_id=%s item_id=%s skill_key=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            getattr(guest, "id", None),
            item_id_int,
            getattr(skill, "key", None),
        )
        messages.error(request, sanitize_error_message(exc))
    return redirect(next_url)


@login_required
@require_POST
@rate_limit_redirect("guest_skill_forget", limit=20, window_seconds=60)
def forget_skill_view(request, pk: int):
    """
    遗忘技能视图

    使用统一装饰器处理错误
    """
    from gameplay.services.manor.core import get_manor

    manor = get_manor(request.user)

    try:
        # 使用 manager 方法获取门客，避免重复的 select_related
        guest = get_object_or_404(Guest.objects.for_manor(manor).with_template(), pk=pk)

        guest_skill_id = safe_positive_int(request.POST.get("guest_skill_id"), default=None)
        if guest_skill_id is None:
            raise GuestSkillNotFoundError("未指定技能")

        skill_name = _persist_skill_forget(guest, guest_skill_id)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
        return redirect("guests:detail", pk=pk)
    except DatabaseError as exc:
        logger.exception(
            "Unexpected skill forget database error: manor_id=%s user_id=%s guest_id=%s guest_skill_id=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            pk,
            request.POST.get("guest_skill_id"),
        )
        messages.error(request, sanitize_error_message(exc))
        return redirect("guests:detail", pk=pk)

    messages.info(request, f"{guest.display_name} 已遗忘 {skill_name}")
    return redirect("guests:detail", pk=guest.pk)


@login_required
@require_POST
@rate_limit_redirect("guest_summon_zhinv", limit=15, window_seconds=60)
def summon_zhinv_view(request, pk: int):
    """在牛郎「星河唤鹊」技能处召唤紫色门客「织女」。"""
    from gameplay.services.manor.core import get_manor
    from gameplay.services.qixi_magpie import summon_zhinv_from_magpie_bridge

    manor = get_manor(request.user)
    try:
        guest = get_object_or_404(Guest.objects.for_manor(manor).with_template(), pk=pk)
        zhinv = summon_zhinv_from_magpie_bridge(manor, guest.pk)
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
        return redirect("guests:detail", pk=pk)
    except DatabaseError as exc:
        logger.exception(
            "Unexpected Zhinv summon database error: manor_id=%s user_id=%s guest_id=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            pk,
        )
        messages.error(request, sanitize_error_message(exc))
        return redirect("guests:detail", pk=pk)

    messages.success(request, f"鹊桥合龙，已成功召唤紫色门客「{zhinv.display_name}」入驻聚贤庄！")
    return redirect("guests:detail", pk=zhinv.pk)
