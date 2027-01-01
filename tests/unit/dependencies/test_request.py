"""Unit tests for dependencies/request.py — request-scoped helpers."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import Request

from core.exceptions import ValidationError

pytestmark = pytest.mark.unit


class TestGetProjectId:
    """get_project_id: extracts project_id from path params as UUID."""

    PROJECT_ID_STR = "00000000-0000-0000-0000-0000000000aa"

    @pytest.mark.asyncio
    async def test_returns_uuid_when_in_path(self) -> None:
        """project_id in path params → returns UUID."""
        from dependencies.request import get_project_id

        request = MagicMock(spec=Request)
        request.path_params = {"project_id": self.PROJECT_ID_STR}

        result = await get_project_id(request)
        assert isinstance(result, UUID)
        assert result == UUID(self.PROJECT_ID_STR)

    @pytest.mark.asyncio
    async def test_raises_validation_error_when_missing(self) -> None:
        """project_id absent from path → raises ValidationError."""
        from dependencies.request import get_project_id

        request = MagicMock(spec=Request)
        request.path_params = {}

        with pytest.raises(ValidationError, match="Project ID is required in path"):
            await get_project_id(request)

    @pytest.mark.asyncio
    async def test_raises_validation_error_when_empty(self) -> None:
        """project_id is empty string → raises ValidationError."""
        from dependencies.request import get_project_id

        request = MagicMock(spec=Request)
        request.path_params = {"project_id": ""}

        with pytest.raises(ValidationError, match="Project ID is required in path"):
            await get_project_id(request)

    @pytest.mark.asyncio
    async def test_raises_validation_error_on_invalid_uuid(self) -> None:
        """project_id is not a valid UUID → raises ValidationError."""
        from dependencies.request import get_project_id

        request = MagicMock(spec=Request)
        request.path_params = {"project_id": "not-a-uuid"}

        with pytest.raises(ValidationError, match="Project ID must be a valid UUID"):
            await get_project_id(request)
