"""个人出征部队共享并发上限服务（个人任务、个人踢馆、个人侦察与野外资源点共享）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from gameplay.constants import MAX_CONCURRENT_PERSONAL_EXPEDITIONS, PVPConstants
from gameplay.models import MissionRun, RaidRun, ResourceNodeOccupation, ScoutRecord

ACTIVE_RAID_STATUSES = (
    RaidRun.Status.MARCHING,
    RaidRun.Status.BATTLING,
    RaidRun.Status.RETURNING,
    RaidRun.Status.RETREATED,
)
ACTIVE_SCOUT_STATUSES = (
    ScoutRecord.Status.SCOUTING,
    ScoutRecord.Status.RETURNING,
)
ACTIVE_RESOURCE_NODE_STATUSES = (
    ResourceNodeOccupation.Status.MARCHING,
    ResourceNodeOccupation.Status.OCCUPYING,
    ResourceNodeOccupation.Status.RETURNING,
    ResourceNodeOccupation.Status.RETREATED,
)


@dataclass(frozen=True, slots=True)
class PersonalExpeditionUsage:
    """个人出征部队槽位占用汇总。"""

    missions: int
    raids: int
    scouts: int
    limit: int
    resource_nodes: int = 0

    @property
    def total(self) -> int:
        return self.missions + self.raids + self.scouts + self.resource_nodes

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.total)

    @property
    def is_full(self) -> bool:
        return self.total >= self.limit


def get_personal_expedition_limit() -> int:
    """返回个人任务、个人踢馆、个人侦察与野外资源点共享的同时出征部队上限。"""
    raw_limit = getattr(PVPConstants, "RAID_MAX_CONCURRENT", MAX_CONCURRENT_PERSONAL_EXPEDITIONS)
    try:
        return max(1, int(raw_limit))
    except (TypeError, ValueError):
        return MAX_CONCURRENT_PERSONAL_EXPEDITIONS


def format_personal_expedition_limit_message(limit: int | None = None) -> str:
    """统一格式化个人出征部队上限提示文案。"""
    resolved_limit = get_personal_expedition_limit() if limit is None else max(1, int(limit))
    return f"同时最多进行 {resolved_limit} 次出征（个人任务、踢馆、侦察、野外资源点共享上限）"


def _resolve_manor_id(manor: Any) -> int | None:
    if manor is None:
        return None
    raw_pk = getattr(manor, "pk", None)
    if raw_pk is None:
        raw_pk = getattr(manor, "id", None)
    if raw_pk is None or isinstance(raw_pk, bool):
        return None
    try:
        manor_id = int(raw_pk)
    except (TypeError, ValueError):
        return None
    return manor_id if manor_id > 0 else None


def get_active_mission_count(manor: Any) -> int:
    """获取当前占用出征槽位的进行中个人任务数量（防守任务不占用出征槽位）。"""
    manor_id = _resolve_manor_id(manor)
    if manor_id is None:
        return 0
    return MissionRun.objects.filter(
        manor_id=manor_id,
        status=MissionRun.Status.ACTIVE,
        mission__is_defense=False,
    ).count()


def get_active_raid_expedition_count(manor: Any) -> int:
    """获取当前进行中的个人踢馆数量。"""
    manor_id = _resolve_manor_id(manor)
    if manor_id is None:
        return 0
    return RaidRun.objects.filter(
        attacker_id=manor_id,
        status__in=ACTIVE_RAID_STATUSES,
    ).count()


def get_active_scout_count(manor: Any) -> int:
    """获取当前进行中的个人侦察数量（包含去程与返程）。"""
    manor_id = _resolve_manor_id(manor)
    if manor_id is None:
        return 0
    return ScoutRecord.objects.filter(
        attacker_id=manor_id,
        status__in=ACTIVE_SCOUT_STATUSES,
    ).count()


def get_active_resource_node_expedition_count(manor: Any) -> int:
    """获取当前占用行动位的野外资源点部队数量（含出征、占领、在途增援与返程/撤退；增援抵达合流后自动合并为 1 个）。"""
    manor_id = _resolve_manor_id(manor)
    if manor_id is None:
        return 0
    return ResourceNodeOccupation.objects.filter(
        manor_id=manor_id,
        status__in=ACTIVE_RESOURCE_NODE_STATUSES,
    ).count()


def get_personal_expedition_usage(manor: Any, *, limit: int | None = None) -> PersonalExpeditionUsage:
    """汇总庄园当前的个人出征部队占用（个人任务 + 个人踢馆 + 个人侦察 + 野外资源点）。"""
    resolved_limit = get_personal_expedition_limit() if limit is None else max(1, int(limit))
    return PersonalExpeditionUsage(
        missions=get_active_mission_count(manor),
        raids=get_active_raid_expedition_count(manor),
        scouts=get_active_scout_count(manor),
        resource_nodes=get_active_resource_node_expedition_count(manor),
        limit=resolved_limit,
    )


def get_active_personal_expedition_count(manor: Any) -> int:
    """返回当前占用的个人出征部队总数（个人任务 + 个人踢馆 + 个人侦察 + 野外资源点）。"""
    return get_personal_expedition_usage(manor).total
