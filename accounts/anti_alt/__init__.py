"""Multi-account (anti-alt) telemetry, detection, and automated tiered enforcement."""

from __future__ import annotations

from .email_policy import canonicalize_email, extract_email_prefix_stem, is_disposable_email_domain

__all__ = [
    "canonicalize_email",
    "extract_email_prefix_stem",
    "is_disposable_email_domain",
]
