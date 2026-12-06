"""为 Manor 新增钱庄护院银两保管费余数与银两/粮食欠费累计秒数字段。"""

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0315_update_sheep_wrath_description"),
    ]

    operations = [
        migrations.AddField(
            model_name="manor",
            name="bank_silver_upkeep_remainder",
            field=models.PositiveIntegerField(
                default=0,
                help_text="以 1/86400 银两为单位累计未满 1 银两的钱庄护院保管费",
                verbose_name="钱庄护院保管费余数",
            ),
        ),
        migrations.AddField(
            model_name="manor",
            name="grain_deficit_seconds",
            field=models.PositiveIntegerField(
                default=0,
                help_text="粮食归零且护院耗粮入不敷出时累计的欠费游戏秒数",
                verbose_name="粮食持续欠费秒数",
            ),
        ),
        migrations.AddField(
            model_name="manor",
            name="silver_deficit_seconds",
            field=models.PositiveIntegerField(
                default=0,
                help_text="银两归零且钱庄护院保管费入不敷出时累计的欠费游戏秒数",
                verbose_name="银两持续欠费秒数",
            ),
        ),
    ]
