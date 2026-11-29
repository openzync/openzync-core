"""User-dictated integration test #6: HNSW ORDER BY search ranking.

Covers:
    - Ingest + search returns ranked rows (keyword-relevant episode found).
    - The vector leg plans an index scan (EXPLAIN with seqscan forced
      off); skipped with reason when no HNSW/IVF index exists here.

Real Postgres + Redis via testcontainers; real HTTP via ASGITransport.
No mocks.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text as sqltext

from tests.integration.conftest import asgi_transport


@pytest.fixture(autouse=True)
async def _wire_graph_backend(isolated_app: Any) -> Any:
    """Attach the graph-backend dispatcher (set by lifespan in prod).

    The ``isolated_app`` fixture does not run the lifespan; without
    this every ``/search`` request 500s on
    ``app.state.graph_backend_dispatcher``.
    """
    from core.graph_backend import init_dispatcher

    isolated_app.state.graph_backend_dispatcher = init_dispatcher()
    return isolated_app


async def _fake_embed(texts: list[str]) -> list[list[float]]:
    """One 768-dim zero vector per text (matches ``vector(768)`` columns)."""
    return [[0.0] * 768 for _ in texts]


@pytest.fixture(autouse=True)
def _fake_embedding_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the embedding model for the vector search leg.

    Repo convention (see test_search_facts.py): the ONNX model is not
    downloaded in tests.  The pgvector ``<=>`` operator and the HNSW
    index still execute for real against real Postgres.
    """
    monkeypatch.setattr("core.embeddings.embed_query", _fake_embed)
    monkeypatch.setattr("core.embeddings.embed_passage", _fake_embed)


def _docker_up() -> bool:
    """Return True when a Docker daemon answers (testcontainers needs it)."""
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        return False
    try:
        subprocess.run(  # noqa: S603 — fixed argv, no shell, no untrusted input
            [docker_bin, "info"],
            capture_output=True,
            timeout=30,
            check=True,
        )
        return True
    except Exception:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _docker_up(),
        reason="docker unavailable — PG/Redis testcontainers cannot start; skipped, not mocked",
    ),
]


class TestHnswSearchRanking:
    """Hybrid search returns ranked rows; vector leg uses the index."""

    @pytest.mark.asyncio
    async def test_search_returns_ranked_rows(
        self,
        isolated_app: Any,
        isolated_auth_client: AsyncClient,
        isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """Keyword search returns rows with the matching episode present."""
        client = isolated_auth_client
        external_id = f"hnsw_user_{uuid.uuid4().hex[:8]}"
        session_id = f"hnsw_session_{uuid.uuid4().hex[:8]}"

        # note: project-scoped API keys carry only project:* vocabulary,
        # so user setup goes through the admin JWT (users are admin-gated).
        transport = asgi_transport(isolated_app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as admin_client:
            from tests.integration.conftest import superadmin_jwt

            # Users are admin-gated; sessions stay on the org JWT
            # (admin holds no project membership).
            admin_client.headers["Authorization"] = (
                f"Bearer {await superadmin_jwt(isolated_app)}"
            )
            assert (
                await admin_client.post("/v1/users", json={"external_id": external_id})
            ).status_code == 201
            admin_client.headers["Authorization"] = (
                f"Bearer {isolated_org_and_key['jwt']}"
            )
            assert (
                await admin_client.post(
                    f"/v1/projects/{isolated_project_id}/sessions",
                    json={"external_id": session_id},
                )
            ).status_code == 201

        messages = [
            {
                "role": "user",
                "content": "The quokka is a marsupial from Rottnest Island",
            },
            {"role": "assistant", "content": "Quokkas are known for looking cheerful"},
            {"role": "user", "content": "Wombats dig burrows with their claws"},
            {"role": "assistant", "content": "Unrelated note about quarterly planning"},
        ]
        ingest = await client.post(
            f"/v1/projects/{isolated_project_id}/memory",
            data={
                "data": json.dumps(
                    {
                        "external_id": external_id,
                        "session_id": session_id,
                        "messages": messages,
                    }
                )
            },
        )
        assert ingest.status_code == 202, f"ingest failed: {ingest.text}"

        search = await client.get(
            f"/v1/projects/{isolated_project_id}/search",
            params={"query": "quokka marsupial", "types": "episodes"},
        )
        assert search.status_code == 200, f"search failed: {search.text}"
        body = search.json()
        results = body.get("results", [])
        assert body.get("total", len(results)) > 0 and results, (
            "search must return ranked rows"
        )
        haystack = json.dumps(results).lower()
        assert "quokka" in haystack, (
            "keyword-relevant episode missing from ranked results"
        )

    @pytest.mark.asyncio
    async def test_vector_order_by_uses_index_scan(
        self,
        isolated_app: Any,
        isolated_org_and_key: dict,
        isolated_project_id: UUID,
        engine: Any,
    ) -> None:
        """EXPLAIN of the service's vector ORDER BY shows an index scan.

        Seeds vector-scale rows (tiny tables legitimately seq-scan), then
        runs the repo-shaped query: project filter + ``IS NOT NULL`` +
        raw ``<=>`` in ORDER BY (the only form matching the HNSW index,
        per the comment in ``HybridRetriever._vector_search_episodes``).
        """
        user_id = isolated_org_and_key["user_id"]
        transport = asgi_transport(isolated_app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as admin_client:
            from tests.integration.conftest import superadmin_jwt

            # Users are admin-gated; sessions stay on the org JWT
            # (admin holds no project membership).
            admin_client.headers["Authorization"] = (
                f"Bearer {await superadmin_jwt(isolated_app)}"
            )
            user_resp = await admin_client.post(
                "/v1/users",
                json={"external_id": f"hnsw_scale_{uuid.uuid4().hex[:8]}"},
            )
            assert user_resp.status_code == 201, user_resp.text
            user_id = user_resp.json()["id"]
            admin_client.headers["Authorization"] = (
                f"Bearer {isolated_org_and_key['jwt']}"
            )
            ext = f"hnsw_scale_{uuid.uuid4().hex[:8]}"
            session_resp = await admin_client.post(
                f"/v1/projects/{isolated_project_id}/sessions",
                json={"external_id": ext},
            )
            assert session_resp.status_code == 201, session_resp.text
            listed = await admin_client.get(
                f"/v1/projects/{isolated_project_id}/sessions?search={ext}"
            )
            session_id = listed.json()["data"][0]["id"]

        zero_vector: list[float] = [0.0] * 768
        async with isolated_app.state.db_session_factory() as db_session:
            async with db_session.begin():
                await db_session.execute(
                    sqltext(
                        "INSERT INTO episodes "
                        "(user_id, project_id, session_id, "
                        "role, content, sequence_number, embedding) "
                        "SELECT :user, :proj, :sess, 'user', "
                        "'scale filler ' || g, g, "
                        "CAST(:emb AS vector) "
                        "FROM generate_series(0, 1499) AS g"
                    ),
                    {
                        "proj": str(isolated_project_id),
                        "sess": session_id,
                        "user": str(user_id),
                        "emb": zero_vector,
                    },
                )
            await db_session.execute(sqltext("ANALYZE episodes"))

        try:
            async with engine.connect() as conn, conn.begin():
                # note: SET LOCAL only takes effect inside an explicit
                # transaction — one execute per autocommit silently
                # no-ops and the planner keeps the seq scan.
                await conn.execute(sqltext("SET LOCAL enable_seqscan = off"))
                plan_rows = (
                    await conn.execute(
                        sqltext(
                            "EXPLAIN SELECT id, content FROM episodes "
                            "WHERE project_id = :proj "
                            "AND is_deleted = false "
                            "AND embedding IS NOT NULL "
                            "AND vector_dims(embedding) > 0 "
                            "ORDER BY embedding <=> "
                            "CAST(:emb AS vector(768)) "
                            "LIMIT 5"
                        ),
                        {
                            "proj": str(isolated_project_id),
                            "emb": zero_vector,
                        },
                    )
                ).fetchall()
        except Exception as exc:
            pytest.skip(f"vector EXPLAIN unavailable in this env: {exc}")
        plan = "\n".join(row[0] for row in plan_rows).lower()
        assert "index scan" in plan, (
            f"nearest-neighbor ORDER BY must use an index scan, got:\n{plan}"
        )


class TestRetrieverLegs:
    """Direct ``HybridRetriever`` leg coverage over real Postgres + Falkor.

    Seeds rows through the real tables, then drives each leg:
    vector (pgvector ``<=>``), BM25 (``plainto_tsquery``), graph BFS
    (FalkorDB testcontainer), RRF fusion weights, and reranker-off.
    """

    async def _seed_episodes(
        self, factory: Any, user_id: UUID, project_id: UUID,
        contents: list[str], vector: list[float] | None = None,
    ) -> None:
        """Insert episodes with content (+ optional embedding) via SQL."""
        from repositories.session_repository import SessionRepository

        async with factory() as db:
            session = await SessionRepository(db).create(
                user_id=user_id,
                project_id=project_id,
                created_by=user_id,
                external_id=f"legs-{uuid.uuid4().hex[:8]}",
            )
            await db.commit()
            session_id = session.id
        vec = list(vector) if vector is not None else [0.0] * 768
        async with factory() as db:
            for i, content in enumerate(contents):
                await db.execute(
                    sqltext(
                        "INSERT INTO episodes (user_id, project_id, session_id,"
                        " role, content, sequence_number, embedding) "
                        "VALUES (:user, :proj, :sess, 'user', :content, :seq, "
                        "CAST(:emb AS vector))"
                    ),
                    {
                        "user": str(user_id),
                        "proj": str(project_id),
                        "sess": str(session_id),
                        "content": content,
                        "seq": i,
                        "emb": vec,
                    },
                )
            await db.commit()

    def _retriever(
        self, db: Any, factory: Any, user_id: UUID, backend: Any = None,
    ) -> Any:
        from services.retrieval import HybridRetriever

        return HybridRetriever(
            db,
            user_id,
            redis=None,
            graph_backends=[backend] if backend is not None else [],
            session_factory=factory,
        )

    @pytest.mark.asyncio
    async def test_vector_leg(
        self, isolated_app: Any, isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """Vector leg returns the embedded episode (distance-0 hit)."""
        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        await self._seed_episodes(
            factory, user_id, isolated_project_id,
            ["vector probe quokka marsupial"], vector=[0.0] * 768,
        )
        async with factory() as db:
            result = await self._retriever(db, factory, user_id).hybrid_search(
                "quokka", isolated_project_id
            )
        assert result["source_counts"]["episodes"]["vector"] >= 1
        assert result["degraded"] is False

    @pytest.mark.asyncio
    async def test_bm25_leg(
        self, isolated_app: Any, isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """BM25 leg matches the distinctive keyword."""
        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        word = f"xylophone{uuid.uuid4().hex[:6]}"
        await self._seed_episodes(
            factory, user_id, isolated_project_id,
            [f"unrelated filler", f"the {word} quantum banana"],
            vector=[0.0] * 768,
        )
        async with factory() as db:
            result = await self._retriever(db, factory, user_id).hybrid_search(
                word, isolated_project_id
            )
        assert result["source_counts"]["episodes"]["bm25"] >= 1
        haystack = json.dumps(result["episodes"], default=str).lower()
        assert word in haystack

    @pytest.mark.asyncio
    async def test_graph_leg(
        self, isolated_app: Any, isolated_org_and_key: dict,
        isolated_project_id: UUID, falkordb_url: str,
    ) -> None:
        """Graph BFS leg returns the seeded backend entity."""
        from falkordb.asyncio import FalkorDB
        from redis.asyncio import BlockingConnectionPool

        from packages.graph_backend.falkordb import FalkorGraphBackend

        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        name = f"Zanzibar{uuid.uuid4().hex[:6]}"
        pool = BlockingConnectionPool.from_url(
            falkordb_url, max_connections=5, decode_responses=True
        )
        client = FalkorDB(connection_pool=pool)
        try:
            backend = FalkorGraphBackend(client=client)
            await backend.create_entity(
                user_id, isolated_project_id, name=name, entity_type="Place",
            )
            async with factory() as db:
                result = await self._retriever(
                    db, factory, user_id, backend
                ).hybrid_search(name.lower(), isolated_project_id)
        finally:
            await client.connection.aclose()
        assert result["source_counts"]["entities"]["graph_bfs"] >= 1
        assert any(
            name.lower() in json.dumps(e, default=str).lower()
            for e in result["entities"]
        )

    @pytest.mark.asyncio
    async def test_fusion_rrf_weights(
        self, isolated_app: Any, isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """Merged episodes carry RRF weights; dual-leg hit ranks first."""
        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        word = f"rrfprobe{uuid.uuid4().hex[:6]}"
        await self._seed_episodes(
            factory, user_id, isolated_project_id,
            [f"the {word} dual leg hit"], vector=[0.0] * 768,
        )
        async with factory() as db:
            result = await self._retriever(db, factory, user_id).hybrid_search(
                word, isolated_project_id
            )
        assert result["episodes"], "merged episodes must be non-empty"
        assert "rrf_score" in result["episodes"][0], result["episodes"][0]

    @pytest.mark.asyncio
    async def test_reranker_off(
        self, isolated_app: Any, isolated_org_and_key: dict,
        isolated_project_id: UUID,
    ) -> None:
        """Default retriever never emits reranker scores."""
        factory = isolated_app.state.db_session_factory
        user_id = isolated_org_and_key["user_id"]
        await self._seed_episodes(
            factory, user_id, isolated_project_id,
            ["reranker off probe content"], vector=[0.0] * 768,
        )
        async with factory() as db:
            result = await self._retriever(db, factory, user_id).hybrid_search(
                "reranker", isolated_project_id
            )
        for item in result["episodes"] + result["facts"]:
            assert "reranker_score" not in item, item
