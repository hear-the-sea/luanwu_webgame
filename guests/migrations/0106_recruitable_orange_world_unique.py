from __future__ import annotations

import logging

from django.db import migrations

logger = logging.getLogger(__name__)


# 排除非唯一赵云、专属橙将，以及 0002 初始迁移残留的已废弃种子 wu_qi（由 load_guest_templates 正常清理）。
_NON_UNIQUE_ORANGE_KEYS = ("hist_sljnbc_0012", "custom_guest_orange", "wu_qi")


def enable_recruitable_orange_world_unique(apps, schema_editor):
    GuestTemplate = apps.get_model("guests", "GuestTemplate")
    Guest = apps.get_model("guests", "Guest")
    WorldUniqueGuest = apps.get_model("guests", "WorldUniqueGuest")
    JailPrisoner = apps.get_model("gameplay", "JailPrisoner")
    BotProfile = apps.get_model("gameplay", "BotProfile")
    db_alias = schema_editor.connection.alias

    templates = list(
        GuestTemplate.objects.using(db_alias)
        .filter(rarity="orange", recruitable=True)
        .exclude(key__in=_NON_UNIQUE_ORANGE_KEYS)
        .order_by("id")
    )
    for template in templates:
        existing_guests = list(
            Guest.objects.using(db_alias).filter(template_id=template.id).values_list("id", "manor_id")[:2]
        )
        held_prisoners = list(
            JailPrisoner.objects.using(db_alias)
            .filter(guest_template_id=template.id, status="held")
            .values_list("id", "captor_id")[:2]
        )
        total_instances = len(existing_guests) + len(held_prisoners)
        if total_instances > 1:
            # 存在存量多实例（如未删档测试服）时跳过强制开启，避免触发唯一归属异常。
            logger.warning(
                "Skip enabling is_world_unique for %s: existing_guests=%s held_prisoners=%s",
                template.key,
                len(existing_guests),
                len(held_prisoners),
            )
            continue

        if len(existing_guests) == 1:
            guest_id, manor_id = existing_guests[0]
            if BotProfile.objects.using(db_alias).filter(manor_id=manor_id).exists():
                # 避免老服虚拟玩家存量橙客长期锁死全服唯一名额。
                logger.warning(
                    "Skip enabling is_world_unique for %s: sole owner manor_id=%s is a virtual player",
                    template.key,
                    manor_id,
                )
                continue
            if not template.is_world_unique:
                GuestTemplate.objects.using(db_alias).filter(pk=template.pk).update(is_world_unique=True)
            WorldUniqueGuest.objects.using(db_alias).update_or_create(
                template_id=template.id,
                defaults={
                    "status": "serving",
                    "owner_manor_id": manor_id,
                    "owner_guest_id": guest_id,
                    "owner_prisoner_id": None,
                },
            )
        elif len(held_prisoners) == 1:
            prisoner_id, captor_id = held_prisoners[0]
            if not template.is_world_unique:
                GuestTemplate.objects.using(db_alias).filter(pk=template.pk).update(is_world_unique=True)
            WorldUniqueGuest.objects.using(db_alias).update_or_create(
                template_id=template.id,
                defaults={
                    "status": "captured",
                    "owner_manor_id": captor_id,
                    "owner_guest_id": None,
                    "owner_prisoner_id": prisoner_id,
                },
            )
        else:
            if not template.is_world_unique:
                GuestTemplate.objects.using(db_alias).filter(pk=template.pk).update(is_world_unique=True)
            WorldUniqueGuest.objects.using(db_alias).get_or_create(
                template_id=template.id,
                defaults={"status": "wild"},
            )


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0311_mysql_unique_lock_tokens"),
        ("guests", "0105_mysql_unique_lock_tokens"),
    ]

    operations = [
        migrations.RunPython(enable_recruitable_orange_world_unique, migrations.RunPython.noop),
    ]
