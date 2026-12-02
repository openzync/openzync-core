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

from core.config import get_settings
from core.db import get_async_session, init_db_engine
from core.exceptions import ExternalServiceError
from core.webhook_security import (
    assert_webhook_url_safe,
    resolve_webhook_host_pinned_ip_async,
)
from models.webhook import WebhookDeliveryLog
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


async def _pin_delivery_target(url: str) -> tuple[str, str, dict[str, str]]:
    """Enforce https + literal-IP block + DNS-resolution block on a URL.

    Args:
        url: The candidate delivery URL (initial endpoint or redirect hop).

    Returns:
        Tuple of ``(request_url, pin_host, extensions)`` — ``request_url``
        rewrites a DNS hostname to its pinned IP (literal-IP URLs pass
        through unchanged); ``pin_host`` is the original hostname, plus
        ``:port`` when the URL names a non-default port, for the ``Host``
        header; ``extensions`` carries the ``sni_hostname`` override for
        httpx (empty for literal-IP URLs).

    Raises:
        ValueError: If the URL or any IP it resolves to is blocked.
    """
    assert_webhook_url_safe(url)
    parsed = urlparse(url)
    host = parsed.hostname or ""
    # Host header keeps the URL authority (brackets + non-default port);
    # SNI stays the bare hostname, and IP literals get no SNI at all.
    pin_host = parsed.netloc.rsplit("@", 1)[-1] or host
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # DNS name — every resolved IP must be public (nip.io + rebinding).
        # IP literals are already blocked inside assert_webhook_url_safe.
        pinned_ip = await resolve_webhook_host_pinned_ip_async(host)
        # note: bracket IPv6 literals when rebuilding the netloc.
        bare = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        # Pin the request target only. The logical URL (real hostname)
        # stays untouched for resolving the next redirect hop.
        netloc = bare + (f":{parsed.port}" if parsed.port else "")
        pinned = parsed._replace(netloc=netloc).geturl()
        # SNI must follow the Host header, not the pinned IP — otherwise
        # TLS verification fails against every hostname-pinned delivery.
        return pinned, pin_host, {"sni_hostname": host}
    return url, pin_host, {}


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
        # ``logical_url`` keeps the real hostname across hops — pinning
        # rewrites only the request target, never the URL that the next
        # ``Location`` is resolved against (otherwise the second hop would
        # be an IP literal: Host:<ip>, no SNI, no cert match).
        logical_url = endpoint_url
        try:
            request_url, pin_host, extensions = await _pin_delivery_target(logical_url)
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
        # ⚠️ Per-delivery client: keepalive connections are keyed by the
        # pinned IP, so the shared pooled client would hand host B a live
        # connection opened for host A — A's TLS SNI, B's certificate never
        # verified. No keepalive ⇒ fresh handshake (and cert check) per hop.
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as client:
            # Manual redirect walk (never httpx auto-follow): each hop is
            # re-checked and re-pinned before fetching, bounded by MAX_REDIRECTS.
            resp: httpx.Response | None = None
            for _ in range(MAX_REDIRECTS + 1):
                headers["Host"] = pin_host
                resp = await client.post(
                    request_url,
                    content=body,
                    headers=headers,
                    timeout=HTTP_TIMEOUT,
                    extensions=extensions or None,
                )
                if resp.status_code not in _REDIRECT_STATUSES:
                    break
                location = resp.headers.get("location")
                if not location:
                    break
                logical_url = urljoin(logical_url, location)
                try:
                    request_url, pin_host, extensions = await _pin_delivery_target(
                        logical_url
                    )
                except ValueError as exc:
                    error = f"Blocked unsafe webhook redirect: {exc}"
                    logger.warning(
                        "Webhook redirect blocked (attempt %d): %s — %s",
                        attempt,
                        logical_url,
                        exc,
                    )
                    return
        assert resp is not None  # loop always posts at least once
        status_code = resp.status_code
        success = 200 <= status_code < 300

        if not success:
            if 400 <= status_code < 500:
                # Client error — retrying won't help; raise so the failure
                # surfaces on task metrics instead of a silent success=False.
                error = f"HTTP {status_code}: {resp.text[:200]}"
                logger.warning(
                    "Webhook rejected by consumer (attempt %d): "
                    "%s → %s %s",
                    attempt,
                    endpoint_url,
                    status_code,
                    resp.text[:100],
                )
                raise ExternalServiceError(
                    f"Webhook consumer rejected delivery: HTTP {status_code}",
                    detail={"endpoint_url": endpoint_url, "status_code": status_code},
                )
            if attempt < MAX_ATTEMPTS:
                # Server error — retry with backoff
                error = f"HTTP {status_code}"
                logger.warning(
                    "Webhook server error (attempt %d): %s → %s",
                    attempt,
                    endpoint_url,
                    status_code,
                )
                raise Retry(defer=2 ** (attempt - 1))
            error = f"HTTP {status_code} (final)"
            raise ExternalServiceError(
                f"Webhook delivery failed: HTTP {status_code}",
                detail={"endpoint_url": endpoint_url, "status_code": status_code},
            )

    except httpx.TimeoutException as exc:
        error = f"Timeout: {exc}"
        logger.warning("Webhook timeout (attempt %d): %s", attempt, endpoint_url)
        if attempt < MAX_ATTEMPTS:
            raise Retry(defer=2 ** (attempt - 1)) from exc
        raise ExternalServiceError(
            f"Webhook delivery timed out: {exc}",
            detail={"endpoint_url": endpoint_url},
        ) from exc

    except httpx.RequestError as exc:
        error = f"Network error: {exc}"
        logger.warning("Webhook network error (attempt %d): %s", attempt, exc)
        if attempt < MAX_ATTEMPTS:
            raise Retry(defer=2 ** (attempt - 1)) from exc
        raise ExternalServiceError(
            f"Webhook delivery network error: {exc}",
            detail={"endpoint_url": endpoint_url},
        ) from exc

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
    """Persist a delivery log entry.

    Reuses the worker's ``ctx["db_session_factory"]`` when present —
    building + disposing an engine per delivery opens a pool per row.

    Args:
        endpoint_id: Webhook endpoint UUID string.
        event_type: Event type string.
        attempt: 1-based attempt number.
        status_code: Consumer HTTP status, or ``None`` when no response.
        success: Whether the delivery succeeded.
        error: Failure detail, or ``None`` on success.
        session_factory: Worker session factory; engine fallback when absent.
    """
    if session_factory is not None:
        try:
            async with session_factory() as session:
                session.add(WebhookDeliveryLog(
                    endpoint_id=uuid.UUID(endpoint_id),
                    event_type=event_type,
                    attempt=attempt,
                    status_code=status_code,
                    success=success,
                    error=error,
                ))
                await session.commit()
        except Exception:
            logger.exception("Failed to persist webhook delivery log")
        return
    _engine = init_db_engine(
        str(get_settings().DATABASE_URL),
        pool_size=2,
        max_overflow=2,
    )
    _session_factory = get_async_session(_engine)

    try:
        async with _session_factory() as session:
            session.add(WebhookDeliveryLog(
                endpoint_id=uuid.UUID(endpoint_id),
                event_type=event_type,
                attempt=attempt,
                status_code=status_code,
                success=success,
                error=error,
            ))
            await session.commit()
    except Exception:
        logger.exception("Failed to persist webhook delivery log")
    finally:
        await _engine.dispose()
