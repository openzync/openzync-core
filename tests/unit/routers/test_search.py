"""Unit tests for the /v1/projects/{project_id}/search router — HTTP adapter layer.

Tests the hybrid search endpoint with mocked dependencies, including
the graph_backend_dispatcher on app.state.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
USER_ID = UUID("00000000-0000-0000-0000-000000000002")
PROJECT_ID = UUID("00000000-0000-0000-0000-000000000003")


@pytest.fixture(autouse=True)
def _stub_permission_gate() -> None:
    """Stub the permission gate for every test in this file.

    The router gates with ``require_permission("project:read")`` — a
    closure created at router import time that cannot be keyed in
    ``dependency_overrides``.  Patching ``dependencies.auth._check_permission``
    (the shared decision function) stubs the gate while keeping the
    ``require_user_id`` chain intact.  The real gate matrix is covered by
    ``test_admin_gate_matrix.py``.
    """
    with patch("dependencies.auth._check_permission", new=AsyncMock()):
        yield


class TestSearchRouter:
    """Full HTTP-adapter tests for the search router."""

    @pytest.fixture(autouse=True)
    def _setup_app(self) -> None:
        """Set up the FastAPI app with all dependency overrides."""
        from dependencies.db import get_db
        from dependencies.platform_config import get_platform_config
        from dependencies.project_auth import require_project_membership
        from routers.search import router
        from schemas.platform_config import PlatformConfigBase

        # Mock graph_backend_dispatcher
        self.dispatcher_mock = MagicMock()
        self.dispatcher_mock.create_all_backends.return_value = []

        self.db_mock = AsyncMock()
        self.org_config_mock = PlatformConfigBase(graph_backend=None)

        self.app = FastAPI()
        self.app.include_router(router)

        # Set up app.state before it's used
        self.app.state.graph_backend_dispatcher = self.dispatcher_mock
        self.app.state.falkordb_client = MagicMock()
        # Lifespan provides the session factory; the router passes it to HybridRetriever
        self.app.state.db_session_factory = MagicMock()

        self.app.dependency_overrides[get_db] = lambda: self.db_mock
        self.app.dependency_overrides[require_project_membership] = lambda: None
        self.app.dependency_overrides[get_platform_config] = lambda: (
            self.org_config_mock
        )

        @self.app.middleware("http")
        async def _mock_auth(request: Request, call_next):
            request.state.user_id = str(ORG_ID)
            request.state.user_id = str(USER_ID)
            request.state.auth_type = "jwt"
            response = await call_next(request)
            return response

    @patch("routers.search.HybridRetriever")
    async def test_search_success(self, mock_hybrid: MagicMock) -> None:
        """GET /v1/projects/{project_id}/search?q=... → 200 with results."""
        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "test query"},
            )

        # The hybrid retriever will run with no backends and no real DB,
        # so the search will return empty results. That's fine — the
        # endpoint itself reaches 200 and returns the expected shape.
        assert response.status_code == 200
        data = response.json()
        assert "query" in data
        assert "results" in data
        assert "total" in data
        assert data["query"] == "test query"
        assert isinstance(data["results"], list)

    async def test_search_422_empty_query(self) -> None:
        """GET /v1/projects/{project_id}/search without query → 422."""
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
            )

        assert response.status_code == 422

    async def test_search_422_query_too_long(self) -> None:
        """GET /v1/projects/{project_id}/search with query > 2000 chars → 422."""
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "x" * 2001},
            )

        assert response.status_code == 422

    @patch("routers.search.HybridRetriever")
    async def test_search_with_type_filter(self, mock_hybrid: MagicMock) -> None:
        """GET .../search with types parameter → 200."""
        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "test", "types": "episodes,facts"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["query"] == "test"

    @patch("routers.search.HybridRetriever")
    async def test_search_with_limit(self, mock_hybrid: MagicMock) -> None:
        """GET .../search with limit → 200."""
        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "test", "limit": 5},
            )

        assert response.status_code == 200

    async def test_search_422_invalid_limit(self) -> None:
        """GET .../search with limit out of range → 422."""
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "test", "limit": 999},
            )

        assert response.status_code == 422

    @patch("routers.search.HybridRetriever")
    async def test_search_includes_path_params(self, mock_hybrid: MagicMock) -> None:
        """Verify that path_params['project_id'] is available in the request handler."""
        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "verify"},
            )

        assert response.status_code == 200
        # The route reads request.path_params["project_id"] — if it fails
        # we'd get a 500. 200 confirms it works.

    @patch("routers.search.HybridRetriever")
    async def test_reranker_none_when_backend_unset(
        self, mock_hybrid: MagicMock
    ) -> None:
        """Backend unset → HybridRetriever constructed with ``reranker=None``."""
        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                f"/v1/projects/{PROJECT_ID}/search",
                params={"query": "test"},
            )

        assert response.status_code == 200
        assert mock_hybrid.call_args.kwargs["reranker"] is None

    @patch("routers.search.HybridRetriever")
    async def test_reranker_instance_when_sentence_transformers_configured(
        self, mock_hybrid: MagicMock
    ) -> None:
        """``sentence_transformers`` backend → a SentenceTransformersReranker.

        The factory import probe is faked via ``sys.modules`` (no real
        model load) and its cached probe is reset to ``None`` first.
        """
        import packages.reranker.factory as reranker_factory
        from packages.reranker import SentenceTransformersReranker
        from schemas.platform_config import PlatformConfigBase

        mock_instance = MagicMock()
        mock_hybrid.return_value = mock_instance
        mock_instance.hybrid_search = AsyncMock(return_value={})
        self.org_config_mock = PlatformConfigBase(
            reranker_backend="sentence_transformers"
        )

        with (
            patch.object(reranker_factory, "_SENTENCE_TRANSFORMERS_AVAILABLE", None),
            patch.dict("sys.modules", {"sentence_transformers": MagicMock()}),
        ):
            transport = ASGITransport(app=self.app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                response = await client.get(
                    f"/v1/projects/{PROJECT_ID}/search",
                    params={"query": "test"},
                )

        assert response.status_code == 200
        reranker = mock_hybrid.call_args.kwargs["reranker"]
        assert isinstance(reranker, SentenceTransformersReranker)
