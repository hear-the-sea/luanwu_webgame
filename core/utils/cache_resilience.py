"""Shared cache operation helpers for fail-open / fail-closed service paths."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Callable

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS


def best_effort_cache_get(
    cache_backend: Any,
    key: str,
    default: Any = None,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
) -> Any:
    try:
        return cache_backend.get(key, default)
    except infrastructure_exceptions:
        logger.warning(
            "Failed to read cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )
        return default


def best_effort_cache_set(
    cache_backend: Any,
    key: str,
    value: Any,
    timeout: int | None,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
) -> None:
    try:
        cache_backend.set(key, value, timeout=timeout)
    except infrastructure_exceptions:
        logger.warning(
            "Failed to write cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )


def best_effort_cache_add(
    cache_backend: Any,
    key: str,
    value: Any,
    timeout: int | None,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
) -> bool:
    try:
        return bool(cache_backend.add(key, value, timeout=timeout))
    except infrastructure_exceptions:
        logger.warning(
            "Failed to add cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )
        return False


def best_effort_cache_delete(
    cache_backend: Any,
    key: str,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
) -> None:
    try:
        cache_backend.delete(key)
    except infrastructure_exceptions:
        logger.warning(
            "Failed to delete cache key: %s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )


def best_effort_cache_delete_many(
    cache_backend: Any,
    keys: Iterable[str],
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
) -> None:
    key_list = list(keys)
    if not key_list:
        return
    try:
        cache_backend.delete_many(key_list)
    except infrastructure_exceptions:
        logger.warning(
            "Failed to delete %d cache keys",
            len(key_list),
            exc_info=True,
            extra={"degraded": True, "component": component},
        )


def strict_cache_get(
    cache_backend: Any,
    key: str,
    default: Any = None,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
    unavailable_error_factory: Callable[[], Exception],
) -> Any:
    try:
        return cache_backend.get(key, default)
    except infrastructure_exceptions as exc:
        logger.error(
            "Strict cache.get failed: key=%s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )
        raise unavailable_error_factory() from exc


def strict_cache_add(
    cache_backend: Any,
    key: str,
    value: Any,
    timeout: int | None,
    *,
    logger: logging.Logger,
    component: str,
    infrastructure_exceptions: tuple[type[Exception], ...] = CACHE_INFRASTRUCTURE_EXCEPTIONS,
    unavailable_error_factory: Callable[[], Exception],
) -> bool:
    try:
        return bool(cache_backend.add(key, value, timeout=timeout))
    except infrastructure_exceptions as exc:
        logger.error(
            "Strict cache.add failed: key=%s",
            key,
            exc_info=True,
            extra={"degraded": True, "component": component},
        )
        raise unavailable_error_factory() from exc
