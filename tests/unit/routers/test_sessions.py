"""Unit tests for session router guard clauses.

Validates that the request parameter extractors
(:func:`dependencies.request.get_current_user_id` and
:func:`dependencies.request.get_project_id`) raise the correct domain
exceptions when ``request.state.user_id`` is missing or
``request.path_params["project_id"]`` is absent, rather than letting
``UUID(None)`` / ``KeyError`` produce an unhandled 500.
"""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import UUID

import pytest
from starlette.requests import Request

from core.exceptions import AuthenticationError, ValidationError
from dependencies.request import get_current_user_id, get_project_id


class TestOrgIdGuard:
    """``get_current_user_id`` raises ``AuthenticationError`` when user context is missing."""

    @pytest.mark.unit
    async def test_missing_user_id_raises(self) -> None:
        """When ``request.state.user_id`` is ``None``, raise ``AuthenticationError``."""
        request = MagicMock(spec=Request)
        request.state.user_id = None

        with pytest.raises(
            AuthenticationError,
            match="User context not set",
        ):
            await get_current_user_id(request)

    @pytest.mark.unit
    async def test_missing_user_id_attr_raises(self) -> None:
        """When ``request.state`` has no ``user_id`` attribute, raise ``AuthenticationError``."""
        request = MagicMock(spec=Request)
        # Use a spec that doesn't have user_id on state
        del request.state.user_id

        with pytest.raises(
            AuthenticationError,
            match="User context not set",
        ):
            await get_current_user_id(request)

    @pytest.mark.unit
    async def test_valid_user_id_returns_uuid(self) -> None:
        """A valid user_id string is returned as a UUID."""
        request = MagicMock(spec=Request)
        request.state.user_id = "550e8400-e29b-41d4-a716-446655440000"

        result = await get_current_user_id(request)
        assert result == UUID("550e8400-e29b-41d4-a716-446655440000")


class TestProjectIdGuard:
    """``get_project_id`` raises ``ValidationError`` when project_id is missing."""

    @pytest.mark.unit
    async def test_missing_project_id_raises(self) -> None:
        """When ``project_id`` is missing from path params, raise ``ValidationError``."""
        request = MagicMock(spec=Request)
        request.path_params = {}

        with pytest.raises(
            ValidationError,
            match="Project ID is required in path",
        ):
            await get_project_id(request)

    @pytest.mark.unit
    async def test_empty_project_id_raises(self) -> None:
        """When ``project_id`` is empty string, raise ``ValidationError``."""
        request = MagicMock(spec=Request)
        request.path_params = {"project_id": ""}

        with pytest.raises(
            ValidationError,
            match="Project ID is required in path",
        ):
            await get_project_id(request)

    @pytest.mark.unit
    async def test_invalid_project_id_raises_value_error(self) -> None:
        """When ``project_id`` is not a valid UUID, let ``ValueError`` propagate.

        The router receives the dependency injection error as a 422; the raw
        ``ValueError`` from ``UUID()`` is acceptable here since Pydantic-style
        validation at the dependency layer is an explicit FastAPI pattern.
        """
        request = MagicMock(spec=Request)
        request.path_params = {"project_id": "not-a-uuid"}

        with pytest.raises(ValueError, match="badly formed hexadecimal UUID"):
            await get_project_id(request)

    @pytest.mark.unit
    async def test_valid_project_id_returns_uuid(self) -> None:
        """A valid project_id string is returned as a UUID."""
        request = MagicMock(spec=Request)
        request.path_params = {"project_id": "550e8400-e29b-41d4-a716-446655440000"}

        result = await get_project_id(request)
        assert result == UUID("550e8400-e29b-41d4-a716-446655440000")


class TestDeleteSessionResponse:
    """``delete_session`` must return a ``Response`` with empty body and 204.

    Returning ``None`` with ``status_code=204`` causes FastAPI to wrap it in
    ``JSONResponse(None)`` → ``body=b'null'`` (4 bytes).  Since
    ``Content-Length`` is skipped for 204 by Starlette, uvicorn expects 0
    bytes but gets 4 → ``RuntimeError``.

    The fix is to return ``Response(status_code=204)`` directly, which
    produces ``body=b""`` — matching uvicorn's expectation.
    """

    @pytest.mark.unit
    async def test_delete_session_returns_empty_response(self) -> None:
        """Verify delete_session returns Response with empty body and no Content-Length."""
        from unittest.mock import AsyncMock
        from uuid import UUID

        from starlette.responses import Response

        from routers.sessions import delete_session

        session_id = UUID("00000000-0000-0000-0000-000000000003")
        service = AsyncMock()
        user_id = UUID("00000000-0000-0000-0000-000000000001")
        project_id = UUID("00000000-0000-0000-0000-000000000002")

        result = await delete_session(
            session_id=session_id,
            service=service,
            _=None,
            user_id=str(user_id),
            project_id=project_id,
        )

        assert isinstance(result, Response), "Must return a Response object"
        assert result.status_code == 204
        assert result.body == b"", f"Body must be empty, got {result.body!r}"
        # Content-Length must NOT be set for 204 — Starlette skips it.
        assert dict(result.headers).get("content-length") is None, (
            "Content-Length must NOT be set for 204 responses"
        )
