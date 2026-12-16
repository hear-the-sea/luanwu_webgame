"""虚拟玩家监牢俘虏 48 小时（含随机偏差）自动处决服务。"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta

from django.utils import timezone

from core.exceptions import JailError, PrisonerUnavailableError
from gameplay.models import BotProfile, JailPrisoner
from gameplay.services.jail import execute_prisoner

from .config import VirtualPlayerRaidConfig, load_virtual_player_raid_config

logger = logging.getLogger(__name__)


def compute_bot_prisoner_execute_at(
    captured_at: datetime | None = None,
    *,
    config: VirtualPlayerRaidConfig | None = None,
    rng: random.Random | None = None,
) -> datetime:
    """计算虚拟玩家监牢囚徒的自动处决时间（默认 48 小时 + 0~120 分钟随机偏差）。"""
    base_time = captured_at or timezone.now()
    resolved_config = config or load_virtual_player_raid_config()
    resolved_rng = rng or random.Random()
    exec_cfg = resolved_config.prisoner_execution
    jitter_minutes = resolved_rng.randint(exec_cfg.jitter_minutes_min, exec_cfg.jitter_minutes_max)
    return base_time + timedelta(hours=exec_cfg.hold_hours, minutes=jitter_minutes)


def execute_due_virtual_player_prisoners(
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
    config: VirtualPlayerRaidConfig | None = None,
) -> dict[str, int]:
    """扫描并处决到达保留期上限的虚拟玩家在押囚徒，复用原生处决与系统通知链路。"""
    current_time = now or timezone.now()
    resolved_config = config or load_virtual_player_raid_config()
    limit = max(1, int(batch_size or resolved_config.prisoner_execution.batch_size))

    bot_manor_ids = BotProfile.objects.values_list("manor_id", flat=True)
    due_prisoners = list(
        JailPrisoner.objects.select_related("captor", "original_manor", "guest_template")
        .filter(
            status=JailPrisoner.Status.HELD,
            captor_id__in=bot_manor_ids,
            bot_execute_at__isnull=False,
            bot_execute_at__lte=current_time,
        )
        .order_by("bot_execute_at", "pk")[:limit]
    )

    executed = 0
    skipped = 0
    failed = 0
    for prisoner in due_prisoners:
        try:
            execute_prisoner(prisoner.captor, prisoner.pk)
            executed += 1
        except (PrisonerUnavailableError, JailError):
            skipped += 1
        except Exception:
            failed += 1
            logger.warning(
                "Failed to auto-execute virtual player prisoner: prisoner_id=%s captor_id=%s",
                prisoner.pk,
                prisoner.captor_id,
                exc_info=True,
            )

    return {
        "scanned": len(due_prisoners),
        "executed": executed,
        "skipped": skipped,
        "failed": failed,
    }
