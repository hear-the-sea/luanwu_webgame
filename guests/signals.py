import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

from .models import GearTemplate, GuestTemplate

logger = logging.getLogger(__name__)


@receiver([post_save, post_delete], sender=GuestTemplate)
def clear_guest_template_cache(sender, **kwargs):
    """
    GuestTemplate 变更时清理招募模板缓存，避免运行中使用陈旧数据。
    """
    if kwargs.get("raw"):  # 跳过数据迁移
        return

    try:
        from .services.recruitment_templates import clear_template_cache

        clear_template_cache()
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        # Best-effort: cache clear should never break writes.
        logger.warning("Failed to clear guest template cache: %s", exc, exc_info=True)


@receiver(
    [post_save, post_delete],
    sender=GearTemplate,
    dispatch_uid="guests.clear_gear_template_set_info_cache",
)
def clear_gear_template_set_info_cache_on_change(sender, **kwargs):
    """GearTemplate 变更时清理进程内基础套装元数据缓存，避免使用陈旧定义。"""
    if kwargs.get("raw"):  # 跳过数据迁移/fixture 原始加载
        return

    from .utils.equipment_utils import clear_gear_template_set_info_cache

    clear_gear_template_set_info_cache()
    transaction.on_commit(clear_gear_template_set_info_cache, robust=True)
