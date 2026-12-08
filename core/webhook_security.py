"""SSRF guard for webhook URLs — sync, create-time checks only.

Single home for the webhook URL checks imported by the API boundary
(``schemas/webhook.py`` validators). This module is stdlib-only and
validates the URL *as written* — scheme, host name/suffix, IP-literal
blocked ranges, and port — with no DNS resolution. It therefore makes
**no rebinding-safety claim**: a name that is safe here can still
resolve (or re-resolve) to a private address at delivery time.

Delivery-time pinning is done by the ssrfguard client in
``core.webhook_client`` at connection time: it resolves once, validates
every answer against its policy, and connects to a validated address.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.google.internal.",
        "instance-data",
        "instance-data.",
    }
)
"""Hostnames that always resolve to cloud metadata or loopback."""

_BLOCKED_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
"""mDNS / intranet suffixes — never valid webhook targets."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check an IP against the SSRF blocklist (shared by literal + DNS paths)."""
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def assert_webhook_url_safe(raw_url: str) -> str:
    """Validate a webhook URL against SSRF (https + no private target).

    Sync/stdlib-only check of the URL as written — no DNS resolution,
    so this alone is **not** rebinding-safe. Connection-time pinning
    at delivery is the ssrfguard client's job (``core.webhook_client``).

    Args:
        raw_url: The candidate endpoint URL.

    Returns:
        The unchanged URL string when safe.

    Raises:
        ValueError: If the scheme is not ``https``, the host is missing,
            an explicit port other than 443 is named, the host is a
            blocked name/suffix, or an IP-literal host is private,
            loopback, link-local (incl. 169.254.x.x metadata),
            multicast, reserved, or unspecified.
    """
    parsed = urlparse(str(raw_url))
    if parsed.scheme != "https":
        raise ValueError("webhook URL must use https")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("webhook URL must have a host")
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise ValueError(f"webhook URL host {host!r} is blocked")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"webhook URL port is invalid: {exc}") from exc
    # ⚠️ BREAKING: 443-only — explicit ports other than 443 are rejected
    # (None means the https default, 443).
    if port is not None and port != 443:
        raise ValueError("webhook URL must use port 443")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return str(raw_url)
    if _is_blocked_ip(ip):
        raise ValueError(f"webhook URL host {host!r} is blocked")
    return str(raw_url)
