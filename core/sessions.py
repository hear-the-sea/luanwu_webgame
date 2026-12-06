"""
Resilient cached_db session backend.

Wraps Django's ``cached_db`` SessionStore so cache infrastructure failures
(Redis outages, OOM ``noeviction`` responses, invalid frames, socket errors)
degrade cleanly to the authoritative database table instead of raising HTTP 500,
while keeping ``CACHES["default"]`` fail-closed for distributed locks and rate
limits.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django.contrib.sessions.backends.cached_db import KEY_PREFIX
from django.contrib.sessions.backends.cached_db import SessionStore as CachedDBSessionStore
from django.contrib.sessions.backends.db import SessionStore as DBStore

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

logger = logging.getLogger("django.contrib.sessions")


class SessionStore(CachedDBSessionStore):
    """Write-through cached_db SessionStore that falls back to DB on cache errors."""

    cache_key_prefix = KEY_PREFIX

    if TYPE_CHECKING:
        _cache: Any

        def _get_session_from_db(self) -> Any: ...
        async def _aget_session_from_db(self) -> Any: ...

    def _cache_has_key(self, session_key: str) -> bool:
        try:
            return (self.cache_key_prefix + session_key) in self._cache
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Session cache lookup skipped during exists: %s", exc)
            return False

    def load(self) -> dict[str, Any]:
        try:
            data = self._cache.get(self.cache_key)
        except Exception:
            # Matches Django cached_db (#17810) for invalid cache keys and backend errors.
            data = None

        if data is None:
            session = self._get_session_from_db()
            if session:
                data = self.decode(session.session_data)
                try:
                    self._cache.set(
                        self.cache_key,
                        data,
                        self.get_expiry_age(expiry=session.expire_date),
                    )
                except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
                    logger.warning("Session cache write skipped during load: %s", exc)
            else:
                data = {}
        return data

    async def aload(self) -> dict[str, Any]:
        try:
            data = await self._cache.aget(await self.acache_key())
        except Exception:
            # Matches Django cached_db (#17810) for invalid cache keys and backend errors.
            data = None

        if data is None:
            session = await self._aget_session_from_db()
            if session:
                data = self.decode(session.session_data)
                try:
                    await self._cache.aset(
                        await self.acache_key(),
                        data,
                        await self.aget_expiry_age(expiry=session.expire_date),
                    )
                except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
                    logger.warning("Session cache write skipped during aload: %s", exc)
            else:
                data = {}
        return data

    def exists(self, session_key: str) -> bool:
        if session_key and self._cache_has_key(session_key):
            return True
        return bool(DBStore.exists(self, session_key))

    async def aexists(self, session_key: str) -> bool:
        if session_key and await sync_to_async(self._cache_has_key, thread_sensitive=False)(session_key):
            return True
        return bool(await DBStore.aexists(self, session_key))

    def delete(self, session_key: str | None = None) -> None:
        DBStore.delete(self, session_key)
        if session_key is None:
            if self.session_key is None:
                return
            session_key = self.session_key
        try:
            self._cache.delete(self.cache_key_prefix + session_key)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Session cache delete skipped: %s", exc)

    async def adelete(self, session_key: str | None = None) -> None:
        await DBStore.adelete(self, session_key)
        if session_key is None:
            if self.session_key is None:
                return
            session_key = self.session_key
        try:
            await self._cache.adelete(self.cache_key_prefix + session_key)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
            logger.warning("Session cache adelete skipped: %s", exc)
