from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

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
