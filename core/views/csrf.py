"""自定义 CSRF 校验失败处理视图。

针对两类高频体验问题做安全兜底：
1. 已登录用户在玩家登录页因双击/旧页签提交过期表单 Token（首次登录已成功并轮换了
   csrftoken Cookie）时，安全重定向至目标页或首页，避免误弹 403。
2. 其余场景保持严格 HTTP 403，按请求类型返回 JSON 错误或中文友好页面（带安全 GET
   重开链接，避免浏览器刷新重放旧 POST）。
"""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.exceptions import BadRequest, DisallowedHost, RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, HttpResponseRedirect, UnreadablePostError
from django.http.multipartparser import MultiPartParserError
from django.middleware.csrf import REASON_NO_CSRF_COOKIE
from django.shortcuts import resolve_url
from django.template import loader
from django.urls import NoReverseMatch, reverse
from django.utils.cache import add_never_cache_headers

from core.utils.http import is_json_request, normalize_safe_relative_url, resolve_safe_return_url
from core.utils.responses import json_error

_STALE_POST_TOKEN_REASON = "CSRF token from POST incorrect."
_JSON_CSRF_ERROR_MESSAGE = "页面状态已过期，请刷新页面后重试。"
_MAX_LOGIN_CSRF_POST_BYTES = 64 * 1024
_POST_PARSE_ERRORS = (
    UnreadablePostError,
    MultiPartParserError,
    RequestDataTooBig,
    TooManyFieldsSent,
    TooManyFilesSent,
    BadRequest,
)
_GET_PARSE_ERRORS = (TooManyFieldsSent, BadRequest)


def _safe_reverse(view_name: str, fallback: str) -> str:
    try:
        return reverse(view_name)
    except NoReverseMatch:
        return fallback


def _get_allowed_hosts(request: HttpRequest) -> set[str]:
    try:
        return {request.get_host()}
    except DisallowedHost:
        return set()


def _safe_get_value(request: HttpRequest, key: str) -> str:
    try:
        return str(request.GET.get(key, "") or "")
    except _GET_PARSE_ERRORS:
        return ""


def _can_safely_read_login_post(request: HttpRequest) -> bool:
    if request.method != "POST":
        return False
    content_type = str(getattr(request, "content_type", "") or "").lower()
    if content_type and content_type not in {"application/x-www-form-urlencoded", "multipart/form-data"}:
        return False
    raw_length = (getattr(request, "META", None) or {}).get("CONTENT_LENGTH")
    if raw_length is not None and raw_length != "":
        try:
            if int(raw_length) > _MAX_LOGIN_CSRF_POST_BYTES:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _safe_post_value(request: HttpRequest, key: str) -> str:
    if not _can_safely_read_login_post(request):
        return ""
    try:
        return str(request.POST.get(key, "") or "")
    except _POST_PARSE_ERRORS:
        return ""


def _extract_safe_next_url(
    request: HttpRequest,
    *,
    excluded_paths: set[str],
    allow_post: bool = False,
) -> str:
    raw_next = ((_safe_post_value(request, "next") if allow_post else "") or _safe_get_value(request, "next")).strip()
    if not raw_next:
        return ""
    allowed_hosts = _get_allowed_hosts(request)
    target = normalize_safe_relative_url(
        raw_next,
        allowed_hosts=allowed_hosts,
        require_https=request.is_secure(),
    )
    if not target:
        return ""
    target_path = urlsplit(target).path or "/"
    if target_path in excluded_paths:
        return ""
    return target


def _wants_json_csrf_response(request: HttpRequest) -> bool:
    path = str(getattr(request, "path", "") or "")
    content_type = str(getattr(request, "content_type", "") or "").lower()
    return is_json_request(request) or "/api/" in path or content_type == "application/json"


def _build_login_retry_url(request: HttpRequest, login_path: str, *, allow_post: bool = False) -> str:
    safe_next = _extract_safe_next_url(request, excluded_paths={login_path}, allow_post=allow_post)
    if safe_next:
        return f"{login_path}?{urlencode({'next': safe_next})}"
    return login_path


def _resolve_retry_url(
    request: HttpRequest,
    *,
    is_login_page: bool,
    login_path: str,
    home_url: str,
    allow_post: bool = False,
) -> str:
    if is_login_page:
        return _build_login_retry_url(request, login_path, allow_post=allow_post)
    try:
        return resolve_safe_return_url(request, fallback_url=home_url)
    except (DisallowedHost, TooManyFieldsSent, BadRequest):
        return home_url


def csrf_failure(
    request: HttpRequest,
    reason: str = "",
    template_name: str = "403_csrf.html",
) -> HttpResponse:
    player_login_path = _safe_reverse("accounts:login", "/accounts/login/")
    admin_login_path = _safe_reverse("admin:login", "/admin/login/")
    home_url = resolve_url(getattr(settings, "LOGIN_REDIRECT_URL", "/"))

    user = getattr(request, "user", None)
    is_authenticated = bool(user and getattr(user, "is_authenticated", False))
    request_path = str(getattr(request, "path", "") or "")
    is_stale_post_token = reason == _STALE_POST_TOKEN_REASON

    # 仅针对玩家登录页的「已登录 + 旧表单 Token 失效」场景做安全跳转（典型触发为双击或旧页签重复提交）。
    # 跨站 Origin/Referer 失败、缺失 Cookie/Token、后台登录及所有业务写操作一律保持严格 403。
    if (
        request.method == "POST"
        and request_path == player_login_path
        and is_authenticated
        and is_stale_post_token
        and not _wants_json_csrf_response(request)
    ):
        target_url = _extract_safe_next_url(request, excluded_paths={player_login_path}, allow_post=True) or home_url
        response: HttpResponse = HttpResponseRedirect(target_url)
        add_never_cache_headers(response)
        return response

    if _wants_json_csrf_response(request):
        response = json_error(_JSON_CSRF_ERROR_MESSAGE, status=403)
        add_never_cache_headers(response)
        return response

    is_login_page = request_path in {player_login_path, admin_login_path}
    retry_url = _resolve_retry_url(
        request,
        is_login_page=is_login_page,
        login_path=request_path if is_login_page else player_login_path,
        home_url=home_url,
        allow_post=is_stale_post_token,
    )
    context = {
        "is_login_page": is_login_page,
        "no_cookie": reason == REASON_NO_CSRF_COOKIE,
        "retry_url": retry_url,
        "home_url": home_url,
        "debug": settings.DEBUG,
        "reason": reason,
    }
    # 不传入 request，避免 403 拒绝路径触发业务 context processor 的数据库或缓存查询。
    body = loader.get_template(template_name).render(context)
    response = HttpResponseForbidden(body, content_type="text/html; charset=utf-8")
    add_never_cache_headers(response)
    return response
