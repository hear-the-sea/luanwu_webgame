from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from asgiref.sync import async_to_sync
from django.contrib.sessions.backends.cached_db import SessionStore as DjangoCachedDBSessionStore
from django.contrib.sessions.models import Session
from django.core.management.utils import get_random_secret_key
from django.db import DatabaseError
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django_redis.cache import RedisCache
from django_redis.exceptions import ConnectionInterrupted
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import InvalidResponse, OutOfMemoryError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from accounts import login_runtime
from accounts import utils as account_utils
from accounts import views as account_views
from accounts.models import UserActiveSession
from common.utils import celery as celery_utils
from core.middleware.single_session import SingleSessionMiddleware
from core.sessions import SessionStore as ResilientSessionStore
from core.utils import cache_lock, side_effects, task_monitoring
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_prod_session_and_cache_settings(*, extra_env: dict[str, str] | None = None) -> dict[str, object]:
    env = {
        **os.environ,
        "DJANGO_DEBUG": "0",
        "DJANGO_ALLOWED_HOSTS": "example.com",
        "DJANGO_SECRET_KEY": get_random_secret_key(),
        "DJANGO_STRICT_INFRA_CONFIG": "0",
        "DJANGO_ENFORCE_DOTENV_PERMISSIONS": "0",
        "DJANGO_DB_ENGINE": "django.db.backends.sqlite3",
        "DJANGO_DB_NAME": ":memory:",
    }
    env.pop("DJANGO_SESSION_ENGINE", None)
    env.pop("DJANGO_SESSION_CACHE_ALIAS", None)
    if extra_env:
        env.update(extra_env)

    script = (
        "import json; from config import settings; "
        "print(json.dumps({"
        "'default_location': settings.CACHES['default']['LOCATION'], "
        "'default_options': settings.CACHES['default']['OPTIONS'], "
        "'sessions_location': settings.CACHES['sessions']['LOCATION'], "
        "'sessions_options': settings.CACHES['sessions']['OPTIONS'], "
        "'session_engine': settings.SESSION_ENGINE, "
        "'session_cache_alias': settings.SESSION_CACHE_ALIAS, "
        "}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


# ============ P0-3: resilient session cache & SessionStore ============


def test_prod_database_settings_isolate_fail_open_session_cache_from_default() -> None:
    cfg = _load_prod_session_and_cache_settings()

    assert cfg["default_location"] == cfg["sessions_location"]
    assert cfg["default_options"].get("IGNORE_EXCEPTIONS", False) is False  # type: ignore[union-attr]
    assert cfg["sessions_options"]["IGNORE_EXCEPTIONS"] is True  # type: ignore[index]
    assert cfg["session_cache_alias"] == "sessions"
    assert cfg["session_engine"] == "core.sessions"


@pytest.mark.parametrize(
    "exc",
    [
        ResponseError("OOM command not allowed when used memory > 'maxmemory'"),
        OutOfMemoryError("OOM command not allowed"),
        RedisConnectionError("connection refused"),
        RedisTimeoutError("socket timed out"),
    ],
)
def test_django_redis_default_fails_closed_while_sessions_alias_ignores_errors(exc: Exception) -> None:
    raw_client = MagicMock()
    raw_client.get.side_effect = exc
    raw_client.set.side_effect = exc
    raw_client.delete.side_effect = exc
    raw_client.exists.side_effect = exc

    default_cache = RedisCache(
        "redis://127.0.0.1:6379/2",
        {"OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"}},
    )
    default_cache.client._clients = [raw_client]

    sessions_cache = RedisCache(
        "redis://127.0.0.1:6379/2",
        {"OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient", "IGNORE_EXCEPTIONS": True}},
    )
    sessions_cache.client._clients = [raw_client]

    with pytest.raises(type(exc)):
        default_cache.get("k")
    with pytest.raises(type(exc)):
        default_cache.set("k", "v", 30)
    with pytest.raises(type(exc)):
        default_cache.delete("k")

    assert sessions_cache.get("k") is None
    assert sessions_cache.set("k", "v", 30) is None
    assert sessions_cache.delete("k") is None
    assert ("k" in sessions_cache) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "exc",
    [
        ResponseError("OOM command not allowed when used memory > 'maxmemory'"),
        RedisConnectionError("redis down"),
    ],
)
def test_django_cached_db_session_store_degrades_with_ignore_exceptions_redis_cache(exc: Exception) -> None:
    seed_store = DjangoCachedDBSessionStore()
    seed_store["player_id"] = 42
    seed_store.save()
    session_key = seed_store.session_key
    assert session_key is not None

    raw_client = MagicMock()
    raw_client.get.side_effect = exc
    raw_client.set.side_effect = exc
    raw_client.delete.side_effect = exc
    raw_client.exists.side_effect = exc

    failing_sessions_cache = RedisCache(
        "redis://127.0.0.1:6379/2",
        {"OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient", "IGNORE_EXCEPTIONS": True}},
    )
    failing_sessions_cache.client._clients = [raw_client]

    store = DjangoCachedDBSessionStore(session_key=session_key)
    store._cache = failing_sessions_cache

    assert store.load() == {"player_id": 42}
    assert async_to_sync(store.aload)() == {"player_id": 42}
    assert store.exists(session_key) is True
    assert async_to_sync(store.aexists)(session_key) is True

    store["player_id"] = 99
    store.save()
    assert store.load() == {"player_id": 99}

    store.delete(session_key)
    assert Session.objects.filter(session_key=session_key).exists() is False


class _ExplodingSessionCache:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def get(self, _key: str, default=None):
        del default
        raise self.exc

    async def aget(self, _key: str, default=None):
        del default
        raise self.exc

    def set(self, _key: str, _value, _timeout=None):
        raise self.exc

    async def aset(self, _key: str, _value, _timeout=None):
        raise self.exc

    def delete(self, _key: str):
        raise self.exc

    async def adelete(self, _key: str):
        raise self.exc

    def __contains__(self, _key: str) -> bool:
        raise self.exc


@pytest.mark.django_db
@pytest.mark.parametrize(
    "exc",
    [
        ConnectionInterrupted(connection=None),
        ResponseError("OOM command not allowed when used memory > 'maxmemory'"),
        InvalidResponse("truncated frame"),
        OSError("network unreachable"),
    ],
)
def test_resilient_session_store_handles_all_cache_infra_errors_sync_and_async(exc: Exception) -> None:
    seed_store = ResilientSessionStore()
    seed_store["hero"] = "songjiang"
    seed_store.save()
    session_key = seed_store.session_key
    assert session_key is not None

    store = ResilientSessionStore(session_key=session_key)
    store._cache = _ExplodingSessionCache(exc)

    assert store.load() == {"hero": "songjiang"}
    assert async_to_sync(store.aload)() == {"hero": "songjiang"}
    assert store.exists(session_key) is True
    assert async_to_sync(store.aexists)(session_key) is True

    store["hero"] = "wusong"
    store.save()
    assert store.load() == {"hero": "wusong"}

    async_to_sync(store.adelete)(session_key)
    assert Session.objects.filter(session_key=session_key).exists() is False

    # Re-create and test sync flush() under cache failure.
    seed_store_2 = ResilientSessionStore()
    seed_store_2["hero"] = "linchong"
    seed_store_2.save()
    session_key_2 = seed_store_2.session_key
    assert session_key_2 is not None

    store_2 = ResilientSessionStore(session_key=session_key_2)
    store_2._cache = _ExplodingSessionCache(exc)
    store_2.flush()
    assert Session.objects.filter(session_key=session_key_2).exists() is False


@pytest.mark.django_db
def test_resilient_session_store_bubbles_programming_errors() -> None:
    seed_store = ResilientSessionStore()
    seed_store["hero"] = "luzhishen"
    seed_store.save()
    session_key = seed_store.session_key
    assert session_key is not None

    class _BadSetCache(_ExplodingSessionCache):
        def get(self, _key: str, default=None):
            return default

    store = ResilientSessionStore(session_key=session_key)
    store._cache = _BadSetCache(AssertionError("broken cache contract"))

    with pytest.raises(AssertionError, match="broken cache contract"):
        store.load()
    with pytest.raises(AssertionError, match="broken cache contract"):
        store.exists(session_key)
    with pytest.raises(AssertionError, match="broken cache contract"):
        store.delete(session_key)


@pytest.mark.django_db
def test_sync_active_session_state_evicts_core_sessions_cache(django_user_model, settings) -> None:
    settings.SESSION_ENGINE = "core.sessions"
    user = django_user_model.objects.create_user(username="resilient_session_evict_user", password="pass123")

    old_store = ResilientSessionStore()
    old_store["_auth_user_id"] = str(user.id)
    old_store.save()
    old_session_key = old_store.session_key
    assert ResilientSessionStore(session_key=old_session_key).load().get("_auth_user_id") == str(user.id)

    UserActiveSession.objects.create(user=user, session_key=old_session_key)

    account_utils._sync_active_session_state(
        user.id,
        "fresh-resilient-session-key",
        f"{account_utils.USER_SESSION_CACHE_PREFIX}{user.id}",
    )

    assert Session.objects.filter(session_key=old_session_key).exists() is False
    assert ResilientSessionStore(session_key=old_session_key).load() == {}


# ============ I-P1-4: SingleSessionMiddleware does not trigger flush DB error ============


@override_settings(SINGLE_SESSION_FAIL_OPEN=False)
def test_single_session_middleware_fail_closed_avoids_secondary_session_flush_error(monkeypatch) -> None:
    request = RequestFactory().get("/map/")
    request.user = SimpleNamespace(id=77, is_authenticated=True)

    class _ExplodingSession:
        session_key = "active-key"
        modified = False

        def flush(self) -> None:
            raise DatabaseError("secondary db error during flush")

    request.session = _ExplodingSession()  # type: ignore[assignment]
    monkeypatch.setattr(
        "core.middleware.single_session._load_active_session_key",
        lambda _user_id: (_ for _ in ()).throw(DatabaseError("primary db error")),
    )

    downstream_called = False

    def _get_response(_req):
        nonlocal downstream_called
        downstream_called = True
        return HttpResponse("ok")

    response = SingleSessionMiddleware(_get_response)(request)

    assert response.status_code == 503
    assert downstream_called is False
    assert request.session.modified is False


# ============ I-P1-1: acquire_best_effort_lock skips global guard on Redis ============


def test_acquire_best_effort_lock_runs_distinct_keys_in_parallel_on_redis_backend(monkeypatch) -> None:
    barrier = threading.Barrier(2, timeout=2.0)

    class _FakeRedisClient:
        def get_client(self, write: bool = True):
            del write
            return object()

    class _FakeRedisCache:
        client = _FakeRedisClient()

        def add(self, _key: str, _value: str, timeout: int | None = None) -> bool:
            del timeout
            assert cache_lock._NON_ATOMIC_CACHE_LOCK_GUARD.locked() is False
            # If the global lock serialized cache.add, this barrier would raise BrokenBarrierError.
            barrier.wait()
            return True

    monkeypatch.setattr(cache_lock, "cache", _FakeRedisCache())
    logger = logging.getLogger(__name__)
    results: list[tuple[bool, bool, str | None]] = []
    errors: list[BaseException] = []

    def _worker(key: str) -> None:
        try:
            results.append(
                cache_lock.acquire_best_effort_lock(
                    key,
                    timeout_seconds=5,
                    logger=logger,
                    log_context="parallel redis test",
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=("lock:parallel:a",))
    t2 = threading.Thread(target=_worker, args=("lock:parallel:b",))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert errors == []
    assert len(results) == 2
    assert all(acquired and from_cache and bool(token) for acquired, from_cache, token in results)


def test_acquire_best_effort_lock_detects_real_django_redis_backend_without_io(monkeypatch) -> None:
    unreachable_redis = RedisCache(
        "redis://192.0.2.1:6379/2",
        {"OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient", "SOCKET_CONNECT_TIMEOUT": 0.1}},
    )
    monkeypatch.setattr(cache_lock, "cache", unreachable_redis)
    assert cache_lock._cache_supports_atomic_add() is True


def test_acquire_best_effort_lock_still_guards_non_redis_backend(monkeypatch) -> None:
    guard_states: list[bool] = []

    class _NonRedisCache:
        def add(self, _key: str, _value: str, timeout: int | None = None) -> bool:
            del timeout
            guard_states.append(cache_lock._NON_ATOMIC_CACHE_LOCK_GUARD.locked())
            return True

    monkeypatch.setattr(cache_lock, "cache", _NonRedisCache())
    acquired, from_cache, token = cache_lock.acquire_best_effort_lock(
        "lock:non-redis:guarded",
        timeout_seconds=5,
        logger=logging.getLogger(__name__),
        log_context="non-redis guard test",
    )

    assert acquired is True
    assert from_cache is True
    assert bool(token)
    assert guard_states == [True]


# ============ I-P1-6: login_runtime ValueError race & cache_unavailable=True ============


@pytest.mark.parametrize(
    ("second_add_result", "second_incr_result", "expected_attempts", "expect_set", "expect_touch"),
    [
        (True, None, 1, False, False),
        (False, 2, 2, False, True),
        (False, ValueError("still missing"), 1, True, False),
    ],
)
def test_login_runtime_increment_handles_expiry_value_error_between_add_and_incr(
    second_add_result: bool,
    second_incr_result: int | Exception | None,
    expected_attempts: int,
    expect_set: bool,
    expect_touch: bool,
) -> None:
    add_results = iter([False, second_add_result])
    incr_results = iter([ValueError("key expired"), second_incr_result])
    set_calls: list[tuple[str, int, int]] = []
    touch_calls: list[tuple[str, int]] = []
    local_calls: list[tuple[str, int, int]] = []
    degraded_calls: list[tuple[str, bool]] = []

    class _RaceCache:
        def add(self, _key: str, _value: int, timeout: int) -> bool:
            del timeout
            return next(add_results)

        def incr(self, _key: str) -> int:
            outcome = next(incr_results)
            if isinstance(outcome, Exception):
                raise outcome
            assert isinstance(outcome, int)
            return outcome

        def set(self, key: str, value: int, timeout: int) -> None:
            set_calls.append((key, value, timeout))

        def touch(self, key: str, timeout: int) -> bool:
            touch_calls.append((key, timeout))
            return True

    attempts = login_runtime.increment_attempt_counter(
        "login_attempts:user:alice",
        cache_obj=_RaceCache(),
        logger=logging.getLogger(__name__),
        settings_obj=SimpleNamespace(DEBUG=False),
        infrastructure_exceptions=CACHE_INFRASTRUCTURE_EXCEPTIONS,
        login_attempt_limit=5,
        login_attempt_window=300,
        safe_cache_get=lambda _k, default=0: default,
        safe_cache_set=lambda _k, _v, timeout=0: None,
        local_cache_set=lambda k, v, timeout: local_calls.append((k, v, timeout)),
        increment_degraded_counter=lambda component, *, cache_unavailable=False: degraded_calls.append(
            (component, cache_unavailable)
        ),
    )

    assert attempts == expected_attempts
    assert bool(set_calls) is expect_set
    assert bool(touch_calls) is expect_touch
    assert local_calls == [("login_attempts:user:alice", expected_attempts, 300)]
    assert degraded_calls == []


@pytest.mark.parametrize("failure_stage", ["add", "incr", "recovery_add"])
def test_login_runtime_passes_cache_unavailable_true_on_degraded_counter(failure_stage: str) -> None:
    degraded_calls: list[tuple[str, bool]] = []
    add_calls = {"count": 0}

    class _FailingCache:
        def add(self, _key: str, _value: int, timeout: int) -> bool:
            del timeout
            add_calls["count"] += 1
            if failure_stage == "add":
                raise ConnectionInterrupted(connection=None)
            if failure_stage == "recovery_add" and add_calls["count"] == 2:
                raise ConnectionInterrupted(connection=None)
            return False

        def incr(self, _key: str) -> int:
            if failure_stage == "incr":
                raise ConnectionInterrupted(connection=None)
            raise ValueError("expired")

        def touch(self, _key: str, timeout: int) -> bool:
            del timeout
            return True

    attempts = login_runtime.increment_attempt_counter(
        "login_attempts:ip:203.0.113.10",
        cache_obj=_FailingCache(),
        logger=logging.getLogger(__name__),
        settings_obj=SimpleNamespace(DEBUG=False),
        infrastructure_exceptions=CACHE_INFRASTRUCTURE_EXCEPTIONS,
        login_attempt_limit=7,
        login_attempt_window=300,
        safe_cache_get=lambda _k, default=0: default,
        safe_cache_set=lambda _k, _v, timeout=0: None,
        local_cache_set=lambda _k, _v, timeout: None,
        increment_degraded_counter=lambda component, *, cache_unavailable=False: degraded_calls.append(
            (component, cache_unavailable)
        ),
    )

    assert attempts == 7
    assert degraded_calls == [("login_security_degraded", True)]


@override_settings(DEBUG=False)
def test_accounts_views_increment_attempt_counter_skips_cache_when_recording_degradation(monkeypatch) -> None:
    monkeypatch.setattr(
        account_views.cache,
        "add",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ConnectionInterrupted(connection=None)),
    )
    monkeypatch.setattr(
        task_monitoring,
        "increment_counter",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not call cache increment_counter")),
    )

    before = task_monitoring.get_degraded_counter("login_security_degraded")
    attempts = account_views._increment_attempt_counter("login_attempts:user:outage")

    assert attempts == account_views.LOGIN_ATTEMPT_LIMIT
    assert task_monitoring.get_degraded_counter("login_security_degraded") == before + 1


def test_safe_apply_async_passes_cache_unavailable_true_on_dispatch_failure(monkeypatch) -> None:
    recorded: list[tuple[str, bool]] = []

    def _record(component: str, *, cache_unavailable: bool = False) -> None:
        recorded.append((component, cache_unavailable))

    monkeypatch.setattr(task_monitoring, "increment_degraded_counter", _record)

    class _FailingTask:
        def apply_async(self, **_kwargs) -> None:
            raise OperationalError("redis broker unavailable")

    ok = celery_utils.safe_apply_async(_FailingTask(), args=[1])

    assert ok is False
    assert recorded == [("celery_dispatch_failed", True)]


def test_side_effects_records_local_degraded_counter_without_touching_cache(monkeypatch) -> None:
    callbacks: list[object] = []
    monkeypatch.setattr(side_effects.transaction, "on_commit", callbacks.append)
    monkeypatch.setattr(
        task_monitoring,
        "increment_counter",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not call cache increment_counter")),
    )

    component = "side_effect_outage_test"
    before = task_monitoring.get_degraded_counter(component)
    side_effects.schedule_best_effort_after_commit(
        lambda: (_ for _ in ()).throw(ConnectionError("redis down")),
        logger=logging.getLogger("tests.infra_resilience"),
        log_message="side effect degraded",
        degraded_component=component,
    )
    assert len(callbacks) == 1
    callback = callbacks[0]
    assert callable(callback)
    callback()

    assert task_monitoring.get_degraded_counter(component) == before + 1
