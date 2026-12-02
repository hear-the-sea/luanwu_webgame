"""历史帮会图纸直领入口已下线（保留禁用视图以防外部误引用）。"""

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.views.decorators.http import require_POST


@login_required
@require_POST
def claim_blueprint_reward(request: HttpRequest, blueprint_key: str) -> HttpResponse:
    """该遗留直领接口无贡献消耗与审批流程，已永久关闭。"""
    raise Http404("该功能已下线")
