"""Pure standard-library helpers for validating runtime configuration values."""

from __future__ import annotations

import re
from email.utils import parseaddr
from typing import Final

PLACEHOLDER_PREFIXES: Final[tuple[str, ...]] = (
    "replace-with-",
    "please-change",
    "change-me-",
    "your-brevo-",
    "django-insecure-",
)
EXACT_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {
        "change-me",
        "please-change-me",
        "please-change-me-in-production",
        "please-change-me-in-docker",
        "your-login@example.com",
        "your-brevo-login@example.com",
    }
)
_DISALLOWED_SENDER_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "localhost",
    }
)
_DNS_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def is_placeholder_value(value: str) -> bool:
    """Return True when *value* matches a known configuration template placeholder."""
    normalized = str(value or "").strip().lower()
    if not normalized:
        return False
    if normalized in EXACT_PLACEHOLDERS:
        return True
    if normalized.startswith(PLACEHOLDER_PREFIXES):
        return True
    return len(normalized) >= 8 and set(normalized) == {"x"}


def is_valid_production_sender_email(value: str) -> bool:
    """Return True when *value* parses as a non-placeholder, non-example sender address."""
    sender = str(value or "").strip()
    if not sender or is_placeholder_value(sender):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in sender):
        return False
    sender_address = parseaddr(sender)[1]
    if "<" in sender and ">" in sender:
        bracket_addr = sender[sender.rfind("<") + 1 : sender.rfind(">")]
        if bracket_addr != sender_address:
            return False
    elif sender_address != sender:
        return False
    if not sender_address or not sender_address.isascii() or len(sender_address) > 254:
        return False
    if any(ch.isspace() for ch in sender_address):
        return False
    if sender_address.count("@") != 1:
        return False
    local_part, raw_domain = sender_address.split("@", 1)
    if not (1 <= len(local_part) <= 64):
        return False
    if local_part.startswith(".") or local_part.endswith(".") or ".." in local_part:
        return False
    domain = raw_domain.lower()
    if domain.endswith("."):
        domain = domain[:-1]
    if not (1 <= len(domain) <= 253):
        return False
    labels = domain.split(".")
    if len(labels) < 2 or not all(_DNS_LABEL_RE.fullmatch(label) for label in labels):
        return False
    tld = labels[-1]
    if len(tld) < 2 or tld.isdigit():
        return False
    if domain.endswith(".example"):
        return False
    if domain in _DISALLOWED_SENDER_DOMAINS:
        return False
    return not any(domain.endswith(f".{blocked}") for blocked in _DISALLOWED_SENDER_DOMAINS)
