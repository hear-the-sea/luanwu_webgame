"""Device cookie, IP normalization, fingerprint hashing, and low-write telemetry helpers."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, Signer
from django.db import IntegrityError
from django.db.models import F, Q
from django.http import HttpRequest, HttpResponse
from django.utils import timezone

from accounts.models import User, UserAccessEvent, UserAccessSignal
from core.config import ANTI_ALT
from core.utils.infrastructure import CACHE_INFRASTRUCTURE_EXCEPTIONS, DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS
from core.utils.network import get_client_ip, parse_ip_address

logger = logging.getLogger(__name__)

DEVICE_COOKIE_SIGNER_SALT = "accounts.anti_alt.device_id.v1"
_DEVICE_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_CLIENT_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")
_LOCAL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_BOT_CHECK_CACHE_TTL_SECONDS = 3600
_CLIENT_FP_CACHE_TTL_SECONDS = 3600
_CLIENT_FP_EMPTY_CACHE_TTL_SECONDS = 600
_EMPTY_TRUSTED_PROXY_WARN_INTERVAL_SECONDS = 300.0
_last_empty_trusted_proxy_warn_at: float = 0.0


@dataclass(frozen=True)
class ClientFingerprintPayload:
    exact_fp_hash: str = ""
    stable_fp_hash: str = ""
    local_token_hash: str = ""
    is_mobile: bool = False
    focus_event: bool = False


def get_device_cookie_name() -> str:
    return str(getattr(settings, "ANTI_ALT_DEVICE_COOKIE_NAME", ANTI_ALT.DEVICE_COOKIE_NAME))


def _device_signer() -> Signer:
    return Signer(salt=DEVICE_COOKIE_SIGNER_SALT)


def generate_device_token() -> str:
    return secrets.token_hex(16)


def sign_device_token(raw_token: str) -> str:
    return _device_signer().sign(raw_token)


def unsign_device_token(signed_value: str | None) -> str | None:
    if not signed_value or not isinstance(signed_value, str):
        return None
    try:
        raw_token = _device_signer().unsign(signed_value)
    except BadSignature:
        return None
    if not _DEVICE_TOKEN_RE.match(raw_token):
        return None
    return raw_token


def read_request_device_cookie(request: HttpRequest) -> tuple[str | None, bool]:
    """Read and validate the server-signed persistent device cookie.

    Returns (raw_token, existed_and_valid).
    """
    cookie_name = get_device_cookie_name()
    signed_value = request.COOKIES.get(cookie_name)
    raw_token = unsign_device_token(signed_value)
    if raw_token is not None:
        return raw_token, True
    return None, False


def attach_device_cookie(response: HttpResponse, raw_token: str) -> None:
    cookie_name = get_device_cookie_name()
    max_age = int(getattr(settings, "ANTI_ALT_DEVICE_COOKIE_MAX_AGE_SECONDS", ANTI_ALT.DEVICE_COOKIE_MAX_AGE_SECONDS))
    response.set_cookie(
        cookie_name,
        sign_device_token(raw_token),
        max_age=max_age,
        httponly=True,
        secure=not bool(getattr(settings, "DEBUG", False)),
        samesite="Lax",
        path="/",
    )


def hash_telemetry_value(namespace: str, raw_value: str | None) -> str:
    """Compute a deterministic server-salted SHA-256 hash so raw tokens/fingerprints never hit DB."""
    value = str(raw_value or "").strip()
    if not value:
        return ""
    secret = str(getattr(settings, "SECRET_KEY", "dev-anti-alt-salt"))
    digest = hashlib.sha256(f"{secret}:{namespace}:{value}".encode("utf-8")).hexdigest()
    return digest


def _warn_if_empty_trusted_proxies_in_prod() -> None:
    global _last_empty_trusted_proxy_warn_at
    if getattr(settings, "DEBUG", False):
        return
    if getattr(settings, "TRUSTED_PROXY_IPS", []):
        return
    now = time.monotonic()
    if (
        _last_empty_trusted_proxy_warn_at > 0
        and now - _last_empty_trusted_proxy_warn_at < _EMPTY_TRUSTED_PROXY_WARN_INTERVAL_SECONDS
    ):
        return
    _last_empty_trusted_proxy_warn_at = now
    logger.error(
        "DJANGO_TRUSTED_PROXY_IPS is empty in production; anti-alt IP normalization may collapse behind reverse proxy"
    )


def extract_ip_prefix(ip_str: str | None) -> str:
    raw = str(ip_str or "").strip()
    if not raw or raw == "unknown":
        return ""
    ip_obj = parse_ip_address(raw)
    if ip_obj is None:
        return ""
    if isinstance(ip_obj, ipaddress.IPv4Address):
        network = ipaddress.ip_network(f"{ip_obj}/24", strict=False)
        return str(network)
    network6 = ipaddress.ip_network(f"{ip_obj}/64", strict=False)
    return str(network6)


def normalize_client_ip(request: HttpRequest) -> str:
    _warn_if_empty_trusted_proxies_in_prod()
    ip = str(get_client_ip(request, trust_proxy=True) or "").strip()
    if not ip or ip == "unknown":
        return ""
    ip_obj = parse_ip_address(ip)
    return str(ip_obj) if ip_obj is not None else ""


def extract_user_agent(request: HttpRequest) -> str:
    return str(request.META.get("HTTP_USER_AGENT", "") or "").replace("\r", " ").replace("\n", " ").strip()[:255]


def extract_user_agent_family(user_agent: str | None) -> str:
    ua = str(user_agent or "").strip()
    if not ua:
        return ""
    lower = ua.lower()
    if "wxwork" in lower:
        browser = "WeCom"
    elif "micromessenger" in lower:
        browser = "WeChat"
    elif "qq/" in lower or "mqqbrowser" in lower:
        browser = "QQ"
    elif "edg/" in lower or "edga/" in lower or "edgios/" in lower:
        browser = "Edge"
    elif "opr/" in lower or "opera" in lower:
        browser = "Opera"
    elif "firefox/" in lower or "fxios/" in lower:
        browser = "Firefox"
    elif "chrome/" in lower or "crios/" in lower:
        browser = "Chrome"
    elif "safari/" in lower:
        browser = "Safari"
    else:
        browser = "Other"

    if "iphone" in lower or "ipad" in lower or "ipod" in lower:
        platform = "iOS"
    elif "openharmony" in lower or "harmonyos" in lower:
        platform = "HarmonyOS"
    elif "android" in lower:
        platform = "Android"
    elif "windows" in lower:
        platform = "Windows"
    elif "mac os x" in lower or "macintosh" in lower:
        platform = "macOS"
    elif "linux" in lower:
        platform = "Linux"
    else:
        platform = "Unknown"
    return f"{platform}/{browser}"[:128]


def infer_is_mobile_ua(user_agent: str | None) -> bool:
    """Infer mobile status strictly from User-Agent (ignores spoofable client flags; iPadOS 13+ sends macOS UA)."""
    lower = str(user_agent or "").lower()
    return any(
        marker in lower for marker in ("mobile", "android", "iphone", "ipad", "ipod", "harmonyos", "openharmony")
    )


def parse_client_fp_payload(raw_payload: Any, *, user_agent: str = "") -> ClientFingerprintPayload:
    """Validate and server-hash a client fingerprint payload from JSON body or form hidden input."""
    ua_is_mobile = infer_is_mobile_ua(user_agent)
    data: dict[str, Any]
    if isinstance(raw_payload, str):
        stripped = raw_payload.strip()
        if not stripped or len(stripped) > 4096:
            return ClientFingerprintPayload(is_mobile=ua_is_mobile)
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            return ClientFingerprintPayload(is_mobile=ua_is_mobile)
        if not isinstance(parsed, dict):
            return ClientFingerprintPayload(is_mobile=ua_is_mobile)
        data = parsed
    elif isinstance(raw_payload, dict):
        data = raw_payload
    else:
        return ClientFingerprintPayload(is_mobile=ua_is_mobile)

    raw_exact = str(data.get("exact_hash") or "").strip()
    raw_stable = str(data.get("stable_hash") or "").strip()
    raw_local = str(data.get("ls_did") or "").strip()

    valid_exact = bool(_CLIENT_HASH_RE.match(raw_exact))
    valid_stable = bool(_CLIENT_HASH_RE.match(raw_stable))
    if valid_exact and valid_stable and raw_exact.lower() == raw_stable.lower():
        exact_fp_hash = ""
        stable_fp_hash = ""
    else:
        exact_fp_hash = hash_telemetry_value("exact_fp", raw_exact.lower()) if valid_exact else ""
        stable_fp_hash = hash_telemetry_value("stable_fp", raw_stable.lower()) if valid_stable else ""
    local_token_hash = hash_telemetry_value("local_did", raw_local) if _LOCAL_TOKEN_RE.match(raw_local) else ""

    # Never allow a client-supplied boolean to mark a non-mobile UA as mobile.
    is_mobile = ua_is_mobile
    focus_event = bool(data.get("focus_event"))

    return ClientFingerprintPayload(
        exact_fp_hash=exact_fp_hash,
        stable_fp_hash=stable_fp_hash,
        local_token_hash=local_token_hash,
        is_mobile=is_mobile,
        focus_event=focus_event,
    )


def get_request_device_context(request: HttpRequest) -> tuple[str, bool]:
    """Return (device_token_hash, has_existing_cookie) attached by middleware or parsed on demand."""
    cached_hash = getattr(request, "_anti_alt_device_token_hash", None)
    cached_exists = getattr(request, "_anti_alt_has_device_cookie", None)
    if isinstance(cached_hash, str) and isinstance(cached_exists, bool):
        return cached_hash, cached_exists

    raw_token, existed = read_request_device_cookie(request)
    if raw_token is None:
        raw_token = generate_device_token()
        setattr(request, "_anti_alt_new_device_token", raw_token)
    token_hash = hash_telemetry_value("device_did", raw_token)
    setattr(request, "_anti_alt_device_token_hash", token_hash)
    setattr(request, "_anti_alt_has_device_cookie", existed)
    return token_hash, existed


def is_monitored_real_user(user: Any) -> bool:
    """Return True only for authenticated non-staff human players (strictly excludes BotProfile)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return False
    user_id = getattr(user, "pk", None)
    if not user_id:
        return False

    cache_key = f"anti_alt:is_bot_user:{user_id}"
    try:
        cached = cache.get(cache_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        cached = None

    if cached is not None:
        return not bool(cached)

    try:
        from gameplay.models import BotProfile

        is_bot = BotProfile.objects.filter(manor__user_id=user_id).exists()
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        return True

    try:
        cache.set(cache_key, 1 if is_bot else 0, timeout=_BOT_CHECK_CACHE_TTL_SECONDS)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        pass
    return not is_bot


def _cached_user_fp(user_id: int, device_token_hash: str) -> tuple[str, str, str, bool]:
    cache_key = f"anti_alt:last_fp:{user_id}:{device_token_hash[:16]}"
    try:
        cached = cache.get(cache_key)
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        cached = None
    if isinstance(cached, dict):
        if cached.get("empty"):
            return "", "", "", False
        return (
            str(cached.get("exact", "")),
            str(cached.get("stable", "")),
            str(cached.get("local", "")),
            bool(cached.get("is_mobile", False)),
        )

    # Fall back to the latest non-empty signal row so ACTIVE_SLICE keeps FP context after cache TTL expiry.
    if not device_token_hash:
        return "", "", "", False
    try:
        row = (
            UserAccessSignal.objects.filter(user_id=user_id, device_token_hash=device_token_hash)
            .filter(~Q(exact_fp_hash="") | ~Q(stable_fp_hash="") | ~Q(local_token_hash=""))
            .order_by("-last_seen_at")
            .values("exact_fp_hash", "stable_fp_hash", "local_token_hash", "is_mobile")
            .first()
        )
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        return "", "", "", False
    if not row:
        try:
            cache.set(cache_key, {"empty": 1}, timeout=_CLIENT_FP_EMPTY_CACHE_TTL_SECONDS)
        except CACHE_INFRASTRUCTURE_EXCEPTIONS:
            pass
        return "", "", "", False

    fp = ClientFingerprintPayload(
        exact_fp_hash=str(row["exact_fp_hash"] or ""),
        stable_fp_hash=str(row["stable_fp_hash"] or ""),
        local_token_hash=str(row["local_token_hash"] or ""),
        is_mobile=bool(row["is_mobile"]),
    )
    cache_user_fp(user_id, device_token_hash, fp)
    return fp.exact_fp_hash, fp.stable_fp_hash, fp.local_token_hash, fp.is_mobile


def cache_user_fp(user_id: int, device_token_hash: str, fp: ClientFingerprintPayload) -> None:
    if not (fp.exact_fp_hash or fp.stable_fp_hash or fp.local_token_hash):
        return
    cache_key = f"anti_alt:last_fp:{user_id}:{device_token_hash[:16]}"
    try:
        cache.set(
            cache_key,
            {
                "exact": fp.exact_fp_hash,
                "stable": fp.stable_fp_hash,
                "local": fp.local_token_hash,
                "is_mobile": fp.is_mobile,
            },
            timeout=_CLIENT_FP_CACHE_TTL_SECONDS,
        )
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        pass


def upsert_access_signal(
    *,
    user_id: int,
    ip_address: str,
    device_token_hash: str,
    local_token_hash: str = "",
    exact_fp_hash: str = "",
    stable_fp_hash: str = "",
    is_mobile: bool = False,
    user_agent: str = "",
    event_type: str = "",
    seen_at: datetime | None = None,
) -> None:
    """Upsert deduplicated (user, ip, device, stable_fp) signal record."""
    now = timezone.now() if seen_at is None else seen_at
    ip_prefix = extract_ip_prefix(ip_address)
    ua_family = extract_user_agent_family(user_agent)

    update_kwargs: dict[str, Any] = {
        "hit_count": F("hit_count") + 1,
        "last_seen_at": now,
        "last_event_type": event_type[:24],
        "is_mobile": bool(is_mobile),
    }
    if exact_fp_hash:
        update_kwargs["exact_fp_hash"] = exact_fp_hash
    if local_token_hash:
        update_kwargs["local_token_hash"] = local_token_hash
    if ip_prefix:
        update_kwargs["ip_prefix"] = ip_prefix
    if ua_family:
        update_kwargs["user_agent_family"] = ua_family

    updated = UserAccessSignal.objects.filter(
        user_id=user_id,
        ip_address=ip_address,
        device_token_hash=device_token_hash,
        stable_fp_hash=stable_fp_hash,
    ).update(**update_kwargs)
    if updated:
        return

    try:
        UserAccessSignal.objects.create(
            user_id=user_id,
            ip_address=ip_address,
            ip_prefix=ip_prefix,
            device_token_hash=device_token_hash,
            local_token_hash=local_token_hash,
            exact_fp_hash=exact_fp_hash,
            stable_fp_hash=stable_fp_hash,
            is_mobile=bool(is_mobile),
            user_agent_family=ua_family,
            last_event_type=event_type[:24],
            hit_count=1,
            first_seen_at=now,
            last_seen_at=now,
        )
    except IntegrityError:
        UserAccessSignal.objects.filter(
            user_id=user_id,
            ip_address=ip_address,
            device_token_hash=device_token_hash,
            stable_fp_hash=stable_fp_hash,
        ).update(**update_kwargs)


def record_access_event(
    request: HttpRequest,
    user: User,
    *,
    event_type: str,
    fp_payload: ClientFingerprintPayload | None = None,
    now: datetime | None = None,
) -> None:
    """Persist an immediate telemetry event (register/login/verify/fp_report) and upsert signal."""
    if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True):
        return
    if user is None or not user.pk or user.is_staff or user.is_superuser:
        return

    event_time = timezone.now() if now is None else now
    ip_address = normalize_client_ip(request)
    ip_prefix = extract_ip_prefix(ip_address)
    user_agent = extract_user_agent(request)
    device_token_hash, has_device_cookie = get_request_device_context(request)

    if fp_payload is None:
        raw_fp = request.POST.get("_client_fp") if request.method == "POST" else None
        if raw_fp:
            fp_payload = parse_client_fp_payload(raw_fp, user_agent=user_agent)
        else:
            cached_exact, cached_stable, cached_local, cached_mobile = _cached_user_fp(
                int(user.pk),
                device_token_hash,
            )
            fp_payload = ClientFingerprintPayload(
                exact_fp_hash=cached_exact,
                stable_fp_hash=cached_stable,
                local_token_hash=cached_local,
                is_mobile=infer_is_mobile_ua(user_agent) if user_agent else cached_mobile,
            )

    if fp_payload.exact_fp_hash or fp_payload.stable_fp_hash or fp_payload.local_token_hash:
        cache_user_fp(int(user.pk), device_token_hash, fp_payload)

    try:
        UserAccessEvent.objects.create(
            user_id=user.pk,
            event_type=event_type,
            ip_address=ip_address,
            ip_prefix=ip_prefix,
            device_token_hash=device_token_hash,
            local_token_hash=fp_payload.local_token_hash,
            exact_fp_hash=fp_payload.exact_fp_hash,
            stable_fp_hash=fp_payload.stable_fp_hash,
            is_mobile=fp_payload.is_mobile,
            has_device_cookie=has_device_cookie,
            user_agent=user_agent,
            created_at=event_time,
        )
        upsert_access_signal(
            user_id=int(user.pk),
            ip_address=ip_address,
            device_token_hash=device_token_hash,
            local_token_hash=fp_payload.local_token_hash,
            exact_fp_hash=fp_payload.exact_fp_hash,
            stable_fp_hash=fp_payload.stable_fp_hash,
            is_mobile=fp_payload.is_mobile,
            user_agent=user_agent,
            event_type=event_type,
            seen_at=event_time,
        )
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning(
            "Failed to persist anti-alt access telemetry: user_id=%s event_type=%s",
            user.pk,
            event_type,
            exc_info=True,
        )


def record_throttled_active_slice(request: HttpRequest, user: User) -> None:
    """Record an active telemetry slice at most once per throttle window per (user, ip, device)."""
    if not getattr(settings, "ANTI_ALT_MONITORING_ENABLED", True):
        return
    if not is_monitored_real_user(user):
        return

    ip_address = normalize_client_ip(request)
    device_token_hash, _has_cookie = get_request_device_context(request)
    throttle_seconds = max(
        30,
        int(getattr(settings, "ANTI_ALT_ACTIVE_SLICE_THROTTLE_SECONDS", ANTI_ALT.ACTIVE_SLICE_THROTTLE_SECONDS)),
    )
    slice_key = f"anti_alt:slice:{user.pk}:{ip_address}:{device_token_hash[:12]}"
    try:
        claimed = bool(cache.add(slice_key, "1", timeout=throttle_seconds))
    except CACHE_INFRASTRUCTURE_EXCEPTIONS:
        # Fail-open without spamming MySQL when Redis is unavailable.
        return
    if not claimed:
        return

    record_access_event(
        request,
        user,
        event_type=UserAccessEvent.EventType.ACTIVE_SLICE,
    )


def device_has_reached_registration_limit(
    device_token_hash: str,
    *,
    local_token_hash: str = "",
    now: datetime | None = None,
) -> bool:
    """Return True if this persistent device already holds >= MAX_ALLOWED_ACCOUNTS active accounts."""
    if not device_token_hash and not local_token_hash:
        return False

    current = timezone.now() if now is None else now
    window_days = max(1, int(getattr(settings, "ANTI_ALT_ACTIVE_WINDOW_DAYS", ANTI_ALT.ACTIVE_WINDOW_DAYS)))
    max_allowed = max(1, int(getattr(settings, "ANTI_ALT_MAX_ALLOWED_ACCOUNTS", ANTI_ALT.MAX_ALLOWED_ACCOUNTS)))
    cutoff = current - timedelta(days=window_days)
    recent_pending_cutoff = current - timedelta(hours=24)

    try:
        base_qs = (
            UserAccessSignal.objects.filter(
                last_seen_at__gte=cutoff,
                user__is_staff=False,
                user__is_superuser=False,
                user__anti_alt_exempt=False,
            )
            .filter(Q(user__email_verified=True) | Q(user__date_joined__gte=recent_pending_cutoff))
            .exclude(user__ban_status=User.BanStatus.PERMANENT)
        )

        matched_user_ids: set[int] = set()
        if device_token_hash:
            matched_user_ids.update(
                base_qs.filter(device_token_hash=device_token_hash).values_list("user_id", flat=True).distinct()
            )
        if local_token_hash:
            matched_user_ids.update(
                base_qs.filter(local_token_hash=local_token_hash).values_list("user_id", flat=True).distinct()
            )
        if matched_user_ids:
            try:
                from gameplay.models import BotProfile

                bot_user_ids = set(
                    BotProfile.objects.filter(manor__user_id__in=matched_user_ids).values_list(
                        "manor__user_id", flat=True
                    )
                )
                matched_user_ids -= bot_user_ids
            except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
                # Deliberately fail-closed on BotProfile lookup here so transient DB blips do not
                # silently bypass device registration limits (keeping matched accounts counted).
                logger.warning("Failed to exclude BotProfile users during registration limit check", exc_info=True)
    except DATABASE_CACHE_INFRASTRUCTURE_EXCEPTIONS:
        logger.warning("Failed to check device registration limit; failing open", exc_info=True)
        return False

    return len(matched_user_ids) >= max_allowed


def prune_old_access_events(*, now: datetime | None = None, batch_size: int = 2000) -> int:
    """Delete rolling telemetry events older than ANTI_ALT_EVENT_RETENTION_DAYS in bounded chunks."""
    current = timezone.now() if now is None else now
    retention_days = max(7, int(getattr(settings, "ANTI_ALT_EVENT_RETENTION_DAYS", ANTI_ALT.EVENT_RETENTION_DAYS)))
    cutoff = current - timedelta(days=retention_days)
    total_deleted = 0
    for _ in range(20):
        ids = list(
            UserAccessEvent.objects.filter(created_at__lt=cutoff)
            .order_by("id")
            .values_list("id", flat=True)[:batch_size]
        )
        if not ids:
            break
        deleted_count, _ = UserAccessEvent.objects.filter(id__in=ids).delete()
        total_deleted += deleted_count
        if len(ids) < batch_size:
            break
    return total_deleted
