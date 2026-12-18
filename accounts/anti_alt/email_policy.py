"""Email canonicalization and disposable-domain filtering for anti-alt hardening."""

from __future__ import annotations

import re

from django.conf import settings

_GMAIL_DOMAINS: frozenset[str] = frozenset({"gmail.com", "googlemail.com"})

_PLUS_ALIAS_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "qq.com",
        "foxmail.com",
        "163.com",
        "126.com",
        "yeah.net",
        "yahoo.com",
        "fastmail.com",
        "yandex.com",
        "yandex.ru",
    }
)

# Common disposable / throwaway mailbox domains frequently abused for bulk alt registration.
DEFAULT_DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "10minutemail.com",
        "10minutemail.net",
        "10minutemail.org",
        "20minutemail.com",
        "bccto.me",
        "burnermail.io",
        "chacuo.net",
        "dispostable.com",
        "dropmail.me",
        "emailondeck.com",
        "fakeinbox.com",
        "getairmail.com",
        "getnada.com",
        "guerrillamail.biz",
        "guerrillamail.com",
        "guerrillamail.de",
        "guerrillamail.info",
        "guerrillamail.net",
        "guerrillamail.org",
        "guerrillamailblock.com",
        "harakirimail.com",
        "inboxkitten.com",
        "linshiyouxiang.net",
        "mailcatch.com",
        "maildrop.cc",
        "mailinator.com",
        "mailnesia.com",
        "mailsac.com",
        "mailtemp.info",
        "mintemail.com",
        "moakt.com",
        "mohmal.com",
        "mytemp.email",
        "nada.email",
        "sharklasers.com",
        "spam4.me",
        "spamgourmet.com",
        "temp-mail.io",
        "temp-mail.org",
        "tempail.com",
        "tempmail.com",
        "tempmail.dev",
        "tempmail.net",
        "tempmailo.com",
        "tempr.email",
        "throwawaymail.com",
        "tmpmail.net",
        "tmpmail.org",
        "trashmail.com",
        "trashmail.de",
        "trashmail.me",
        "trashmail.net",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)

_TRAILING_SEQUENCE_RE = re.compile(r"[._\-]*\d+$")


def canonicalize_email(email: str | None) -> str:
    """Normalize an email address to collapse provider-level alias tricks.

    - Lowercases and trims whitespace.
    - For Gmail / Googlemail, drops '+tag' suffixes and removes dots in the local part.
    - For other major providers supporting '+tag' subaddressing, drops '+tag'.
    """
    normalized = str(email or "").strip().lower()
    if not normalized or "@" not in normalized:
        return normalized

    local, _, domain = normalized.rpartition("@")
    if not local or not domain:
        return normalized

    if domain in _GMAIL_DOMAINS:
        if "+" in local:
            local = local.split("+", 1)[0]
        local = local.replace(".", "")
        domain = "gmail.com"
    elif domain in _PLUS_ALIAS_DOMAINS:
        if "+" in local:
            local = local.split("+", 1)[0]

    if not local:
        return normalized
    return f"{local}@{domain}"


def _configured_disposable_domains() -> frozenset[str]:
    extra = getattr(settings, "ANTI_ALT_EXTRA_DISPOSABLE_EMAIL_DOMAINS", ())
    if not extra:
        return DEFAULT_DISPOSABLE_EMAIL_DOMAINS
    extra_clean = {str(item).strip().lower().lstrip(".") for item in extra if str(item).strip()}
    if not extra_clean:
        return DEFAULT_DISPOSABLE_EMAIL_DOMAINS
    return DEFAULT_DISPOSABLE_EMAIL_DOMAINS | extra_clean


def is_disposable_email_domain(email: str | None) -> bool:
    """Return True if the email's domain (or an ancestor domain) is a known throwaway provider."""
    normalized = str(email or "").strip().lower()
    if not normalized or "@" not in normalized:
        return False

    domain = normalized.rpartition("@")[2].strip(".")
    if not domain:
        return False

    blocked = _configured_disposable_domains()
    if domain in blocked:
        return True

    parts = domain.split(".")
    for idx in range(1, len(parts) - 1):
        parent = ".".join(parts[idx:])
        if parent in blocked:
            return True
    return False


def extract_email_prefix_stem(email: str | None) -> tuple[str, str]:
    """Extract a sequential email prefix stem (e.g., 'hero01@qq.com' -> ('hero', 'qq.com')).

    Returns ('', '') when the prefix is not a numbered sequence or the stem is too short.
    """
    canonical = canonicalize_email(email)
    if not canonical or "@" not in canonical:
        return "", ""
    local, _, domain = canonical.rpartition("@")
    if not _TRAILING_SEQUENCE_RE.search(local):
        return "", ""
    stem = _TRAILING_SEQUENCE_RE.sub("", local).strip("._-")
    # Require >= 4 non-digit characters so generic short handles like 'a1', 'vip2' do not collide.
    if len(stem) < 4 or stem.isdigit():
        return "", ""
    return stem, domain
