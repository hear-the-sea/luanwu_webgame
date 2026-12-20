import json
import logging
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q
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
from .anti_alt.appeals import approve_ban_appeal_detailed, reject_ban_appeal
from .anti_alt.email_policy import mask_email_domain
from .anti_alt.restrictions import revoke_restrictions_for_users
from .anti_alt.sanctions import restore_cluster_accounts_detailed, restore_user_account
from .models import (
    AccountBanAppeal,
    AccountSanction,
    AltDetectionCluster,
    AntiAltExemptGroup,
    AntiAltExemptGroupMember,
    AntiAltSoftRestriction,
    EmailProviderDailyQuota,
    EmailSendQuota,
    EmailVerificationDelivery,
    User,
    UserAccessSignal,
)
from .utils import invalidate_user_sessions

apply_common_field_labels(User, labels={"username": "用户名", "title": "称号"})
logger = logging.getLogger(__name__)

admin.site.site_header = "江湖游戏后台管理"
admin.site.site_title = "江湖游戏后台"
admin.site.index_title = "运营管理"


class UserAdminChangeForm(UserChangeForm):
    """Validate manual ban transitions before UserAdmin persists changes."""

    request_user_id: int | None = None

    def clean(self):
        cleaned_data = super().clean()
        ban_status = cleaned_data.get("ban_status")
        banned_until = cleaned_data.get("banned_until")
        if ban_status == User.BanStatus.TEMPORARY and banned_until is None:
            self.add_error("banned_until", "临时封禁必须设置封禁截止时间。")
        elif (
            ban_status == User.BanStatus.TEMPORARY
            and banned_until is not None
            and ("ban_status" in self.changed_data or "banned_until" in self.changed_data)
            and banned_until <= timezone.now()
        ):
            self.add_error("banned_until", "临时封禁截止时间必须晚于当前时间。")
        if ban_status and ban_status != User.BanStatus.NONE:
            is_staff = bool(cleaned_data.get("is_staff", getattr(self.instance, "is_staff", False)))
            is_superuser = bool(cleaned_data.get("is_superuser", getattr(self.instance, "is_superuser", False)))
            if is_staff or is_superuser:
                self.add_error("ban_status", "管理员/超级用户账号不受封禁拦截，禁止对其设置封禁状态。")
            elif self.request_user_id and self.instance.pk and int(self.instance.pk) == int(self.request_user_id):
                self.add_error("ban_status", "禁止封禁当前登录的管理员自身账号。")
        return cleaned_data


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
    form = UserAdminChangeForm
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

    def get_form(self, request, obj=None, change=False, **kwargs):
        base_form = super().get_form(request, obj=obj, change=change, **kwargs)
        request_user_id = int(request.user.pk) if getattr(request.user, "pk", None) else None

        class RequestScopedUserChangeForm(base_form):  # type: ignore[valid-type, misc]
            pass

        RequestScopedUserChangeForm.request_user_id = request_user_id
        return RequestScopedUserChangeForm

    def save_model(self, request, obj: User, form, change: bool) -> None:
        if obj.ban_status == User.BanStatus.TEMPORARY and obj.banned_until is None:
            raise forms.ValidationError("临时封禁必须设置封禁截止时间。")
        if obj.ban_status != User.BanStatus.NONE:
            if obj.is_staff or obj.is_superuser:
                raise forms.ValidationError("管理员/超级用户账号不受封禁拦截，禁止对其设置封禁状态。")
            if obj.pk and getattr(request.user, "pk", None) and int(obj.pk) == int(request.user.pk):
                raise forms.ValidationError("禁止封禁当前登录的管理员自身账号。")

        previous_ban_status: str = str(User.BanStatus.NONE)
        previous_banned_until = None
        previous_ban_reason = ""
        previous_anti_alt_exempt = False
        now = timezone.now()
        should_kick = False
        unbanned_without_exempt = False

        with transaction.atomic():
            if change and obj.pk:
                prev_row = (
                    User.objects.select_for_update()
                    .filter(pk=obj.pk)
                    .values("ban_status", "banned_until", "ban_reason", "anti_alt_exempt")
                    .first()
                )
                if prev_row is not None:
                    previous_ban_status = str(prev_row["ban_status"] or User.BanStatus.NONE)
                    previous_banned_until = prev_row["banned_until"]
                    previous_ban_reason = str(prev_row["ban_reason"] or "")
                    previous_anti_alt_exempt = bool(prev_row["anti_alt_exempt"])

            if obj.ban_status == User.BanStatus.NONE:
                obj.banned_until = None
                obj.ban_reason = ""
            elif obj.ban_status == User.BanStatus.PERMANENT:
                obj.banned_until = None

            super().save_model(request, obj, form, change)

            if not obj.pk:
                return

            ban_status_changed = previous_ban_status != obj.ban_status
            temp_expiry_changed = (
                previous_ban_status == User.BanStatus.TEMPORARY
                and obj.ban_status == User.BanStatus.TEMPORARY
                and previous_banned_until != obj.banned_until
            )
            reason_only_changed = (
                previous_ban_status in (User.BanStatus.TEMPORARY, User.BanStatus.PERMANENT)
                and obj.ban_status == previous_ban_status
                and previous_banned_until == obj.banned_until
                and previous_ban_reason != (obj.ban_reason or "")
            )
            exempt_newly_granted = (not previous_anti_alt_exempt) and bool(obj.anti_alt_exempt)
            active_ban_types = (
                AccountSanction.ActionType.ALT_BAN,
                AccountSanction.ActionType.MAIN_TEMP_BAN,
                AccountSanction.ActionType.MANUAL_BAN,
            )

            if previous_ban_status != User.BanStatus.NONE and obj.ban_status == User.BanStatus.NONE:
                AccountSanction.objects.filter(
                    user_id=obj.pk,
                    status=AccountSanction.Status.ACTIVE,
                    action_type__in=active_ban_types,
                ).update(
                    status=AccountSanction.Status.RESTORED,
                    restored_at=now,
                    restored_by=request.user,
                    restore_note="管理员在用户编辑页解除封禁",
                )
                if obj.anti_alt_exempt:
                    revoke_restrictions_for_users([int(obj.pk)], include_external=True, now=now)
                unbanned_without_exempt = not bool(obj.anti_alt_exempt)
            elif reason_only_changed:
                # Preserve the existing sanction type and cluster linkage on metadata-only reason edits.
                latest_active = (
                    AccountSanction.objects.filter(
                        user_id=obj.pk,
                        status=AccountSanction.Status.ACTIVE,
                        action_type__in=active_ban_types,
                    )
                    .order_by("-starts_at", "-id")
                    .first()
                )
                if latest_active is not None:
                    latest_active.reason = (obj.ban_reason or latest_active.reason)[:255]
                    latest_active.save(update_fields=("reason",))
            elif obj.ban_status == User.BanStatus.NONE and exempt_newly_granted:
                revoke_restrictions_for_users([int(obj.pk)], include_external=True, now=now)
            elif obj.ban_status != User.BanStatus.NONE and (ban_status_changed or temp_expiry_changed):
                if previous_ban_status != User.BanStatus.NONE:
                    transition_note = (
                        "管理员更新临时封禁截止时间"
                        if temp_expiry_changed
                        else f"管理员将封禁状态从 {previous_ban_status} 变更为 {obj.ban_status}"
                    )
                    AccountSanction.objects.filter(
                        user_id=obj.pk,
                        status=AccountSanction.Status.ACTIVE,
                        action_type__in=active_ban_types,
                    ).update(
                        status=AccountSanction.Status.RESTORED,
                        restored_at=now,
                        restored_by=request.user,
                        restore_note=transition_note[:255],
                    )
                AccountSanction.objects.create(
                    user=obj,
                    action_type=AccountSanction.ActionType.MANUAL_BAN,
                    status=AccountSanction.Status.ACTIVE,
                    reason=(obj.ban_reason or "管理员后台手动封禁")[:255],
                    starts_at=now,
                    expires_at=obj.banned_until if obj.ban_status == User.BanStatus.TEMPORARY else None,
                    is_auto=False,
                    created_by=request.user,
                )
                should_kick = True

        if unbanned_without_exempt and getattr(request, "_messages", None) is not None:
            self.message_user(
                request,
                "提示：已解除封禁但未勾选防小号豁免白名单，若仍存在多账号信号可能再次触发监控。",
                level=messages.WARNING,
            )
        if should_kick:
            kicked = invalidate_user_sessions(int(obj.pk))
            if not kicked:
                logger.error("Failed to invalidate sessions after manual admin ban: user_id=%s", obj.pk)
                if getattr(request, "_messages", None) is not None:
                    self.message_user(
                        request,
                        f"警告：账号「{obj.username}」已封禁，但即时踢线失败，请检查缓存/数据库状态。",
                        level=messages.WARNING,
                    )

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
            changed = restore_user_account(
                target_user,
                admin_user=request.user,
                restore_note=restore_note,
                grant_exempt=grant_exempt,
                clear_warnings=clear_warnings,
            )
            if changed:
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
            else:
                self.message_user(
                    request,
                    f"账号「{target_user.username}」当前未处于封禁状态，无需解除封禁。",
                    level=messages.INFO,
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


def _build_cluster_member_profiles(member_user_ids: Any) -> list[dict[str, Any]]:
    ids = [
        int(uid)
        for uid in (member_user_ids or [])[:100]
        if not isinstance(uid, bool) and re.fullmatch(r"[0-9]{1,18}", str(uid))
    ]
    if not ids:
        return []
    users = User.objects.filter(id__in=ids).order_by("date_joined", "id").only("id", "username", "date_joined", "email")
    return [
        {
            "user_id": u.pk,
            "username": u.username,
            "date_joined": u.date_joined.isoformat() if u.date_joined else None,
            "email_domain": mask_email_domain(u.email),
        }
        for u in users
    ]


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
    search_fields = (
        "cluster_key",
        "primary_user__username",
        "primary_user__email",
        "sanctions__user__username",
        "sanctions__user__email",
    )

    def get_search_results(self, request, queryset, search_term):
        qs, use_distinct = super().get_search_results(request, queryset, search_term)
        term = (search_term or "").strip()
        if not term:
            return qs, use_distinct
        if re.fullmatch(r"[0-9]{1,18}", term):
            uid = int(term)
            return (qs | queryset.filter(Q(primary_user_id=uid) | Q(sanctions__user_id=uid))).distinct(), True
        return qs.distinct() if use_distinct else qs, use_distinct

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
        payload = dict(obj.evidence_summary or {})
        payload["member_profiles"] = _build_cluster_member_profiles(obj.member_user_ids)
        pretty = json.dumps(payload, ensure_ascii=False, indent=2)
        return format_html('<pre style="white-space: pre-wrap; max-width: 900px;">{}</pre>', pretty)

    @admin.action(description="一键恢复选中团伙全部已封账号并标记误报豁免")
    def restore_selected_clusters(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        total_restored = 0
        exempt_marked_clusters = 0
        skipped_manual_clusters: list[str] = []
        for cluster in queryset:
            count, skipped_manual_ids, marked_exempt = restore_cluster_accounts_detailed(
                cluster,
                admin_user=request.user,
                restore_note=f"管理员在团伙看板一键恢复团伙 #{cluster.pk}（关系豁免组）",
                grant_exempt=False,
                clear_warnings=True,
            )
            total_restored += count
            if marked_exempt:
                exempt_marked_clusters += 1
                change_message = f"一键恢复团伙关联账号（共恢复 {count} 个）并标记误报豁免"
            else:
                skipped_str = ",".join(str(uid) for uid in skipped_manual_ids)
                skipped_manual_clusters.append(f"#{cluster.pk}({skipped_str})")
                change_message = (
                    f"部分恢复团伙关联账号（共恢复 {count} 个）；因存在活跃手动封禁账号 {skipped_str}，未标记团伙豁免"
                )
            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(AltDetectionCluster).pk,
                object_id=str(cluster.pk),
                object_repr=str(cluster)[:200],
                action_flag=CHANGE,
                change_message=change_message[:255],
            )
        if skipped_manual_clusters:
            self.message_user(
                request,
                (
                    f"已恢复 {total_restored} 个已封禁账号（{exempt_marked_clusters} 个团伙标记豁免）；"
                    f"以下团伙存在活跃手动封禁成员，已跳过且未标记整个团伙豁免：{'、'.join(skipped_manual_clusters)}。"
                ),
                level=messages.WARNING,
            )
        else:
            self.message_user(
                request,
                f"已将 {exempt_marked_clusters} 个团伙标记为豁免，并恢复 {total_restored} 个已封禁账号。",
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


class AntiAltExemptGroupMemberInline(admin.TabularInline):
    model = AntiAltExemptGroupMember
    extra = 1
    raw_id_fields = ("user",)
    readonly_fields = ("created_at",)


@admin.register(AntiAltExemptGroup)
class AntiAltExemptGroupAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "label",
        "source_cluster_key",
        "is_active",
        "member_count_display",
        "expires_at",
        "created_by",
        "created_at",
    )
    list_filter = ("is_active", "expires_at", "created_at")
    list_select_related = ("created_by",)
    raw_id_fields = ("created_by",)
    search_fields = ("label", "source_cluster_key", "note", "members__user__username")
    inlines = (AntiAltExemptGroupMemberInline,)

    @admin.display(description="成员数")
    def member_count_display(self, obj: AntiAltExemptGroup) -> int:
        return obj.members.count()


@admin.register(AccountBanAppeal)
class AccountBanAppealAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "reason_category",
        "status",
        "sanction",
        "cluster_key",
        "reviewed_by",
        "created_at",
        "reviewed_at",
    )
    list_filter = ("status", "reason_category", "created_at")
    list_select_related = ("user", "sanction", "reviewed_by")
    raw_id_fields = ("user", "sanction", "reviewed_by")
    search_fields = ("user__username", "user__email", "cluster_key", "player_note", "resolution_note")
    readonly_fields = (
        "user",
        "sanction",
        "cluster_key",
        "reason_category",
        "player_note",
        "status",
        "cluster_evidence_card",
        "sanction_snapshot_card",
        "reviewed_by",
        "reviewed_at",
        "created_at",
        "updated_at",
    )
    actions = ("approve_selected_appeals", "reject_selected_appeals")

    def has_add_permission(self, request) -> bool:
        return False

    @admin.display(description="一屏判案卡：团伙双轴证据摘要")
    def cluster_evidence_card(self, obj: AccountBanAppeal) -> str:
        cluster = None
        if obj.sanction_id and obj.sanction and obj.sanction.cluster_id:
            cluster = obj.sanction.cluster
        elif obj.cluster_key:
            cluster = (
                AltDetectionCluster.objects.filter(cluster_key=obj.cluster_key)
                .order_by("-enforced_at", "-detected_at", "-id")
                .first()
            )
        if cluster is None:
            return "无关联检出团伙记录"
        summary = cluster.evidence_summary or {}
        card = {
            "cluster_id": cluster.pk,
            "cluster_status": cluster.get_status_display(),
            "evidence_level": cluster.evidence_level,
            "rule_version": summary.get("rule_version", ""),
            "identity_score": summary.get("identity_score"),
            "behavior_score": summary.get("behavior_score"),
            "recommended_tier": summary.get("recommended_tier"),
            "mentor_gift_filtered": summary.get("mentor_gift_filtered"),
            "confidence_score": cluster.confidence_score,
            "edge_density": summary.get("edge_density"),
            "downgraded_reason": summary.get("downgraded_reason"),
            "member_user_ids": cluster.member_user_ids,
            "member_profiles": _build_cluster_member_profiles(cluster.member_user_ids),
            "banned_alt_user_ids": cluster.banned_alt_user_ids,
            "edges": summary.get("edges", []),
        }
        pretty = json.dumps(card, ensure_ascii=False, indent=2)
        return format_html('<pre style="white-space: pre-wrap; max-width: 900px;">{}</pre>', pretty)

    @admin.display(description="处罚快照")
    def sanction_snapshot_card(self, obj: AccountBanAppeal) -> str:
        sanction = obj.sanction
        if sanction is None:
            return "无关联处罚记录"
        payload = {
            "sanction_id": sanction.pk,
            "action_type": sanction.get_action_type_display(),
            "status": sanction.get_status_display(),
            "reason": sanction.reason,
            "starts_at": sanction.starts_at.isoformat() if sanction.starts_at else None,
            "expires_at": sanction.expires_at.isoformat() if sanction.expires_at else None,
            "evidence_snapshot": sanction.evidence_snapshot or {},
        }
        pretty = json.dumps(payload, ensure_ascii=False, indent=2)
        return format_html('<pre style="white-space: pre-wrap; max-width: 900px;">{}</pre>', pretty)

    @admin.action(description="通过选中申诉（解封并建立关系豁免组）")
    def approve_selected_appeals(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        approved = 0
        restored_users = 0
        blocked_manual = 0
        superseded = 0
        already_processed = 0
        for appeal in queryset:
            ok, count, outcome = approve_ban_appeal_detailed(
                appeal,
                reviewer=request.user,
                resolution_note=f"管理员在申诉列表通过申诉 #{appeal.pk}",
            )
            if ok:
                approved += 1
                restored_users += count
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(AccountBanAppeal).pk,
                    object_id=str(appeal.pk),
                    object_repr=str(appeal)[:200],
                    action_flag=CHANGE,
                    change_message=f"通过申诉 #{appeal.pk}，恢复 {count} 个账号并创建关系豁免组",
                )
            elif outcome == "blocked_manual_ban":
                blocked_manual += 1
            elif outcome == "superseded_by_other_ban":
                superseded += 1
            else:
                already_processed += 1
        if blocked_manual or superseded:
            details: list[str] = []
            if blocked_manual:
                details.append(f"{blocked_manual} 条因申诉人存在活跃手动封禁被拦截")
            if superseded:
                details.append(f"{superseded} 条因存在其他团伙/新处罚被拦截")
            if already_processed:
                details.append(f"{already_processed} 条非待处理状态已跳过")
            self.message_user(
                request,
                f"已通过 {approved} 条申诉（恢复 {restored_users} 个账号）；未通过：{'，'.join(details)}。",
                level=messages.WARNING,
            )
        elif approved == 0 and already_processed:
            self.message_user(
                request,
                f"未通过任何申诉：{already_processed} 条非待处理状态已跳过。",
                level=messages.INFO,
            )
        else:
            self.message_user(
                request,
                f"已通过 {approved} 条申诉，恢复 {restored_users} 个账号并建立关系豁免组。",
                level=messages.SUCCESS,
            )

    @admin.action(description="驳回选中申诉")
    def reject_selected_appeals(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        rejected = 0
        for appeal in queryset:
            if reject_ban_appeal(
                appeal,
                reviewer=request.user,
                resolution_note=f"管理员在申诉列表驳回申诉 #{appeal.pk}",
            ):
                rejected += 1
                LogEntry.objects.create(
                    user_id=request.user.pk,
                    content_type_id=ContentType.objects.get_for_model(AccountBanAppeal).pk,
                    object_id=str(appeal.pk),
                    object_repr=str(appeal)[:200],
                    action_flag=CHANGE,
                    change_message=f"驳回申诉 #{appeal.pk}",
                )
        self.message_user(request, f"已驳回 {rejected} 条申诉。", level=messages.SUCCESS)


@admin.register(AntiAltSoftRestriction)
class AntiAltSoftRestrictionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user_a",
        "user_b",
        "restriction_type",
        "status",
        "cluster_key",
        "rule_version",
        "expires_at",
        "created_at",
        "updated_at",
    )
    list_filter = ("restriction_type", "status", "expires_at", "created_at")
    list_select_related = ("user_a", "user_b")
    raw_id_fields = ("user_a", "user_b")
    search_fields = ("user_a__username", "user_b__username", "cluster_key")
    readonly_fields = (
        "cluster_key",
        "user_a",
        "user_b",
        "restriction_type",
        "rule_version",
        "reason",
        "status",
        "expires_at",
        "created_at",
        "updated_at",
    )
    actions = ("revoke_selected_restrictions",)

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_search_results(self, request, queryset, search_term):
        qs, use_distinct = super().get_search_results(request, queryset, search_term)
        term = (search_term or "").strip()
        if not term:
            return qs, use_distinct
        if re.fullmatch(r"[0-9]{1,18}", term):
            uid = int(term)
            return (qs | queryset.filter(Q(user_a_id=uid) | Q(user_b_id=uid))).distinct(), True
        return qs.distinct() if use_distinct else qs, use_distinct

    @admin.action(description="撤销选中生效中的软隔离限制")
    def revoke_selected_restrictions(self, request, queryset) -> None:
        if not self.has_change_permission(request):
            raise PermissionDenied
        now = timezone.now()
        content_type_id = ContentType.objects.get_for_model(AntiAltSoftRestriction).pk
        revoked = 0
        skipped = 0
        for restriction in queryset.select_related("user_a", "user_b").order_by("pk"):
            with transaction.atomic():
                updated = AntiAltSoftRestriction.objects.filter(
                    pk=restriction.pk,
                    status=AntiAltSoftRestriction.Status.ACTIVE,
                ).update(
                    status=AntiAltSoftRestriction.Status.REVOKED,
                    updated_at=now,
                )
                if updated:
                    revoked += 1
                    LogEntry.objects.create(
                        user_id=request.user.pk,
                        content_type_id=content_type_id,
                        object_id=str(restriction.pk),
                        object_repr=str(restriction)[:200],
                        action_flag=CHANGE,
                        change_message=(
                            f"管理员撤销软隔离限制 #{restriction.pk}"
                            f"（{restriction.restriction_type}: {restriction.user_a_id},{restriction.user_b_id}）"
                        ),
                    )
                else:
                    skipped += 1
        if revoked and skipped:
            self.message_user(
                request,
                f"已撤销 {revoked} 条生效中的软隔离限制（跳过 {skipped} 条非生效状态记录）。",
                level=messages.SUCCESS,
            )
        elif revoked:
            self.message_user(
                request,
                f"已撤销 {revoked} 条生效中的软隔离限制。",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"未撤销任何软隔离限制（跳过 {skipped} 条非生效状态记录）。",
                level=messages.INFO,
            )
