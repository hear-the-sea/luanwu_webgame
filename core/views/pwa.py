"""根路径 PWA 与站标静态资产分发视图（用于本地开发与无边缘静态路由兜底）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, HttpResponseNotModified
from django.utils.http import parse_etags
from django.views.decorators.http import require_http_methods

_ASSET_CACHE: dict[str, tuple[int, bytes, str]] = {}


def _strip_weak_etag_prefix(tag: str) -> str:
    stripped = tag.strip()
    if stripped.startswith(("W/", "w/")):
        return stripped[2:].strip()
    return stripped


def _if_none_match_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    if header_value.strip() == "*":
        return True
    target = _strip_weak_etag_prefix(etag)
    return any(_strip_weak_etag_prefix(candidate) == target for candidate in parse_etags(header_value))


def _load_static_asset(*relative_parts: str) -> tuple[bytes, str] | None:
    asset_path = Path(settings.BASE_DIR).joinpath("static", *relative_parts)
    try:
        mtime_ns = asset_path.stat().st_mtime_ns
    except OSError:
        return None
    cache_key = str(asset_path)
    cached = _ASSET_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1], cached[2]
    try:
        content = asset_path.read_bytes()
    except OSError:
        return None
    etag = f'"{hashlib.sha256(content).hexdigest()[:16]}"'
    _ASSET_CACHE[cache_key] = (mtime_ns, content, etag)
    return content, etag


@require_http_methods(["GET", "HEAD"])
def service_worker_view(request: HttpRequest) -> HttpResponse:
    loaded = _load_static_asset("js", "sw.js")
    if loaded is None:
        return HttpResponseNotFound("Service worker not found.")
    content, etag = loaded
    if _if_none_match_matches(request.META.get("HTTP_IF_NONE_MATCH"), etag):
        response: HttpResponse = HttpResponseNotModified()
    else:
        response = HttpResponse(content, content_type="application/javascript; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    response["ETag"] = etag
    return response


@require_http_methods(["GET", "HEAD"])
def favicon_view(request: HttpRequest) -> HttpResponse:
    loaded = _load_static_asset("images", "favicon.ico")
    if loaded is None:
        return HttpResponseNotFound("Favicon not found.")
    content, etag = loaded
    if _if_none_match_matches(request.META.get("HTTP_IF_NONE_MATCH"), etag):
        response: HttpResponse = HttpResponseNotModified()
    else:
        response = HttpResponse(content, content_type="image/x-icon")
    response["Cache-Control"] = "public, max-age=86400"
    response["ETag"] = etag
    return response
