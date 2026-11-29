"""Integration tests for the Observation query endpoint (read-only).

Endpoints under test:

    GET /v1/projects/{project_id}/observations — list with optional filters

The org selects ``graph_backend="falkordb"`` via a platform-config
override (same seam as ``test_graph_queries.py``); the system FalkorDB
client is built from the session testcontainer URL. On a fresh graph
there are no observations, so the list is empty — these tests pin the
200 shape and the 422 filter contract end to end.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient


@pytest.fixture(autouse=True)
async def _graph_backend_env(isolated_app: Any, falkordb_url: str) -> Any:
    """Wire the graph backend dispatcher + system FalkorDB client."""
    from core.graph_backend import init_dispatcher
    from dependencies.platform_config import get_platform_config
    from falkordb.asyncio import FalkorDB
    from redis.asyncio import BlockingConnectionPool
    from schemas.platform_config import PlatformConfigBase

    isolated_app.state.graph_backend_dispatcher = init_dispatcher()
    pool = BlockingConnectionPool.from_url(
        falkordb_url, max_connections=5, decode_responses=True
    )
    client = FalkorDB(connection_pool=pool)
    isolated_app.state.falkordb_client = client
    isolated_app.dependency_overrides[get_platform_config] = lambda: PlatformConfigBase(
        graph_backend="falkordb"
    )
    yield
    await client.connection.aclose()


class TestObservationsEndpoint:
    """Tests for ``GET /v1/projects/{project_id}/observations``."""

    @pytest.mark.asyncio
    async def test_list_returns_200_empty(
        self,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """GET /observations → 200 with empty items on a fresh graph."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/observations",
        )
        assert resp.status_code == 200, (
            f"Expected 200, got {resp.status_code}: {resp.text}"
        )
        body = resp.json()
        assert "data" in body
        assert body["data"] == []

    @pytest.mark.asyncio
    async def test_list_bad_sort_returns_422(
        self,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """GET /observations?sort_by=bogus → 422 (sort whitelist)."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/observations",
            params={"sort_by": "bogus"},
        )
        assert resp.status_code == 422, (
            f"Expected 422, got {resp.status_code}: {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_unknown_project_returns_404(
        self,
        isolated_auth_client: AsyncClient,
    ) -> None:
        """GET /observations for a foreign project → 403/404."""
        resp = await isolated_auth_client.get(
            "/v1/projects/00000000-0000-0000-0000-000000000000/observations",
        )
        assert resp.status_code in (403, 404), (
            f"Expected 403/404, got {resp.status_code}: {resp.text}"
        )
