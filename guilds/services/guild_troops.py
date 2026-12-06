from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone

import guilds.constants as guild_constants
from battle.models import TroopTemplate
from core.exceptions import GuildMembershipError, GuildValidationError
from gameplay.models import Manor, PlayerTroop
from gameplay.services.recruitment.templates import get_recruit_config

from ..models import Guild, GuildMember, GuildTroopDonationLog, GuildTroopStorage
from .contribution import MAX_CONTRIBUTION, build_weekly_contribution_increment_updates
from .technology import build_guild_troop_tech_levels


def _lock_active_member(member: GuildMember) -> GuildMember:
    locked_manor = Manor.objects.select_for_update().filter(user_id=member.user_id).first()
    locked_guild = Guild.objects.select_for_update().filter(pk=member.guild_id).first()
    if locked_manor is None or locked_guild is None:
        raise GuildMembershipError("您不在帮会中")

    locked_member = (
        GuildMember.objects.select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=member.pk, guild=locked_guild, is_active=True)
        .first()
    )
    if not locked_member:
        raise GuildMembershipError("您不在帮会中")
    locked_member.guild = locked_guild
    locked_member.user.manor = locked_manor
    return locked_member


def _normalize_positive_int_mapping(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}

    normalized: dict[str, int] = {}
    for key, value in raw.items():
        normalized_key = str(key or "").strip()
        if not normalized_key:
            continue
        if value is None or isinstance(value, bool):
            continue
        try:
            normalized_value = int(value)
        except (TypeError, ValueError):
            continue
        if normalized_value > 0:
            normalized[normalized_key] = normalized_value
    return normalized


def normalize_guild_troop_loadout(raw: Any) -> dict[str, int]:
    """Normalize a requested guild troop loadout without mutating storage."""
    return _normalize_positive_int_mapping(raw)


def _get_or_create_locked_storage(*, guild: Guild, troop_template: TroopTemplate) -> GuildTroopStorage:
    storage = GuildTroopStorage.objects.select_for_update().filter(guild=guild, troop_template=troop_template).first()
    if storage is not None:
        return storage

    try:
        with transaction.atomic():
            return GuildTroopStorage.objects.create(
                guild=guild,
                troop_template=troop_template,
                count=0,
            )
    except IntegrityError:
        return GuildTroopStorage.objects.select_for_update().get(
            guild=guild,
            troop_template=troop_template,
        )


def get_troop_donation_rate(troop_key: str) -> int:
    """返回护院招募科技档位对应的单名贡献。"""
    recruit_config = get_recruit_config(str(troop_key or "").strip()) or {}
    tech_level = int(recruit_config.get("tech_level", 0) or 0)
    fallback_rate = int(guild_constants.TROOP_CONTRIBUTION_RATES.get("0", 0) or 0)
    return max(0, int(guild_constants.TROOP_CONTRIBUTION_RATES.get(str(tech_level), fallback_rate) or 0))


def get_today_troop_contribution(member: GuildMember) -> int:
    """根据今日在当前帮会入帮后的护院捐赠日志统计已获得贡献（退帮/重入后清零）。"""
    today = timezone.localdate()
    today_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
    tomorrow_start = timezone.make_aware(datetime.combine(today + timedelta(days=1), datetime.min.time()))
    window_start = today_start
    if member.joined_at is not None and member.joined_at > window_start:
        window_start = member.joined_at
    rows = (
        GuildTroopDonationLog.objects.filter(
            guild_id=member.guild_id,
            member=member,
            donated_at__gte=window_start,
            donated_at__lt=tomorrow_start,
        )
        .values("troop_template__key")
        .annotate(total_quantity=Sum("quantity"))
    )
    return sum(
        get_troop_donation_rate(str(row["troop_template__key"])) * int(row["total_quantity"] or 0) for row in rows
    )


def _extract_troops_lost(*, loadout: dict[str, int], report: object | None, side: str) -> dict[str, int]:
    if not report:
        return {}

    losses = getattr(report, "losses", None) or {}
    side_losses = losses.get(side, {}) or {}
    casualties = side_losses.get("casualties", []) or []
    if not isinstance(casualties, list):
        return {}

    from battle.troops import load_troop_templates

    troop_definitions = load_troop_templates()
    troops_lost: dict[str, int] = {}
    for entry in casualties:
        if not isinstance(entry, dict):
            continue
        troop_key = str(entry.get("key") or "").strip()
        if troop_key not in loadout or troop_key not in troop_definitions:
            continue
        try:
            lost = int(entry.get("lost", 0) or 0)
        except (TypeError, ValueError):
            continue
        if lost > 0:
            troops_lost[troop_key] = troops_lost.get(troop_key, 0) + lost
    return troops_lost


def load_guild_troop_loadout(*, guild: Guild) -> dict[str, int]:
    return {
        storage.troop_template.key: int(storage.count or 0)
        for storage in GuildTroopStorage.objects.select_related("troop_template")
        .filter(guild=guild, count__gt=0)
        .order_by("troop_template__priority", "troop_template__id")
    }


def build_guild_defender_setup(*, guild: Guild) -> dict[str, Any]:
    troop_loadout = load_guild_troop_loadout(guild=guild)
    if not troop_loadout:
        return {}
    return {
        "troop_loadout": troop_loadout,
        "technology": {"levels": build_guild_troop_tech_levels(guild)},
    }


def calculate_surviving_guild_troops(loadout: dict[str, int], report: object | None = None) -> dict[str, int]:
    normalized_loadout = _normalize_positive_int_mapping(loadout)
    if not normalized_loadout:
        return {}
    if not report:
        return normalized_loadout

    troops_lost = _extract_troops_lost(loadout=normalized_loadout, report=report, side="attacker")
    surviving: dict[str, int] = {}
    for troop_key, original_count in normalized_loadout.items():
        lost = min(original_count, troops_lost.get(troop_key, 0))
        remaining = original_count - lost
        if remaining > 0:
            surviving[troop_key] = remaining
    return surviving


@transaction.atomic
def apply_guild_troop_losses(
    *, guild: Guild, loadout: dict[str, int], report: object | None, side: str
) -> dict[str, int]:
    normalized_loadout = _normalize_positive_int_mapping(loadout)
    if not normalized_loadout or not report:
        return {}

    troops_lost = _extract_troops_lost(loadout=normalized_loadout, report=report, side=side)
    if not troops_lost:
        return {}

    storages = {
        storage.troop_template.key: storage
        for storage in GuildTroopStorage.objects.select_for_update(of=("self",))
        .select_related("troop_template")
        .filter(guild=guild, troop_template__key__in=troops_lost.keys())
        .order_by("troop_template__priority", "troop_template__id")
    }

    applied_losses: dict[str, int] = {}
    now = timezone.now()
    for troop_key, lost in troops_lost.items():
        storage = storages.get(troop_key)
        if storage is None:
            continue
        applied_lost = min(int(storage.count or 0), lost)
        if applied_lost <= 0:
            continue
        updated_rows = GuildTroopStorage.objects.filter(pk=storage.pk, count__gte=applied_lost).update(
            count=F("count") - applied_lost,
            updated_at=now,
        )
        if updated_rows != 1:
            continue
        applied_losses[troop_key] = applied_lost

    return applied_losses


@transaction.atomic
def deduct_guild_troops(*, guild: Guild, loadout: dict[str, int]) -> dict[str, int]:
    normalized_loadout = _normalize_positive_int_mapping(loadout)
    if not normalized_loadout:
        return {}

    storages = {
        storage.troop_template.key: storage
        for storage in GuildTroopStorage.objects.select_for_update(of=("self",))
        .select_related("troop_template")
        .filter(guild=guild, troop_template__key__in=normalized_loadout.keys())
        .order_by("troop_template_id")
    }

    for troop_key, quantity in normalized_loadout.items():
        storage = storages.get(troop_key)
        if storage is None or storage.count < quantity:
            raise GuildValidationError("帮会护院数量不足", troop_key=troop_key)

    now = timezone.now()
    for storage in storages.values():
        quantity = normalized_loadout.get(storage.troop_template.key, 0)
        if not quantity:
            continue
        updated_rows = GuildTroopStorage.objects.filter(pk=storage.pk, count__gte=quantity).update(
            count=F("count") - quantity,
            updated_at=now,
        )
        if updated_rows != 1:
            raise GuildValidationError(
                "帮会护院数量不足",
                troop_key=storage.troop_template.key,
            )

    return normalized_loadout


@transaction.atomic
def add_guild_troops(*, guild: Guild, loadout: dict[str, int]) -> dict[str, int]:
    normalized_loadout = _normalize_positive_int_mapping(loadout)
    if not normalized_loadout:
        return {}

    templates = {
        template.key: template
        for template in TroopTemplate.objects.filter(key__in=normalized_loadout.keys()).order_by("id")
    }
    if len(templates) != len(normalized_loadout):
        invalid_keys = [key for key in normalized_loadout if key not in templates]
        raise GuildValidationError("护院参数错误", invalid_troop_keys=invalid_keys)

    now = timezone.now()
    for troop_key in sorted(normalized_loadout):
        storage = _get_or_create_locked_storage(guild=guild, troop_template=templates[troop_key])
        GuildTroopStorage.objects.filter(pk=storage.pk).update(
            count=F("count") + normalized_loadout[troop_key],
            updated_at=now,
        )

    return normalized_loadout


@transaction.atomic
def donate_troops(*, member: GuildMember, troop_key: str, quantity: int) -> int:
    """
    捐赠玩家护院到帮会公共护院池。

    事务安全：
    - 锁定 GuildMember 与 PlayerTroop 行，防止并发穿透与 TOCTOU
    - 使用 F 表达式进行库存增减，保证原子更新
    """

    if quantity <= 0:
        raise GuildValidationError("捐赠数量必须大于 0")

    normalized_key = str(troop_key or "").strip()
    if not normalized_key:
        raise GuildValidationError("护院参数错误")

    locked_member = _lock_active_member(member)

    contribution_gained = get_troop_donation_rate(normalized_key) * quantity
    donated_today = get_today_troop_contribution(locked_member)
    daily_limit = int(guild_constants.DAILY_TROOP_CONTRIBUTION_LIMIT)
    if donated_today + contribution_gained > daily_limit:
        raise GuildValidationError(f"今日护院捐赠贡献已达上限（{daily_limit}）")
    if locked_member.total_contribution + contribution_gained > MAX_CONTRIBUTION:
        raise GuildValidationError(f"贡献度已达上限（{MAX_CONTRIBUTION:,}）")

    player_troop = (
        PlayerTroop.objects.select_for_update(of=("self",))
        .select_related("troop_template")
        .filter(manor=locked_member.user.manor, troop_template__key=normalized_key)
        .first()
    )
    if not player_troop or player_troop.count < quantity:
        raise GuildValidationError("护院数量不足", troop_key=normalized_key)

    updated_rows = PlayerTroop.objects.filter(pk=player_troop.pk, count__gte=quantity).update(
        count=F("count") - quantity,
        updated_at=timezone.now(),
    )
    if updated_rows != 1:
        # 理论上在行锁下不会发生；保底防并发/数据异常导致的负数。
        raise GuildValidationError("护院数量不足", troop_key=normalized_key)

    storage = _get_or_create_locked_storage(guild=locked_member.guild, troop_template=player_troop.troop_template)

    GuildTroopStorage.objects.filter(pk=storage.pk).update(count=F("count") + quantity, updated_at=timezone.now())

    GuildMember.objects.filter(pk=locked_member.pk).update(
        total_contribution=F("total_contribution") + contribution_gained,
        current_contribution=F("current_contribution") + contribution_gained,
        **build_weekly_contribution_increment_updates(locked_member, contribution_gained),
    )

    GuildTroopDonationLog.objects.create(
        guild=locked_member.guild,
        member=locked_member,
        troop_template=player_troop.troop_template,
        quantity=quantity,
    )
    return contribution_gained
