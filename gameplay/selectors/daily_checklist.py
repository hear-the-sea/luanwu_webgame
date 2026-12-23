"""每日必做页面只读上下文构建器。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.urls import reverse

from gameplay.models import ItemTemplate, Manor
from gameplay.services.daily_checklist import (
    TASK_KEY_ARENA_LADDER,
    TASK_KEY_GUEST_RECRUITMENT,
    TASK_KEY_PERSONAL_MISSION,
    TASK_KEY_RESOURCE_NODE,
    TASK_KEY_TECHNOLOGY_UPGRADE,
    TASK_KEY_WORK,
    compute_daily_checklist_progress,
    load_daily_checklist_config,
)


def _resolve_task_action_url(task_key: str) -> str:
    if task_key == TASK_KEY_GUEST_RECRUITMENT:
        return reverse("gameplay:recruitment_hall")
    if task_key == TASK_KEY_ARENA_LADDER:
        return reverse("gameplay:arena_ladder")
    if task_key == TASK_KEY_PERSONAL_MISSION:
        return reverse("gameplay:tasks")
    if task_key == TASK_KEY_WORK:
        return reverse("gameplay:work")
    if task_key == TASK_KEY_TECHNOLOGY_UPGRADE:
        return reverse("gameplay:dashboard")
    if task_key == TASK_KEY_RESOURCE_NODE:
        return f"{reverse('gameplay:map')}?region=resource_nodes"
    return reverse("home")


def build_daily_checklist_context(
    manor: Manor,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """构建每日必做与活跃度宝箱页面展示上下文（严格只读）。"""
    config = load_daily_checklist_config()
    snapshot = compute_daily_checklist_progress(manor, now=now, config=config)

    reward_item_keys = {item_key for milestone in config.milestones for item_key, _ in milestone.items}
    templates_by_key = {template.key: template for template in ItemTemplate.objects.filter(key__in=reward_item_keys)}

    task_rows: list[dict[str, Any]] = []
    completed_task_count = 0
    for index, progress in enumerate(snapshot.tasks, start=1):
        cfg = progress.config
        if progress.is_completed:
            completed_task_count += 1
        progress_percent = min(100, int(round(progress.capped_count * 100 / max(1, cfg.target_count))))
        task_rows.append(
            {
                "order": index,
                "key": cfg.key,
                "title": cfg.title,
                "summary": cfg.summary,
                "action_label": cfg.action_label,
                "action_url": _resolve_task_action_url(cfg.key),
                "current_count": progress.current_count,
                "capped_count": progress.capped_count,
                "target_count": cfg.target_count,
                "points_per_unit": cfg.points_per_unit,
                "earned_points": progress.earned_points,
                "max_points": cfg.max_points,
                "progress_percent": progress_percent,
                "is_completed": progress.is_completed,
                "status_note": progress.status_note,
            }
        )

    reward_cap = max(1, snapshot.reward_cap_points)
    milestone_rows: list[dict[str, Any]] = []
    next_milestone: dict[str, Any] | None = None
    reward_preview_parts: list[str] = []
    for milestone in config.milestones:
        is_claimed = milestone.key in snapshot.claimed_milestone_keys
        is_unlocked = snapshot.total_points >= milestone.points
        is_claimable = milestone.key in snapshot.claimable_milestone_keys
        if is_claimed:
            status = "claimed"
            status_label = "已领取"
        elif is_claimable:
            status = "claimable"
            status_label = "可领取"
        else:
            status = "locked"
            status_label = f"差 {milestone.points - snapshot.total_points} 活跃"

        reward_items: list[dict[str, Any]] = []
        for item_key, qty in milestone.items:
            template = templates_by_key.get(item_key)
            item_name = template.name if template else item_key
            reward_preview_parts.append(f"{item_name}×{qty}")
            reward_items.append(
                {
                    "key": item_key,
                    "name": item_name,
                    "quantity": qty,
                    "rarity": template.rarity if template else "blue",
                    "image_url": template.image.url if template and template.image else "",
                    "is_bound": True,
                }
            )

        row = {
            "key": milestone.key,
            "points": milestone.points,
            "label": milestone.label,
            "position_percent": min(100, int(round(milestone.points * 100 / reward_cap))),
            "is_claimed": is_claimed,
            "is_unlocked": is_unlocked,
            "is_claimable": is_claimable,
            "status": status,
            "status_label": status_label,
            "items": reward_items,
        }
        milestone_rows.append(row)
        if next_milestone is None and not is_unlocked:
            next_milestone = {
                "label": milestone.label,
                "points": milestone.points,
                "remaining_points": milestone.points - snapshot.total_points,
            }

    all_milestones_claimed = len(snapshot.claimed_milestone_keys) >= len(config.milestones)
    claimable_count = len(snapshot.claimable_milestone_keys)
    claimed_count = len(snapshot.claimed_milestone_keys)
    activity_bar_percent = min(100, int(round(snapshot.total_points * 100 / reward_cap)))
    remaining_to_cap = max(0, snapshot.reward_cap_points - snapshot.total_points)
    reward_preview_text = " · ".join(reward_preview_parts)

    return {
        "daily_stat_date": snapshot.stat_date,
        "daily_tasks": task_rows,
        "daily_milestones": milestone_rows,
        "daily_total_points": snapshot.total_points,
        "daily_max_total_points": snapshot.max_total_points,
        "daily_reward_cap_points": snapshot.reward_cap_points,
        "daily_remaining_to_cap": remaining_to_cap,
        "daily_activity_bar_percent": activity_bar_percent,
        "daily_completed_task_count": completed_task_count,
        "daily_total_task_count": len(task_rows),
        "daily_claimable_count": claimable_count,
        "daily_claimed_count": claimed_count,
        "daily_total_milestone_count": len(milestone_rows),
        "daily_all_milestones_claimed": all_milestones_claimed,
        "daily_next_milestone": next_milestone,
        "daily_reward_preview_text": reward_preview_text,
    }
