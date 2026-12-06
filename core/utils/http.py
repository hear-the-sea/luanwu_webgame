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
        if not raw_url:
            continue
        if not url_has_allowed_host_and_scheme(
            raw_url,
            allowed_hosts=allowed_hosts,
            require_https=require_https,
        ):
            continue
        parsed = urlsplit(raw_url)
        target_path = parsed.path or "/"
        if target_path == current_path:
            continue
        if any(target_path.startswith(prefix) for prefix in excluded):
            continue
        target = f"{target_path}?{parsed.query}" if parsed.query else target_path
        if parsed.fragment:
            target = f"{target}#{parsed.fragment}"
        return target
    return fallback_url
