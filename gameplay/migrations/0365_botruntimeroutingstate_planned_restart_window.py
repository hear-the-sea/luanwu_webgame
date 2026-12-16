"""为 BotRuntimeRoutingState 记录最近计划重启围栏起止时间。"""

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0364_backfill_retired_bot_resource_sync_disabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="botruntimeroutingstate",
            name="last_planned_restart_started_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="最近计划重启开始时间"),
        ),
        migrations.AddField(
            model_name="botruntimeroutingstate",
            name="last_planned_restart_ended_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="最近计划重启结束时间"),
        ),
    ]
