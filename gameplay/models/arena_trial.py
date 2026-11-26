from __future__ import annotations

from django.db import models


class ArenaTrialCycle(models.Model):
    """单人演武秘境双周周期。"""

    class Status(models.TextChoices):
        ACTIVE = "active", "进行中"
        SETTLED = "settled", "已结算"

    cycle_key = models.CharField("周期标识", max_length=32, unique=True)
    theme_key = models.CharField("主题标识", max_length=40)
    theme_name = models.CharField("主题名称", max_length=64)
    affix_summary = models.CharField("主题说明", max_length=255, blank=True, default="")
    starts_at = models.DateTimeField("开始时间", db_index=True)
    ends_at = models.DateTimeField("结束时间", db_index=True)
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    settled_at = models.DateTimeField("结算时间", null=True, blank=True)
    rules_snapshot = models.JSONField("规则快照", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "演武秘境周期"
        verbose_name_plural = "演武秘境周期"
        ordering = ("-starts_at", "-id")

    def __str__(self) -> str:
        return f"{self.cycle_key} · {self.theme_name}"


class ArenaTrialProgress(models.Model):
    """单人演武秘境个人进度。"""

    cycle = models.ForeignKey(ArenaTrialCycle, on_delete=models.CASCADE, related_name="progresses", verbose_name="周期")
    manor = models.ForeignKey(
        "gameplay.Manor", on_delete=models.CASCADE, related_name="arena_trial_progresses", verbose_name="庄园"
    )
    highest_cleared_floor = models.PositiveSmallIntegerField("最高通关层数", default=0)
    floor_best_rounds = models.JSONField("各层最佳回合数", default=dict, blank=True)
    total_clear_rounds = models.PositiveIntegerField("已通关总回合数", default=0)
    claimed_floors = models.JSONField("已领首通层数", default=list, blank=True)
    best_cleared_at = models.DateTimeField("达成时间", null=True, blank=True)
    final_rank = models.PositiveIntegerField("结算排名", null=True, blank=True)
    ranking_reward_settled = models.BooleanField("排行奖励已发放", default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "演武秘境进度"
        verbose_name_plural = "演武秘境进度"
        unique_together = ("cycle", "manor")
        indexes = [
            models.Index(
                fields=["cycle", "-highest_cleared_floor", "total_clear_rounds", "best_cleared_at"],
                name="arena_trial_rank_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.cycle.cycle_key} - {self.manor_id} (F{self.highest_cleared_floor})"


class ArenaTrialAttempt(models.Model):
    """演武秘境单次闯关记录。"""

    cycle = models.ForeignKey(ArenaTrialCycle, on_delete=models.CASCADE, related_name="attempts", verbose_name="周期")
    manor = models.ForeignKey(
        "gameplay.Manor", on_delete=models.CASCADE, related_name="arena_trial_attempts", verbose_name="庄园"
    )
    floor = models.PositiveSmallIntegerField("挑战层数")
    passed = models.BooleanField("是否通关", default=False)
    teams_payload = models.JSONField("出战队伍快照", default=list, blank=True)
    battle_report_ids = models.JSONField("战报ID列表", default=list, blank=True)
    primary_battle_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="arena_trial_attempts",
        verbose_name="主战报",
    )
    total_rounds = models.PositiveIntegerField("总回合数", default=0)
    reward_summary = models.JSONField("奖励摘要", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "演武秘境挑战记录"
        verbose_name_plural = "演武秘境挑战记录"
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=["cycle", "manor", "-created_at"], name="arena_trial_attempt_hist_idx"),
            models.Index(fields=["cycle", "manor", "floor", "-created_at"], name="arena_trial_floor_latest_idx"),
        ]

    def __str__(self) -> str:
        status = "通关" if self.passed else "未破"
        return f"{self.manor_id} · F{self.floor} ({status})"
