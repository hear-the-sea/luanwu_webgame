from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.utils import timezone

from gameplay.models import BotProfile, GlobalMailCampaign, GlobalMailDelivery, InventoryItem, ItemTemplate, Message
from gameplay.services.manor.core import ensure_manor
from gameplay.services.utils.messages import claim_message_attachments

pytestmark = pytest.mark.django_db


def test_grant_blue_to_purple_pills_migration_delivers_once_to_human_manors_and_claims(django_user_model):
    ItemTemplate.objects.get_or_create(
        key="blue_to_purple_pill",
        defaults={
            "name": "蓝转紫丸子",
            "description": "可将蓝色门客升为紫色品质。",
            "effect_type": "tool",
            "rarity": "purple",
            "tradeable": True,
            "price": 200000,
            "storage_space": 50,
            "is_usable": True,
        },
    )
    human_a = ensure_manor(django_user_model.objects.create_user(username="gift_human_a"))
    human_b = ensure_manor(django_user_model.objects.create_user(username="gift_human_b"))
    bot_manor = ensure_manor(django_user_model.objects.create_user(username="gift_bot_a"))
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="novice",
        growth_seed=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    migration = import_module("gameplay.migrations.0285_grant_blue_to_purple_pills")
    schema_editor = SimpleNamespace(connection=connection)
    migration.grant_blue_to_purple_pills(apps, schema_editor)

    campaign = GlobalMailCampaign.objects.get(key=migration.CAMPAIGN_KEY)
    assert campaign.is_active is False
    assert set(GlobalMailDelivery.objects.filter(campaign=campaign).values_list("manor_id", flat=True)) == {
        human_a.pk,
        human_b.pk,
    }
    assert not Message.objects.filter(manor=bot_manor, title=migration.GIFT_TITLE).exists()

    msg_a = Message.objects.get(manor=human_a, title=migration.GIFT_TITLE)
    assert msg_a.attachments == {"bound_items": {"blue_to_purple_pill": 3}}
    assert msg_a.is_deletion_protected is True

    # 幂等重跑不重复发放
    migration.grant_blue_to_purple_pills(apps, schema_editor)
    assert Message.objects.filter(manor=human_a, title=migration.GIFT_TITLE).count() == 1
    assert Message.objects.filter(manor=human_b, title=migration.GIFT_TITLE).count() == 1

    # 领取后正确入包且为绑定
    claim_message_attachments(msg_a)
    inv = InventoryItem.objects.get(manor=human_a, template__key="blue_to_purple_pill")
    assert (inv.quantity, inv.bound_quantity) == (3, 3)
