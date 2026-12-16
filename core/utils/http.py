from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from django.http import HttpRequest
from django.utils.http import url_has_allowed_host_and_scheme


def is_ajax_request(request: HttpRequest) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def accepts_json(request: HttpRequest) -> bool:
    return "application/json" in request.headers.get("Accept", "").lower()


def is_json_request(request: HttpRequest) -> bool:
    return accepts_json(request) or is_ajax_request(request)


def normalize_safe_relative_url(
    raw_url: str,
    *,
    allowed_hosts: set[str],
    require_https: bool,
) -> str:
    """将同站 URL 规范化为相对路径，阻止剥离协议/域名后出现 `//evil` 或 `/\\evil` 开放重定向。"""
    candidate = (raw_url or "").strip()
    if not candidate or not allowed_hosts:
        return ""
    if not url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts=allowed_hosts,
        require_https=require_https,
    ):
        return ""
    parsed = urlsplit(candidate)
    target_path = parsed.path or "/"
    # 剥离 scheme/netloc 后若路径不是单一 `/` 开头（如 `//evil.com`、`/\evil.com` 或无前导斜杠相对路径），
    # 浏览器会将其解析为站外协议相对地址或意外相对跳转，必须拒绝。
    if not target_path.startswith("/") or target_path.startswith(("//", "/\\")):
        return ""
    target = f"{target_path}?{parsed.query}" if parsed.query else target_path
    if parsed.fragment:
        target = f"{target}#{parsed.fragment}"
    if not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts=allowed_hosts,
        require_https=require_https,
    ):
        return ""
    return target


def resolve_safe_return_url(
    request: HttpRequest,
    *,
    fallback_url: str,
    excluded_prefixes: Iterable[str] = (),
) -> str:
    """统一安全解析详情/战报页的「返回上一页」目标，防开放重定向与父子页循环跳转。"""
    allowed_hosts = {request.get_host()}
    require_https = request.is_secure()
    current_path = request.path
    excluded = tuple(prefix for prefix in excluded_prefixes if prefix)

    candidates = (
        (request.GET.get("next") or "").strip(),
        (request.GET.get("back") or "").strip(),
        (request.META.get("HTTP_REFERER") or "").strip(),
    )
    for raw_url in candidates:
        target = normalize_safe_relative_url(
            raw_url,
            allowed_hosts=allowed_hosts,
            require_https=require_https,
        )
        if not target:
            continue
        target_path = urlsplit(target).path or "/"
        if target_path == current_path:
            continue
        if any(target_path.startswith(prefix) for prefix in excluded):
            continue
        return target
    return fallback_url
