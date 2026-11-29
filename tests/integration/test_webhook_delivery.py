"""Integration tests for webhook delivery against the real database.

Covers the worker delivery path (``services.worker.tasks.deliver_webhook``):

    1. ``_log_delivery`` persists a success row for a real endpoint.
    2. A blocked (SSRF) URL is logged as failed without any retry.

Real Postgres via testcontainers; no new containers. DB writes are
visible through the isolated app's session factory; per-test table
truncation (``isolated_app`` → ``db_session``) keeps tests isolated.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def _create_endpoint(
    client: AsyncClient, name: str, url: str = "https://example.com/hook",
) -> str:
    resp = await client.post(
        "/v1/admin/webhooks", json={"name": name, "url": url, "events": []}
    )
    assert resp.status_code == 201, f"endpoint setup failed: {resp.text}"
    return str(resp.json()["id"])


async def _delivery_rows(factory: Any, endpoint_id: str) -> list[Any]:
    from core.rls import rls_bypass
    from models.webhook import WebhookDeliveryLog

    async with factory() as db:
        async with rls_bypass(db):
            result = await db.execute(
                select(WebhookDeliveryLog).where(
                    WebhookDeliveryLog.endpoint_id == UUID(endpoint_id)
                )
            )
            return list(result.scalars().all())


class TestWebhookDeliveryDb:
    """Delivery logging against real Postgres."""

    @pytest.mark.asyncio
    async def test_log_delivery_persists_success_row(
        self, isolated_app: Any, isolated_admin_client: AsyncClient,
    ) -> None:
        """``_log_delivery`` writes a success row for a real endpoint."""
        from services.worker.tasks.deliver_webhook import _log_delivery

        endpoint_id = await _create_endpoint(
            isolated_admin_client, "delivery-log"
        )
        await _log_delivery(
            endpoint_id=endpoint_id,
            event_type="session.created",
            attempt=1,
            status_code=200,
            success=True,
            error=None,
            session_factory=isolated_app.state.db_session_factory,
        )

        rows = await _delivery_rows(
            isolated_app.state.db_session_factory, endpoint_id
        )
        assert len(rows) == 1
        assert rows[0].success is True
        assert rows[0].status_code == 200
        assert rows[0].attempt == 1

    @pytest.mark.asyncio
    async def test_blocked_url_logged_failed_without_retry(
        self, isolated_app: Any, isolated_admin_client: AsyncClient,
    ) -> None:
        """SSRF-blocked target → failed row, returns normally (no retry)."""
        from services.worker.tasks.deliver_webhook import deliver_webhook

        endpoint_id = await _create_endpoint(
            isolated_admin_client, "blocked-target"
        )
        # Returns None — a blocked target never raises Retry.
        await deliver_webhook(
            {"job_try": 1,
             "db_session_factory": isolated_app.state.db_session_factory},
            endpoint_id=endpoint_id,
            endpoint_url="http://169.254.169.254/hook",
            body="{}",
            event_type="session.created",
            signature="sig",
        )

        rows = await _delivery_rows(
            isolated_app.state.db_session_factory, endpoint_id
        )
        assert len(rows) == 1
        assert rows[0].success is False
        assert rows[0].status_code is None
        assert "Blocked" in (rows[0].error or "")
