"""Prometheus metrics for the FastAPI application.

Exposes a set of standard RED (Rate, Errors, Duration) metrics suitable for
Grafana dashboarding.  Metrics are registered on a custom ``REGISTRY`` to
isolate application metrics from system/client metrics.

Usage:
    from middleware.metrics import METRICS_REGISTRY, http_requests_total

    # Increment in middleware or service code
    http_requests_total.labels(  # noqa: E501 - example
        method="GET", path="/v1/users", status="200", user_id="anonymous"
    ).inc()

To expose the metrics, mount ``routers/metrics.py`` at ``GET /metrics``.
"""

from __future__ import annotations

import logging

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

logger = logging.getLogger(__name__)

# ── Isolated registry — does not include default process/GC metrics ──────────
METRICS_REGISTRY = CollectorRegistry(auto_describe=False)

# ── HTTP RED metrics ─────────────────────────────────────────────────────────
# Rate: requests per second, broken down by method + path + status

http_requests_total = Counter(
    "openzync_http_requests_total",
    "Total HTTP requests processed.",
    labelnames=["method", "path", "status", "user_id"],
    registry=METRICS_REGISTRY,
)

# Errors: 5xx responses
http_errors_total = Counter(
    "openzync_http_errors_total",
    "Total HTTP 5xx errors.",
    labelnames=["method", "path", "user_id"],
    registry=METRICS_REGISTRY,
)

# Duration: request latency histogram (p50/p95/p99 buckets)
http_request_duration_seconds = Histogram(
    "openzync_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    labelnames=["method", "path", "user_id"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=METRICS_REGISTRY,
)

# In-flight requests (useful for saturation detection)
http_requests_in_progress = Gauge(
    "openzync_http_requests_in_progress",
    "HTTP requests currently being handled.",
    labelnames=["method"],
    registry=METRICS_REGISTRY,
)

# Request body size
http_request_size_bytes = Histogram(
    "openzync_http_request_size_bytes",
    "HTTP request body size in bytes.",
    labelnames=["method"],
    buckets=(64, 256, 1024, 4096, 16384, 65536, 262144, 1048576),
    registry=METRICS_REGISTRY,
)

# ── Application-level metrics (set by service layer) ─────────────────────────

context_latency_seconds = Histogram(
    "openzync_context_latency_seconds",
    "Context assembly latency. ``type`` distinguishes cold (miss) vs warm (hit).",
    labelnames=["type", "user_id"],  # "cold" | "warm" + org
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
    registry=METRICS_REGISTRY,
)

graph_search_latency_seconds = Histogram(
    "openzync_graph_search_latency_seconds",
    "Hybrid graph+vector+BM25 search latency in seconds.",
    labelnames=["user_id"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=METRICS_REGISTRY,
)

retrieval_leg_latency_seconds = Histogram(
    "openzync_retrieval_leg_latency_seconds",
    "Per-leg hybrid retrieval latency in seconds.",
    labelnames=["leg"],  # no user_id — cardinality bound
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=METRICS_REGISTRY,
)

reranker_latency_seconds = Histogram(
    "openzync_reranker_latency_seconds",
    "Cross-encoder re-ranker inference latency in seconds.",
    labelnames=["backend"],  # "sentence_transformers"
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=METRICS_REGISTRY,
)

facts_superseded_total = Counter(
    "openzync_facts_superseded_total",
    "Total active facts closed by supersession (valid_to set) because a "
    "conflicting newer fact replaced them.",
    registry=METRICS_REGISTRY,
)

facts_retracted_total = Counter(
    "openzync_facts_retracted_total",
    "Facts retracted via the manual retraction API.",
    registry=METRICS_REGISTRY,
)

facts_invalidated_total = Counter(
    "openzync_facts_invalidated_total",
    "Facts invalidated by LLM-driven contradiction detection.",
    registry=METRICS_REGISTRY,
)

idempotency_corrupt_entries_total = Counter(
    "openzync_idempotency_corrupt_entries_total",
    "Idempotency cache entries that failed JSON parsing (fail-closed 503).",
    registry=METRICS_REGISTRY,
)

webhook_emit_failures_total = Counter(
    "openzync_webhook_emit_failures_total",
    "Webhook emit fan-out failures (endpoint lookup or enqueue).",
    labelnames=["event_type"],
    registry=METRICS_REGISTRY,
)

webhook_decrypt_skips_total = Counter(
    "openzync_webhook_decrypt_skips_total",
    "Webhook endpoints skipped because the signing secret could not be "
    "decrypted (legacy_vault, legacy_plaintext, decrypt_failed).",
    labelnames=["reason"],
    registry=METRICS_REGISTRY,
)

# ── ASGI middleware ──────────────────────────────────────────────────────────


class MetricsMiddleware:
    """ASGI middleware that records RED metrics for every request.

    Must be placed outermost (registered last) so it wraps everything
    including the 404 handler for unknown routes.
    """

    def __init__(self, app: callable) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: callable, send: callable) -> None:
        """Record RED metrics for each HTTP request, labeled by user_id."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "UNKNOWN")
        path_template: str = scope.get("path", "/unknown")

        # Track in-flight requests
        http_requests_in_progress.labels(method=method).inc()

        # Capture response status
        status_code: int = 200

        async def _send_wrapper(message: dict) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 200)
            await send(message)

        import time

        start = time.monotonic()
        try:
            await self.app(scope, receive, _send_wrapper)
        except Exception:
            logger.error("metrics.record_failed", exc_info=True)
            status_code = 500
            raise
        finally:
            duration = time.monotonic() - start
            http_requests_in_progress.labels(method=method).dec()

            user_id = (scope.get("state") or {}).get("user_id") or "anonymous"
            user_id = str(user_id)
            status_group = f"{status_code // 100}xx"
            http_requests_total.labels(
                method=method, path=path_template, status=status_group, user_id=user_id
            ).inc()

            if status_code >= 500:
                http_errors_total.labels(
                    method=method, path=path_template, user_id=user_id
                ).inc()

            # Only record duration for non-WebSocket upgrades
            if scope.get("type") == "http":
                http_request_duration_seconds.labels(
                    method=method, path=path_template, user_id=user_id
                ).observe(duration)
