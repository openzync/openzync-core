"""ARQ task for delivering webhooks to external endpoints.

Enqueued by ``WebhookService.emit()`` for each subscribed endpoint.
Runs on the low-priority queue — webhook delivery must never block
real-time ingestion tasks.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from arq import Retry
from sqlalchemy import func, update

from core import rls
from core.config import get_settings
from core.db import get_async_session, init_db_engine
from core.prom_client import get_shared_prom_client
from core.webhook_security import (
    assert_webhook_host_resolves_safe,
    assert_webhook_url_safe,
)
from models.webhook import WebhookDeliveryLog, WebhookEndpoint
from services.worker.tasks.base import with_task_metrics

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
"""Maximum number of delivery attempts before giving up."""

HTTP_TIMEOUT = 15.0
"""Seconds to wait for a consumer to respond with a 2xx status."""

MAX_REDIRECTS = 3
"""Max followed redirects per attempt — httpx never auto-follows here, so a
302 to a rebound/evil host is re-checked before every hop, never fetched."""

_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
"""Statuses treated as redirects during manual redirect following."""


def _assert_delivery_target_safe(url: str) -> None:
    """Enforce https + literal-IP block + DNS-resolution block on a URL.

    Args:
        url: The candidate delivery URL (initial endpoint or redirect hop).

    Raises:
        ValueError: If the URL or any IP it resolves to is blocked.
    """
    assert_webhook_url_safe(url)
    host = urlparse(url).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # DNS name — every resolved IP must be public (nip.io + rebinding).
        # IP literals are already blocked inside assert_webhook_url_safe.
        assert_webhook_host_resolves_safe(host)


@with_task_metrics
async def deliver_webhook(
    ctx: dict[str, Any],
    *,
    endpoint_id: str,
    endpoint_url: str,
    body: str,
    event_type: str,
    signature: str,
) -> None:
    """Deliver a signed webhook payload to an external endpoint.

    Retries up to ``MAX_ATTEMPTS`` with exponential backoff on 5xx or
    network errors.  4xx responses are **not** retried (the consumer is
    rejecting the payload, retrying won't help).

    The attempt number comes from ARQ's own ``job_try`` counter (1 on the
    first try).  A counter passed as a job kwarg would be frozen at
    enqueue time and therefore always read 0.

    Args:
        ctx: ARQ worker context.
        endpoint_id: Webhook endpoint UUID string.
        endpoint_url: Target URL for the POST request.
        body: Raw JSON payload string.
        event_type: Event type string (e.g. ``session.created``).
        signature: ``X-Webhook-Signature`` header value (pre-signed).
    """
    attempt: int = int(ctx.get("job_try", 1))

    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Signature": signature,
        "X-Webhook-Attempt": str(attempt),
        "X-Webhook-Event": event_type,
        "User-Agent": "OpenZync-Webhook/1.0",
    }

    status_code: int | None = None
    error: str | None = None
    success = False

    try:
        try:
            _assert_delivery_target_safe(endpoint_url)
        except ValueError as exc:
            # Stored URL edited out-of-band or DNS-rebound since create
            # time — never retry a blocked target, log it as failed.
            error = f"Blocked unsafe webhook URL: {exc}"
            logger.warning(
                "Webhook blocked (attempt %d): %s — %s",
                attempt,
                endpoint_url,
                exc,
            )
            return
        client = get_shared_prom_client()
        # Manual redirect walk (never httpx auto-follow): each hop is
        # re-checked before fetching, bounded by MAX_REDIRECTS.
        url = endpoint_url
        resp: httpx.Response | None = None
        for _ in range(MAX_REDIRECTS + 1):
            resp = await client.post(
                url,
                content=body,
                headers=headers,
                timeout=HTTP_TIMEOUT,
            )
            if resp.status_code not in _REDIRECT_STATUSES:
                break
            location = resp.headers.get("location")
            if not location:
                break
            url = urljoin(url, location)
            try:
                _assert_delivery_target_safe(url)
            except ValueError as exc:
                error = f"Blocked unsafe webhook redirect: {exc}"
                logger.warning(
                    "Webhook redirect blocked (attempt %d): %s — %s",
                    attempt,
                    url,
                    exc,
                )
                return
        assert resp is not None  # loop always posts at least once
        status_code = resp.status_code
        success = 200 <= status_code < 300

        if not success:
            if 400 <= status_code < 500:
                # Client error — retrying won't help
                error = f"HTTP {status_code}: {resp.text[:200]}"
                logger.warning(
                    "Webhook rejected by consumer (attempt %d): "
                    "%s → %s %s",
                    attempt,
                    endpoint_url,
                    status_code,
                    resp.text[:100],
                )
            elif status_code >= 500 and attempt < MAX_ATTEMPTS:
                # Server error — retry with backoff
                error = f"HTTP {status_code}"
                logger.warning(
                    "Webhook server error (attempt %d): %s → %s",
                    attempt,
                    endpoint_url,
                    status_code,
                )
                raise Retry(defer=2 ** (attempt - 1))
            else:
                error = f"HTTP {status_code} (final)"

    except httpx.TimeoutException as exc:
        error = f"Timeout: {exc}"
        logger.warning("Webhook timeout (attempt %d): %s", attempt, endpoint_url)
        if attempt < MAX_ATTEMPTS:
            raise Retry(defer=2 ** (attempt - 1))

    except httpx.RequestError as exc:
        error = f"Network error: {exc}"
        logger.warning("Webhook network error (attempt %d): %s", attempt, exc)
        if attempt < MAX_ATTEMPTS:
            raise Retry(defer=2 ** (attempt - 1))

    finally:
        await _log_delivery(
            endpoint_id=endpoint_id,
            event_type=event_type,
            attempt=attempt,
            status_code=status_code,
            success=success,
            error=error,
            session_factory=ctx.get("db_session_factory"),
        )


async def _log_delivery(
    endpoint_id: str,
    event_type: str,
    attempt: int,
    status_code: int | None,
    success: bool,
    error: str | None,
    session_factory: Callable[[], Any] | None = None,
) -> None:
    """Persist a delivery log entry; stamp ``last_delivery_at`` on success.

    Reuses the worker's ``ctx["db_session_factory"]`` when present —
    building + disposing an engine per delivery opens a pool per row.
    ``last_delivery_at`` records the most recent **successful** delivery
    (2xx, server time): it is stamped in the same transaction as the log
    insert, and only when ``success`` — failed attempts (blocked URL,
    4xx/5xx, timeouts) still get log rows but never move the stamp.

    Args:
        endpoint_id: Webhook endpoint UUID string.
        event_type: Event type string.
        attempt: 1-based attempt number.
        status_code: Consumer HTTP status, or ``None`` when no response.
        success: Whether the delivery succeeded (2xx).
        error: Failure detail, or ``None`` on success.
        session_factory: Worker session factory; engine fallback when absent.
    """
    factory = session_factory
    _engine = None
    if factory is None:
        _engine = init_db_engine(
            str(get_settings().DATABASE_URL),
            pool_size=2,
            max_overflow=2,
        )
        factory = get_async_session(_engine)

    try:
        # Inside the try: this runs from ``deliver_webhook``'s ``finally``
        # block, so a malformed id must be logged/swallowed here rather
        # than mask an in-flight ``Retry``.
        endpoint_uuid = uuid.UUID(endpoint_id)
        async with factory() as session:
            # ``webhook_endpoints`` is tenant-scoped (FORCE RLS) and this
            # worker session carries no tenant, so the UPDATE below would
            # match zero rows unbound. Bypass RLS for this transaction
            # only — ``endpoint_id`` is a trusted internal enqueue arg,
            # not user input (same pattern as the audit_log task).
            await rls.set_bypass_rls(session, True)
            session.add(WebhookDeliveryLog(
                endpoint_id=endpoint_uuid,
                event_type=event_type,
                attempt=attempt,
                status_code=status_code,
                success=success,
                error=error,
            ))
            if success:
                await session.execute(
                    update(WebhookEndpoint)
                    .where(WebhookEndpoint.id == endpoint_uuid)
                    .values(last_delivery_at=func.now())
                )
            await session.commit()
    except Exception:
        logger.exception("Failed to persist webhook delivery log")
    finally:
        if _engine is not None:
            await _engine.dispose()
