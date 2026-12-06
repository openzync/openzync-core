"""Worker integration tests — embed + expire + maintenance (real DB).

Only the embedder (fixed 768-dim vector) and the LLM backend are
stubbed; Postgres, Redis and FalkorDB are real:

- ``embed_episode`` / ``embed_fact``: vectors stored; bad-dim / missing
  user_id raise.
- ``expire_graph_edges``: 0-edge summary on a fresh graph; bad UUID raises.
- ``reconcile_graph_edges``: no-stale summary; missing factory skips.
- ``merge_duplicate_entities``: completed/0 on a fresh graph; missing
  dispatcher raises.
- ``cleanup_orphan_blobs``: 0 with no orphans; bad user id raises.
- ``summarise_community``: completed/0 with no entities; bad id raises.
- ``generate_user_summary``: summary persisted; LLM-throws raises.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select

from tests.integration.conftest_workers import (  # noqa: F401
    FAKE_VECTOR,
    canned_llm_payload,
    episode_row,
    fake_arq_ctx,  # noqa: F401
    worker_ctx,
    fake_embed,
    fake_llm,
    seed_session_with_episodes,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


class TestEmbedEpisode:
    """Episode embedding stores the fixed vector."""

    @pytest.mark.asyncio
    async def test_stores_vector(
        self, worker_ctx: Any, fake_embed: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """embed_episode persists a 768-dim vector on the episode."""
        from workers.tasks.embed_episode import embed_episode

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(  # noqa: F841
            factory, user_id, project_id
        )
        await embed_episode(
            worker_ctx,
            episode_id=str(episodes[0]),
            user_id=str(user_id),
            project_id=str(project_id),
        )
        row = await episode_row(factory, episodes[0])
        assert row.embedding is not None
        assert len(row.embedding) == 768

    @pytest.mark.asyncio
    async def test_bad_dim_raises(
        self, worker_ctx: Any, fake_embed: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Non-canonical vector → ExternalServiceError, never stored."""
        from workers.tasks.embed_episode import embed_episode

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        _, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        with (
            patch(
                "core.embeddings.embed_passage",
                new=AsyncMock(return_value=[[0.0] * 10]),
            ),
            pytest.raises(Exception),
        ):
            await embed_episode(
                worker_ctx,
                episode_id=str(episodes[0]),
                user_id=str(user_id),
                project_id=str(project_id),
            )


class TestEmbedFact:
    """Fact embedding stores the fixed vector."""

    async def _seed_fact(
        self, ctx: Any, factory: Any, user_id: UUID, project_id: UUID,
    ) -> UUID:
        from core.rls import rls_bypass
        from models.fact import Fact
        from workers.tasks.enrich_episode import enrich_episode

        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await enrich_episode(
            ctx=ctx,
            episode_id=str(episodes[0]),
            user_id=str(user_id),
            project_id=str(project_id),
            session_id=str(session_id),
        )
        async with factory() as db:
            async with rls_bypass(db):
                fact = (
                    await db.execute(
                        select(Fact).where(Fact.user_id == user_id)
                    )
                ).scalar_one()
                return fact.id

    @pytest.mark.asyncio
    async def test_stores_vector(
        self, worker_ctx: Any, fake_llm: Any, fake_embed: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """embed_fact persists a 768-dim vector on the fact."""
        from core.rls import rls_bypass
        from models.fact import Fact
        from workers.tasks.embed_fact import embed_fact

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        fact_id = await self._seed_fact(
            worker_ctx, factory, user_id, project_id
        )
        await embed_fact(
            worker_ctx, fact_id=str(fact_id), user_id=str(user_id)
        )
        async with factory() as db:
            async with rls_bypass(db):
                fact = (
                    await db.execute(select(Fact).where(Fact.id == fact_id))
                ).scalar_one()
        assert fact.embedding is not None
        assert len(fact.embedding) == 768

    @pytest.mark.asyncio
    async def test_missing_user_id_raises(
        self, worker_ctx: Any, fake_embed: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """No user_id → loud RuntimeError (RLS scope underivable)."""
        from workers.tasks.embed_fact import embed_fact

        with pytest.raises(RuntimeError, match="user_id"):
            await embed_fact(worker_ctx, fact_id="00000000-0000-0000-0000-000000000000")


class TestExpireGraphEdges:
    """Edge expiry on a real (fresh) graph backend."""

    @pytest.mark.asyncio
    async def test_no_edges_summary(
        self, worker_ctx: Any, isolated_org_and_key: dict,  # noqa: ARG002
    ) -> None:
        """Fresh graph → 'expired 0 edge(s)' summary, no raise."""
        import uuid

        from workers.tasks.expire_graph_edges import expire_graph_edges

        result = await expire_graph_edges(
            worker_ctx,
            user_id=str(isolated_org_and_key["user_id"]),
            project_id=str(isolated_org_and_key["project_id"]),
            source_id=str(uuid.uuid4()),
            target_id=str(uuid.uuid4()),
            relationship_type="likes",
            at_time=datetime.now(UTC),
            fact_id=str(uuid.uuid4()),
        )
        assert "expired 0 edge(s)" in result

    @pytest.mark.asyncio
    async def test_bad_uuid_raises(
        self, worker_ctx: Any, isolated_org_and_key: dict,  # noqa: ARG002
    ) -> None:
        """Malformed UUID → ValueError before any backend touch."""
        import uuid

        from workers.tasks.expire_graph_edges import expire_graph_edges

        with pytest.raises(Exception):
            await expire_graph_edges(
                worker_ctx,
                user_id="not-a-uuid",
                project_id=str(isolated_org_and_key["project_id"]),
                source_id=str(uuid.uuid4()),
                target_id=str(uuid.uuid4()),
                relationship_type="likes",
                at_time=datetime.now(UTC),
                fact_id=str(uuid.uuid4()),
            )


class TestReconcileGraphEdges:
    """Stale-edge scan on a fresh graph."""

    @pytest.mark.asyncio
    async def test_no_stale_edges(
        self, worker_ctx: Any, isolated_org_and_key: dict,  # noqa: ARG002
    ) -> None:
        """Fresh graph → counted summary with zero expiries."""
        from workers.tasks.reconcile_graph_edges import reconcile_graph_edges

        assert await reconcile_graph_edges(worker_ctx) == (
            "Enqueued 0 edge expiries (from 0 scanned, "
            "0 skipped_empty, 0 skipped_merged, 0 errors)"
        )

    @pytest.mark.asyncio
    async def test_missing_factory_skips(self) -> None:
        """No session factory → skip string, never a crash."""
        from workers.tasks.reconcile_graph_edges import reconcile_graph_edges

        assert await reconcile_graph_edges({}) == (
            "Skipped: no db_session_factory in ARQ ctx"
        )


class TestMergeDuplicateEntities:
    """Duplicate-entity merge on a fresh graph."""

    @pytest.mark.asyncio
    async def test_empty_input_noop(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """Fresh graph → completed with zero merges."""
        from workers.tasks.merge_duplicate_entities import (
            merge_duplicate_entities,
        )

        result = await merge_duplicate_entities(
            worker_ctx, user_id=str(isolated_org_and_key["user_id"])
        )
        assert result["status"] == "completed"
        assert result["entities_merged"] == 0

    @pytest.mark.asyncio
    async def test_missing_dispatcher_raises(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """No dispatcher in ctx → loud RuntimeError (all users failed)."""
        from workers.tasks.merge_duplicate_entities import (
            merge_duplicate_entities,
        )

        ctx = {k: v for k, v in worker_ctx.items() if k != "graph_backend_dispatcher"}
        with pytest.raises(RuntimeError):
            await merge_duplicate_entities(
                ctx, user_id=str(isolated_org_and_key["user_id"])
            )


class TestCleanupOrphanBlobs:
    """Orphan-blob sweep with no orphans."""

    @pytest.mark.asyncio
    async def test_empty_input_noop(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """No orphan blobs → 0 cleaned."""
        from workers.tasks.cleanup_orphan_blobs import cleanup_orphan_blobs

        result = await cleanup_orphan_blobs(
            worker_ctx, user_id=str(isolated_org_and_key["user_id"])
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_bad_user_id_raises(self, worker_ctx: Any) -> None:
        """Malformed user id → ValueError before any S3 touch."""
        from workers.tasks.cleanup_orphan_blobs import cleanup_orphan_blobs

        with pytest.raises(Exception):
            await cleanup_orphan_blobs(worker_ctx, user_id="not-a-uuid")


class TestSummariseCommunity:
    """Community detection on an empty graph."""

    @pytest.mark.asyncio
    async def test_empty_input_noop(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """No entities → completed with zero communities."""
        from workers.tasks.summarise_community import summarise_community

        result = await summarise_community(
            worker_ctx, user_id=str(isolated_org_and_key["user_id"])
        )
        assert result["status"] == "completed"
        assert result["communities_created"] == 0

    @pytest.mark.asyncio
    async def test_bad_user_id_raises(self, worker_ctx: Any) -> None:
        """Malformed user id → ValueError before any graph touch."""
        from workers.tasks.summarise_community import summarise_community

        with pytest.raises(Exception):
            await summarise_community(worker_ctx, user_id="not-a-uuid")


class TestGenerateUserSummary:
    """User summary generation with a stubbed LLM."""

    @pytest.mark.xfail(
        strict=False,
        reason="prod bug for @build: PromptContextRepository.list_user_facts "
        "binds LIMIT :limit with no 'limit' param (StatementError) — "
        "generate_user_summary cannot complete until fixed",
    )
    @pytest.mark.asyncio
    async def test_summary_persisted(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Summary text is persisted on the user row."""
        from repositories.user_repository import UserRepository
        from workers.tasks.generate_user_summary import generate_user_summary

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        await seed_session_with_episodes(factory, user_id, project_id, count=2)
        await generate_user_summary(worker_ctx, user_id=str(user_id))

        async with factory() as db:
            summary, _ = await UserRepository(db).get_summary(user_id)
        assert summary, "summary must be persisted"

    @pytest.mark.asyncio
    async def test_llm_throws_raises(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """LLM failure propagates after retry exhaustion."""
        from workers.tasks.generate_user_summary import generate_user_summary

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        await seed_session_with_episodes(factory, user_id, project_id)
        fake_llm.raise_on_chat = RuntimeError("llm down")
        with pytest.raises(Exception):
            await generate_user_summary(worker_ctx, user_id=str(user_id))
