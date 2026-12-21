# guilds/services/contribution.py

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

import guilds.constants as guild_constants
from core.exceptions import (
    GuildContributionError,
    GuildMembershipError,
    InsufficientStockError,
    ItemInsufficientError,
    ItemNotFoundError,
)
from gameplay.models import InventoryItem, Manor, ResourceEvent
from gameplay.services.inventory.core import (
    consume_inventory_item_for_manor_locked,
    get_warehouse_grain_quantity_locked,
)
from gameplay.services.resources import settle_resource_production_locked, spend_resources_locked
from trade.services.auction.gold_bars import consume_available_gold_bars_locked

from ..models import Guild, GuildDonationLog, GuildMember, GuildResourceLog
from .utils import lock_active_member_for_guild
from .warehouse import add_item_to_warehouse

# 安全修复：贡献度累积上限，防止PositiveIntegerField溢出（最大2147483647）
MAX_CONTRIBUTION = 2_000_000_000  # 20亿安全上限
GOLD_BAR_ITEM_KEY = "gold_bar"
RED_RUBY_ITEM_KEY = "red_ruby"
ITEM_DONATION_KEYS = frozenset({GOLD_BAR_ITEM_KEY, RED_RUBY_ITEM_KEY})
DONATION_RESOURCE_LABELS = {
    "silver": "银两",
    "grain": "粮食",
    "gold_bar": "金条",
    "red_ruby": "红宝石",
}


def get_contribution_week_start_date(today: date | None = None) -> date:
    """返回自然周周一日期，与周常讨伐及个人帮会任务周边界对齐。"""
    current_date = today if today is not None else timezone.localdate()
    return current_date - timedelta(days=current_date.weekday())


def build_weekly_contribution_increment_updates(
    member_locked: GuildMember,
    contribution: int,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """生成带跨周自动重置语义与安全上限的本周贡献更新字段。"""
    week_start_date = get_contribution_week_start_date(today)
    if member_locked.weekly_reset_at is None or member_locked.weekly_reset_at < week_start_date:
        return {
            "weekly_contribution": min(MAX_CONTRIBUTION, contribution),
            "weekly_reset_at": week_start_date,
        }
    return {
        "weekly_contribution": min(MAX_CONTRIBUTION, int(member_locked.weekly_contribution or 0) + contribution),
        "weekly_reset_at": member_locked.weekly_reset_at,
    }


def grant_member_contribution_locked(
    member_locked: GuildMember,
    contribution: int,
    *,
    today: date | None = None,
    extra_updates: dict[str, Any] | None = None,
) -> None:
    """在持有 GuildMember 行锁时统一增加总贡献、当前贡献与本周贡献（统一周边界与安全上限）。"""
    updates: dict[str, Any] = {
        "total_contribution": min(MAX_CONTRIBUTION, int(member_locked.total_contribution or 0) + contribution),
        "current_contribution": min(MAX_CONTRIBUTION, int(member_locked.current_contribution or 0) + contribution),
        **build_weekly_contribution_increment_updates(member_locked, contribution, today=today),
    }
    if extra_updates:
        updates.update(extra_updates)
    GuildMember.objects.filter(pk=member_locked.pk).update(**updates)


def calculate_resource_contribution(resource_type: str, amount: int) -> int:
    """按配置的完整资源单位计算贡献，拒绝会造成取整损失的数量。"""
    unit = int(guild_constants.CONTRIBUTION_UNITS.get(resource_type, 0) or 0)
    if unit <= 0:
        raise GuildContributionError("捐赠配置无效", resource_type=resource_type)
    if amount % unit:
        label = DONATION_RESOURCE_LABELS.get(resource_type, resource_type)
        raise GuildContributionError(f"{label}捐赠数量必须是{unit}的整数倍")
    return (amount // unit) * int(guild_constants.CONTRIBUTION_RATES[resource_type])


def donate_resource(member, resource_type, amount):
    """
    捐赠资源获得贡献（并发安全版本）

    使用数据库行锁和F()表达式确保并发安全：
    - 锁定Manor防止资源透支
    - 锁定Guild防止资源覆盖
    - 锁定GuildMember防止贡献度覆盖和每日上限绕过

    锁定顺序：Manor -> Guild -> GuildMember，避免死锁

    Args:
        member: GuildMember对象
        resource_type: 'silver'、'grain'、'gold_bar' 或 'red_ruby'
        amount: 捐赠数量

    Raises:
        GuildContributionError: 验证失败
    """
    # 验证资源类型
    if resource_type not in guild_constants.CONTRIBUTION_RATES:
        raise GuildContributionError("不支持该捐赠资源", resource_type=resource_type)

    # 验证捐赠数量
    if resource_type not in ITEM_DONATION_KEYS and amount < guild_constants.MIN_DONATION_AMOUNT:
        label = DONATION_RESOURCE_LABELS.get(resource_type, resource_type)
        raise GuildContributionError(f"单次捐献最少 {guild_constants.MIN_DONATION_AMOUNT:,} {label}")
    if resource_type in ITEM_DONATION_KEYS and amount < 1:
        label = DONATION_RESOURCE_LABELS.get(resource_type, resource_type)
        raise GuildContributionError(f"{label}捐赠数量必须大于0")

    # 安全修复：添加单次捐赠上限，防止整数溢出和异常数据
    MAX_DONATION_AMOUNT = 100_000_000  # 1亿上限
    if amount > MAX_DONATION_AMOUNT:
        label = DONATION_RESOURCE_LABELS.get(resource_type, resource_type)
        raise GuildContributionError(f"单次捐献最多 {MAX_DONATION_AMOUNT:,} {label}")

    contribution = calculate_resource_contribution(resource_type, amount)

    # 获取今日日期，用于重置每日统计
    today = timezone.localdate()

    # 并发安全的事务处理
    with transaction.atomic():
        # 锁定顺序：Manor -> Guild -> GuildMember，避免与资源消费等路径产生死锁
        manor = Manor.objects.select_for_update().get(user=member.user)

        # 步骤1：锁定帮会（用于增加资源）
        guild_locked = Guild.objects.select_for_update().get(pk=member.guild_id)

        # 步骤2：锁定成员并验证每日捐赠上限
        try:
            member_locked = lock_active_member_for_guild(member, model=GuildMember)
        except GuildMembershipError as exc:
            raise GuildContributionError(str(exc)) from exc

        # 在锁内重置每日统计，避免并发绕过上限
        daily_totals = {
            "silver": member_locked.daily_donation_silver,
            "grain": member_locked.daily_donation_grain,
            "gold_bar": member_locked.daily_donation_gold_bar,
            "red_ruby": member_locked.daily_donation_red_ruby,
        }

        # 如果日期已过，重置每日计数
        if member_locked.daily_donation_reset_at is None or member_locked.daily_donation_reset_at < today:
            daily_totals = {key: 0 for key in daily_totals}

        daily_limit = guild_constants.DAILY_DONATION_LIMITS.get(resource_type)
        if resource_type not in daily_totals:
            raise GuildContributionError("不支持该捐赠资源", resource_type=resource_type)
        if daily_limit is not None and daily_totals[resource_type] + amount > daily_limit:
            label = DONATION_RESOURCE_LABELS.get(resource_type, resource_type)
            raise GuildContributionError(f"今日{label}捐献已达上限（{daily_limit:,}）")
        daily_totals[resource_type] += amount

        # 安全修复：检查贡献度累积上限，防止整数溢出
        if member_locked.total_contribution + contribution > MAX_CONTRIBUTION:
            raise GuildContributionError(f"贡献度已达上限（{MAX_CONTRIBUTION:,}）")

        # 步骤3：扣除玩家资源（银两/粮食走庄园资源，金条/红宝石走仓库InventoryItem）
        if resource_type == GOLD_BAR_ITEM_KEY:
            try:
                consume_available_gold_bars_locked(manor, amount, allow_bound=False)
            except ItemInsufficientError:
                raise GuildContributionError("可用金条不足（绑定及拍卖冻结的金条不可捐献）")
            except ItemNotFoundError as exc:
                raise GuildContributionError("金条物品不存在，请联系管理员") from exc
        elif resource_type == RED_RUBY_ITEM_KEY:
            try:
                consume_inventory_item_for_manor_locked(manor, RED_RUBY_ITEM_KEY, amount, allow_bound=False)
            except (ItemInsufficientError, InsufficientStockError):
                raise GuildContributionError("红宝石不足（绑定红宝石不可捐赠）")
        else:
            if resource_type == "grain":
                settle_resource_production_locked(manor)
                grain_total = get_warehouse_grain_quantity_locked(manor)
                grain_bound = (
                    InventoryItem.objects.filter(
                        manor=manor,
                        template__key="grain",
                        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                    )
                    .values_list("bound_quantity", flat=True)
                    .first()
                    or 0
                )
                if max(0, grain_total - grain_bound) < amount:
                    raise GuildContributionError("非绑定粮食不足，绑定粮食不可捐赠")
            spend_resources_locked(
                manor,
                {resource_type: amount},
                note="帮会捐献",
                reason=ResourceEvent.Reason.GUILD_DONATION,
                sync_production=resource_type != "grain",
            )
            if resource_type == "grain":
                # 资源支出通常优先消耗绑定粮食；捐献只能扣除非绑定部分。
                InventoryItem.objects.filter(
                    manor=manor,
                    template__key="grain",
                    storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                ).update(bound_quantity=grain_bound)

        # 步骤4：银两继续写 Guild 字段；粮食/金条/红宝石写入真实帮会仓库行
        if resource_type == "silver":
            Guild.objects.filter(pk=guild_locked.pk).update(silver=F("silver") + amount)
        elif resource_type == RED_RUBY_ITEM_KEY:
            add_item_to_warehouse(
                guild_locked,
                RED_RUBY_ITEM_KEY,
                amount,
                0,
                count_as_production=False,
                preserve_existing_cost=True,
            )
        else:
            add_item_to_warehouse(
                guild_locked,
                resource_type,
                amount,
                guild_constants.CONTRIBUTION_RATES[resource_type],
            )

        # 步骤5：统一更新成员贡献（带跨周重置与上限保护）及每日统计
        grant_member_contribution_locked(
            member_locked,
            contribution,
            today=today,
            extra_updates={
                "daily_donation_silver": daily_totals["silver"],
                "daily_donation_grain": daily_totals["grain"],
                "daily_donation_gold_bar": daily_totals["gold_bar"],
                "daily_donation_red_ruby": daily_totals["red_ruby"],
                "daily_donation_reset_at": today,
            },
        )

        # 步骤6：记录捐赠日志
        GuildDonationLog.objects.create(
            guild=guild_locked,
            member=member_locked,
            resource_type=resource_type,
            amount=amount,
            contribution_gained=contribution,
        )

        # 步骤7：记录资源流水
        GuildResourceLog.objects.create(
            guild=guild_locked,
            action="donation",
            silver_change=amount if resource_type == "silver" else 0,
            grain_change=amount if resource_type == "grain" else 0,
            gold_bar_change=amount if resource_type == GOLD_BAR_ITEM_KEY else 0,
            related_user=member_locked.user,
            note=f"捐赠{amount}{DONATION_RESOURCE_LABELS.get(resource_type, resource_type)}，获得{contribution}贡献",
        )
        return {"contribution_gained": contribution}


def reset_weekly_contributions():
    """重置所有帮会成员的本周贡献（每周一执行，按自然周周一对齐保持周内重跑幂等）"""
    week_start_date = get_contribution_week_start_date()

    # 性能优化：使用批量更新替代循环中的逐个 save()
    # 避免 N 次数据库写入，改为 1 次批量更新
    GuildMember.objects.filter(is_active=True, weekly_reset_at__lt=week_start_date).update(
        weekly_contribution=0, weekly_reset_at=week_start_date
    )


def get_contribution_ranking(guild, ranking_type="total", limit=10):
    """
    获取贡献排行榜

    Args:
        guild: Guild对象
        ranking_type: 'total'(总贡献) 或 'weekly'(本周贡献)
        limit: 返回数量，None表示返回所有

    Returns:
        QuerySet
    """
    members = guild.members.filter(is_active=True).select_related("user", "user__manor")

    if ranking_type == "weekly":
        members = members.order_by("-weekly_contribution", "-total_contribution")
    else:
        members = members.order_by("-total_contribution", "-weekly_contribution")

    if limit is not None:
        return members[:limit]
    return members


def get_my_contribution_rank(member, ranking_type="total"):
    """
    获取我的贡献排名

    Args:
        member: GuildMember对象
        ranking_type: 'total'(总贡献) 或 'weekly'(本周贡献)

    Returns:
        dict: {'rank': 排名, 'contribution': 贡献值}
    """
    guild = member.guild
    members = guild.members.filter(is_active=True)

    if ranking_type == "weekly":
        higher_ranked = members.filter(weekly_contribution__gt=member.weekly_contribution).count()
        contribution = member.weekly_contribution
    else:
        higher_ranked = members.filter(total_contribution__gt=member.total_contribution).count()
        contribution = member.total_contribution

    return {"rank": higher_ranked + 1, "contribution": contribution}
