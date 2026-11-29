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
from typing import Any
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


class TestProjectMembers:
    """Member invite → approve / reject lifecycle (isolated tenant)."""

    async def _create_user_with_email(
        self, client: AsyncClient, email: str,
    ) -> None:
        import uuid as uuid_lib

        resp = await client.post(
            "/v1/users",
            json={
                "external_id": f"member-{uuid_lib.uuid4().hex[:8]}",
                "email": email,
            },
        )
        assert resp.status_code == 201, f"user creation failed: {resp.text}"

    async def _invite(
        self, client: AsyncClient, project_id: UUID, email: str,
    ) -> dict:
        resp = await client.post(
            f"/v1/projects/{project_id}/members", json={"email": email}
        )
        assert resp.status_code == 201, f"invite failed: {resp.text}"
        body = resp.json()
        assert body["status"] == "pending"
        return body

    async def test_add_list_approve(
        self,
        isolated_admin_client: AsyncClient,
        isolated_superadmin_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Invite → listed as pending → approved → active."""
        import uuid as uuid_lib

        email = f"invitee-{uuid_lib.uuid4().hex[:8]}@example.com"
        await self._create_user_with_email(
            isolated_superadmin_client, email
        )
        invited = await self._invite(
            isolated_admin_client, isolated_project_id, email
        )
        member_id = invited["user_id"]

        listed = await isolated_admin_client.get(
            f"/v1/projects/{isolated_project_id}/members"
        )
        assert listed.status_code == 200, listed.text
        assert any(
            m["user_id"] == member_id and m["status"] == "pending"
            for m in listed.json()
        )

        approved = await isolated_superadmin_client.post(
            f"/v1/projects/{isolated_project_id}/members/approve",
            json={"user_id": member_id},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "active"

    async def test_duplicate_invite_returns_409(
        self,
        isolated_admin_client: AsyncClient,
        isolated_superadmin_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Inviting the same email twice → 409."""
        import uuid as uuid_lib

        email = f"dup-{uuid_lib.uuid4().hex[:8]}@example.com"
        await self._create_user_with_email(
            isolated_superadmin_client, email
        )
        await self._invite(isolated_admin_client, isolated_project_id, email)
        resp = await isolated_admin_client.post(
            f"/v1/projects/{isolated_project_id}/members", json={"email": email}
        )
        assert resp.status_code == 409, f"Expected 409: {resp.text}"

    async def test_reject_removes_invite(
        self,
        isolated_admin_client: AsyncClient,
        isolated_superadmin_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Invite → reject → no longer listed."""
        import uuid as uuid_lib

        email = f"reject-{uuid_lib.uuid4().hex[:8]}@example.com"
        await self._create_user_with_email(
            isolated_superadmin_client, email
        )
        invited = await self._invite(
            isolated_admin_client, isolated_project_id, email
        )
        member_id = invited["user_id"]

        rejected = await isolated_superadmin_client.post(
            f"/v1/projects/{isolated_project_id}/members/reject",
            json={"user_id": member_id},
        )
        assert rejected.status_code in (200, 204), rejected.text

        listed = await isolated_admin_client.get(
            f"/v1/projects/{isolated_project_id}/members"
        )
        assert listed.status_code == 200, listed.text
        assert all(m["user_id"] != member_id for m in listed.json())


class TestProjectApiKeys:
    """Project API-key create / list / delete (JWT-only, owner-gated)."""

    async def test_create_list_delete(
        self,
        isolated_app: Any,
        isolated_admin_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Create → listed (secret hidden) → revoked → 204 + key 401s."""
        from tests.integration.conftest import asgi_transport

        created = await isolated_admin_client.post(
            f"/v1/projects/{isolated_project_id}/api-keys",
            json={"name": "ci-key", "permissions": ["project:read"]},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["permissions"] == ["project:read"]
        assert body["raw_key"], "raw secret shown exactly once"
        key_id = body["id"]

        listed = await isolated_admin_client.get(
            f"/v1/projects/{isolated_project_id}/api-keys"
        )
        assert listed.status_code == 200, listed.text
        items = listed.json()["data"]
        match = [k for k in items if k["id"] == key_id]
        assert match, f"key missing from list: {items}"
        assert not match[0].get("raw_key"), "secret shown exactly once"

        revoked = await isolated_admin_client.delete(
            f"/v1/projects/{isolated_project_id}/api-keys/{key_id}"
        )
        assert revoked.status_code == 204, revoked.text

        transport = asgi_transport(isolated_app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            client.headers["Authorization"] = f"Bearer {body['raw_key']}"
            probe = await client.get(
                f"/v1/projects/{isolated_project_id}/sessions"
            )
        assert probe.status_code == 401, f"revoked key must 401: {probe.text}"

    async def test_create_unknown_permission_returns_422(
        self,
        isolated_admin_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Unknown permission string → 422 (allowlist enforced)."""
        resp = await isolated_admin_client.post(
            f"/v1/projects/{isolated_project_id}/api-keys",
            json={"name": "bad-key", "permissions": ["nope:ever"]},
        )
        assert resp.status_code == 422, f"Expected 422: {resp.text}"
