from __future__ import annotations

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0012_anti_alt_phase2_indexes_and_restrictions"),
    ]

    operations = [
        migrations.CreateModel(
            name="AntiAltExemptGroup",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "label",
                    models.CharField(blank=True, db_default="", default="", max_length=128, verbose_name="豁免组名称"),
                ),
                (
                    "source_cluster_key",
                    models.CharField(
                        blank=True,
                        db_default="",
                        db_index=True,
                        default="",
                        max_length=64,
                        verbose_name="来源团伙键",
                    ),
                ),
                ("is_active", models.BooleanField(db_default=True, db_index=True, default=True, verbose_name="生效中")),
                ("note", models.CharField(blank=True, db_default="", default="", max_length=500, verbose_name="备注")),
                (
                    "expires_at",
                    models.DateTimeField(blank=True, db_index=True, null=True, verbose_name="过期时间（留空长期有效）"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="创建时间")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="created_alt_exempt_groups",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="创建管理员",
                    ),
                ),
            ],
            options={
                "verbose_name": "防小号关系豁免组",
                "verbose_name_plural": "防小号关系豁免组",
                "ordering": ("-created_at", "-id"),
                "indexes": [models.Index(fields=("is_active", "expires_at"), name="acct_exgrp_act_exp_idx")],
            },
        ),
        migrations.CreateModel(
            name="AntiAltExemptGroupMember",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="加入时间")),
                (
                    "group",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="members",
                        to="accounts.antialtexemptgroup",
                        verbose_name="豁免组",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="alt_exempt_group_memberships",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="成员用户",
                    ),
                ),
            ],
            options={
                "verbose_name": "防小号关系豁免组成员",
                "verbose_name_plural": "防小号关系豁免组成员",
                "constraints": [models.UniqueConstraint(fields=("group", "user"), name="uniq_alt_exempt_group_member")],
                "indexes": [models.Index(fields=("user", "group"), name="acct_exgrp_usr_grp_idx")],
            },
        ),
        migrations.CreateModel(
            name="AccountBanAppeal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "cluster_key",
                    models.CharField(
                        blank=True,
                        db_default="",
                        db_index=True,
                        default="",
                        max_length=64,
                        verbose_name="关联团伙键",
                    ),
                ),
                (
                    "reason_category",
                    models.CharField(
                        choices=[
                            ("FAMILY_WIFI", "家人/室友共享 WiFi"),
                            ("SAME_PHONE_MODEL", "同款手机型号碰撞"),
                            ("SHARED_PC", "网吧/学校/公司共用电脑"),
                            ("LEGACY_MENTOR", "老玩家带新正常赠礼"),
                            ("ACCOUNT_HIJACKED", "账号疑似被盗"),
                            ("OTHER", "其他说明"),
                        ],
                        db_default="OTHER",
                        default="OTHER",
                        max_length=32,
                        verbose_name="申诉原因分类",
                    ),
                ),
                ("player_note", models.TextField(blank=True, default="", verbose_name="玩家申诉说明")),
                (
                    "status",
                    models.CharField(
                        choices=[("PENDING", "待处理"), ("APPROVED", "已通过"), ("REJECTED", "已驳回")],
                        db_default="PENDING",
                        db_index=True,
                        default="PENDING",
                        max_length=16,
                        verbose_name="处理状态",
                    ),
                ),
                (
                    "resolution_note",
                    models.CharField(blank=True, db_default="", default="", max_length=500, verbose_name="处理备注"),
                ),
                ("reviewed_at", models.DateTimeField(blank=True, null=True, verbose_name="审核时间")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="提交时间")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                (
                    "reviewed_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="reviewed_ban_appeals",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="审核管理员",
                    ),
                ),
                (
                    "sanction",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="appeals",
                        to="accounts.accountsanction",
                        verbose_name="关联处罚记录",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ban_appeals",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="申诉用户",
                    ),
                ),
            ],
            options={
                "verbose_name": "账号封禁申诉",
                "verbose_name_plural": "账号封禁申诉",
                "ordering": ("-created_at", "-id"),
                "indexes": [
                    models.Index(fields=("status", "created_at"), name="acct_app_stat_cr_idx"),
                    models.Index(fields=("user", "status"), name="acct_app_usr_stat_idx"),
                ],
            },
        ),
    ]
