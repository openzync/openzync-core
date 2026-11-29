"""Integration tests for project API endpoints — auth enforcement.

Tests depend on testcontainers (PostgreSQL + Redis) bootstrapped in
``conftest.py`` and run against a real FastAPI test client.

Project CRUD logic is fully covered by:
- ``tests/unit/test_project_service.py`` (23 unit tests, mocked repo)
- ``tests/integration/test_project_repository.py`` (21 repo integration tests)

These API tests focus on auth enforcement, which works with the existing
``async_client`` fixture (no auth header).

Full CRUD API tests via JWT auth are deferred — the testcontainers Redis
event-loop incompatibility with per-test ``AsyncClient`` instances makes
them unreliable in this environment.
"""

from __future__ import annotations

import json
from uuid import UUID

import pytest
from httpx import AsyncClient

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
]


class TestProjectAuthEnforcement:
    """Verify auth is enforced at the API layer."""

    async def test_list_requires_auth(self, async_client: AsyncClient) -> None:
        """GET /v1/projects returns 401 without auth."""
        resp = await async_client.get("/v1/projects")
        assert resp.status_code == 401

    async def test_create_requires_auth(self, async_client: AsyncClient) -> None:
        """POST /v1/projects returns 401 without auth."""
        resp = await async_client.post(
            "/v1/projects", json={"name": "Not Allowed"}
        )
        assert resp.status_code == 401

    async def test_get_requires_auth(self, async_client: AsyncClient) -> None:
        """GET /v1/projects/{id} returns 401 without auth."""
        resp = await async_client.get(
            "/v1/projects/00000000-0000-0000-0000-000000000001"
        )
        assert resp.status_code == 401

    async def test_member_list_requires_auth(
        self, async_client: AsyncClient
    ) -> None:
        """GET /v1/projects/{id}/members returns 401 without auth."""
        resp = await async_client.get(
            "/v1/projects/00000000-0000-0000-0000-000000000001/members"
        )
        assert resp.status_code == 401


class TestProjectMemoryWipe:
    """Memory wipe via the project API (isolated tenant, real DB)."""

    @staticmethod
    async def _ingest(
        client: AsyncClient, project_id: UUID, session_external_id: str,
    ) -> None:
        session_resp = await client.post(
            f"/v1/projects/{project_id}/sessions",
            json={"external_id": session_external_id},
        )
        assert session_resp.status_code == 201, session_resp.text
        ingest_resp = await client.post(
            f"/v1/projects/{project_id}/memory",
            data={"data": json.dumps({
                "session_id": session_external_id,
                "messages": [{"role": "user", "content": "wipe me"}],
            })},
        )
        assert ingest_resp.status_code == 202, ingest_resp.text

    async def test_wipe_happy_returns_204(
        self,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """DELETE memory with matching confirm → 204, messages gone."""
        await self._ingest(
            isolated_auth_client, isolated_project_id, "wipe_happy_session"
        )
        resp = await isolated_auth_client.request(
            "DELETE",
            f"/v1/projects/{isolated_project_id}/memory",
            json={"confirm": str(isolated_project_id)},
        )
        assert resp.status_code == 204, f"Expected 204: {resp.text}"

        sessions = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions"
            "?search=wipe_happy_session"
        )
        assert sessions.status_code == 200
        matches = [
            s for s in sessions.json()["data"]
            if s["external_id"] == "wipe_happy_session"
        ]
        assert matches, "session must survive the wipe"
        msgs = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{matches[0]['id']}"
            "/messages"
        )
        assert msgs.status_code == 200
        assert msgs.json()["data"] == []

    async def test_wipe_zero_rows_returns_204(
        self,
        isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """DELETE memory with no episodes → 204 (zero-row path commits clean)."""
        resp = await isolated_auth_client.request(
            "DELETE",
            f"/v1/projects/{isolated_project_id}/memory",
            json={"confirm": str(isolated_project_id)},
        )
        assert resp.status_code == 204, f"Expected 204: {resp.text}"
        assert "X-Wipe-Failed" not in resp.headers
