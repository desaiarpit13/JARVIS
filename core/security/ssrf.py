"""SSRF protection for outbound HTTP requests."""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.internal",
})


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_outbound_url(
    url: str,
    allow_private: bool = False,
    resolve_dns: bool = True,
) -> tuple[bool, str]:
    """Validate an outbound URL against unsafe schemes and SSRF IP ranges.

    Returns ``(allowed, reason)``.
    """
    if not isinstance(url, str) or not url.strip():
        return False, "Empty URL."
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return False, f"Blocked URL scheme '{parsed.scheme or 'none'}'. Only http/https allowed."
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL has no hostname."
    if allow_private:
        return True, ""
    if host in _BLOCKED_HOSTNAMES or host.endswith(".local"):
        return False, f"Blocked loopback/internal host '{host}'."
    try:
        ip = ipaddress.ip_address(host)
        if _is_blocked_ip(ip):
            return False, f"Blocked private/internal IP address '{host}'."
        return True, ""
    except ValueError:
        pass
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except OSError:
            return True, ""  # Let HTTP client report DNS failure normally.
        for info in infos:
            addr_str = info[4][0]
            try:
                ip = ipaddress.ip_address(addr_str)
            except ValueError:
                continue
            if _is_blocked_ip(ip):
                return False, f"Hostname '{host}' resolves to blocked internal IP '{addr_str}'."
    return True, ""


def is_safe_outbound_url(url: str, allow_private: bool = False, resolve_dns: bool = True) -> bool:
    ok, _ = validate_outbound_url(url, allow_private=allow_private, resolve_dns=resolve_dns)
    return ok
