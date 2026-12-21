import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from core.exceptions import (
    GuildMembershipError,
    GuildPermissionError,
    GuildValidationError,
    GuildWarehouseError,
    ItemInsufficientError,
    ItemNotFoundError,
)
from core.utils import safe_ordering
from core.utils.infrastructure import DATABASE_INFRASTRUCTURE_EXCEPTIONS
from gameplay.models import Manor
from gameplay.services.utils.messages import bulk_create_messages
from trade.services.auction.gold_bars import consume_available_gold_bars_locked

from .. import constants as guild_constants
from ..models import Guild, GuildAnnouncement, GuildHeroPoolEntry, GuildMember, GuildRaidRun, GuildTechnology
from .resource_locks import lock_guild_resource_manors, settle_guild_resource_manors
from .utils import get_active_membership, lock_active_member_for_guild
from .warehouse import spend_guild_warehouse_items_locked

logger = logging.getLogger(__name__)

GUILD_DESCRIPTION_MAX_LENGTH = 200
GUILD_EMBLEM_MAX_LENGTH = 50
GUILD_ANNOUNCEMENT_MAX_LENGTH = 500
ALLOWED_GUILD_LIST_ORDERINGS: set[str] = {
    "-level",
    "level",
    "-created_at",
    "created_at",
    "name",
    "-name",
    "-current_member_count",
    "current_member_count",
}


def validate_guild_name(name: str) -> None:
    """
    校验帮会名称

    Args:
        name: 帮会名称

    Raises:
        GuildValidationError: 校验失败时抛出
    """
    if not name or not name.strip():
        raise GuildValidationError("帮会名称不能为空")

    name = name.strip()

    if len(name) < guild_constants.GUILD_NAME_MIN_LENGTH:
        raise GuildValidationError(f"帮会名称至少需要{guild_constants.GUILD_NAME_MIN_LENGTH}个字符")

    if len(name) > guild_constants.GUILD_NAME_MAX_LENGTH:
        raise GuildValidationError(f"帮会名称最多{guild_constants.GUILD_NAME_MAX_LENGTH}个字符")

    if not guild_constants.GUILD_NAME_PATTERN.match(name):
        raise GuildValidationError("帮会名称只能包含中文、英文、数字和下划线")


def create_guild(user, name, description="", emblem="default"):
    """
    创建帮会

    Args:
        user: 创建者User对象
        name: 帮会名称
        description: 帮会简介
        emblem: 帮会徽章key

    Returns:
        Guild对象

    Raises:
        GuildValidationError | GuildMembershipError: 验证失败
    """
    # 校验帮会名称、简介与徽章格式
    name = name.strip() if name else ""
    validate_guild_name(name)

    description = (description or "").strip()
    if len(description) > GUILD_DESCRIPTION_MAX_LENGTH:
        raise GuildValidationError(f"帮会简介最多{GUILD_DESCRIPTION_MAX_LENGTH}个字符")

    emblem = (emblem or "default").strip() or "default"
    if len(emblem) > GUILD_EMBLEM_MAX_LENGTH:
        raise GuildValidationError(f"帮会徽章最多{GUILD_EMBLEM_MAX_LENGTH}个字符")

    required_gold_bars = guild_constants.GUILD_CREATION_COST["gold_bar"]

    with transaction.atomic():
        # 庄园是玩家写操作的共同锁锚点，必须先于成员和帮会获取。
        manor = Manor.objects.select_for_update().get(user=user)
        # 并发安全：在已锁 Manor 后仅对已有成员行按主键加记录锁，避免新玩家无行时产生 InnoDB 间隙锁死锁。
        # 复用历史非活跃成员行而非硬删除，避免级联清空 GuildBlueprintRewardClaim 等周期领取记录。
        from guilds.services.member import lock_existing_guild_member_by_user

        membership = lock_existing_guild_member_by_user(user.id)
        if membership and membership.is_active:
            raise GuildMembershipError("你已加入帮会，无法创建新帮会")

        from guilds.services.membership_history import (
            ensure_guild_rejoin_cooldown_elapsed,
            record_guild_join_history_locked,
        )

        ensure_guild_rejoin_cooldown_elapsed(user.id, action_label="创建帮会")

        # 锁定并扣减未被冻结的金条库存（仓库）
        try:
            consume_available_gold_bars_locked(manor, required_gold_bars)
        except ItemNotFoundError as exc:
            raise GuildValidationError("金条物品不存在，请联系管理员") from exc
        except ItemInsufficientError as exc:
            raise GuildValidationError(f"金条不足，需要{required_gold_bars}金条") from exc

        # 创建帮会
        try:
            now = timezone.now()
            guild = Guild.objects.create(
                name=name,
                description=description,
                emblem=emblem,
                founder=user,
                level=1,
                newbie_protection_until=now
                + timedelta(seconds=max(0, int(guild_constants.GUILD_PVP_NEWBIE_PROTECTION_SECONDS or 0))),
            )
        except IntegrityError:
            # unique=True on Guild.name
            raise GuildValidationError("帮会名称已存在")

        # 创建者自动成为帮主
        inherited_contribution = 0
        if membership is not None:
            from guilds.services.member import apply_member_exit_reset, consume_pending_inherited_contribution
            from guilds.services.membership_history import archive_legacy_member_row_before_overwrite_locked

            archive_legacy_member_row_before_overwrite_locked(membership)
            today = timezone.localdate(now)
            membership.guild = guild
            membership.position = "leader"
            membership.is_active = True
            membership.joined_at = now
            membership.left_at = None
            create_update_fields = ["guild", "position", "is_active", "joined_at", "left_at"]
            # 复用历史非活跃成员行：清零旧贡献（保留今日捐献与今日兑换次数），
            # 再自动继承被动离帮时保留的 50% 待继承贡献并清零待继承池。
            create_update_fields.extend(apply_member_exit_reset(membership, today=today))
            inherited_contribution, inherited_fields = consume_pending_inherited_contribution(membership)
            create_update_fields.extend(inherited_fields)
            membership.save(update_fields=list(dict.fromkeys(create_update_fields)))
            member_joined_at = membership.joined_at
        else:
            try:
                created_member = GuildMember.objects.create(
                    guild=guild,
                    user=user,
                    position="leader",
                )
            except IntegrityError:
                raise GuildMembershipError("你已加入帮会，无法创建新帮会")
            member_joined_at = created_member.joined_at
        record_guild_join_history_locked(user.id, guild.pk, joined_at=member_joined_at or now)

        # 初始化帮会科技（等级0）
        initialize_guild_technologies(guild)

        # 发布系统公告
        create_announcement(
            guild,
            "system",
            f"帮会成立！帮主{manor.display_name}创建了{name}！",
        )
        if inherited_contribution > 0:
            from .member_notifications import send_system_message_to_user

            creator_user_id = int(user.id)
            guild_name_snapshot = str(name)
            inherited_snapshot = int(inherited_contribution)
            transaction.on_commit(
                lambda: send_system_message_to_user(
                    creator_user_id,
                    title="帮会贡献已自动继承",
                    body=(
                        f"你已创建新帮会【{guild_name_snapshot}】，"
                        f"已自动继承此前保留的帮会贡献 {inherited_snapshot} 点。"
                    ),
                    action="create-inherit-contribution",
                    guild_name=guild_name_snapshot,
                    logger=logger,
                ),
                robust=True,
            )

    return guild


def upgrade_guild(guild, operator):
    """
    升级帮会

    Args:
        guild: Guild对象
        operator: 操作者User对象

    Raises:
        GuildPermissionError | GuildValidationError: 验证失败
    """
    # 验证权限
    membership = get_active_membership(guild, operator, "只有帮主可以升级帮会")
    if not membership.is_leader:
        raise GuildPermissionError("只有帮主可以升级帮会")

    # 验证等级
    if guild.level >= 10:
        raise GuildValidationError("帮会已达最高等级")

    # 并发安全的事务处理
    with transaction.atomic():
        # 步骤1：锁定帮会，防止并发升级
        try:
            guild_locked = Guild.objects.select_for_update().get(pk=guild.pk, is_active=True)
        except Guild.DoesNotExist as exc:
            raise GuildValidationError("帮会已解散") from exc
        if getattr(membership, "pk", None) is not None:
            membership = lock_active_member_for_guild(membership, error_msg="只有帮主可以升级帮会")
        if not membership.is_leader:
            raise GuildPermissionError("只有帮主可以升级帮会")

        # 步骤2：在锁内重新验证条件，防止并发穿透
        if guild_locked.level >= 10:
            raise GuildValidationError("帮会已达最高等级")

        # 计算升级成本（必须在锁内根据当前等级计算，避免并发下低价升级）
        cost = calculate_guild_upgrade_cost(guild_locked.level)

        try:
            spend_guild_warehouse_items_locked(guild_locked, {"gold_bar": cost}, error_prefix="帮会")
        except GuildWarehouseError as exc:
            raise GuildValidationError(f"帮会金条不足，需要{cost}金条") from exc

        # 步骤3：使用F()表达式原子性地提升等级
        Guild.objects.filter(pk=guild_locked.pk).update(level=F("level") + 1)

        # 刷新对象以获取更新后的值（用于日志和公告）
        guild_locked.refresh_from_db(fields=["level"])

        # 步骤4：记录资源流水
        from ..models import GuildResourceLog

        GuildResourceLog.objects.create(
            guild=guild_locked,
            action="guild_upgrade",
            gold_bar_change=-cost,
            related_user=operator,
            note=f"帮会升级至{guild_locked.level}级",
        )

        # 步骤5：获取操作者庄园名称并发布公告
        operator_manor = Manor.objects.get(user=operator)
        create_announcement(
            guild_locked,
            "system",
            f"{operator_manor.display_name}将帮会提升至{guild_locked.level}级！成员上限增加至{guild_locked.member_capacity}人。",
        )


def update_guild_info(guild, operator, description="", auto_accept=False):
    """
    更新帮会简介与自动审批配置。

    Args:
        guild: Guild对象
        operator: 操作者User对象
        description: 帮会简介
        auto_accept: 是否自动接受申请

    Returns:
        更新后的 Guild 对象

    Raises:
        GuildMembershipError | GuildPermissionError: 验证失败
    """
    normalized_description = (description or "").strip()
    if len(normalized_description) > GUILD_DESCRIPTION_MAX_LENGTH:
        raise GuildValidationError(f"帮会简介最多{GUILD_DESCRIPTION_MAX_LENGTH}个字符")

    with transaction.atomic():
        guild_locked = Guild.objects.select_for_update().get(pk=guild.pk, is_active=True)
        membership = (
            GuildMember.objects.select_for_update().filter(guild=guild_locked, user=operator, is_active=True).first()
        )
        if not membership:
            raise GuildMembershipError("你不是该帮会成员")
        if not membership.is_leader:
            raise GuildPermissionError("只有帮主可以修改帮会信息")

        guild_locked.description = normalized_description
        guild_locked.auto_accept = bool(auto_accept)
        guild_locked.save(update_fields=["description", "auto_accept"])

    return guild_locked


def calculate_guild_upgrade_cost(current_level):
    """计算帮会升级成本"""
    if current_level >= 10:
        return None
    return guild_constants.GUILD_UPGRADE_BASE_COST * (2 ** (current_level - 1))


def initialize_guild_technologies(guild):
    """初始化帮会科技"""
    technologies_to_create = [
        GuildTechnology(
            guild=guild,
            tech_key=tech_key,
            category=category,
            level=0,
            max_level=max_level,
        )
        for tech_key, category, max_level in guild_constants.get_supported_guild_technology_configs()
    ]
    GuildTechnology.objects.bulk_create(technologies_to_create)


def disband_guild(guild, operator):
    """
    解散帮会

    Args:
        guild: Guild对象
        operator: 操作者User对象

    Raises:
        GuildPermissionError: 验证失败
    """
    # 验证权限
    membership = get_active_membership(guild, operator, "只有帮主可以解散帮会")
    if not membership.is_leader:
        raise GuildPermissionError("只有帮主可以解散帮会")

    from guilds.services.membership_history import ensure_member_tenure_eligible, record_guild_disband_history_locked
    from guilds.services.resource_locks import prefetch_guild_resource_manor_user_ids

    # 事务前预取成员集合，保证进入 atomic() 首条 SQL 即为 Manor FOR UPDATE，避免 InnoDB 陈旧 ReadView。
    prefetched_member_user_ids = prefetch_guild_resource_manor_user_ids(guild.pk)

    with transaction.atomic():
        resource_scope = lock_guild_resource_manors(guild.pk, prefetched_user_ids=prefetched_member_user_ids)
        try:
            guild_locked = Guild.objects.select_for_update().get(pk=guild.pk, is_active=True)
        except Guild.DoesNotExist as exc:
            raise GuildMembershipError("帮会已解散") from exc
        if getattr(membership, "pk", None) is not None:
            membership = lock_active_member_for_guild(membership, error_msg="只有帮主可以解散帮会")
        if not membership.is_leader:
            raise GuildPermissionError("只有帮主可以解散帮会")

        disbanded_at = timezone.now()
        if guild_locked.founder_id is None or int(operator.id) != int(guild_locked.founder_id):
            # 防止原帮主拉小号 1 秒入帮并转让帮主后秒解散以逃避 24 小时冷却。
            ensure_member_tenure_eligible(
                membership,
                min_seconds=guild_constants.GUILD_REJOIN_COOLDOWN_SECONDS,
                action_label="解散帮会",
                error_cls=GuildMembershipError,
                now=disbanded_at,
            )

        in_flight_statuses = [
            GuildRaidRun.Status.MARCHING,
            GuildRaidRun.Status.BATTLING,
            GuildRaidRun.Status.RETURNING,
            GuildRaidRun.Status.RETREATED,
        ]
        has_in_flight_raid = (
            GuildRaidRun.objects.select_for_update()
            .filter(
                Q(attacker_guild=guild_locked) | Q(defender_guild=guild_locked),
                status__in=in_flight_statuses,
            )
            .exists()
        )
        if has_in_flight_raid:
            raise GuildValidationError("存在进行中的帮会对战，请先撤回或等待出征完成后再解散")

        # 预加载成员 user_id，确保通知对象来自锁内的当前活跃成员集合。
        guild_name = guild_locked.name
        member_user_ids = settle_guild_resource_manors(guild_locked, resource_scope, now=disbanded_at)

        # 标记帮会为不活跃
        guild_locked.is_active = False
        guild_locked.save(update_fields=["is_active"])

        # 标记所有成员为离开：普通被动解散成员按剩余 current_contribution 的 50% 保留至待继承池；
        # 主动解散帮会的帮主以及创始人视同主动退帮（与 membership_history.py 的 leave_reason='left' 一致），不享继承。
        from guilds.services.member import build_member_exit_reset_updates, retain_passive_exit_contribution

        active_members = list(guild_locked.members.select_for_update().filter(is_active=True).order_by("id"))
        active_members_snapshot = [(m.user_id, m.joined_at) for m in active_members]
        founder_user_id = getattr(guild_locked, "founder_id", None)
        excluded_inheritance_user_ids = {int(uid) for uid in (operator.id, founder_user_id) if uid is not None}
        retained_by_user_id: dict[int, int] = {}
        reset_updates = build_member_exit_reset_updates(today=timezone.localdate(disbanded_at))
        for member_row in active_members:
            if int(member_row.user_id) not in excluded_inheritance_user_ids:
                retained = retain_passive_exit_contribution(member_row)
                if retained > 0:
                    retained_by_user_id[int(member_row.user_id)] = retained
            member_row.is_active = False
            member_row.left_at = disbanded_at
            for field_name, value in reset_updates.items():
                setattr(member_row, field_name, value)
        if active_members:
            GuildMember.objects.bulk_update(
                active_members,
                ["is_active", "left_at", "pending_inherited_contribution", *reset_updates.keys()],
            )
        record_guild_disband_history_locked(
            guild_locked,
            active_members_snapshot=active_members_snapshot,
            disbanded_at=disbanded_at,
            operator_user_id=operator.id,
        )
        from .exchange_requests import cancel_pending_exchange_requests_for_guild_locked

        cancel_pending_exchange_requests_for_guild_locked(guild_locked, now=disbanded_at)
        GuildHeroPoolEntry.objects.filter(guild=guild_locked).delete()

    user_to_manor = {m.user_id: m for m in Manor.objects.filter(user_id__in=member_user_ids)}

    messages_data = []
    for user_id in member_user_ids:
        manor = user_to_manor.get(user_id)
        if manor:
            retained = retained_by_user_id.get(int(user_id), 0)
            retain_note = (
                f"\n你的剩余当前贡献度已按 50%（向下取整）保留 {retained} 点，下次加入或创建帮会时将自动继承。"
                if retained > 0
                else ""
            )
            messages_data.append(
                {
                    "manor": manor,
                    "kind": "system",
                    "title": "帮会解散通知",
                    "body": f"你所在的帮会【{guild_name}】已被帮主解散。{retain_note}",
                }
            )

    if messages_data:
        try:
            bulk_create_messages(messages_data)
        except DATABASE_INFRASTRUCTURE_EXCEPTIONS:
            logger.exception(
                "Guild disband follow-up message send failed: guild_id=%s member_count=%s",
                guild.id,
                len(messages_data),
            )


def get_guild_list(ordering="-level", search=None, page=1, page_size=20):
    """
    获取帮会列表

    Args:
        ordering: 排序字段
        search: 搜索关键词
        page: 页码
        page_size: 每页数量

    Returns:
        QuerySet (带 _member_count 注解，优化 N+1)
    """
    ordering = safe_ordering(ordering, "-level", allowed=ALLOWED_GUILD_LIST_ORDERINGS)

    # 使用自定义管理器预加载成员数（优化模板中的 N+1）
    queryset = Guild.objects.with_member_count().with_leader().filter(is_active=True)

    if search:
        queryset = queryset.filter(name__icontains=search)

    # 如果按成员数排序，使用预加载的 _member_count
    if ordering in ["-current_member_count", "current_member_count"]:
        if ordering == "-current_member_count":
            queryset = queryset.order_by("-_member_count")
        else:
            queryset = queryset.order_by("_member_count")
    else:
        queryset = queryset.order_by(ordering)

    # 简单分页
    start = (page - 1) * page_size
    end = start + page_size

    return queryset[start:end]


def _prune_old_announcements(guild: Guild) -> None:
    # 性能优化：保留最近30条公告，使用数据库层面的高效删除
    # 先获取需要保留的公告ID（前30条），然后删除不在列表中的
    keep_ids = list(guild.announcements.order_by("-created_at", "-id").values_list("id", flat=True)[:30])
    if keep_ids:
        guild.announcements.exclude(id__in=keep_ids).delete()


def create_announcement(guild, type, content, author=None):
    """
    创建帮会公告

    Args:
        guild: Guild对象
        type: 'system' 或 'leader'
        content: 公告内容
        author: 发布人User对象（leader类型必须）
    """
    if type not in {"system", "leader"}:
        raise GuildValidationError("无效的公告类型")

    normalized_content = (content or "").strip()
    if not normalized_content:
        raise GuildValidationError("公告内容不能为空")
    if len(normalized_content) > GUILD_ANNOUNCEMENT_MAX_LENGTH:
        raise GuildValidationError(f"公告内容最多{GUILD_ANNOUNCEMENT_MAX_LENGTH}个字符")

    if type == "leader":
        if author is None:
            raise GuildPermissionError("只有帮主可以发布公告")
        with transaction.atomic():
            try:
                guild_locked = Guild.objects.select_for_update().get(pk=guild.pk, is_active=True)
            except Guild.DoesNotExist as exc:
                raise GuildMembershipError("帮会已解散") from exc
            author_member = (
                GuildMember.objects.select_for_update().filter(guild=guild_locked, user=author, is_active=True).first()
            )
            if author_member is None or not author_member.is_leader:
                raise GuildPermissionError("只有帮主可以发布公告")
            GuildAnnouncement.objects.create(
                guild=guild_locked,
                type=type,
                content=normalized_content,
                author=author,
            )
            _prune_old_announcements(guild_locked)
        return

    GuildAnnouncement.objects.create(
        guild=guild,
        type=type,
        content=normalized_content,
        author=author,
    )
    _prune_old_announcements(guild)
