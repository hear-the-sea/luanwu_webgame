from __future__ import annotations

from django.test import RequestFactory

from core.utils.http import resolve_safe_return_url


def test_resolve_safe_return_url_prefers_same_origin_query_and_referer():
    rf = RequestFactory()
    req = rf.get(
        "/battle/report/99/",
        HTTP_REFERER="http://testserver/manor/arena/events/12/?round=2",
    )
    assert resolve_safe_return_url(req, fallback_url="/manor/messages/") == "/manor/arena/events/12/?round=2"

    req_with_next = rf.get(
        "/battle/report/99/?next=/manor/arena/ladder/",
        HTTP_REFERER="http://testserver/manor/messages/",
    )
    assert resolve_safe_return_url(req_with_next, fallback_url="/manor/messages/") == "/manor/arena/ladder/"


def test_resolve_safe_return_url_blocks_self_loop_child_prefix_and_external_hosts():
    rf = RequestFactory()

    # 阻止跨站恶意 Referer
    req_evil = rf.get("/battle/report/99/", HTTP_REFERER="https://evil.example/steal")
    assert resolve_safe_return_url(req_evil, fallback_url="/manor/arena/events/") == "/manor/arena/events/"

    # 阻止同路径分页/切换轮次产生的自循环
    req_self = rf.get(
        "/manor/arena/events/12/?round=2",
        HTTP_REFERER="http://testserver/manor/arena/events/12/?round=1",
    )
    assert resolve_safe_return_url(req_self, fallback_url="/manor/arena/events/") == "/manor/arena/events/"

    # 从子战报返回父赛事详情页时，跳过 /battle/report/ 避免父子页死循环
    req_from_child = rf.get(
        "/manor/arena/events/12/",
        HTTP_REFERER="http://testserver/battle/report/99/",
    )
    assert (
        resolve_safe_return_url(
            req_from_child,
            fallback_url="/manor/arena/events/",
            excluded_prefixes=("/battle/report/",),
        )
        == "/manor/arena/events/"
    )

    # 保留同源合法来源的锚点片段
    req_frag = rf.get(
        "/manor/arena/rings/events/7/",
        HTTP_REFERER="http://testserver/manor/arena/rings/#ring-east",
    )
    assert (
        resolve_safe_return_url(
            req_frag,
            fallback_url="/manor/arena/events/",
            excluded_prefixes=("/battle/report/",),
        )
        == "/manor/arena/rings/#ring-east"
    )
