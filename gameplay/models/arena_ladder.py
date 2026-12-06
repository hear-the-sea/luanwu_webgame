from __future__ import annotations

from django.db import models
from django.db.models import Q


class ArenaLadderSeason(models.Model):
    """群雄逐鹿排位赛季（45 天一赛季）。"""

    class Status(models.TextChoices):
        ACTIVE = "active", "进行中"
        SETTLED = "settled", "已结算"

    season_number = models.PositiveIntegerField("赛季编号", unique=True)
    season_key = models.CharField("赛季标识", max_length=32, unique=True)
    starts_at = models.DateTimeField("开始时间", db_index=True)
    ends_at = models.DateTimeField("结束时间", db_index=True)
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    settled_at = models.DateTimeField("结算时间", null=True, blank=True)
    rules_snapshot = models.JSONField("规则快照", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "群雄逐鹿赛季"
        verbose_name_plural = "群雄逐鹿赛季"
        ordering = ("-season_number", "-id")

    def __str__(self) -> str:
        return f"第 {self.season_number} 赛季 ({self.season_key})"


class ArenaLadderParticipant(models.Model):
    """玩家或虚拟玩家在单个排位赛季中的积分与每日进度档案。"""

    season = models.ForeignKey(
        ArenaLadderSeason,
        on_delete=models.CASCADE,
        related_name="participants",
        verbose_name="赛季",
    )
    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="arena_ladder_participants",
        verbose_name="庄园",
    )
    score = models.IntegerField("当前积分", default=0, db_index=True)
    peak_score = models.IntegerField("赛季最高积分", default=0)
    tier_key = models.CharField("当前段位", max_length=16, default="youxia", db_index=True)
    peak_tier_key = models.CharField("赛季最高段位", max_length=16, default="youxia")
    is_virtual = models.BooleanField("虚拟玩家", default=False, db_index=True)

    matches_played = models.PositiveIntegerField("本季总场次", default=0)
    wins = models.PositiveIntegerField("本季胜场", default=0)
    losses = models.PositiveIntegerField("本季负场", default=0)
    win_streak = models.PositiveSmallIntegerField("当前进攻连胜", default=0)
    promotion_shield_remaining = models.PositiveSmallIntegerField("晋级不降段保护场次", default=0)

    daily_date = models.DateField("当日计数日期", null=True, blank=True, db_index=True)
    daily_challenges_used = models.PositiveSmallIntegerField("当日已挑战次数", default=0)
    daily_wins = models.PositiveSmallIntegerField("当日进攻胜场", default=0)
    daily_extra_buys = models.PositiveSmallIntegerField("当日已补买次数", default=0)
    daily_refreshes_used = models.PositiveSmallIntegerField("当日已刷新次数", default=0)
    daily_defense_score_loss = models.PositiveSmallIntegerField("当日被动防守扣分", default=0)
    daily_defense_score_gain = models.PositiveSmallIntegerField("当日防守加分", default=0)
    daily_defense_coins = models.PositiveSmallIntegerField("当日防守角斗币", default=0)

    last_defeated_at = models.DateTimeField("最近被击败时间", null=True, blank=True, db_index=True)
    candidate_manor_ids = models.JSONField("当前候选对手庄园ID", default=list, blank=True)
    final_rank = models.PositiveIntegerField("赛季结算排名", null=True, blank=True)
    season_reward_settled = models.BooleanField("赛季奖励已发放", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "群雄逐鹿参赛档案"
        verbose_name_plural = "群雄逐鹿参赛档案"
        unique_together = ("season", "manor")
        indexes = [
            models.Index(
                fields=["season", "-score", "-peak_score", "id"],
                name="arena_ladder_rank_idx",
            ),
            models.Index(
                fields=["season", "is_virtual", "-score"],
                name="arena_ladder_virtual_idx",
            ),
            models.Index(
                fields=["season", "daily_date", "daily_wins"],
                name="arena_ladder_daily_wins_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.season_key} - manor:{self.manor_id} ({self.tier_key}/{self.score})"


class ArenaLadderLineupSlot(models.Model):
    """玩家跨赛季持久化的进攻/防守双队门客快照槽位；门客失去（物理删除）后 guest 自动置空失效。"""

    class Side(models.TextChoices):
        ATTACK = "attack", "进攻阵容"
        DEFENSE = "defense", "防守阵容"

    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="arena_ladder_lineup_slots",
        verbose_name="庄园",
    )
    side = models.CharField("阵营方向", max_length=16, choices=Side.choices)
    team_no = models.PositiveSmallIntegerField("队号")  # 1 or 2
    slot_order = models.PositiveSmallIntegerField("队内顺位", default=0)
    guest = models.ForeignKey(
        "guests.Guest",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="arena_ladder_slots",
        verbose_name="关联门客",
    )
    original_guest_id = models.PositiveBigIntegerField("原始门客ID", default=0)
    snapshot = models.JSONField("门客属性快照", default=dict)
    power = models.PositiveIntegerField("快照战力", default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "群雄逐鹿阵容槽位"
        verbose_name_plural = "群雄逐鹿阵容槽位"
        ordering = ("side", "team_no", "slot_order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["manor", "side", "team_no", "slot_order"],
                name="arena_ladder_slot_uniq",
            ),
            models.CheckConstraint(
                condition=Q(team_no__in=[1, 2]),
                name="arena_ladder_slot_team_no_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["manor", "side", "team_no", "slot_order"],
                name="arena_ladder_lineup_lookup_idx",
            ),
        ]

    @property
    def is_valid(self) -> bool:
        return self.guest_id is not None and bool(self.snapshot)

    def __str__(self) -> str:
        return f"manor:{self.manor_id} {self.side} T{self.team_no}#{self.slot_order}"


class ArenaLadderMatch(models.Model):
    """群雄逐鹿单次挑战/复仇对战记录（含最多三小局车轮战报）。"""

    season = models.ForeignKey(
        ArenaLadderSeason,
        on_delete=models.CASCADE,
        related_name="matches",
        verbose_name="赛季",
    )
    attacker_manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="arena_ladder_attack_matches",
        verbose_name="进攻庄园",
    )
    defender_manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="arena_ladder_defense_matches",
        verbose_name="防守庄园",
    )
    action_token = models.UUIDField("幂等操作凭证", null=True, blank=True, unique=True)
    is_revenge = models.BooleanField("是否复仇战", default=False)
    revenge_of = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="revenge_match",
        verbose_name="复仇来源对战",
    )
    attacker_won = models.BooleanField("攻方是否获胜", default=False)
    attacker_tier_before = models.CharField("攻方战前段位", max_length=16, default="youxia")
    defender_tier_before = models.CharField("守方战前段位", max_length=16, default="youxia")
    effective_guest_cap = models.PositiveSmallIntegerField("本场总人数上限", default=5)
    effective_team_cap = models.PositiveSmallIntegerField("本场单队人数上限", default=3)
    attacker_score_before = models.IntegerField("攻方战前积分", default=1000)
    attacker_score_after = models.IntegerField("攻方战后积分", default=1000)
    attacker_score_delta = models.IntegerField("攻方积分变动", default=0)
    defender_score_before = models.IntegerField("守方战前积分", default=1000)
    defender_score_after = models.IntegerField("守方战后积分", default=1000)
    defender_score_delta = models.IntegerField("守方积分变动", default=0)
    defender_coins_gained = models.PositiveSmallIntegerField("守方防守角斗币", default=0)
    bouts_summary = models.JSONField("分场战况摘要", default=list, blank=True)
    bout_1_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ladder_bout1_matches",
        verbose_name="第一战战报",
    )
    bout_2_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ladder_bout2_matches",
        verbose_name="第二战战报",
    )
    bout_3_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ladder_bout3_matches",
        verbose_name="第三战战报",
    )
    created_at = models.DateTimeField("对战时间", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "群雄逐鹿对战记录"
        verbose_name_plural = "群雄逐鹿对战记录"
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=["season", "attacker_manor", "-created_at"], name="arena_ladder_atk_hist_idx"),
            models.Index(fields=["season", "defender_manor", "-created_at"], name="arena_ladder_def_hist_idx"),
            models.Index(
                fields=["season", "attacker_manor", "defender_manor", "-created_at"],
                name="arena_ladder_pair_day_idx",
            ),
        ]

    def __str__(self) -> str:
        outcome = "胜" if self.attacker_won else "负"
        return f"manor:{self.attacker_manor_id} vs manor:{self.defender_manor_id} ({outcome})"


class ArenaLadderDailySettlement(models.Model):
    """每日 0 点段位奖励结算批次表（持久化防漏发/防重发）。"""

    class Status(models.TextChoices):
        PENDING = "pending", "结算中"
        SETTLED = "settled", "已结算"

    season = models.ForeignKey(
        ArenaLadderSeason,
        on_delete=models.CASCADE,
        related_name="daily_settlements",
        verbose_name="赛季",
    )
    settlement_date = models.DateField("结算自然日", unique=True)
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    rewarded_count = models.PositiveIntegerField("已发奖人数", default=0)
    settled_at = models.DateTimeField("完成时间", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "群雄逐鹿日结批次"
        verbose_name_plural = "群雄逐鹿日结批次"
        ordering = ("-settlement_date", "-id")

    def __str__(self) -> str:
        return f"{self.settlement_date} ({self.status})"


class ArenaLadderDailyRewardLog(models.Model):
    """每日 0 点段位奖励个人幂等投递日志。"""

    settlement = models.ForeignKey(
        ArenaLadderDailySettlement,
        on_delete=models.CASCADE,
        related_name="reward_logs",
        verbose_name="日结批次",
    )
    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="arena_ladder_daily_rewards",
        verbose_name="庄园",
    )
    tier_key = models.CharField("发奖段位", max_length=16)
    wins_count = models.PositiveSmallIntegerField("当日胜场", default=0)
    arena_coins = models.PositiveIntegerField("发放角斗币", default=0)
    silver = models.PositiveIntegerField("发放银两", default=0)
    items = models.JSONField("发放道具明细", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "群雄逐鹿日结发奖记录"
        verbose_name_plural = "群雄逐鹿日结发奖记录"
        unique_together = ("settlement", "manor")

    def __str__(self) -> str:
        return f"{self.settlement.settlement_date} - manor:{self.manor_id} ({self.tier_key})"
