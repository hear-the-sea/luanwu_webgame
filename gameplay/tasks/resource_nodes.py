"""野外资源点 Celery 异步任务与定时巡检任务。"""

from __future__ import annotations

import logging

from celery import shared_task

from gameplay.services.resource_nodes import (
    complete_resource_node_occupation,
    finalize_resource_node_return,
    process_resource_node_arrival,
    refresh_resource_node_activities,
    sync_map_resource_nodes,
)
from gameplay.services.resource_nodes.commands import recalculate_resource_node_occupation

logger = logging.getLogger(__name__)


@shared_task(name="gameplay.process_resource_node_arrival")
def process_resource_node_arrival_task(occupation_id: int) -> bool:
    return bool(process_resource_node_arrival(int(occupation_id)))


@shared_task(name="gameplay.complete_resource_node_occupation")
def complete_resource_node_occupation_task(occupation_id: int) -> bool:
    return bool(complete_resource_node_occupation(int(occupation_id)))


@shared_task(name="gameplay.recalculate_resource_node_occupation")
def recalculate_resource_node_occupation_task(occupation_id: int) -> bool:
    return bool(recalculate_resource_node_occupation(int(occupation_id)))


@shared_task(name="gameplay.finalize_resource_node_return")
def finalize_resource_node_return_task(occupation_id: int) -> bool:
    return bool(finalize_resource_node_return(int(occupation_id)))


@shared_task(name="gameplay.scan_resource_node_activities")
def scan_resource_node_activities_task(limit: int = 200) -> int:
    return int(refresh_resource_node_activities(manor=None, limit=limit))


@shared_task(name="gameplay.sync_map_resource_nodes")
def sync_map_resource_nodes_task() -> dict[str, int]:
    from gameplay.services.utils.messages import expire_stale_hermit_messages

    result = sync_map_resource_nodes()
    try:
        result["expired_hermit_mails"] = int(expire_stale_hermit_messages(limit=200))
    except Exception:
        logger.exception("sync_map_resource_nodes_task failed expiring stale hermit messages")
    return result
