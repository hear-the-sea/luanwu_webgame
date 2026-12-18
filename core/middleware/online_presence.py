from __future__ import annotations

from typing import Callable

from django.http import HttpRequest, HttpResponse

from gameplay.services.manor.activity import touch_real_manor_activity
from gameplay.services.online_presence import refresh_online_presence_from_request


class OnlinePresenceMiddleware:
    """Record authenticated user presence outside template rendering."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if not (
            user is not None
            and not getattr(user, "is_staff", False)
            and not getattr(user, "is_superuser", False)
            and hasattr(user, "is_currently_banned")
            and user.is_currently_banned()
        ):
            refresh_online_presence_from_request(user)
            touch_real_manor_activity(user, throttled=True)
        return self.get_response(request)
