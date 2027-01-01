"""Unit tests for the admin org config router.

Tests ``/admin/platform-config`` read endpoints and the ``/defaults`` endpoint.
Writes go via ``PATCH /v1/me/config`` (covered elsewhere).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import (
    get_dashboard_user,
    get_user_id,
)
from dependencies.db import get_db
from routers.admin_platform_config import _get_config_service, router
from schemas.platform_config import (
    PlatformConfigBase,
)
from services.platform_config_service import PlatformConfigService

USER_ID = UUID("00000000-0000-0000-0000-000000000001")
USER_ID = UUID("00000000-0000-0000-0000-000000000002")


@pytest.fixture(autouse=True)
def _mock_org_admin_role(monkeypatch) -> None:
    """Grant the configuration permissions for every test in this file.

    GET is gated by ``require_permission("configuration:read")``; both JWT
    paths funnel into ``core.rbac.get_effective_permissions`` via
    ``dependencies.auth._check_permission``.  Patching the permission
    lookup keeps the JWT/db/redis dependency chain intact while mocking
    only the permission source of truth (role is label-only).
    """

    async def _fake_get_effective_permissions(redis, db, user_id) -> frozenset:
        return frozenset({"configuration:read", "configuration:write"})

    monkeypatch.setattr(
        "dependencies.auth.get_effective_permissions",
        _fake_get_effective_permissions,
    )


def _create_app() -> tuple[FastAPI, AsyncMock]:
    """Build a minimal FastAPI app with the admin org config router."""
    app = FastAPI()
    db_mock = AsyncMock(spec=AsyncSession)
    app.state.redis = AsyncMock()

    @app.middleware("http")
    async def _mock_auth(request, call_next):
        request.state.user_id = str(USER_ID)
        request.state.user_id = str(USER_ID)
        request.state.auth_type = "jwt"
        request.state.api_key_permissions = []
        response = await call_next(request)
        return response

    app.dependency_overrides[get_db] = lambda: db_mock
    app.dependency_overrides[get_user_id] = lambda: str(USER_ID)
    app.dependency_overrides[get_dashboard_user] = lambda: str(USER_ID)

    app.include_router(router)
    return app, db_mock


# ── GET /defaults ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_defaults_success() -> None:
    """GET /admin/platform-config/defaults returns 200 with defaults YAML."""
    app, _ = _create_app()
    transport = ASGITransport(app=app)

    fake_yaml_content = "llm_backend: openai_like\nllm_model: llama3\nllm_base_url: http://localhost:11434/v1\n"

    with (
        patch("routers.admin_platform_config.DEFAULTS_PATH") as mock_path,
        patch(
            "routers.admin_platform_config.yaml.safe_load",
            return_value={
                "llm_backend": "openai_like",
                "llm_model": "llama3",
                "llm_base_url": "http://localhost:11434/v1",
            },
        ),
    ):
        mock_path.is_file.return_value = True
        mock_path.open.return_value.__enter__.return_value = fake_yaml_content

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/platform-config/defaults")

    assert resp.status_code == 200
    body = resp.json()
    assert body["llm_backend"] == "openai_like"
    assert body["llm_model"] == "llama3"


@pytest.mark.asyncio
async def test_get_defaults_500_file_not_found() -> None:
    """GET /admin/platform-config/defaults returns 500 when YAML file is missing."""
    app, _ = _create_app()
    transport = ASGITransport(app=app)

    with patch("routers.admin_platform_config.DEFAULTS_PATH") as mock_path:
        mock_path.is_file.return_value = False

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/platform-config/defaults")

    assert resp.status_code == 500
    assert "not found" in resp.json()["detail"].lower()


# ── GET "" (stored config) ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_platform_config_success() -> None:
    """GET /admin/platform-config returns 200 with stored config."""
    app, _ = _create_app()
    transport = ASGITransport(app=app)

    mock_service = AsyncMock(spec=PlatformConfigService)
    mock_service.get_config.return_value = PlatformConfigBase(
        llm_backend="openai_like",
        llm_model="llama3",
        llm_base_url="http://localhost:11434/v1",
    )

    app.dependency_overrides[_get_config_service] = lambda: mock_service

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/admin/platform-config")

    assert resp.status_code == 200
    body = resp.json()
    assert body["stored"]["llm_backend"] == "openai_like"
    assert body["stored"]["llm_model"] == "llama3"
    mock_service.get_config.assert_awaited_once_with(USER_ID)


# ── 401 auth ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_401_unauthenticated() -> None:
    """GET /admin/platform-config returns 401 when unauthenticated."""
    app = FastAPI()
    # Set up app state so get_db and _get_config_service resolve successfully.
    # get_user_id will raise 401 naturally because no middleware sets user_id.
    app.state.db_session_factory = AsyncMock()
    app.state.redis = AsyncMock()
    app.include_router(router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/admin/platform-config")

    assert resp.status_code == 401


def _raise_401():
    from fastapi import HTTPException, status

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
