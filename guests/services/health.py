"""
门客生命值管理服务
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Dict

from django.db import transaction
from django.utils import timezone

from core.exceptions import (
    GuestFullHpError,
    GuestItemConfigurationError,
    GuestItemOwnershipError,
    GuestNotIdleError,
    GuestOwnershipError,
    InsufficientStockError,
    InvalidHealAmountError,
)
from core.utils.db_locks import self_lock_targets
from core.utils.time_scale import scale_value
from gameplay.services.inventory import core as inventory_core

from .. import guest_health_rules as _guest_health_rules
from ..constants import TimeConstants
from ..models import Guest, GuestStatus
from ..query_utils import guest_max_hp_expression
from .loyalty import apply_injury_loyalty_decay, clear_injury_loyalty_decay
from .status import (
    GUEST_STATUS_UPDATE_FIELDS,
    collect_injury_recovery_occupied_guest_ids,
    prepare_guest_status_transition,
    schedule_resumed_guest_training,
    status_after_injury_recovery,
)

if TYPE_CHECKING:
    from gameplay.models import InventoryItem, Manor


INJURY_RECOVERY_THRESHOLD = _guest_health_rules.INJURY_RECOVERY_THRESHOLD
INJURED_RECOVERY_RATE_FACTOR = _guest_health_rules.INJURED_RECOVERY_RATE_FACTOR


@dataclass(frozen=True, slots=True)
class MedicineUseQuote:
    manor_id: int
    guest_id: int
    item_id: int
    item_template_id: int
    item_key: str
    heal_amount: int
    item_quantity_before: int
    current_hp_before: int
    max_hp: int
    status_before: str
    healed: int
    new_hp: int
    injury_cured: bool
    status_after: str

    def __post_init__(self) -> None:
        for field in ("manor_id", "guest_id", "item_id", "item_template_id"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field} must be a positive integer")
        if not isinstance(self.item_key, str) or not self.item_key.strip():
            raise ValueError("item_key must be a non-empty string")
        for field in ("heal_amount", "item_quantity_before", "max_hp", "healed"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field} must be a positive integer")
        if (
            isinstance(self.current_hp_before, bool)
            or not isinstance(self.current_hp_before, int)
            or self.current_hp_before < 0
            or self.current_hp_before >= self.max_hp
        ):
            raise ValueError("current_hp_before must be below max_hp")
        if self.new_hp != self.current_hp_before + self.healed or not (
            self.current_hp_before < self.new_hp <= self.max_hp
        ):
            raise ValueError("medicine quote has an invalid projected HP result")
        allowed_statuses = {str(GuestStatus.IDLE), str(GuestStatus.INJURED)}
        if self.status_before not in allowed_statuses or self.status_after not in allowed_statuses | {
            str(GuestStatus.DEPLOYED)
        }:
            raise ValueError("medicine quote has an invalid guest status")
        if (self.injury_cured and self.status_after not in {str(GuestStatus.IDLE), str(GuestStatus.DEPLOYED)}) or (
            not self.injury_cured and self.status_after != self.status_before
        ):
            raise ValueError("medicine quote has an invalid projected guest status")
        if self.injury_cured and self.status_before != str(GuestStatus.INJURED):
            raise ValueError("only an injured guest can be cured")

    def to_payload(self) -> dict[str, object]:
        return {
            "current_hp_before": self.current_hp_before,
            "guest_id": self.guest_id,
            "heal_amount": self.heal_amount,
            "healed": self.healed,
            "injury_cured": self.injury_cured,
            "item_id": self.item_id,
            "item_key": self.item_key,
            "item_quantity_before": self.item_quantity_before,
            "item_template_id": self.item_template_id,
            "manor_id": self.manor_id,
            "max_hp": self.max_hp,
            "new_hp": self.new_hp,
            "status_after": self.status_after,
            "status_before": self.status_before,
        }


@dataclass(slots=True)
class _MedicineStock:
    """批量疗伤过程中已经锁定的一种药品库存。"""

    item: Any
    heal_amount: int


def _normalize_non_negative_health_int(raw_value: Any, *, contract_name: str) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    raw_for_int: Any = raw_value
    try:
        parsed_value = int(raw_for_int)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}") from exc
    if parsed_value < 0:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return parsed_value


def _normalize_positive_health_int(raw_value: Any, *, contract_name: str) -> int:
    value = _normalize_non_negative_health_int(raw_value, contract_name=contract_name)
    if value <= 0:
        raise AssertionError(f"invalid {contract_name}: {raw_value!r}")
    return value


def _normalize_positive_medicine_int(raw_value: Any) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        raise GuestItemConfigurationError("该药品信息异常，暂不可用于疗伤，请联系管理员")
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise GuestItemConfigurationError("该药品信息异常，暂不可用于疗伤，请联系管理员") from exc
    if parsed_value <= 0:
        raise GuestItemConfigurationError("该药品信息异常，暂不可用于疗伤，请联系管理员")
    return parsed_value


def resolve_medicine_heal_amount(item: InventoryItem) -> int:
    """按统一领域规则解析药品的 HP 恢复量。"""
    payload = item.template.effect_payload
    if not isinstance(payload, dict):
        raise GuestItemConfigurationError("该药品信息异常，暂不可用于疗伤，请联系管理员")
    return _normalize_positive_medicine_int(payload.get("hp"))


def quote_medicine_item_for_guest(
    manor: Manor,
    guest: Guest,
    item: InventoryItem,
) -> MedicineUseQuote:
    """只读校验一次药品治疗，并冻结其领域输入与预期结果。"""
    from gameplay.models import InventoryItem as InventoryItemModel
    from gameplay.models import ItemTemplate

    if (
        not getattr(item, "pk", None)
        or int(item.manor_id) != int(manor.pk)
        or item.storage_location != InventoryItemModel.StorageLocation.WAREHOUSE
        or item.template.effect_type != ItemTemplate.EffectType.MEDICINE
    ):
        raise GuestItemOwnershipError()
    item_quantity = int(item.quantity or 0)
    if item_quantity <= 0:
        raise InsufficientStockError(item.template.name, 1, item_quantity)
    if not getattr(guest, "pk", None) or int(guest.manor_id) != int(manor.pk):
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

    heal_amount = resolve_medicine_heal_amount(item)
    if guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED}:
        raise GuestNotIdleError(guest)
    if int(guest.current_hp) >= int(guest.max_hp):
        raise GuestFullHpError(guest)

    current_hp = int(guest.current_hp)
    max_hp = int(guest.max_hp)
    new_hp = min(max_hp, current_hp + heal_amount)
    injury_cured = bool(
        guest.status == GuestStatus.INJURED
        and _guest_health_rules.should_clear_injured_status(
            current_hp=new_hp,
            max_hp=max_hp,
        )
    )
    return MedicineUseQuote(
        manor_id=int(manor.pk),
        guest_id=int(guest.pk),
        item_id=int(item.pk),
        item_template_id=int(item.template_id),
        item_key=str(item.template.key),
        heal_amount=heal_amount,
        item_quantity_before=item_quantity,
        current_hp_before=current_hp,
        max_hp=max_hp,
        status_before=str(guest.status),
        healed=new_hp - current_hp,
        new_hp=new_hp,
        injury_cured=injury_cured,
        status_after=(str(status_after_injury_recovery(guest)) if injury_cured else str(guest.status)),
    )


def recover_guest_hp(
    guest: Guest,
    now: datetime | None = None,
    *,
    hp_multiplier: float | None = None,
) -> None:
    """
    恢复门客生命值。

    从1点到满血耗时24小时，每10分钟检查一次并线性恢复。
    澡堂建筑可提供生命恢复加成（满级200%）。

    重伤门客（INJURED状态）会自动恢复，但速率仅为普通状态的 1/10；自然回血达到最大生命值20%后解除重伤。
    全局时间流速（GAME_TIME_MULTIPLIER）同样作用于重伤回血。
    """
    now = now or timezone.now()

    last = guest.last_hp_recovery_at or guest.created_at or now
    injury_decay_intervals = apply_injury_loyalty_decay(guest, now=now)
    loyalty_update_fields = ["loyalty", "injury_loyalty_processed_at"] if injury_decay_intervals > 0 else []
    if guest.current_hp >= guest.max_hp:
        update_fields = list(loyalty_update_fields)
        resumed_training = False
        if last != now:
            guest.last_hp_recovery_at = now
            update_fields.append("last_hp_recovery_at")
        # 修复：满血时不应继续显示重伤状态
        if guest.status == GuestStatus.INJURED:
            transition = prepare_guest_status_transition(guest, status_after_injury_recovery(guest), now=now)
            resumed_training = transition.resumed_training
            update_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
            clear_injury_loyalty_decay(guest)
            if "injury_loyalty_processed_at" not in update_fields:
                update_fields.append("injury_loyalty_processed_at")
        if update_fields:
            guest.save(update_fields=list(dict.fromkeys(update_fields)))
        if resumed_training:
            schedule_resumed_guest_training(guest, source="injury_recovery")
        return
    elapsed = (now - last).total_seconds()
    if elapsed < TimeConstants.HP_RECOVERY_INTERVAL:
        if loyalty_update_fields:
            guest.save(update_fields=loyalty_update_fields)
        return
    per_second = max(1, (guest.max_hp - 1) / TimeConstants.HP_FULL_RECOVERY_TIME)

    # 应用澡堂加成
    resolved_hp_multiplier = 1.0 if hp_multiplier is None else float(hp_multiplier)
    if hp_multiplier is None and hasattr(guest, "manor") and guest.manor:
        resolved_hp_multiplier = guest.manor.hp_recovery_multiplier
    guest.current_hp, intervals = _guest_health_rules.compute_recovered_hp(
        current_hp=guest.current_hp,
        max_hp=guest.max_hp,
        elapsed_seconds=elapsed,
        recovery_interval_seconds=TimeConstants.HP_RECOVERY_INTERVAL,
        scaled_recovery_per_second=scale_value(per_second),
        hp_multiplier=resolved_hp_multiplier,
        is_injured=guest.status == GuestStatus.INJURED,
        injured_recovery_rate_factor=INJURED_RECOVERY_RATE_FACTOR,
    )
    if intervals <= 0:
        return
    guest.last_hp_recovery_at = last + timedelta(seconds=intervals * TimeConstants.HP_RECOVERY_INTERVAL)
    update_fields = ["current_hp", "last_hp_recovery_at", *loyalty_update_fields]
    resumed_training = False
    if guest.status == GuestStatus.INJURED and _guest_health_rules.should_clear_injured_status(
        current_hp=guest.current_hp,
        max_hp=guest.max_hp,
    ):
        transition = prepare_guest_status_transition(guest, status_after_injury_recovery(guest), now=now)
        resumed_training = transition.resumed_training
        update_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
        clear_injury_loyalty_decay(guest)
        if "injury_loyalty_processed_at" not in update_fields:
            update_fields.append("injury_loyalty_processed_at")
    guest.save(update_fields=list(dict.fromkeys(update_fields)))
    if resumed_training:
        schedule_resumed_guest_training(guest, source="injury_recovery")


def recover_guests_hp_batch(
    guests: list[Guest],
    now: datetime | None = None,
    *,
    skip_full_hp_timestamp_write: bool = True,
) -> None:
    """战前批量结算多名门客的自然回血，跳过满血非重伤门客的无意义 UPDATE 并合并批量写库。"""
    if not guests:
        return
    current_time = now or timezone.now()
    candidates: list[Guest] = []
    for guest in guests:
        if not getattr(guest, "pk", None):
            continue
        is_injured = guest.status == GuestStatus.INJURED
        if skip_full_hp_timestamp_write and not is_injured and guest.current_hp >= guest.max_hp:
            continue
        candidates.append(guest)
    if not candidates:
        return

    from core.config import BuildingKeys
    from gameplay.models import Building

    manor_ids = {int(guest.manor_id) for guest in candidates if getattr(guest, "manor_id", None)}
    bathhouse_levels = (
        dict(
            Building.objects.filter(
                manor_id__in=manor_ids,
                building_type__key=BuildingKeys.BATHHOUSE,
            ).values_list("manor_id", "level")
        )
        if manor_ids
        else {}
    )
    hp_multipliers = {mid: 1.0 + int(bathhouse_levels.get(mid, 0) or 0) * 0.10 for mid in manor_ids}

    dirty_guests: list[Guest] = []
    dirty_fields: set[str] = set()
    resumed_guests: list[Guest] = []
    for guest in candidates:
        last = guest.last_hp_recovery_at or guest.created_at or current_time
        injury_decay_intervals = apply_injury_loyalty_decay(guest, now=current_time)
        loyalty_fields = ["loyalty", "injury_loyalty_processed_at"] if injury_decay_intervals > 0 else []
        if guest.current_hp >= guest.max_hp:
            local_fields = list(loyalty_fields)
            resumed_training = False
            if last != current_time:
                guest.last_hp_recovery_at = current_time
                local_fields.append("last_hp_recovery_at")
            if guest.status == GuestStatus.INJURED:
                transition = prepare_guest_status_transition(
                    guest, status_after_injury_recovery(guest), now=current_time
                )
                resumed_training = transition.resumed_training
                local_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
                clear_injury_loyalty_decay(guest)
                if "injury_loyalty_processed_at" not in local_fields:
                    local_fields.append("injury_loyalty_processed_at")
            if local_fields:
                dirty_guests.append(guest)
                dirty_fields.update(local_fields)
            if resumed_training:
                resumed_guests.append(guest)
            continue

        elapsed = (current_time - last).total_seconds()
        if elapsed < TimeConstants.HP_RECOVERY_INTERVAL:
            if loyalty_fields:
                dirty_guests.append(guest)
                dirty_fields.update(loyalty_fields)
            continue

        per_second = max(1, (guest.max_hp - 1) / TimeConstants.HP_FULL_RECOVERY_TIME)
        resolved_hp_multiplier = (
            hp_multipliers.get(int(guest.manor_id), 1.0) if getattr(guest, "manor_id", None) else 1.0
        )
        guest.current_hp, intervals = _guest_health_rules.compute_recovered_hp(
            current_hp=guest.current_hp,
            max_hp=guest.max_hp,
            elapsed_seconds=elapsed,
            recovery_interval_seconds=TimeConstants.HP_RECOVERY_INTERVAL,
            scaled_recovery_per_second=scale_value(per_second),
            hp_multiplier=resolved_hp_multiplier,
            is_injured=guest.status == GuestStatus.INJURED,
            injured_recovery_rate_factor=INJURED_RECOVERY_RATE_FACTOR,
        )
        if intervals <= 0:
            if loyalty_fields:
                dirty_guests.append(guest)
                dirty_fields.update(loyalty_fields)
            continue
        guest.last_hp_recovery_at = last + timedelta(seconds=intervals * TimeConstants.HP_RECOVERY_INTERVAL)
        local_fields = ["current_hp", "last_hp_recovery_at", *loyalty_fields]
        resumed_training = False
        if guest.status == GuestStatus.INJURED and _guest_health_rules.should_clear_injured_status(
            current_hp=guest.current_hp,
            max_hp=guest.max_hp,
        ):
            transition = prepare_guest_status_transition(guest, status_after_injury_recovery(guest), now=current_time)
            resumed_training = transition.resumed_training
            local_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
            clear_injury_loyalty_decay(guest)
            if "injury_loyalty_processed_at" not in local_fields:
                local_fields.append("injury_loyalty_processed_at")
        dirty_guests.append(guest)
        dirty_fields.update(local_fields)
        if resumed_training:
            resumed_guests.append(guest)

    if dirty_guests and dirty_fields:
        Guest.objects.bulk_update(dirty_guests, sorted(dirty_fields))
    for guest in resumed_guests:
        schedule_resumed_guest_training(guest, source="injury_recovery")


@transaction.atomic
def recover_guest_hp_for_guest(
    guest_id: int,
    *,
    now: datetime | None = None,
    hp_multiplier: float | None = None,
) -> bool:
    """锁定并重新校验单个门客后，提交一次被动回血。"""
    recovery_now = now or timezone.now()
    guest = (
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template", "manor")
        .filter(pk=guest_id)
        .first()
    )
    if guest is None or guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED}:
        return False

    last_recovery_at = guest.last_hp_recovery_at
    cutoff = recovery_now - timedelta(seconds=TimeConstants.HP_RECOVERY_INTERVAL)
    if last_recovery_at is None or last_recovery_at > cutoff:
        return False

    max_hp = guest.max_hp
    if guest.current_hp >= max_hp and guest.status != GuestStatus.INJURED:
        return False

    before_state = (
        guest.current_hp,
        guest.last_hp_recovery_at,
        guest.status,
        guest.loyalty,
        guest.injury_loyalty_processed_at,
    )
    recover_guest_hp(guest, now=recovery_now, hp_multiplier=hp_multiplier)
    after_state = (
        guest.current_hp,
        guest.last_hp_recovery_at,
        guest.status,
        guest.loyalty,
        guest.injury_loyalty_processed_at,
    )
    return after_state != before_state


@dataclass(frozen=True, slots=True)
class PreparedGuestHeal:
    healed: int
    new_hp: int
    injury_cured: bool
    resumed_training: bool
    update_fields: tuple[str, ...]


def prepare_guest_heal_in_memory(
    guest: Guest,
    heal_amount: int,
    *,
    now: datetime,
    recovery_status: str | None = None,
) -> PreparedGuestHeal:
    """在内存中计算单名门客的疗伤结果，供单人写入与批量 bulk_update 共用。"""
    if guest.status not in {GuestStatus.IDLE, GuestStatus.INJURED}:
        raise GuestNotIdleError(guest)
    if heal_amount <= 0:
        raise InvalidHealAmountError()
    if guest.current_hp >= guest.max_hp:
        raise GuestFullHpError(guest)

    injury_decay_intervals = apply_injury_loyalty_decay(guest, now=now)
    old_hp = guest.current_hp
    new_hp = min(guest.max_hp, guest.current_hp + heal_amount)
    healed = new_hp - old_hp

    guest.current_hp = new_hp
    guest.last_hp_recovery_at = now

    update_fields = ["current_hp", "last_hp_recovery_at"]
    if injury_decay_intervals > 0:
        update_fields.extend(["loyalty", "injury_loyalty_processed_at"])
    injury_cured = False
    resumed_training = False

    # 检查是否解除重伤状态
    if guest.status == GuestStatus.INJURED and _guest_health_rules.should_clear_injured_status(
        current_hp=new_hp, max_hp=guest.max_hp
    ):
        target_status = recovery_status if recovery_status is not None else status_after_injury_recovery(guest)
        transition = prepare_guest_status_transition(guest, target_status, now=now)
        resumed_training = transition.resumed_training
        update_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
        clear_injury_loyalty_decay(guest)
        if "injury_loyalty_processed_at" not in update_fields:
            update_fields.append("injury_loyalty_processed_at")
        injury_cured = True

    return PreparedGuestHeal(
        healed=healed,
        new_hp=new_hp,
        injury_cured=injury_cured,
        resumed_training=resumed_training,
        update_fields=tuple(dict.fromkeys(update_fields)),
    )


def heal_guest(guest: Guest, heal_amount: int, *, now: datetime | None = None) -> dict:
    """
    为门客治疗，恢复生命值。

    如果门客处于重伤状态且治疗后HP达到阈值（当前为20%）以上，自动解除重伤状态。

    Args:
        guest: 门客实例
        heal_amount: 治疗量

    Returns:
        包含治疗结果的字典：
        - healed: 实际恢复的HP
        - new_hp: 治疗后的HP
        - injury_cured: 是否解除了重伤状态

    Raises:
        InvalidHealAmountError: 治疗量无效
        GuestFullHpError: 门客已满血
    """
    current_time = now or timezone.now()
    prepared = prepare_guest_heal_in_memory(guest, heal_amount, now=current_time)
    guest.save(update_fields=list(prepared.update_fields))
    if prepared.resumed_training:
        schedule_resumed_guest_training(guest, source="injury_heal")

    return {
        "healed": prepared.healed,
        "new_hp": prepared.new_hp,
        "injury_cured": prepared.injury_cured,
    }


def _load_locked_medicine_item(manor: Manor, item_id: int) -> InventoryItem:
    from core.utils.db_locks import self_lock_targets
    from gameplay.models import InventoryItem, ItemTemplate

    locked_item = (
        InventoryItem.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(
            pk=item_id,
            manor=manor,
            template__effect_type=ItemTemplate.EffectType.MEDICINE,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        .first()
    )
    if not locked_item:
        raise GuestItemOwnershipError()
    if locked_item.quantity <= 0:
        raise InsufficientStockError(locked_item.template.name, 1, locked_item.quantity)
    return locked_item


def validate_medicine_use_quote(
    expected: MedicineUseQuote,
    actual: MedicineUseQuote,
) -> None:
    if not isinstance(expected, MedicineUseQuote) or not isinstance(actual, MedicineUseQuote):
        raise TypeError("medicine quotes must be MedicineUseQuote values")
    if actual != expected:
        raise GuestItemConfigurationError("门客状态或药品数量已发生变化，请刷新后重试")


def apply_medicine_item_for_guest_locked(
    manor: Manor,
    guest_id: int,
    item_id: int,
    *,
    expected_quote: MedicineUseQuote | None = None,
    expected_heal_amount: int | None = None,
) -> Dict[str, Any]:
    """在已锁 Manor 的事务中，按 InventoryItem -> Guest 顺序提交治疗。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("apply_medicine_item_for_guest_locked must be called inside transaction.atomic()")
    if expected_quote is not None and (
        expected_quote.manor_id != int(manor.pk)
        or expected_quote.guest_id != int(guest_id)
        or expected_quote.item_id != int(item_id)
    ):
        raise GuestItemConfigurationError("门客状态或药品数量已发生变化，请刷新后重试")

    from core.utils.db_locks import self_lock_targets

    locked_item = _load_locked_medicine_item(manor, item_id)
    locked_guest = (
        Guest.objects.select_for_update(of=self_lock_targets())
        .select_related("template")
        .filter(pk=guest_id, manor=manor)
        .first()
    )
    if not locked_guest:
        raise GuestOwnershipError(message="门客不存在或不属于你的庄园")

    return _apply_medicine_to_locked_objects(
        manor,
        locked_guest,
        locked_item,
        expected_quote=expected_quote,
        expected_heal_amount=expected_heal_amount,
    )


def _apply_medicine_to_locked_objects(
    manor: Manor,
    locked_guest: Guest,
    locked_item: InventoryItem,
    *,
    expected_quote: MedicineUseQuote | None = None,
    expected_heal_amount: int | None = None,
    now: datetime | None = None,
) -> Dict[str, Any]:
    """复用当前事务内已锁定的门客和库存，执行相同的单次用药规则。"""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("_apply_medicine_to_locked_objects must be called inside transaction.atomic()")

    quote = quote_medicine_item_for_guest(manor, locked_guest, locked_item)
    if expected_heal_amount is not None and quote.heal_amount != (
        _normalize_positive_medicine_int(expected_heal_amount)
    ):
        raise GuestItemConfigurationError("门客状态或药品数量已发生变化，请刷新后重试")
    if expected_quote is not None:
        validate_medicine_use_quote(expected_quote, quote)

    raw_result = (
        heal_guest(locked_guest, quote.heal_amount)
        if now is None
        else heal_guest(locked_guest, quote.heal_amount, now=now)
    )
    healed = _normalize_non_negative_health_int(
        raw_result.get("healed"),
        contract_name="medicine healed",
    )
    if (
        healed != quote.healed
        or int(locked_guest.current_hp) != quote.new_hp
        or str(locked_guest.status) != quote.status_after
        or bool(raw_result.get("injury_cured", False)) != quote.injury_cured
    ):
        raise AssertionError("medicine application differed from its quote")

    inventory_core.consume_inventory_item_locked(locked_item, 1)
    remaining_quantity = (
        _normalize_non_negative_health_int(
            locked_item.quantity,
            contract_name="medicine remaining_item_quantity",
        )
        if locked_item.pk
        else 0
    )
    return {
        "healed": healed,
        "new_hp": _normalize_non_negative_health_int(
            locked_guest.current_hp,
            contract_name="medicine new_hp",
        ),
        "max_hp": _normalize_positive_health_int(
            locked_guest.max_hp,
            contract_name="medicine max_hp",
        ),
        "status": locked_guest.status,
        "status_display": locked_guest.get_status_display(),
        "injury_cured": quote.injury_cured,
        "training_eta": locked_guest.training_complete_at,
        "training_paused": locked_guest.training_is_paused,
        "remaining_item_quantity": remaining_quantity,
    }


@transaction.atomic
def use_medicine_item_for_guest(
    manor: Manor,
    guest: Guest,
    item_id: int,
    heal_amount: int | None = None,
) -> Dict[str, Any]:
    """
    对单个门客使用药品（原子化版本）。

    关键保证：
    - 治疗效果与道具扣减在同一事务中完成
    - 任一步失败都会整体回滚，避免“先生效后扣失败”导致状态不一致
    - 锁顺序统一为 Manor -> InventoryItem -> Guest
    """
    from gameplay.models import Manor as ManorModel

    locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)
    return apply_medicine_item_for_guest_locked(
        locked_manor,
        int(guest.pk),
        item_id,
        expected_heal_amount=heal_amount,
    )


def _select_batch_medicine_stock(
    stocks: list[_MedicineStock],
    *,
    missing_hp: int,
) -> _MedicineStock | None:
    """为一次治疗选择最合适的药品，避免在满血前浪费大剂量药品。

    优先选择能够刚好覆盖缺口且溢出最少的药品；没有单瓶足够时，
    使用当前库存中恢复量最大的药品，确保有限库存优先转化为实际 HP。
    同恢复量时按模板 key 和库存 id 排序，保证批量操作可复现。
    """

    available = [
        stock
        for stock in stocks
        if getattr(stock.item, "pk", None) and int(getattr(stock.item, "quantity", 0) or 0) > 0
    ]
    if not available or missing_hp <= 0:
        return None

    finishing = [stock for stock in available if stock.heal_amount >= missing_hp]
    if finishing:
        return min(
            finishing,
            key=lambda stock: (
                stock.heal_amount - missing_hp,
                stock.heal_amount,
                str(stock.item.template.key),
                int(stock.item.pk),
            ),
        )
    return min(
        available,
        key=lambda stock: (
            -stock.heal_amount,
            str(stock.item.template.key),
            int(stock.item.pk),
        ),
    )


def _batch_healing_guest_sort_key(guest: Guest) -> tuple[int, Fraction, int, int]:
    """重伤优先，其次优先处理缺血比例更高的门客。"""

    max_hp = max(1, int(guest.max_hp))
    current_hp = max(0, min(max_hp, int(guest.current_hp)))
    missing_hp = max_hp - current_hp
    return (
        0 if guest.status == GuestStatus.INJURED else 1,
        -Fraction(missing_hp, max_hp),
        -missing_hp,
        int(guest.pk),
    )


@dataclass(frozen=True, slots=True)
class _BatchHealingPlan:
    guest_healing: dict[int, int]
    item_consumption: dict[int, int]
    summary: dict[str, int]


def _occupied_injury_cure_target_hp(max_hp: int) -> int:
    """返回重伤门客首次满足解除重伤阈值时的最小 HP（与 should_clear_injured_status 口径一致）。"""
    import math

    if max_hp <= 0:
        return 0
    candidate = min(max_hp, max(1, math.ceil(max_hp * float(_guest_health_rules.INJURY_RECOVERY_THRESHOLD))))
    while candidate > 1 and _guest_health_rules.should_clear_injured_status(
        current_hp=candidate - 1,
        max_hp=max_hp,
    ):
        candidate -= 1
    while candidate < max_hp and not _guest_health_rules.should_clear_injured_status(
        current_hp=candidate,
        max_hp=max_hp,
    ):
        candidate += 1
    return candidate


def _plan_batch_healing(
    guests: list[Guest],
    stocks: list[_MedicineStock],
    *,
    occupied_guest_ids: set[int] | None = None,
) -> _BatchHealingPlan:
    """只修改规划副本；按药品块计算，循环次数不随用药瓶数增长。"""
    planning_stocks = [_MedicineStock(copy(stock.item), stock.heal_amount) for stock in stocks]
    resolved_occupied_ids = occupied_guest_ids or set()
    healing: dict[int, int] = {}
    consumption: dict[int, int] = {}
    healed_count = 0
    partial_count = 0
    for guest in sorted(guests, key=_batch_healing_guest_sort_key):
        max_hp = int(guest.max_hp)
        current_hp = int(guest.current_hp)
        is_occupied_injured = guest.status == GuestStatus.INJURED and int(guest.pk) in resolved_occupied_ids
        target_hp = _occupied_injury_cure_target_hp(max_hp) if is_occupied_injured else max_hp
        simulated_hp = current_hp
        while simulated_hp < target_hp:
            if is_occupied_injured and _guest_health_rules.should_clear_injured_status(
                current_hp=simulated_hp,
                max_hp=max_hp,
            ):
                break
            missing_to_target = target_hp - simulated_hp
            stock = _select_batch_medicine_stock(planning_stocks, missing_hp=missing_to_target)
            if stock is None:
                break
            # 留下最后的收尾选择，仍按旧规则挑选溢出最少的一瓶。
            quantity = (
                1
                if stock.heal_amount >= missing_to_target
                else min(int(stock.item.quantity), (missing_to_target - 1) // stock.heal_amount)
            )
            item_id = int(stock.item.pk)
            stock.item.quantity -= quantity
            consumption[item_id] = consumption.get(item_id, 0) + quantity
            simulated_hp = min(max_hp, simulated_hp + stock.heal_amount * quantity)
        healed = simulated_hp - current_hp
        if healed:
            healing[int(guest.pk)] = healed
        if simulated_hp >= max_hp:
            healed_count += 1
        elif healed:
            partial_count += 1
    return _BatchHealingPlan(
        healing,
        consumption,
        {
            "requested_count": len(guests),
            "healed_count": healed_count,
            "partial_count": partial_count,
            "unhealed_count": len(guests) - healed_count,
            "consumed_item_count": sum(consumption.values()),
            "healed_hp": sum(healing.values()),
        },
    )


def _apply_batch_healing_plan(
    guests: list[Guest],
    stocks: list[_MedicineStock],
    plan: _BatchHealingPlan,
    *,
    now: datetime,
    occupied_guest_ids: set[int] | None = None,
) -> None:
    """从原始锁定对象的副本批量提交，保存点失败不会污染重试输入。"""
    planned_pairs = [
        (guest, amount)
        for guest in sorted(guests, key=_batch_healing_guest_sort_key)
        if (amount := plan.guest_healing.get(int(guest.pk), 0)) > 0
    ]
    if not planned_pairs:
        return

    if occupied_guest_ids is not None:
        occupied_ids = occupied_guest_ids
    else:
        cured_candidate_ids = [
            int(guest.pk)
            for guest, amount in planned_pairs
            if guest.status == GuestStatus.INJURED
            and _guest_health_rules.should_clear_injured_status(
                current_hp=min(int(guest.max_hp), int(guest.current_hp) + amount),
                max_hp=int(guest.max_hp),
            )
        ]
        occupied_ids = (
            collect_injury_recovery_occupied_guest_ids(int(planned_pairs[0][0].manor_id), cured_candidate_ids)
            if cured_candidate_ids
            else set()
        )

    updated_guests: list[Guest] = []
    resumed_guests: list[Guest] = []
    bulk_fields: list[str] = []
    seen_fields: set[str] = set()

    for guest, amount in planned_pairs:
        attempted = copy(guest)
        new_hp = int(guest.current_hp) + amount
        injury_cured = guest.status == GuestStatus.INJURED and _guest_health_rules.should_clear_injured_status(
            current_hp=new_hp, max_hp=int(guest.max_hp)
        )
        expected_status = (
            (GuestStatus.DEPLOYED if int(guest.pk) in occupied_ids else GuestStatus.IDLE)
            if injury_cured
            else guest.status
        )
        prepared = prepare_guest_heal_in_memory(
            attempted,
            amount,
            now=now,
            recovery_status=expected_status if injury_cured else None,
        )
        healed = _normalize_non_negative_health_int(prepared.healed, contract_name="batch medicine healed")
        if (
            healed != amount
            or int(attempted.current_hp) != new_hp
            or attempted.status != expected_status
            or bool(prepared.injury_cured) != injury_cured
        ):
            raise AssertionError("batch medicine application differed from its plan")
        updated_guests.append(attempted)
        for field in prepared.update_fields:
            if field not in seen_fields:
                seen_fields.add(field)
                bulk_fields.append(field)
        if prepared.resumed_training:
            resumed_guests.append(attempted)

    Guest.objects.bulk_update(updated_guests, bulk_fields, batch_size=100)

    for stock in stocks:
        amount = plan.item_consumption.get(int(stock.item.pk), 0)
        if amount:
            attempted = copy(stock.item)
            inventory_core.consume_inventory_item_locked(attempted, amount)
            remaining = int(attempted.quantity) if attempted.pk else 0
            remaining_bound = int(attempted.bound_quantity) if attempted.pk else 0
            if remaining != int(stock.item.quantity) - amount or remaining_bound != max(
                0, int(stock.item.bound_quantity) - amount
            ):
                raise AssertionError("batch medicine consumption differed from its plan")

    for resumed_guest in resumed_guests:
        schedule_resumed_guest_training(resumed_guest, source="injury_heal")


def _heal_locked_guests_one_dose_at_a_time(
    locked_manor: Manor, healable_guests: list[Guest], stocks: list[_MedicineStock], *, now: datetime
) -> dict[str, int]:
    """异常库存的兼容路径：沿用逐瓶保存点和失败药品跳过规则。"""
    requested_count = len(healable_guests)
    healed_count = 0
    partial_count = 0
    consumed_item_count = 0
    healed_hp = 0
    for guest in sorted(healable_guests, key=_batch_healing_guest_sort_key):
        used_for_guest = False
        while int(guest.current_hp) < int(guest.max_hp):
            missing_hp = int(guest.max_hp) - int(guest.current_hp)
            stock = _select_batch_medicine_stock(stocks, missing_hp=missing_hp)
            if stock is None:
                break
            try:
                # 为单次尝试建立保存点：若库存行在重新校验时已失效，
                # 只回滚这次尝试，不让前面成功的治疗被污染。
                with transaction.atomic():
                    # 保存点回滚不会还原实例字段；复制已锁对象隔离失败尝试。
                    attempted_guest = copy(guest)
                    attempted_item = copy(stock.item)
                    result = _apply_medicine_to_locked_objects(
                        locked_manor,
                        attempted_guest,
                        attempted_item,
                        expected_heal_amount=stock.heal_amount,
                        now=now,
                    )
            except (GuestFullHpError, GuestNotIdleError, GuestOwnershipError):
                # 门客状态异常只跳过当前门客，绝不清空仍有效的药品库存。
                break
            except (GuestItemConfigurationError, GuestItemOwnershipError, InsufficientStockError):
                # 药品库存或配置异常时跳过当前药品，继续尝试其它库存。
                stock.item.quantity = 0
                stock.item.pk = None
                continue

            healed = int(result["healed"])
            if healed <= 0:
                break
            guest = attempted_guest
            stock.item = attempted_item
            used_for_guest = True
            consumed_item_count += 1
            healed_hp += healed
            guest.current_hp = int(result["new_hp"])
            guest.status = str(result["status"])
            remaining_quantity = int(result["remaining_item_quantity"])
            if remaining_quantity <= 0:
                stock.item.quantity = 0
                stock.item.pk = None
            else:
                stock.item.quantity = remaining_quantity
            # 重伤解除后若仍在返程，不能再按空闲门客尝试下一剂；
            # 不应因此把尚有库存的药品标记为不可用。
            if guest.status == GuestStatus.DEPLOYED:
                break

        if int(guest.current_hp) >= int(guest.max_hp):
            healed_count += 1
        elif used_for_guest:
            partial_count += 1

    return {
        "requested_count": requested_count,
        "healed_count": healed_count,
        "partial_count": partial_count,
        "unhealed_count": requested_count - healed_count,
        "consumed_item_count": consumed_item_count,
        "healed_hp": healed_hp,
    }


@transaction.atomic
def heal_all_guests_with_medicine(manor: Manor) -> dict[str, int]:
    """按既有优先级配药，正常路径批量更新门客（bulk_update）、每库存扣一次。

    Manor -> InventoryItem -> Guest 的锁序与单人疗伤一致。疗伤、绑定药
    扣减和恢复训练仍在同一事务完成；库存发生可恢复错误时，回滚本轮
    并沿用原有逐瓶容错，保留异常路径的药品跳过与部分治疗语义。
    """
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.models import Manor as ManorModel

    locked_manor = ManorModel.objects.select_for_update().get(pk=manor.pk)
    now = timezone.now()
    # 关联模板只读；支持 OF 的数据库仅锁库存/门客，避免不同庄园争用共享模板。
    lock_targets = self_lock_targets()
    items = list(
        InventoryItem.objects.select_for_update(of=lock_targets)
        .select_related("template")
        .filter(
            manor_id=locked_manor.pk,
            quantity__gt=0,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            template__effect_type=ItemTemplate.EffectType.MEDICINE,
        )
        .order_by("template__key", "id")
    )
    stocks = []
    for item in items:
        try:
            amount = resolve_medicine_heal_amount(item)
        except GuestItemConfigurationError:
            continue
        stocks.append(_MedicineStock(item, amount))
    # 与 Guest.max_hp 的规则一致，在数据库中排除满血门客，缩小锁范围。
    max_hp = guest_max_hp_expression()
    if not stocks:
        # 仓库无可用药品时无需锁门客表，仅统计待治疗人数即可快速返回。
        requested_count = Guest.objects.filter(
            manor_id=locked_manor.pk,
            status__in=[GuestStatus.IDLE, GuestStatus.INJURED],
            current_hp__lt=max_hp,
        ).count()
        return {
            "requested_count": requested_count,
            "healed_count": 0,
            "partial_count": 0,
            "unhealed_count": requested_count,
            "consumed_item_count": 0,
            "healed_hp": 0,
        }
    guests = list(
        Guest.objects.select_for_update(of=lock_targets)
        .select_related("template")
        .filter(
            manor_id=locked_manor.pk,
            status__in=[GuestStatus.IDLE, GuestStatus.INJURED],
            current_hp__lt=max_hp,
        )
        .order_by("id")
    )
    injured_guest_ids = [int(guest.pk) for guest in guests if guest.status == GuestStatus.INJURED]
    occupied_injured_ids = (
        collect_injury_recovery_occupied_guest_ids(int(locked_manor.pk), injured_guest_ids)
        if injured_guest_ids
        else set()
    )
    plan = _plan_batch_healing(guests, stocks, occupied_guest_ids=occupied_injured_ids)
    if not plan.guest_healing:
        return plan.summary
    try:
        with transaction.atomic():
            _apply_batch_healing_plan(guests, stocks, plan, now=now, occupied_guest_ids=occupied_injured_ids)
    except (
        GuestFullHpError,
        GuestItemConfigurationError,
        GuestItemOwnershipError,
        GuestNotIdleError,
        GuestOwnershipError,
        InsufficientStockError,
    ):
        return _heal_locked_guests_one_dose_at_a_time(locked_manor, guests, stocks, now=now)
    return plan.summary
