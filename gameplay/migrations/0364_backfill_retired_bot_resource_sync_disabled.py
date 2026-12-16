"""补刷历史批量退役虚拟玩家漏关的 Manor.resource_sync_enabled 标记。"""

from __future__ import annotations

from django.db import migrations
from django.db.models import Q


def backfill_retired_bot_resource_sync_disabled(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    Manor = apps.get_model("gameplay", "Manor")
    BotProfile = apps.get_model("gameplay", "BotProfile")
    disabled_ids = list(
        BotProfile.objects.using(db_alias)
        .filter(Q(is_ladder_dedicated=True) | Q(state="retired"), manor__resource_sync_enabled=True)
        .order_by("manor_id")
        .values_list("manor_id", flat=True)
        .distinct()
    )
    batch_size = 500
    for offset in range(0, len(disabled_ids), batch_size):
        Manor.objects.using(db_alias).filter(
            pk__in=disabled_ids[offset : offset + batch_size],
            resource_sync_enabled=True,
        ).update(resource_sync_enabled=False)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("gameplay", "0363_march_order_item"),
    ]

    operations = [
        migrations.RunPython(
            backfill_retired_bot_resource_sync_disabled,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
