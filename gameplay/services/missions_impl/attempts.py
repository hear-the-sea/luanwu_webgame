from __future__ import annotations

from typing import Any, Dict, List

from django.db import IntegrityError, transaction

from core.exceptions import MissionDailyLimitError

from ...models import Manor, MissionTemplate
from .time_utils import get_today_date_range

MISSION_CARD_DAILY_LIMIT_PER_MISSION = 5


def _resolve_non_negative_int(raw: Any, *, field_name: str) -> int:
    if raw is None or isinstance(raw, bool):
        raise AssertionError(f"invalid mission {field_name}: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid mission {field_name}: {raw!r}") from exc
    if value < 0:
        raise AssertionError(f"invalid mission {field_name}: {raw!r}")
    return value


def _resolve_positive_int(raw: Any, *, field_name: str) -> int:
    value = _resolve_non_negative_int(raw, field_name=field_name)
    if value <= 0:
        raise AssertionError(f"invalid mission {field_name}: {raw!r}")
    return value


def get_mission_card_daily_limit(mission: MissionTemplate) -> int:
    raw_limit = getattr(mission, "mission_card_daily_limit", MISSION_CARD_DAILY_LIMIT_PER_MISSION)
    return _resolve_non_negative_int(raw_limit, field_name="mission_card_daily_limit")


def _resolve_incremented_extra_attempts(current: Any, increment: int, *, daily_limit: int) -> int:
    current_count = _resolve_non_negative_int(current, field_name="extra attempts")
    next_count = current_count + increment
    if next_count > daily_limit:
        if daily_limit == 0:
            raise MissionDailyLimitError("该任务不可使用任务卡")
        raise MissionDailyLimitError(f"该任务今日最多使用 {daily_limit} 张任务卡")
    return next_count


def get_mission_extra_attempts(manor: Manor, mission: MissionTemplate) -> int:
    from ...models import MissionExtraAttempt

    _, _, today_date = get_today_date_range()
    extra = MissionExtraAttempt.objects.filter(manor=manor, mission=mission, date=today_date).first()
    raw_extra_count = extra.extra_count if extra else 0
    return _resolve_non_negative_int(raw_extra_count, field_name="extra attempts")


def bulk_get_mission_extra_attempts(manor: Manor, missions: List[MissionTemplate]) -> Dict[str, int]:
    from ...models import MissionExtraAttempt

    result = {m.key: 0 for m in missions}
    if not missions:
        return result
    mission_key_by_id = {int(m.pk): m.key for m in missions if m.pk is not None}
    _, _, today_date = get_today_date_range()
    # 按 (manor, date) 直接查 mission_id + extra_count，避免 179 元素 IN 与 MissionTemplate JOIN
    rows = MissionExtraAttempt.objects.filter(manor=manor, date=today_date).values_list("mission_id", "extra_count")
    for mission_id, raw_extra_count in rows:
        mission_key = mission_key_by_id.get(int(mission_id))
        if mission_key is not None:
            result[mission_key] = _resolve_non_negative_int(raw_extra_count, field_name="extra attempts")
    return result


def add_mission_extra_attempt(manor: Manor, mission: MissionTemplate, count: int = 1) -> int:
    from ...models import MissionExtraAttempt

    resolved_count = _resolve_positive_int(count, field_name="extra attempt count")

    mission_card_daily_limit = get_mission_card_daily_limit(mission)
    _resolve_incremented_extra_attempts(0, resolved_count, daily_limit=mission_card_daily_limit)

    _, _, today_date = get_today_date_range()
    with transaction.atomic():
        extra = (
            MissionExtraAttempt.objects.select_for_update()
            .filter(manor=manor, mission=mission, date=today_date)
            .first()
        )
        if extra:
            extra.extra_count = _resolve_incremented_extra_attempts(
                extra.extra_count,
                resolved_count,
                daily_limit=mission_card_daily_limit,
            )
            extra.save(update_fields=["extra_count", "updated_at"])
            return extra.extra_count

    try:
        with transaction.atomic():
            extra = MissionExtraAttempt.objects.create(
                manor=manor,
                mission=mission,
                date=today_date,
                extra_count=resolved_count,
            )
            return extra.extra_count
    except IntegrityError:
        with transaction.atomic():
            extra = MissionExtraAttempt.objects.select_for_update().get(manor=manor, mission=mission, date=today_date)
            extra.extra_count = _resolve_incremented_extra_attempts(
                extra.extra_count,
                resolved_count,
                daily_limit=mission_card_daily_limit,
            )
            extra.save(update_fields=["extra_count", "updated_at"])
            return extra.extra_count


def add_mission_extra_attempt_with_item_cost(
    manor: Manor,
    mission: MissionTemplate,
    *,
    item_key: str,
    count: int = 1,
) -> int:
    from ...services.inventory import core as inventory_core

    resolved_count = _resolve_positive_int(count, field_name="count")
    with transaction.atomic():
        inventory_core.consume_inventory_item_for_manor_locked(manor, item_key, resolved_count)
        return add_mission_extra_attempt(manor, mission, resolved_count)


def get_mission_daily_limit(manor: Manor, mission: MissionTemplate) -> int:
    extra = _resolve_non_negative_int(get_mission_extra_attempts(manor, mission), field_name="extra attempts")
    daily_limit = _resolve_non_negative_int(getattr(mission, "daily_limit", None), field_name="daily_limit")
    if daily_limit <= 0:
        raise AssertionError(f"invalid mission daily_limit: {getattr(mission, 'daily_limit', None)!r}")
    return daily_limit + extra


def mission_attempts_today(manor: Manor, mission: MissionTemplate) -> int:
    start_of_day, end_of_day, _ = get_today_date_range()
    runs = manor.mission_runs.filter(mission=mission, started_at__gte=start_of_day, started_at__lt=end_of_day)
    if getattr(mission, "key", None) == "qiannv_youhun":
        runs = runs.exclude(status="completed", is_retreating=False, battle_report_id=None)
    return runs.count()


def bulk_mission_attempts_today(manor: Manor, missions: List[MissionTemplate]) -> Dict[str, int]:
    from django.db.models import Count

    result = {m.key: 0 for m in missions}
    if not missions:
        return result
    mission_key_by_id = {int(m.pk): m.key for m in missions if m.pk is not None}
    start_of_day, end_of_day, _ = get_today_date_range()
    runs = manor.mission_runs.filter(started_at__gte=start_of_day, started_at__lt=end_of_day)
    for mission_id, key in mission_key_by_id.items():
        if key == "qiannv_youhun":
            runs = runs.exclude(mission_id=mission_id, status="completed", is_retreating=False, battle_report_id=None)
    counts = runs.values("mission_id").annotate(count=Count("id"))
    for row in counts:
        mission_key = mission_key_by_id.get(int(row["mission_id"]))
        if mission_key is not None:
            result[mission_key] = row["count"]
    return result
