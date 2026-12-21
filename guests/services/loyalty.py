from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterable
from datetime import datetime, time, timedelta
from typing import Any

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Greatest, Least
from django.utils import timezone

from core.config import GUEST_LOYALTY
from core.exceptions import MessageError
from core.utils.db_locks import self_lock_targets
from core.utils.infrastructure import (
    DATABASE_INFRASTRUCTURE_EXCEPTIONS,
    InfrastructureExceptions,
    combine_infrastructure_exceptions,
)
from guests.constants import QIANNV_GUEST_KEYS
from guests.models import Guest, GuestStatus
from guests.services.custom_guest import CUSTOM_GUEST_TEMPLATE_KEYS, is_custom_guest
from guests.services.world_unique import is_world_unique_guest, release_world_unique_guest_after_defection

logger = logging.getLogger(__name__)

MAX_GUEST_LOYALTY = 100
VIRTUAL_PLAYER_GUEST_LOYALTY = 60
INJURY_LOYALTY_DECAY_INTERVAL = timedelta(hours=3)
DEFECTION_PROBABILITY = GUEST_LOYALTY.DEFECTION_PROBABILITY
DEFECTION_BATCH_SIZE = GUEST_LOYALTY.DEFECTION_BATCH_SIZE
DEFECTION_QUERY_CHUNK_SIZE = GUEST_LOYALTY.DEFECTION_QUERY_CHUNK_SIZE
GUEST_DEFECTION_MESSAGE_EXCEPTIONS: InfrastructureExceptions = combine_infrastructure_exceptions(
    MessageError,
    infrastructure_exceptions=DATABASE_INFRASTRUCTURE_EXCEPTIONS,
)


def is_virtual_player_guest(guest: Any) -> bool:
    """Return whether a guest belongs to a system-controlled virtual Manor."""

    marker = getattr(guest, "_virtual_player_guest", None)
    if marker is not None:
        return bool(marker)
    manor_id = getattr(guest, "manor_id", None)
    if manor_id is None:
        manor = getattr(guest, "manor", None)
        manor_id = getattr(manor, "pk", None) or getattr(manor, "id", None)
    if manor_id is None:
        return False
    # Keep the gameplay-model dependency lazy: the guests service is imported
    # by gameplay bootstrap and must not create an import cycle at module load.
    from gameplay.models import BotProfile

    return BotProfile.objects.filter(manor_id=int(manor_id)).exists()


def _normalize_positive_int(raw: Any, *, field_name: str) -> int:
    if raw is None or isinstance(raw, bool):
        raise AssertionError(f"invalid guest loyalty {field_name}: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid guest loyalty {field_name}: {raw!r}") from exc
    if value <= 0:
        raise AssertionError(f"invalid guest loyalty {field_name}: {raw!r}")
    return value


def extract_guest_ids(guests: Iterable[Any]) -> list[int]:
    normalized: list[int] = []
    seen: set[int] = set()
    for guest in guests:
        guest_id = getattr(guest, "pk", None) or getattr(guest, "id", None)
        if guest_id is None:
            continue
        parsed_id = _normalize_positive_int(guest_id, field_name="guest id")
        if parsed_id in seen:
            continue
        seen.add(parsed_id)
        normalized.append(parsed_id)
    return normalized


def increase_guest_loyalty_by_ids(guest_ids: Iterable[int], *, amount: int = 1) -> int:
    normalized_amount = _normalize_positive_int(amount, field_name="amount")

    normalized_ids: list[int] = []
    seen: set[int] = set()
    for guest_id in guest_ids:
        parsed_id = _normalize_positive_int(guest_id, field_name="guest id")
        if parsed_id in seen:
            continue
        seen.add(parsed_id)
        normalized_ids.append(parsed_id)

    if not normalized_ids:
        return 0

    return Guest.objects.filter(id__in=normalized_ids, manor__bot_profile__isnull=True).update(
        loyalty=Least(MAX_GUEST_LOYALTY, F("loyalty") + normalized_amount)
    )


def grant_battle_victory_loyalty(guests: Iterable[Any], *, amount: int = 1) -> int:
    return increase_guest_loyalty_by_ids(extract_guest_ids(guests), amount=amount)


def start_injury_loyalty_decay(guest: Any, *, now: datetime) -> None:
    guest.injury_loyalty_processed_at = now


def clear_injury_loyalty_decay(guest: Any) -> None:
    guest.injury_loyalty_processed_at = None


def apply_injury_loyalty_decay(guest: Any, *, now: datetime) -> int:
    """按完整重伤周期扣减忠诚度，并推进持久化结算点。"""
    processed_at = getattr(guest, "injury_loyalty_processed_at", None)
    if getattr(guest, "status", None) != GuestStatus.INJURED or processed_at is None:
        return 0
    if is_virtual_player_guest(guest):
        # Virtual-player loyalty is a stable gameplay parameter, not an
        # economy outcome.  The daily normalizer repairs legacy drift; this
        # guard prevents injury recovery from changing it again.  Keep this
        # check after the cheap state guards because passive HP recovery also
        # visits healthy real-player guests.
        return 0

    elapsed = now - processed_at
    intervals = int(elapsed // INJURY_LOYALTY_DECAY_INTERVAL)
    if intervals <= 0:
        return 0

    guest.loyalty = max(0, int(guest.loyalty) - intervals)
    guest.injury_loyalty_processed_at = processed_at + INJURY_LOYALTY_DECAY_INTERVAL * intervals
    return intervals


@transaction.atomic
def process_injury_loyalty_decay_for_guest(guest_id: int, *, now: datetime) -> int:
    guest = Guest.objects.select_for_update().filter(pk=guest_id).first()
    if guest is None:
        return 0

    intervals = apply_injury_loyalty_decay(guest, now=now)
    if intervals > 0:
        guest.save(update_fields=["loyalty", "injury_loyalty_processed_at"])
    return intervals


def should_defect(
    guest_id: int,
    date_value: Any,
    *,
    probability: float,
    hasher: Callable[[bytes], Any] = hashlib.sha256,
) -> bool:
    """按日期与门客 ID 确定性判定当日是否触发低忠诚度叛逃。"""
    payload = f"{date_value.isoformat()}:{int(guest_id)}".encode("utf-8")
    digest = hasher(payload).digest()
    value = int.from_bytes(digest[:8], "big") / 2**64
    return value < float(probability)


def build_defection_message_payload(
    guest: Any,
    *,
    returned_to_wild: bool = False,
    returned_gear_count: int = 0,
) -> dict[str, Any]:
    rarity_display = guest.template.get_rarity_display()
    unique_note = "\n- 去向：全服唯一门客已重归在野" if returned_to_wild else ""
    gear_note = (
        f"\n- 装备去向：已将 {int(returned_gear_count)} 件穿戴装备退回仓库" if int(returned_gear_count or 0) > 0 else ""
    )
    return {
        "manor": guest.manor,
        "kind": "system",
        "title": f"【门客叛逃】{guest.display_name}离开了庄园",
        "body": (
            f"因忠诚度过低（低于30，可能因重伤扣减或未发工资）且昨日未支付工资，"
            f"你的门客「{guest.display_name}」（{guest.level}级）已经叛逃离开了庄园。\n\n"
            f"门客信息：\n"
            f"- 名称：{guest.display_name}\n"
            f"- 等级：{guest.level}\n"
            f"- 稀有度：{rarity_display}\n"
            f"- 叛逃时忠诚度：{guest.loyalty}"
            f"{unique_note}"
            f"{gear_note}\n\n"
            f"提示：请及时支付门客工资并医治重伤门客，以免忠诚度持续下滑。"
        ),
    }


def process_defection_batch(
    guest_ids: list[int],
    *,
    create_message: Callable[..., Any],
    retry_exceptions: InfrastructureExceptions = DATABASE_INFRASTRUCTURE_EXCEPTIONS,
) -> int:
    from core.exceptions import EquipmentError, ItemNotFoundError
    from gameplay.models import Manor, ResourceNodeOccupation
    from guests.models import GuestDefection, WorldUniqueGuest
    from guests.services import equipment as equipment_service
    from guests.services.status import collect_injury_recovery_occupied_guest_ids

    lock_targets = self_lock_targets()
    defection_count = 0
    for guest_id in guest_ids:
        try:
            message_payload = None
            processed = False

            with transaction.atomic():
                # 先只读定位父行，严格遵守 Manor -> WorldUniqueGuest -> Guest 锁序。
                meta = (
                    Guest.objects.filter(id=guest_id)
                    .values("manor_id", "template_id", "template__is_world_unique")
                    .first()
                )
                if meta is None or meta["manor_id"] is None:
                    continue
                locked_manor = Manor.objects.select_for_update().filter(pk=meta["manor_id"]).first()
                if locked_manor is None:
                    continue

                is_unique_candidate = bool(meta["template__is_world_unique"]) or (
                    WorldUniqueGuest.objects.filter(owner_guest_id=guest_id).exists()
                )
                if is_unique_candidate:
                    WorldUniqueGuest.objects.select_for_update(of=lock_targets).filter(
                        Q(template_id=meta["template_id"]) | Q(owner_guest_id=guest_id)
                    ).first()

                guest = (
                    Guest.objects.select_for_update(of=lock_targets)
                    .select_related("template")
                    .filter(id=guest_id, manor_id=locked_manor.pk)
                    .first()
                )
                if guest is None or is_custom_guest(guest) or guest.template.key in QIANNV_GUEST_KEYS:
                    continue
                # 处于出征/打工/竞技或活跃任务/踢馆占用中的门客延迟叛逃至归队后处理。
                if guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED, GuestStatus.VACATION}:
                    continue
                if collect_injury_recovery_occupied_guest_ids(locked_manor.pk, [guest.pk]):
                    continue
                if ResourceNodeOccupation.objects.filter(
                    guests=guest,
                    status__in=(
                        ResourceNodeOccupation.Status.MARCHING,
                        ResourceNodeOccupation.Status.OCCUPYING,
                        ResourceNodeOccupation.Status.RETURNING,
                        ResourceNodeOccupation.Status.RETREATED,
                    ),
                ).exists():
                    continue
                guest.manor = locked_manor
                unique_defection = is_world_unique_guest(guest) or is_unique_candidate

                defection, created = GuestDefection.objects.get_or_create(
                    guest_id=guest.id,
                    defaults={
                        "manor": locked_manor,
                        "guest_name": guest.display_name,
                        "guest_level": guest.level,
                        "guest_rarity": guest.rarity,
                        "loyalty_at_defection": guest.loyalty,
                    },
                )
                if not created:
                    logger.warning(
                        "Guest defection already recorded; deleting lingering guest record: "
                        "guest_id=%d defection_id=%d",
                        guest.id,
                        defection.id,
                    )

                returned_to_wild = False
                returned_gear_count = 0
                if unique_defection:
                    released = release_world_unique_guest_after_defection(
                        locked_manor,
                        guest_id=guest.pk,
                        template_key=guest.template.key,
                    )
                    if released is not None:
                        returned_to_wild = True
                        returned_gear_count = int(released.get("returned_gear_count", 0) or 0)
                    else:
                        # 兜底清理没有对应 SERVING 唯一状态行的孤立记录，统一退回装备后再删除门客。
                        returned_gear_count = int(
                            equipment_service.return_guest_gear_to_inventory_locked(locked_manor, guest)
                        )
                        guest.delete()
                else:
                    # 所有门客叛逃时均将穿戴装备退回仓库（绝不销毁），并剥离装备/套装属性加成。
                    returned_gear_count = int(
                        equipment_service.return_guest_gear_to_inventory_locked(locked_manor, guest)
                    )
                    guest.delete()

                if created:
                    message_payload = build_defection_message_payload(
                        guest,
                        returned_to_wild=returned_to_wild,
                        returned_gear_count=returned_gear_count,
                    )
                processed = True

            if message_payload is not None:
                try:
                    create_message(**message_payload)
                except GUEST_DEFECTION_MESSAGE_EXCEPTIONS:
                    logger.exception("Failed to send defection message for guest %d", guest_id)

            if processed:
                defection_count += 1
        except (ItemNotFoundError, EquipmentError):
            # 装备模板缺失或存在跨庄园异常装备时事务已回滚，绝不销毁装备或阻断后续批次。
            logger.exception("Skipped defection because equipped gear state is invalid for guest %d", guest_id)
        except retry_exceptions:
            # Per-guest defection failure should not abort the batch; the guest
            # will remain with low loyalty and be retried on the next daily run.
            logger.exception("Failed to process defection for guest %d", guest_id)

    return defection_count


def _chunked_guest_update(
    queryset: Any,
    *,
    chunk_size: int = 500,
    idempotency_filter: Q | None = None,
    **update_kwargs: Any,
) -> int:
    total_updated = 0
    last_id = 0
    while True:
        chunk_ids = list(queryset.filter(id__gt=last_id).order_by("id").values_list("id", flat=True)[:chunk_size])
        if not chunk_ids:
            break
        update_qs = Guest.objects.filter(id__in=chunk_ids)
        if idempotency_filter is not None:
            update_qs = update_qs.filter(idempotency_filter)
        total_updated += update_qs.update(**update_kwargs)
        last_id = int(chunk_ids[-1])
        if len(chunk_ids) < chunk_size:
            break
    return total_updated


def run_daily_loyalty_settlement(
    *,
    should_defect_fn: Callable[..., bool] = should_defect,
    process_defection_batch_fn: Callable[..., int] = process_defection_batch,
    probability: float = DEFECTION_PROBABILITY,
    batch_size: int = DEFECTION_BATCH_SIZE,
    query_chunk_size: int = DEFECTION_QUERY_CHUNK_SIZE,
) -> tuple[int, int]:
    """执行每日门客忠诚度增减与低忠诚度叛逃抽样结算，返回 (更新门客数, 叛逃门客数)。"""
    from gameplay.services.utils.messages import create_message
    from guests.models import SalaryPayment

    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    yesterday_start = timezone.make_aware(datetime.combine(yesterday, time.min))

    paid_yesterday_exists = Exists(SalaryPayment.objects.filter(for_date=yesterday, guest_id=OuterRef("pk")))
    virtual_normalized_count = _chunked_guest_update(
        Guest.objects.filter(manor__bot_profile__isnull=False).exclude(
            loyalty=VIRTUAL_PLAYER_GUEST_LOYALTY,
            injury_loyalty_processed_at__isnull=True,
        ),
        loyalty=VIRTUAL_PLAYER_GUEST_LOYALTY,
        loyalty_processed_for_date=today,
        injury_loyalty_processed_at=None,
    )
    unprocessed_today_filter = Q(loyalty_processed_for_date__lt=today) | Q(loyalty_processed_for_date__isnull=True)
    base_qs = Guest.objects.filter(
        unprocessed_today_filter,
        manor__bot_profile__isnull=True,
    )

    creation_day_exempt_qs = base_qs.filter(created_at__gte=yesterday_start)
    salary_eligible_qs = base_qs.filter(created_at__lt=yesterday_start)

    paid_qs = salary_eligible_qs.filter(paid_yesterday_exists)
    unpaid_qs = salary_eligible_qs.filter(~paid_yesterday_exists)

    increased_count = _chunked_guest_update(
        paid_qs,
        idempotency_filter=unprocessed_today_filter,
        loyalty=Least(100, F("loyalty") + 1),
        loyalty_processed_for_date=today,
    )
    decreased_count = _chunked_guest_update(
        unpaid_qs,
        idempotency_filter=unprocessed_today_filter,
        loyalty=Greatest(0, F("loyalty") - 1),
        loyalty_processed_for_date=today,
    )
    exempt_count = _chunked_guest_update(
        creation_day_exempt_qs,
        idempotency_filter=unprocessed_today_filter,
        loyalty_processed_for_date=today,
    )

    defection_count = 0
    batch: list[int] = []
    defection_candidate_ids = (
        Guest.objects.filter(
            created_at__lt=yesterday_start,
            loyalty_processed_for_date=today,
            loyalty__lt=30,
            manor__bot_profile__isnull=True,
        )
        .filter(~paid_yesterday_exists)
        .exclude(template__key__in=CUSTOM_GUEST_TEMPLATE_KEYS | QIANNV_GUEST_KEYS)
        .values_list("id", flat=True)
    )

    for guest_id in defection_candidate_ids.iterator(chunk_size=query_chunk_size):
        guest_id_int = int(guest_id)
        if should_defect_fn(guest_id_int, today, probability=probability, hasher=hashlib.sha256):
            batch.append(guest_id_int)
            if len(batch) >= batch_size:
                defection_count += process_defection_batch_fn(batch, create_message=create_message)
                batch = []

    if batch:
        defection_count += process_defection_batch_fn(batch, create_message=create_message)

    updated_count = virtual_normalized_count + increased_count + decreased_count + exempt_count
    return updated_count, defection_count
