import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import DEFAULT_DB_ALIAS, transaction
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_http_methods

from core.admin_cascade import account_message_cascade_scope
from core.admin_i18n import apply_common_field_labels
from core.admin_records import OperationLogAdmin, ReadOnlyAdmin  # noqa: F401
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

from .admin_login import ClearLoginRestrictionsForm, LoginRestrictionsClearError, clear_login_restrictions
from .anti_alt.sanctions import restore_cluster_accounts, restore_user_account
from .models import (
    AccountSanction,
    AltDetectionCluster,
    EmailProviderDailyQuota,
    EmailSendQuota,
    EmailVerificationDelivery,
    User,
    UserAccessSignal,
)
from .utils import invalidate_user_sessions

apply_common_field_labels(User, labels={"username": "用户名", "title": "称号"})

admin.site.site_header = "江湖游戏后台管理"
admin.site.site_title = "江湖游戏后台"
admin.site.index_title = "运营管理"


class RestoreAccountForm(forms.Form):
    restore_note = forms.CharField(
        label="恢复备注",
        max_length=255,
        required=False,
        initial="管理员后台核实后恢复账号",
        help_text="记录本次解除封禁/恢复账号的原因，将同步写入审计日志。",
    )
    grant_exempt = forms.BooleanField(
        label="加入防小号白名单豁免",
        required=False,
        initial=True,
        help_text="勾选后防小号自动监控不会再次自动封禁该账号（误封恢复时建议勾选）。",
    )
    clear_warnings = forms.BooleanField(
        label="同时清空防小号警告计数",
        required=False,
        initial=False,
        help_text="勾选后将重置该账号的历史防小号警告次数与待弹提示。",
    )


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    change_list_template = "admin/accounts/user/change_list.html"
    _base_fieldsets: tuple[Any, ...] = tuple(DjangoUserAdmin.fieldsets or ())
    fieldsets = _base_fieldsets + (
        ("游戏信息", {"fields": ("title",)}),
        ("验证状态", {"fields": ("email_verified", "email_verification_last_provider", "canonical_email")}),
        (
            "封禁与防小号风控",
            {
                "fields": (
                    "ban_status",
                    "banned_until",
                    "ban_reason",
                    "anti_alt_exempt",
                    "anti_alt_warning_count",
                    "anti_alt_last_warned_at",
                )
            },
        ),
    )
    readonly_fields = ("canonical_email", "anti_alt_last_warned_at")
    list_display = (
        "username",
        "email",
        "ban_status",
        "banned_until",
        "anti_alt_exempt",
        "anti_alt_warning_count",
        "restore_account_link",
        "email_verified",
        "is_staff",
        "date_joined",
    )
    list_filter = (*DjangoUserAdmin.list_filter, "email_verified", "ban_status", "anti_alt_exempt")
    search_fields = ("username", "email", "canonical_email", "title", "ban_reason")
    actions = ("restore_selected_accounts_with_exempt", "restore_selected_accounts_no_exempt")

    @admin.display(description="恢复操作")
    def restore_account_link(self, obj: User) -> str:
        if obj.ban_status == User.BanStatus.NONE:
            return "-"
        url = reverse("admin:accounts_user_restore_account", args=[obj.pk], current_app=self.admin_site.name)
        return format_html('<a class="button" href="{}">恢复账号</a>', url)

    @admin.action(description="恢复选中账号（解除封禁并加入防小号豁免）")
    def restore_selected_accounts_with_exempt(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        restored = 0
        for user in queryset:
            if restore_user_account(
                user,
                admin_user=request.user,
                restore_note="管理员在用户列表批量恢复账号（含豁免）",
                grant_exempt=True,
            ):
                restored += 1
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(User).pk,
                    object_id=str(user.pk),
                    object_repr=str(user)[:200],
                    action_flag=CHANGE,
                    change_message="恢复账号并加入防小号豁免白名单",
                )
        self.message_user(request, f"已恢复 {restored} 个账号并加入防小号豁免白名单。", level=messages.SUCCESS)

    @admin.action(description="恢复选中账号（仅解除封禁，不加入豁免）")
    def restore_selected_accounts_no_exempt(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        restored = 0
        for user in queryset:
            if restore_user_account(
                user,
                admin_user=request.user,
                restore_note="管理员在用户列表批量恢复账号（不豁免）",
                grant_exempt=False,
            ):
                restored += 1
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(User).pk,
                    object_id=str(user.pk),
                    object_repr=str(user)[:200],
                    action_flag=CHANGE,
                    change_message="恢复账号（未加入防小号豁免）",
                )
        self.message_user(request, f"已恢复 {restored} 个账号。", level=messages.SUCCESS)

    def get_deleted_objects(self, objs, request):
        objects = list(objs)
        if not all(
            (obj._state.db or DEFAULT_DB_ALIAS) == DEFAULT_DB_ALIAS and self.has_delete_permission(request, obj)
            for obj in objects
        ):
            return super().get_deleted_objects(objects, request)
        from gameplay.models import Manor

        manor_ids = (
            Manor.objects.using(DEFAULT_DB_ALIAS)
            .filter(user_id__in=[obj.pk for obj in objects])
            .values_list("pk", flat=True)
        )
        with account_message_cascade_scope(request, manor_ids):
            return super().get_deleted_objects(objects, request)

    def _delete_accounts(self, request, objects, delete: Callable[[], None]) -> None:
        from gameplay.models import Message
        from gameplay.models.items import _allow_prevalidated_message_deletions

        if not all(
            (obj._state.db or DEFAULT_DB_ALIAS) == DEFAULT_DB_ALIAS and self.has_delete_permission(request, obj)
            for obj in objects
        ):
            raise PermissionDenied
        with transaction.atomic(using=DEFAULT_DB_ALIAS):
            _deleted, _counts, permissions_needed, protected = self.get_deleted_objects(objects, request)
            if permissions_needed or protected:
                raise PermissionDenied
            message_ids = (
                Message.objects.using(DEFAULT_DB_ALIAS)
                .filter(manor__user_id__in=[obj.pk for obj in objects])
                .values_list("pk", flat=True)
            )
            with _allow_prevalidated_message_deletions(DEFAULT_DB_ALIAS, message_ids):
                delete()

    def save_model(self, request, obj: User, form, change: bool) -> None:
        previous_ban_status: str = str(User.BanStatus.NONE)
        if change and obj.pk:
            previous_ban_status = str(
                User.objects.filter(pk=obj.pk).values_list("ban_status", flat=True).first() or User.BanStatus.NONE
            )
        if obj.ban_status == User.BanStatus.NONE:
            obj.banned_until = None
            obj.ban_reason = ""
        super().save_model(request, obj, form, change)

        if not obj.pk:
            return
        if previous_ban_status != User.BanStatus.NONE and obj.ban_status == User.BanStatus.NONE:
            AccountSanction.objects.filter(
                user_id=obj.pk,
                status=AccountSanction.Status.ACTIVE,
                action_type__in=(
                    AccountSanction.ActionType.ALT_BAN,
                    AccountSanction.ActionType.MAIN_TEMP_BAN,
                    AccountSanction.ActionType.MANUAL_BAN,
                ),
            ).update(
                status=AccountSanction.Status.RESTORED,
                restored_at=timezone.now(),
                restored_by=request.user,
                restore_note="管理员在用户编辑页解除封禁",
            )
        elif previous_ban_status != obj.ban_status and obj.ban_status != User.BanStatus.NONE:
            AccountSanction.objects.create(
                user=obj,
                action_type=AccountSanction.ActionType.MANUAL_BAN,
                status=AccountSanction.Status.ACTIVE,
                reason=(obj.ban_reason or "管理员后台手动封禁")[:255],
                starts_at=timezone.now(),
                expires_at=obj.banned_until if obj.ban_status == User.BanStatus.TEMPORARY else None,
                is_auto=False,
                created_by=request.user,
            )
            invalidate_user_sessions(int(obj.pk))

    def delete_model(self, request, obj):
        self._delete_accounts(request, [obj], lambda: super(UserAdmin, self).delete_model(request, obj))

    def delete_queryset(self, request, queryset):
        objects = list(queryset)
        selected = queryset.filter(pk__in=[obj.pk for obj in objects])
        self._delete_accounts(request, objects, lambda: super(UserAdmin, self).delete_queryset(request, selected))

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(
            request,
            extra_context={
                **(extra_context or {}),
                "can_clear_login_restrictions": self.has_change_permission(request),
            },
        )

    def get_urls(self):
        return [
            path(
                "clear-login-restrictions/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.clear_login_restrictions_view)),
                name="accounts_user_clear_login_restrictions",
            ),
            path(
                "<int:user_id>/restore/",
                self.admin_site.admin_view(require_http_methods(["GET", "POST"])(self.restore_account_view)),
                name="accounts_user_restore_account",
            ),
        ] + super().get_urls()

    def restore_account_view(self, request, user_id: int):
        if not self.has_change_permission(request):
            raise PermissionDenied
        target_user = get_object_or_404(User, pk=user_id)
        form = RestoreAccountForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            restore_note = form.cleaned_data["restore_note"]
            grant_exempt = bool(form.cleaned_data["grant_exempt"])
            clear_warnings = bool(form.cleaned_data["clear_warnings"])
            restore_user_account(
                target_user,
                admin_user=request.user,
                restore_note=restore_note,
                grant_exempt=grant_exempt,
                clear_warnings=clear_warnings,
            )
            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(User).pk,
                object_id=str(target_user.pk),
                object_repr=str(target_user)[:200],
                action_flag=CHANGE,
                change_message=(
                    f"恢复账号（豁免={grant_exempt}，清警告={clear_warnings}，备注={restore_note or '无'}）"
                ),
            )
            self.message_user(
                request,
                f"账号「{target_user.username}」已恢复正常登录权限。",
                level=messages.SUCCESS,
            )
            return redirect(reverse("admin:accounts_user_changelist", current_app=self.admin_site.name))
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "admin/accounts/user/restore_account.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": f"恢复账号：{target_user.username}",
                "target_user": target_user,
                "form": form,
                "media": self.media + form.media,
            },
        )

    def clear_login_restrictions_view(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        form = ClearLoginRestrictionsForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            username = form.cleaned_data["username"]
            ip = form.cleaned_data["ip"]
            try:
                clear_login_restrictions(username=username, ip=ip)
            except (*CACHE_INFRASTRUCTURE_EXCEPTIONS, LoginRestrictionsClearError):
                form.add_error(None, "缓存服务异常，未能完成解除，请稍后重试。")
            else:
                target = "，".join(
                    value for value in (f"用户名：{username}" if username else "", f"IP：{ip}" if ip else "") if value
                )
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(User).pk,
                    object_repr=target[:200],
                    action_flag=CHANGE,
                    change_message=f"解除登录限制（{target}）",
                )
                self.message_user(request, f"已解除登录限制（{target}）。", level=messages.SUCCESS)
                return redirect(reverse("admin:accounts_user_changelist", current_app=self.admin_site.name))
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "admin/accounts/user/clear_login_restrictions.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": "解除登录限制",
                "form": form,
                "media": self.media + form.media,
            },
        )


@admin.register(EmailSendQuota)
class EmailSendQuotaAdmin(admin.ModelAdmin):
    list_display = ("month", "sent_count", "updated_at")
    readonly_fields = ("created_at", "updated_at")


@admin.register(EmailProviderDailyQuota)
class EmailProviderDailyQuotaAdmin(admin.ModelAdmin):
    list_display = ("day", "provider", "sent_count", "updated_at")
    list_filter = ("provider", "day")
    readonly_fields = ("created_at", "updated_at")


@admin.register(EmailVerificationDelivery)
class EmailVerificationDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "purpose",
        "provider",
        "status",
        "attempts",
        "fallback_used",
        "last_error_code",
        "created_at",
        "sent_at",
    )
    list_filter = ("purpose", "status", "provider", "fallback_used")
    list_select_related = ("user",)
    raw_id_fields = ("user",)
    search_fields = ("user__username", "user__email", "last_error_code")
    show_full_result_count = False
    exclude = ("verification_url",)
    readonly_fields = (
        "masked_verification_url",
        "created_at",
        "updated_at",
        "last_attempt_at",
        "sent_at",
    )

    @admin.display(description="验证链接")
    def masked_verification_url(self, obj: EmailVerificationDelivery) -> str:
        raw_url = str(obj.verification_url or "").strip()
        if not raw_url:
            return "-"
        parsed = urlsplit(raw_url)
        path_value = parsed.path or ""
        masked_path = "/[REDACTED]"
        for marker in ("/verify-email/", "/password-reset/confirm/"):
            if marker in path_value:
                prefix = path_value.split(marker, 1)[0]
                masked_path = f"{prefix}{marker}[REDACTED]/"
                break
        return urlunsplit((parsed.scheme, parsed.netloc, masked_path, "", ""))


@admin.register(AltDetectionCluster)
class AltDetectionClusterAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "evidence_level",
        "confidence_score",
        "status",
        "primary_user",
        "member_count_display",
        "banned_alts_display",
        "detected_at",
        "enforced_at",
    )
    list_filter = ("status", "evidence_level", "detected_at")
    list_select_related = ("primary_user",)
    search_fields = ("cluster_key", "primary_user__username", "primary_user__email")
    readonly_fields = (
        "cluster_key",
        "evidence_level",
        "confidence_score",
        "primary_user",
        "member_user_ids",
        "kept_user_ids",
        "banned_alt_user_ids",
        "formatted_evidence",
        "detected_at",
        "enforced_at",
        "updated_at",
    )
    exclude = ("evidence_summary",)
    actions = ("restore_selected_clusters",)

    def has_add_permission(self, request) -> bool:
        return False

    @admin.display(description="活跃账号数")
    def member_count_display(self, obj: AltDetectionCluster) -> int:
        return len(obj.member_user_ids or [])

    @admin.display(description="本次封禁小号")
    def banned_alts_display(self, obj: AltDetectionCluster) -> str:
        names = (obj.evidence_summary or {}).get("banned_alt_usernames")
        if isinstance(names, list) and names:
            return ", ".join(str(name) for name in names)
        ids = obj.banned_alt_user_ids or []
        return ", ".join(str(uid) for uid in ids) if ids else "-"

    @admin.display(description="完整证据链")
    def formatted_evidence(self, obj: AltDetectionCluster) -> str:
        pretty = json.dumps(obj.evidence_summary or {}, ensure_ascii=False, indent=2)
        return format_html('<pre style="white-space: pre-wrap; max-width: 900px;">{}</pre>', pretty)

    @admin.action(description="一键恢复选中团伙全部已封账号并标记误报豁免")
    def restore_selected_clusters(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        total_restored = 0
        for cluster in queryset:
            count = restore_cluster_accounts(
                cluster,
                admin_user=request.user,
                restore_note=f"管理员在团伙看板一键恢复团伙 #{cluster.pk}",
                grant_exempt=True,
                clear_warnings=True,
            )
            total_restored += count
            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(AltDetectionCluster).pk,
                object_id=str(cluster.pk),
                object_repr=str(cluster)[:200],
                action_flag=CHANGE,
                change_message=f"一键恢复团伙关联账号（共恢复 {count} 个）并标记误报豁免",
            )
        self.message_user(
            request,
            f"已将所选团伙标记为豁免，并恢复 {total_restored} 个已封禁账号。",
            level=messages.SUCCESS,
        )


@admin.register(AccountSanction)
class AccountSanctionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "action_type",
        "status",
        "reason",
        "starts_at",
        "expires_at",
        "is_auto",
        "restored_at",
        "restored_by",
    )
    list_filter = ("action_type", "status", "is_auto", "created_at")
    list_select_related = ("user", "cluster", "created_by", "restored_by")
    raw_id_fields = ("user", "cluster", "created_by", "restored_by")
    search_fields = ("user__username", "user__email", "reason", "restore_note")
    readonly_fields = (
        "user",
        "cluster",
        "action_type",
        "status",
        "reason",
        "formatted_evidence_snapshot",
        "starts_at",
        "expires_at",
        "is_auto",
        "created_by",
        "restored_at",
        "restored_by",
        "restore_note",
        "created_at",
    )
    exclude = ("evidence_snapshot",)
    actions = ("restore_sanctioned_accounts",)

    def has_add_permission(self, request) -> bool:
        return False

    @admin.display(description="处罚证据快照")
    def formatted_evidence_snapshot(self, obj: AccountSanction) -> str:
        pretty = json.dumps(obj.evidence_snapshot or {}, ensure_ascii=False, indent=2)
        return format_html('<pre style="white-space: pre-wrap; max-width: 900px;">{}</pre>', pretty)

    @admin.action(description="恢复所选处罚记录对应的账号（并加入防小号豁免）")
    def restore_sanctioned_accounts(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        restored = 0
        seen_user_ids: set[int] = set()
        for sanction in queryset.select_related("user"):
            if sanction.user_id in seen_user_ids:
                continue
            seen_user_ids.add(sanction.user_id)
            if restore_user_account(
                sanction.user,
                admin_user=request.user,
                restore_note=f"管理员在处罚记录 #{sanction.pk} 中手动恢复账号",
                grant_exempt=True,
            ):
                restored += 1
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(User).pk,
                    object_id=str(sanction.user_id),
                    object_repr=str(sanction.user)[:200],
                    action_flag=CHANGE,
                    change_message=f"通过处罚记录 #{sanction.pk} 恢复账号并加入防小号豁免",
                )
        self.message_user(request, f"已恢复 {restored} 个账号并加入防小号豁免白名单。", level=messages.SUCCESS)


@admin.register(UserAccessSignal)
class UserAccessSignalAdmin(ReadOnlyAdmin):
    list_display = (
        "user",
        "ip_address",
        "is_mobile",
        "user_agent_family",
        "hit_count",
        "last_event_type",
        "first_seen_at",
        "last_seen_at",
    )
    list_filter = ("is_mobile", "last_event_type", "last_seen_at")
    list_select_related = ("user",)
    search_fields = ("user__username", "ip_address", "device_token_hash", "exact_fp_hash", "stable_fp_hash")
    show_full_result_count = False
