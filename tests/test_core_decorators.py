from __future__ import annotations

import json

import pytest
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import DatabaseError
from django.test import RequestFactory

from core.utils.view_error_mapping import action_error_response, flash_view_error


def test_flash_view_error_database_error_degrades_with_message():
    request = RequestFactory().get("/some-page")
    setattr(request, "session", {})
    setattr(request, "_messages", FallbackStorage(request))

    flash_view_error(
        request,
        DatabaseError("db down"),
        log_message="db failed",
    )

    messages = [str(message) for message in request._messages]
    assert any("操作失败，请稍后重试" in message for message in messages)


def test_flash_view_error_programming_error_bubbles_up():
    request = RequestFactory().get("/some-page")
    setattr(request, "session", {})
    setattr(request, "_messages", FallbackStorage(request))

    with pytest.raises(RuntimeError, match="boom"):
        flash_view_error(
            request,
            RuntimeError("boom"),
            log_message="runtime failed",
        )


def test_action_error_response_database_error_returns_generic_json():
    request = RequestFactory().post("/some-page")

    response = action_error_response(
        request,
        DatabaseError("db down"),
        is_ajax=True,
        redirect_to="/fallback",
        fallback_status=500,
        log_message="db failed",
    )

    assert response.status_code == 500
    assert json.loads(response.content)["error"] == "操作失败，请稍后重试"


def test_action_error_response_programming_error_bubbles_up():
    request = RequestFactory().post("/some-page")

    with pytest.raises(RuntimeError, match="boom"):
        action_error_response(
            request,
            RuntimeError("boom"),
            is_ajax=True,
            redirect_to="/fallback",
            fallback_status=500,
            log_message="runtime failed",
        )
