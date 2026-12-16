"""禁止帮会银两与粮食兑换：清理遗留免审批白名单并自动取消待审批领用申请。"""

from __future__ import annotations

from typing import Any

from django.db import migrations
from django.utils import timezone

DISABLED_RESOURCE_KEYS = ("silver", "grain")
CANCEL_REASON = "帮会银两与粮食已禁止兑换，系统自动取消"


def cleanup_disabled_resource_exchanges(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    GuildExchangeWhitelist = apps.get_model("guilds", "GuildExchangeWhitelist")
    GuildExchangeRequest = apps.get_model("guilds", "GuildExchangeRequest")

    GuildExchangeWhitelist.objects.using(database).filter(item_key__in=DISABLED_RESOURCE_KEYS).delete()
    GuildExchangeRequest.objects.using(database).filter(
        item_key__in=DISABLED_RESOURCE_KEYS,
        status="pending",
    ).update(
        status="cancelled",
        reviewed_at=timezone.now(),
        review_note=CANCEL_REASON,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("guilds", "0055_guildmember_daily_donation_red_ruby_and_more"),
    ]

    operations = [
        migrations.RunPython(cleanup_disabled_resource_exchanges, migrations.RunPython.noop, atomic=True),
    ]
