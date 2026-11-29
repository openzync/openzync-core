"""Integration tests for the admin metrics surface without Prometheus.

Endpoints under test:

    GET /metrics/targets — 502 when Prometheus is unreachable (documented).
    GET /metrics/summary — 200 ``degraded`` (DB counts still served).

No Prometheus runs in the test environment, so these pin the
fail-soft contract end to end.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration


class TestMetricsWithoutPrometheus:
    """Fail-soft metrics contract with no Prometheus backend."""

    @pytest.mark.asyncio
    async def test_targets_502_no_prometheus(
        self, isolated_superadmin_client: AsyncClient,
    ) -> None:
        """GET /metrics/targets → 502 (Prometheus unreachable, documented)."""
        resp = await isolated_superadmin_client.get("/metrics/targets")
        assert resp.status_code == 502, f"Expected 502: {resp.text}"

    @pytest.mark.asyncio
    async def test_summary_200_degraded(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """GET /metrics/summary → 200 ``degraded`` (DB counts still served)."""
        resp = await isolated_admin_client.get("/metrics/summary")
        assert resp.status_code == 200, f"Expected 200: {resp.text}"
        body = resp.json()
        assert body["status"] == "degraded"
