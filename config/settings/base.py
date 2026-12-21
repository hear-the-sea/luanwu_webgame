"""
Base Django settings - core configuration.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import warnings
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from common.constants.retention import MAX_RECORD_RETENTION_DAYS

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")

RUNNING_TESTS = (
    ("pytest" in sys.modules)
    or (len(sys.argv) > 1 and sys.argv[1] == "test")
    or ("pytest" in os.path.basename(sys.argv[0] or ""))
)


def env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def env_float(key: str, default: float) -> float:
    raw_value = env(key, str(default))
    try:
        parsed = float(raw_value or default)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(parsed):
        return float(default)
    return parsed


def env_json_string_mapping(key: str) -> dict[str, str]:
    raw_value = env(key, "{}")
    try:
        parsed = json.loads(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a JSON object") from exc
    if not isinstance(parsed, dict) or any(
        not isinstance(item_key, str) or not isinstance(item_value, str) for item_key, item_value in parsed.items()
    ):
        raise ValueError(f"{key} must map string key IDs to string secrets")
    return parsed


def _production_default_flag(*, debug: bool, running_tests: bool) -> str:
    return "0" if debug or running_tests else "1"


def _bounded_retention_days(key: str, default: int, *, min_days: int = 1) -> int:
    requested = int(env(key, str(default)))
    if requested > MAX_RECORD_RETENTION_DAYS:
        warnings.warn(
            f"{key}={requested} exceeds MAX_RECORD_RETENTION_DAYS={MAX_RECORD_RETENTION_DAYS}; "
            f"clamping to {MAX_RECORD_RETENTION_DAYS}.",
            RuntimeWarning,
            stacklevel=2,
        )
    elif requested < min_days:
        warnings.warn(
            f"{key}={requested} is below minimum {min_days}; clamping to {min_days}.",
            RuntimeWarning,
            stacklevel=2,
        )
    return min(MAX_RECORD_RETENTION_DAYS, max(min_days, requested))


def _parse_game_time_multiplier(
    *,
    raw_value: str,
    strict_mode: bool,
    running_tests: bool,
    allow_non_default: bool,
) -> float:
    if running_tests:
        return 1.0
    normalized = raw_value.strip()
    if not normalized:
        return 1.0
    try:
        parsed = float(normalized)
    except ValueError as exc:
        if strict_mode:
            raise ImproperlyConfigured(f"GAME_TIME_MULTIPLIER={raw_value!r} must be a positive finite number.") from exc
        return 1.0
    if not math.isfinite(parsed) or parsed <= 0:
        if strict_mode:
            raise ImproperlyConfigured(f"GAME_TIME_MULTIPLIER={raw_value!r} must be a positive finite number.")
        return 1.0
    if strict_mode and parsed != 1.0 and not allow_non_default:
        raise RuntimeError(
            f"GAME_TIME_MULTIPLIER={parsed} is not allowed in production. "
            "Keep GAME_TIME_MULTIPLIER=1 or explicitly set "
            "DJANGO_ALLOW_NON_DEFAULT_GAME_TIME_MULTIPLIER=1."
        )
    return parsed


def _validate_websocket_slot_ttls(*, user_slot_ttl: int, ip_slot_ttl: int) -> None:
    if user_slot_ttl // 3 >= ip_slot_ttl:
        raise RuntimeError("WebSocket IP connection slot TTL must exceed one third of the user connection slot TTL")


def _parse_bounded_float(
    key: str,
    default: float,
    *,
    min_value: float,
    max_value: float,
    exclusive_min: bool = False,
) -> float:
    raw_value = env(key, str(default))
    normalized = raw_value.strip()
    if not normalized:
        return float(default)
    lower = f"({min_value}" if exclusive_min else f"[{min_value}"
    try:
        parsed = float(normalized)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{key}={raw_value!r} must be a finite number in {lower}, {max_value}].") from exc
    below_min = parsed <= min_value if exclusive_min else parsed < min_value
    if not math.isfinite(parsed) or below_min or parsed > max_value:
        raise ImproperlyConfigured(f"{key}={raw_value!r} must be a finite number in {lower}, {max_value}].")
    return parsed


_PLAIN_NON_NEGATIVE_INT_RE = re.compile(r"^[0-9]+$")


def _parse_positive_int_tuple(
    key: str,
    default: tuple[int, ...],
    *,
    max_value: int = 3650,
) -> tuple[int, ...]:
    raw_value = env(key, "")
    normalized = raw_value.strip()
    if not normalized:
        return default
    parts = [item.strip() for item in normalized.split(",") if item.strip()]
    if not parts:
        return default
    values: list[int] = []
    for part in parts:
        if not _PLAIN_NON_NEGATIVE_INT_RE.fullmatch(part):
            raise ImproperlyConfigured(
                f"{key}={raw_value!r} must contain non-decreasing integers in 1..{max_value} separated by commas."
            )
        try:
            parsed = int(part)
        except ValueError as exc:
            raise ImproperlyConfigured(
                f"{key}={raw_value!r} must contain non-decreasing integers in 1..{max_value} separated by commas."
            ) from exc
        if parsed < 1 or parsed > max_value:
            raise ImproperlyConfigured(
                f"{key}={raw_value!r} must contain non-decreasing integers in 1..{max_value} separated by commas."
            )
        if values and parsed < values[-1]:
            raise ImproperlyConfigured(
                f"{key}={raw_value!r} must contain non-decreasing integers in 1..{max_value} separated by commas."
            )
        values.append(parsed)
    return tuple(values)


# DEBUG should default to False for security
DEBUG = env("DJANGO_DEBUG", "0") == "1"

_STRICT_INFRA_CONFIG = (
    env("DJANGO_STRICT_INFRA_CONFIG", _production_default_flag(debug=DEBUG, running_tests=RUNNING_TESTS)) == "1"
)

# Game time multiplier
# Tests must not inherit the accelerated local development clock from `.env`.
GAME_TIME_MULTIPLIER = _parse_game_time_multiplier(
    raw_value=env("GAME_TIME_MULTIPLIER", "1.0"),
    strict_mode=_STRICT_INFRA_CONFIG,
    running_tests=RUNNING_TESTS,
    allow_non_default=env("DJANGO_ALLOW_NON_DEFAULT_GAME_TIME_MULTIPLIER", "0") == "1",
)

# Battle debugger is a development-only tool and should be explicitly enabled.
ENABLE_BATTLE_DEBUGGER = DEBUG and env("DJANGO_ENABLE_DEBUGGER", "0") == "1"

# Gate D2 stays fail-closed unless an out-of-band generator attestation key is set.
VIRTUAL_PLAYER_GATE_D2_ATTESTATION_KEYS = env_json_string_mapping("DJANGO_VIRTUAL_PLAYER_GATE_D2_ATTESTATION_KEYS_JSON")

INSTALLED_APPS = [
    "config.admin.GameAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "corsheaders",
    "channels",
    "accounts",
    "gameplay",
    "guests",
    "battle",
    "trade",
    "guilds",
    "battle_debugger" if ENABLE_BATTLE_DEBUGGER else None,
]
INSTALLED_APPS = [app for app in INSTALLED_APPS if app]

MIDDLEWARE = [
    "core.middleware.request_id.RequestIDMiddleware",
    "core.middleware.access_log.AccessLogMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "core.middleware.single_session.SingleSessionMiddleware",
    "core.middleware.site_maintenance.SiteMaintenanceMiddleware",
    "core.middleware.online_presence.OnlinePresenceMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "accounts.anti_alt.middleware.AntiAltGuardMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.template.context_processors.csrf",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "gameplay.context_processors.notifications",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATICFILES_FINDERS = [
    "config.static_finders.CatalogImageFinder",
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]
STATIC_ROOT = BASE_DIR / "staticfiles"

# Default storage backends.
# In production (DEBUG=0), static assets can use manifest hashing to enable immutable caching.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

if not DEBUG and env("DJANGO_STATIC_USE_MANIFEST", "1") == "1" and not RUNNING_TESTS:
    STORAGES["staticfiles"] = {
        "BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage",
    }

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = [
    "accounts.backends.EmailOrUsernameModelBackend",
    "django.contrib.auth.backends.ModelBackend",
]

LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"
LOGIN_URL = "accounts:login"

EMAIL_HOST = env("EMAIL_HOST")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD")
EMAIL_USE_TLS = env("EMAIL_USE_TLS", "1") == "1"
EMAIL_USE_SSL = env("EMAIL_USE_SSL", "0") == "1"
EMAIL_TIMEOUT = max(1, int(env("EMAIL_TIMEOUT", "10")))
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "webgame@example.com")
EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    (
        "django.core.mail.backends.smtp.EmailBackend"
        if EMAIL_HOST or env("EMAIL_RESEND_HOST")
        else "django.core.mail.backends.console.EmailBackend"
    ),
)

# Registration verification emails are routed through Resend first and Brevo
# second. The legacy EMAIL_* variables remain the Resend configuration so the
# existing production environment keeps working without a secret migration.
EMAIL_RESEND_HOST = env("EMAIL_RESEND_HOST", EMAIL_HOST)
EMAIL_RESEND_PORT = int(env("EMAIL_RESEND_PORT", str(EMAIL_PORT)))
EMAIL_RESEND_HOST_USER = env("EMAIL_RESEND_HOST_USER", EMAIL_HOST_USER)
EMAIL_RESEND_HOST_PASSWORD = env("EMAIL_RESEND_HOST_PASSWORD", EMAIL_HOST_PASSWORD)
EMAIL_RESEND_USE_TLS = env("EMAIL_RESEND_USE_TLS", "1" if EMAIL_USE_TLS else "0") == "1"
EMAIL_RESEND_USE_SSL = env("EMAIL_RESEND_USE_SSL", "1" if EMAIL_USE_SSL else "0") == "1"
EMAIL_RESEND_DAILY_SEND_LIMIT = max(0, int(env("EMAIL_RESEND_DAILY_SEND_LIMIT", "100")))

EMAIL_BREVO_HOST = env("BREVO_EMAIL_HOST", env("EMAIL_BREVO_HOST"))
EMAIL_BREVO_PORT = int(env("BREVO_EMAIL_PORT", env("EMAIL_BREVO_PORT", "587")))
EMAIL_BREVO_HOST_USER = env("BREVO_EMAIL_HOST_USER", env("EMAIL_BREVO_HOST_USER"))
EMAIL_BREVO_HOST_PASSWORD = env("BREVO_EMAIL_HOST_PASSWORD", env("EMAIL_BREVO_HOST_PASSWORD"))
EMAIL_BREVO_USE_TLS = env("BREVO_EMAIL_USE_TLS", env("EMAIL_BREVO_USE_TLS", "1")) == "1"
EMAIL_BREVO_USE_SSL = env("BREVO_EMAIL_USE_SSL", env("EMAIL_BREVO_USE_SSL", "0")) == "1"
EMAIL_BREVO_DAILY_SEND_LIMIT = max(
    0, int(env("BREVO_EMAIL_DAILY_SEND_LIMIT", env("EMAIL_BREVO_DAILY_SEND_LIMIT", "300")))
)

# Reservations are counted once per logical email across both providers. The
# daily counters use the project's Asia/Shanghai local date.
EMAIL_MONTHLY_SEND_LIMIT = max(0, int(env("EMAIL_MONTHLY_SEND_LIMIT", "4000")))
EMAIL_VERIFICATION_TOKEN_MAX_AGE_SECONDS = max(
    60,
    int(env("EMAIL_VERIFICATION_TOKEN_MAX_AGE_SECONDS", "86400")),
)
EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS = max(
    1,
    int(env("EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS", "60")),
)
EMAIL_VERIFICATION_RESEND_IP_LIMIT = max(
    1,
    int(env("EMAIL_VERIFICATION_RESEND_IP_LIMIT", "20")),
)
EMAIL_VERIFICATION_RECOVERY_EMAIL_LIMIT = max(
    1,
    int(env("EMAIL_VERIFICATION_RECOVERY_EMAIL_LIMIT", "10")),
)
EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS = max(
    1,
    int(env("EMAIL_VERIFICATION_RESEND_IP_WINDOW_SECONDS", "3600")),
)
PASSWORD_RESET_TOKEN_MAX_AGE_SECONDS = max(
    60,
    int(env("PASSWORD_RESET_TOKEN_MAX_AGE_SECONDS", "1800")),
)
PASSWORD_RESET_COOLDOWN_SECONDS = max(
    1,
    int(env("PASSWORD_RESET_COOLDOWN_SECONDS", "60")),
)
PASSWORD_RESET_IP_LIMIT = max(
    1,
    int(env("PASSWORD_RESET_IP_LIMIT", "20")),
)
PASSWORD_RESET_EMAIL_LIMIT = max(
    1,
    int(env("PASSWORD_RESET_EMAIL_LIMIT", "10")),
)
PASSWORD_RESET_IP_WINDOW_SECONDS = max(
    1,
    int(env("PASSWORD_RESET_IP_WINDOW_SECONDS", "3600")),
)
PASSWORD_RESET_CONFIRM_IP_LIMIT = max(
    1,
    int(env("PASSWORD_RESET_CONFIRM_IP_LIMIT", "30")),
)

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "100/hour",
        "user": "1000/hour",
    },
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "春秋乱世庄园主 API",
    "DESCRIPTION": "Django 游戏项目 API 文档",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SCHEMA_PATH_PREFIX": r"/api/",
}

ENABLE_API_DOCS = env("DJANGO_ENABLE_API_DOCS", "1" if DEBUG else "0") == "1"
API_DOCS_REQUIRE_AUTH = env("DJANGO_API_DOCS_REQUIRE_AUTH", "0" if DEBUG else "1") == "1"

# Temporary registration throttle switch; validation and email quotas still apply.
REGISTRATION_RATE_LIMIT_ENABLED = env("DJANGO_REGISTRATION_RATE_LIMIT_ENABLED", "1") != "0"

# Explicit deployment opt-in; existing activity deadlines remain frozen.
ARENA_LOW_POPULATION_MODE = env("ARENA_LOW_POPULATION_MODE", "0").strip().lower() in {"1", "true", "yes", "on"}
ARENA_LOW_POPULATION_WAIT_SECONDS = int(env("ARENA_LOW_POPULATION_WAIT_SECONDS", "900"))
ARENA_LOW_POPULATION_COOP_WAIT_SECONDS = int(env("ARENA_LOW_POPULATION_COOP_WAIT_SECONDS", "1800"))
VIRTUAL_PLAYER_ARENA_SAFETY_POLICY = env("VIRTUAL_PLAYER_ARENA_SAFETY_POLICY", "scoped").strip().lower()
if VIRTUAL_PLAYER_ARENA_SAFETY_POLICY not in {"legacy", "shadow", "scoped"}:
    raise ValueError("VIRTUAL_PLAYER_ARENA_SAFETY_POLICY must be legacy, shadow, or scoped")

# Arena power formula version.  Version 1 is the historical
# attack + defense + max_hp/10 + agility proxy.  Version 2 uses the canonical
# equipment_value weights (force/intellect/luck, attack-bonus split, effective
# defense; latent troop_capacity is left to troop_total in the composite).
# Version 2 is the default; v1 remains available for legacy fixtures/tests and
# for the arena reserve lifecycle suite.
ARENA_POWER_FORMULA_VERSION = int(env("ARENA_POWER_FORMULA_VERSION", "2"))
if ARENA_POWER_FORMULA_VERSION not in {1, 2}:
    raise ValueError("ARENA_POWER_FORMULA_VERSION must be 1 or 2")

# Approximate v1 -> v2 scale for the static starter reference bands.  v2
# (canonical weights, attack split, no latent troop capacity) is roughly
# 1.6-1.8x v1 for typical military/civil rosters.  Replace with measured
# shadow data before treating it as a permanent policy constant.
ARENA_POWER_V2_SCALE = float(env("ARENA_POWER_V2_SCALE", "2.0"))
if ARENA_POWER_V2_SCALE <= 0:
    raise ValueError("ARENA_POWER_V2_SCALE must be positive")

# Trusted reverse proxy addresses (exact IPs or CIDR), comma-separated.
trusted_proxy_ips_str = env("DJANGO_TRUSTED_PROXY_IPS", "")
TRUSTED_PROXY_IPS = [ip.strip() for ip in trusted_proxy_ips_str.split(",") if ip.strip()]

ACCESS_LOG_ENABLED = env("DJANGO_ACCESS_LOG", "1") == "1"
ACCESS_LOG_TRUST_PROXY = env("DJANGO_ACCESS_LOG_TRUST_PROXY", "0") == "1"
if ACCESS_LOG_TRUST_PROXY and not TRUSTED_PROXY_IPS:
    ACCESS_LOG_TRUST_PROXY = False

# Minimum intervals for resource sync and manor state refresh
RESOURCE_SYNC_MIN_INTERVAL_SECONDS = int(env("DJANGO_RESOURCE_SYNC_MIN_INTERVAL_SECONDS", "1" if DEBUG else "5"))
RESOURCE_SYNC_TASK_MIN_INTERVAL_SECONDS = max(
    0,
    int(
        env(
            "DJANGO_RESOURCE_SYNC_TASK_MIN_INTERVAL_SECONDS",
            "0" if (DEBUG or RUNNING_TESTS) else "900",
        )
    ),
)
RESOURCE_SYNC_TRANSACTION_BATCH_SIZE = int(env("DJANGO_RESOURCE_SYNC_TRANSACTION_BATCH_SIZE", "20"))
CLEANUP_TASK_MAX_BATCHES = int(env("DJANGO_CLEANUP_TASK_MAX_BATCHES", "240"))
CLEANUP_TASK_BUDGET_SECONDS = env_float("DJANGO_CLEANUP_TASK_BUDGET_SECONDS", 5.0)
CLEANUP_HISTORY_BATCH_SIZE = int(env("DJANGO_CLEANUP_HISTORY_BATCH_SIZE", "1000"))
CLEANUP_BATTLE_REPORT_BATCH_SIZE = max(1, int(env("DJANGO_CLEANUP_BATTLE_REPORT_BATCH_SIZE", "50")))
RESOURCE_EVENT_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_RESOURCE_EVENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
BATTLE_REPORT_RETENTION_DAYS = _bounded_retention_days("DJANGO_BATTLE_REPORT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
MISSION_RUN_RETENTION_DAYS = _bounded_retention_days("DJANGO_MISSION_RUN_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS)
GUEST_RECRUITMENT_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_GUEST_RECRUITMENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
BOT_COMPLETION_EVENT_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_BOT_COMPLETION_EVENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
BOT_MAINTENANCE_CYCLE_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_BOT_MAINTENANCE_CYCLE_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS = _bounded_retention_days(
    "DJANGO_BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS, min_days=3
)
WORK_COMPLETION_BATCH_SIZE = int(env("DJANGO_WORK_COMPLETION_BATCH_SIZE", "250"))
WORK_COMPLETION_SCAN_LIMIT = int(env("DJANGO_WORK_COMPLETION_SCAN_LIMIT", "1000"))
MANOR_STATE_REFRESH_MIN_INTERVAL_SECONDS = int(
    env("DJANGO_MANOR_STATE_REFRESH_MIN_INTERVAL_SECONDS", "1" if DEBUG else "5")
)
# Arena limits
ARENA_DAILY_PARTICIPATION_LIMIT = int(env("DJANGO_ARENA_DAILY_PARTICIPATION_LIMIT", "5"))
ARENA_TOURNAMENT_PLAYER_LIMIT = int(env("DJANGO_ARENA_TOURNAMENT_PLAYER_LIMIT", "10"))
ARENA_SHORTAGE_COLD_START_MAX_REAL_ENTRIES = max(
    0,
    int(env("DJANGO_ARENA_SHORTAGE_COLD_START_MAX_REAL_ENTRIES", "2")),
)
# Runtime baseline bootstrap stays bounded so a persistently unhealthy Arena
# cannot teach the safety gate a bad baseline.
ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MIN_MATURE_WINDOWS = max(
    2,
    min(24, int(env("DJANGO_ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MIN_MATURE_WINDOWS", "3"))),
)
ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MAX_RATIO = min(
    1.0,
    max(0.0, env_float("DJANGO_ARENA_SHORTAGE_BASELINE_BOOTSTRAP_MAX_RATIO", 0.25)),
)
# A new server can have a stable, legitimate shortage ratio well above the
# mature-population cap. Permit that bounded early-game case only when the
# observed real population is still small and the reserve has demonstrated
# healthy supply across repeated windows.
ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_REAL_ENTRIES = max(
    ARENA_SHORTAGE_COLD_START_MAX_REAL_ENTRIES,
    min(1000, int(env("DJANGO_ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_REAL_ENTRIES", "10"))),
)
ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_RATIO = min(
    1.0,
    max(0.0, env_float("DJANGO_ARENA_SHORTAGE_BASELINE_BOOTSTRAP_EARLY_GAME_MAX_RATIO", 1.0)),
)
ARENA_SHORTAGE_BASELINE_BOOTSTRAP_TTL_HOURS = max(
    1,
    min(24 * 30, int(env("DJANGO_ARENA_SHORTAGE_BASELINE_BOOTSTRAP_TTL_HOURS", "168"))),
)
# Fill-service evidence is operational history, not a forever-growing event
# log. Keep enough history for rollout comparison while allowing the scheduled
# maintenance task to bound database growth.
ARENA_FILL_SERVICE_RETENTION_DAYS = _bounded_retention_days(
    "ARENA_FILL_SERVICE_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS = _bounded_retention_days(
    "VIRTUAL_PLAYER_SAFETY_AUDIT_RETENTION_DAYS", MAX_RECORD_RETENTION_DAYS
)
VIRTUAL_PLAYER_SAFETY_AUTO_RESUME_CLEAN_WINDOWS = max(
    1,
    int(env("DJANGO_VIRTUAL_PLAYER_SAFETY_AUTO_RESUME_CLEAN_WINDOWS", "3")),
)
VIRTUAL_PLAYER_HEALTH_FAILURE_THRESHOLD = max(
    1,
    int(env("DJANGO_VIRTUAL_PLAYER_HEALTH_FAILURE_THRESHOLD", "3")),
)
VIRTUAL_PLAYER_HEALTH_COOLDOWN_SECONDS = max(
    60,
    int(env("DJANGO_VIRTUAL_PLAYER_HEALTH_COOLDOWN_SECONDS", "1800")),
)
VIRTUAL_PLAYER_HEALTH_RECOVERY_PROBE_SECONDS = max(
    30,
    int(env("DJANGO_VIRTUAL_PLAYER_HEALTH_RECOVERY_PROBE_SECONDS", "60")),
)
VIRTUAL_PLAYER_HEALTH_RECOVERY_SUCCESS_THRESHOLD = max(
    1,
    int(env("DJANGO_VIRTUAL_PLAYER_HEALTH_RECOVERY_SUCCESS_THRESHOLD", "2")),
)

# Cache TTL for home/dashboard stats
HOME_STATS_CACHE_TTL_SECONDS = int(env("DJANGO_HOME_STATS_CACHE_TTL_SECONDS", "15"))
# 演武台总开关：关闭时对普通玩家隐藏页签与守擂记录，拦截页面与操作请求；管理员保留只读查看。
# 测试环境统一开放，关闭行为由专项用例 override_settings 验证。
ARENA_RING_ENABLED = (
    env("DJANGO_ARENA_RING_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"} or RUNNING_TESTS
)
# Bounded wait for another worker to fill the market stats cache. Keep this
# independently tunable because increasing it trades duplicate queries for tail latency.
MARKET_STATS_CACHE_LOCK_WAIT_SECONDS = max(
    0.0,
    env_float("DJANGO_MARKET_STATS_CACHE_LOCK_WAIT_SECONDS", 0.2),
)
# Cache TTL for defender 24h raid-received counter in attack checks
RAID_RECENT_ATTACKS_CACHE_TTL_SECONDS = int(env("DJANGO_RAID_RECENT_ATTACKS_CACHE_TTL_SECONDS", "5"))
# Raid capture rates (0.0 ~ 1.0, clamped in gameplay.constants.get_raid_capture_guest_rate)
RAID_ATTACKER_DEFEAT_CAPTURE_RATE = env_float("DJANGO_RAID_ATTACKER_DEFEAT_CAPTURE_RATE", 0.1)
RAID_DEFENDER_DEFEAT_CAPTURE_RATE = env_float("DJANGO_RAID_DEFENDER_DEFEAT_CAPTURE_RATE", 0.1)
RAID_THIRD_PARTY_PRISONER_STEAL_RATE = env_float("DJANGO_RAID_THIRD_PARTY_PRISONER_STEAL_RATE", 0.1)
# Legacy setting retained for older UI/read paths that do not identify the losing side.
RAID_CAPTURE_GUEST_RATE = env_float("DJANGO_RAID_CAPTURE_GUEST_RATE", 0.1)

# High-value thresholds for logging/monitoring
TRADE_HIGH_VALUE_SILVER_THRESHOLD = int(env("DJANGO_TRADE_HIGH_VALUE_SILVER_THRESHOLD", "1000000"))
AUCTION_HIGH_BID_THRESHOLD = int(env("DJANGO_AUCTION_HIGH_BID_THRESHOLD", "200"))

HEALTH_CHECK_REQUIRE_INTERNAL = (
    env(
        "DJANGO_HEALTH_CHECK_REQUIRE_INTERNAL",
        _production_default_flag(debug=DEBUG, running_tests=RUNNING_TESTS),
    )
    == "1"
)
HEALTH_CHECK_CHANNEL_LAYER = (
    env(
        "DJANGO_HEALTH_CHECK_CHANNEL_LAYER",
        _production_default_flag(debug=DEBUG, running_tests=RUNNING_TESTS),
    )
    == "1"
)
HEALTH_CHECK_CHANNEL_LAYER_TIMEOUT_SECONDS = env_float("DJANGO_HEALTH_CHECK_CHANNEL_LAYER_TIMEOUT_SECONDS", 1.0)
HEALTH_CHECK_CACHE_TTL_SECONDS = int(env("DJANGO_HEALTH_CHECK_CACHE_TTL_SECONDS", "0" if DEBUG else "10"))
HEALTH_CHECK_INCLUDE_DETAILS = env("DJANGO_HEALTH_CHECK_INCLUDE_DETAILS", "1" if DEBUG else "0") == "1"

# Gentle rate limits for heavy read-only HTML pages (warehouse, trade, guest roster, tasks).
# Applied on both per-user and per-IP dimensions so normal players are unaffected while
# high-frequency polling scripts cannot saturate single-host CPU.
HEAVY_PAGE_GET_RATE_LIMIT_ENABLED = env(
    "DJANGO_HEAVY_PAGE_GET_RATE_LIMIT_ENABLED", "0" if RUNNING_TESTS else "1"
).strip().lower() in {"1", "true", "yes", "on"}
HEAVY_PAGE_GET_USER_LIMIT = max(0, int(env("DJANGO_HEAVY_PAGE_GET_USER_LIMIT", "30")))
WAREHOUSE_PAGE_GET_USER_LIMIT = max(0, int(env("DJANGO_WAREHOUSE_PAGE_GET_USER_LIMIT", "60")))
HEAVY_PAGE_GET_IP_LIMIT = max(0, int(env("DJANGO_HEAVY_PAGE_GET_IP_LIMIT", "90")))
HEAVY_PAGE_GET_WINDOW_SECONDS = max(1, int(env("DJANGO_HEAVY_PAGE_GET_WINDOW_SECONDS", "60")))
HEALTH_CHECK_CELERY_BROKER = (
    env(
        "DJANGO_HEALTH_CHECK_CELERY_BROKER",
        _production_default_flag(debug=DEBUG, running_tests=RUNNING_TESTS),
    )
    == "1"
)
# Authentication enforcement should fail closed by default; environments that
# need a softer posture must opt in explicitly.
SINGLE_SESSION_FAIL_OPEN = env("DJANGO_SINGLE_SESSION_FAIL_OPEN", "0") == "1"

# Bound authenticated WebSocket fan-out per user. Twelve slots allow three
# open pages plus one page transition (three sockets per page). Slots expire
# unless the consumer heartbeat renews them, so unclean exits cannot leak capacity.
WEBSOCKET_MAX_CONNECTIONS_PER_USER = max(1, int(env("DJANGO_WEBSOCKET_MAX_CONNECTIONS_PER_USER", "12")))
ONLINE_PRESENCE_FAILURE_COOLDOWN_SECONDS = max(
    1,
    int(env("DJANGO_ONLINE_PRESENCE_FAILURE_COOLDOWN_SECONDS", "30")),
)
WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS = max(
    6,
    int(env("DJANGO_WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS", "30")),
)
WEBSOCKET_WORKER_LEASE_TTL_SECONDS = max(
    4,
    int(env("DJANGO_WEBSOCKET_WORKER_LEASE_TTL_SECONDS", "8")),
)
WEBSOCKET_WORKER_LEASE_HEARTBEAT_SECONDS = max(
    1,
    int(env("DJANGO_WEBSOCKET_WORKER_LEASE_HEARTBEAT_SECONDS", "2")),
)
if WEBSOCKET_WORKER_LEASE_HEARTBEAT_SECONDS * 2 >= WEBSOCKET_WORKER_LEASE_TTL_SECONDS:
    raise RuntimeError("WebSocket worker lease heartbeat must be less than half the TTL")

# Proxy-independent per-IP WebSocket protection. Caddy supplies the client IP
# only across the trusted Docker network; Redis keeps limits consistent across workers.
WEBSOCKET_MAX_CONNECTIONS_PER_IP = max(1, int(env("DJANGO_WEBSOCKET_MAX_CONNECTIONS_PER_IP", "20")))
WEBSOCKET_HANDSHAKE_RATE_PER_SECOND = max(1, int(env("DJANGO_WEBSOCKET_HANDSHAKE_RATE_PER_SECOND", "10")))
WEBSOCKET_HANDSHAKE_BURST = max(1, int(env("DJANGO_WEBSOCKET_HANDSHAKE_BURST", "20")))
WEBSOCKET_IP_CONNECTION_SLOT_TTL_SECONDS = max(
    30,
    int(env("DJANGO_WEBSOCKET_IP_CONNECTION_SLOT_TTL_SECONDS", "120")),
)
_validate_websocket_slot_ttls(
    user_slot_ttl=WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS,
    ip_slot_ttl=WEBSOCKET_IP_CONNECTION_SLOT_TTL_SECONDS,
)

# Multi-account (anti-alt) monitoring, registration guardrails, and automated tiered enforcement.
ANTI_ALT_MONITORING_ENABLED = env("DJANGO_ANTI_ALT_MONITORING_ENABLED", "1").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ANTI_ALT_AUTO_ENFORCE = env("DJANGO_ANTI_ALT_AUTO_ENFORCE", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ANTI_ALT_DEVICE_REG_LIMIT_ENABLED = env("DJANGO_ANTI_ALT_DEVICE_REG_LIMIT_ENABLED", "1").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ANTI_ALT_MAX_ALLOWED_ACCOUNTS = max(1, int(env("DJANGO_ANTI_ALT_MAX_ALLOWED_ACCOUNTS", "2")))
ANTI_ALT_ACTIVE_WINDOW_DAYS = max(1, int(env("DJANGO_ANTI_ALT_ACTIVE_WINDOW_DAYS", "30")))
ANTI_ALT_EVENT_RETENTION_DAYS = max(
    ANTI_ALT_ACTIVE_WINDOW_DAYS,
    7,
    int(env("DJANGO_ANTI_ALT_EVENT_RETENTION_DAYS", "35")),
)
ANTI_ALT_MAIN_BAN_DURATION_DAYS = max(1, int(env("DJANGO_ANTI_ALT_MAIN_BAN_DURATION_DAYS", "3")))
ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS = max(1, int(env("DJANGO_ANTI_ALT_REPEAT_OFFENSE_GRACE_HOURS", "24")))
ANTI_ALT_SHARED_IP_MAX_DISTINCT_DEVICES = max(2, int(env("DJANGO_ANTI_ALT_SHARED_IP_MAX_DISTINCT_DEVICES", "6")))
ANTI_ALT_SHARED_IP_MAX_DISTINCT_USERS = max(2, int(env("DJANGO_ANTI_ALT_SHARED_IP_MAX_DISTINCT_USERS", "8")))
ANTI_ALT_COMMON_FINGERPRINT_MAX_USERS = max(2, int(env("DJANGO_ANTI_ALT_COMMON_FINGERPRINT_MAX_USERS", "8")))
ANTI_ALT_CLUSTER_EDGE_MIN_SCORE = max(
    1,
    min(100, int(env("DJANGO_ANTI_ALT_CLUSTER_EDGE_MIN_SCORE", "70"))),
)
ANTI_ALT_AUTO_ENFORCE_MIN_CONFIDENCE = max(
    50,
    min(100, int(env("DJANGO_ANTI_ALT_AUTO_ENFORCE_MIN_CONFIDENCE", "90"))),
)
ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_PAIRS = max(1, int(env("DJANGO_ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_PAIRS", "2")))
ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_USERS = max(2, int(env("DJANGO_ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_USERS", "4")))
ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_BUCKETS = max(1, int(env("DJANGO_ANTI_ALT_PUBLIC_IP_CONCURRENT_MIN_BUCKETS", "3")))
ANTI_ALT_CLUSTER_TRIO_MIN_EDGE_DENSITY = _parse_bounded_float(
    "DJANGO_ANTI_ALT_CLUSTER_TRIO_MIN_EDGE_DENSITY",
    1.0,
    min_value=0.0,
    max_value=1.0,
    exclusive_min=True,
)
ANTI_ALT_CLUSTER_MULTI_MIN_EDGE_DENSITY = _parse_bounded_float(
    "DJANGO_ANTI_ALT_CLUSTER_MULTI_MIN_EDGE_DENSITY",
    0.67,
    min_value=0.0,
    max_value=1.0,
    exclusive_min=True,
)
ANTI_ALT_CLUSTER_MIN_NODE_DEGREE = max(1, int(env("DJANGO_ANTI_ALT_CLUSTER_MIN_NODE_DEGREE", "2")))
ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN = max(1, int(env("DJANGO_ANTI_ALT_MAX_ENFORCED_CLUSTERS_PER_SCAN", "20")))
ANTI_ALT_MAX_BANS_PER_SCAN = max(1, int(env("DJANGO_ANTI_ALT_MAX_BANS_PER_SCAN", "40")))
ANTI_ALT_MAX_ENFORCED_USER_RATIO = _parse_bounded_float(
    "DJANGO_ANTI_ALT_MAX_ENFORCED_USER_RATIO",
    0.05,
    min_value=0.0,
    max_value=1.0,
)
ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION = max(1, int(env("DJANGO_ANTI_ALT_CIRCUIT_BREAKER_MIN_POPULATION", "40")))
ANTI_ALT_ALT_FIRST_FREEZE_HOURS = max(1, int(env("DJANGO_ANTI_ALT_ALT_FIRST_FREEZE_HOURS", "48")))
ANTI_ALT_SOFT_ISOLATE_DAYS = max(1, int(env("DJANGO_ANTI_ALT_SOFT_ISOLATE_DAYS", "7")))
ANTI_ALT_WARNING_DECAY_DAYS = max(1, int(env("DJANGO_ANTI_ALT_WARNING_DECAY_DAYS", "90")))
ANTI_ALT_MAIN_REPEAT_BAN_LADDER_DAYS = _parse_positive_int_tuple(
    "DJANGO_ANTI_ALT_MAIN_REPEAT_BAN_LADDER_DAYS",
    (3, 7, 30),
)
ANTI_ALT_APPEAL_IP_LIMIT = max(1, int(env("DJANGO_ANTI_ALT_APPEAL_IP_LIMIT", "10")))
ANTI_ALT_APPEAL_IP_WINDOW_SECONDS = max(1, int(env("DJANGO_ANTI_ALT_APPEAL_IP_WINDOW_SECONDS", "3600")))
ANTI_ALT_TIERED_ENFORCEMENT_ENABLED = env("DJANGO_ANTI_ALT_TIERED_ENFORCEMENT_ENABLED", "1").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ANTI_ALT_RISK_CHALLENGE_ENABLED = env("DJANGO_ANTI_ALT_RISK_CHALLENGE_ENABLED", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ANTI_ALT_EXTRA_DISPOSABLE_EMAIL_DOMAINS = [
    domain.strip().lower()
    for domain in env("DJANGO_ANTI_ALT_EXTRA_DISPOSABLE_EMAIL_DOMAINS", "").split(",")
    if domain.strip()
]

# Site maintenance / scheduled player access cutoff (admin bypass).
# Disabled by default during pytest runs; dedicated tests use override_settings.
SITE_MAINTENANCE_ENABLED = (not RUNNING_TESTS) and (
    env("DJANGO_SITE_MAINTENANCE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
)
SITE_MAINTENANCE_START_AT = "" if RUNNING_TESTS else env("DJANGO_SITE_MAINTENANCE_START_AT", "").strip()
SITE_MAINTENANCE_END_AT = "" if RUNNING_TESTS else env("DJANGO_SITE_MAINTENANCE_END_AT", "").strip()
SITE_MAINTENANCE_ALLOWED_USERNAMES = tuple(
    item.strip().lower()
    for item in env("DJANGO_SITE_MAINTENANCE_ALLOWED_USERNAMES", "admin").split(",")
    if item.strip()
) or ("admin",)
SITE_MAINTENANCE_SHOW_DOMAIN_NOTICE = env("DJANGO_SITE_MAINTENANCE_SHOW_DOMAIN_NOTICE", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
SITE_MAINTENANCE_REOPEN_DISPLAY = env("DJANGO_SITE_MAINTENANCE_REOPEN_DISPLAY", "").strip()
SITE_MAINTENANCE_NEW_URL = env("DJANGO_SITE_MAINTENANCE_NEW_URL", "").strip()
SITE_MAINTENANCE_NEW_DOMAIN = env("DJANGO_SITE_MAINTENANCE_NEW_DOMAIN", "").strip()
SITE_MAINTENANCE_LEGACY_DOMAIN = env("DJANGO_SITE_MAINTENANCE_LEGACY_DOMAIN", "").strip()
SITE_MAINTENANCE_MESSAGE = env("DJANGO_SITE_MAINTENANCE_MESSAGE", "").strip()
