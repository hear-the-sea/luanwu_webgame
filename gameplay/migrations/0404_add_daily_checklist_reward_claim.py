"""新增每日必做活跃度奖励领取记录表。"""

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0403_optimize_arena_trial_rules_and_rewards"),
    ]

    operations = [
        migrations.CreateModel(
            name="DailyChecklistRewardClaim",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("stat_date", models.DateField(verbose_name="统计日期")),
                ("milestone_key", models.CharField(max_length=64, verbose_name="活跃度档位")),
                ("activity_points", models.PositiveIntegerField(default=0, verbose_name="领取时活跃度")),
                ("reward_snapshot", models.JSONField(blank=True, default=dict, verbose_name="奖励快照")),
                ("claimed_at", models.DateTimeField(auto_now_add=True, verbose_name="领取时间")),
                (
                    "manor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="daily_checklist_claims",
                        to="gameplay.manor",
                        verbose_name="庄园",
                    ),
                ),
            ],
            options={
                "verbose_name": "每日必做活跃度领取记录",
                "verbose_name_plural": "每日必做活跃度领取记录",
                "ordering": ("-stat_date", "id"),
                "indexes": [
                    models.Index(fields=["manor", "stat_date"], name="daily_checklist_manor_date_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("manor", "stat_date", "milestone_key"),
                        name="daily_checklist_manor_date_ms_uniq",
                    ),
                ],
            },
        ),
    ]
