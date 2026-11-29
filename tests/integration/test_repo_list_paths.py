"""List-path coverage: episode paging, session facts, project entities.

- GET /sessions/{id}/messages — cursor paging happy + empty page.
- GET /sessions/{id}/facts — facts by session happy + empty page.
- GET /graph/nodes — entity list by project happy + empty page.
- Cross-tenant: org B reads A's session messages → 403/404.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient

from tests.integration.conftest import asgi_transport, bootstrap_tenant

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture(autouse=True)
async def _graph_backend_env(isolated_app: Any, falkordb_url: str) -> Any:
    """Wire the graph backend dispatcher + system FalkorDB client."""
    from core.graph_backend import init_dispatcher
    from dependencies.platform_config import get_platform_config
    from falkordb.asyncio import FalkorDB
    from redis.asyncio import BlockingConnectionPool
    from schemas.platform_config import PlatformConfigBase

    isolated_app.state.graph_backend_dispatcher = init_dispatcher()
    pool = BlockingConnectionPool.from_url(
        falkordb_url, max_connections=5, decode_responses=True
    )
    client = FalkorDB(connection_pool=pool)
    isolated_app.state.falkordb_client = client
    isolated_app.dependency_overrides[get_platform_config] = lambda: PlatformConfigBase(
        graph_backend="falkordb"
    )
    yield
    await client.connection.aclose()


async def _ingest(
    client: AsyncClient, project_id: UUID, session_ext: str, n: int = 3,
) -> None:
    resp = await client.post(
        f"/v1/projects/{project_id}/sessions",
        json={"external_id": session_ext},
    )
    assert resp.status_code == 201, resp.text
    ingest = await client.post(
        f"/v1/projects/{project_id}/memory",
        data={"data": json.dumps({
            "session_id": session_ext,
            "messages": [
                {"role": "user", "content": f"list path message {i}"}
                for i in range(n)
            ],
        })},
    )
    assert ingest.status_code == 202, ingest.text


class TestEpisodeListPaging:
    """Cursor paging over session messages."""

    @pytest.mark.asyncio
    async def test_paging_happy(
        self, isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """limit=2 → 2 items + cursor; cursor page → remainder."""
        await _ingest(isolated_auth_client, isolated_project_id, "paging-sess", 3)
        listed = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions?search=paging-sess"
        )
        session_id = next(
            s["id"] for s in listed.json()["data"]
            if s["external_id"] == "paging-sess"
        )
        page1 = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages",
            params={"limit": 2},
        )
        assert page1.status_code == 200, page1.text
        body1 = page1.json()
        assert len(body1["data"]) == 2
        assert body1["has_more"] is True
        assert body1["next_cursor"] is not None

        page2 = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages",
            params={"limit": 2, "cursor": body1["next_cursor"]},
        )
        assert page2.status_code == 200, page2.text
        assert len(page2.json()["data"]) == 1
        assert page2.json()["has_more"] is False

    @pytest.mark.asyncio
    async def test_empty_page(
        self, isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Fresh session → 200 with empty items."""
        resp = await isolated_auth_client.post(
            f"/v1/projects/{isolated_project_id}/sessions",
            json={"external_id": "empty-msgs-sess"},
        )
        assert resp.status_code == 201
        session_id = resp.json()["id"]
        msgs = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages"
        )
        assert msgs.status_code == 200, msgs.text
        assert msgs.json()["data"] == []


class TestSessionFactsList:
    """Facts listed by session."""

    @pytest.mark.asyncio
    async def test_facts_by_session_happy(
        self, isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """Fact with a source episode is listed under its session."""
        from core.rls import rls_bypass
        from repositories.episode_repository import EpisodeRepository
        from repositories.fact_repository import FactRepository
        from repositories.session_repository import SessionRepository

        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        async with factory() as db:
            async with rls_bypass(db):
                session = await SessionRepository(db).create(
                    user_id=user_id,
                    project_id=isolated_project_id,
                    created_by=user_id,
                    external_id="fact-list-sess",
                )
                await EpisodeRepository(db).batch_create(
                    project_id=isolated_project_id,
                    session_id=session.id,
                    user_id=user_id,
                    messages=[{"role": "user", "content": "hi", "metadata": {}}],
                )
                await db.commit()
        # Resolve the session UUID via the list endpoint, then seed a
        # source-episode-linked fact straight into the repository.
        listed = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions?search=fact-list-sess"
        )
        session_id = next(
            s["id"] for s in listed.json()["data"]
            if s["external_id"] == "fact-list-sess"
        )
        msgs = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages"
        )
        assert msgs.status_code == 200 and len(msgs.json()["data"]) == 1

        from sqlalchemy import select

        from models.episode import Episode
        async with factory() as db:
            async with rls_bypass(db):
                ep_id = (
                    await db.execute(
                        select(Episode.id).where(
                            Episode.session_id == session.id
                        )
                    )
                ).scalar_one()
                await FactRepository(db).create(
                    user_id=user_id,
                    project_id=isolated_project_id,
                    content="Alice likes hiking",
                    subject="Alice",
                    predicate="likes",
                    obj="hiking",
                    source_episode_id=ep_id,
                )
                await db.commit()

        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{session_id}/facts"
        )
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["data"]) == 1

    @pytest.mark.asyncio
    async def test_facts_empty_page(
        self, isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Session with no facts → 200 empty."""
        sess = await isolated_auth_client.post(
            f"/v1/projects/{isolated_project_id}/sessions",
            json={"external_id": "nofact-sess"},
        )
        assert sess.status_code == 201
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions/{sess.json()['id']}/facts"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == []


class TestEntityListByProject:
    """Entity list on a fresh vs seeded graph."""

    @pytest.mark.asyncio
    async def test_empty_page(
        self, isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """Fresh project → 200 with empty items."""
        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/graph/nodes"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["items"] == []

    @pytest.mark.asyncio
    async def test_seeded_entity_listed(
        self, isolated_app: Any, isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict, isolated_project_id: UUID,
        falkordb_url: str,
    ) -> None:
        """Seeded entity appears in the project node list."""
        import urllib.parse

        from falkordb.asyncio import FalkorDB

        from packages.graph_backend.falkordb import FalkorGraphBackend

        parsed = urllib.parse.urlparse(falkordb_url)
        client = FalkorDB(host=parsed.hostname or "localhost", port=parsed.port or 6379)
        try:
            backend = FalkorGraphBackend(client=client)
            await backend.create_entity(
                user_id=isolated_org_and_key["user_id"],
                project_id=isolated_project_id,
                name="ListPathNode",
                entity_type="Person",
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                await close()

        resp = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/graph/nodes"
        )
        assert resp.status_code == 200, resp.text
        names = [i["name"] for i in resp.json()["data"]["items"]]
        assert "listpathnode" in names


class TestListCrossTenant:
    """Org B cannot page A's session messages."""

    @pytest.mark.asyncio
    async def test_b_cannot_page_a_messages(
        self, isolated_app: Any, isolated_auth_client: AsyncClient,
        isolated_project_id: UUID,
    ) -> None:
        """B's read of A's session messages → 403/404."""
        await _ingest(isolated_auth_client, isolated_project_id, "xlist-sess", 1)
        listed = await isolated_auth_client.get(
            f"/v1/projects/{isolated_project_id}/sessions?search=xlist-sess"
        )
        session_id = next(
            s["id"] for s in listed.json()["data"]
            if s["external_id"] == "xlist-sess"
        )
        transport = asgi_transport(isolated_app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as cli:
            tenant_b = await bootstrap_tenant(isolated_app, cli, "List Org B")
            cli.headers["Authorization"] = f"Bearer {tenant_b['api_key']}"
            resp = await cli.get(
                f"/v1/projects/{isolated_project_id}/sessions/{session_id}/messages"
            )
        assert resp.status_code in (403, 404), (
            f"B must not page A's messages: {resp.status_code} {resp.text}"
        )
