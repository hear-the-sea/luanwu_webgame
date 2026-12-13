"""倩女幽魂的宝箱随机奖励和门客领取。"""

from __future__ import annotations

from collections import Counter
from typing import Any

from django.db import transaction

from core.exceptions import GuestAlreadyOwnedError, GuestError, ItemNotConfiguredError
from gameplay.models import InventoryItem, Manor, Message, QiannvProgress
from guests.constants import NING_KEY, XIAOQIAN_KEY, YAN_KEY
from guests.models import Guest, GuestTemplate

TIANDI_KEY = "qn_tiandi"

QIANNV_CHEST_KEY = "mission_chest_v3_qiannv_youhun"
NING_CARD = "qn_ning_card"
TIANDI_BOOK = "qn_tiandi_book"
WATERMELON = "experience_watermelon"
QIANNV_BONUS_CHANCES = {NING_CARD: 0.10}
_ROLE_TEMPLATES = {"xiaoqian": XIAOQIAN_KEY, "yan": YAN_KEY}
_DIRECT_JOIN_MAIL_COPY = {
    "xiaoqian": (
        "兰若寺奇缘 · 聂小倩已入庄",
        "你在枉死城抢亲成功，救回了聂小倩！她已直接加入聚贤庄并开启修炼，请前往聚贤庄查看。",
    ),
    "yan": (
        "兰若寺奇缘 · 燕赤霞已入庄",
        "林间一声「乾坤借法！」，燕赤霞应缘而来，已直接加入聚贤庄并开启修炼，请前往聚贤庄查看。",
    ),
}
_PENDING_MAIL_COPY = {
    "xiaoqian": (
        "兰若寺奇缘 · 迎接聂小倩",
        "你在枉死城抢亲成功，救回了聂小倩！因当前聚贤庄门客已满，聂小倩暂于信箱候命。请先扩建聚贤庄或辞退门客腾出空位，再点击下方按钮领取迎接入庄。",
    ),
    "yan": (
        "兰若寺奇缘 · 迎接燕赤霞",
        "林间一声「乾坤借法！」，燕赤霞愿投奔庄园助阵！因当前聚贤庄门客已满，燕赤霞暂于信箱候命。请先扩建聚贤庄或辞退门客腾出空位，再点击下方按钮领取迎接入庄。",
    ),
}
_DISMISS_OBTAINED_FIELDS = {
    NING_KEY: "ning_obtained",
    XIAOQIAN_KEY: "xiaoqian_obtained",
    YAN_KEY: "yan_obtained",
}


def release_dismissed_qiannv_guest_locked(manor: Manor, template_key: str) -> None:
    """主动辞退倩女幽魂门客后释放该角色的持有标记，允许按原途径重新获取，同时保留已攒正气。"""
    field = _DISMISS_OBTAINED_FIELDS.get(template_key)
    if not field:
        return
    progress = QiannvProgress.objects.select_for_update().filter(manor=manor).first()
    if progress is None or not getattr(progress, field):
        return
    setattr(progress, field, False)
    progress.save(update_fields=[field])


def roll_chest_bonuses(manor: Manor, quantity: int, rng: Any) -> Counter[str]:
    """调用方在开箱事务内持有庄园锁。批量开箱只读取一次宁采臣持有状态，逐箱独立判定门客卡。"""
    has_card = (
        QiannvProgress.objects.filter(manor=manor, ning_obtained=True).exists()
        or InventoryItem.objects.filter(manor=manor, template__key=NING_CARD, quantity__gt=0).exists()
        or manor.guests.filter(template__key=NING_KEY).exists()
    )

    rewards: Counter[str] = Counter()
    for _ in range(quantity):
        if rng.random() < QIANNV_BONUS_CHANCES[NING_CARD]:
            rewards[WATERMELON if has_card else NING_CARD] += 1
            has_card = True

    return rewards


def record_ning_summon(manor: Manor, template: GuestTemplate) -> None:
    """在使用门客卡的事务中登记唯一获取资格，后续任何失败均随开卡回滚。"""
    progress, _ = QiannvProgress.objects.select_for_update().get_or_create(manor=manor)
    if progress.ning_obtained:
        raise GuestAlreadyOwnedError(template, message="已经招募过宁采臣，不能重复招募")
    progress.ning_obtained = True
    progress.save(update_fields=["ning_obtained"])


def _reward_template(role: str) -> GuestTemplate:
    if role not in _ROLE_TEMPLATES:
        raise GuestError("未知的倩女幽魂门客")
    template = GuestTemplate.objects.filter(key=_ROLE_TEMPLATES[role]).first()
    if template is None:
        raise ItemNotConfiguredError("倩女幽魂门客模板尚未同步")
    return template


def _recruit(manor: Manor, template: GuestTemplate) -> Guest:
    from guests.services.recruitment_guests import create_guest_from_template
    from guests.services.training import ensure_auto_training

    guest = create_guest_from_template(manor=manor, template=template, assign_fallback_avatar=True)
    ensure_auto_training(guest)
    return guest


def build_pending_guest_mail_payload(role: str, template: GuestTemplate) -> tuple[str, str, dict[str, Any]]:
    """构造聚贤庄满员时的倩女幽魂剧情门客待领取邮件文案与附件。"""
    if role not in _PENDING_MAIL_COPY:
        raise GuestError("未知的倩女幽魂门客")
    title, body = _PENDING_MAIL_COPY[role]
    attachments = {
        "qiannv_guest": {
            "role": role,
            "template_key": str(template.key),
            "guest_name": str(template.name),
            "rarity": str(template.rarity),
            "rarity_label": str(template.get_rarity_display()),
        }
    }
    return title, body, attachments


def send_direct_join_guest_mail(manor: Manor, role: str) -> Message:
    """发送倩女幽魂剧情门客直接入庄的通知邮件。"""
    from gameplay.services.utils.messages import create_message

    if role not in _DIRECT_JOIN_MAIL_COPY:
        raise GuestError("未知的倩女幽魂门客")
    title, body = _DIRECT_JOIN_MAIL_COPY[role]
    return create_message(
        manor=manor,
        kind=Message.Kind.REWARD,
        title=title,
        body=body,
    )


def send_pending_guest_mail(manor: Manor, role: str, *, template: GuestTemplate | None = None) -> Message:
    """发送倩女幽魂剧情门客待领取邮件（未领取前受删除保护）。"""
    from gameplay.services.utils.messages import create_message

    resolved_template = template or _reward_template(role)
    title, body, attachments = build_pending_guest_mail_payload(role, resolved_template)
    return create_message(
        manor=manor,
        kind=Message.Kind.REWARD,
        title=title,
        body=body,
        attachments=attachments,
    )


def grant_or_reserve(manor: Manor, progress: QiannvProgress, role: str) -> bool:
    """调用方已锁定庄园和进度。有空位直接入庄并发邮件通知，满员则保留资格并发可领取邮件。"""
    template = _reward_template(role)
    obtained = f"{role}_obtained"
    pending = f"{role}_pending"
    if getattr(progress, obtained):
        return False
    if manor.guests.filter(template=template).exists():
        setattr(progress, obtained, True)
        progress.save(update_fields=[obtained])
        return False
    has_space = manor.active_guest_count < manor.guest_capacity
    if has_space:
        _recruit(manor, template)
    setattr(progress, obtained, True)
    setattr(progress, pending, not has_space)
    progress.save(update_fields=[obtained, pending])
    if has_space:
        send_direct_join_guest_mail(manor, role)
    else:
        send_pending_guest_mail(manor, role, template=template)
    return has_space


def claim_pending_locked(locked_manor: Manor, role: str) -> Guest:
    """在调用方已持有庄园行锁的事务中领取处于待领状态的倩女幽魂剧情门客。"""
    from gameplay.services.inventory.guest_summon import ensure_guest_capacity

    template = _reward_template(role)
    progress = QiannvProgress.objects.select_for_update().filter(manor=locked_manor).first()
    pending = f"{role}_pending"
    if not progress or not getattr(progress, pending):
        raise GuestError("当前没有这位待领取的门客")
    if locked_manor.guests.filter(template=template).exists():
        raise GuestAlreadyOwnedError(template)
    ensure_guest_capacity(locked_manor)
    guest = _recruit(locked_manor, template)
    setattr(progress, pending, False)
    progress.save(update_fields=[pending])
    return guest


@transaction.atomic
def claim_pending(manor: Manor, role: str) -> Guest:
    """只允许当前庄园领取确实处于待领状态的角色。"""
    locked = Manor.objects.select_for_update().get(pk=manor.pk)
    return claim_pending_locked(locked, role)
