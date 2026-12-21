"""全服唯一门客的状态、招募和踢馆流转服务。"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Iterable

from django.db import DatabaseError, IntegrityError, connections, transaction
from django.utils import timezone

from core.exceptions import GuestAlreadyOwnedError, GuestCapacityFullError, WorldUniqueGuestError
from gameplay.models import ItemTemplate, JailPrisoner, Manor, OathBond, RaidRun

from ..models import Guest, GuestTemplate, RecruitmentCandidate, WorldUniqueGuest
from . import equipment as equipment_service

logger = logging.getLogger(__name__)

WORLD_UNIQUE_LUBU_TEMPLATE_KEY = "hist_sljnbc_0013"
WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY = "lvbu_guest_scroll"
WORLD_UNIQUE_LUBU_NAME = "吕布"
SENGOKU_WORLD_UNIQUE_SCROLL_TARGETS: dict[str, str] = {
    "sengoku_tokugawa_ieyasu_guest_scroll": "sengoku_tokugawa_ieyasu",
    "sengoku_uesugi_kenshin_guest_scroll": "sengoku_uesugi_kenshin",
    "sengoku_toyotomi_hideyoshi_guest_scroll": "sengoku_toyotomi_hideyoshi",
    "sengoku_takeda_shingen_guest_scroll": "sengoku_takeda_shingen",
    "sengoku_sanada_yukimura_guest_scroll": "sengoku_sanada_yukimura",
    "sengoku_otani_yoshitsugu_guest_scroll": "sengoku_otani_yoshitsugu",
    "sengoku_mori_motonari_guest_scroll": "sengoku_mori_motonari",
    "sengoku_sanada_masayuki_guest_scroll": "sengoku_sanada_masayuki",
    "sengoku_ishida_mitsunari_guest_scroll": "sengoku_ishida_mitsunari",
}
SENGOKU_CARD_WORLD_UNIQUE_TEMPLATE_KEYS: dict[str, str] = {
    "sengoku_card_tokugawa_ieyasu": "sengoku_tokugawa_ieyasu",
    "sengoku_card_uesugi_kenshin": "sengoku_uesugi_kenshin",
    "sengoku_card_toyotomi_hideyoshi": "sengoku_toyotomi_hideyoshi",
    "sengoku_card_takeda_shingen": "sengoku_takeda_shingen",
    "sengoku_card_sanada_yukimura": "sengoku_sanada_yukimura",
    "sengoku_card_otani_yoshitsugu": "sengoku_otani_yoshitsugu",
    "sengoku_card_mori_motonari": "sengoku_mori_motonari",
    "sengoku_card_sanada_masayuki": "sengoku_sanada_masayuki",
    "sengoku_card_ishida_mitsunari": "sengoku_ishida_mitsunari",
}
WORLD_UNIQUE_SUMMON_SOURCES = {
    WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY: frozenset({WORLD_UNIQUE_LUBU_TEMPLATE_KEY}),
    "chiyou_card": frozenset({"hero_yang_zheng_purple", "hero_di_qinglin"}),
    **{
        scroll_key: frozenset({template_key})
        for scroll_key, template_key in SENGOKU_WORLD_UNIQUE_SCROLL_TARGETS.items()
    },
}
DEFAULT_SOFT_RESERVE_WINDOW_MINUTES = 10


def is_world_unique_summon_source(item_template_key: str, template_key: str) -> bool:
    """唯一门客只接受显式授权的道具与角色配对。"""
    return template_key in WORLD_UNIQUE_SUMMON_SOURCES.get(item_template_key, frozenset())


def get_world_unique_scroll_target_key(item_template_key: str) -> str | None:
    """返回单目标全服唯一门客召唤卷轴对应的门客模板 key，多目标/非唯一卷轴返回 None。"""
    targets = WORLD_UNIQUE_SUMMON_SOURCES.get(item_template_key)
    if not targets or len(targets) != 1:
        return None
    return next(iter(targets))


def is_world_unique_template(template: Any) -> bool:
    return bool(getattr(template, "is_world_unique", False))


def is_recruitable_world_unique_template(template: Any) -> bool:
    return bool(getattr(template, "recruitable", False) and is_world_unique_template(template))


def is_world_unique_guest(guest: Any) -> bool:
    template = getattr(guest, "template", None)
    return is_world_unique_template(template) or getattr(template, "key", None) == WORLD_UNIQUE_LUBU_TEMPLATE_KEY


def ensure_guest_not_world_unique(guest: Any, *, action: str) -> None:
    """阻止会改变唯一门客身份的操作；全服唯一门客辞退统一走专用释放服务。"""
    if not is_world_unique_guest(guest):
        return
    guest_name = getattr(guest, "display_name", WORLD_UNIQUE_LUBU_NAME)
    action_message = {
        "升阶": "不可升阶",
        "灵魂融合": "不可进行灵魂融合",
    }.get(action, "不可进行此操作")
    raise WorldUniqueGuestError(message=f"{guest_name}为全服唯一门客，{action_message}")


def get_occupied_world_unique_template_ids() -> set[int]:
    """返回当前全服已被占用的唯一门客模板 ID（非在野、已有门客实例或在押俘虏）。"""
    occupied = set(
        WorldUniqueGuest.objects.exclude(status=WorldUniqueGuest.Status.WILD).values_list("template_id", flat=True)
    )
    occupied.update(Guest.objects.filter(template__is_world_unique=True).values_list("template_id", flat=True))
    occupied.update(
        JailPrisoner.objects.filter(
            status__in=[JailPrisoner.Status.HELD, JailPrisoner.Status.PENDING_RETURN],
            guest_template__is_world_unique=True,
        ).values_list("guest_template_id", flat=True)
    )
    return {int(template_id) for template_id in occupied if template_id}


def get_soft_reserved_world_unique_template_ids(
    *,
    exclude_manor_id: int | None = None,
    window_minutes: int = DEFAULT_SOFT_RESERVE_WINDOW_MINUTES,
) -> set[int]:
    """返回其他庄园近期刚抽入候补区的唯一门客模板 ID，用于软避让降低接纳撞车。"""
    if window_minutes <= 0:
        return set()
    cutoff = timezone.now() - timedelta(minutes=int(window_minutes))
    queryset = RecruitmentCandidate.objects.filter(
        template__is_world_unique=True,
        created_at__gte=cutoff,
    )
    if exclude_manor_id is not None:
        queryset = queryset.exclude(manor_id=int(exclude_manor_id))
    return {int(template_id) for template_id in queryset.values_list("template_id", flat=True) if template_id}


def _build_wild_status(*, template_key: str, guest_name: str = WORLD_UNIQUE_LUBU_NAME) -> dict[str, Any]:
    return {
        "template_key": template_key,
        "guest_name": guest_name,
        "status": WorldUniqueGuest.Status.WILD,
        "status_display": WorldUniqueGuest.Status.WILD.label,
        "summary": "在野",
        "owner_manor_id": None,
        "owner_name": "",
        "owner_location": "",
        "is_available": True,
    }


def _build_serving_anomaly_status(state: WorldUniqueGuest) -> dict[str, Any]:
    """返回不可操作的异常状态，避免脏数据被误报为可领取。"""
    return {
        "template_key": state.template.key,
        "guest_name": state.template.name,
        "status": WorldUniqueGuest.Status.SERVING,
        "status_display": WorldUniqueGuest.Status.SERVING.label,
        "summary": "仕官（归属状态异常）",
        "owner_manor_id": None,
        "owner_name": "",
        "owner_location": "",
        "is_available": False,
    }


def _status_payload_from_state(state: WorldUniqueGuest) -> dict[str, Any]:
    if state.status == WorldUniqueGuest.Status.CAPTURED:
        owner = state.owner_manor
        prisoner = getattr(state, "owner_prisoner", None)
        is_pending_return = getattr(prisoner, "status", None) == JailPrisoner.Status.PENDING_RETURN
        if is_pending_return:
            summary = f"待归还（原关押方：{owner.display_name}）" if owner else "待归还（归属状态异常）"
        else:
            summary = f"被俘（{owner.display_name}，坐标{owner.location_display}）" if owner else "被俘（归属状态异常）"
        return {
            "template_key": state.template.key,
            "guest_name": state.template.name,
            "status": state.status,
            "status_display": "待归还" if is_pending_return else state.get_status_display(),
            "summary": summary,
            "owner_manor_id": state.owner_manor_id,
            "owner_name": owner.display_name if owner else "",
            "owner_location": owner.location_display if owner else "",
            "is_available": False,
        }
    if state.status != WorldUniqueGuest.Status.SERVING:
        return _build_wild_status(
            template_key=state.template.key,
            guest_name=state.template.name,
        )
    if state.owner_manor_id is None or state.owner_guest_id is None:
        return _build_serving_anomaly_status(state)

    owner_manor = state.owner_manor
    if owner_manor is None:
        # PROTECT 应保证正常数据不会走到这里；出现历史脏数据时也不能误报为在野。
        return _build_serving_anomaly_status(state)
    owner_name = owner_manor.display_name
    owner_location = owner_manor.location_display
    return {
        "template_key": state.template.key,
        "guest_name": state.template.name,
        "status": WorldUniqueGuest.Status.SERVING,
        "status_display": WorldUniqueGuest.Status.SERVING.label,
        "summary": f"仕官（{owner_name}，坐标{owner_location}）",
        "owner_manor_id": int(owner_manor.pk),
        "owner_name": owner_name,
        "owner_location": owner_location,
        "is_available": False,
    }


def get_world_unique_guest_status(
    *,
    template_key: str = WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
) -> dict[str, Any]:
    """读取唯一门客公开状态；该读取不会创建或修复任何状态。"""
    return get_world_unique_guest_statuses([template_key])[template_key]


def get_world_unique_guest_statuses(template_keys: Iterable[str]) -> dict[str, dict[str, Any]]:
    """批量只读查询多个全服唯一门客的公开仕官状态，不创建或修复任何记录。"""
    ordered_keys = list(dict.fromkeys(str(key) for key in template_keys if isinstance(key, str) and key))
    if not ordered_keys:
        return {}
    states_by_key = {
        state.template.key: state
        for state in WorldUniqueGuest.objects.filter(template__key__in=ordered_keys).select_related(
            "template", "owner_manor__user", "owner_prisoner"
        )
    }
    missing_keys = [key for key in ordered_keys if key not in states_by_key]
    names_by_key = (
        dict(GuestTemplate.objects.filter(key__in=missing_keys).values_list("key", "name")) if missing_keys else {}
    )
    results: dict[str, dict[str, Any]] = {}
    for key in ordered_keys:
        state = states_by_key.get(key)
        if state is not None:
            results[key] = _status_payload_from_state(state)
            continue
        guest_name = names_by_key.get(key)
        if not guest_name:
            if key == WORLD_UNIQUE_LUBU_TEMPLATE_KEY:
                guest_name = WORLD_UNIQUE_LUBU_NAME
            else:
                logger.warning("Missing guest template name for world unique key: %s", key)
                guest_name = "未知唯一门客"
        results[key] = _build_wild_status(template_key=key, guest_name=guest_name)
    return results


def _get_or_create_locked_state(
    template: GuestTemplate,
    *,
    skip_locked: bool = False,
) -> tuple[WorldUniqueGuest | None, bool]:
    """在 MySQL REPEATABLE READ 下安全获取并锁定唯一门客状态行，避免 get_or_create 竞态 DoesNotExist。

    Returns:
        ``(locked_state, was_skipped_due_to_lock)``。
    """
    base_qs = WorldUniqueGuest.objects.filter(template=template).select_related("template", "owner_manor__user")
    locked = _select_world_unique_for_update(base_qs, skip_locked=skip_locked).first()
    if locked is not None:
        return locked, False
    if skip_locked and WorldUniqueGuest.objects.filter(template=template).exists():
        return None, True

    try:
        with transaction.atomic():
            created = WorldUniqueGuest.objects.create(
                template=template,
                status=WorldUniqueGuest.Status.WILD,
            )
    except IntegrityError:
        locked = _select_world_unique_for_update(base_qs, skip_locked=skip_locked).first()
        if locked is not None:
            return locked, False
        if skip_locked:
            return None, True
        raise

    locked = _select_world_unique_for_update(
        WorldUniqueGuest.objects.filter(pk=created.pk).select_related("template", "owner_manor__user"),
        skip_locked=False,
    ).first()
    return locked, False


def _get_locked_state(template: GuestTemplate) -> WorldUniqueGuest:
    locked, _skipped = _get_or_create_locked_state(template, skip_locked=False)
    if locked is None:
        raise WorldUniqueGuestError(message=f"{template.name}的全服唯一归属状态异常，请联系管理员")
    return locked


def _validate_state_consistency(state: WorldUniqueGuest) -> None:
    has_owner = any((state.owner_manor_id, state.owner_guest_id, state.owner_prisoner_id))
    if state.status == WorldUniqueGuest.Status.WILD and has_owner:
        raise WorldUniqueGuestError(message=f"{state.template.name}的全服唯一归属状态异常，请联系管理员")
    if state.status == WorldUniqueGuest.Status.SERVING and (
        state.owner_manor_id is None or state.owner_guest_id is None or state.owner_prisoner_id is not None
    ):
        raise WorldUniqueGuestError(message=f"{state.template.name}的全服唯一归属状态异常，请联系管理员")
    if state.status == WorldUniqueGuest.Status.CAPTURED and (
        state.owner_manor_id is None or state.owner_guest_id is not None or state.owner_prisoner_id is None
    ):
        raise WorldUniqueGuestError(message=f"{state.template.name}的全服唯一归属状态异常，请联系管理员")


def capture_world_unique_guest(guest: Guest, prisoner: Any) -> None:
    """调用方事务内将唯一身份从门客实例转交给俘虏记录。"""
    if not is_world_unique_template(guest.template):
        return
    if guest.template.key == WORLD_UNIQUE_LUBU_TEMPLATE_KEY:
        raise WorldUniqueGuestError(message="吕布不可被俘虏")
    state = _get_locked_state(guest.template)
    _validate_state_consistency(state)
    if state.status != WorldUniqueGuest.Status.SERVING or (
        state.owner_guest_id != guest.pk or state.owner_manor_id != guest.manor_id
    ):
        raise WorldUniqueGuestError(message="全服唯一门客归属状态异常，无法俘虏，请联系管理员")
    state.status = WorldUniqueGuest.Status.CAPTURED
    state.owner_guest = None
    state.owner_manor_id = prisoner.captor_id
    state.owner_prisoner = prisoner
    state.version += 1
    state.save(update_fields=["status", "owner_guest", "owner_manor", "owner_prisoner", "version", "updated_at"])


def lock_world_unique_prisoner(prisoner: Any) -> WorldUniqueGuest | None:
    """收编前锁定唯一归属，防止普通或历史囚徒记录制造副本。"""
    if not is_world_unique_template(prisoner.guest_template):
        return None
    state = _get_locked_state(prisoner.guest_template)
    _validate_state_consistency(state)
    if state.status != WorldUniqueGuest.Status.CAPTURED or (
        state.owner_prisoner_id != prisoner.pk or state.owner_manor_id != prisoner.captor_id
    ):
        raise WorldUniqueGuestError(message="全服唯一门客归属状态异常，无法收编，请联系管理员")
    return state


def transfer_world_unique_prisoner(state: WorldUniqueGuest | None, captor: Manor) -> None:
    """俘虏易手时保留唯一身份，仅变更关押庄园。"""
    if state is None:
        return
    state.owner_manor_id = captor.pk
    state.version += 1
    state.save(update_fields=["owner_manor", "version", "updated_at"])


def recruit_world_unique_prisoner(state: WorldUniqueGuest | None, guest: Guest) -> None:
    if state is None:
        return
    state.status = WorldUniqueGuest.Status.SERVING
    state.owner_prisoner = None
    state.owner_manor_id = guest.manor_id
    state.owner_guest = guest
    state.version += 1
    state.save(update_fields=["status", "owner_prisoner", "owner_manor", "owner_guest", "version", "updated_at"])


def release_world_unique_prisoners(prisoner_ids: Any) -> None:
    """调用方释放囚徒的同一事务内，恢复对应唯一身份为在野。"""
    states = (
        WorldUniqueGuest.objects.select_for_update()
        .filter(status=WorldUniqueGuest.Status.CAPTURED, owner_prisoner_id__in=prisoner_ids)
        .order_by("pk")
    )
    for state in states:
        state.status = WorldUniqueGuest.Status.WILD
        state.owner_prisoner = None
        state.owner_manor = None
        state.version += 1
        state.save(update_fields=["status", "owner_prisoner", "owner_manor", "version", "updated_at"])


@transaction.atomic
def claim_world_unique_guest_from_scroll(
    manor: Manor,
    item_template_key: str,
    template: GuestTemplate,
    *,
    custom_name: str = "",
    rng: Any = None,
) -> Guest:
    """用已授权的专属道具兑换唯一门客，并原子写入全局归属。"""
    source_name = ItemTemplate.objects.filter(key=item_template_key).values_list("name", flat=True).first()
    source_name = source_name or {
        WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY: "吕布招募卷轴",
        "chiyou_card": "蚩尤卡",
    }.get(item_template_key, "该道具")
    if not is_world_unique_summon_source(item_template_key, template.key):
        raise WorldUniqueGuestError(message=f"{source_name}无法兑换全服唯一门客{template.name}")
    if not is_world_unique_template(template):
        raise WorldUniqueGuestError(message=f"{template.name}不是全服唯一门客，无法通过此方式兑换")

    locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
    cleared_peace_shield = False
    if template.key == WORLD_UNIQUE_LUBU_TEMPLATE_KEY:
        if locked_manor.is_under_newbie_protection:
            raise WorldUniqueGuestError(message="新手保护期内无法召唤吕布，请等待新手保护结束后再试")
        cleared_peace_shield = bool(locked_manor.is_under_peace_shield)

    state = _get_locked_state(template)
    _validate_state_consistency(state)
    if state.status != WorldUniqueGuest.Status.WILD:
        owner_summary = _status_payload_from_state(state)["summary"]
        raise GuestAlreadyOwnedError(
            template,
            message=f"{template.name}当前状态为「{owner_summary}」，暂无法使用「{source_name}」兑换",
        )

    if locked_manor.active_guest_count >= locked_manor.guest_capacity:
        raise GuestCapacityFullError()

    from .recruitment_guests import create_guest_from_template

    guest = create_guest_from_template(
        manor=locked_manor,
        template=template,
        custom_name=custom_name,
        rng=rng,
        allow_world_unique=True,
    )
    if cleared_peace_shield:
        locked_manor.peace_shield_until = None
        locked_manor.save(update_fields=["peace_shield_until"])
        manor.peace_shield_until = None
    state.status = WorldUniqueGuest.Status.SERVING
    state.owner_manor_id = locked_manor.pk
    state.owner_guest_id = guest.pk
    state.version = int(state.version or 0) + 1
    state.save(update_fields=["status", "owner_manor", "owner_guest", "version", "updated_at"])

    from .training import ensure_auto_training

    ensure_auto_training(guest)
    if cleared_peace_shield:
        setattr(guest, "_cleared_peace_shield", True)
    return guest


def _select_world_unique_for_update(queryset: Any, *, skip_locked: bool = False) -> Any:
    from core.utils.db_locks import self_lock_targets

    db_alias = queryset.db
    lock_kwargs: dict[str, Any] = {"of": self_lock_targets()}
    if skip_locked and connections[db_alias].features.has_select_for_update_skip_locked:
        lock_kwargs["skip_locked"] = True
    return queryset.select_for_update(**lock_kwargs)


def _are_snapshot_rows_deleted_in_current_read(queryset: Any) -> bool:
    """按主键执行非阻塞当前读，确认快照命中的行是否已在已提交事务中被删除或流转。"""
    db_alias = queryset.db
    lock_kwargs: dict[str, Any] = {}
    if connections[db_alias].features.has_select_for_update_nowait:
        lock_kwargs["nowait"] = True
    try:
        with transaction.atomic(using=db_alias):
            return not queryset.select_for_update(**lock_kwargs).order_by("pk").exists()
    except DatabaseError:
        # 目标行正被其他事务锁定（如并发辞退/俘虏流转），保守视作尚未释放，避免锁序反转死锁。
        return False


def _is_template_free_of_live_copies(template: GuestTemplate) -> bool:
    # 先做普通快照查询：正常在野场景直接返回 True，避免对非唯一索引 template_id
    # 施加 InnoDB Gap Lock 或反转既有锁序（Manor -> Guest/JailPrisoner -> WorldUniqueGuest）。
    # 仅当快照命中疑似残留记录时，再按主键做非阻塞当前读，以区分真实脏数据与 RR 幽灵快照。
    snapshot_guest_ids = list(Guest.objects.filter(template_id=template.pk).values_list("pk", flat=True))
    if snapshot_guest_ids and not _are_snapshot_rows_deleted_in_current_read(
        Guest.objects.filter(pk__in=snapshot_guest_ids, template_id=template.pk)
    ):
        return False

    active_prisoner_statuses = [JailPrisoner.Status.HELD, JailPrisoner.Status.PENDING_RETURN]
    snapshot_prisoner_ids = list(
        JailPrisoner.objects.filter(
            status__in=active_prisoner_statuses,
            guest_template_id=template.pk,
        ).values_list("pk", flat=True)
    )
    if snapshot_prisoner_ids and not _are_snapshot_rows_deleted_in_current_read(
        JailPrisoner.objects.filter(
            pk__in=snapshot_prisoner_ids,
            status__in=active_prisoner_statuses,
            guest_template_id=template.pk,
        )
    ):
        return False
    return True


def claim_recruitable_world_unique_guest_locked(
    locked_manor: Manor,
    template: GuestTemplate,
    *,
    rarity: str | None = None,
    archetype: str | None = None,
    custom_name: str = "",
    rng: Any = None,
    grant_skills: bool = True,
    assign_fallback_avatar: bool = True,
    skip_locked: bool = False,
    lock_contention_out: list[int] | None = None,
    locked_template_ids_out: list[int] | None = None,
) -> Guest | None:
    """在已持有 Manor 锁的事务内原子占坑一名可招募全服唯一门客；已被占用或锁冲突时返回 None。"""
    if not is_recruitable_world_unique_template(template):
        raise WorldUniqueGuestError(message=f"{template.name}不可通过普通招募获取")

    locked_state, was_skipped_due_to_lock = _get_or_create_locked_state(
        template,
        skip_locked=skip_locked,
    )
    if locked_state is None:
        if was_skipped_due_to_lock and lock_contention_out is not None:
            lock_contention_out.append(int(template.pk))
        return None
    if locked_template_ids_out is not None:
        locked_template_ids_out.append(int(template.pk))
    _validate_state_consistency(locked_state)
    if locked_state.status != WorldUniqueGuest.Status.WILD or not _is_template_free_of_live_copies(template):
        return None

    from .recruitment_guests import create_guest_from_template

    guest = create_guest_from_template(
        manor=locked_manor,
        template=template,
        rarity=rarity,
        archetype=archetype,
        custom_name=custom_name,
        rng=rng,
        grant_skills=grant_skills,
        save=True,
        allow_world_unique=True,
        assign_fallback_avatar=assign_fallback_avatar,
    )
    locked_state.status = WorldUniqueGuest.Status.SERVING
    locked_state.owner_manor_id = locked_manor.pk
    locked_state.owner_guest_id = guest.pk
    locked_state.version = int(locked_state.version or 0) + 1
    locked_state.save(update_fields=["status", "owner_manor", "owner_guest", "version", "updated_at"])
    return guest


def claim_replacement_recruitable_world_unique_guest_locked(
    locked_manor: Manor,
    *,
    rarity: str,
    excluded_template_ids: set[int] | None = None,
    rng: Any = None,
    grant_skills: bool = True,
    assign_fallback_avatar: bool = True,
    min_blocking_template_id: int | None = None,
    had_lock_contention_out: list[bool] | None = None,
    locked_template_ids_out: list[int] | None = None,
) -> tuple[Guest, GuestTemplate] | None:
    """当原候选唯一门客被他人抢先接走时，静默寻找并占坑另一名仍在野的同品级可招募唯一门客。

    首轮以 ``skip_locked=True`` 探测避免乱序死锁；若首轮因并发锁跳过未命中，则仅对
    ``template.id`` 严格大于当前事务已持有的全部唯一门客模板行锁（含首轮探测已锁定
    但非在野的行）的候选按 ID 升序执行阻塞重探，其余受锁序约束的被跳过行通过
    ``had_lock_contention_out`` 向上游报告，防止误判 0 在野并误删候补。
    """
    excluded = set(excluded_template_ids or ())
    occupied_ids = get_occupied_world_unique_template_ids()
    candidate_templates = list(
        GuestTemplate.objects.filter(
            rarity=rarity,
            recruitable=True,
            is_world_unique=True,
            is_hermit=False,
        )
        .exclude(id__in=excluded | occupied_ids)
        .order_by("id")
    )
    if not candidate_templates:
        return None
    if rng is not None:
        rng.shuffle(candidate_templates)

    effective_min_blocking_id = int(min_blocking_template_id) if min_blocking_template_id is not None else None
    skipped_templates: list[GuestTemplate] = []
    for replacement in candidate_templates:
        contention: list[int] = []
        acquired_ids: list[int] = []
        guest = claim_recruitable_world_unique_guest_locked(
            locked_manor,
            replacement,
            rarity=replacement.rarity,
            archetype=replacement.archetype,
            custom_name="",
            rng=rng,
            grant_skills=grant_skills,
            assign_fallback_avatar=assign_fallback_avatar,
            skip_locked=True,
            lock_contention_out=contention,
            locked_template_ids_out=acquired_ids,
        )
        if acquired_ids:
            max_acquired = max(acquired_ids)
            effective_min_blocking_id = (
                max_acquired if effective_min_blocking_id is None else max(effective_min_blocking_id, max_acquired)
            )
            if locked_template_ids_out is not None:
                locked_template_ids_out.extend(acquired_ids)
        if guest is not None:
            return guest, replacement
        if contention:
            skipped_templates.append(replacement)

    if skipped_templates:
        safe_blocking_templates = sorted(
            (
                tpl
                for tpl in skipped_templates
                if effective_min_blocking_id is None or int(tpl.id) > effective_min_blocking_id
            ),
            key=lambda tpl: int(tpl.id),
        )
        has_unprobed_contention = len(safe_blocking_templates) < len(skipped_templates)
        for replacement in safe_blocking_templates:
            acquired_ids = []
            guest = claim_recruitable_world_unique_guest_locked(
                locked_manor,
                replacement,
                rarity=replacement.rarity,
                archetype=replacement.archetype,
                custom_name="",
                rng=rng,
                grant_skills=grant_skills,
                assign_fallback_avatar=assign_fallback_avatar,
                skip_locked=False,
                locked_template_ids_out=acquired_ids,
            )
            if acquired_ids and locked_template_ids_out is not None:
                locked_template_ids_out.extend(acquired_ids)
            if guest is not None:
                return guest, replacement
        if has_unprobed_contention and had_lock_contention_out is not None:
            had_lock_contention_out.append(True)
    return None


@transaction.atomic
def _release_world_unique_guest(
    loser: Manor,
    *,
    guest_id: int,
    template_key: str | None = WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
    source: str,
) -> dict[str, Any] | None:
    """释放唯一门客并统一归还装备；调用方需先确认触发场景。"""
    from core.utils.db_locks import self_lock_targets

    lock_targets = self_lock_targets()
    locked_loser = Manor.objects.select_for_update().get(pk=loser.pk)
    state_qs = WorldUniqueGuest.objects.select_for_update(of=lock_targets).select_related("template")
    state = state_qs.filter(owner_guest_id=int(guest_id)).first()
    if state is None and template_key:
        state = state_qs.filter(template__key=template_key).first()
    if state is None or state.status != WorldUniqueGuest.Status.SERVING:
        return None
    if state.owner_manor_id != locked_loser.pk or state.owner_guest_id != int(guest_id):
        return None

    guest = (
        Guest.objects.select_for_update(of=lock_targets)
        .select_related("template")
        .filter(pk=guest_id, manor_id=locked_loser.pk)
        .first()
    )
    if guest is None or guest.template_id != state.template_id:
        raise WorldUniqueGuestError(message="全服唯一门客归属状态异常，无法结算释放，请联系管理员")

    guest_name = guest.display_name
    resolved_template_key = state.template.key
    returned_gear_count = equipment_service.return_guest_gear_to_inventory_locked(locked_loser, guest)
    # 清理可能残留的结义关系，避免删除时遗留无效业务记录。
    OathBond.objects.filter(guest_id=guest.pk).delete()

    returned_troop_count = 0
    recalled_raid_count = 0
    from gameplay.services.raid.combat.troop_ops import reconcile_marching_raid_after_guest_removal

    # 出征快照独立于门客实例；移除未开战队伍中的唯一门客并同步裁减返还超限护院，
    # 若该门客为该队唯一门客则直接撤回并全额返还护院，避免开战时超带兵上限卡死。
    for run in (
        RaidRun.objects.select_for_update()
        .filter(attacker_id=locked_loser.pk, status=RaidRun.Status.MARCHING)
        .order_by("pk")
    ):
        sync_result = reconcile_marching_raid_after_guest_removal(
            run,
            attacker=locked_loser,
            removed_guest_id=guest.pk,
        )
        if not sync_result["changed"]:
            continue
        returned_troop_count += sum(sync_result["returned_troops"].values())
        if sync_result["recalled"]:
            recalled_raid_count += 1

    from gameplay.services.resource_nodes.commands import reconcile_resource_node_occupations_after_guest_removal_locked

    rn_sync = reconcile_resource_node_occupations_after_guest_removal_locked(
        locked_loser,
        removed_guest_id=guest.pk,
    )
    if rn_sync["changed"]:
        returned_troop_count += int(rn_sync["returned_troop_count"])
        recalled_raid_count += int(rn_sync["recalled_count"])

    state.status = WorldUniqueGuest.Status.WILD
    state.owner_manor_id = None
    state.owner_guest_id = None
    state.version = int(state.version or 0) + 1
    state.save(update_fields=["status", "owner_manor", "owner_guest", "version", "updated_at"])
    guest.delete()

    payload: dict[str, Any] = {
        "guest_name": guest_name,
        "template_key": resolved_template_key,
        "from": source,
        "returned_gear_count": returned_gear_count,
        "into": WorldUniqueGuest.Status.WILD,
    }
    if returned_troop_count > 0:
        payload["returned_troop_count"] = returned_troop_count
    if recalled_raid_count > 0:
        payload["recalled_raid_count"] = recalled_raid_count
    return payload


def release_world_unique_guest_after_raid(
    loser: Manor,
    *,
    guest_id: int,
    template_key: str = WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
    losing_side: str,
) -> dict[str, Any] | None:
    """踢馆战败时释放吕布；防守方失去归属不要求其参战。"""
    return _release_world_unique_guest(
        loser,
        guest_id=guest_id,
        template_key=template_key,
        source=losing_side,
    )


def release_world_unique_guest_after_dismissal(
    manor: Manor,
    *,
    guest_id: int,
    template_key: str | None = WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
) -> dict[str, Any] | None:
    """辞退全服唯一门客时，归还装备并将其状态恢复为在野。"""
    return _release_world_unique_guest(
        manor,
        guest_id=guest_id,
        template_key=template_key,
        source="dismissal",
    )


def release_world_unique_guest_after_defection(
    manor: Manor,
    *,
    guest_id: int,
    template_key: str | None = None,
) -> dict[str, Any] | None:
    """全服唯一门客因低忠诚叛逃时，将穿戴装备退回仓库并将其状态恢复为在野。"""
    return _release_world_unique_guest(
        manor,
        guest_id=guest_id,
        template_key=template_key,
        source="defection",
    )
