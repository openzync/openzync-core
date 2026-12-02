"""SSRF guard for outbound webhook delivery.

Single home for webhook URL safety — imported by both the API boundary
(``schemas/webhook.py`` validators) and the worker
(``services/worker/tasks/deliver_webhook.py`` re-check before POST), so
a stored URL that was safe at create time can never reach a private
network at delivery time (DNS rebinding, record edited out-of-band).

Only stdlib — no cycle risk for either importer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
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


async def resolve_webhook_host_pinned_ip_async(host: str) -> str:
    """Async variant of :func:`resolve_webhook_host_pinned_ip`.

    Offloads blocking ``getaddrinfo`` via ``asyncio.to_thread`` so the
    event loop is never stalled; every resolved IP must be public.

    Args:
        host: The DNS hostname to resolve (never an IP literal).

    Returns:
        The first resolved public IP as a string (the pinned address).

    Raises:
        ValueError: If the host does not resolve or any resolved IP is
            blocked (see :func:`_is_blocked_ip`).
    """
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise ValueError(f"webhook URL host {host!r} does not resolve: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]))
        if _is_blocked_ip(ip):
            raise ValueError(f"webhook URL host {host!r} resolves to blocked IP {ip}")
    return str(infos[0][4][0])


def resolve_webhook_host_pinned_ip(host: str) -> str:
    """Resolve a DNS name and return one pinned public IP for delivery.

    Catches ``nip.io``/``sslip.io``-style wildcards and records rebound
    after a safe create-time check — every ``getaddrinfo`` result must be
    a public IP or delivery is refused.  The caller connects to the
    returned IP (with a ``Host`` header) so a rebinding between this
    check and the POST cannot redirect delivery to a private target.

    Args:
        host: The DNS hostname to resolve (never an IP literal).

    Returns:
        The first resolved public IP as a string (the pinned address).

    Raises:
        ValueError: If the host does not resolve or any resolved IP is
            private, loopback, link-local, multicast, reserved, or
            unspecified.
    """
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"webhook URL host {host!r} does not resolve: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]))
        if _is_blocked_ip(ip):
            raise ValueError(f"webhook URL host {host!r} resolves to blocked IP {ip}")
    return str(infos[0][4][0])


def assert_webhook_host_resolves_safe(host: str) -> None:
    """Reject DNS names resolving to a blocked IP (rebinding-safe delivery check).

    Thin wrapper over :func:`resolve_webhook_host_pinned_ip` for callers
    that only need the verdict, not the pinned address.

    Args:
        host: The DNS hostname to resolve (never an IP literal).

    Raises:
        ValueError: If the host does not resolve or any resolved IP is
            private, loopback, link-local, multicast, reserved, or
            unspecified.
    """
    resolve_webhook_host_pinned_ip(host)


def assert_webhook_url_safe(raw_url: str) -> str:
    """Validate a webhook URL against SSRF (https + no private target).

    Args:
        raw_url: The candidate endpoint URL.

    Returns:
        The unchanged URL string when safe.

    Raises:
        ValueError: If the scheme is not ``https``, the host is missing,
            the host is a blocked name/suffix, or an IP-literal host is
            private, loopback, link-local (incl. 169.254.x.x metadata),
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
        ip = ipaddress.ip_address(host)
    except ValueError:
        return str(raw_url)
    if _is_blocked_ip(ip):
        raise ValueError(f"webhook URL host {host!r} is blocked")
    return str(raw_url)
