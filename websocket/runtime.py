"""Shared ASGI runtime helpers for WebSocket concurrency and protocol cleanup."""

from __future__ import annotations

import functools
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ParamSpec, TypeVar

from channels.db import database_sync_to_async
from django.conf import settings

P = ParamSpec("P")
R = TypeVar("R")

WEBSOCKET_DB_EXECUTOR_MAX_WORKERS = 4

_db_executor_lock = threading.Lock()
_db_executor: ThreadPoolExecutor | None = None

_closed_exc_types: list[type[Exception]] = []
try:
    from autobahn.exception import Disconnected as _AutobahnDisconnected
except ImportError:  # pragma: no cover - optional ASGI server dependency
    pass
else:
    _closed_exc_types.append(_AutobahnDisconnected)

try:
    from uvicorn.protocols.utils import ClientDisconnected as _UvicornClientDisconnected
except ImportError:  # pragma: no cover - optional ASGI server dependency
    pass
else:
    _closed_exc_types.append(_UvicornClientDisconnected)

CLOSED_WEBSOCKET_EXCEPTIONS: tuple[type[Exception], ...] = tuple(_closed_exc_types)

_CLOSED_ASGI_WEBSOCKET_MESSAGES = (
    "Unexpected ASGI message 'websocket.send'",
    "Unexpected ASGI message 'websocket.close'",
    "Unexpected ASGI message 'websocket.accept'",
)
_CLOSED_ASGI_WEBSOCKET_REASONS = (
    "after sending 'websocket.close'",
    "response already completed",
)


def is_closed_websocket_runtime_error(exc: RuntimeError) -> bool:
    """Identify Uvicorn's closed-WebSocket ASGI protocol race without hiding generic RuntimeErrors."""
    message = str(exc)
    return any(prefix in message for prefix in _CLOSED_ASGI_WEBSOCKET_MESSAGES) and any(
        reason in message for reason in _CLOSED_ASGI_WEBSOCKET_REASONS
    )


def uses_sqlite_database() -> bool:
    """Return True when the default Django database uses SQLite (requires thread affinity)."""
    default_db = settings.DATABASES.get("default")
    if not isinstance(default_db, dict):
        return True
    engine = str(default_db.get("ENGINE", ""))
    return "sqlite3" in engine.lower()


def get_websocket_db_executor() -> ThreadPoolExecutor:
    """Return the shared bounded executor for non-SQLite WebSocket ORM calls."""
    global _db_executor
    with _db_executor_lock:
        if _db_executor is None:
            _db_executor = ThreadPoolExecutor(
                max_workers=WEBSOCKET_DB_EXECUTOR_MAX_WORKERS,
                thread_name_prefix="ws-db",
            )
        return _db_executor


def shutdown_websocket_db_executor(*, wait: bool = False) -> None:
    """Shut down and clear the shared WebSocket DB executor if initialized."""
    global _db_executor
    with _db_executor_lock:
        executor = _db_executor
        _db_executor = None
    if executor is not None:
        executor.shutdown(wait=wait)


def websocket_db_call(
    func: Callable[P, R],
    *,
    adapter: Callable[..., Callable[P, Coroutine[Any, Any, R]]] = database_sync_to_async,
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Build an async wrapper for a Django ORM callable respecting backend thread affinity.

    SQLite transactional tests require `thread_sensitive=True`. On MySQL/PostgreSQL,
    ORM work runs on a bounded `ws-db` executor so slow queries or row locks cannot
    starve other consumers or exceed DB connection limits; `database_sync_to_async`
    invokes `close_old_connections()` before and in `finally:` after every call.
    """
    if uses_sqlite_database():
        return adapter(func, thread_sensitive=True)
    return adapter(
        func,
        thread_sensitive=False,
        executor=get_websocket_db_executor(),
    )


def websocket_db_sync_to_async(func: Callable[P, R]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Decorate a sync ORM function/method to run via `websocket_db_call`."""

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        return await websocket_db_call(func)(*args, **kwargs)

    return wrapper


__all__ = [
    "CLOSED_WEBSOCKET_EXCEPTIONS",
    "WEBSOCKET_DB_EXECUTOR_MAX_WORKERS",
    "get_websocket_db_executor",
    "is_closed_websocket_runtime_error",
    "shutdown_websocket_db_executor",
    "uses_sqlite_database",
    "websocket_db_call",
    "websocket_db_sync_to_async",
]
