"""定时/手动全站维护拦截中间件：仅放行白名单管理员、健康检查与管理登录入口。"""

from __future__ import annotations

from typing import Callable

from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string

from core.maintenance import (
    build_maintenance_error_message,
    get_maintenance_display_config,
    get_maintenance_template_context,
    is_maintenance_bypass_user,
    is_maintenance_exempt_path,
    is_site_maintenance_active,
)
from core.utils.http import is_json_request
from core.utils.responses import json_error

_MAINTENANCE_TEMPLATE_NAME = "maintenance.html"


def _wants_json_maintenance_response(request: HttpRequest) -> bool:
    if request.headers.get("X-Partial-Navigation") == "1":
        # 局部导航请求返回 503 HTML 即可触发前端回退为整页跳转，从而展示完整维护公告页。
        return False
    path = str(getattr(request, "path", "") or "")
    content_type = str(getattr(request, "content_type", "") or "").lower()
    return is_json_request(request) or "/api/" in path or content_type == "application/json"


def _build_maintenance_response(request: HttpRequest) -> HttpResponse:
    if _wants_json_maintenance_response(request):
        cfg = get_maintenance_display_config()
        response: HttpResponse = json_error(
            build_maintenance_error_message(),
            status=503,
            include_message=True,
            maintenance=True,
            reopen_display=cfg["reopen_display"],
            new_url=cfg["new_url"],
            new_domain=cfg["new_domain"],
            legacy_domain=cfg["legacy_domain"],
        )
    else:
        # 故意不传 request，避免触发业务 context processors 产生额外数据库/缓存查询。
        html = render_to_string(
            _MAINTENANCE_TEMPLATE_NAME,
            context=get_maintenance_template_context(request),
        )
        response = HttpResponse(
            html,
            status=503,
            content_type="text/html; charset=utf-8",
        )
    response["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response["Pragma"] = "no-cache"
    return response


class SiteMaintenanceMiddleware:
    """维护模式激活时拦截普通玩家与游客请求，仅放行 admin 及必要系统入口。"""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not is_site_maintenance_active():
            return self.get_response(request)

        user = getattr(request, "user", None)
        if is_maintenance_bypass_user(user):
            return self.get_response(request)

        if is_maintenance_exempt_path(getattr(request, "path", ""), user=user):
            return self.get_response(request)

        return _build_maintenance_response(request)


__all__ = ["SiteMaintenanceMiddleware"]
