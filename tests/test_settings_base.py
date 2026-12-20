from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from config.settings import base as base_settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("raw_value", "default", "expected"),
    [
        ("0.75", 0.5, 0.75),
        ("", 0.5, 0.5),
        ("not-a-number", 0.5, 0.5),
        ("inf", 0.5, 0.5),
    ],
)
def test_env_float_parsing(monkeypatch: pytest.MonkeyPatch, raw_value: str, default: float, expected: float):
    monkeypatch.setenv("TEST_FLOAT_ENV", raw_value)

    assert base_settings.env_float("TEST_FLOAT_ENV", default) == expected


def test_single_session_fail_open_defaults_to_false():
    assert base_settings.SINGLE_SESSION_FAIL_OPEN is False


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["manage.py", "test"], "True"),
        (["manage.py", "test", "accounts"], "True"),
        (["manage.py", "shell", "test"], "False"),
        (["manage.py", "check", "--tag", "test"], "False"),
    ],
)
def test_running_tests_only_matches_test_subcommand_argv1(argv: list[str], expected: str):
    code = "import sys; " f"sys.argv = {argv!r}; " "from config.settings import base; " "print(base.RUNNING_TESTS)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == expected


def test_bounded_retention_days_warns_and_clamps_above_max(monkeypatch: pytest.MonkeyPatch):
    cap = base_settings.MAX_RECORD_RETENTION_DAYS
    monkeypatch.setenv("TEST_RETENTION_DAYS", str(cap + 30))

    with pytest.warns(RuntimeWarning, match="clamping"):
        assert base_settings._bounded_retention_days("TEST_RETENTION_DAYS", cap) == cap


def test_bounded_retention_days_warns_and_clamps_below_min(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEST_RETENTION_DAYS", "0")

    with pytest.warns(RuntimeWarning, match="below minimum 3"):
        assert base_settings._bounded_retention_days("TEST_RETENTION_DAYS", 15, min_days=3) == 3


@pytest.mark.parametrize("raw_value", ["", "abc"])
def test_bounded_retention_days_rejects_non_integer(monkeypatch: pytest.MonkeyPatch, raw_value: str):
    monkeypatch.setenv("TEST_RETENTION_DAYS", raw_value)

    with pytest.raises(ValueError):
        base_settings._bounded_retention_days("TEST_RETENTION_DAYS", 15)


@pytest.mark.parametrize("raw_value", ["0", "-1", "nan", "inf", "-inf", "abc"])
def test_parse_game_time_multiplier_invalid_values(raw_value: str):
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value=raw_value,
            strict_mode=False,
            running_tests=False,
            allow_non_default=False,
        )
        == 1.0
    )
    with pytest.raises(ImproperlyConfigured, match="GAME_TIME_MULTIPLIER"):
        base_settings._parse_game_time_multiplier(
            raw_value=raw_value,
            strict_mode=True,
            running_tests=False,
            allow_non_default=False,
        )


def test_parse_game_time_multiplier_valid_and_override_paths():
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value="",
            strict_mode=True,
            running_tests=False,
            allow_non_default=False,
        )
        == 1.0
    )
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value="1.000",
            strict_mode=True,
            running_tests=False,
            allow_non_default=False,
        )
        == 1.0
    )
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value="10.0",
            strict_mode=False,
            running_tests=False,
            allow_non_default=False,
        )
        == 10.0
    )
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value="10.0",
            strict_mode=True,
            running_tests=False,
            allow_non_default=True,
        )
        == 10.0
    )
    assert (
        base_settings._parse_game_time_multiplier(
            raw_value="10.0",
            strict_mode=True,
            running_tests=True,
            allow_non_default=False,
        )
        == 1.0
    )
    with pytest.raises(RuntimeError, match="GAME_TIME_MULTIPLIER=10.0"):
        base_settings._parse_game_time_multiplier(
            raw_value="10.0",
            strict_mode=True,
            running_tests=False,
            allow_non_default=False,
        )


def test_validate_websocket_slot_ttls():
    base_settings._validate_websocket_slot_ttls(user_slot_ttl=30, ip_slot_ttl=120)
    base_settings._validate_websocket_slot_ttls(user_slot_ttl=89, ip_slot_ttl=30)

    with pytest.raises(RuntimeError, match="WebSocket IP connection slot TTL"):
        base_settings._validate_websocket_slot_ttls(user_slot_ttl=90, ip_slot_ttl=30)

    with pytest.raises(RuntimeError, match="WebSocket IP connection slot TTL"):
        base_settings._validate_websocket_slot_ttls(user_slot_ttl=360, ip_slot_ttl=120)


def test_email_resend_host_alone_selects_smtp_backend():
    import os

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("EMAIL_", "BREVO_"))}
    clean_env["EMAIL_HOST"] = ""
    clean_env["EMAIL_RESEND_HOST"] = "smtp.resend.com"
    code = "from config.settings import base; print(base.EMAIL_BACKEND)"

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "django.core.mail.backends.smtp.EmailBackend"


@pytest.mark.parametrize("raw_value", ["nan", "inf", "-inf", "abc", "-0.01", "1.01"])
def test_parse_bounded_float_rejects_non_finite_and_out_of_range(monkeypatch: pytest.MonkeyPatch, raw_value: str):
    monkeypatch.setenv("TEST_BOUNDED_FLOAT", raw_value)

    with pytest.raises(ImproperlyConfigured, match="TEST_BOUNDED_FLOAT"):
        base_settings._parse_bounded_float("TEST_BOUNDED_FLOAT", 0.05, min_value=0.0, max_value=1.0)


def test_parse_bounded_float_defaults_on_empty_and_supports_exclusive_min(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEST_BOUNDED_FLOAT", "   ")
    assert base_settings._parse_bounded_float("TEST_BOUNDED_FLOAT", 0.05, min_value=0.0, max_value=1.0) == 0.05

    monkeypatch.setenv("TEST_BOUNDED_FLOAT", "0")
    assert base_settings._parse_bounded_float("TEST_BOUNDED_FLOAT", 0.05, min_value=0.0, max_value=1.0) == 0.0
    with pytest.raises(ImproperlyConfigured, match=r"TEST_BOUNDED_FLOAT.*\(0\.0, 1\.0\]"):
        base_settings._parse_bounded_float(
            "TEST_BOUNDED_FLOAT",
            0.67,
            min_value=0.0,
            max_value=1.0,
            exclusive_min=True,
        )
    monkeypatch.setenv("TEST_BOUNDED_FLOAT", "not-a-number")
    with pytest.raises(ImproperlyConfigured, match=r"TEST_BOUNDED_FLOAT.*\(0\.0, 1\.0\]"):
        base_settings._parse_bounded_float(
            "TEST_BOUNDED_FLOAT",
            0.67,
            min_value=0.0,
            max_value=1.0,
            exclusive_min=True,
        )


def test_parse_positive_int_tuple(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEST_INT_TUPLE", "")
    assert base_settings._parse_positive_int_tuple("TEST_INT_TUPLE", (3, 7, 30)) == (3, 7, 30)

    monkeypatch.setenv("TEST_INT_TUPLE", " 3, 7 , 30 ")
    assert base_settings._parse_positive_int_tuple("TEST_INT_TUPLE", (1,)) == (3, 7, 30)

    monkeypatch.setenv("TEST_INT_TUPLE", "3,3,3")
    assert base_settings._parse_positive_int_tuple("TEST_INT_TUPLE", (1,)) == (3, 3, 3)

    for bad in ("0", "3,-1", "3,abc", "30,7,3", "1_0,20", "3651", "99999999999999999999"):
        monkeypatch.setenv("TEST_INT_TUPLE", bad)
        with pytest.raises(ImproperlyConfigured, match="TEST_INT_TUPLE"):
            base_settings._parse_positive_int_tuple("TEST_INT_TUPLE", (3, 7, 30))


def test_anti_alt_appeal_ip_settings_defaults_and_env_overrides():
    from core.config import ANTI_ALT

    assert base_settings.ANTI_ALT_APPEAL_IP_LIMIT == ANTI_ALT.APPEAL_IP_LIMIT == 10
    assert base_settings.ANTI_ALT_APPEAL_IP_WINDOW_SECONDS == ANTI_ALT.APPEAL_IP_WINDOW_SECONDS == 3600

    env = os.environ.copy()
    env["DJANGO_ANTI_ALT_APPEAL_IP_LIMIT"] = "0"
    env["DJANGO_ANTI_ALT_APPEAL_IP_WINDOW_SECONDS"] = "0"
    clamped = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from config.settings import base; "
                "print(f'{base.ANTI_ALT_APPEAL_IP_LIMIT},{base.ANTI_ALT_APPEAL_IP_WINDOW_SECONDS}')"
            ),
        ],
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert clamped.stdout.strip() == "1,1"

    env["DJANGO_ANTI_ALT_APPEAL_IP_LIMIT"] = "25"
    env["DJANGO_ANTI_ALT_APPEAL_IP_WINDOW_SECONDS"] = "1800"
    custom = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from config.settings import base; "
                "print(f'{base.ANTI_ALT_APPEAL_IP_LIMIT},{base.ANTI_ALT_APPEAL_IP_WINDOW_SECONDS}')"
            ),
        ],
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert custom.stdout.strip() == "25,1800"
