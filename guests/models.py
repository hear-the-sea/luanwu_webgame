from __future__ import annotations

from typing import TYPE_CHECKING, Dict

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from core.config import GUEST
from core.fields import WebPImageField

from . import guest_rules as _guest_rules

if TYPE_CHECKING:
    from .managers import GuestManager as GuestManagerType

GENDER_CHOICES = [
    ("male", "男"),
    ("female", "女"),
    ("unknown", "未知"),
]


class GuestRarity(models.TextChoices):
    """稀有度枚举（从低到高排列）"""

    BLACK = "black", "黑"
    GRAY = "gray", "灰"
    GREEN = "green", "绿"
    RED = "red", "红"
    BLUE = "blue", "蓝"
    PURPLE = "purple", "紫"
    ORANGE = "orange", "橙"


class GuestArchetype(models.TextChoices):
    CIVIL = "civil", "文"
    MILITARY = "military", "武"


class GuestStatus(models.TextChoices):
    IDLE = "idle", "空闲"
    VACATION = "vacation", "归闲中"
    WORKING = "working", "打工中"
    DEPLOYED = "deployed", "出征中"
    ARENA = "arena", "竞技中"
    INJURED = "injured", "重伤"


# 成长率配置已移除，改用直接数值成长
# 属性分配逻辑见 guests/growth_engine.py


class GuestTemplate(models.Model):
    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    archetype = models.CharField(max_length=16, choices=GuestArchetype.choices)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices)
    base_attack = models.PositiveIntegerField(default=100)
    base_intellect = models.PositiveIntegerField(default=100)
    base_defense = models.PositiveIntegerField(default=100)
    base_agility = models.PositiveIntegerField(default=80)
    base_luck = models.PositiveIntegerField(default=50)
    base_hp = models.PositiveIntegerField(default=1200)
    avatar = WebPImageField(
        upload_to="guests/",
        max_size=(400, 400),
        blank=True,
        null=True,
        verbose_name="门客头像",
    )
    flavor = models.CharField(max_length=512, blank=True)
    default_gender = models.CharField(max_length=16, choices=GENDER_CHOICES, default="unknown")
    default_morality = models.PositiveIntegerField(default=50)
    initial_skills: models.ManyToManyField["Skill", "Skill"] = models.ManyToManyField(
        "Skill",
        blank=True,
        related_name="template_initials",
    )
    recruitable = models.BooleanField(default=True)
    # 是否为隐士（隐藏在民间的高手，虽为黑色但不可重复招募）
    is_hermit = models.BooleanField(default=False, verbose_name="隐士")
    # 是否为全服唯一门客。唯一门客只能由其专属业务入口创建。
    is_world_unique = models.BooleanField(default=False, verbose_name="全服唯一")
    # 自定义成长点数区间 [min, max]，为空则使用稀有度默认值
    growth_range = models.JSONField(default=list, blank=True, verbose_name="成长点数区间")
    # 自定义属性分配权重 {force: X, intellect: Y, defense: Z, agility: W}
    attribute_weights = models.JSONField(default=dict, blank=True, verbose_name="属性分配权重")

    class Meta:
        verbose_name = "门客模板"
        verbose_name_plural = "门客模板"
        indexes = [
            models.Index(
                fields=["is_world_unique", "recruitable", "rarity"],
                name="guest_tpl_unique_rec_rar_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class RecruitmentPool(models.Model):
    class Tier(models.TextChoices):
        CUNMU = "cunmu", "村募"
        XIANGSHI = "xiangshi", "乡试"
        HUISHI = "huishi", "会试"
        DIANSHI = "dianshi", "殿试"

    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    description = models.TextField(blank=True)
    cost = models.JSONField(default=dict)
    cooldown_seconds = models.PositiveIntegerField(default=0)
    tier = models.CharField(max_length=16, choices=Tier.choices, default=Tier.CUNMU)
    draw_count = models.PositiveIntegerField(default=1)

    class Meta:
        verbose_name = "招募卡池"
        verbose_name_plural = "招募卡池"

    def __str__(self) -> str:
        return self.name


class RecruitmentExtraAttempt(models.Model):
    """
    招募卡增加的每日额外次数。

    每条记录对应一个庄园、一个卡池和一个自然日；跨日后旧记录保留作审计，
    读取时只取当天记录，因此无需定时任务清理或手动重置。
    """

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="recruitment_extra_attempts")
    pool = models.ForeignKey(RecruitmentPool, on_delete=models.CASCADE, related_name="extra_attempts")
    date = models.DateField("额外次数生效日期")
    extra_count = models.PositiveIntegerField("额外招募次数", default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "招募额外次数"
        verbose_name_plural = "招募额外次数"
        unique_together = ("manor", "pool", "date")
        indexes = [
            models.Index(fields=["manor", "date"], name="recruit_extra_manor_date_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.manor} - {self.pool.name} - {self.date} (+{self.extra_count})"


class RecruitmentPoolEntry(models.Model):
    pool = models.ForeignKey(RecruitmentPool, on_delete=models.CASCADE, related_name="entries")
    template = models.ForeignKey(GuestTemplate, on_delete=models.CASCADE, null=True, blank=True)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices, blank=True, null=True)
    archetype = models.CharField(max_length=16, choices=GuestArchetype.choices, blank=True, null=True)
    weight = models.PositiveIntegerField(default=1)

    class Meta:
        verbose_name = "卡池配置"
        verbose_name_plural = "卡池配置"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(template__isnull=False) | models.Q(rarity__isnull=False),
                name="pool_entry_template_or_category",
            )
        ]


class SkillKind(models.TextChoices):
    ACTIVE = "active", "主动"
    PASSIVE = "passive", "被动"


class Skill(models.Model):
    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices, default=GuestRarity.GRAY)
    description = models.TextField(blank=True)
    base_power = models.PositiveIntegerField(default=100)
    # Deprecated legacy field; battle runtime uses luck and passive trigger chance instead.
    base_probability = models.FloatField(default=0.1)
    kind = models.CharField(max_length=16, choices=SkillKind.choices, default=SkillKind.ACTIVE)
    status_effect = models.CharField(max_length=32, blank=True)
    status_probability = models.FloatField(default=0.0)
    status_duration = models.PositiveIntegerField(default=1)
    damage_formula = models.JSONField(default=dict, blank=True)
    passive_config = models.JSONField(default=dict, blank=True)
    required_level = models.PositiveIntegerField(default=0)
    required_force = models.PositiveIntegerField(default=0)
    required_intellect = models.PositiveIntegerField(default=0)
    required_defense = models.PositiveIntegerField(default=0)
    required_agility = models.PositiveIntegerField(default=0)
    targets = models.PositiveIntegerField(default=1)

    class Meta:
        verbose_name = "门客技能"
        verbose_name_plural = "门客技能"

    def __str__(self) -> str:
        return self.name


class SkillBook(models.Model):
    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    skill = models.ForeignKey(Skill, on_delete=models.CASCADE, related_name="books")
    description = models.TextField(blank=True)

    class Meta:
        verbose_name = "技能书"
        verbose_name_plural = "技能书"

    def __str__(self) -> str:
        return self.name


class Guest(models.Model):
    # 使用自定义 Manager 提供便捷查询方法
    from .managers import GuestManager

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="guests")
    template = models.ForeignKey(GuestTemplate, on_delete=models.CASCADE)
    level = models.PositiveIntegerField(default=1)
    experience = models.PositiveIntegerField(default=0)
    attack_bonus = models.IntegerField(default=0)
    defense_bonus = models.IntegerField(default=0)
    custom_name = models.CharField("自定义称号", max_length=64, blank=True)
    avatar_override_key = models.CharField(
        "头像覆盖",
        max_length=32,
        blank=True,
        default="",
        help_text="受控的门客头像覆盖 key，空值表示使用门客模板头像",
    )
    avatar_asset_key = models.CharField(
        "头像资源",
        max_length=255,
        blank=True,
        default="",
        help_text="按文武和性别选择的受控头像资源路径，空值表示使用门客模板头像",
    )
    super_disguise_applied = models.BooleanField("超级易容效果已生效", default=False)
    original_avatar_asset_key = models.CharField(
        "易容前头像资源",
        max_length=255,
        blank=True,
        null=True,
        default=None,
        help_text="NULL 表示尚未易容，空字符串表示原图使用门客模板头像",
    )
    use_original_avatar = models.BooleanField("显示原形象", default=False)

    @property
    def can_switch_avatar(self) -> bool:
        return (
            self.original_avatar_asset_key is not None or self.super_disguise_applied or bool(self.avatar_override_key)
        )

    force = models.PositiveIntegerField("武力", default=80)
    intellect = models.PositiveIntegerField("智力", default=80)
    defense_stat = models.PositiveIntegerField("防御", default=80)
    agility = models.PositiveIntegerField("敏捷", default=80)
    luck = models.PositiveIntegerField("运势", default=50)
    loyalty = models.PositiveIntegerField("忠诚度", default=80)
    loyalty_processed_for_date = models.DateField(
        "忠诚度处理日期",
        null=True,
        blank=True,
        db_index=True,
        help_text="记录最近一次每日忠诚度结算的日期，用于避免重复执行",
    )
    injury_loyalty_processed_at = models.DateTimeField(
        "重伤忠诚度结算时间",
        null=True,
        blank=True,
        db_index=True,
        help_text="记录战斗重伤期间最近一次忠诚度结算边界",
    )
    hp_bonus = models.IntegerField(default=0)
    troop_capacity_bonus = models.IntegerField(default=0)
    current_hp = models.PositiveIntegerField(default=0)
    last_hp_recovery_at = models.DateTimeField(default=timezone.now)
    gear_set_bonus = models.JSONField(default=dict, blank=True)
    attribute_points = models.PositiveIntegerField("属性点", default=0)

    # 招募时的初始属性（含浮动），用于计算升级成长
    initial_force = models.PositiveIntegerField("初始武力", default=0)
    initial_intellect = models.PositiveIntegerField("初始智力", default=0)
    initial_defense = models.PositiveIntegerField("初始防御", default=0)
    initial_agility = models.PositiveIntegerField("初始敏捷", default=0)

    # 玩家手动分配的属性点数
    allocated_force = models.PositiveIntegerField("已分配武力", default=0)
    allocated_intellect = models.PositiveIntegerField("已分配智力", default=0)
    allocated_defense = models.PositiveIntegerField("已分配防御", default=0)
    allocated_agility = models.PositiveIntegerField("已分配敏捷", default=0)

    # 洗髓丹使用次数（每个门客最多使用10次，重生后重置）
    xisuidan_used = models.PositiveIntegerField("洗髓丹已使用次数", default=0)

    # 绿转蓝和蓝转紫共用一次机会，重生和转移归属后保留。
    rarity_pill_used = models.BooleanField("已使用升阶丸子", default=False)

    gender = models.CharField(max_length=16, choices=GENDER_CHOICES, default="unknown")
    morality = models.PositiveIntegerField("品性", default=50)
    status = models.CharField(max_length=16, choices=GuestStatus.choices, default=GuestStatus.IDLE)
    skills: models.ManyToManyField["Skill", "Skill"] = models.ManyToManyField(
        Skill,
        through="GuestSkill",
        blank=True,
    )
    training_target_level = models.PositiveIntegerField(default=0)
    training_complete_at = models.DateTimeField(null=True, blank=True)
    training_remaining_seconds = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects: "GuestManagerType" = GuestManager()

    class Meta:
        verbose_name = "门客"
        verbose_name_plural = "门客"
        indexes = [
            models.Index(fields=["manor", "status"], name="guest_manor_status_idx"),
            models.Index(fields=["manor", "-created_at"], name="guest_manor_created_idx"),
            models.Index(fields=["training_complete_at"], name="guest_training_idx"),
            models.Index(
                fields=["status", "last_hp_recovery_at", "id"],
                name="guest_hp_recovery_scan_idx",
            ),
            models.Index(
                fields=[
                    "status",
                    "last_hp_recovery_at",
                    "current_hp",
                    "level",
                    "defense_stat",
                    "hp_bonus",
                    "template",
                    "id",
                ],
                name="guest_hp_rec_cover_idx",
            ),
            models.Index(
                fields=["status", "injury_loyalty_processed_at", "id"],
                name="guest_injury_loyalty_idx",
            ),
            models.Index(
                fields=["status", "training_complete_at", "level", "id"],
                name="guest_orphan_train_scan_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.display_name} Lv{self.level}"

    @property
    def display_name(self) -> str:
        return self.custom_name or self.template.name

    @property
    def avatar_url(self) -> str:
        from .avatar import resolve_guest_avatar_url

        return resolve_guest_avatar_url(self)

    @property
    def rarity(self) -> str:
        return self.template.rarity

    @property
    def archetype(self) -> str:
        return self.template.archetype

    @property
    def is_idle(self) -> bool:
        return self.status == GuestStatus.IDLE

    @property
    def training_is_paused(self) -> bool:
        return self.training_remaining_seconds is not None

    @property
    def max_hp(self) -> int:
        return _guest_rules.compute_guest_max_hp(self)

    def restore_full_hp(self) -> None:
        from .services.loyalty import apply_injury_loyalty_decay
        from .services.status import (
            GUEST_STATUS_UPDATE_FIELDS,
            prepare_guest_status_transition,
            status_after_injury_recovery,
        )

        update_fields: list[str] = []
        now = timezone.now()
        transition = None
        if apply_injury_loyalty_decay(self, now=now) > 0:
            update_fields.extend(["loyalty", "injury_loyalty_processed_at"])
        if self.status == GuestStatus.INJURED:
            transition = prepare_guest_status_transition(self, status_after_injury_recovery(self), now=now)
        update_fields = (
            _guest_rules.restore_guest_full_hp(
                self,
                injured_status=GuestStatus.INJURED,
                idle_status=GuestStatus.IDLE,
            )
            + update_fields
        )
        if transition and transition.changed:
            update_fields.extend(GUEST_STATUS_UPDATE_FIELDS)
        if self.injury_loyalty_processed_at is not None:
            self.injury_loyalty_processed_at = None
            update_fields.append("injury_loyalty_processed_at")
        self.save(update_fields=list(dict.fromkeys(update_fields)))
        if transition and transition.resumed_training:
            from .services.status import schedule_resumed_guest_training

            schedule_resumed_guest_training(self, source="full_hp_recovery")

    # 成长倍率相关方法已移除，改用直接数值成长
    # 升级时直接增加门客的实际属性值

    def stat_block(self) -> Dict[str, int]:
        return _guest_rules.build_guest_stat_block(self)

    @property
    def troop_capacity(self) -> int:
        return _guest_rules.compute_guest_troop_capacity(self)

    def _initialize_current_hp_if_missing(self) -> None:
        if self._state.adding and int(getattr(self, "current_hp", 0) or 0) <= 0:
            self.current_hp = self.max_hp

    def save(self, *args, **kwargs):
        self._initialize_current_hp_if_missing()
        super().save(*args, **kwargs)


class WorldUniqueGuest(models.Model):
    """全服唯一门客的归属状态。"""

    class Status(models.TextChoices):
        WILD = "wild", "在野"
        SERVING = "serving", "仕官"
        CAPTURED = "captured", "被俘"

    template = models.OneToOneField(
        GuestTemplate,
        on_delete=models.PROTECT,
        related_name="world_unique_state",
        verbose_name="门客模板",
    )
    owner_manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="world_unique_guests",
        verbose_name="当前庄园",
    )
    owner_guest = models.OneToOneField(
        Guest,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="world_unique_state",
        verbose_name="当前门客实例",
    )
    status = models.CharField(
        "状态",
        max_length=16,
        choices=Status.choices,
        default=Status.WILD,
        db_index=True,
    )
    owner_prisoner = models.OneToOneField(
        "gameplay.JailPrisoner",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="world_unique_state",
        verbose_name="当前俘虏记录",
    )
    version = models.PositiveBigIntegerField("状态版本", default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "全服唯一门客状态"
        verbose_name_plural = "全服唯一门客状态"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="wild", owner_manor__isnull=True, owner_guest__isnull=True, owner_prisoner__isnull=True
                    )
                    | models.Q(
                        status="serving",
                        owner_manor__isnull=False,
                        owner_guest__isnull=False,
                        owner_prisoner__isnull=True,
                    )
                    | models.Q(
                        status="captured",
                        owner_manor__isnull=False,
                        owner_guest__isnull=True,
                        owner_prisoner__isnull=False,
                    )
                ),
                name="world_unique_guest_owner_consistency",
            )
        ]

    def __str__(self) -> str:
        return f"{self.template.name} - {self.get_status_display()}"


class GearSlot(models.TextChoices):
    HELMET = "helmet", "头盔"
    ARMOR = "armor", "衣甲"
    WEAPON = "weapon", "武器"
    SHOES = "shoes", "鞋子"
    DEVICE = "device", "器械"
    MOUNT = "mount", "坐骑"
    ORNAMENT = "ornament", "饰品"


class GearTemplate(models.Model):
    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    required_level = models.PositiveIntegerField(default=1)
    base_key = models.SlugField(max_length=64, blank=True, default="")
    base_name = models.CharField(max_length=64, blank=True, default="")
    slot = models.CharField(max_length=16, choices=GearSlot.choices)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices, default=GuestRarity.GRAY)
    set_key = models.CharField(max_length=64, blank=True, default="")
    set_description = models.CharField(max_length=128, blank=True, default="")
    set_bonus = models.JSONField(default=dict, blank=True)
    attack_bonus = models.IntegerField(default=0)
    defense_bonus = models.IntegerField(default=0)
    extra_stats = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "装备模板"
        verbose_name_plural = "装备模板"

    def __str__(self) -> str:
        return self.name


class GearItem(models.Model):
    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="gears")
    template = models.ForeignKey(GearTemplate, on_delete=models.CASCADE)
    guest = models.ForeignKey(Guest, on_delete=models.SET_NULL, null=True, blank=True, related_name="gear_items")
    inventory_backed = models.BooleanField(default=False)
    is_bound = models.BooleanField("绑定", default=False)
    level = models.PositiveIntegerField(default=1)
    acquired_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "装备实例"
        verbose_name_plural = "装备实例"
        indexes = [
            models.Index(fields=["manor", "guest"], name="gearitem_manor_guest_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.template.name} Lv{self.level}"


class RecruitmentRecord(models.Model):
    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="recruit_records")
    pool = models.ForeignKey(RecruitmentPool, on_delete=models.SET_NULL, null=True)
    guest = models.ForeignKey(Guest, on_delete=models.CASCADE)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "招募记录"
        verbose_name_plural = "招募记录"
        ordering = ("-created_at",)


class GuestRecruitment(models.Model):
    """门客招募队列（异步倒计时）"""

    class Source(models.TextChoices):
        PLAYER = "player", "真人玩家"
        VIRTUAL = "virtual", "虚拟玩家"

    class Status(models.TextChoices):
        PENDING = "pending", "招募中"
        COMPLETED = "completed", "已完成"
        FAILED = "failed", "失败"

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="guest_recruitments")
    bot_profile = models.ForeignKey(
        "gameplay.BotProfile",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="virtual_guest_recruitments",
        verbose_name="虚拟玩家档案",
    )
    pool = models.ForeignKey(RecruitmentPool, on_delete=models.SET_NULL, null=True)
    source = models.CharField(
        "招募来源",
        max_length=16,
        choices=Source.choices,
        default=Source.PLAYER,
        db_index=True,
    )
    operation_id = models.CharField("招募操作 ID", max_length=128, unique=True, null=True, blank=True)
    quota_date = models.DateField("虚拟招募配额日期", null=True, blank=True, db_index=True)
    quota_ordinal = models.PositiveSmallIntegerField("虚拟招募日计划序号", null=True, blank=True)
    pool_snapshot = models.JSONField("卡池快照", default=dict, blank=True)
    salary_commitment = models.PositiveIntegerField("新增工资承诺", default=0)
    cost = models.JSONField("招募消耗", default=dict)
    draw_count = models.PositiveIntegerField("候选数量", default=1)
    duration_seconds = models.PositiveIntegerField("招募时长(秒)", default=0)
    seed = models.BigIntegerField("随机种子", default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    started_at = models.DateTimeField("开始时间", auto_now_add=True)
    complete_at = models.DateTimeField("完成时间")
    finished_at = models.DateTimeField("实际完成时间", null=True, blank=True)
    result_count = models.PositiveIntegerField("实际生成候选", default=0)
    error_message = models.CharField("失败原因", max_length=255, blank=True, default="")
    pending_lock_token = models.GeneratedField(
        expression=models.Case(
            models.When(status="pending", then=models.Value(1)),
            default=models.Value(None),
        ),
        output_field=models.SmallIntegerField(null=True),
        db_persist=True,
        editable=False,
        verbose_name="待完成唯一锁列",
    )

    class Meta:
        verbose_name = "门客招募队列"
        verbose_name_plural = "门客招募队列"
        ordering = ("-started_at",)
        indexes = [
            models.Index(fields=["manor", "status", "complete_at"], name="guest_recruit_msc_idx"),
            models.Index(fields=["status", "complete_at"], name="guest_recruit_sc_idx"),
            models.Index(fields=["manor", "status", "started_at", "pool"], name="guest_recr_manor_day_pool_idx"),
            models.Index(fields=["finished_at", "status", "id"], name="guest_recruit_ret_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("manor", "pending_lock_token"),
                name="uniq_pending_guest_recruitment_per_manor",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(source="player")
                        & models.Q(bot_profile__isnull=True)
                        & models.Q(operation_id__isnull=True)
                        & models.Q(quota_date__isnull=True)
                        & models.Q(quota_ordinal__isnull=True)
                    )
                    | (
                        models.Q(source="virtual")
                        & models.Q(bot_profile__isnull=False)
                        & models.Q(operation_id__isnull=False)
                        & ~models.Q(operation_id="")
                        & models.Q(quota_date__isnull=False)
                        & models.Q(quota_ordinal__isnull=False)
                    )
                ),
                name="guest_recruit_source_contract",
            ),
            models.UniqueConstraint(
                fields=("bot_profile", "source", "quota_date", "quota_ordinal"),
                name="uniq_virtual_guest_recruitment_quota_slot",
            ),
        ]

    def __str__(self) -> str:
        pool_name = self.pool.name if self.pool_id and self.pool else "未知卡池"
        return f"{self.manor.user.username} - {pool_name} ({self.status})"

    @property
    def time_remaining(self) -> int:
        """剩余时间（秒）"""
        if self.status != self.Status.PENDING:
            return 0
        delta = self.complete_at - timezone.now()
        return max(0, int(delta.total_seconds()))


class TrainingLog(models.Model):
    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE)
    guest = models.ForeignKey(Guest, on_delete=models.CASCADE)
    delta_level = models.PositiveIntegerField()
    resource_cost = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "培养记录"
        verbose_name_plural = "培养记录"
        ordering = ("-created_at",)


class GuestSkill(models.Model):
    class Source(models.TextChoices):
        TEMPLATE = "template", "模板"
        BOOK = "book", "技能书"
        VIRTUAL = "virtual", "虚拟投影"

    guest = models.ForeignKey(Guest, on_delete=models.CASCADE, related_name="guest_skills")
    skill = models.ForeignKey(Skill, on_delete=models.CASCADE)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.TEMPLATE)
    learned_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "门客技能"
        verbose_name_plural = "门客技能"
        unique_together = ("guest", "skill")

    def clean(self):
        super().clean()
        self._ensure_capacity()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def _ensure_capacity(self):
        if not self.guest_id:
            return
        current = GuestSkill.objects.filter(guest_id=self.guest_id).exclude(pk=self.pk).count()
        if current >= int(GUEST.MAX_SKILL_SLOTS):
            raise ValidationError("技能位已满，无法继续学习新的技能。")


class RecruitmentPity(models.Model):
    """按候选人数累计的玩家招募保底；上线后从零开始。"""

    manor = models.OneToOneField("gameplay.Manor", on_delete=models.CASCADE, related_name="recruitment_pity")
    purple_misses = models.PositiveIntegerField(default=0)
    orange_misses = models.PositiveIntegerField(default=0)


class RecruitmentCandidate(models.Model):
    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="candidates")
    pool = models.ForeignKey(RecruitmentPool, on_delete=models.CASCADE)
    template = models.ForeignKey(GuestTemplate, on_delete=models.CASCADE)
    display_name = models.CharField(max_length=64)
    rarity = models.CharField(max_length=16, choices=GuestRarity.choices)
    archetype = models.CharField(max_length=16, choices=GuestArchetype.choices)
    rarity_revealed = models.BooleanField(default=False, verbose_name="稀有度已显示")
    pity_rarity = models.CharField(
        "保底类型",
        max_length=16,
        blank=True,
        default="",
        choices=[("purple", "紫色及以上"), ("orange", "橙色")],
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "招募候选"
        verbose_name_plural = "招募候选"
        ordering = ("created_at",)
        indexes = [
            models.Index(fields=["created_at", "id"], name="guest_candidate_expiry_idx"),
        ]


class SalaryPayment(models.Model):
    """工资支付记录"""

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="salary_payments")
    guest = models.ForeignKey(Guest, on_delete=models.CASCADE, related_name="salary_payments")
    amount = models.PositiveIntegerField("工资金额")
    paid_at = models.DateTimeField(auto_now_add=True, verbose_name="支付时间")
    for_date = models.DateField("支付日期", help_text="为哪一天支付的工资")

    class Meta:
        verbose_name = "工资支付记录"
        verbose_name_plural = "工资支付记录"
        ordering = ("-paid_at",)
        indexes = [
            models.Index(fields=["guest", "for_date"]),
            models.Index(fields=["manor", "for_date"]),
            models.Index(fields=["for_date"], name="guests_salar_for_date_idx"),
        ]
        unique_together = ("guest", "for_date")

    def __str__(self) -> str:
        return f"{self.guest.display_name} - {self.for_date} - {self.amount}银两"


class GuestDefection(models.Model):
    """门客叛逃记录"""

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="guest_defections")
    guest_id = models.PositiveBigIntegerField("原门客ID", unique=True, null=True, blank=True)
    guest_name = models.CharField(max_length=64, verbose_name="门客名称")
    guest_level = models.PositiveIntegerField("门客等级")
    guest_rarity = models.CharField(max_length=16, choices=GuestRarity.choices, verbose_name="稀有度")
    loyalty_at_defection = models.PositiveIntegerField("叛逃时忠诚度")
    defected_at = models.DateTimeField(auto_now_add=True, verbose_name="叛逃时间")

    class Meta:
        verbose_name = "门客叛逃记录"
        verbose_name_plural = "门客叛逃记录"
        ordering = ("-defected_at",)

    def __str__(self) -> str:
        return f"{self.guest_name} (Lv{self.guest_level}) 叛逃"


def default_custom_guest_weights() -> dict[str, int]:
    return {"force": 500, "intellect": 500, "defense": 500, "agility": 500}


class CustomGuestProgress(models.Model):
    """每个庄园独立保存专属门客养成与一次发卡记录。"""

    manor = models.OneToOneField("gameplay.Manor", on_delete=models.CASCADE, related_name="custom_guest_progress")
    guest = models.OneToOneField(
        Guest, null=True, blank=True, on_delete=models.SET_NULL, related_name="custom_progress"
    )
    card_issued = models.BooleanField(default=False)
    weights = models.JSONField(default=default_custom_guest_weights)
    enhancement_level = models.PositiveSmallIntegerField(default=0)
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    feeding_date = models.DateField(null=True, blank=True)
    feeding_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(enhancement_level__lte=2), name="custom_guest_enhancement_max_two"
            ),
            models.CheckConstraint(condition=models.Q(feeding_count__lte=100), name="custom_guest_daily_feed_max_100"),
        ]
