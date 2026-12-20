from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from django.core.management.utils import get_random_secret_key
from django.db import migrations

PROJECT_ROOT = Path(__file__).resolve().parents[1]
READINESS_SCRIPT = PROJECT_ROOT / "scripts" / "check_web_readiness.py"


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value
    return values


def _read_env_example() -> dict[str, str]:
    return _read_env_file(PROJECT_ROOT / ".env.example")


def _load_readiness_module():
    assert READINESS_SCRIPT.exists(), "readiness healthcheck script must exist"
    spec = importlib.util.spec_from_file_location("check_web_readiness", READINESS_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_settings_import(secret_key: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "DJANGO_DEBUG": "0",
        "DJANGO_ALLOWED_HOSTS": "example.com",
        "DJANGO_SECRET_KEY": secret_key,
        "DJANGO_STRICT_INFRA_CONFIG": "0",
        "DJANGO_ENFORCE_DOTENV_PERMISSIONS": "0",
        "DJANGO_DB_ENGINE": "django.db.backends.sqlite3",
        "DJANGO_DB_NAME": ":memory:",
    }
    return subprocess.run(
        [sys.executable, "-c", "from config.settings import SECRET_KEY; print(SECRET_KEY)"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_dotenv_permissions_reject_group_or_other_read_access(tmp_path: Path) -> None:
    from config.settings.security import _validate_dotenv_permissions

    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("DJANGO_SECRET_KEY=not-a-real-secret\n", encoding="utf-8")
    dotenv_path.chmod(0o644)

    with pytest.raises(RuntimeError, match=r"chmod 600 \.env"):
        _validate_dotenv_permissions(dotenv_path)

    dotenv_path.chmod(0o600)
    _validate_dotenv_permissions(dotenv_path)


def test_readiness_request_uses_fixed_loopback_url_and_explicit_healthcheck_host() -> None:
    module = _load_readiness_module()

    request = module.build_readiness_request(
        {
            "DJANGO_HEALTHCHECK_HOST": "health.internal",
            "DJANGO_ALLOWED_HOSTS": "public.example,admin.example",
            "DJANGO_SECURE_SSL_REDIRECT": "0",
        }
    )

    assert request.full_url == "http://127.0.0.1:8000/health/ready"
    assert request.get_header("Host") == "health.internal"
    assert request.get_header("X-forwarded-proto") is None


def test_readiness_request_falls_back_to_first_allowed_host() -> None:
    module = _load_readiness_module()

    request = module.build_readiness_request(
        {
            "DJANGO_ALLOWED_HOSTS": "first.example, second.example",
            "DJANGO_SECURE_SSL_REDIRECT": "0",
        }
    )

    assert request.get_header("Host") == "first.example"


def test_readiness_request_marks_https_when_ssl_redirect_is_enabled() -> None:
    module = _load_readiness_module()

    request = module.build_readiness_request(
        {
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "DJANGO_SECURE_SSL_REDIRECT": "1",
        }
    )

    assert request.get_header("X-forwarded-proto") == "https"


@pytest.mark.parametrize(
    ("extra_env", "expected_proto"),
    [
        ({}, "https"),
        ({"DJANGO_DEBUG": "0"}, "https"),
        ({"DJANGO_DEBUG": "1"}, None),
        ({"DJANGO_DEBUG": "0", "DJANGO_SECURE_SSL_REDIRECT": "0"}, None),
        ({"DJANGO_DEBUG": "1", "DJANGO_SECURE_SSL_REDIRECT": "1"}, "https"),
    ],
)
def test_readiness_request_matches_security_ssl_redirect_default(
    extra_env: dict[str, str],
    expected_proto: str | None,
) -> None:
    module = _load_readiness_module()

    request = module.build_readiness_request({"DJANGO_ALLOWED_HOSTS": "example.com", **extra_env})

    assert request.get_header("X-forwarded-proto") == expected_proto


def test_readiness_main_uses_ten_second_timeout_and_accepts_only_2xx(monkeypatch) -> None:
    module = _load_readiness_module()
    calls = []

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback) -> None:
            return None

    def open_success(request, *, timeout):
        calls.append((request, timeout))
        return Response(204)

    class Opener:
        open = staticmethod(open_success)

    handlers = []

    def build_opener(handler):
        handlers.append(handler)
        return Opener()

    monkeypatch.setattr(module.urllib.request, "build_opener", build_opener)
    assert module.main({"DJANGO_ALLOWED_HOSTS": "example.com"}) == 0
    assert calls[0][1] == 10
    assert isinstance(handlers[0], module.NoRedirectHandler)

    Opener.open = staticmethod(lambda request, *, timeout: Response(302))
    with pytest.raises(RuntimeError, match="non-success status 302"):
        module.main({"DJANGO_ALLOWED_HOSTS": "example.com"})


def test_prod_compose_passes_redis_password_to_redis_container() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))

    redis_environment = compose["services"]["redis"].get("environment") or {}

    assert redis_environment["REDIS_PASSWORD"] == "${REDIS_PASSWORD:?set REDIS_PASSWORD in .env.docker}"


def test_prod_compose_declares_8gb_memory_guardrails_and_single_child_baseline() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    expected_memory = {
        "redis": ("${REDIS_MEMORY_LIMIT:-512m}", "${REDIS_MEMORY_RESERVATION:-128m}"),
        "db": ("${MYSQL_MEMORY_LIMIT:-2048m}", "${MYSQL_MEMORY_RESERVATION:-1024m}"),
        "web": ("${WEB_MEMORY_LIMIT:-1024m}", "${WEB_MEMORY_RESERVATION:-512m}"),
        "worker": ("${CELERY_WORKER_MEMORY_LIMIT:-384m}", "${CELERY_WORKER_MEMORY_RESERVATION:-160m}"),
        "worker_battle": (
            "${CELERY_WORKER_MEMORY_LIMIT:-384m}",
            "${CELERY_WORKER_MEMORY_RESERVATION:-160m}",
        ),
        "worker_timer": (
            "${CELERY_TIMER_WORKER_MEMORY_LIMIT:-1024m}",
            "${CELERY_TIMER_WORKER_MEMORY_RESERVATION:-512m}",
        ),
        "worker_timer_scan": (
            "${CELERY_TIMER_SCAN_MEMORY_LIMIT:-384m}",
            "${CELERY_TIMER_SCAN_MEMORY_RESERVATION:-160m}",
        ),
        "worker_timer_safety": (
            "${CELERY_TIMER_SAFETY_MEMORY_LIMIT:-512m}",
            "${CELERY_TIMER_SAFETY_MEMORY_RESERVATION:-256m}",
        ),
        "worker_timer_maintenance": (
            "${CELERY_TIMER_MAINTENANCE_MEMORY_LIMIT:-768m}",
            "${CELERY_TIMER_MAINTENANCE_MEMORY_RESERVATION:-384m}",
        ),
        "beat": ("${CELERY_BEAT_MEMORY_LIMIT:-192m}", "${CELERY_BEAT_MEMORY_RESERVATION:-128m}"),
        "caddy": ("${CADDY_MEMORY_LIMIT:-256m}", "${CADDY_MEMORY_RESERVATION:-128m}"),
    }

    for service_name, (memory_limit, memory_reservation) in expected_memory.items():
        assert services[service_name]["mem_limit"] == memory_limit
        assert services[service_name]["mem_reservation"] == memory_reservation

    for service_name in (
        "worker",
        "worker_battle",
        "worker_timer_scan",
        "worker_timer_maintenance",
    ):
        command = services[service_name]["command"]
        assert "${CELERY_PREFETCH_MULTIPLIER:-1}" in command
        assert "${CELERY_MAX_TASKS_PER_CHILD:-200}" in command
        assert "${CELERY_MAX_MEMORY_PER_CHILD:-180000}" in command

    timer_command = services["worker_timer"]["command"]
    assert "${CELERY_MAX_TASKS_PER_CHILD:-200}" in timer_command
    assert "${CELERY_TIMER_MAX_MEMORY_PER_CHILD:-500000}" in timer_command

    safety_command = services["worker_timer_safety"]["command"]
    assert "${CELERY_PREFETCH_MULTIPLIER:-1}" in safety_command
    assert "${CELERY_MAX_TASKS_PER_CHILD:-200}" in safety_command
    assert "${CELERY_TIMER_SAFETY_MAX_MEMORY_PER_CHILD:-400000}" in safety_command

    assert services["db"]["command"] == [
        "--innodb-buffer-pool-size=${MYSQL_INNODB_BUFFER_POOL_SIZE:-768M}",
        "--innodb-redo-log-capacity=${MYSQL_INNODB_REDO_LOG_CAPACITY:-512M}",
        "--innodb-io-capacity=${MYSQL_INNODB_IO_CAPACITY:-1000}",
        "--innodb-io-capacity-max=${MYSQL_INNODB_IO_CAPACITY_MAX:-2000}",
        "--innodb-flush-log-at-trx-commit=${MYSQL_INNODB_FLUSH_LOG_AT_TRX_COMMIT:-2}",
        "--sync-binlog=${MYSQL_SYNC_BINLOG:-100}",
        "--max-connections=${MYSQL_MAX_CONNECTIONS:-96}",
        "--thread-cache-size=${MYSQL_THREAD_CACHE_SIZE:-32}",
        "--wait-timeout=${MYSQL_WAIT_TIMEOUT:-600}",
        "--binlog-expire-logs-seconds=${MYSQL_BINLOG_EXPIRE_LOGS_SECONDS:-86400}",
        "--max-binlog-size=${MYSQL_MAX_BINLOG_SIZE:-256M}",
        "--tmp-table-size=${MYSQL_TMP_TABLE_SIZE:-16M}",
        "--max-heap-table-size=${MYSQL_MAX_HEAP_TABLE_SIZE:-16M}",
    ]
    redis_command = services["redis"]["command"][-1]
    assert "--appendonly ${REDIS_APPENDONLY:-yes}" in redis_command
    assert "--appendfsync ${REDIS_APPENDFSYNC:-everysec}" in redis_command
    assert "--no-appendfsync-on-rewrite ${REDIS_NO_APPENDFSYNC_ON_REWRITE:-yes}" in redis_command
    redis_environment = services["redis"]["environment"]
    assert redis_environment["REDIS_MAXMEMORY"] == "${REDIS_MAXMEMORY:-256mb}"
    assert redis_environment["REDIS_MAXMEMORY_POLICY"] == "${REDIS_MAXMEMORY_POLICY:-noeviction}"


def test_prod_env_example_matches_8gb_memory_and_queue_baseline() -> None:
    values = _read_env_file(PROJECT_ROOT / ".env.docker.prod.example")

    assert values["CELERY_DEFAULT_CONCURRENCY"] == "1"
    assert values["CELERY_BATTLE_CONCURRENCY"] == "1"
    assert values["CELERY_TIMER_CONCURRENCY"] == "1"
    assert values["CELERY_TIMER_SCAN_CONCURRENCY"] == "1"
    assert values["CELERY_TIMER_MAINTENANCE_CONCURRENCY"] == "1"
    assert values["CELERY_TIMER_SAFETY_CONCURRENCY"] == "1"
    assert values["CELERY_MAX_TASKS_PER_CHILD"] == "200"
    assert values["CELERY_MAX_MEMORY_PER_CHILD"] == "180000"
    assert values["CELERY_TIMER_MAX_MEMORY_PER_CHILD"] == "500000"
    assert values["CELERY_TIMER_SAFETY_MAX_MEMORY_PER_CHILD"] == "400000"
    assert values["CELERY_PERSISTENT_ETA_MAX_SECONDS"] == "300"
    assert values["CELERY_GUEST_TRAINING_ETA_MAX_SECONDS"] == "300"
    assert values["WEB_CONCURRENCY"] == "2"
    assert values["UVICORN_TIMEOUT_KEEP_ALIVE"] == "60"
    assert values["UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN"] == "60"
    assert values["DJANGO_HTTP_ADMISSION_MAX_CONCURRENCY"] == "12"
    assert values["DJANGO_SESSION_ENGINE"] == "core.sessions"
    assert values["DJANGO_HEALTH_CHECK_CACHE_TTL_SECONDS"] == "10"
    assert values["DJANGO_HEALTH_CHECK_CELERY_INSPECT_PING"] == "0"
    assert values["DJANGO_HEAVY_PAGE_GET_RATE_LIMIT_ENABLED"] == "1"
    assert values["DJANGO_HEAVY_PAGE_GET_USER_LIMIT"] == "30"
    assert values["DJANGO_HEAVY_PAGE_GET_IP_LIMIT"] == "90"
    assert values["DJANGO_HEAVY_PAGE_GET_WINDOW_SECONDS"] == "60"
    assert values["DJANGO_DB_CONNECT_TIMEOUT"] == "5"
    assert values["DJANGO_DB_READ_TIMEOUT"] == "60"
    assert values["DJANGO_DB_WRITE_TIMEOUT"] == "60"
    assert values["REDIS_SOCKET_CONNECT_TIMEOUT"] == "2"
    assert values["REDIS_SOCKET_TIMEOUT"] == "2"
    assert values["REDIS_CHANNEL_SOCKET_TIMEOUT"] == "10"
    assert values["MYSQL_INNODB_BUFFER_POOL_SIZE"] == "768M"
    assert values["MYSQL_INNODB_REDO_LOG_CAPACITY"] == "512M"
    assert values["MYSQL_INNODB_IO_CAPACITY"] == "1000"
    assert values["MYSQL_INNODB_IO_CAPACITY_MAX"] == "2000"
    assert values["MYSQL_INNODB_FLUSH_LOG_AT_TRX_COMMIT"] == "2"
    assert values["MYSQL_SYNC_BINLOG"] == "100"
    assert values["MYSQL_MAX_CONNECTIONS"] == "96"
    assert values["MYSQL_THREAD_CACHE_SIZE"] == "32"
    assert values["MYSQL_WAIT_TIMEOUT"] == "600"
    assert values["MYSQL_BINLOG_EXPIRE_LOGS_SECONDS"] == "86400"
    assert values["MYSQL_MAX_BINLOG_SIZE"] == "256M"
    assert values["DJANGO_DB_CONN_MAX_AGE"] == "60"
    assert values["DJANGO_DB_CONN_HEALTH_CHECKS"] == "1"
    assert values["DJANGO_ONLINE_PRESENCE_FAILURE_COOLDOWN_SECONDS"] == "30"
    assert values["DJANGO_RESOURCE_SYNC_TASK_MIN_INTERVAL_SECONDS"] == "900"
    assert values["DJANGO_CLEANUP_BATTLE_REPORT_BATCH_SIZE"] == "50"
    assert values["DJANGO_RESOURCE_EVENT_RETENTION_DAYS"] == "7"
    assert values["DJANGO_BATTLE_REPORT_RETENTION_DAYS"] == "7"
    assert values["DJANGO_MISSION_RUN_RETENTION_DAYS"] == "7"
    assert values["DJANGO_GUEST_RECRUITMENT_RETENTION_DAYS"] == "3"
    assert values["DJANGO_BOT_COMPLETION_EVENT_RETENTION_DAYS"] == "3"
    assert values["DJANGO_BOT_MAINTENANCE_CYCLE_RETENTION_DAYS"] == "3"
    assert values["DJANGO_BOT_MAINTENANCE_ATTEMPT_RETENTION_DAYS"] == "3"
    assert values["DJANGO_BOT_SAFETY_METRIC_EVENT_RETENTION_DAYS"] == "3"
    assert values["REDIS_MAXMEMORY"] == "256mb"
    assert values["REDIS_MAXMEMORY_POLICY"] == "noeviction"
    assert values["REDIS_APPENDONLY"] == "yes"
    assert values["REDIS_APPENDFSYNC"] == "everysec"
    assert values["REDIS_NO_APPENDFSYNC_ON_REWRITE"] == "yes"

    # Every Compose fallback must agree with the production template. Count
    # shared worker limits once per service, not once per environment key.
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    totals = {"mem_limit": 0, "mem_reservation": 0}
    for service in compose["services"].values():
        memory = {}
        for field in totals:
            expression = service[field]
            assert expression.startswith("${") and expression.endswith("}")
            key, fallback = expression[2:-1].split(":-", 1)
            assert values[key] == fallback
            assert fallback.endswith("m")
            memory[field] = int(fallback[:-1])
            totals[field] += memory[field]
        assert 0 < memory["mem_reservation"] <= memory["mem_limit"]
    assert totals == {"mem_limit": 7488, "mem_reservation": 3552}


def test_prod_env_requires_a_non_empty_redis_password() -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["REDIS_PASSWORD"] == "change-me-strong-redis-password"


def test_prod_compose_waits_for_dependency_and_application_readiness() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    assert "healthcheck" in services["redis"]
    assert "healthcheck" in services["db"]
    assert "healthcheck" in services["web"]
    assert services["web"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert services["web"]["depends_on"]["redis"]["condition"] == "service_healthy"
    assert services["caddy"]["depends_on"]["web"]["condition"] == "service_healthy"
    web_healthcheck = services["web"]["healthcheck"]
    assert web_healthcheck["test"] == ["CMD", "python", "scripts/check_web_readiness.py"]
    assert web_healthcheck["timeout"] == "12s"
    web_command = services["web"]["command"]
    assert "uvicorn" in web_command
    assert "--workers" in web_command
    assert "${WEB_CONCURRENCY:-2}" in web_command
    assert "--timeout-keep-alive" in web_command
    assert "${UVICORN_TIMEOUT_KEEP_ALIVE:-60}" in web_command
    assert "--timeout-graceful-shutdown" in web_command
    assert "${UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN:-60}" in web_command
    assert "--ws-max-size" in web_command
    assert "65536" in web_command
    assert services["web"]["ulimits"]["nofile"] == {"soft": 65536, "hard": 65536}


def test_prod_env_declares_explicit_healthcheck_host() -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["DJANGO_HEALTHCHECK_HOST"] == "luanwu.raywish.cn"


def test_prod_env_declares_caddy_and_websocket_capacity_defaults() -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["CADDY_SITE_ADDRESS"] == "luanwu.raywish.cn"
    assert values["DJANGO_WEBSOCKET_MAX_CONNECTIONS_PER_IP"] == "20"
    assert values["DJANGO_WEBSOCKET_HANDSHAKE_RATE_PER_SECOND"] == "10"
    assert values["DJANGO_WEBSOCKET_HANDSHAKE_BURST"] == "20"
    assert values["DJANGO_WEBSOCKET_IP_CONNECTION_SLOT_TTL_SECONDS"] == "120"


@pytest.mark.parametrize(
    "filename",
    [".env.example", ".env.docker.example", ".env.docker.prod.example"],
)
def test_env_examples_declare_worker_owned_websocket_capacity_defaults(filename: str) -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / filename).read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["DJANGO_WEBSOCKET_MAX_CONNECTIONS_PER_USER"] == "12"
    assert values["DJANGO_WEBSOCKET_CONNECTION_SLOT_TTL_SECONDS"] == "30"
    assert values["DJANGO_WEBSOCKET_WORKER_LEASE_TTL_SECONDS"] == "8"
    assert values["DJANGO_WEBSOCKET_WORKER_LEASE_HEARTBEAT_SECONDS"] == "2"


def test_base_loads_reconnect_policy_before_authenticated_websocket_clients() -> None:
    template = (PROJECT_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    policy_position = template.index("js/websocket_reconnect.js")

    assert policy_position < template.index("js/notifications.js")
    assert policy_position < template.index("js/online_stats.js")
    assert policy_position < template.index("js/chat_widget_connection.js")


@pytest.mark.parametrize(
    "secret_key",
    [
        "please-change-me-in-production",
        "x" * 49,
        "x" * 50,
        "django-insecure-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ",
    ],
)
def test_production_rejects_placeholder_or_short_secret_keys(secret_key: str) -> None:
    result = _run_settings_import(secret_key)

    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY must be at least 50 characters" in result.stderr


def test_production_accepts_strong_secret_key() -> None:
    secret_key = get_random_secret_key()

    result = _run_settings_import(secret_key)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == secret_key


def test_blueprint_reward_claim_index_matches_migration_and_backend_name_limit() -> None:
    from guilds.models import GuildBlueprintRewardClaim

    create_migration = importlib.import_module("guilds.migrations.0021_guild_blueprint_reward_claim")
    rename_migration = importlib.import_module("guilds.migrations.0022_rename_blueprint_reward_claim_index")
    fields = ("member", "rarity", "claimed_at")
    model_indexes = {tuple(index.fields): index.name for index in GuildBlueprintRewardClaim._meta.indexes}
    create_indexes = {
        tuple(operation.index.fields): operation.index.name
        for operation in create_migration.Migration.operations
        if isinstance(operation, migrations.AddIndex)
    }
    rename_operations = [
        operation
        for operation in rename_migration.Migration.operations
        if isinstance(operation, migrations.RenameIndex)
    ]

    assert model_indexes[fields] == "guild_bp_member_rarity_idx"
    assert create_indexes[fields] == "guild_bp_claim_member_rarity_idx"
    assert len(rename_operations) == 1
    assert rename_operations[0].old_name == create_indexes[fields]
    assert rename_operations[0].new_name == model_indexes[fields]
    assert len(model_indexes[fields]) <= 30


def test_prod_runbook_compose_commands_load_env_docker_for_interpolation() -> None:
    runbook = (PROJECT_ROOT / "docs" / "runbook_deploy_docker.md").read_text(encoding="utf-8")

    assert 'docker compose --env-file ".env.docker" -f "docker-compose.prod.yml"' in runbook
    assert 'docker compose -f "docker-compose.prod.yml"' not in runbook


def test_prod_env_example_usage_loads_env_docker_for_compose_interpolation() -> None:
    env_example = (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8")

    assert "docker compose --env-file .env.docker -f docker-compose.prod.yml up -d --build" in env_example


def test_prod_compose_uses_caddy_as_the_only_public_ingress() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    assert "nginx" not in services
    assert "caddy" in services

    caddy = services["caddy"]
    assert caddy["image"] == "caddy:2.10-alpine"
    assert caddy["ports"] == ["80:80", "443:443"]
    assert caddy["environment"]["CADDY_SITE_ADDRESS"] == (
        "${CADDY_SITE_ADDRESS:?set CADDY_SITE_ADDRESS in .env.docker}"
    )
    assert caddy["depends_on"]["web"]["condition"] == "service_healthy"
    assert "./docker/caddy/Caddyfile:/etc/caddy/Caddyfile:ro" in caddy["volumes"]
    assert "./runtime/staticfiles:/srv/staticfiles:ro" in caddy["volumes"]
    assert "./runtime/media:/srv/media:ro" in caddy["volumes"]
    assert "caddy_data:/data" in caddy["volumes"]
    assert "caddy_config:/config" in caddy["volumes"]
    assert "caddy_data" in compose["volumes"]
    assert "caddy_config" in compose["volumes"]

    for service_name in (
        "web",
        "worker",
        "worker_battle",
        "worker_timer",
        "worker_timer_scan",
        "worker_timer_safety",
        "worker_timer_maintenance",
        "beat",
    ):
        assert services[service_name]["env_file"] == "${WEBGAME_ENV_FILE:-.env.docker}"


def test_caddyfile_preserves_static_media_and_proxy_behavior() -> None:
    caddyfile = (PROJECT_ROOT / "docker" / "caddy" / "Caddyfile").read_text(encoding="utf-8")

    assert "{$CADDY_SITE_ADDRESS}" in caddyfile
    assert "encode zstd gzip" in caddyfile
    assert "request_body" in caddyfile
    assert "max_size 20MB" in caddyfile
    assert r"^/static/.+\.[0-9a-f]{12}\..+$" in caddyfile
    assert 'Cache-Control "public, max-age=31536000, immutable"' in caddyfile
    assert 'Cache-Control "public, max-age=3600"' in caddyfile
    assert 'Cache-Control "public, max-age=604800, stale-while-revalidate=2592000"' in caddyfile
    assert "root * /srv/staticfiles" in caddyfile
    assert "root * /srv/media" in caddyfile
    assert "reverse_proxy web:8000" in caddyfile
    assert "protocols h1 h2" in caddyfile
    assert "trusted_proxies static {$CADDY_TRUSTED_PROXIES}" in caddyfile
    assert "trusted_proxies_strict" in caddyfile
    assert "client_ip_headers X-Forwarded-For" in caddyfile
    assert "private_ranges" not in caddyfile

    handle_blocks = []
    pos = 0
    while True:
        start = caddyfile.find("handle {", pos)
        if start == -1:
            break
        depth = 0
        end = -1
        for idx in range(start + len("handle "), len(caddyfile)):
            if caddyfile[idx] == "{":
                depth += 1
            elif caddyfile[idx] == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        assert end != -1, "unbalanced braces in Caddyfile handle block"
        handle_blocks.append(caddyfile[start:end])
        pos = end

    proxy_blocks = [block for block in handle_blocks if "reverse_proxy web:8000" in block]
    assert len(proxy_blocks) == 1
    proxy_block = proxy_blocks[0]
    header_start = proxy_block.index("header {")
    header_end = proxy_block.index("}", header_start)
    header_lines = [line.strip() for line in proxy_block[header_start:header_end].splitlines()]
    assert '?X-Content-Type-Options "nosniff"' in header_lines
    assert '?Referrer-Policy "same-origin"' in header_lines
    assert any(line.startswith("?Content-Security-Policy-Report-Only ") for line in header_lines)
    assert "defer" in header_lines


def test_caddy_upstream_proxy_trust_is_opt_in() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    assert compose["services"]["caddy"]["environment"]["CADDY_TRUSTED_PROXIES"] == "${CADDY_TRUSTED_PROXIES:-}"
    lines = (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines()
    assert "CADDY_TRUSTED_PROXIES=" in lines


def test_nginx_deployment_artifact_is_removed() -> None:
    assert not (PROJECT_ROOT / "docker" / "nginx" / "default.conf").exists()


def test_prod_env_does_not_auto_sync_deleting_guest_templates_on_web_startup() -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["DJANGO_SYNC_GUEST_TEMPLATES"] == "0"


def test_dockerfile_installs_locked_runtime_requirements() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "COPY requirements.lock.txt /app/requirements.lock.txt" in dockerfile
    assert "pip install --no-cache-dir -r /app/requirements.lock.txt" in dockerfile


def test_env_example_uses_local_development_defaults() -> None:
    values = _read_env_example()

    assert values["DJANGO_DEBUG"] == "1"
    assert values["DJANGO_DB_ENGINE"] == "django.db.backends.sqlite3"
    assert values["DJANGO_DB_NAME"] == "db.sqlite3"
    assert values["DJANGO_SECURE_SSL_REDIRECT"] == "0"


@pytest.mark.parametrize("filename", [".env.example", ".env.docker.example", ".env.docker.prod.example"])
def test_env_examples_define_split_timer_concurrencies(filename: str) -> None:
    values = _read_env_file(PROJECT_ROOT / filename)

    expected_scan_concurrency = "1" if filename == ".env.docker.prod.example" else "2"
    assert values["CELERY_TIMER_SCAN_CONCURRENCY"] == expected_scan_concurrency
    assert values["CELERY_TIMER_MAINTENANCE_CONCURRENCY"] == "1"
    assert values["CELERY_TIMER_SAFETY_CONCURRENCY"] == "1"


def test_prod_env_enables_full_async_readiness_checks() -> None:
    values: dict[str, str] = {}
    for line in (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key] = value

    assert values["DJANGO_HEALTH_CHECK_CELERY_BROKER"] == "1"
    assert values["DJANGO_HEALTH_CHECK_CELERY_WORKERS"] == "1"
    assert values["DJANGO_HEALTH_CHECK_CELERY_BEAT"] == "1"
    assert values["DJANGO_HEALTH_CHECK_CELERY_ROUNDTRIP"] == "1"


def test_prod_runbook_chowns_runtime_dirs_for_appuser_collectstatic() -> None:
    runbook = (PROJECT_ROOT / "docs" / "runbook_deploy_docker.md").read_text(encoding="utf-8")

    assert 'chown -R "10001:10001" "runtime/staticfiles" "runtime/media" "runtime/celerybeat"' in runbook
    assert "read_only: true" in runbook
    assert "DJANGO_COLLECTSTATIC=1" in runbook
    assert "/app/staticfiles" in runbook


def test_prod_collectstatic_only_runs_where_staticfiles_volume_is_writable() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))

    app_services = [
        "web",
        "worker",
        "worker_battle",
        "worker_timer",
        "worker_timer_scan",
        "worker_timer_safety",
        "worker_timer_maintenance",
        "beat",
    ]
    for service_name in app_services:
        service = compose["services"][service_name]
        volumes = service.get("volumes") or []
        has_staticfiles_volume = any(
            ":".join(volume.split(":")[:2]) == "./runtime/staticfiles:/app/staticfiles" for volume in volumes
        )
        environment = service.get("environment") or {}

        if has_staticfiles_volume:
            continue

        assert environment["DJANGO_COLLECTSTATIC"] == "0", service_name


def test_prod_runbook_documents_caddy_automatic_https() -> None:
    runbook = (PROJECT_ROOT / "docs" / "runbook_deploy_docker.md").read_text(encoding="utf-8")

    assert "Caddy" in runbook
    assert "自动申请和续期" in runbook
    assert "80/443" in runbook
    assert "caddy_data" in runbook
    assert "DJANGO_SECURE_SSL_REDIRECT=1" in runbook
    assert 'caddy validate --config "/etc/caddy/Caddyfile"' in runbook


def test_prod_compose_celery_services_disable_migrations_and_wait_for_healthy_deps() -> None:
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    for service_name in (
        "worker",
        "worker_battle",
        "worker_timer",
        "worker_timer_scan",
        "worker_timer_safety",
        "worker_timer_maintenance",
        "beat",
    ):
        service = services[service_name]
        assert service["environment"]["DJANGO_RUN_MIGRATIONS"] == "0", service_name
        assert service["depends_on"]["db"]["condition"] == "service_healthy", service_name
        assert service["depends_on"]["redis"]["condition"] == "service_healthy", service_name


def test_entrypoint_skips_migrations_for_celery_and_times_out_on_cache_ping_mismatch() -> None:
    entrypoint = (PROJECT_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'if [[ "${DJANGO_RUN_MIGRATIONS:-0}" == "1" && "${1:-}" != "celery" ]]; then' in entrypoint
    assert 'if [[ "${DJANGO_COLLECTSTATIC:-0}" == "1" ]]; then' in entrypoint
    assert "uvicorn | daphne | true)" in entrypoint
    assert "python)" in entrypoint
    assert '[[ "${2:-}" == "manage.py" && "${3:-}" == "runserver" ]]' in entrypoint

    blocks = entrypoint.split("python - <<'PY'\n")
    redis_wait_script = blocks[2].split("\nPY\n", 1)[0]

    clock = {"now": 0.0}
    sleeps: list[float] = []

    class _DummyCache:
        def set(self, key: str, value: str, timeout: int = 5) -> None:
            return None

        def get(self, key: str):
            return None

    def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    import types

    fake_django = types.ModuleType("django")
    fake_django.setup = lambda: None  # type: ignore[attr-defined]
    fake_conf = types.ModuleType("django.conf")
    fake_conf.settings = types.SimpleNamespace(DEBUG=False, RUNNING_TESTS=False)  # type: ignore[attr-defined]
    fake_cache_mod = types.ModuleType("django.core.cache")
    fake_cache_mod.cache = _DummyCache()  # type: ignore[attr-defined]
    fake_time = types.SimpleNamespace(time=lambda: clock["now"], sleep=_fake_sleep)
    fake_os = types.SimpleNamespace(environ={"DJANGO_WAIT_FOR_REDIS_SECONDS": "2"})

    saved_modules = {
        name: sys.modules.get(name) for name in ("django", "django.conf", "django.core.cache", "time", "os")
    }
    try:
        sys.modules["django"] = fake_django
        sys.modules["django.conf"] = fake_conf
        sys.modules["django.core.cache"] = fake_cache_mod
        sys.modules["time"] = fake_time  # type: ignore[assignment]
        sys.modules["os"] = fake_os  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="unexpected ping value: None"):
            exec(compile(redis_wait_script, "entrypoint.sh", "exec"), {})
    finally:
        for name, module in saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    assert sleeps == [1, 1, 1]


def test_ignore_files_block_frontend_tests_backups_and_aws_dir() -> None:
    dockerignore_lines = {
        line.strip()
        for line in (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for pattern in (
        "static/js/tests/",
        "*.sql",
        "*.dump",
        "*.zst",
        "*.bak",
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "backups/",
    ):
        assert pattern in dockerignore_lines, pattern

    gitignore_lines = {
        line.strip()
        for line in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert ".aws/" in gitignore_lines


def test_prepare_runtime_dirs_avoids_world_writable_permissions() -> None:
    script_path = PROJECT_ROOT / "scripts" / "prepare_runtime_dirs.sh"
    script = script_path.read_text(encoding="utf-8")

    assert "a+rwX" not in script
    assert 'if [[ "${CURRENT_UID}" != "0" && "${CURRENT_UID}" != "10001" ]]; then' in script
    assert "chown -R 10001:10001" in script
    assert "chmod 0755" in script
    assert "chmod 0644" in script
    assert "chmod 0700" in script
    assert "chmod 0600" in script

    if os.geteuid() not in (0, 10001):
        result = subprocess.run(["bash", str(script_path)], capture_output=True, text=True, check=False)
        assert result.returncode == 1
        assert "as root (sudo) or UID 10001" in result.stderr


def test_runbook_does_not_recommend_throwaway_reload_or_missing_gate_e_workflow() -> None:
    runbook = (PROJECT_ROOT / "docs" / "runbook_deploy_docker.md").read_text(encoding="utf-8")
    config_doc = (PROJECT_ROOT / "docs" / "config_data.md").read_text(encoding="utf-8")

    assert 'run --rm "web" \\\n  python manage.py reload_runtime_configs' not in runbook
    assert "仅刷新" in runbook
    assert "未挂载 `./data` 卷" in runbook
    assert "WEBGAME_IMAGE" in runbook
    assert "sudo bash scripts/prepare_runtime_dirs.sh" in runbook
    assert "仅刷新当前进程" in config_doc
    assert "未挂载 `./data` 卷" in config_doc
    assert not (PROJECT_ROOT / ".github" / "workflows" / "virtual_player_readiness.yml").exists()
    assert "暂未存在独立的 `virtual_player_readiness.yml`" in runbook
    assert "7488 MiB" in runbook
    assert "3552 MiB" in runbook
    assert "UVICORN_TIMEOUT_KEEP_ALIVE=60" in runbook
    assert "DAPHNE_HTTP_TIMEOUT" not in runbook
    assert "每用户上限为 `12`" in runbook
    assert "chmod 0700" in runbook
    prod_env = (PROJECT_ROOT / ".env.docker.prod.example").read_text(encoding="utf-8")
    assert "DJANGO_ANTI_ALT_AUTO_ENFORCE=0" in prod_env
    assert "`release` profile" in prod_env
