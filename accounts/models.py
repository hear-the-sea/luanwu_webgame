from __future__ import annotations

from datetime import datetime

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone

from .anti_alt.email_policy import canonicalize_email
from .email_providers import EMAIL_PROVIDER_CHOICES


class User(AbstractUser):
    """Custom user for future gameplay/运营字段扩展。"""

    class BanStatus(models.TextChoices):
        NONE = "none", "正常"
        TEMPORARY = "temporary", "临时封禁"
        PERMANENT = "permanent", "永久封禁"

    email = models.EmailField("email address", unique=True, null=True, blank=True)  # type: ignore[assignment]
    canonical_email = models.CharField(
        "归一化邮箱",
        max_length=254,
        blank=True,
        default="",
        db_default="",
        db_index=True,
    )
    email_verified = models.BooleanField("邮箱已验证", default=True, db_default=True, db_index=True)
    email_verification_last_provider = models.CharField(
        "最近验证邮件供应商",
        max_length=32,
        choices=EMAIL_PROVIDER_CHOICES,
        blank=True,
        default="",
        db_default="",
    )
    title = models.CharField("头衔", max_length=64, blank=True)
    ban_status = models.CharField(
        "封禁状态",
        max_length=16,
        choices=BanStatus.choices,
        default=BanStatus.NONE,
        db_default=BanStatus.NONE,
        db_index=True,
    )
    banned_until = models.DateTimeField("封禁截止时间", null=True, blank=True, db_index=True)
    ban_reason = models.CharField("封禁原因", max_length=255, blank=True, default="", db_default="")
    anti_alt_exempt = models.BooleanField(
        "防小号豁免白名单",
        default=False,
        db_default=False,
        db_index=True,
        help_text="勾选后该账号不会被防小号系统自动封禁（管理员恢复误封账号时建议保持勾选）。",
    )
    anti_alt_warning_count = models.PositiveSmallIntegerField("防小号警告次数", default=0, db_default=0)
    anti_alt_last_warned_at = models.DateTimeField("最近防小号警告时间", null=True, blank=True)
    anti_alt_pending_notice = models.CharField(
        "待确认风控提示",
        max_length=500,
        blank=True,
        default="",
        db_default="",
    )

    class Meta:
        verbose_name = "用户"
        verbose_name_plural = "用户"

    def __str__(self) -> str:
        return self.get_full_name() or self.username

    def is_currently_banned(self, *, now: datetime | None = None) -> bool:
        if self.ban_status == self.BanStatus.PERMANENT:
            return True
        if self.ban_status == self.BanStatus.TEMPORARY:
            if self.banned_until is None:
                return True
            current = timezone.now() if now is None else now
            return self.banned_until > current
        return False

    def has_expired_temporary_ban(self, *, now: datetime | None = None) -> bool:
        if self.ban_status != self.BanStatus.TEMPORARY or self.banned_until is None:
            return False
        current = timezone.now() if now is None else now
        return self.banned_until <= current

    def save(self, *args, **kwargs) -> None:
        normalized_email = (self.email or "").strip().lower()
        self.email = normalized_email or None
        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            self.canonical_email = canonicalize_email(self.email)
        else:
            update_field_set = set(update_fields)
            if "email" in update_field_set:
                self.canonical_email = canonicalize_email(self.email)
                update_field_set.add("canonical_email")
                kwargs["update_fields"] = list(update_field_set)
        super().save(*args, **kwargs)


class UserActiveSession(models.Model):
    """Authoritative single-session record per user."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="active_session")
    session_key = models.CharField(max_length=40, unique=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "用户活跃会话"
        verbose_name_plural = "用户活跃会话"

    def __str__(self) -> str:
        return f"{self.user_id}:{self.session_key[:8]}"


class EmailSendQuota(models.Model):
    """Monthly registration-email send budget."""

    month = models.DateField("月份", unique=True, db_index=True)
    sent_count = models.PositiveIntegerField("已预占发信数", default=0)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "月度邮件额度"
        verbose_name_plural = "月度邮件额度"
        ordering = ("-month",)

    def __str__(self) -> str:
        return f"{self.month}:{self.sent_count}"


class EmailProviderDailyQuota(models.Model):
    """Per-provider daily verification-email reservation budget."""

    provider = models.CharField("邮件供应商", max_length=32, choices=EMAIL_PROVIDER_CHOICES)
    day = models.DateField("日期", db_index=True)
    sent_count = models.PositiveIntegerField("已预占发信数", default=0)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "供应商每日邮件额度"
        verbose_name_plural = "供应商每日邮件额度"
        ordering = ("-day", "provider")
        constraints = (
            models.UniqueConstraint(
                fields=("provider", "day"),
                name="accounts_email_provider_daily_quota_unique",
            ),
        )

    def __str__(self) -> str:
        return f"{self.provider}:{self.day}:{self.sent_count}"


class EmailVerificationDelivery(models.Model):
    """Durable outbox record for one account transactional email delivery attempt."""

    class Purpose(models.TextChoices):
        EMAIL_VERIFICATION = "email_verification", "注册邮箱验证"
        PASSWORD_RESET = "password_reset", "邮箱修改密码"

    class Status(models.TextChoices):
        PENDING = "pending", "待发送"
        PROCESSING = "processing", "发送中"
        RETRY = "retry", "等待重试"
        SENT = "sent", "已发送"
        UNKNOWN = "unknown", "结果未知"
        FAILED = "failed", "发送失败"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="email_verification_deliveries",
        verbose_name="用户",
    )
    purpose = models.CharField(
        "邮件用途",
        max_length=32,
        choices=Purpose.choices,
        default=Purpose.EMAIL_VERIFICATION,
        db_default=Purpose.EMAIL_VERIFICATION,
        db_index=True,
    )
    provider = models.CharField("当前邮件供应商", max_length=32, choices=EMAIL_PROVIDER_CHOICES)
    verification_url = models.TextField("验证链接")
    quota_month = models.DateField("额度月份", db_index=True)
    quota_day = models.DateField("额度日期", db_index=True)
    status = models.CharField(
        "状态",
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField("发送尝试次数", default=0)
    fallback_used = models.BooleanField("是否已使用备用供应商", default=False)
    next_attempt_at = models.DateTimeField("下次尝试时间", null=True, blank=True, db_index=True)
    lease_until = models.DateTimeField("处理租约到期时间", null=True, blank=True, db_index=True)
    last_attempt_at = models.DateTimeField("最近尝试时间", null=True, blank=True)
    sent_at = models.DateTimeField("发送时间", null=True, blank=True)
    last_error_code = models.CharField("最近错误类型", max_length=64, blank=True)
    last_error = models.TextField("最近错误", blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "邮箱验证邮件投递"
        verbose_name_plural = "邮箱验证邮件投递"
        ordering = ("created_at",)
        indexes = (
            models.Index(fields=("status", "next_attempt_at"), name="acct_email_del_due_idx"),
            models.Index(fields=("status", "lease_until"), name="acct_email_del_lease_idx"),
            models.Index(fields=("status", "created_at"), name="acct_email_del_status_cr_idx"),
            models.Index(fields=("user", "created_at"), name="acct_email_del_user_idx"),
        )

    def __str__(self) -> str:
        return f"{self.user_id}:{self.provider}:{self.get_status_display()}"


class UserAccessSignal(models.Model):
    """Aggregated unique (user, ip, device, fingerprint) telemetry record for low write amplification."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="access_signals",
        verbose_name="用户",
    )
    ip_address = models.CharField("客户端 IP", max_length=45, default="", blank=True)
    ip_prefix = models.CharField("IP 网段前缀", max_length=45, default="", blank=True)
    device_token_hash = models.CharField("持久设备标识哈希", max_length=64, default="", blank=True)
    local_token_hash = models.CharField("本地存储标识哈希", max_length=64, default="", blank=True)
    exact_fp_hash = models.CharField("精确浏览器指纹哈希", max_length=64, default="", blank=True)
    stable_fp_hash = models.CharField("跨浏览器稳定指纹哈希", max_length=64, default="", blank=True)
    is_mobile = models.BooleanField("移动端设备", default=False, db_default=False)
    user_agent_family = models.CharField("客户端 UA 摘要", max_length=128, default="", blank=True)
    last_event_type = models.CharField("最近事件类型", max_length=24, default="", blank=True)
    hit_count = models.PositiveIntegerField("命中次数", default=1)
    first_seen_at = models.DateTimeField("首次出现时间", default=timezone.now)
    last_seen_at = models.DateTimeField("最近出现时间", default=timezone.now)

    class Meta:
        verbose_name = "用户设备访问画像"
        verbose_name_plural = "用户设备访问画像"
        constraints = (
            models.UniqueConstraint(
                fields=("user", "ip_address", "device_token_hash", "stable_fp_hash"),
                name="acct_user_access_signal_uniq",
            ),
        )
        indexes = (
            models.Index(fields=("device_token_hash", "last_seen_at"), name="acct_sig_dev_seen_idx"),
            models.Index(fields=("local_token_hash", "last_seen_at"), name="acct_sig_loc_seen_idx"),
            models.Index(fields=("ip_address", "last_seen_at"), name="acct_sig_ip_seen_idx"),
            models.Index(fields=("exact_fp_hash", "last_seen_at"), name="acct_sig_efp_seen_idx"),
            models.Index(fields=("stable_fp_hash", "last_seen_at"), name="acct_sig_sfp_seen_idx"),
            models.Index(fields=("user", "last_seen_at"), name="acct_sig_usr_seen_idx"),
            models.Index(fields=("last_seen_at", "user"), name="acct_sig_seen_usr_idx"),
        )

    def __str__(self) -> str:
        return f"User#{self.user_id}@{self.ip_address or '-'}"


class UserAccessEvent(models.Model):
    """Rolling security telemetry events (register/login/fingerprint/throttled active slices)."""

    class EventType(models.TextChoices):
        REGISTER = "register", "注册"
        VERIFY_EMAIL = "verify_email", "邮箱验证"
        LOGIN = "login", "登录"
        FP_REPORT = "fp_report", "指纹上报"
        ACTIVE_SLICE = "active_slice", "活跃切片"
        FOCUS_SWITCH = "focus_switch", "窗口切换"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="access_events",
        verbose_name="用户",
    )
    event_type = models.CharField("事件类型", max_length=24, choices=EventType.choices, db_index=True)
    ip_address = models.CharField("客户端 IP", max_length=45, default="", blank=True)
    ip_prefix = models.CharField("IP 网段前缀", max_length=45, default="", blank=True)
    device_token_hash = models.CharField("持久设备标识哈希", max_length=64, default="", blank=True)
    local_token_hash = models.CharField("本地存储标识哈希", max_length=64, default="", blank=True)
    exact_fp_hash = models.CharField("精确浏览器指纹哈希", max_length=64, default="", blank=True)
    stable_fp_hash = models.CharField("跨浏览器稳定指纹哈希", max_length=64, default="", blank=True)
    is_mobile = models.BooleanField("移动端设备", default=False, db_default=False)
    has_device_cookie = models.BooleanField("携带既有设备Cookie", default=False, db_default=False)
    user_agent = models.CharField("User-Agent", max_length=255, default="", blank=True)
    created_at = models.DateTimeField("发生时间", default=timezone.now)

    class Meta:
        verbose_name = "用户访问风控流水"
        verbose_name_plural = "用户访问风控流水"
        ordering = ("-created_at", "-id")
        indexes = (
            models.Index(fields=("user", "created_at"), name="acct_evt_user_cr_idx"),
            models.Index(fields=("ip_address", "created_at"), name="acct_evt_ip_cr_idx"),
            models.Index(fields=("device_token_hash", "created_at"), name="acct_evt_dev_cr_idx"),
            models.Index(fields=("exact_fp_hash", "created_at"), name="acct_evt_efp_cr_idx"),
            models.Index(fields=("stable_fp_hash", "created_at"), name="acct_evt_sfp_cr_idx"),
            models.Index(fields=("created_at",), name="acct_evt_cr_idx"),
        )

    def __str__(self) -> str:
        return f"User#{self.user_id}:{self.event_type}@{self.ip_address or '-'}"


class AltDetectionCluster(models.Model):
    """Detected multi-account cluster with explainable evidence chain and enforcement outcome."""

    class EvidenceLevel(models.TextChoices):
        L1_HARD = "L1_HARD", "L1 强铁证"
        L2_HIGH = "L2_HIGH", "L2 高置信"
        L3_WATCH = "L3_WATCH", "L3 观察级"

    class Status(models.TextChoices):
        DETECTED = "detected", "仅监控观察"
        WARNED_FIRST_OFFENSE = "warned_first_offense", "首次自动处置（封超额小号+警告大号）"
        ENFORCED_REPEAT = "enforced_repeat", "再犯自动处置（封超额小号+大号封3天）"
        RESTORED_EXEMPT = "restored_exempt", "已人工恢复并豁免"

    cluster_key = models.CharField("团伙指纹键", max_length=64, db_index=True)
    status = models.CharField(
        "处置状态",
        max_length=32,
        choices=Status.choices,
        default=Status.DETECTED,
        db_index=True,
    )
    evidence_level = models.CharField(
        "证据等级",
        max_length=16,
        choices=EvidenceLevel.choices,
        default=EvidenceLevel.L3_WATCH,
        db_index=True,
    )
    confidence_score = models.PositiveSmallIntegerField("置信度评分", default=0)
    primary_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="primary_alt_clusters",
        verbose_name="判定大号",
    )
    member_user_ids = models.JSONField("团伙活跃账号 ID 列表", default=list, blank=True)
    kept_user_ids = models.JSONField("保留合规账号 ID 列表", default=list, blank=True)
    banned_alt_user_ids = models.JSONField("本次封禁小号 ID 列表", default=list, blank=True)
    evidence_summary = models.JSONField("证据链摘要", default=dict, blank=True)
    detected_at = models.DateTimeField("检出时间", default=timezone.now)
    enforced_at = models.DateTimeField("自动处罚时间", null=True, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "防小号检出团伙"
        verbose_name_plural = "防小号检出团伙"
        ordering = ("-detected_at", "-id")
        indexes = (
            models.Index(fields=("status", "detected_at"), name="acct_alt_stat_det_idx"),
            models.Index(fields=("status", "updated_at"), name="acct_alt_stat_upd_idx"),
        )

    def __str__(self) -> str:
        return f"Cluster#{self.pk}({self.evidence_level}/{self.confidence_score}分/{self.get_status_display()})"


class AccountSanction(models.Model):
    """Durable audit log for automated/manual account bans, warnings, and admin restorations."""

    class ActionType(models.TextChoices):
        WARNING = "warning", "首次违规警告（保留大号）"
        ALT_BAN = "alt_ban", "超额小号封禁"
        MAIN_TEMP_BAN = "main_temp_ban", "再犯大号临时封禁"
        MANUAL_BAN = "manual_ban", "管理员手动封禁"

    class Status(models.TextChoices):
        ACTIVE = "active", "生效中"
        EXPIRED = "expired", "已到期解封"
        RESTORED = "restored", "管理员已恢复"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="sanctions",
        verbose_name="受处罚用户",
    )
    cluster = models.ForeignKey(
        AltDetectionCluster,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sanctions",
        verbose_name="关联检出团伙",
    )
    action_type = models.CharField("处罚类型", max_length=24, choices=ActionType.choices, db_index=True)
    status = models.CharField(
        "状态",
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    reason = models.CharField("处罚原因", max_length=255)
    evidence_snapshot = models.JSONField("证据快照", default=dict, blank=True)
    starts_at = models.DateTimeField("生效时间", default=timezone.now)
    expires_at = models.DateTimeField("截止时间（永久为留空）", null=True, blank=True, db_index=True)
    is_auto = models.BooleanField("自动处罚", default=True, db_default=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_sanctions",
        verbose_name="执行管理员",
    )
    restored_at = models.DateTimeField("恢复时间", null=True, blank=True)
    restored_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="restored_sanctions",
        verbose_name="恢复管理员",
    )
    restore_note = models.CharField("恢复备注", max_length=255, blank=True, default="", db_default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        verbose_name = "账号处罚与恢复记录"
        verbose_name_plural = "账号处罚与恢复记录"
        ordering = ("-created_at", "-id")
        indexes = (
            models.Index(fields=("user", "status"), name="acct_sanc_usr_stat_idx"),
            models.Index(fields=("status", "expires_at"), name="acct_sanc_stat_exp_idx"),
        )

    def __str__(self) -> str:
        return f"User#{self.user_id}:{self.get_action_type_display()}({self.get_status_display()})"


class AntiAltSoftRestriction(models.Model):
    """Temporary pairwise economic soft-isolation restriction (no account ban)."""

    class RestrictionType(models.TextChoices):
        MARKET_BAND_LOCK = "MARKET_BAND_LOCK", "集市异常偏离交易锁定"
        RAID_LOOT_LOCK = "RAID_LOOT_LOCK", "踢馆战利品收益锁定"
        GUILD_TRANSFER_LOCK = "GUILD_TRANSFER_LOCK", "帮会资源转移锁定"

    class Status(models.TextChoices):
        ACTIVE = "active", "生效中"
        EXPIRED = "expired", "已到期"
        REVOKED = "revoked", "已撤销"

    cluster_key = models.CharField("团伙指纹键", max_length=64, blank=True, default="", db_default="", db_index=True)
    user_a = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="anti_alt_restrictions_as_a",
        verbose_name="关联用户A",
    )
    user_b = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="anti_alt_restrictions_as_b",
        verbose_name="关联用户B",
    )
    restriction_type = models.CharField(
        "限制类型",
        max_length=32,
        choices=RestrictionType.choices,
        db_index=True,
    )
    rule_version = models.CharField("规则版本", max_length=32, blank=True, default="", db_default="")
    reason = models.CharField("限制原因", max_length=255, blank=True, default="", db_default="")
    status = models.CharField(
        "状态",
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_default=Status.ACTIVE,
        db_index=True,
    )
    expires_at = models.DateTimeField("到期时间", db_index=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "防小号软隔离限制"
        verbose_name_plural = "防小号软隔离限制"
        ordering = ("-created_at", "-id")
        indexes = (
            models.Index(
                fields=("user_a", "user_b", "restriction_type", "status"),
                name="acct_soft_pair_type_stat_idx",
            ),
            models.Index(fields=("status", "expires_at"), name="acct_soft_stat_exp_idx"),
        )

    def save(self, *args, **kwargs) -> None:
        if self.user_a_id and self.user_b_id:
            if int(self.user_a_id) == int(self.user_b_id):
                raise ValueError("AntiAltSoftRestriction requires two distinct users")
            if int(self.user_a_id) > int(self.user_b_id):
                self.user_a_id, self.user_b_id = self.user_b_id, self.user_a_id
                update_fields = kwargs.get("update_fields")
                if update_fields is not None:
                    uf = set(update_fields)
                    if uf & {"user_a", "user_a_id", "user_b", "user_b_id"}:
                        if uf & {"user_a", "user_b"}:
                            uf.update(("user_a", "user_b"))
                        if uf & {"user_a_id", "user_b_id"}:
                            uf.update(("user_a_id", "user_b_id"))
                        kwargs["update_fields"] = list(uf)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Pair({self.user_a_id},{self.user_b_id}):" f"{self.restriction_type}({self.get_status_display()})"


class AntiAltExemptGroup(models.Model):
    """Pairwise relationship-scoped exemption group (exempts links within group only)."""

    label = models.CharField("豁免组名称", max_length=128, blank=True, default="", db_default="")
    source_cluster_key = models.CharField(
        "来源团伙键",
        max_length=64,
        blank=True,
        default="",
        db_default="",
        db_index=True,
    )
    is_active = models.BooleanField("生效中", default=True, db_default=True, db_index=True)
    note = models.CharField("备注", max_length=500, blank=True, default="", db_default="")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_alt_exempt_groups",
        verbose_name="创建管理员",
    )
    expires_at = models.DateTimeField("过期时间（留空长期有效）", null=True, blank=True, db_index=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "防小号关系豁免组"
        verbose_name_plural = "防小号关系豁免组"
        ordering = ("-created_at", "-id")
        indexes = (models.Index(fields=("is_active", "expires_at"), name="acct_exgrp_act_exp_idx"),)

    def __str__(self) -> str:
        return f"ExemptGroup#{self.pk}({self.label or self.source_cluster_key or 'unnamed'})"


class AntiAltExemptGroupMember(models.Model):
    """Member row belonging to a relationship-scoped anti-alt exemption group."""

    group = models.ForeignKey(
        AntiAltExemptGroup,
        on_delete=models.CASCADE,
        related_name="members",
        verbose_name="豁免组",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="alt_exempt_group_memberships",
        verbose_name="成员用户",
        db_index=True,
    )
    created_at = models.DateTimeField("加入时间", auto_now_add=True)

    class Meta:
        verbose_name = "防小号关系豁免组成员"
        verbose_name_plural = "防小号关系豁免组成员"
        constraints = (
            models.UniqueConstraint(
                fields=("group", "user"),
                name="uniq_alt_exempt_group_member",
            ),
        )
        indexes = (models.Index(fields=("user", "group"), name="acct_exgrp_usr_grp_idx"),)

    def __str__(self) -> str:
        return f"ExemptGroup#{self.group_id}:User#{self.user_id}"


class AccountBanAppeal(models.Model):
    """Player self-service appeal ticket for active account bans."""

    class ReasonCategory(models.TextChoices):
        FAMILY_WIFI = "FAMILY_WIFI", "家人/室友共享 WiFi"
        SAME_PHONE_MODEL = "SAME_PHONE_MODEL", "同款手机型号碰撞"
        SHARED_PC = "SHARED_PC", "网吧/学校/公司共用电脑"
        LEGACY_MENTOR = "LEGACY_MENTOR", "老玩家带新正常赠礼"
        ACCOUNT_HIJACKED = "ACCOUNT_HIJACKED", "账号疑似被盗"
        OTHER = "OTHER", "其他说明"

    class Status(models.TextChoices):
        PENDING = "PENDING", "待处理"
        APPROVED = "APPROVED", "已通过"
        REJECTED = "REJECTED", "已驳回"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="ban_appeals",
        verbose_name="申诉用户",
    )
    sanction = models.ForeignKey(
        AccountSanction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="appeals",
        verbose_name="关联处罚记录",
    )
    cluster_key = models.CharField(
        "关联团伙键",
        max_length=64,
        blank=True,
        default="",
        db_default="",
        db_index=True,
    )
    reason_category = models.CharField(
        "申诉原因分类",
        max_length=32,
        choices=ReasonCategory.choices,
        default=ReasonCategory.OTHER,
        db_default=ReasonCategory.OTHER,
    )
    player_note = models.TextField("玩家申诉说明", blank=True, default="")
    status = models.CharField(
        "处理状态",
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_default=Status.PENDING,
        db_index=True,
    )
    resolution_note = models.CharField("处理备注", max_length=500, blank=True, default="", db_default="")
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_ban_appeals",
        verbose_name="审核管理员",
    )
    reviewed_at = models.DateTimeField("审核时间", null=True, blank=True)
    created_at = models.DateTimeField("提交时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "账号封禁申诉"
        verbose_name_plural = "账号封禁申诉"
        ordering = ("-created_at", "-id")
        indexes = (
            models.Index(fields=("status", "created_at"), name="acct_app_stat_cr_idx"),
            models.Index(fields=("user", "status"), name="acct_app_usr_stat_idx"),
        )

    def __str__(self) -> str:
        return f"Appeal#{self.pk}:User#{self.user_id}({self.get_status_display()})"
