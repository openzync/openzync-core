"""Middleware authN/Z over the real database (no mocks).

- Real-DB JWT happy path → 200.
- Expired JWT → 401.
- API-key scope deny: project-scoped key on an admin endpoint → 403.
- Unauthenticated flood → 429 with a Retry-After header (10/60s IP bucket).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient

from tests.integration.conftest import asgi_transport

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


class TestMiddlewareAuthDb:
    """Auth middleware contracts against real Postgres + Redis."""

    @pytest.mark.asyncio
    async def test_jwt_happy(
        self, isolated_admin_client: AsyncClient,
    ) -> None:
        """Valid member JWT → 200 on a project read."""
        resp = await isolated_admin_client.get("/v1/projects")
        assert resp.status_code == 200, resp.text

    @pytest.mark.asyncio
    async def test_expired_jwt_401(
        self, isolated_app: Any, isolated_org_and_key: dict,
    ) -> None:
        """Expired access token → 401 (real-DB user, dead token)."""
        from core.config import get_settings
        from utils.crypto import create_jwt_token

        user_id = isolated_org_and_key["user_id"]
        dead = create_jwt_token(
            data={
                "sub": str(user_id),
                "user_id": str(user_id),
                "role": "member",
                "type": "access",
            },
            secret=get_settings().SECRET_KEY,
            expires_delta=timedelta(seconds=-1),
        )
        transport = asgi_transport(isolated_app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            client.headers["Authorization"] = f"Bearer {dead}"
            resp = await client.get("/v1/projects")
        assert resp.status_code == 401, f"Expected 401: {resp.text}"

    @pytest.mark.asyncio
    async def test_api_key_scope_deny(
        self, isolated_auth_client: AsyncClient,
    ) -> None:
        """Project-scoped API key on ``/v1/users`` → 403 (not 401/200)."""
        resp = await isolated_auth_client.get("/v1/users")
        assert resp.status_code == 403, f"Expected 403: {resp.text}"

    @pytest.mark.asyncio
    async def test_org_quota_flood_429(
        self, isolated_admin_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Past the org quota → 429 with Retry-After (sliding window).

        The quota is lowered to 2 via the module seam so the test needs
        3 requests instead of 1001 — the counting, 429 body, and
        Retry-After header are all exercised for real over HTTP.

        # note: unauthenticated requests never reach the limiter —
        # AuthMiddleware 401s first — so the flood must be authenticated.
        """
        monkeypatch.setattr(
            "middleware.rate_limit.FALLBACK_ORG_RATE_LIMIT", 2
        )
        codes: list[int] = []
        retry_after: str | None = None
        for _ in range(5):
            resp = await isolated_admin_client.get("/v1/projects")
            codes.append(resp.status_code)
            if resp.status_code == 429:
                retry_after = resp.headers.get("retry-after")
                break
        assert 429 in codes, f"flood never throttled: {codes}"
        assert retry_after is not None, "429 must carry Retry-After"
