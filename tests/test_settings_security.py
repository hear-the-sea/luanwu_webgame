from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from common.utils.config_validation import is_placeholder_value, is_valid_production_sender_email
from config.settings import security as security_settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_VALID_PROD_SECRET = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8s9t0u1v2w3x4y5z6"


def _prod_env(**overrides: str) -> dict[str, str]:
    scrub_prefixes = ("DJANGO_", "EMAIL_", "BREVO_", "REDIS_", "GAME_TIME_")
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(scrub_prefixes)}
    env = {
        **base_env,
        "DJANGO_DEBUG": "0",
        "DJANGO_STRICT_INFRA_CONFIG": "1",
        "DJANGO_ENFORCE_DOTENV_PERMISSIONS": "0",
        "DJANGO_SECRET_KEY": _VALID_PROD_SECRET,
        "DJANGO_ALLOWED_HOSTS": "luanwu.raywish.cn",
        "DJANGO_CSRF_TRUSTED_ORIGINS": "https://luanwu.raywish.cn",
        "DJANGO_USE_PROXY": "1",
        "DJANGO_TRUSTED_PROXY_IPS": "172.18.0.13/32",
        "DJANGO_DB_ENGINE": "django.db.backends.mysql",
        "DJANGO_DB_NAME": "webgame",
        "REDIS_PASSWORD": "strong-redis-test-password",
        "GAME_TIME_MULTIPLIER": "1",
        "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "EMAIL_HOST": "smtp.resend.com",
        "EMAIL_HOST_USER": "resend",
        "EMAIL_HOST_PASSWORD": "dummy-non-placeholder-resend-secret",
        "DEFAULT_FROM_EMAIL": "noreply@mail.luanwu.raywish.cn",
        "BREVO_EMAIL_HOST": "",
        "BREVO_EMAIL_HOST_USER": "",
        "BREVO_EMAIL_HOST_PASSWORD": "",
    }
    env.update(overrides)
    return env


def _import_settings_with_env(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "import config.settings"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("replace-with-resend-api-key", True),
        ("replace-with-brevo-smtp-key", True),
        ("please-change-me-in-production", True),
        ("please-change-me-in-docker", True),
        ("change-me-strong-db-password", True),
        ("change-me", True),
        ("your-brevo-login@example.com", True),
        ("your-login@example.com", True),
        ("xxxxxxxxxx", True),
        ("Ab9!change-me77RandomChars!", False),
        ("your-real-brand-sender", False),
        ("", False),
    ],
)
def test_is_placeholder_value_avoids_false_positives_and_catches_templates(value: str, expected: bool):
    assert is_placeholder_value(value) is expected


@pytest.mark.parametrize(
    ("sender", "expected"),
    [
        ("noreply@mail.luanwu.top", True),
        ("春秋乱世 <noreply@mail.luanwu.top>", True),
        ("noreply@mail.example.test", True),
        ("noreply@example.com", False),
        ("WebGame <noreply@mail.example.com>", False),
        ("noreply@example.org", False),
        ("noreply@example.net", False),
        ("noreply@sub.example", False),
        ("noreply@localhost", False),
        ("noreply@intranet", False),
        ("not-an-email", False),
        ("@real.com", False),
        ("a@example.com.", False),
        ("a@localhost.", False),
        ("a@b.example.", False),
        ("a@.com", False),
        ("a@b..com", False),
        ("user@127.0.0.1", False),
        ("a@b.c", False),
        ("user@real-.com", False),
        ("a..b@real.com", False),
        ("user@bücher.de", False),
        ("user\t@real.com", False),
        ("a" * 65 + "@real.com", False),
    ],
)
def test_is_valid_production_sender_email(sender: str, expected: bool):
    assert is_valid_production_sender_email(sender) is expected


def test_validate_production_csrf_origins():
    security_settings._validate_production_csrf_origins(strict_mode=False, origins=[])
    security_settings._validate_production_csrf_origins(
        strict_mode=True,
        origins=["https://luanwu.raywish.cn", "https://luanwu.raywish.cn:8443", "https://[2001:db8::1]:8443"],
    )

    with pytest.raises(RuntimeError, match="must be set"):
        security_settings._validate_production_csrf_origins(strict_mode=True, origins=[])

    for bad_origin in (
        "http://luanwu.raywish.cn",
        "HTTPS://luanwu.raywish.cn",
        "https://Luanwu.Raywish.cn",
        "https://foo bar.com",
        "https://foo.com:",
        "https://foo.com:0",
        "https://foo.com:99999",
        "https://foo.com:0443",
        "https://*.raywish.cn",
        "https://",
        "https://luanwu.raywish.cn/",
        "https://luanwu.raywish.cn/path",
        "https://luanwu.raywish.cn?a=1",
        "https://luanwu.raywish.cn#frag",
        "https://user:pass@luanwu.raywish.cn",
        "https://[fe80::1%25eth0]",
        "https://[fe80::1%eth0]",
        "https://080.0.0.1",
        "https://999.0.0.1",
        "https://12345",
        "https://0x7f.0.0.1",
    ):
        with pytest.raises(RuntimeError, match="explicit https:// origin|valid port"):
            security_settings._validate_production_csrf_origins(strict_mode=True, origins=[bad_origin])


def test_validate_proxy_ssl_configuration():
    from core.utils.network import _is_trusted_proxy, parse_ip_network

    security_settings._validate_proxy_ssl_configuration(strict_mode=False, use_proxy=True, trusted_proxy_ips=[])
    security_settings._validate_proxy_ssl_configuration(strict_mode=True, use_proxy=False, trusted_proxy_ips=[])
    security_settings._validate_proxy_ssl_configuration(
        strict_mode=True,
        use_proxy=True,
        trusted_proxy_ips=["172.18.0.13/32", "172.16.0.0/12", "::ffff:172.18.0.13/128", "::1"],
    )

    assert str(parse_ip_network("::ffff:172.18.0.13/128")) == "172.18.0.13/32"
    assert str(parse_ip_network("::ffff:172.16.0.0/108")) == "172.16.0.0/12"
    assert _is_trusted_proxy("172.18.0.13", ["::ffff:172.18.0.13/128"]) is True
    assert _is_trusted_proxy("::ffff:172.18.0.13", ["172.18.0.13/32"]) is True

    with pytest.raises(RuntimeError, match="DJANGO_TRUSTED_PROXY_IPS must be configured"):
        security_settings._validate_proxy_ssl_configuration(strict_mode=True, use_proxy=True, trusted_proxy_ips=[])

    with pytest.raises(RuntimeError, match="valid IP address or CIDR"):
        security_settings._validate_proxy_ssl_configuration(
            strict_mode=True,
            use_proxy=True,
            trusted_proxy_ips=["not-an-ip"],
        )

    for unrestricted in ("0.0.0.0/0", "::/0", "::ffff:0.0.0.0/96"):
        with pytest.raises(RuntimeError, match="unrestricted /0"):
            security_settings._validate_proxy_ssl_configuration(
                strict_mode=True,
                use_proxy=True,
                trusted_proxy_ips=[unrestricted],
            )


def test_validate_production_email_config():
    security_settings._validate_production_email_config(
        strict_mode=True,
        email_backend="django.core.mail.backends.smtp.EmailBackend",
        email_host="smtp.resend.com",
        email_host_user="resend",
        email_host_password="dummy-non-placeholder-smtp-secret",
        default_from_email="WebGame <noreply@mail.luanwu.raywish.cn>",
    )

    with pytest.raises(RuntimeError, match="EMAIL_BACKEND"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.console.EmailBackend",
            email_host="",
            email_host_user="",
            email_host_password="",
            default_from_email="noreply@mail.luanwu.raywish.cn",
        )

    with pytest.raises(RuntimeError, match="EMAIL_HOST/EMAIL_RESEND_HOST"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="replace-with-host",
            email_host_user="resend",
            email_host_password="dummy-non-placeholder-smtp-secret",
            default_from_email="noreply@mail.luanwu.raywish.cn",
        )

    with pytest.raises(RuntimeError, match="EMAIL_HOST_USER/EMAIL_RESEND_HOST_USER"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="smtp.resend.com",
            email_host_user="change-me-user",
            email_host_password="dummy-non-placeholder-smtp-secret",
            default_from_email="noreply@mail.luanwu.raywish.cn",
        )

    with pytest.raises(RuntimeError, match="EMAIL_HOST_PASSWORD/EMAIL_RESEND_HOST_PASSWORD"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="smtp.resend.com",
            email_host_user="resend",
            email_host_password="replace-with-resend-api-key",
            default_from_email="noreply@mail.luanwu.raywish.cn",
        )

    with pytest.raises(RuntimeError, match="DEFAULT_FROM_EMAIL"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="smtp.resend.com",
            email_host_user="resend",
            email_host_password="dummy-non-placeholder-smtp-secret",
            default_from_email="WebGame <noreply@example.com>",
        )

    with pytest.raises(RuntimeError, match="BREVO_EMAIL_HOST_USER"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="smtp.resend.com",
            email_host_user="resend",
            email_host_password="dummy-non-placeholder-smtp-secret",
            default_from_email="noreply@mail.luanwu.raywish.cn",
            brevo_host="smtp-relay.brevo.com",
            brevo_user="your-brevo-login@example.com",
            brevo_password="dummy-non-placeholder-brevo-secret",
        )

    with pytest.raises(RuntimeError, match="BREVO_EMAIL_HOST_PASSWORD"):
        security_settings._validate_production_email_config(
            strict_mode=True,
            email_backend="django.core.mail.backends.smtp.EmailBackend",
            email_host="smtp.resend.com",
            email_host_user="resend",
            email_host_password="dummy-non-placeholder-smtp-secret",
            default_from_email="noreply@mail.luanwu.raywish.cn",
            brevo_host="smtp-relay.brevo.com",
            brevo_user="sender@mail.luanwu.top",
            brevo_password="",
        )


def test_strict_prod_settings_import_contract():
    live_like = _prod_env(
        DJANGO_ALLOWED_HOSTS="luanwu.raywish.cn,luanwu.top",
        DJANGO_CSRF_TRUSTED_ORIGINS="https://luanwu.raywish.cn,https://luanwu.top,",
        DJANGO_TRUSTED_PROXY_IPS="172.16.0.0/12,154.201.68.231/32",
        DEFAULT_FROM_EMAIL="noreply@mail.luanwu.top",
        BREVO_EMAIL_HOST="smtp-relay.brevo.com",
        BREVO_EMAIL_HOST_USER="sender@mail.luanwu.top",
        BREVO_EMAIL_HOST_PASSWORD="dummy-non-placeholder-brevo-secret",
    )
    ok = _import_settings_with_env(live_like)
    assert ok.returncode == 0, ok.stderr

    resend_only = _prod_env(EMAIL_HOST="", EMAIL_RESEND_HOST="smtp.resend.com")
    resend_only.pop("EMAIL_BACKEND", None)
    resend_only_result = _import_settings_with_env(resend_only)
    assert resend_only_result.returncode == 0, resend_only_result.stderr

    empty_backend = _prod_env(EMAIL_BACKEND="", EMAIL_HOST="", EMAIL_RESEND_HOST="smtp.resend.com")
    empty_backend_result = _import_settings_with_env(empty_backend)
    assert empty_backend_result.returncode != 0
    assert "EMAIL_BACKEND" in empty_backend_result.stderr

    allow_fast_clock = _prod_env(GAME_TIME_MULTIPLIER="10", DJANGO_ALLOW_NON_DEFAULT_GAME_TIME_MULTIPLIER="1")
    assert _import_settings_with_env(allow_fast_clock).returncode == 0

    missing_csrf = _import_settings_with_env(_prod_env(DJANGO_CSRF_TRUSTED_ORIGINS=""))
    assert missing_csrf.returncode != 0
    assert "DJANGO_CSRF_TRUSTED_ORIGINS" in missing_csrf.stderr

    blank_proxy_ips = _import_settings_with_env(_prod_env(DJANGO_TRUSTED_PROXY_IPS=" , , "))
    assert blank_proxy_ips.returncode != 0
    assert "DJANGO_TRUSTED_PROXY_IPS" in blank_proxy_ips.stderr

    console_email_env = _prod_env(EMAIL_HOST="", EMAIL_RESEND_HOST="")
    console_email_env.pop("EMAIL_BACKEND", None)
    console_email = _import_settings_with_env(console_email_env)
    assert console_email.returncode != 0
    assert "console.EmailBackend" in console_email.stderr

    fast_clock = _import_settings_with_env(_prod_env(GAME_TIME_MULTIPLIER="10"))
    assert fast_clock.returncode != 0
    assert "GAME_TIME_MULTIPLIER" in fast_clock.stderr

    invalid_clock = _import_settings_with_env(_prod_env(GAME_TIME_MULTIPLIER="nan"))
    assert invalid_clock.returncode != 0
    assert "ImproperlyConfigured" in invalid_clock.stderr
