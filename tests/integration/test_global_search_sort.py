"""Integration tests for global search sort modes.

Endpoint under test:

    GET /v1/search?q=...&sort=relevance|recent — cross-resource search

Covers the ``sort`` contract: default ``relevance`` ordering and the
``recent`` (``created_at`` DESC) ordering, both HTTP 200.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration


class TestGlobalSearchSort:
    """Sort-mode contract for ``GET /v1/search``."""

    async def _seed_project(
        self, client: AsyncClient, name: str,
    ) -> None:
        resp = await client.post("/v1/projects", json={"name": name})
        assert resp.status_code == 201, f"seed failed: {resp.text}"

    @pytest.mark.asyncio
    async def test_search_relevance_returns_200(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """GET /v1/search?q=... (default relevance) → 200 with query echo."""
        name = f"relevance-{uuid4().hex[:8]}"
        await self._seed_project(isolated_admin_client, name)

        resp = await isolated_admin_client.get(
            "/v1/search", params={"q": name}
        )
        assert resp.status_code == 200, f"Expected 200: {resp.text}"
        body = resp.json()
        assert body["query"] == name
        assert "results" in body
        assert any(
            r.get("label") == name or name in str(r) for r in body["results"]
        ), f"seeded project missing: {body['results']}"

    @pytest.mark.asyncio
    async def test_search_recent_returns_200(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """GET /v1/search?q=...&sort=recent → 200, newest first."""
        older = f"sortprobe-a-{uuid4().hex[:8]}"
        newer = f"sortprobe-b-{uuid4().hex[:8]}"
        await self._seed_project(isolated_admin_client, older)
        await self._seed_project(isolated_admin_client, newer)

        resp = await isolated_admin_client.get(
            "/v1/search",
            params={"q": "sortprobe-", "sort": "recent", "limit": 50},
        )
        assert resp.status_code == 200, f"Expected 200: {resp.text}"
        body = resp.json()
        assert body["query"] == "sortprobe-"
        assert "results" in body
        labels = [r.get("label") for r in body["results"]]
        assert newer in labels and older in labels
        assert labels.index(newer) < labels.index(older), (
            f"recent sort must put newer first: {labels}"
        )
