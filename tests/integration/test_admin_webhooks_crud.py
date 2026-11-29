"""Integration tests for admin webhook endpoint CRUD.

Endpoints under test (all under ``/v1/admin/webhooks``):

    POST   /v1/admin/webhooks        — Create endpoint (HTTPS-only, SSRF-guarded)
    GET    /v1/admin/webhooks        — List endpoints
    GET    /v1/admin/webhooks/{id}   — Get single endpoint
    PATCH  /v1/admin/webhooks/{id}   — Update endpoint
    DELETE /v1/admin/webhooks/{id}   — Delete endpoint

Auth: member JWT (``isolated_admin_client``) — good for
``configuration:*`` permission gates.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration


class TestAdminWebhooksCrud:
    """CRUD lifecycle for webhook endpoints with URL safety validation."""

    @pytest.mark.asyncio
    async def test_create_https_returns_201(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """POST https URL → 201 with id, name, url, and one-time secret."""
        resp = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={
                "name": "Prod Slack",
                "url": "https://example.com/hooks/openzync",
                "events": [],
            },
        )
        assert resp.status_code == 201, f"Expected 201: {resp.text}"
        body = resp.json()
        UUID(body["id"])
        assert body["name"] == "Prod Slack"
        assert body["url"] == "https://example.com/hooks/openzync"
        assert body["secret"], "one-time signing secret must be returned"

    @pytest.mark.asyncio
    async def test_create_http_returns_422(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """POST plain-http URL → 422 (cleartext rejected)."""
        resp = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Insecure", "url": "http://example.com/hook"},
        )
        assert resp.status_code == 422, f"Expected 422: {resp.text}"

    @pytest.mark.asyncio
    async def test_create_link_local_returns_422(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """POST link-local URL → 422 (SSRF guard)."""
        resp = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Metadata", "url": "https://169.254.169.254/hook"},
        )
        assert resp.status_code == 422, f"Expected 422: {resp.text}"

    @pytest.mark.asyncio
    async def test_patch_http_url_returns_422(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """PATCH url to http → 422 (same SSRF guard as create)."""
        created = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Patch Me", "url": "https://example.com/hook"},
        )
        assert created.status_code == 201, created.text
        endpoint_id = created.json()["id"]

        resp = await isolated_admin_client.patch(
            f"/v1/admin/webhooks/{endpoint_id}",
            json={"url": "http://example.com/downgrade"},
        )
        assert resp.status_code == 422, f"Expected 422: {resp.text}"

    @pytest.mark.asyncio
    async def test_patch_rename_returns_200(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """PATCH name → 200 with the updated endpoint."""
        created = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Old Name", "url": "https://example.com/hook"},
        )
        assert created.status_code == 201, created.text
        endpoint_id = created.json()["id"]

        resp = await isolated_admin_client.patch(
            f"/v1/admin/webhooks/{endpoint_id}",
            json={"name": "New Name"},
        )
        assert resp.status_code == 200, f"Expected 200: {resp.text}"
        assert resp.json()["data"]["name"] == "New Name"

    @pytest.mark.asyncio
    async def test_list_returns_200(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """GET list → 200 containing the created endpoint (secret never shown)."""
        created = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Listed", "url": "https://example.com/hook"},
        )
        assert created.status_code == 201, created.text
        endpoint_id = created.json()["id"]

        resp = await isolated_admin_client.get("/v1/admin/webhooks")
        assert resp.status_code == 200, f"Expected 200: {resp.text}"
        items = resp.json()["data"]
        match = [e for e in items if e["id"] == endpoint_id]
        assert match, f"created endpoint missing from list: {items}"
        assert "secret" not in match[0]
        assert "signing_secret" not in match[0]

    @pytest.mark.asyncio
    async def test_delete_returns_204(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """DELETE → 204, subsequent GET → 404."""
        created = await isolated_admin_client.post(
            "/v1/admin/webhooks",
            json={"name": "Doomed", "url": "https://example.com/hook"},
        )
        assert created.status_code == 201, created.text
        endpoint_id = created.json()["id"]

        resp = await isolated_admin_client.delete(
            f"/v1/admin/webhooks/{endpoint_id}"
        )
        assert resp.status_code == 204, f"Expected 204: {resp.text}"

        gone = await isolated_admin_client.get(
            f"/v1/admin/webhooks/{endpoint_id}"
        )
        assert gone.status_code == 404, f"Expected 404: {gone.text}"
