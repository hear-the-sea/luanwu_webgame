"""根路径 Service Worker 分发视图（用于本地开发与无边缘静态路由兜底）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, HttpResponseNotModified
from django.views.decorators.http import require_http_methods

_SW_CACHE: dict[str, tuple[int, bytes, str]] = {}


def _load_service_worker_asset() -> tuple[bytes, str] | None:
    asset_path = Path(settings.BASE_DIR) / "static" / "js" / "sw.js"
    try:
        mtime_ns = asset_path.stat().st_mtime_ns
    except OSError:
        return None
    cached = _SW_CACHE.get(str(asset_path))
    if cached is not None and cached[0] == mtime_ns:
        return cached[1], cached[2]
    try:
        content = asset_path.read_bytes()
    except OSError:
        return None
    etag = f'"{hashlib.sha256(content).hexdigest()[:16]}"'
    _SW_CACHE[str(asset_path)] = (mtime_ns, content, etag)
    return content, etag


@require_http_methods(["GET", "HEAD"])
def service_worker_view(request: HttpRequest) -> HttpResponse:
    loaded = _load_service_worker_asset()
    if loaded is None:
        return HttpResponseNotFound("Service worker not found.")
    content, etag = loaded
    if request.META.get("HTTP_IF_NONE_MATCH") == etag:
        response: HttpResponse = HttpResponseNotModified()
    else:
        response = HttpResponse(content, content_type="application/javascript; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    response["ETag"] = etag
    return response
