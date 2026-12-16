from __future__ import annotations

import logging
from collections.abc import Iterable

from celery import current_app
from django.conf import settings
from django.db import transaction
from django.db.backends.signals import connection_created
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from accounts.register_runtime import PUBLIC_REAL_USER_REGISTRATION_MARKER
from core.utils.celery import safe_apply_async

from .models import BotProfile, ItemTemplate
from .services.equipment_template_sync import invalidate_gear_set_catalog_cache
from .services.manor.core import bootstrap_manor
from .services.manor.prestige import prestige_change_committed
from .services.virtual_player_core.population_runtime import (
    merge_committed_prestige_transition_population_demands,
    merge_real_player_population_recompute_demand,
    try_merge_already_classified_mysql_prestige_transition_cells,
)

logger = logging.getLogger(__name__)


@receiver(connection_created, dispatch_uid="gameplay.mysql_connection_collation")
def configure_mysql_connection(sender, connection, **kwargs) -> None:
    """Keep MySQL comparison collation aligned with the application's tables."""
    if connection.vendor != "mysql":
        return
    init_command = str((connection.settings_dict.get("OPTIONS") or {}).get("init_command") or "").lower()
    if "utf8mb4_unicode_ci" in init_command and "utf8mb4" in init_command:
        return
    with connection.cursor() as cursor:
        cursor.execute("SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci")


def _queue_virtual_player_population_reconcile(
    *,
    region: str,
    prestige_band: str,
) -> bool:
    task = current_app.signature("gameplay.reconcile_virtual_player_population_cell")
    return safe_apply_async(
        task,
        args=[region, prestige_band],
        logger=logger,
        log_message=("virtual-player population reconcile dispatch failed; " "relying on the periodic demand scan"),
        log_extra={
            "event": "virtual_player_population_reconcile_dispatch_deferred",
            "region": region,
            "prestige_band": prestige_band,
        },
    )


def _merge_and_queue_registration_population(*, region: str, prestige: int) -> None:
    demand = merge_real_player_population_recompute_demand(
        region=region,
        prestige=prestige,
    )
    if demand is None:
        return
    _queue_virtual_player_population_reconcile(
        region=str(demand.region),
        prestige_band=str(demand.prestige_band),
    )


def _merge_and_queue_prestige_transition_population(
    *,
    manor_id: int,
    region: str,
    before_prestige: int,
    after_prestige: int,
) -> None:
    merged_cells = try_merge_already_classified_mysql_prestige_transition_cells(
        manor_id=manor_id,
        region=region,
        before_prestige=before_prestige,
        after_prestige=after_prestige,
    )
    if merged_cells is not None:
        for merged_region, prestige_band in merged_cells:
            _queue_virtual_player_population_reconcile(
                region=merged_region,
                prestige_band=prestige_band,
            )
        return
    demands = merge_committed_prestige_transition_population_demands(
        manor_id=manor_id,
        region=region,
        before_prestige=before_prestige,
        after_prestige=after_prestige,
    )
    for demand in demands:
        _queue_virtual_player_population_reconcile(
            region=str(demand.region),
            prestige_band=str(demand.prestige_band),
        )


@receiver(
    prestige_change_committed,
    dispatch_uid="gameplay.virtual_player_population_prestige_transition",
)
def reconcile_population_after_prestige_change(
    sender,
    *,
    manor_id: int,
    region: str,
    before_prestige: int,
    after_prestige: int,
    **kwargs,
) -> None:
    _merge_and_queue_prestige_transition_population(
        manor_id=manor_id,
        region=region,
        before_prestige=before_prestige,
        after_prestige=after_prestige,
    )


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_manor_for_user(sender, instance, created, **kwargs):
    if not created:
        return
    # 从用户的注册数据中获取地区与庄园名（在 RegisterView 中设置）
    region = getattr(instance, "_signup_region", "overseas")
    manor_name = getattr(instance, "_signup_manor_name", "")
    manor = bootstrap_manor(instance, region=region, initial_name=manor_name)
    is_public_registration = bool(getattr(instance, PUBLIC_REAL_USER_REGISTRATION_MARKER, False))
    is_internal_virtual_player = bool(getattr(instance, "_virtual_player_internal", False))
    if not is_public_registration or is_internal_virtual_player or instance.is_staff or instance.is_superuser:
        return
    committed_region = str(manor.region)
    committed_prestige = int(manor.prestige)

    def _merge_and_queue_after_commit() -> None:
        _merge_and_queue_registration_population(
            region=committed_region,
            prestige=committed_prestige,
        )

    transaction.on_commit(_merge_and_queue_after_commit, robust=True)


@receiver(post_save, sender=ItemTemplate, dispatch_uid="gameplay.invalidate_gear_set_catalog_on_save")
@receiver(post_delete, sender=ItemTemplate, dispatch_uid="gameplay.invalidate_gear_set_catalog_on_delete")
def invalidate_gear_set_catalog_on_item_template_change(sender, instance, **kwargs) -> None:
    if kwargs.get("raw"):
        return
    from gameplay.utils.template_loader import clear_item_template_effect_type_cache

    def _invalidate_all() -> None:
        invalidate_gear_set_catalog_cache()
        clear_item_template_effect_type_cache()

    _invalidate_all()
    transaction.on_commit(_invalidate_all, robust=True)


@receiver(post_save, sender=BotProfile, dispatch_uid="gameplay.invalidate_bot_v2_cache_on_save")
def on_bot_profile_saved(sender, instance, **kwargs) -> None:
    if kwargs.get("raw") or not getattr(instance, "manor_id", None):
        return
    from gameplay.models import Manor

    # 同步维护 Manor.resource_sync_enabled，使定时资源结算免 LEFT JOIN BotProfile + OR 全扫。
    desired_sync = not bool(instance.is_ladder_dedicated) and instance.state != BotProfile.State.RETIRED
    Manor.objects.filter(pk=instance.manor_id).exclude(resource_sync_enabled=desired_sync).update(
        resource_sync_enabled=desired_sync
    )
    _invalidate_manor_bot_v2_cache(int(instance.manor_id))


@receiver(post_delete, sender=BotProfile, dispatch_uid="gameplay.invalidate_bot_v2_cache_on_delete")
def on_bot_profile_deleted(sender, instance, **kwargs) -> None:
    if kwargs.get("raw") or not getattr(instance, "manor_id", None):
        return
    from gameplay.models import Manor

    Manor.objects.filter(pk=instance.manor_id, resource_sync_enabled=False).update(resource_sync_enabled=True)
    _invalidate_manor_bot_v2_cache(int(instance.manor_id))


def _manor_bot_v2_cache_key(manor_id: int) -> str:
    return f"manor:bot_v2:{manor_id}"


def sync_manors_for_retired_bot_profiles(manor_ids: Iterable[int]) -> int:
    """在批量退役 BotProfile（绕过 post_save 信号）后同步关闭定时资源结算并清理缓存。"""
    normalized_ids = sorted(dict.fromkeys(int(manor_id) for manor_id in manor_ids if manor_id))
    if not normalized_ids:
        return 0
    from django.core.cache import cache

    from core.utils.cache_resilience import best_effort_cache_delete_many
    from gameplay.models import Manor

    target_pks = list(
        Manor.objects.select_for_update()
        .filter(pk__in=normalized_ids, resource_sync_enabled=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    updated = Manor.objects.filter(pk__in=target_pks).update(resource_sync_enabled=False) if target_pks else 0
    cache_keys = [_manor_bot_v2_cache_key(manor_id) for manor_id in normalized_ids]

    def _clear_many() -> None:
        best_effort_cache_delete_many(cache, cache_keys, logger=logger, component="bot_v2_cache")

    transaction.on_commit(_clear_many, robust=True)
    return int(updated)


def _invalidate_manor_bot_v2_cache(manor_id: int) -> None:
    from django.core.cache import cache

    from core.utils.cache_resilience import best_effort_cache_delete

    cache_key = _manor_bot_v2_cache_key(manor_id)

    def _clear() -> None:
        best_effort_cache_delete(cache, cache_key, logger=logger, component="bot_v2_cache")

    _clear()
    transaction.on_commit(_clear, robust=True)
