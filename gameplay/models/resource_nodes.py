"""大地图野外资源点持久状态模型；业务写入须通过 gameplay.services.resource_nodes 完成。"""

from __future__ import annotations

from django.db import models
from django.utils import timezone

POOL_PROGRESS_SCALE = 1_000_000


class ResourceNodeSpawnState(models.Model):
    """全局资源点刷点与隐士冷却单例状态（作为并发刷点行锁锚点）。"""

    singleton_key = models.CharField("单例标识", max_length=32, unique=True, default="default")
    active_human_count = models.PositiveIntegerField("最近统计活跃真人数", default=0)
    last_synced_at = models.DateTimeField("上次刷点巡检时间", null=True, blank=True)
    next_hermit_spawn_after = models.DateTimeField("下次允许刷出隐士点时间", null=True, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "资源点全局刷点状态"
        verbose_name_plural = "资源点全局刷点状态"

    def __str__(self) -> str:
        return f"ResourceNodeSpawnState({self.singleton_key}, active={self.active_human_count})"


class MapResourceNode(models.Model):
    """大地图野外资源点实例。"""

    class Status(models.TextChoices):
        OPEN = "open", "无主"
        OCCUPIED = "occupied", "占领中"
        DEPLETED = "depleted", "已枯竭"
        EXPIRED = "expired", "已过期"

    class NodeKind(models.TextChoices):
        GRAIN = "grain", "粮田"
        SILVER = "silver", "银矿"
        MATERIAL = "material", "矿材"
        FRUIT = "fruit", "果林"
        MIXED = "mixed", "综合"

    template_key = models.CharField("模板标识", max_length=64, db_index=True)
    name = models.CharField("资源点名称", max_length=64)
    description = models.CharField("资源点描述", max_length=255, blank=True, default="")
    tier = models.PositiveSmallIntegerField("等级", default=1, db_index=True)
    node_kind = models.CharField("品类", max_length=16, choices=NodeKind.choices, default=NodeKind.SILVER)
    region = models.CharField("展示大洲", max_length=32, default="east")
    coordinate_x = models.PositiveIntegerField("X坐标", default=1)
    coordinate_y = models.PositiveIntegerField("Y坐标", default=1)
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.OPEN, db_index=True)

    # 创建时固化的 1.0x 基础每小时产出快照（resources / items / item_pools）
    base_hourly_yield = models.JSONField("基础每小时产出快照", default=dict, blank=True)
    # 刷点时固化的固定总储量矿池与当前剩余储量（resources / items 严格守恒）
    initial_pool = models.JSONField("初始总储量矿池", default=dict, blank=True)
    remaining_pool = models.JSONField("当前剩余矿池", default=dict, blank=True)
    pool_units_total = models.PositiveBigIntegerField("矿池总进度刻度", default=POOL_PROGRESS_SCALE)
    pool_units_remaining = models.PositiveBigIntegerField("矿池剩余进度刻度", default=POOL_PROGRESS_SCALE)
    first_clear_reward = models.JSONField("首破驻军赏金", default=dict, blank=True)
    npc_cleared = models.BooleanField("首破赏金已发放", default=False)
    # 敌军来袭时原占领者弃点撤军遗留的 70% 待接收物资
    dropped_loot = models.JSONField("点位遗留物资", default=dict, blank=True)

    has_hermit = models.BooleanField("隐士现踪标记", default=False, db_index=True)
    hermit_resolved = models.BooleanField("隐士奇遇已结算", default=False)
    hermit_ticks_used = models.PositiveSmallIntegerField("已消耗隐士周期判定次数", default=0)

    current_occupation = models.ForeignKey(
        "gameplay.ResourceNodeOccupation",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="currently_held_nodes",
        verbose_name="当前占领记录",
    )
    protection_until = models.DateTimeField("易主保护截止", null=True, blank=True)
    expires_at = models.DateTimeField("点位过期时间", db_index=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        verbose_name = "野外资源点"
        verbose_name_plural = "野外资源点"
        ordering = ["-tier", "-has_hermit", "id"]
        indexes = [
            models.Index(fields=["status", "tier"], name="resnode_status_tier_idx"),
            models.Index(fields=["status", "has_hermit"], name="resnode_status_hermit_idx"),
            models.Index(fields=["status", "expires_at"], name="resnode_status_exp_idx"),
        ]

    def __str__(self) -> str:
        hermit_tag = " [隐士]" if self.has_hermit else ""
        return f"Lv.{self.tier} {self.name}{hermit_tag} ({self.get_status_display()})"

    @property
    def is_protected(self) -> bool:
        return bool(self.protection_until and self.protection_until > timezone.now())

    @property
    def is_active_hermit(self) -> bool:
        return bool(self.has_hermit and not self.hermit_resolved)

    @property
    def remaining_ratio(self) -> float:
        total = max(1, int(self.pool_units_total or POOL_PROGRESS_SCALE))
        remaining = max(0, min(total, int(self.pool_units_remaining)))
        return float(remaining) / float(total)


class ResourceNodeOccupation(models.Model):
    """玩家派往野外资源点的出征、占领与返程全生命周期记录。"""

    class Status(models.TextChoices):
        MARCHING = "marching", "行军中"
        OCCUPYING = "occupying", "占领驻守中"
        RETURNING = "returning", "返程中"
        RETREATED = "retreated", "撤退返程中"
        COMPLETED = "completed", "已归队"
        FAILED = "failed", "出征异常"

    class EndReason(models.TextChoices):
        NONE = "", "进行中"
        NODE_DEPLETED = "node_depleted", "资源点已采空"
        MAX_HOLD_REACHED = "max_hold_reached", "达最长驻守上限"
        FULL_DURATION = "full_duration", "占满自动归队"
        MANUAL_RECALL = "manual_recall", "主动提前召回"
        FLED_UNDER_ATTACK = "fled_under_attack", "弃点撤军"
        DEFEATED = "defeated", "守点战败"
        BATTLE_LOST = "battle_lost", "进攻失利"
        FRIENDLY_TAKEOVER = "friendly_takeover", "友军已占领"
        NODE_UNAVAILABLE = "node_unavailable", "资源点已消失"
        RETREATED_ENROUTE = "retreated_enroute", "途中撤退"
        REINFORCED = "reinforced", "已并入驻军"
        REINFORCEMENT_ABORTED = "reinforcement_aborted", "增援折返"

    node = models.ForeignKey(
        MapResourceNode,
        on_delete=models.CASCADE,
        related_name="occupations",
        verbose_name="目标资源点",
    )
    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="resource_node_occupations",
        verbose_name="所属庄园",
    )
    status = models.CharField("状态", max_length=16, choices=Status.choices, default=Status.MARCHING, db_index=True)
    end_reason = models.CharField("结束原因", max_length=32, choices=EndReason.choices, blank=True, default="")
    is_reinforcement = models.BooleanField("是否为增援队伍", default=False, db_index=True)

    guests = models.ManyToManyField(
        "guests.Guest",
        related_name="resource_node_occupations",
        blank=True,
        verbose_name="出征门客",
    )
    # 出发时固化的满血门客快照与科技快照（每场满状态开战，零门客扣血、零护院损失）
    guest_snapshots = models.JSONField("满血门客战斗快照", default=list, blank=True)
    technology_snapshot = models.JSONField("科技快照", default=dict, blank=True)
    initial_troops = models.JSONField("携带护院配置", default=dict, blank=True)
    troops_released = models.BooleanField("护院已归还", default=False)

    # 时间线
    travel_time = models.PositiveIntegerField("单程行军时间(秒)", default=1800)
    started_at = models.DateTimeField("出发时间", default=timezone.now)
    arrive_at = models.DateTimeField("预计抵达时间", null=True, blank=True)
    occupied_at = models.DateTimeField("开始占领时间", null=True, blank=True)
    last_settled_at = models.DateTimeField("上次计产结算时间", null=True, blank=True)
    last_hermit_tick_at = models.DateTimeField("上次隐士周期判定时间", null=True, blank=True)
    max_hold_until = models.DateTimeField("预计采空或最长占领截止", null=True, blank=True)
    recall_locked_until = models.DateTimeField("立足锁截止时间", null=True, blank=True)
    return_at = models.DateTimeField("预计归队时间", null=True, blank=True)
    completed_at = models.DateTimeField("实际归队时间", null=True, blank=True)

    # 采集速度万分比倍率（如 15600 = 1.56x），占领成立时一次锁定
    effective_multiplier_bp = models.PositiveIntegerField("采集效率万分比", default=10000)
    # 高精度余数与池轮转计数，确保低频稀缺物品零舍入损耗
    yield_remainder = models.JSONField("计产余数状态", default=dict, blank=True)
    # 本次驻守自身累计产出（resources + items）
    accrued_yield = models.JSONField("驻守累计收益", default=dict, blank=True)
    # 抢夺他人获得的 70% 战利品（含弃点遗留物资，被击败时同样可被抢 70%）
    loot_yield = models.JSONField("抢夺战利品收益", default=dict, blank=True)
    # 首破 NPC 赏金（不可被抢夺，归队直接发放）
    protected_bonus = models.JSONField("不可抢首破赏金", default=dict, blank=True)
    # 战败被抢走的收益快照（用于结算邮件明细展示）
    lost_to_robbery = models.JSONField("被抢夺损失明细", default=dict, blank=True)
    # 占满 6 小时隐士奇遇结果快照（用于结算邮件展示）
    hermit_outcome = models.JSONField("隐士奇遇结果", default=dict, blank=True)

    battle_report = models.ForeignKey(
        "battle.BattleReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resource_node_occupations",
        verbose_name="最近关联战报",
    )

    class Meta:
        verbose_name = "资源点出征占领记录"
        verbose_name_plural = "资源点出征占领记录"
        ordering = ["-started_at", "-id"]
        indexes = [
            models.Index(fields=["manor", "status", "-started_at"], name="resocc_manor_status_idx"),
            models.Index(fields=["node", "status", "arrive_at"], name="resocc_node_status_arr_idx"),
            models.Index(fields=["status", "arrive_at"], name="resocc_status_arrive_idx"),
            models.Index(fields=["status", "max_hold_until"], name="resocc_status_hold_idx"),
            models.Index(fields=["status", "return_at"], name="resocc_status_return_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.manor.display_name} -> {self.node.name} ({self.get_status_display()})"

    @property
    def next_state_at(self):
        if self.status == self.Status.MARCHING:
            return self.arrive_at
        if self.status == self.Status.OCCUPYING:
            return self.max_hold_until
        if self.status in {self.Status.RETURNING, self.Status.RETREATED}:
            return self.return_at
        return None

    @property
    def battle_at(self):
        """兼容 TravelTimeline.from_activity 的抵达时刻读取。"""
        return self.arrive_at


class ManorResourceNodeState(models.Model):
    """单庄园资源点日上限与隐士获取冷却状态。"""

    manor = models.OneToOneField(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="resource_node_state",
        verbose_name="庄园",
    )
    stat_date = models.DateField("统计日期", null=True, blank=True)
    daily_occupied_seconds = models.PositiveIntegerField("当日累计有效占领秒数", default=0)
    daily_robbery_count = models.PositiveSmallIntegerField("当日已触发70%掠夺次数", default=0)
    hermit_cooldown_until = models.DateTimeField("个人隐士获取冷却截止", null=True, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "庄园资源点状态"
        verbose_name_plural = "庄园资源点状态"

    def __str__(self) -> str:
        return f"ManorResourceNodeState(manor={self.manor_id}, date={self.stat_date})"
