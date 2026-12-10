"""面向玩家提示文案的服务器本地时间格式化工具。"""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone


def _current_time() -> datetime:
    return timezone.now()


def format_local_eta(target_at: datetime | None, *, now: datetime | None = None) -> str:
    """格式化预计完成时间：当日仅显示 HH:MM:SS，跨天显示 YYYY-MM-DD HH:MM:SS。"""
    if target_at is None:
        return ""
    local_eta = timezone.localtime(target_at)
    local_now = timezone.localtime(_current_time() if now is None else now)
    if local_eta.date() == local_now.date():
        return local_eta.strftime("%H:%M:%S")
    return local_eta.strftime("%Y-%m-%d %H:%M:%S")
