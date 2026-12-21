"""
消息管理服务
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from heapq import nsmallest
from threading import Lock
from typing import Callable, Dict

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from core.config import MESSAGE
from core.exceptions import (
    AttachmentAlreadyClaimedError,
    GameError,
    ItemNotFoundError,
    MessageNotFoundError,
    NoAttachmentError,
)
from core.utils.cache_resilience import (
    best_effort_cache_add,
    best_effort_cache_delete,
    best_effort_cache_delete_many,
    best_effort_cache_get,
    best_effort_cache_set,
)
from core.utils.db_locks import self_lock_targets
from gameplay.record_retention import MAX_RECORD_RETENTION_DAYS

from ...models import ItemTemplate, Manor, Message, ResourceEvent
from ...models.items import (
    _allow_prevalidated_message_deletions,
    _validate_attachment_bucket,
    message_has_protected_attachments,
    message_hermit_guest_is_expired,
    normalize_bound_message_items,
    normalize_message_attachment_buckets,
    normalize_message_guest_return,
    normalize_message_hermit_guest,
    normalize_message_qiannv_guest,
)
from ..inventory.core import add_item_to_inventory_locked
from ..resources import grant_resources_locked
from .cache import CACHE_TIMEOUT_SHORT, CacheKeys

# 从 core.config 导入配置
MESSAGE_RETENTION_DAYS = min(MAX_RECORD_RETENTION_DAYS, int(MESSAGE.RETENTION_DAYS))
logger = logging.getLogger(__name__)

_LOCAL_CLEANUP_FALLBACK: dict[int, float] = {}
_LOCAL_CLEANUP_FALLBACK_LOCK = Lock()
_LOCAL_CLEANUP_FALLBACK_MAX_SIZE = 10000
_LOCAL_CLEANUP_FALLBACK_CLEANUP_BATCH = 2000
_LOCAL_CLEANUP_FALLBACK_EVICT_COUNT = 1000
_MESSAGE_DELETE_BATCH_SIZE = 1000
_MESSAGE_BULK_CLAIM_BATCH_SIZE = 200


@dataclass(frozen=True)
class MessageDeleteResult:
    deleted_count: int
    protected_count: int


@dataclass(frozen=True)
class MessageBulkClaimResult:
    claimed_count: int
    claimed_summary: dict[str, int]
    failed_count: int = 0
    first_error: str = ""


def _safe_cache_get(key: str, default=None):
    return best_effort_cache_get(cache, key, default, logger=logger, component="messages")


def _safe_cache_set(key: str, value, timeout: int) -> None:
    best_effort_cache_set(cache, key, value, timeout, logger=logger, component="messages")


def _safe_cache_add(key: str, value, timeout: int) -> bool:
    return best_effort_cache_add(cache, key, value, timeout, logger=logger, component="messages")


def _allow_cleanup_via_local_fallback(manor_id: int, interval_seconds: int) -> bool:
    """Fallback gate when cache is unavailable to avoid repeated full-table deletes."""
    if manor_id <= 0 or interval_seconds <= 0:
        return True

    now_monotonic = time.monotonic()
    stale_before = now_monotonic - max(interval_seconds * 2, 60)

    with _LOCAL_CLEANUP_FALLBACK_LOCK:
        last_cleanup = _LOCAL_CLEANUP_FALLBACK.get(manor_id)
        if last_cleanup is not None and now_monotonic - last_cleanup < interval_seconds:
            return False

        _LOCAL_CLEANUP_FALLBACK[manor_id] = now_monotonic
        if len(_LOCAL_CLEANUP_FALLBACK) > _LOCAL_CLEANUP_FALLBACK_MAX_SIZE:
            stale_keys = [key for key, ts in _LOCAL_CLEANUP_FALLBACK.items() if ts < stale_before]
            for key in stale_keys[:_LOCAL_CLEANUP_FALLBACK_CLEANUP_BATCH]:
                _LOCAL_CLEANUP_FALLBACK.pop(key, None)
        if len(_LOCAL_CLEANUP_FALLBACK) > _LOCAL_CLEANUP_FALLBACK_MAX_SIZE:
            overflow = len(_LOCAL_CLEANUP_FALLBACK) - _LOCAL_CLEANUP_FALLBACK_MAX_SIZE
            evict_count = max(_LOCAL_CLEANUP_FALLBACK_EVICT_COUNT, overflow)
            for key, _ in nsmallest(evict_count, _LOCAL_CLEANUP_FALLBACK.items(), key=lambda item: item[1]):
                _LOCAL_CLEANUP_FALLBACK.pop(key, None)
    return True


def _safe_cache_delete(key: str) -> None:
    best_effort_cache_delete(cache, key, logger=logger, component="messages")


def _safe_cache_delete_many(keys: list[str]) -> None:
    best_effort_cache_delete_many(cache, keys, logger=logger, component="messages")


def _invalidate_unread_count_cache(manor_id: int) -> None:
    """Invalidate unread-count cache for a manor."""
    _safe_cache_delete(CacheKeys.unread_count(manor_id))


def create_message(
    manor: Manor,
    kind: str,
    title: str,
    body: str = "",
    battle_report=None,
    is_read: bool = False,
    attachments: Dict = None,
) -> Message:
    """
    为庄园创建一条消息。

    Args:
        manor: 庄园对象
        kind: 消息类型（battle/system/reward）
        title: 消息标题
        body: 消息内容
        battle_report: 关联的战报��象（可选）
        is_read: 是否已读
        attachments: 附件数据，resources 为资源，items 为非绑定道具，bound_items 为绑定道具

    Returns:
        创建的消息对象
    """
    normalized_attachments = attachments or {}
    message = Message.objects.create(
        manor=manor,
        kind=kind,
        title=title,
        body=body,
        battle_report=battle_report,
        is_read=is_read,
        attachments=normalized_attachments,
        is_deletion_protected=message_has_protected_attachments(
            normalized_attachments,
            is_claimed=False,
        ),
    )

    # 清除未读消息数缓存
    _invalidate_unread_count_cache(manor.id)

    return message


def bulk_create_messages(messages_data: list) -> list:
    """
    批量创建消息。

    Args:
        messages_data: 消息数据列表，每项包含 manor, kind, title, body 等字段

    Returns:
        创建的消息对象列表
    """
    if not messages_data:
        return []

    messages_to_create = []
    for data in messages_data:
        attachments = data.get("attachments") or {}
        is_claimed = data.get("is_claimed", False)
        messages_to_create.append(
            Message(
                manor=data["manor"],
                kind=data.get("kind", "system"),
                title=data["title"],
                body=data.get("body", ""),
                battle_report=data.get("battle_report"),
                is_read=data.get("is_read", False),
                attachments=attachments,
                is_claimed=is_claimed,
                is_deletion_protected=message_has_protected_attachments(
                    attachments,
                    is_claimed=is_claimed,
                ),
            )
        )

    created_messages = Message.objects.bulk_create(messages_to_create)

    # 批量清除相关庄园的未读消息缓存
    manor_ids = {data["manor"].id for data in messages_data}
    cache_keys = [CacheKeys.unread_count(manor_id) for manor_id in manor_ids]
    _safe_cache_delete_many(cache_keys)

    return created_messages


def delete_message_queryset(
    queryset: QuerySet[Message],
    *,
    batch_size: int | None = None,
    max_batches: int | None = None,
    budget_seconds: float | None = None,
    dry_run: bool = False,
    before_delete_batch: Callable[[QuerySet[Message]], object] | None = None,
) -> MessageDeleteResult:
    """删除符合资格的消息，并单独统计受保护消息。"""
    effective_batch_size = batch_size if batch_size is not None else _MESSAGE_DELETE_BATCH_SIZE
    if effective_batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if max_batches is not None and max_batches <= 0:
        raise ValueError("max_batches must be positive")
    if budget_seconds is not None and budget_seconds <= 0:
        raise ValueError("budget_seconds must be positive")

    database_alias = queryset.db
    deleted_count = 0
    protected_count = 0
    last_message_id = 0
    processed_batches = 0
    deadline = time.monotonic() + budget_seconds if budget_seconds is not None else None
    while True:
        if max_batches is not None and processed_batches >= max_batches:
            break
        if deadline is not None and processed_batches > 0 and time.monotonic() >= deadline:
            break
        candidate_ids = list(
            queryset.filter(id__gt=last_message_id).order_by("id").values_list("id", flat=True)[:effective_batch_size]
        )
        if not candidate_ids:
            break
        processed_batches += 1
        last_message_id = candidate_ids[-1]

        if dry_run:
            candidates = list(
                queryset.filter(id__in=candidate_ids).only("id", "attachments", "is_claimed").order_by("id")
            )
            protected_count += sum(1 for message in candidates if message.has_protected_attachments)
            deleted_count += sum(1 for message in candidates if not message.has_protected_attachments)
            if len(candidate_ids) < effective_batch_size:
                break
            continue

        deleted_manor_ids: set[int] = set()
        with transaction.atomic(using=database_alias):
            locked_messages = list(
                queryset.select_for_update()
                .filter(id__in=candidate_ids)
                .only("id", "manor_id", "attachments", "is_claimed", "is_deletion_protected")
                .order_by("id")
            )
            protection_states = [(message, message.has_protected_attachments) for message in locked_messages]
            protected_messages = [message for message, is_protected in protection_states if is_protected]
            protected_count += len(protected_messages)
            stale_false_marker_ids = [message.id for message in protected_messages if not message.is_deletion_protected]
            if stale_false_marker_ids:
                Message.objects.using(database_alias).filter(id__in=stale_false_marker_ids).update(
                    is_deletion_protected=True
                )
            eligible_messages = [message for message, is_protected in protection_states if not is_protected]

            if eligible_messages:
                eligible_ids = [message.id for message in eligible_messages]
                eligible_queryset = Message.objects.using(database_alias).filter(id__in=eligible_ids).order_by("id")
                if before_delete_batch is not None:
                    before_delete_batch(eligible_queryset)
                    revalidated_messages = list(
                        Message.objects.using(database_alias)
                        .filter(id__in=eligible_ids)
                        .only("id", "attachments", "is_claimed", "kind", "title")
                        .order_by("id")
                    )
                    protected_after_callback = [
                        message for message in revalidated_messages if message.has_protected_attachments
                    ]
                    if protected_after_callback:
                        raise ProtectedError(
                            "未领取附件消息禁止删除",
                            set(protected_after_callback),
                        )
                    eligible_ids = [message.id for message in revalidated_messages]
                    eligible_queryset = Message.objects.using(database_alias).filter(id__in=eligible_ids).order_by("id")
                with _allow_prevalidated_message_deletions(database_alias, eligible_ids):
                    _deleted_total, deleted_details = eligible_queryset.delete()
                batch_deleted = int(deleted_details.get(Message._meta.label, 0))
                deleted_count += batch_deleted
                if batch_deleted > 0:
                    deleted_manor_ids = {message.manor_id for message in eligible_messages}

        if deleted_manor_ids:
            for manor_id in sorted(deleted_manor_ids):
                _invalidate_unread_count_cache(manor_id)

        if len(candidate_ids) < effective_batch_size:
            break

    return MessageDeleteResult(deleted_count=deleted_count, protected_count=protected_count)


def expire_stale_hermit_messages(
    *,
    now: datetime | None = None,
    created_before: datetime | None = None,
    limit: int = 200,
) -> int:
    """将已超领取时限的未领隐士邮件落盘标记过期并解除删除保护，避免长期滞留无法清理。"""
    current_time = now or timezone.now()
    safe_limit = max(1, int(limit))
    batch_size = 200
    qs = Message.objects.filter(
        kind=Message.Kind.REWARD,
        is_claimed=False,
        is_deletion_protected=True,
        attachments__has_key="hermit_guest",
    )
    if created_before is not None:
        qs = qs.filter(created_at__lt=created_before)

    updated = 0
    last_id = 0
    while updated < safe_limit:
        candidates = list(qs.filter(id__gt=last_id).order_by("id").values_list("id", "attachments")[:batch_size])
        if not candidates:
            break

        expired_ids: list[int] = []
        remaining_quota = safe_limit - updated
        exhausted_batch = True
        for msg_id, raw_attachments in candidates:
            last_id = int(msg_id)
            entry = normalize_message_hermit_guest(raw_attachments)
            if entry is None or bool(entry.get("expired")):
                continue
            if message_hermit_guest_is_expired(raw_attachments, now=current_time):
                expired_ids.append(int(msg_id))
                if len(expired_ids) >= remaining_quota:
                    exhausted_batch = False
                    break

        if expired_ids:
            with transaction.atomic():
                locked_messages = list(
                    Message.objects.select_for_update().filter(id__in=expired_ids, is_claimed=False).order_by("id")
                )
                for msg in locked_messages:
                    entry = normalize_message_hermit_guest(msg.attachments)
                    if entry is None or bool(entry.get("expired")):
                        continue
                    if not message_hermit_guest_is_expired(msg.attachments, now=current_time):
                        continue
                    _mark_hermit_message_expired_locked(msg)
                    updated += 1

        if exhausted_batch and len(candidates) < batch_size:
            break

    return updated


def delete_expired_messages(
    cutoff,
    *,
    batch_size: int | None = None,
    max_batches: int | None = None,
    budget_seconds: float | None = None,
    dry_run: bool = False,
) -> MessageDeleteResult:
    """删除过期消息，同时保留未领取附件消息；跳过已知仍受保护的旧邮件避免每小时重复锁扫。"""
    dry_run_expired_hermit_deletable = 0
    if not dry_run:
        expire_stale_hermit_messages(created_before=cutoff)
    else:
        for raw_attachments in (
            Message.objects.filter(
                created_at__lt=cutoff,
                is_deletion_protected=True,
                is_claimed=False,
                attachments__has_key="hermit_guest",
            )
            .values_list("attachments", flat=True)
            .iterator(chunk_size=200)
        ):
            if not message_has_protected_attachments(raw_attachments, is_claimed=False):
                dry_run_expired_hermit_deletable += 1
    stale_protected_filter = Q(is_claimed=True) | Q(attachments={}) | Q(attachments__isnull=True)
    stale_protected_result = delete_message_queryset(
        Message.objects.filter(created_at__lt=cutoff, is_deletion_protected=True).filter(stale_protected_filter),
        batch_size=batch_size,
        max_batches=max_batches,
        budget_seconds=budget_seconds,
        dry_run=dry_run,
    )
    skipped_protected_count = (
        Message.objects.filter(created_at__lt=cutoff, is_deletion_protected=True, is_claimed=False)
        .exclude(Q(attachments={}) | Q(attachments__isnull=True))
        .count()
    )
    unprotected_marker_result = delete_message_queryset(
        Message.objects.filter(created_at__lt=cutoff, is_deletion_protected=False),
        batch_size=batch_size,
        max_batches=max_batches,
        budget_seconds=budget_seconds,
        dry_run=dry_run,
    )
    return MessageDeleteResult(
        deleted_count=(
            stale_protected_result.deleted_count
            + unprotected_marker_result.deleted_count
            + dry_run_expired_hermit_deletable
        ),
        protected_count=(
            max(0, skipped_protected_count - dry_run_expired_hermit_deletable)
            + stale_protected_result.protected_count
            + unprotected_marker_result.protected_count
        ),
    )


def cleanup_old_messages(manor: Manor) -> MessageDeleteResult:
    """
    删除超过保留期限的旧消息。

    Args:
        manor: 庄园对象
    """
    # 保留期以“天”为单位，清理无需高频执行；这里对重复清理请求按庄园节流（默认 6 小时一次）。
    cleanup_gate_timeout = 6 * 60 * 60
    cleanup_gate_key = f"messages:cleanup_old:{manor.id}"
    if not _safe_cache_add(
        cleanup_gate_key, "1", timeout=cleanup_gate_timeout
    ) and not _allow_cleanup_via_local_fallback(manor.id, cleanup_gate_timeout):
        return MessageDeleteResult(deleted_count=0, protected_count=0)

    threshold = timezone.now() - timedelta(days=MESSAGE_RETENTION_DAYS)
    return delete_message_queryset(manor.messages.filter(created_at__lt=threshold))


def list_messages(manor: Manor):
    """
    获取庄园的最新消息列表。

    Args:
        manor: 庄园对象

    Returns:
        消息查询集（按创建时间倒序）
    """
    return manor.messages.order_by("-created_at")


def delete_messages(manor: Manor, message_ids) -> MessageDeleteResult:
    """
    批量删除玩家选中的消息。

    先非锁过滤归属主键，再按主键精确加锁删除，避免 MySQL 在
    (manor_id, ...) 二级索引上产生范围/间隙锁而与并发领取或标记已读死锁。

    Args:
        manor: 庄园对象
        message_ids: 消息ID列表
    """
    owned_ids = list(manor.messages.filter(id__in=message_ids).order_by("id").values_list("id", flat=True))
    if not owned_ids:
        return MessageDeleteResult(deleted_count=0, protected_count=0)
    return delete_message_queryset(Message.objects.filter(id__in=owned_ids))


def delete_read_messages(manor: Manor) -> MessageDeleteResult:
    """删除所有已读消息（自动保留受保护的未领取附件消息）。"""
    return delete_message_queryset(manor.messages.filter(is_read=True))


def delete_all_messages(manor: Manor) -> MessageDeleteResult:
    """
    一键清空所有消息。

    Args:
        manor: 庄园对象
    """
    return delete_message_queryset(manor.messages.all())


def set_message_queryset_read_state(queryset: QuerySet[Message], *, is_read: bool) -> int:
    """分批更新消息已读状态，提交后清除相关庄园缓存。"""
    database_alias = queryset.db
    updated_count = 0
    last_message_id = 0
    with transaction.atomic(using=database_alias):
        while True:
            rows = list(
                queryset.select_for_update()
                .filter(pk__gt=last_message_id)
                .order_by("pk")
                .values_list("pk", "manor_id")[:1000]
            )
            if not rows:
                break
            last_message_id = rows[-1][0]
            updated_count += (
                Message.objects.using(database_alias)
                .filter(pk__in=[message_id for message_id, _manor_id in rows])
                .update(is_read=is_read)
            )
            cache_keys = [CacheKeys.unread_count(manor_id) for manor_id in {row[1] for row in rows}]
            transaction.on_commit(partial(_safe_cache_delete_many, cache_keys), using=database_alias)
    return updated_count


def mark_messages_read(manor: Manor, message_ids):
    """
    将指定的消息标记为已读（不删除）。

    先非锁校验归属主键，再仅按主键过滤执行 UPDATE，强制命中 PRIMARY
    避免 MySQL 选走 (manor_id, is_read, -created_at) 二级索引导致逆序范围锁死锁。

    Args:
        manor: 庄园对象
        message_ids: 消息ID列表
    """
    owned_ids = list(manor.messages.filter(id__in=message_ids).order_by("id").values_list("id", flat=True))
    if owned_ids:
        Message.objects.filter(id__in=owned_ids, is_read=False).update(is_read=True)

    # 清除未读消息数缓存
    _invalidate_unread_count_cache(manor.id)


def mark_all_messages_read(manor: Manor):
    """
    一键将所有消息标记为已读，清除UI中的未读标记。

    Args:
        manor: 庄园对象
    """
    manor.messages.filter(is_read=False).update(is_read=True)

    # 清除未读消息数缓存
    _invalidate_unread_count_cache(manor.id)


def unread_message_count(manor: Manor) -> int:
    """
    获取未读消息数量（用于显示通知点）。

    使用 5 秒缓存来避免频繁查询数据库。

    Args:
        manor: 庄园对象

    Returns:
        未读消息数量
    """
    cache_key = CacheKeys.unread_count(manor.id)
    count = _safe_cache_get(cache_key)

    if count is None:
        count = manor.messages.filter(is_read=False).count()
        _safe_cache_set(cache_key, count, timeout=CACHE_TIMEOUT_SHORT)

    return count


def _grant_message_assets_locked(
    manor: Manor,
    *,
    title: str,
    resources: dict[str, int],
    items: dict[str, int],
    bound_items: dict[str, int],
    item_templates_map: dict[str, ItemTemplate],
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """在已锁定 Manor 的事务内发放单封邮件的资源、非绑定道具与绑定道具。"""
    claimed_resources: dict[str, int] = {}
    if resources:
        claimed_resources, _overflow = grant_resources_locked(
            manor,
            resources,
            note=f"邮件附件：{title}",
            reason=ResourceEvent.Reason.ADMIN_ADJUST,
            sync_production=False,
        )

    claimed_items: dict[str, int] = {}
    claimed_bound_items: dict[str, int] = {}
    for item_key, quantity in items.items():
        if quantity <= 0:
            continue
        add_item_to_inventory_locked(
            manor,
            item_key,
            quantity,
            template=item_templates_map[item_key],
            is_bound=False,
        )
        claimed_items[item_key] = quantity

    for item_key, quantity in bound_items.items():
        if quantity <= 0:
            continue
        add_item_to_inventory_locked(
            manor,
            item_key,
            quantity,
            template=item_templates_map[item_key],
            is_bound=True,
        )
        claimed_bound_items[item_key] = quantity

    return claimed_resources, claimed_items, claimed_bound_items


def _find_missing_attachment_item_error(
    items: dict[str, int],
    bound_items: dict[str, int],
    item_templates_map: dict[str, ItemTemplate],
) -> ItemNotFoundError | None:
    missing_bound = set(bound_items) - set(item_templates_map)
    if missing_bound:
        return ItemNotFoundError("绑定附件物品不存在，请联系管理员", item_key=sorted(missing_bound)[0])
    missing_items = set(items) - set(item_templates_map)
    if missing_items:
        return ItemNotFoundError("附件物品不存在，请联系管理员", item_key=sorted(missing_items)[0])
    return None


_EXPIRED_GUEST_RETURN_SENTINEL = object()
_EXPIRED_HERMIT_GUEST_SENTINEL = object()


def _mark_hermit_message_expired_locked(locked_message: Message) -> None:
    attachments = dict(locked_message.attachments or {})
    hermit_entry = dict(attachments.get("hermit_guest") or {})
    if hermit_entry:
        hermit_entry["expired"] = True
        attachments["hermit_guest"] = hermit_entry
        locked_message.attachments = attachments
    locked_message.is_deletion_protected = message_has_protected_attachments(
        locked_message.attachments,
        is_claimed=locked_message.is_claimed,
    )
    locked_message.save(update_fields=["attachments", "is_deletion_protected"])


def _claim_hermit_guest_attachment_locked(
    locked_manor: Manor,
    hermit_guest: dict[str, object],
    *,
    title: str,
) -> tuple[dict[str, object], dict[str, int]]:
    """在已锁庄园的事务内领取隐士门客附件；已拥有同隐士时自动折算为高士赠礼避免卡信。"""
    from guests.models import GuestTemplate
    from guests.services.recruitment_guests import create_guest_from_template
    from guests.services.training import ensure_auto_training

    template_key = str(hermit_guest.get("template_key") or "").strip()
    template = GuestTemplate.objects.filter(key=template_key, is_hermit=True).first()
    if template is None:
        raise GameError("隐士模板配置不存在，请联系管理员")

    if locked_manor.guests.filter(template=template).exists():
        # 已拥有该隐士时自动折算为高士赠礼，避免邮件永远无法领取或产生重复隐士。
        from ..resource_nodes.config import get_resource_node_config

        fallback_gift = get_resource_node_config().hermit.fallback_gift
        fallback_resources = {k: int(v) for k, v in (fallback_gift.get("resources") or {}).items() if int(v) > 0}
        fallback_items = {k: int(v) for k, v in (fallback_gift.get("items") or {}).items() if int(v) > 0}
        item_templates_map = (
            {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=fallback_items.keys())}
            if fallback_items
            else {}
        )
        valid_fallback_items = {k: qty for k, qty in fallback_items.items() if k in item_templates_map}
        granted_resources, granted_items, _ = _grant_message_assets_locked(
            locked_manor,
            title=f"{title}（已拥有折算高士赠礼）",
            resources=fallback_resources,
            items=valid_fallback_items,
            bound_items={},
            item_templates_map=item_templates_map,
        )
        summary: dict[str, int] = dict(granted_resources)
        for item_key, qty in granted_items.items():
            summary[f"item_{item_key}"] = summary.get(f"item_{item_key}", 0) + qty
        claimed_payload: dict[str, object] = {
            **hermit_guest,
            "template_key": str(template.key),
            "guest_name": str(template.name),
            "rarity": str(template.rarity),
            "rarity_label": "隐士",
            "expired": False,
            "converted_to_gift": True,
        }
        return claimed_payload, summary

    if locked_manor.active_guest_count >= locked_manor.guest_capacity:
        raise GameError("聚贤庄已满，请先腾出空位或送闲置门客前往逍遥山庄后再领取隐士。")

    recruited_guest = create_guest_from_template(
        manor=locked_manor,
        template=template,
        assign_fallback_avatar=True,
    )
    ensure_auto_training(recruited_guest)
    claimed_payload = {
        **hermit_guest,
        "template_key": str(template.key),
        "guest_name": recruited_guest.display_name,
        "rarity": str(template.rarity),
        "rarity_label": "隐士",
        "expired": False,
        "converted_to_gift": False,
    }
    return claimed_payload, {f"hermit_guest_{recruited_guest.display_name}": 1}


def _claim_qiannv_guest_attachment_locked(
    locked_manor: Manor,
    qiannv_guest: dict[str, object],
) -> tuple[dict[str, object], str]:
    """在已锁庄园的事务内领取倩女幽魂剧情门客附件，返回已领取快照与汇总键。"""
    from ..qiannv_rewards import claim_pending_locked

    role = str(qiannv_guest["role"])
    recruited_guest = claim_pending_locked(locked_manor, role)
    claimed_payload: dict[str, object] = {
        **qiannv_guest,
        "role": role,
        "template_key": str(recruited_guest.template.key),
        "guest_name": recruited_guest.display_name,
        "rarity": str(recruited_guest.template.rarity),
        "rarity_label": str(recruited_guest.template.get_rarity_display()),
    }
    return claimed_payload, f"qiannv_guest_{recruited_guest.display_name}"


def claim_message_attachments(message: Message) -> Dict:
    """
    领取消息附件，将资源、道具或暂存的归还门客发放到玩家账户。

    This function uses row-level locking to prevent race conditions
    in concurrent claim attempts.
    """
    result = _claim_message_attachments_atomic(message)
    if result is _EXPIRED_GUEST_RETURN_SENTINEL:
        raise GameError("门客归还附件已超过24小时，门客已自动释放")
    if result is _EXPIRED_HERMIT_GUEST_SENTINEL:
        raise GameError("隐士结缘信物已超过领取时限，隐士已云游远去")
    return result  # type: ignore[return-value]


@transaction.atomic
def _claim_message_attachments_atomic(message: Message) -> Dict | object:
    # 严格按 Manor -> Message 锁序加锁，与一键批量领取保持一致，避免并发死锁。
    manor_id = getattr(message, "manor_id", None)
    if manor_id is None:
        manor_id = Message.objects.filter(pk=message.pk).values_list("manor_id", flat=True).first()
    if manor_id is None:
        raise MessageNotFoundError()

    manor = Manor.objects.select_for_update().filter(pk=manor_id).first()
    if manor is None:
        raise MessageNotFoundError()

    locked_message = (
        Message.objects.select_for_update(of=self_lock_targets()).filter(pk=message.pk, manor_id=manor.pk).first()
    )

    if locked_message is None:
        raise MessageNotFoundError()

    if not locked_message.has_attachments:
        raise NoAttachmentError()

    # Check claim status AFTER acquiring lock
    if locked_message.is_claimed:
        raise AttachmentAlreadyClaimedError()
    attachments = dict(locked_message.attachments or {})
    guest_return = normalize_message_guest_return(attachments)
    qiannv_guest = normalize_message_qiannv_guest(attachments)
    hermit_guest = normalize_message_hermit_guest(attachments)
    claimed_summary: Dict[str, int] = {}
    claimed_guest_return: dict[str, object] | None = None
    claimed_qiannv_guest: dict[str, object] | None = None
    claimed_hermit_guest: dict[str, object] | None = None

    if guest_return is not None:
        from ...models import JailPrisoner
        from ..jail_return import (
            claim_pending_return_prisoner_locked,
            expire_pending_return_prisoner_locked,
            mark_return_message_expired_locked,
        )

        if guest_return.get("expired"):
            mark_return_message_expired_locked(locked_message)
            return _EXPIRED_GUEST_RETURN_SENTINEL

        prisoner = JailPrisoner.objects.select_for_update().filter(pk=int(guest_return["prisoner_id"])).first()
        if prisoner is None or prisoner.status == JailPrisoner.Status.RELEASED:
            mark_return_message_expired_locked(locked_message)
            return _EXPIRED_GUEST_RETURN_SENTINEL
        if prisoner.status == JailPrisoner.Status.PENDING_RETURN and expire_pending_return_prisoner_locked(
            prisoner,
            locked_message=locked_message,
        ):
            mark_return_message_expired_locked(locked_message)
            return _EXPIRED_GUEST_RETURN_SENTINEL

        restored_guest, destination = claim_pending_return_prisoner_locked(manor, prisoner.pk)
        claimed_guest_return = {
            **guest_return,
            "guest_name": restored_guest.display_name,
            "level": int(restored_guest.level),
            "destination": destination,
            "expired": False,
        }
        claimed_summary[f"guest_return_{restored_guest.display_name}（Lv.{restored_guest.level}）"] = 1

    resources, items = normalize_message_attachment_buckets(attachments)
    # 管理表单以外的脚本也可写入邮件；领取前必须校验，避免截断数量或丢失绑定奖励。
    try:
        _validate_attachment_bucket(attachments.get("bound_items", {}), "bound_items")
    except ValidationError as exc:
        raise GameError("绑定附件配置无效，请联系管理员") from exc
    bound_items = {key: int(amount) for key, amount in normalize_bound_message_items(attachments).items()}
    item_templates_map = (
        {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=items.keys() | bound_items.keys())}
        if items or bound_items
        else {}
    )
    missing_error = _find_missing_attachment_item_error(items, bound_items, item_templates_map)
    if missing_error is not None:
        raise missing_error

    if qiannv_guest is not None:
        claimed_qiannv_guest, summary_key = _claim_qiannv_guest_attachment_locked(manor, qiannv_guest)
        claimed_summary[summary_key] = 1

    if hermit_guest is not None:
        if message_hermit_guest_is_expired(attachments):
            has_other_claimable_assets = bool(
                resources
                or items
                or bound_items
                or claimed_guest_return is not None
                or claimed_qiannv_guest is not None
            )
            _mark_hermit_message_expired_locked(locked_message)
            if not has_other_claimable_assets:
                return _EXPIRED_HERMIT_GUEST_SENTINEL
            attachments = dict(locked_message.attachments or {})
            claimed_hermit_guest = {
                **dict(normalize_message_hermit_guest(attachments) or hermit_guest),
                "expired": True,
            }
        else:
            claimed_hermit_guest, hermit_summary = _claim_hermit_guest_attachment_locked(
                manor,
                hermit_guest,
                title=locked_message.title,
            )
            for s_key, s_val in hermit_summary.items():
                claimed_summary[s_key] = claimed_summary.get(s_key, 0) + int(s_val)

    claimed_resources, claimed_items, claimed_bound_items = _grant_message_assets_locked(
        manor,
        title=locked_message.title,
        resources=resources,
        items=items,
        bound_items=bound_items,
        item_templates_map=item_templates_map,
    )
    if claimed_resources:
        for res_key, res_val in claimed_resources.items():
            claimed_summary[res_key] = claimed_summary.get(res_key, 0) + int(res_val)
    for item_key, quantity in claimed_items.items():
        claimed_summary[f"item_{item_key}"] = claimed_summary.get(f"item_{item_key}", 0) + quantity
    for item_key, quantity in claimed_bound_items.items():
        claimed_summary[f"bound_item_{item_key}"] = claimed_summary.get(f"bound_item_{item_key}", 0) + quantity

    # 标记为已领取
    locked_message.is_claimed = True
    locked_message.is_deletion_protected = False
    locked_message.is_read = True
    claimed_block: dict[str, object] = {
        "resources": claimed_resources,
        "items": claimed_items,
    }
    if bound_items:
        claimed_block["bound_items"] = claimed_bound_items
    if claimed_guest_return is not None:
        claimed_block["guest_return"] = claimed_guest_return
    if claimed_qiannv_guest is not None:
        claimed_block["qiannv_guest"] = claimed_qiannv_guest
    if claimed_hermit_guest is not None:
        claimed_block["hermit_guest"] = claimed_hermit_guest
    attachments["claimed"] = claimed_block
    locked_message.attachments = attachments
    locked_message.save(update_fields=["is_claimed", "is_deletion_protected", "is_read", "attachments"])
    transaction.on_commit(partial(_invalidate_unread_count_cache, manor.id), robust=True)

    return claimed_summary


def claim_all_message_attachments(manor: Manor) -> MessageBulkClaimResult:
    """单事务聚合批量领取庄园全部未领取的消息附件，避免逐封开事务与重复写库。"""
    claimable_filter = Q(is_deletion_protected=True) | ~Q(attachments={})
    if not manor.messages.filter(is_claimed=False).filter(claimable_filter).exists():
        return MessageBulkClaimResult(claimed_count=0, claimed_summary={}, failed_count=0, first_error="")

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        # 先非锁读筛出候选主键，再按主键精确加记录锁（Record Lock），
        # 避免在 MySQL InnoDB (manor_id, is_claimed) 二级索引上产生范围 Gap Lock
        # 阻塞同庄园并发 create_message 写入或锁定无关普通战报行。
        candidate_ids = list(
            Message.objects.filter(manor_id=locked_manor.pk, is_claimed=False)
            .filter(claimable_filter)
            .order_by("id")
            .values_list("id", flat=True)[:_MESSAGE_BULK_CLAIM_BATCH_SIZE]
        )
        if not candidate_ids:
            return MessageBulkClaimResult(claimed_count=0, claimed_summary={}, failed_count=0, first_error="")
        # 仅按 pk__in 精确锁主键（强制走 PRIMARY range，仅加 X,REC_NOT_GAP，
        # 不在 (manor_id, is_read/is_claimed) 二级索引上加锁，也不产生 filesort），
        # 锁后再复核归属、领取状态与附件有效性，避免阻塞同庄园普通消息的删除与已读。
        locked_messages = [
            msg
            for msg in Message.objects.select_for_update().filter(pk__in=candidate_ids).order_by("id")
            if msg.manor_id == locked_manor.pk and not msg.is_claimed and msg.has_attachments
        ]
        if not locked_messages:
            return MessageBulkClaimResult(claimed_count=0, claimed_summary={}, failed_count=0, first_error="")

        parsed_entries: list[tuple[Message, dict, dict[str, int], dict[str, int], dict[str, int]]] = []
        guest_return_entries: list[
            tuple[Message, dict, dict, dict | None, dict[str, int], dict[str, int], dict[str, int]]
        ] = []
        qiannv_guest_entries: list[tuple[Message, dict, dict, dict[str, int], dict[str, int], dict[str, int]]] = []
        hermit_guest_entries: list[tuple[Message, dict, dict, dict[str, int], dict[str, int], dict[str, int]]] = []
        all_item_keys: set[str] = set()
        failed_count = 0
        first_error = ""

        for msg in locked_messages:
            attachments = dict(msg.attachments or {})
            guest_return = normalize_message_guest_return(attachments)
            qiannv_guest = normalize_message_qiannv_guest(attachments)
            hermit_guest = normalize_message_hermit_guest(attachments)
            resources, items = normalize_message_attachment_buckets(attachments)
            try:
                _validate_attachment_bucket(attachments.get("bound_items", {}), "bound_items")
                bound_items = {key: int(amount) for key, amount in normalize_bound_message_items(attachments).items()}
                clean_items = {
                    key: int(qty) for key, qty in items.items() if not isinstance(qty, bool) and int(qty) > 0
                }
                clean_resources = {
                    key: int(qty) for key, qty in resources.items() if not isinstance(qty, bool) and int(qty) > 0
                }
            except (ValidationError, TypeError, ValueError) as exc:
                failed_count += 1
                err_msg = (
                    "绑定附件配置无效，请联系管理员"
                    if isinstance(exc, ValidationError)
                    else "附件配置格式无效，请联系管理员"
                )
                if not first_error:
                    first_error = err_msg
                logger.warning(
                    "claim_all_message_attachments skipped invalid message: manor_id=%s message_id=%s error=%s",
                    locked_manor.id,
                    msg.id,
                    exc,
                )
                continue
            all_item_keys.update(clean_items.keys())
            all_item_keys.update(bound_items.keys())
            if guest_return is not None:
                guest_return_entries.append(
                    (msg, attachments, guest_return, qiannv_guest, clean_resources, clean_items, bound_items)
                )
            elif qiannv_guest is not None:
                qiannv_guest_entries.append((msg, attachments, qiannv_guest, clean_resources, clean_items, bound_items))
            elif hermit_guest is not None:
                if hermit_guest.get("expired") and not clean_resources and not clean_items and not bound_items:
                    continue
                hermit_guest_entries.append((msg, attachments, hermit_guest, clean_resources, clean_items, bound_items))
            else:
                parsed_entries.append((msg, attachments, clean_resources, clean_items, bound_items))

        item_templates_map = (
            {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=all_item_keys)} if all_item_keys else {}
        )

        valid_entries: list[tuple[Message, dict, dict[str, int], dict[str, int], dict[str, int]]] = []
        aggregated_resources: dict[str, int] = {}
        aggregated_items: dict[str, int] = {}
        aggregated_bound_items: dict[str, int] = {}

        for msg, attachments, clean_resources, clean_items, bound_items in parsed_entries:
            err = _find_missing_attachment_item_error(clean_items, bound_items, item_templates_map)
            if err is not None:
                failed_count += 1
                if not first_error:
                    first_error = str(err)
                logger.warning(
                    "claim_all_message_attachments skipped invalid message: manor_id=%s message_id=%s error=%s",
                    locked_manor.id,
                    msg.id,
                    err,
                )
                continue

            valid_entries.append((msg, attachments, clean_resources, clean_items, bound_items))
            for key, amount in clean_resources.items():
                aggregated_resources[key] = aggregated_resources.get(key, 0) + amount
            for key, amount in clean_items.items():
                aggregated_items[key] = aggregated_items.get(key, 0) + amount
            for key, amount in bound_items.items():
                aggregated_bound_items[key] = aggregated_bound_items.get(key, 0) + amount

        guest_claimed_count = 0
        guest_claimed_summary: dict[str, int] = {}
        if guest_return_entries:
            from ...models import JailPrisoner
            from ..jail_return import (
                claim_pending_return_prisoner_locked,
                expire_pending_return_prisoner_locked,
                mark_return_message_expired_locked,
            )

            # 统一按 Manor -> Message(pk ASC) -> JailPrisoner(pk ASC) 顺序预锁囚徒行。
            prisoner_ids_to_lock = sorted(
                {
                    int(g_payload["prisoner_id"])
                    for _g_msg, _g_att, g_payload, _q_payload, _g_res, _g_items, _g_bound in guest_return_entries
                    if not g_payload.get("expired")
                }
            )
            locked_prisoners_by_id = (
                {
                    int(row.pk): row
                    for row in JailPrisoner.objects.select_for_update(of=self_lock_targets())
                    .select_related("guest_template")
                    .filter(pk__in=prisoner_ids_to_lock)
                    .order_by("pk")
                }
                if prisoner_ids_to_lock
                else {}
            )

            for g_msg, g_attachments, g_payload, q_payload, g_resources, g_items, g_bound_items in guest_return_entries:
                if g_payload.get("expired"):
                    mark_return_message_expired_locked(g_msg)
                    failed_count += 1
                    if not first_error:
                        first_error = "门客归还附件已超过24小时，门客已自动释放"
                    continue
                prisoner = locked_prisoners_by_id.get(int(g_payload["prisoner_id"]))
                if prisoner is None or prisoner.status == JailPrisoner.Status.RELEASED:
                    mark_return_message_expired_locked(g_msg)
                    failed_count += 1
                    if not first_error:
                        first_error = "门客归还附件已超过24小时，门客已自动释放"
                    continue
                if prisoner.status == JailPrisoner.Status.PENDING_RETURN and expire_pending_return_prisoner_locked(
                    prisoner,
                    locked_message=g_msg,
                ):
                    mark_return_message_expired_locked(g_msg)
                    failed_count += 1
                    if not first_error:
                        first_error = "门客归还附件已超过24小时，门客已自动释放"
                    continue
                missing_err = _find_missing_attachment_item_error(g_items, g_bound_items, item_templates_map)
                if missing_err is not None:
                    failed_count += 1
                    if not first_error:
                        first_error = str(missing_err)
                    logger.warning(
                        "claim_all_message_attachments skipped invalid message: manor_id=%s message_id=%s error=%s",
                        locked_manor.id,
                        g_msg.id,
                        missing_err,
                    )
                    continue
                try:
                    with transaction.atomic():
                        restored_guest, destination = claim_pending_return_prisoner_locked(locked_manor, prisoner.pk)
                        q_claimed_payload = None
                        q_summary_key = None
                        if q_payload is not None:
                            q_claimed_payload, q_summary_key = _claim_qiannv_guest_attachment_locked(
                                locked_manor, q_payload
                            )
                        g_claimed_resources, g_claimed_items, g_claimed_bound_items = _grant_message_assets_locked(
                            locked_manor,
                            title=g_msg.title,
                            resources=g_resources,
                            items=g_items,
                            bound_items=g_bound_items,
                            item_templates_map=item_templates_map,
                        )
                        g_msg.is_claimed = True
                        g_msg.is_deletion_protected = False
                        g_msg.is_read = True
                        claimed_block: dict[str, object] = {
                            "resources": g_claimed_resources,
                            "items": g_claimed_items,
                            "guest_return": {
                                **g_payload,
                                "guest_name": restored_guest.display_name,
                                "level": int(restored_guest.level),
                                "destination": destination,
                                "expired": False,
                            },
                        }
                        if q_claimed_payload is not None:
                            claimed_block["qiannv_guest"] = q_claimed_payload
                        if g_bound_items:
                            claimed_block["bound_items"] = g_claimed_bound_items
                        g_attachments["claimed"] = claimed_block
                        g_msg.attachments = g_attachments
                        g_msg.save(update_fields=["is_claimed", "is_deletion_protected", "is_read", "attachments"])
                        key = f"guest_return_{restored_guest.display_name}（Lv.{restored_guest.level}）"
                        guest_claimed_summary[key] = guest_claimed_summary.get(key, 0) + 1
                        if q_summary_key is not None:
                            guest_claimed_summary[q_summary_key] = guest_claimed_summary.get(q_summary_key, 0) + 1
                        for res_key, amount in g_claimed_resources.items():
                            if amount:
                                guest_claimed_summary[res_key] = guest_claimed_summary.get(res_key, 0) + int(amount)
                        for item_key, qty in g_claimed_items.items():
                            summary_key = f"item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        for item_key, qty in g_claimed_bound_items.items():
                            summary_key = f"bound_item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        guest_claimed_count += 1
                except GameError as exc:
                    if g_resources:
                        locked_manor.refresh_from_db()
                    failed_count += 1
                    if not first_error:
                        first_error = str(exc)

        if qiannv_guest_entries:
            for q_msg, q_attachments, q_payload, q_resources, q_items, q_bound_items in qiannv_guest_entries:
                missing_err = _find_missing_attachment_item_error(q_items, q_bound_items, item_templates_map)
                if missing_err is not None:
                    failed_count += 1
                    if not first_error:
                        first_error = str(missing_err)
                    logger.warning(
                        "claim_all_message_attachments skipped invalid message: manor_id=%s message_id=%s error=%s",
                        locked_manor.id,
                        q_msg.id,
                        missing_err,
                    )
                    continue
                try:
                    with transaction.atomic():
                        q_claimed_payload, q_summary_key = _claim_qiannv_guest_attachment_locked(
                            locked_manor, q_payload
                        )
                        q_claimed_resources, q_claimed_items, q_claimed_bound_items = _grant_message_assets_locked(
                            locked_manor,
                            title=q_msg.title,
                            resources=q_resources,
                            items=q_items,
                            bound_items=q_bound_items,
                            item_templates_map=item_templates_map,
                        )
                        q_msg.is_claimed = True
                        q_msg.is_deletion_protected = False
                        q_msg.is_read = True
                        claimed_block = {
                            "resources": q_claimed_resources,
                            "items": q_claimed_items,
                            "qiannv_guest": q_claimed_payload,
                        }
                        if q_bound_items:
                            claimed_block["bound_items"] = q_claimed_bound_items
                        q_attachments["claimed"] = claimed_block
                        q_msg.attachments = q_attachments
                        q_msg.save(update_fields=["is_claimed", "is_deletion_protected", "is_read", "attachments"])
                        guest_claimed_summary[q_summary_key] = guest_claimed_summary.get(q_summary_key, 0) + 1
                        for res_key, amount in q_claimed_resources.items():
                            if amount:
                                guest_claimed_summary[res_key] = guest_claimed_summary.get(res_key, 0) + int(amount)
                        for item_key, qty in q_claimed_items.items():
                            summary_key = f"item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        for item_key, qty in q_claimed_bound_items.items():
                            summary_key = f"bound_item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        guest_claimed_count += 1
                except GameError as exc:
                    if q_resources:
                        locked_manor.refresh_from_db()
                    failed_count += 1
                    if not first_error:
                        first_error = str(exc)

        if hermit_guest_entries:
            for h_msg, h_attachments, h_payload, h_resources, h_items, h_bound_items in hermit_guest_entries:
                hermit_expired = message_hermit_guest_is_expired(h_attachments)
                if hermit_expired and not h_resources and not h_items and not h_bound_items:
                    _mark_hermit_message_expired_locked(h_msg)
                    failed_count += 1
                    if not first_error:
                        first_error = "隐士结缘信物已超过领取时限，隐士已云游远去"
                    continue
                missing_err = _find_missing_attachment_item_error(h_items, h_bound_items, item_templates_map)
                if missing_err is not None:
                    failed_count += 1
                    if not first_error:
                        first_error = str(missing_err)
                    logger.warning(
                        "claim_all_message_attachments skipped invalid message: manor_id=%s message_id=%s error=%s",
                        locked_manor.id,
                        h_msg.id,
                        missing_err,
                    )
                    continue
                try:
                    with transaction.atomic():
                        if hermit_expired:
                            h_claimed_payload = {**dict(h_payload), "expired": True}
                            h_attachments["hermit_guest"] = dict(h_claimed_payload)
                            h_summary: dict[str, int] = {}
                        else:
                            h_claimed_payload, h_summary = _claim_hermit_guest_attachment_locked(
                                locked_manor,
                                h_payload,
                                title=h_msg.title,
                            )
                        h_claimed_resources, h_claimed_items, h_claimed_bound_items = _grant_message_assets_locked(
                            locked_manor,
                            title=h_msg.title,
                            resources=h_resources,
                            items=h_items,
                            bound_items=h_bound_items,
                            item_templates_map=item_templates_map,
                        )
                        h_msg.is_claimed = True
                        h_msg.is_deletion_protected = False
                        h_msg.is_read = True
                        claimed_block = {
                            "resources": h_claimed_resources,
                            "items": h_claimed_items,
                            "hermit_guest": h_claimed_payload,
                        }
                        if h_bound_items:
                            claimed_block["bound_items"] = h_claimed_bound_items
                        h_attachments["claimed"] = claimed_block
                        h_msg.attachments = h_attachments
                        h_msg.save(update_fields=["is_claimed", "is_deletion_protected", "is_read", "attachments"])
                        for s_key, s_val in h_summary.items():
                            guest_claimed_summary[s_key] = guest_claimed_summary.get(s_key, 0) + int(s_val)
                        for res_key, amount in h_claimed_resources.items():
                            if amount:
                                guest_claimed_summary[res_key] = guest_claimed_summary.get(res_key, 0) + int(amount)
                        for item_key, qty in h_claimed_items.items():
                            summary_key = f"item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        for item_key, qty in h_claimed_bound_items.items():
                            summary_key = f"bound_item_{item_key}"
                            guest_claimed_summary[summary_key] = guest_claimed_summary.get(summary_key, 0) + qty
                        guest_claimed_count += 1
                except GameError as exc:
                    locked_manor.refresh_from_db()
                    failed_count += 1
                    if not first_error:
                        first_error = str(exc)

        if not valid_entries:
            if guest_claimed_count > 0:
                transaction.on_commit(partial(_invalidate_unread_count_cache, locked_manor.id), robust=True)
            return MessageBulkClaimResult(
                claimed_count=guest_claimed_count,
                claimed_summary=guest_claimed_summary,
                failed_count=failed_count,
                first_error=first_error,
            )

        total_summary: dict[str, int] = dict(guest_claimed_summary)
        claimed_resources_pool: dict[str, int] = {}
        if aggregated_resources:
            note = (
                f"邮件附件：{valid_entries[0][0].title}"
                if len(valid_entries) == 1
                else f"一键领取邮件附件（{len(valid_entries)}封）"
            )
            claimed_resources_pool, _overflow = grant_resources_locked(
                locked_manor,
                aggregated_resources,
                note=note,
                reason=ResourceEvent.Reason.ADMIN_ADJUST,
                sync_production=False,
            )
            for key, amount in claimed_resources_pool.items():
                if amount:
                    total_summary[key] = total_summary.get(key, 0) + int(amount)

        for item_key, total_qty in sorted(aggregated_items.items()):
            add_item_to_inventory_locked(
                locked_manor,
                item_key,
                total_qty,
                template=item_templates_map[item_key],
                is_bound=False,
            )
            total_summary[f"item_{item_key}"] = total_summary.get(f"item_{item_key}", 0) + total_qty

        for item_key, total_qty in sorted(aggregated_bound_items.items()):
            add_item_to_inventory_locked(
                locked_manor,
                item_key,
                total_qty,
                template=item_templates_map[item_key],
                is_bound=True,
            )
            total_summary[f"bound_item_{item_key}"] = total_summary.get(f"bound_item_{item_key}", 0) + total_qty

        remaining_claimed_resources = dict(claimed_resources_pool)
        messages_to_update: list[Message] = []
        for msg, attachments, clean_resources, clean_items, bound_items in valid_entries:
            msg_claimed_resources: dict[str, int] = {}
            for key, requested_qty in clean_resources.items():
                avail = remaining_claimed_resources.get(key, 0)
                granted = min(requested_qty, avail)
                if granted > 0:
                    msg_claimed_resources[key] = granted
                    remaining_claimed_resources[key] = avail - granted
            msg.is_claimed = True
            msg.is_deletion_protected = False
            msg.is_read = True
            attachments["claimed"] = {
                "resources": msg_claimed_resources,
                "items": clean_items,
            }
            if bound_items:
                attachments["claimed"]["bound_items"] = bound_items
            msg.attachments = attachments
            messages_to_update.append(msg)

        Message.objects.bulk_update(
            messages_to_update,
            ["is_claimed", "is_deletion_protected", "is_read", "attachments"],
            batch_size=200,
        )
        transaction.on_commit(partial(_invalidate_unread_count_cache, locked_manor.id), robust=True)

    return MessageBulkClaimResult(
        claimed_count=len(valid_entries) + guest_claimed_count,
        claimed_summary=total_summary,
        failed_count=failed_count,
        first_error=first_error,
    )
