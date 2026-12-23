"""每日必做与活跃度奖励核心服务。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from core.exceptions import GameError
from core.utils.yaml_loader import load_yaml_data
from gameplay.constants import BUILDING_MAX_LEVELS
from gameplay.models import (
    ArenaLadderMatch,
    Building,
    BuildingType,
    DailyChecklistRewardClaim,
    Manor,
    MissionRun,
    PlayerTechnology,
    ResourceEvent,
    ResourceNodeOccupation,
    WorkAssignment,
)
from gameplay.services.inventory.core import add_items_to_inventory_locked
from gameplay.services.technology import load_technology_templates
from gameplay.utils.template_loader import resolve_item_display_names_by_keys
from guests.models import GuestRecruitment
from guests.services.recruitment_shared import CORE_POOL_TIERS

logger = logging.getLogger(__name__)

DAILY_CHECKLIST_CONFIG_PATH = settings.BASE_DIR / "data" / "daily_checklist.yaml"

TASK_KEY_GUEST_RECRUITMENT = "guest_recruitment"
TASK_KEY_ARENA_LADDER = "arena_ladder"
TASK_KEY_PERSONAL_MISSION = "personal_mission"
TASK_KEY_WORK = "work"
TASK_KEY_TECHNOLOGY_UPGRADE = "technology_upgrade"
TASK_KEY_RESOURCE_NODE = "resource_node"


@dataclass(frozen=True, slots=True)
class DailyChecklistTaskConfig:
    """单项每日必做任务配置。"""

    key: str
    title: str
    summary: str
    action_label: str
    target_count: int
    points_per_unit: int

    @property
    def max_points(self) -> int:
        return self.target_count * self.points_per_unit


@dataclass(frozen=True, slots=True)
class DailyChecklistMilestoneConfig:
    """单档活跃度奖励配置。"""

    key: str
    points: int
    label: str
    items: tuple[tuple[str, int], ...]

    @property
    def items_dict(self) -> dict[str, int]:
        return dict(self.items)


@dataclass(frozen=True, slots=True)
class DailyChecklistConfig:
    """每日必做完整配置。"""

    tasks: tuple[DailyChecklistTaskConfig, ...]
    milestones: tuple[DailyChecklistMilestoneConfig, ...]

    @property
    def max_total_points(self) -> int:
        return sum(task.max_points for task in self.tasks)

    @property
    def reward_cap_points(self) -> int:
        return max((milestone.points for milestone in self.milestones), default=100)


@dataclass(frozen=True, slots=True)
class DailyChecklistTaskProgress:
    """单项每日必做的今日实时进度。"""

    config: DailyChecklistTaskConfig
    current_count: int
    capped_count: int
    earned_points: int
    is_completed: bool
    status_note: str = ""


@dataclass(frozen=True, slots=True)
class DailyChecklistProgressSnapshot:
    """单个庄园当日完整的每日必做与活跃度快照。"""

    stat_date: date
    day_start: datetime
    day_end: datetime
    tasks: tuple[DailyChecklistTaskProgress, ...]
    total_points: int
    max_total_points: int
    reward_cap_points: int
    claimed_milestone_keys: frozenset[str]
    claimable_milestone_keys: frozenset[str]


def _normalize_non_empty_str(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AssertionError(f"invalid daily checklist {field_name}: {raw!r}")
    return raw.strip()


def _normalize_positive_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise AssertionError(f"invalid daily checklist {field_name}: {raw!r}")
    return raw


def _normalize_daily_checklist_config(raw: Any) -> DailyChecklistConfig:
    if not isinstance(raw, dict):
        raise AssertionError(f"invalid daily checklist config root: {raw!r}")

    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise AssertionError("daily checklist config requires a non-empty 'tasks' list")

    tasks: list[DailyChecklistTaskConfig] = []
    seen_task_keys: set[str] = set()
    for index, raw_task in enumerate(raw_tasks):
        prefix = f"tasks[{index}]"
        if not isinstance(raw_task, dict):
            raise AssertionError(f"invalid daily checklist {prefix}: {raw_task!r}")
        task_key = _normalize_non_empty_str(raw_task.get("key"), field_name=f"{prefix}.key")
        if task_key in seen_task_keys:
            raise AssertionError(f"duplicate daily checklist task key: {task_key}")
        if task_key not in _TASK_EVALUATORS:
            raise AssertionError(f"unsupported daily checklist task key: {task_key}")
        seen_task_keys.add(task_key)
        tasks.append(
            DailyChecklistTaskConfig(
                key=task_key,
                title=_normalize_non_empty_str(raw_task.get("title"), field_name=f"{prefix}.title"),
                summary=_normalize_non_empty_str(raw_task.get("summary"), field_name=f"{prefix}.summary"),
                action_label=_normalize_non_empty_str(
                    raw_task.get("action_label"),
                    field_name=f"{prefix}.action_label",
                ),
                target_count=_normalize_positive_int(
                    raw_task.get("target_count"),
                    field_name=f"{prefix}.target_count",
                ),
                points_per_unit=_normalize_positive_int(
                    raw_task.get("points_per_unit"),
                    field_name=f"{prefix}.points_per_unit",
                ),
            )
        )

    raw_milestones = raw.get("milestones")
    if not isinstance(raw_milestones, list) or not raw_milestones:
        raise AssertionError("daily checklist config requires a non-empty 'milestones' list")

    milestones: list[DailyChecklistMilestoneConfig] = []
    seen_milestone_keys: set[str] = set()
    prev_points = 0
    for index, raw_ms in enumerate(raw_milestones):
        prefix = f"milestones[{index}]"
        if not isinstance(raw_ms, dict):
            raise AssertionError(f"invalid daily checklist {prefix}: {raw_ms!r}")
        ms_key = _normalize_non_empty_str(raw_ms.get("key"), field_name=f"{prefix}.key")
        if ms_key in seen_milestone_keys:
            raise AssertionError(f"duplicate daily checklist milestone key: {ms_key}")
        seen_milestone_keys.add(ms_key)
        ms_points = _normalize_positive_int(raw_ms.get("points"), field_name=f"{prefix}.points")
        if ms_points <= prev_points:
            raise AssertionError(f"daily checklist milestone points must be strictly increasing: {ms_points}")
        prev_points = ms_points
        raw_items = raw_ms.get("items")
        if not isinstance(raw_items, dict) or not raw_items:
            raise AssertionError(f"invalid daily checklist {prefix}.items: {raw_items!r}")
        normalized_items: list[tuple[str, int]] = []
        for item_key, qty in raw_items.items():
            normalized_items.append(
                (
                    _normalize_non_empty_str(item_key, field_name=f"{prefix}.items.key"),
                    _normalize_positive_int(qty, field_name=f"{prefix}.items[{item_key!r}]"),
                )
            )
        milestones.append(
            DailyChecklistMilestoneConfig(
                key=ms_key,
                points=ms_points,
                label=_normalize_non_empty_str(raw_ms.get("label"), field_name=f"{prefix}.label"),
                items=tuple(normalized_items),
            )
        )

    return DailyChecklistConfig(tasks=tuple(tasks), milestones=tuple(milestones))


@lru_cache(maxsize=1)
def load_daily_checklist_config() -> DailyChecklistConfig:
    """加载并缓存每日必做配置。"""
    raw = load_yaml_data(
        DAILY_CHECKLIST_CONFIG_PATH,
        logger=logger,
        context="daily checklist config",
        default=None,
    )
    return _normalize_daily_checklist_config(raw)


def clear_daily_checklist_config_cache() -> None:
    load_daily_checklist_config.cache_clear()


def get_daily_checklist_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime, date]:
    """返回服务器时区（北京时间）当日的 (day_start, day_end, stat_date)，每日 00:00 重置。"""
    current_time = now or timezone.now()
    tz = timezone.get_current_timezone()
    day_start = timezone.localtime(current_time, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    return day_start, day_end, day_start.date()


def _evaluate_guest_recruitment(
    manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime
) -> tuple[int, str]:
    valid_statuses = (GuestRecruitment.Status.PENDING, GuestRecruitment.Status.COMPLETED)
    count = GuestRecruitment.objects.filter(
        manor=manor,
        source=GuestRecruitment.Source.PLAYER,
        pool__tier__in=CORE_POOL_TIERS,
        status__in=valid_statuses,
        started_at__gte=day_start,
        started_at__lt=day_end,
    ).count()
    return count, ""


def _evaluate_arena_ladder(
    manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime
) -> tuple[int, str]:
    count = ArenaLadderMatch.objects.filter(
        attacker_manor=manor,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).count()
    return count, ""


def _evaluate_personal_mission(
    manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime
) -> tuple[int, str]:
    count = (
        MissionRun.objects.filter(
            manor=manor,
            started_at__gte=day_start,
            started_at__lt=day_end,
        )
        .exclude(
            mission__key="qiannv_youhun",
            status=MissionRun.Status.COMPLETED,
            is_retreating=False,
            battle_report_id=None,
        )
        .count()
    )
    return count, ""


def _evaluate_work(manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime) -> tuple[int, str]:
    # 只要今日安排门客开始打工即计入，中途主动召回不影响
    count = WorkAssignment.objects.filter(
        manor=manor,
        started_at__gte=day_start,
        started_at__lt=day_end,
    ).count()
    return count, ""


def _all_technologies_at_max_level(manor: Manor) -> bool:
    catalog = load_technology_templates()
    raw_techs = catalog.get("technologies") or []
    tech_caps: list[tuple[str, int]] = []
    for entry in raw_techs:
        if not isinstance(entry, dict):
            continue
        tech_key = entry.get("key")
        if not isinstance(tech_key, str) or not tech_key.strip():
            continue
        max_level = int(entry.get("max_level", 10) or 10)
        tech_caps.append((tech_key.strip(), max_level))
    if not tech_caps:
        return False
    player_levels = {
        str(tech_key): int(level) for tech_key, level in manor.technologies.values_list("tech_key", "level")
    }
    return all(player_levels.get(tech_key, 0) >= max_level for tech_key, max_level in tech_caps)


def _all_buildings_at_max_level(manor: Manor) -> bool:
    if not BUILDING_MAX_LEVELS:
        return False
    existing_keys = list(BuildingType.objects.filter(key__in=BUILDING_MAX_LEVELS.keys()).values_list("key", flat=True))
    if not existing_keys:
        return False
    player_levels = {
        str(building_key): int(level)
        for building_key, level in manor.buildings.select_related("building_type").values_list(
            "building_type__key", "level"
        )
    }
    return all(player_levels.get(str(key), 0) >= BUILDING_MAX_LEVELS[str(key)] for key in existing_keys)


def _evaluate_technology_upgrade(
    manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime
) -> tuple[int, str]:
    # 建筑与科技升级统一按扣费流水（delta < 0）判定：开始升级即计入，中途取消不影响
    started_building = ResourceEvent.objects.filter(
        manor=manor,
        reason=ResourceEvent.Reason.BUILDING_UPGRADE,
        delta__lt=0,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).exists()
    started_tech = ResourceEvent.objects.filter(
        manor=manor,
        reason=ResourceEvent.Reason.TECH_UPGRADE,
        delta__lt=0,
        created_at__gte=day_start,
        created_at__lt=day_end,
    ).exists()
    if started_building or started_tech:
        return 1, ""
    building_upgrading = (
        Building.objects.filter(manor=manor, is_upgrading=True)
        .filter(Q(upgrade_complete_at__isnull=True) | Q(upgrade_complete_at__gt=current_time))
        .exists()
    )
    tech_upgrading = (
        PlayerTechnology.objects.filter(manor=manor, is_upgrading=True)
        .filter(Q(upgrade_complete_at__isnull=True) | Q(upgrade_complete_at__gt=current_time))
        .exists()
    )
    if building_upgrading or tech_upgrading:
        return 1, "已有建筑或科技正在升级，已自动达成"
    if _all_buildings_at_max_level(manor) and _all_technologies_at_max_level(manor):
        return 1, "建筑与科技已全部满级，已自动达成"
    return 0, ""


def _evaluate_resource_node(
    manor: Manor, day_start: datetime, day_end: datetime, current_time: datetime
) -> tuple[int, str]:
    # 只要今日发起非增援出征即计入（排除出征异常），途中撤退不影响
    dispatched_today = (
        ResourceNodeOccupation.objects.filter(
            manor=manor,
            is_reinforcement=False,
            started_at__gte=day_start,
            started_at__lt=day_end,
        )
        .exclude(status=ResourceNodeOccupation.Status.FAILED)
        .count()
    )
    if dispatched_today > 0:
        return dispatched_today, ""
    if (
        ResourceNodeOccupation.objects.filter(
            manor=manor,
            is_reinforcement=False,
            status=ResourceNodeOccupation.Status.OCCUPYING,
        )
        .filter(Q(max_hold_until__isnull=True) | Q(max_hold_until__gt=current_time))
        .exists()
        or ResourceNodeOccupation.objects.filter(
            manor=manor,
            is_reinforcement=False,
            occupied_at__gte=day_start,
            occupied_at__lt=day_end,
        ).exists()
    ):
        return 1, "当前正驻守或今日已占领资源点"
    return 0, ""


_TaskEvaluator = Callable[[Manor, datetime, datetime, datetime], tuple[int, str]]

_TASK_EVALUATORS: dict[str, _TaskEvaluator] = {
    TASK_KEY_GUEST_RECRUITMENT: _evaluate_guest_recruitment,
    TASK_KEY_ARENA_LADDER: _evaluate_arena_ladder,
    TASK_KEY_PERSONAL_MISSION: _evaluate_personal_mission,
    TASK_KEY_WORK: _evaluate_work,
    TASK_KEY_TECHNOLOGY_UPGRADE: _evaluate_technology_upgrade,
    TASK_KEY_RESOURCE_NODE: _evaluate_resource_node,
}


def compute_daily_checklist_progress(
    manor: Manor,
    *,
    now: datetime | None = None,
    config: DailyChecklistConfig | None = None,
    claimed_milestone_keys: frozenset[str] | None = None,
) -> DailyChecklistProgressSnapshot:
    """只读计算庄园当日全部每日必做进度与活跃度快照。"""
    current_time = now or timezone.now()
    resolved_config = config or load_daily_checklist_config()
    day_start, day_end, stat_date = get_daily_checklist_day_bounds(current_time)

    task_progresses: list[DailyChecklistTaskProgress] = []
    total_points = 0
    for task_cfg in resolved_config.tasks:
        evaluator = _TASK_EVALUATORS[task_cfg.key]
        raw_count, status_note = evaluator(manor, day_start, day_end, current_time)
        current_count = max(0, int(raw_count))
        capped_count = min(current_count, task_cfg.target_count)
        earned_points = capped_count * task_cfg.points_per_unit
        total_points += earned_points
        task_progresses.append(
            DailyChecklistTaskProgress(
                config=task_cfg,
                current_count=current_count,
                capped_count=capped_count,
                earned_points=earned_points,
                is_completed=current_count >= task_cfg.target_count,
                status_note=status_note,
            )
        )

    if claimed_milestone_keys is None:
        claimed_keys = frozenset(
            str(key)
            for key in DailyChecklistRewardClaim.objects.filter(
                manor=manor,
                stat_date=stat_date,
            ).values_list("milestone_key", flat=True)
        )
    else:
        claimed_keys = claimed_milestone_keys

    claimable_keys = frozenset(
        milestone.key
        for milestone in resolved_config.milestones
        if total_points >= milestone.points and milestone.key not in claimed_keys
    )

    return DailyChecklistProgressSnapshot(
        stat_date=stat_date,
        day_start=day_start,
        day_end=day_end,
        tasks=tuple(task_progresses),
        total_points=total_points,
        max_total_points=resolved_config.max_total_points,
        reward_cap_points=resolved_config.reward_cap_points,
        claimed_milestone_keys=claimed_keys,
        claimable_milestone_keys=claimable_keys,
    )


def count_claimable_daily_checklist_milestones(
    manor: Manor,
    *,
    now: datetime | None = None,
) -> int:
    """统计庄园当前可领取的每日活跃度奖励档位数（若今日已全领则短路为单次查询）。"""
    current_time = now or timezone.now()
    config = load_daily_checklist_config()
    _, _, stat_date = get_daily_checklist_day_bounds(current_time)
    claimed_keys = frozenset(
        str(key)
        for key in DailyChecklistRewardClaim.objects.filter(
            manor=manor,
            stat_date=stat_date,
        ).values_list("milestone_key", flat=True)
    )
    if all(milestone.key in claimed_keys for milestone in config.milestones):
        return 0
    snapshot = compute_daily_checklist_progress(
        manor,
        now=current_time,
        config=config,
        claimed_milestone_keys=claimed_keys,
    )
    return len(snapshot.claimable_milestone_keys)


def _format_bound_reward_summary(grants: Mapping[str, int], item_names: Mapping[str, str]) -> str:
    parts = [f"{item_names.get(item_key, item_key)}×{int(qty)}（绑定）" for item_key, qty in grants.items() if qty > 0]
    return "、".join(parts)


def claim_daily_checklist_milestone(
    manor: Manor,
    milestone_key: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """幂等领取单个已达成的每日活跃度奖励档位，道具统一以绑定形态发入仓库。"""
    normalized_key = str(milestone_key or "").strip()
    config = load_daily_checklist_config()
    milestone = next((ms for ms in config.milestones if ms.key == normalized_key), None)
    if milestone is None:
        raise GameError("无效的活跃度奖励档位")

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        snapshot = compute_daily_checklist_progress(locked_manor, now=now, config=config)
        if milestone.key in snapshot.claimed_milestone_keys:
            raise GameError("该档位今日奖励已领取")
        if snapshot.total_points < milestone.points:
            raise GameError(f"今日活跃度不足（当前 {snapshot.total_points}/{milestone.points}），暂不可领取")

        grants = milestone.items_dict
        try:
            DailyChecklistRewardClaim.objects.create(
                manor=locked_manor,
                stat_date=snapshot.stat_date,
                milestone_key=milestone.key,
                activity_points=snapshot.total_points,
                reward_snapshot={"bound_items": grants},
            )
        except IntegrityError as exc:
            raise GameError("该档位今日奖励已领取") from exc

        add_items_to_inventory_locked(locked_manor, grants, is_bound=True)

    item_names = resolve_item_display_names_by_keys(grants.keys())
    return {
        "stat_date": snapshot.stat_date,
        "milestone_key": milestone.key,
        "milestone_label": milestone.label,
        "activity_points": snapshot.total_points,
        "granted_items": grants,
        "granted_item_names": item_names,
        "reward_summary": _format_bound_reward_summary(grants, item_names),
    }


def claim_all_daily_checklist_milestones(
    manor: Manor,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """一键幂等领取当前全部已达成且未领取的每日活跃度奖励档位。"""
    config = load_daily_checklist_config()

    with transaction.atomic():
        locked_manor = Manor.objects.select_for_update().get(pk=manor.pk)
        snapshot = compute_daily_checklist_progress(locked_manor, now=now, config=config)
        eligible_milestones = [
            milestone for milestone in config.milestones if milestone.key in snapshot.claimable_milestone_keys
        ]
        if not eligible_milestones:
            raise GameError("当前暂无可领取的活跃度奖励")

        aggregated_grants: dict[str, int] = {}
        claimed_keys: list[str] = []
        for milestone in eligible_milestones:
            milestone_grants = milestone.items_dict
            try:
                DailyChecklistRewardClaim.objects.create(
                    manor=locked_manor,
                    stat_date=snapshot.stat_date,
                    milestone_key=milestone.key,
                    activity_points=snapshot.total_points,
                    reward_snapshot={"bound_items": milestone_grants},
                )
            except IntegrityError as exc:
                raise GameError("奖励状态已更新，请刷新后重试") from exc
            claimed_keys.append(milestone.key)
            for item_key, qty in milestone_grants.items():
                aggregated_grants[item_key] = aggregated_grants.get(item_key, 0) + qty

        add_items_to_inventory_locked(locked_manor, aggregated_grants, is_bound=True)

    item_names = resolve_item_display_names_by_keys(aggregated_grants.keys())
    return {
        "stat_date": snapshot.stat_date,
        "claimed_keys": claimed_keys,
        "claimed_count": len(claimed_keys),
        "activity_points": snapshot.total_points,
        "granted_items": aggregated_grants,
        "granted_item_names": item_names,
        "reward_summary": _format_bound_reward_summary(aggregated_grants, item_names),
    }
