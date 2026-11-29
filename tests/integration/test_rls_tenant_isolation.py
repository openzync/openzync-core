"""Tenant isolation: org B cannot read org A's episodes/sessions/facts.

Real Postgres + Redis via testcontainers; real HTTP via ASGITransport.
Org A seeds a session + episodes + enrichment facts; org B attempts the
same project-scoped reads and must get 403/404 on every surface:

- GET /sessions/{id} (session detail)
- GET /sessions/{id}/messages (episodes)
- GET /sessions/{id}/facts (session facts)
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import AsyncClient

from tests.integration.conftest import asgi_transport, bootstrap_tenant

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _seed_org_a(
    isolated_app: Any, client_a: AsyncClient, project_id: UUID,
) -> tuple[str, str]:
    """Create a user + session, ingest 1 message; return (session_id, fact_hint)."""
    from tests.integration.conftest import superadmin_jwt

    transport = asgi_transport(isolated_app)
    async with AsyncClient(transport=transport, base_url="http://test") as cli:
        cli.headers["Authorization"] = (
            f"Bearer {await superadmin_jwt(isolated_app)}"
        )
        user_resp = await cli.post(
            "/v1/users", json={"external_id": "rls_iso_user"}
        )
        assert user_resp.status_code == 201, user_resp.text

    session_resp = await client_a.post(
        f"/v1/projects/{project_id}/sessions",
        json={"external_id": "rls_iso_session"},
    )
    assert session_resp.status_code == 201, session_resp.text
    session_id = session_resp.json()["id"]

    ingest = await client_a.post(
        f"/v1/projects/{project_id}/memory",
        data={"data": json.dumps({
            "session_id": "rls_iso_session",
            "messages": [{"role": "user", "content": "isolation probe"}],
        })},
    )
    assert ingest.status_code == 202, ingest.text
    return session_id, "rls_iso_session"


@pytest_asyncio.fixture(loop_scope="function")
async def org_b_client(isolated_app: Any) -> Any:
    """Second-tenant API-key client on the test's event loop.

    # note: explicit function loop scope — the repo default for bare
    # async fixtures is the session loop, whose requests would hit
    # function-scoped Redis connections ("attached to a different loop").
    """
    transport = asgi_transport(isolated_app)
    async with AsyncClient(transport=transport, base_url="http://test") as cli:
        tenant_b = await bootstrap_tenant(isolated_app, cli, "Org B Iso")
    transport2 = asgi_transport(isolated_app)
    client = AsyncClient(transport=transport2, base_url="http://test")
    client.headers["Authorization"] = f"Bearer {tenant_b['api_key']}"
    yield client, tenant_b
    await client.aclose()


class TestRlsTenantIsolation:
    """Cross-tenant reads on A's project rows are rejected."""

    @pytest.mark.asyncio
    async def test_b_cannot_read_a_session(
        self, isolated_app: Any, isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict, isolated_project_id: UUID,
        org_b_client: Any,
    ) -> None:
        """GET A's session as B → 404 (tenant-scoped lookup misses)."""
        session_id, _ = await _seed_org_a(
            isolated_app, isolated_auth_client, isolated_project_id
        )
        client_b, _ = org_b_client
        resp = await client_b.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}"
        )
        assert resp.status_code in (403, 404), (
            f"B must not read A's session: {resp.status_code} {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_b_cannot_read_a_episodes(
        self, isolated_app: Any, isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict, isolated_project_id: UUID,
        org_b_client: Any,
    ) -> None:
        """GET A's messages as B → 403/404."""
        session_id, _ = await _seed_org_a(
            isolated_app, isolated_auth_client, isolated_project_id
        )
        client_b, _ = org_b_client
        resp = await client_b.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages"
        )
        assert resp.status_code in (403, 404), (
            f"B must not read A's episodes: {resp.status_code} {resp.text}"
        )

    @pytest.mark.asyncio
    async def test_b_cannot_read_a_facts(
        self, isolated_app: Any, isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict, isolated_project_id: UUID,
        org_b_client: Any,
    ) -> None:
        """GET A's session facts as B → 403/404."""
        session_id, _ = await _seed_org_a(
            isolated_app, isolated_auth_client, isolated_project_id
        )
        client_b, _ = org_b_client
        resp = await client_b.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/facts"
        )
        assert resp.status_code in (403, 404), (
            f"B must not read A's facts: {resp.status_code} {resp.text}"
        )
