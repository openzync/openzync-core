"""Shared SSRF-pinned webhook HTTP client — one pooled singleton per process.

Single home for the ``httpx.AsyncClient`` used by webhook delivery
(``services/worker/tasks/deliver_webhook.py``). The client is
``ssrfguard.httpx.AsyncClient`` under a 443-only/``https``-only
:class:`~ssrfguard.Policy`: at connection time the library resolves
the host once, validates every answer against the policy, and
connects to a validated address (TLS still verifies against the
hostname via httpcore) — so a DNS record that rebinds between any
create-time check and delivery cannot redirect the connection to a
private address. No hand-written transport/pinning lives here; the
library owns that seam.

``trust_env=False`` keeps proxy environment variables from rerouting
delivery around the pin (ssrfguard refuses proxy routing it cannot
pin). ``follow_redirects=False`` because delivery walks redirects
manually, one pinned POST per hop. Per-request ``timeout=`` still
overrides httpx defaults on each call.

The singleton is loop-aware: an ``AsyncClient`` binds to the event
loop it was created on, so one created under a previous loop (e.g. a
prior ``asyncio.run()`` in the same process) cannot be reused in a
new loop — httpx would raise "attached to a different loop".
:meth:`get_webhook_client` therefore tracks the creating loop and,
when the current running loop differs, discards the stale client
(dropping the reference rather than attempting an ``aclose()`` from
the wrong loop) and creates a fresh client bound to the current loop.
Creation outside a running loop (``_client_loop is None``, sync
context) keeps working; a later async caller on a real loop gets a
client bound to that loop.
"""

from __future__ import annotations

import asyncio

import httpx
from ssrfguard import Policy
from ssrfguard.httpx import AsyncClient

_POLICY: Policy = Policy(
    allowed_schemes=frozenset({"https"}), allowed_ports=frozenset({443})
)
"""Webhook delivery policy singleton: https only, port 443 only."""

_client: AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None
"""Loop ``_client`` was created for; ``None`` when created with no running loop."""


def get_webhook_client() -> AsyncClient:
    """Return the shared SSRF-pinned webhook client (lazy, loop-aware singleton).

    The client is bound to the event loop running at creation time.
    If a client already exists for a different loop (including a
    client created in sync context, later used from an async caller),
    it is discarded — its reference is dropped without ``aclose()``,
    which cannot be awaited from the wrong loop — and a fresh client
    bound to the current loop is returned instead.

    Returns:
        A process-wide ``ssrfguard.httpx.AsyncClient`` pinned by
        ``_POLICY``, with bounded connection pool and no proxy-env
        trust or automatic redirect following, bound to the current
        running loop (or to no loop when called from sync context).
    """
    global _client, _client_loop
    try:
        running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if _client is not None and _client_loop is not running_loop:
        # Stale client belongs to another loop; it cannot be await-closed
        # from this loop, so drop the reference and recreate below.
        _client = None
        _client_loop = None
    if _client is None:
        _client = AsyncClient(
            policy=_POLICY,
            trust_env=False,
            follow_redirects=False,
            timeout=15.0,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        _client_loop = running_loop
    return _client


async def close_webhook_client() -> None:
    """Close the shared client (lifespan shutdown; no-op when never created).

    Globals are reset *before* ``aclose()`` so that if ``aclose()``
    raises, the exception propagates loudly but no stale client is
    left behind for the next caller.

    Raises:
        Exception: Whatever ``aclose()`` raises on the underlying client.
    """
    global _client, _client_loop
    client = _client
    _client = None
    _client_loop = None
    if client is not None:
        await client.aclose()
