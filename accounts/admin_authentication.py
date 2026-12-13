from typing import Any

from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.exceptions import ValidationError

from .backends import resolve_login_throttle_username
from .login_throttle import check_login_attempts, clear_login_attempts, record_failed_attempt


class ThrottledAdminAuthenticationForm(AdminAuthenticationForm):
    """后台与玩家登录共用账号、IP 失败计数及降级锁。"""

    def clean(self) -> dict[str, Any]:
        if self.request is None:
            raise ValidationError("登录请求无效，请刷新后重试", code="invalid_request")
        raw_identifier = self.cleaned_data.get("username") or (self.data.get("username", "") or "").strip()
        throttle_username = resolve_login_throttle_username(raw_identifier)
        locked, _remaining = check_login_attempts(self.request, throttle_username)
        if locked:
            raise ValidationError("登录尝试次数过多，请稍后再试", code="too_many_attempts")
        try:
            cleaned_data = super().clean()
        except ValidationError:
            record_failed_attempt(self.request, throttle_username)
            raise
        user = self.get_user()
        if user is None:
            # 必填字段错误同样计入 IP 桶，不能借畸形提交绕过限制。
            record_failed_attempt(self.request, throttle_username)
        else:
            # AdminAuthenticationForm 已校验 is_active/is_staff；成功仍保留 IP 桶。
            resolved_user = resolve_login_throttle_username(getattr(user, "username", "") or raw_identifier)
            clear_login_attempts(self.request, resolved_user, clear_ip=False)
        return cleaned_data
