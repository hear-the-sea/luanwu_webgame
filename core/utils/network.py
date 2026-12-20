from __future__ import annotations

import ipaddress
from typing import Any, Iterable, Mapping

from django.conf import settings
from django.http import HttpRequest


def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def parse_ip_address(raw_ip: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = (raw_ip or "").strip()
    if not candidate:
        return None
    try:
        return _unwrap_ip(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def parse_ip_network(raw_network: str | None) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """Parse an IP or CIDR and unwrap IPv4-mapped IPv6 prefixes (>= /96) to IPv4 networks."""
    candidate = (raw_network or "").strip()
    if not candidate:
        return None
    try:
        network = ipaddress.ip_network(candidate, strict=False)
    except ValueError:
        return None
    if isinstance(network, ipaddress.IPv6Network) and network.prefixlen >= 96:
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            return ipaddress.IPv4Network((mapped, network.prefixlen - 96), strict=False)
    return network


def _is_trusted_proxy(remote_addr: str, trusted_proxy_ips: Iterable[str]) -> bool:
    remote_ip = parse_ip_address(remote_addr)
    if remote_ip is None:
        return False

    for raw in trusted_proxy_ips:
        item = (raw or "").strip()
        if not item:
            continue
        if "/" in item:
            network = parse_ip_network(item)
            if network is not None and remote_ip in network:
                return True
        else:
            target_ip = parse_ip_address(item)
            if target_ip is not None and remote_ip == target_ip:
                return True

    return False


def is_trusted_proxy_ip(remote_addr: str) -> bool:
    trusted_proxy_ips = getattr(settings, "TRUSTED_PROXY_IPS", [])
    return _is_trusted_proxy(remote_addr, trusted_proxy_ips)


def _extract_client_ip_from_forwarded_chain(
    remote_addr: str, x_forwarded_for: str, trusted_proxy_ips: Iterable[str]
) -> str:
    parsed_remote = parse_ip_address(remote_addr)
    current = str(parsed_remote) if parsed_remote is not None else remote_addr
    if not x_forwarded_for:
        return current

    # Evaluate the hop chain from the server side backwards:
    # X-Forwarded-For entries ..., immediate client/proxy, REMOTE_ADDR.
    # Strip trusted proxies from the right and stop at the first untrusted or malformed hop
    # so invalid entries cannot be skipped to expose spoofed leftmost addresses.
    for part in reversed(x_forwarded_for.split(",")):
        candidate = part.strip()
        if not candidate:
            continue
        if not _is_trusted_proxy(current, trusted_proxy_ips):
            break
        parsed_hop = parse_ip_address(candidate)
        if parsed_hop is None:
            break
        current = str(parsed_hop)

    return current


def get_client_ip(request: HttpRequest, *, trust_proxy: bool = False) -> str:
    """
    Get client IP with optional trusted-proxy support.

    When trust_proxy=True, X-Forwarded-For is used only if REMOTE_ADDR belongs
    to TRUSTED_PROXY_IPS.
    """
    remote_addr = request.META.get("REMOTE_ADDR", "")
    if not remote_addr:
        return "unknown"

    if not trust_proxy:
        return remote_addr

    trusted_proxy_ips = getattr(settings, "TRUSTED_PROXY_IPS", [])
    if not _is_trusted_proxy(remote_addr, trusted_proxy_ips):
        return remote_addr

    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if not x_forwarded_for:
        return remote_addr

    return _extract_client_ip_from_forwarded_chain(remote_addr, x_forwarded_for, trusted_proxy_ips)


def get_asgi_client_ip(scope: Mapping[str, Any], *, trust_proxy: bool = False) -> str:
    """Resolve an ASGI peer using the same trusted-proxy policy as HTTP requests."""
    client = scope.get("client")
    remote_addr = str(client[0]) if isinstance(client, (list, tuple)) and client else ""
    if not remote_addr:
        return "unknown"

    if not trust_proxy:
        return remote_addr

    trusted_proxy_ips = getattr(settings, "TRUSTED_PROXY_IPS", [])
    if not _is_trusted_proxy(remote_addr, trusted_proxy_ips):
        return remote_addr

    forwarded_parts: list[str] = []
    for raw_name, raw_value in scope.get("headers") or []:
        if bytes(raw_name).lower() != b"x-forwarded-for":
            continue
        try:
            decoded = bytes(raw_value).decode("latin-1").strip()
        except (TypeError, ValueError, UnicodeError):
            continue
        if decoded:
            forwarded_parts.append(decoded)
    x_forwarded_for = ", ".join(forwarded_parts)

    if not x_forwarded_for:
        return remote_addr

    return _extract_client_ip_from_forwarded_chain(remote_addr, x_forwarded_for, trusted_proxy_ips)
