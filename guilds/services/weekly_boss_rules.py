"""帮会周常多阶段讨伐规则加载与校验。"""

from __future__ import annotations

import copy
import logging
from functools import lru_cache
from typing import Any

from django.conf import settings

from core.utils.yaml_loader import ensure_list, ensure_mapping, load_yaml_data

logger = logging.getLogger(__name__)
GUILD_WEEKLY_BOSS_RULES_PATH = settings.BASE_DIR / "data" / "guild_weekly_boss.yaml"


def clear_guild_weekly_boss_rules_cache() -> None:
    load_guild_weekly_boss_rules.cache_clear()


@lru_cache(maxsize=1)
def load_guild_weekly_boss_rules() -> dict[str, Any]:
    raw = load_yaml_data(
        GUILD_WEEKLY_BOSS_RULES_PATH,
        logger=logger,
        context="guild weekly boss rules",
        default={},
    )
    root = ensure_mapping(raw, logger=logger, context="guild weekly boss root")
    bosses = ensure_list(root.get("bosses"), logger=logger, context="guild weekly boss.bosses")
    normalized_bosses: list[dict[str, Any]] = []
    for raw_boss in bosses:
        boss_cfg = ensure_mapping(raw_boss, logger=logger, context="guild weekly boss.entry")
        stages = ensure_list(boss_cfg.get("stages"), logger=logger, context="guild weekly boss.stages")
        if len(stages) != 3:
            raise ValueError(f"guild weekly boss {boss_cfg.get('key')!r} must have exactly 3 stages")
        copied = copy.deepcopy(boss_cfg)
        copied["stages"] = sorted(copied["stages"], key=lambda s: int(s["stage"]))
        normalized_bosses.append(copied)

    return {
        "daily_attempts_per_member": max(1, int(root.get("daily_attempts_per_member") or 2)),
        "max_guests_per_attack": max(1, int(root.get("max_guests_per_attack") or 5)),
        "attack_rewards": copy.deepcopy(ensure_mapping(root.get("attack_rewards"), logger=logger, context="attack")),
        "stage_clear_rewards": copy.deepcopy(
            ensure_mapping(root.get("stage_clear_rewards"), logger=logger, context="stage_clear_rewards")
        ),
        "weekly_race_rewards": copy.deepcopy(
            ensure_list(root.get("weekly_race_rewards"), logger=logger, context="weekly_race_rewards")
        ),
        "member_dividend_pools": copy.deepcopy(
            ensure_mapping(root.get("member_dividend_pools"), logger=logger, context="member_dividend_pools")
        ),
        "bosses": normalized_bosses,
    }


def get_boss_stage_config(boss_cfg: dict[str, Any], stage_number: int) -> dict[str, Any]:
    for stage in boss_cfg.get("stages") or []:
        if int(stage.get("stage") or 0) == int(stage_number):
            return stage
    raise ValueError(f"missing stage {stage_number} for boss {boss_cfg.get('key')!r}")
