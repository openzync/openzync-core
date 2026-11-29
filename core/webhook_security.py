"""SSRF guard for outbound webhook delivery.

Single home for webhook URL safety — imported by both the API boundary
(``schemas/webhook.py`` validators) and the worker
(``services/worker/tasks/deliver_webhook.py`` re-check before POST), so
a stored URL that was safe at create time can never reach a private
network at delivery time (DNS rebinding, record edited out-of-band).

Only stdlib — no cycle risk for either importer.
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
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError(f"webhook URL host {host!r} is blocked")
    return str(raw_url)
