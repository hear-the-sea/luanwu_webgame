"""Authentication backend supporting login via username or verified email."""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db import DatabaseError
from django.http import HttpRequest

logger = logging.getLogger(__name__)


def resolve_login_throttle_username(identifier: str | None) -> str | None:
    """Resolve an email login identifier to its canonical username for unified throttling.

    Plain usernames return immediately without hitting the database. Email
    identifiers map to the matching verified user's username so attackers
    cannot alternate between username and email to double brute-force budgets.
    """
    stripped = str(identifier or "").strip()
    if not stripped:
        return None
    if "@" not in stripped:
        return stripped

    user_model = get_user_model()
    try:
        if user_model._default_manager.filter(username=stripped).exists():
            return stripped
        matched_username = (
            user_model._default_manager.filter(
                email__iexact=stripped.lower(),
                email_verified=True,
            )
            .values_list("username", flat=True)
            .first()
        )
    except DatabaseError:
        logger.warning("Failed to resolve email login throttle identifier", exc_info=True)
        return stripped
    return str(matched_username) if matched_username else stripped


class EmailOrUsernameModelBackend(ModelBackend):
    """Authenticate using exact username or case-insensitive verified email."""

    def authenticate(
        self,
        request: HttpRequest | None,
        username: str | None = None,
        password: str | None = None,
        **kwargs: Any,
    ):
        user_model = get_user_model()
        if username is None:
            username = kwargs.get(user_model.USERNAME_FIELD)
        if username is None or password is None:
            return None

        raw_identifier = str(username)
        stripped_identifier = raw_identifier.strip()
        if not stripped_identifier:
            user_model().set_password(password)
            return None

        candidates = []
        exact_user = user_model._default_manager.filter(username=raw_identifier).first()
        if exact_user is not None:
            candidates.append(exact_user)

        if "@" in stripped_identifier:
            email_user = user_model._default_manager.filter(
                email__iexact=stripped_identifier.lower(),
                email_verified=True,
            ).first()
            if email_user is not None and all(existing.pk != email_user.pk for existing in candidates):
                candidates.append(email_user)

        if not candidates:
            # Run the default password hasher once to reduce timing differences
            # between existing and non-existing accounts.
            user_model().set_password(password)
            return None

        for candidate in candidates:
            if candidate.check_password(password) and self.user_can_authenticate(candidate):
                return candidate
        return None
