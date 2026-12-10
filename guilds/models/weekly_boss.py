from __future__ import annotations

from django.conf import settings
from django.db import models

from .base import Guild
from .member import GuildMember


class GuildWeeklyBossCycle(models.Model):
    """帮会周常多阶段讨伐首领自然周周期。"""

    class Status(models.TextChoices):
        ACTIVE = "active", "进行中"
        SETTLED = "settled", "已结算"

    week_key = models.CharField("周标识", max_length=16, unique=True)
    boss_key = models.CharField("首领主题标识", max_length=64)
    boss_name = models.CharField("首领主题名称", max_length=128)
    starts_at = models.DateTimeField("开始时间", db_index=True)
    ends_at = models.DateTimeField("结束时间", db_index=True)
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    settled_at = models.DateTimeField("结算时间", null=True, blank=True)
    rules_snapshot = models.JSONField("规则快照", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "guild_weekly_boss_cycles"
        verbose_name = "帮会周常讨伐周期"
        verbose_name_plural = "帮会周常讨伐周期"
        ordering = ("-starts_at", "-id")

    def __str__(self) -> str:
        return f"{self.week_key} · {self.boss_name}"


class GuildWeeklyBossInstance(models.Model):
    """各帮会在当前周常周期内的三阶段首领进度。"""

    cycle = models.ForeignKey(
        GuildWeeklyBossCycle, on_delete=models.CASCADE, related_name="instances", verbose_name="所属周期"
    )
    guild = models.ForeignKey(
        Guild, on_delete=models.CASCADE, related_name="weekly_boss_instances", verbose_name="所属帮会"
    )
    current_stage = models.PositiveSmallIntegerField("当前阶段", default=1)
    cleared_stages = models.PositiveSmallIntegerField("已击破阶段数", default=0)
    stage_max_hp = models.BigIntegerField("当前阶段总血量", default=0)
    stage_remaining_hp = models.BigIntegerField("当前阶段剩余血量", default=0)
    total_damage_dealt = models.BigIntegerField("帮会累计总伤害", default=0)
    stage_rewarded_flags = models.JSONField("阶段发奖标记", default=dict, blank=True)
    cleared_at = models.DateTimeField("全通关时间", null=True, blank=True)
    final_rank = models.PositiveIntegerField("周竞速排名", null=True, blank=True)
    dividend_settled = models.BooleanField("周分红已结算", default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "guild_weekly_boss_instances"
        verbose_name = "帮会周常首领进度"
        verbose_name_plural = "帮会周常首领进度"
        unique_together = ("cycle", "guild")
        indexes = [
            models.Index(
                fields=["cycle", "-cleared_stages", "cleared_at", "-total_damage_dealt"],
                name="gwbi_race_rank_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.cycle.week_key} - Guild#{self.guild_id} (S{self.current_stage})"


class GuildWeeklyBossAttack(models.Model):
    """帮会成员每日出刀挑战记录。"""

    instance = models.ForeignKey(
        GuildWeeklyBossInstance, on_delete=models.CASCADE, related_name="attacks", verbose_name="讨伐实例"
    )
    member = models.ForeignKey(
        GuildMember, on_delete=models.SET_NULL, null=True, blank=True, related_name="weekly_boss_attacks"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="guild_weekly_boss_attacks",
        verbose_name="玩家",
    )
    manor = models.ForeignKey(
        "gameplay.Manor", on_delete=models.CASCADE, related_name="guild_weekly_boss_attacks", verbose_name="庄园"
    )
    attack_date = models.DateField("出战日期", db_index=True)
    stage_number = models.PositiveSmallIntegerField("攻击阶段")
    guest_ids = models.JSONField("出战门客ID", default=list, blank=True)
    guest_names = models.JSONField("出战门客名称", default=list, blank=True)
    troop_loadout = models.JSONField("派遣护院", default=dict, blank=True)
    troops_lost = models.JSONField("损失护院", default=dict, blank=True)
    damage_dealt = models.BigIntegerField("造成有效伤害", default=0)
    killed_stage = models.BooleanField("是否击破本阶段", default=False)
    contribution_reward = models.PositiveIntegerField("即时帮贡奖励", default=0)
    silver_reward = models.PositiveIntegerField("即时银两奖励", default=0)
    battle_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="guild_weekly_boss_attacks",
        verbose_name="战报",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "guild_weekly_boss_attacks"
        verbose_name = "帮会周常讨伐出刀记录"
        verbose_name_plural = "帮会周常讨伐出刀记录"
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=["instance", "user", "attack_date"], name="gwba_daily_member_idx"),
            models.Index(fields=["instance", "-created_at"], name="gwba_inst_created_idx"),
            models.Index(fields=["user", "attack_date"], name="gwba_user_date_idx"),
        ]

    def __str__(self) -> str:
        return f"GuildBoss#{self.instance_id}-User#{self.user_id}-S{self.stage_number} ({self.damage_dealt})"
