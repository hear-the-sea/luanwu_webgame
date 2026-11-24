"""向所有现有真实玩家庄园一次性发放蓝转紫丸子×3（绑定奖励邮件，幂等且跳过虚拟玩家）。"""

from __future__ import annotations

from django.core.cache import cache
from django.db import migrations, transaction

from gameplay.models.items import message_has_protected_attachments
from gameplay.services.utils.cache import CacheKeys
from gameplay.services.utils.cache_exceptions import CACHE_INFRASTRUCTURE_EXCEPTIONS

CAMPAIGN_KEY = "blue-to-purple-pill-gift-20261123"
GIFT_ITEM_KEY = "blue_to_purple_pill"
GIFT_QUANTITY = 3
GIFT_TITLE = "帮会蓝转紫天赋开放福利"
GIFT_BODY = "帮会英雄系「门客转生丸·蓝转紫」天赋现已开放！奉上蓝转紫丸子×3，祝庄主门客早日进阶紫品！"
GIFT_ATTACHMENTS = {"bound_items": {GIFT_ITEM_KEY: GIFT_QUANTITY}}


def _safe_cache_delete_many(keys: list[str]) -> None:
    if not keys:
        return
    try:
        cache.delete_many(keys)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        pass


def grant_blue_to_purple_pills(apps, schema_editor) -> None:
    database = schema_editor.connection.alias
    Manor = apps.get_model("gameplay", "Manor")
    BotProfile = apps.get_model("gameplay", "BotProfile")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Message = apps.get_model("gameplay", "Message")
    GlobalMailCampaign = apps.get_model("gameplay", "GlobalMailCampaign")
    GlobalMailDelivery = apps.get_model("gameplay", "GlobalMailDelivery")

    if not ItemTemplate.objects.using(database).filter(key=GIFT_ITEM_KEY).exists():
        return

    bot_manor_ids = set(BotProfile.objects.using(database).values_list("manor_id", flat=True))
    human_manor_ids = sorted(
        manor_id
        for manor_id in Manor.objects.using(database).values_list("pk", flat=True)
        if manor_id not in bot_manor_ids
    )
    if not human_manor_ids:
        return

    campaign, _ = GlobalMailCampaign.objects.using(database).get_or_create(
        key=CAMPAIGN_KEY,
        defaults={
            "kind": "reward",
            "title": GIFT_TITLE,
            "body": GIFT_BODY,
            "attachments": dict(GIFT_ATTACHMENTS),
            "is_active": False,
        },
    )

    already_delivered = set(
        GlobalMailDelivery.objects.using(database)
        .filter(campaign=campaign, manor_id__in=human_manor_ids)
        .values_list("manor_id", flat=True)
    )
    target_ids = [manor_id for manor_id in human_manor_ids if manor_id not in already_delivered]
    if not target_ids:
        return

    protected = message_has_protected_attachments(GIFT_ATTACHMENTS, is_claimed=False)
    for manor_id in target_ids:
        message = Message.objects.using(database).create(
            manor_id=manor_id,
            kind="reward",
            title=GIFT_TITLE,
            body=GIFT_BODY,
            attachments=dict(GIFT_ATTACHMENTS),
            is_claimed=False,
            is_deletion_protected=protected,
            is_read=False,
        )
        GlobalMailDelivery.objects.using(database).create(
            campaign=campaign,
            manor_id=manor_id,
            message=message,
        )

    cache_keys = [CacheKeys.unread_count(manor_id) for manor_id in target_ids]
    transaction.on_commit(lambda: _safe_cache_delete_many(cache_keys), using=database, robust=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0284_equipment_luck_rebalance"),
    ]

    operations = [
        migrations.RunPython(grant_blue_to_purple_pills, migrations.RunPython.noop, atomic=True),
    ]
