"""每日必做活跃度宝箱领取记录模型。"""

from __future__ import annotations

from django.db import models


class DailyChecklistRewardClaim(models.Model):
    """每庄园、每个自然日、每个活跃度档位的幂等领取记录。"""

    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="daily_checklist_claims",
        verbose_name="庄园",
    )
    stat_date = models.DateField("统计日期")
    milestone_key = models.CharField("活跃度档位", max_length=64)
    activity_points = models.PositiveIntegerField("领取时活跃度", default=0)
    reward_snapshot = models.JSONField("奖励快照", default=dict, blank=True)
    claimed_at = models.DateTimeField("领取时间", auto_now_add=True)

    class Meta:
        verbose_name = "每日必做活跃度领取记录"
        verbose_name_plural = "每日必做活跃度领取记录"
        ordering = ("-stat_date", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("manor", "stat_date", "milestone_key"),
                name="daily_checklist_manor_date_ms_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["manor", "stat_date"],
                name="daily_checklist_manor_date_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"manor:{self.manor_id}@{self.stat_date}:{self.milestone_key}"
