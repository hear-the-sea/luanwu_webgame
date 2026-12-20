from __future__ import annotations

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0011_backfill_user_canonical_email"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="useraccesssignal",
            index=models.Index(fields=("last_seen_at", "user"), name="acct_sig_seen_usr_idx"),
        ),
        migrations.AddIndex(
            model_name="altdetectioncluster",
            index=models.Index(fields=("status", "updated_at"), name="acct_alt_stat_upd_idx"),
        ),
        migrations.CreateModel(
            name="AntiAltSoftRestriction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "cluster_key",
                    models.CharField(
                        blank=True, db_default="", db_index=True, default="", max_length=64, verbose_name="团伙指纹键"
                    ),
                ),
                (
                    "restriction_type",
                    models.CharField(
                        choices=[
                            ("MARKET_BAND_LOCK", "集市异常偏离交易锁定"),
                            ("RAID_LOOT_LOCK", "踢馆战利品收益锁定"),
                            ("GUILD_TRANSFER_LOCK", "帮会资源转移锁定"),
                        ],
                        db_index=True,
                        max_length=32,
                        verbose_name="限制类型",
                    ),
                ),
                (
                    "rule_version",
                    models.CharField(blank=True, db_default="", default="", max_length=32, verbose_name="规则版本"),
                ),
                (
                    "reason",
                    models.CharField(blank=True, db_default="", default="", max_length=255, verbose_name="限制原因"),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("active", "生效中"), ("expired", "已到期"), ("revoked", "已撤销")],
                        db_default="active",
                        db_index=True,
                        default="active",
                        max_length=16,
                        verbose_name="状态",
                    ),
                ),
                ("expires_at", models.DateTimeField(db_index=True, verbose_name="到期时间")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="创建时间")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                (
                    "user_a",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="anti_alt_restrictions_as_a",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="关联用户A",
                    ),
                ),
                (
                    "user_b",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="anti_alt_restrictions_as_b",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="关联用户B",
                    ),
                ),
            ],
            options={
                "verbose_name": "防小号软隔离限制",
                "verbose_name_plural": "防小号软隔离限制",
                "ordering": ("-created_at", "-id"),
                "indexes": [
                    models.Index(
                        fields=("user_a", "user_b", "restriction_type", "status"),
                        name="acct_soft_pair_type_stat_idx",
                    ),
                    models.Index(fields=("status", "expires_at"), name="acct_soft_stat_exp_idx"),
                ],
            },
        ),
    ]
