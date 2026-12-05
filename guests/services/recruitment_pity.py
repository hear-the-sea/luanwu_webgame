"""招募保底的候选选择和计数规则；仅保留紫色保底，持久化由批次事务统一处理。"""

from __future__ import annotations

import random

from core.config import RECRUITMENT

from ..models import GuestRarity, GuestTemplate, RecruitmentPity


def apply_candidate_pity(
    template: GuestTemplate,
    *,
    pity: RecruitmentPity,
    templates_by_rarity: dict[str, list[GuestTemplate]],
    excluded_ids: set[int],
    rng: random.Random,
) -> tuple[GuestTemplate, str]:
    """仅兑现紫色保底；紫池耗尽时保留资格，不越级发放全服唯一橙客。"""
    purple_due = pity.purple_misses >= RECRUITMENT.PURPLE_PITY_LIMIT - 1
    marker = ""

    def available(rarity: str) -> list[GuestTemplate]:
        return [entry for entry in templates_by_rarity.get(rarity, []) if entry.id not in excluded_ids]

    if purple_due:
        if template.rarity in (GuestRarity.PURPLE, GuestRarity.ORANGE):
            marker = GuestRarity.PURPLE
        else:
            options = available(GuestRarity.PURPLE)
            if options:
                template = rng.choice(options)
                marker = GuestRarity.PURPLE

    # 橙色保底已取消，不再累计 orange_misses；保留数据库列以维持迁移向后兼容。
    pity.orange_misses = 0
    if template.rarity in (GuestRarity.PURPLE, GuestRarity.ORANGE):
        pity.purple_misses = 0
    else:
        pity.purple_misses = min(pity.purple_misses + 1, RECRUITMENT.PURPLE_PITY_LIMIT)
    return template, marker
