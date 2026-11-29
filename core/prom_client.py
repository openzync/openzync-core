"""Shared Prometheus HTTP client — one pooled singleton per process.

Single home for the concurrency-safe ``httpx.AsyncClient`` reused by the
admin metrics router and ``MetricsService``. Per-call ``AsyncClient()``
opens a new connection pool per request — under ``/metrics/batch`` that
is 4+ pools per request. Per-request timeouts still override the default
below via ``timeout=`` on each call.
"""

from __future__ import annotations

import httpx

_client: httpx.AsyncClient | None = None


def get_shared_prom_client() -> httpx.AsyncClient:
    """Return the shared Prometheus HTTP client (lazy singleton).

    Returns:
        A process-wide ``httpx.AsyncClient`` with a 10s default timeout
        and bounded connection pool.
    """
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=10.0,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return _client


async def close_shared_prom_client() -> None:
    """Close the shared client (lifespan shutdown; no-op when never created)."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
