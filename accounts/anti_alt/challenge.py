"""Zero-dependency server-signed one-time risk verification challenge helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache

from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS

logger = logging.getLogger(__name__)

CHALLENGE_TTL_SECONDS = 300
CHALLENGE_MAX_ATTEMPTS = 5
CHALLENGE_CACHE_PREFIX = "anti_alt:challenge:"
CHALLENGE_ATTEMPTS_PREFIX = "anti_alt:challenge_attempts:"
CHALLENGE_USED_PREFIX = "anti_alt:challenge_used:"
CHALLENGE_SIGNING_PURPOSE = "accounts.anti_alt.risk_challenge.v1"
_MAX_SCOPE_LENGTH = 64
_ANSWER_RE = re.compile(r"^-?[0-9]{1,6}$")


class ChallengeUnavailableError(RuntimeError):
    """Raised when the challenge backing store is unavailable during issuance."""


@dataclass(frozen=True)
class RiskChallenge:
    challenge_id: str
    prompt: str
    expires_at: int


@dataclass(frozen=True)
class ChallengeVerificationResult:
    ok: bool
    reason: str


def _normalize_scope(scope: str | None) -> str:
    cleaned = str(scope or "").strip()
    if not cleaned or len(cleaned) > _MAX_SCOPE_LENGTH:
        raise ValueError("challenge scope must be a non-empty string up to 64 chars")
    return cleaned


def _signing_key() -> bytes:
    secret = str(getattr(settings, "SECRET_KEY", "dev-anti-alt-challenge-key"))
    return hashlib.sha256(f"{secret}:{CHALLENGE_SIGNING_PURPOSE}".encode("utf-8")).digest()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes | None:
    if not encoded or not isinstance(encoded, str):
        return None
    padding = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None


def _sign_encoded_payload(encoded_payload: str) -> str:
    digest = hmac.new(_signing_key(), encoded_payload.encode("ascii"), hashlib.sha256).digest()
    return _b64url_encode(digest)


def _hash_answer(nonce: str, scope: str, answer: int) -> str:
    return hashlib.sha256(f"{nonce}:{scope}:{answer}".encode("utf-8")).hexdigest()


def _decode_token(challenge_id: str) -> dict[str, object] | None:
    if not challenge_id or not isinstance(challenge_id, str) or len(challenge_id) > 512:
        return None
    parts = challenge_id.split(".")
    if len(parts) != 2:
        return None
    encoded_payload, signature = parts
    expected_signature = _sign_encoded_payload(encoded_payload)
    if not signature.isascii() or not hmac.compare_digest(
        signature.encode("ascii"),
        expected_signature.encode("ascii"),
    ):
        return None
    raw_bytes = _b64url_decode(encoded_payload)
    if raw_bytes is None:
        return None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _generate_arithmetic_prompt() -> tuple[str, int]:
    left = secrets.randbelow(20) + 10
    right = secrets.randbelow(19) + 5
    if secrets.randbelow(2) == 0:
        return f"请计算 {left} + {right} = ？", left + right
    if left < right:
        left, right = right, left
    return f"请计算 {left} - {right} = ？", left - right


def issue_risk_challenge(
    scope: str,
    *,
    ttl_seconds: int = CHALLENGE_TTL_SECONDS,
    now: float | None = None,
) -> RiskChallenge:
    """Issue a signed, one-time arithmetic challenge bound to *scope*."""
    normalized_scope = _normalize_scope(scope)
    ttl = max(30, int(ttl_seconds))
    current = int(time.time() if now is None else now)
    expires_at = current + ttl
    nonce = secrets.token_hex(16)
    prompt, answer = _generate_arithmetic_prompt()

    payload = {
        "n": nonce,
        "s": normalized_scope,
        "iat": current,
        "exp": expires_at,
    }
    encoded_payload = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _sign_encoded_payload(encoded_payload)
    challenge_id = f"{encoded_payload}.{signature}"

    cache_key = f"{CHALLENGE_CACHE_PREFIX}{nonce}"
    attempts_key = f"{CHALLENGE_ATTEMPTS_PREFIX}{nonce}"
    record = {
        "answer_hash": _hash_answer(nonce, normalized_scope, answer),
        "scope": normalized_scope,
    }
    try:
        cache.set(cache_key, record, timeout=ttl)
        cache.set(attempts_key, 0, timeout=ttl)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS as exc:
        logger.warning("Failed to persist anti-alt risk challenge: scope=%s", normalized_scope, exc_info=True)
        raise ChallengeUnavailableError("risk challenge cache unavailable") from exc

    return RiskChallenge(challenge_id=challenge_id, prompt=prompt, expires_at=expires_at)


def verify_risk_challenge(
    challenge_id: str | None,
    answer: str | int | None,
    scope: str,
    *,
    max_attempts: int = CHALLENGE_MAX_ATTEMPTS,
    now: float | None = None,
) -> ChallengeVerificationResult:
    """Verify a one-time risk challenge bound to *scope* with replay and brute-force guards."""
    try:
        normalized_scope = _normalize_scope(scope)
    except ValueError:
        return ChallengeVerificationResult(ok=False, reason="scope_mismatch")

    if not challenge_id or not isinstance(challenge_id, str):
        return ChallengeVerificationResult(ok=False, reason="invalid_format")

    payload = _decode_token(challenge_id)
    if payload is None:
        return ChallengeVerificationResult(ok=False, reason="invalid_signature")

    token_scope = str(payload.get("s") or "")
    nonce = str(payload.get("n") or "")
    raw_expires_at = payload.get("exp")
    if isinstance(raw_expires_at, bool) or not isinstance(raw_expires_at, int):
        return ChallengeVerificationResult(ok=False, reason="invalid_format")
    expires_at = raw_expires_at

    if not nonce:
        return ChallengeVerificationResult(ok=False, reason="invalid_format")
    if token_scope != normalized_scope:
        return ChallengeVerificationResult(ok=False, reason="scope_mismatch")

    current = time.time() if now is None else float(now)
    if current > expires_at:
        return ChallengeVerificationResult(ok=False, reason="expired")

    remaining_ttl = max(1, int(expires_at - current))
    cache_key = f"{CHALLENGE_CACHE_PREFIX}{nonce}"
    attempts_key = f"{CHALLENGE_ATTEMPTS_PREFIX}{nonce}"
    used_key = f"{CHALLENGE_USED_PREFIX}{nonce}"
    attempt_limit = max(1, int(max_attempts))

    try:
        record = cache.get(cache_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to load anti-alt risk challenge: scope=%s", normalized_scope, exc_info=True)
        return ChallengeVerificationResult(ok=False, reason="cache_unavailable")

    if not isinstance(record, dict) or record.get("scope") != normalized_scope:
        return ChallengeVerificationResult(ok=False, reason="replayed_or_missing")

    # Atomically reserve an attempt slot before checking the answer to prevent concurrent brute-force TOCTOU.
    attempt_number: int | None = None
    try:
        for _ in range(3):
            if cache.add(attempts_key, 1, timeout=remaining_ttl):
                attempt_number = 1
                break
            try:
                attempt_number = int(cache.incr(attempts_key))
                break
            except ValueError:
                continue
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to increment anti-alt challenge attempts: scope=%s", normalized_scope, exc_info=True)
        return ChallengeVerificationResult(ok=False, reason="cache_unavailable")

    if attempt_number is None:
        return ChallengeVerificationResult(ok=False, reason="cache_unavailable")

    if attempt_number > attempt_limit:
        try:
            cache.delete(cache_key)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            pass
        return ChallengeVerificationResult(ok=False, reason="too_many_attempts")

    parsed_answer: int | None
    if isinstance(answer, bool) or answer is None:
        parsed_answer = None
    elif isinstance(answer, int):
        parsed_answer = answer
    else:
        raw_text = str(answer).strip()
        parsed_answer = int(raw_text) if _ANSWER_RE.fullmatch(raw_text) else None

    expected_hash = str(record.get("answer_hash") or "")
    is_match = parsed_answer is not None and hmac.compare_digest(
        _hash_answer(nonce, normalized_scope, parsed_answer),
        expected_hash,
    )

    if not is_match:
        if attempt_number >= attempt_limit:
            try:
                cache.delete(cache_key)
            except CACHE_INFRASTRUCTURE_EXCEPTIONS:
                pass
            return ChallengeVerificationResult(ok=False, reason="too_many_attempts")
        return ChallengeVerificationResult(ok=False, reason="wrong_answer")

    # Atomically claim the one-time nonce before removing the active record.
    try:
        claimed = bool(cache.add(used_key, "1", timeout=remaining_ttl))
        cache.delete(cache_key)
        cache.delete(attempts_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to consume anti-alt risk challenge: scope=%s", normalized_scope, exc_info=True)
        return ChallengeVerificationResult(ok=False, reason="cache_unavailable")

    if not claimed:
        return ChallengeVerificationResult(ok=False, reason="replayed_or_missing")

    return ChallengeVerificationResult(ok=True, reason="ok")
