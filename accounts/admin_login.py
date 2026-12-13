from typing import Any

from django import forms
from django.core.cache import cache
from django.core.validators import validate_ipv46_address

from .backends import resolve_login_throttle_username
from .login_throttle import (
    local_login_cache_delete,
    login_attempt_keys,
    login_lock_keys,
    normalize_login_throttle_username,
)


class LoginRestrictionsClearError(Exception):
    pass


class ClearLoginRestrictionsForm(forms.Form):
    username = forms.CharField(label="用户名或邮箱", required=False, max_length=254)
    # 保留原始 IPv6 写法，与登录请求中使用的 IP 缓存键一致。
    ip = forms.CharField(label="IP 地址", required=False, validators=[validate_ipv46_address])

    def clean_username(self) -> str:
        return normalize_login_throttle_username(self.cleaned_data["username"]) or ""

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        if not self.errors and not (cleaned_data.get("username") or cleaned_data.get("ip")):
            raise forms.ValidationError("请填写用户名/邮箱或 IP 地址。")
        return cleaned_data


def clear_login_restrictions(*, username: str = "", ip: str = "") -> None:
    if not username and not ip:
        raise ValueError("A username or IP address is required")
    usernames: list[str] = []
    if username:
        usernames.append(username)
        resolved = resolve_login_throttle_username(username)
        if resolved and normalize_login_throttle_username(resolved) != normalize_login_throttle_username(username):
            usernames.append(resolved)

    keys: list[str] = []
    if ip:
        ip_attempt_key, _ = login_attempt_keys(ip)
        ip_lock_key, _ = login_lock_keys(ip)
        keys.extend((ip_attempt_key, ip_lock_key))
    for target_username in usernames:
        _, attempt_key = login_attempt_keys(ip, target_username)
        _, lock_key = login_lock_keys(ip, target_username)
        if attempt_key:
            keys.append(attempt_key)
        if lock_key:
            keys.append(lock_key)

    # 管理操作必须向调用方报告缓存异常，不能沿用登录流程的静默降级删除。
    cache.delete_many(keys)
    if cache.get_many(keys):
        raise LoginRestrictionsClearError("Login restriction keys remain after deletion")
    for key in keys:
        local_login_cache_delete(key)
