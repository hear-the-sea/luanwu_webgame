"""Email canonicalization and disposable-domain filtering for anti-alt hardening."""

from __future__ import annotations

import re
import unicodedata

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
        "1secmail.com",
        "1secmail.net",
        "1secmail.org",
        "20minutemail.com",
        "bccto.me",
        "burnermail.io",
        "chacuo.net",
        "crazymailing.com",
        "disposablemail.com",
        "dispostable.com",
        "dropmail.email",
        "dropmail.me",
        "emailondeck.com",
        "emlpro.com",
        "fakeinbox.com",
        "getairmail.com",
        "getnada.com",
        "grr.la",
        "guerrillamail.biz",
        "guerrillamail.com",
        "guerrillamail.de",
        "guerrillamail.info",
        "guerrillamail.net",
        "guerrillamail.org",
        "guerrillamailblock.com",
        "harakirimail.com",
        "inboxbear.com",
        "inboxkitten.com",
        "linshiyouxiang.net",
        "mail.gw",
        "mail.tm",
        "mailcatch.com",
        "maildrop.cc",
        "mailinator.com",
        "mailinator.net",
        "mailinator.org",
        "mailnesia.com",
        "mailpoof.com",
        "mailsac.com",
        "mailtemp.info",
        "mintemail.com",
        "moakt.com",
        "mohmal.com",
        "mytemp.email",
        "nada.email",
        "pokemail.net",
        "sharklasers.com",
        "snapmail.cc",
        "spam4.me",
        "spamgourmet.com",
        "spamhereplease.com",
        "temp-mail.io",
        "temp-mail.org",
        "temp-mail.ru",
        "tempail.com",
        "tempail.net",
        "tempmail.com",
        "tempmail.dev",
        "tempmail.id",
        "tempmail.net",
        "tempmail.plus",
        "tempmailo.com",
        "tempr.email",
        "throwawaymail.com",
        "tmpmail.net",
        "tmpmail.org",
        "trashmail.com",
        "trashmail.de",
        "trashmail.io",
        "trashmail.me",
        "trashmail.net",
        "trashmail.org",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)

_TRAILING_SEQUENCE_RE = re.compile(r"[._\-]*\d+$")
_MAX_CANONICAL_EMAIL_LENGTH = 254
COMMON_PUBLIC_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "126.com",
        "139.com",
        "163.com",
        "189.cn",
        "aol.com",
        "foxmail.com",
        "gmail.com",
        "gmx.com",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mail.ru",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "sina.cn",
        "sina.com",
        "sohu.com",
        "vip.qq.com",
        "wo.cn",
        "yahoo.com",
        "yandex.com",
        "yeah.net",
    }
)


def extract_email_domain(email: str | None) -> str:
    """Return normalized email domain (or empty string if absent/invalid)."""
    normalized = unicodedata.normalize("NFKC", str(email or "")).strip().lower()
    if not normalized or "@" not in normalized:
        return ""
    return _normalize_domain(normalized.rpartition("@")[2])


def extract_custom_email_domain(email: str | None) -> str:
    """Return non-public, non-disposable custom email domain for advisory clustering."""
    domain = extract_email_domain(email)
    if not domain or domain in COMMON_PUBLIC_EMAIL_DOMAINS:
        return ""
    if is_disposable_email_domain(email):
        return ""
    return domain


def mask_email_domain(email: str | None) -> str:
    """Return privacy-safe masked email domain representation (e.g. '***@example.com')."""
    domain = extract_email_domain(email)
    return f"***@{domain}" if domain else "-"


def _normalize_domain(domain: str) -> str:
    cleaned = unicodedata.normalize("NFKC", domain or "").strip().lower().strip(".")
    if not cleaned:
        return ""
    try:
        return cleaned.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return cleaned


def canonicalize_email(email: str | None) -> str:
    """Normalize an email address to collapse provider-level alias tricks.

    - Applies NFKC normalization, lowercases, and IDNA-encodes international domains.
    - For Gmail / Googlemail, drops '+tag' suffixes and removes dots in the local part.
    - For other major providers supporting '+tag' subaddressing, drops '+tag'.
    """
    normalized = unicodedata.normalize("NFKC", str(email or "")).strip().lower()
    if not normalized or "@" not in normalized:
        return normalized if len(normalized) <= _MAX_CANONICAL_EMAIL_LENGTH else ""

    local, _, raw_domain = normalized.rpartition("@")
    domain = _normalize_domain(raw_domain)
    if not local or not domain:
        return normalized if len(normalized) <= _MAX_CANONICAL_EMAIL_LENGTH else ""

    if domain in _GMAIL_DOMAINS:
        if "+" in local:
            local = local.split("+", 1)[0]
        local = local.replace(".", "")
        domain = "gmail.com"
    elif domain in _PLUS_ALIAS_DOMAINS:
        if "+" in local:
            local = local.split("+", 1)[0]

    if not local:
        return normalized if len(normalized) <= _MAX_CANONICAL_EMAIL_LENGTH else ""
    result = f"{local}@{domain}"
    # Avoid silent truncation collisions or MySQL strict-mode DataError after IDNA punycode expansion.
    return result if len(result) <= _MAX_CANONICAL_EMAIL_LENGTH else ""


def _configured_disposable_domains() -> frozenset[str]:
    extra = getattr(settings, "ANTI_ALT_EXTRA_DISPOSABLE_EMAIL_DOMAINS", ())
    if not extra:
        return DEFAULT_DISPOSABLE_EMAIL_DOMAINS
    extra_clean = {_normalize_domain(str(item).lstrip(".")) for item in extra if str(item).strip()}
    extra_clean.discard("")
    if not extra_clean:
        return DEFAULT_DISPOSABLE_EMAIL_DOMAINS
    return DEFAULT_DISPOSABLE_EMAIL_DOMAINS | extra_clean


def is_disposable_email_domain(email: str | None) -> bool:
    """Return True if the email's domain (or an ancestor domain) is a known throwaway provider."""
    normalized = unicodedata.normalize("NFKC", str(email or "")).strip().lower()
    if not normalized or "@" not in normalized:
        return False

    domain = _normalize_domain(normalized.rpartition("@")[2])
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
