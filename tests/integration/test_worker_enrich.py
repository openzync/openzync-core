"""Worker integration tests — enrich + reconcile pass (real DB, stubbed LLM).

- ``enrich_episode``: all 5 LLM bits set; LLM-throws raises.
- ``classify_dialog`` (via enrich): 1 label row; LLM-throws raises.
- ``compute_observations``: 1 co-occurrence row from 2 entities;
  unknown episode raises.
- ``reconcile_temporal``: scan summary; missing factory skips.
- ``reconcile_enrichment``: stale episode heals via re-enqueue;
  missing factory skips.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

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
from workers.tasks.base import (
    ENRICHMENT_CLASSIFICATION,
    ENRICHMENT_ENTITIES,
    ENRICHMENT_FACTS,
    ENRICHMENT_STRUCTURED_EXTRACTION,
    LLM_INVALIDATION_BIT,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

_LLM_BITS = (
    ENRICHMENT_ENTITIES
    | ENRICHMENT_FACTS
    | ENRICHMENT_CLASSIFICATION
    | ENRICHMENT_STRUCTURED_EXTRACTION
    | LLM_INVALIDATION_BIT
)


async def _run_enrich(ctx: Any, session_id: UUID, episode_id: UUID,
                      user_id: UUID, project_id: UUID) -> None:
    from workers.tasks.enrich_episode import enrich_episode

    await enrich_episode(
        ctx=ctx,
        episode_id=str(episode_id),
        user_id=str(user_id),
        project_id=str(project_id),
        session_id=str(session_id),
    )


class TestEnrichEpisode:
    """Combined enrich pass stamps bits; LLM failure raises."""

    @pytest.mark.asyncio
    async def test_bits_set(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Enrich sets all 5 LLM bits on the episode."""
        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await _run_enrich(worker_ctx, session_id, episodes[0], user_id, project_id)
        row = await episode_row(factory, episodes[0])
        assert (row.enrichment_status & _LLM_BITS) == _LLM_BITS

    @pytest.mark.asyncio
    async def test_llm_throws_raises(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """LLM failure propagates after retry exhaustion."""
        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        fake_llm.raise_on_chat = RuntimeError("llm down")
        with pytest.raises(Exception):
            await _run_enrich(
                worker_ctx, session_id, episodes[0], user_id, project_id
            )


class TestClassifyDialog:
    """Classification label rows from the enrich pass."""

    @pytest.mark.asyncio
    async def test_one_label(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Enrich writes the 1 canned classification (greeting/joy)."""
        from core.rls import rls_bypass
        from models.dialog_classification import DialogClassification

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await _run_enrich(worker_ctx, session_id, episodes[0], user_id, project_id)

        async with factory() as db:
            async with rls_bypass(db):
                rows = (
                    await db.execute(
                        select(DialogClassification).where(
                            DialogClassification.episode_id == episodes[0]
                        )
                    )
                ).scalars().all()
        assert len(rows) == 1
        assert rows[0].intent == "greeting"

    @pytest.mark.asyncio
    async def test_llm_throws_no_label(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """LLM failure raises; no classification row is written."""
        from core.rls import rls_bypass
        from models.dialog_classification import DialogClassification

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        fake_llm.raise_on_chat = RuntimeError("llm down")
        with pytest.raises(Exception):
            await _run_enrich(
                worker_ctx, session_id, episodes[0], user_id, project_id
            )
        async with factory() as db:
            async with rls_bypass(db):
                total = await db.scalar(
                    select(func.count(DialogClassification.id)).where(
                        DialogClassification.episode_id == episodes[0]
                    )
                )
        assert total == 0


class TestComputeObservations:
    """Graph-topology observation pass over a real Falkor backend."""

    @pytest.mark.asyncio
    async def test_one_row(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Two co-occurring entities → ≥1 observation row, bit 6 set."""
        from workers.backend import resolve_graph_backend
        from workers.tasks.base import ENRICHMENT_OBSERVATIONS
        from workers.tasks.compute_observations import compute_observations

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        fake_llm.payloads = [
            canned_llm_payload(entities=[
                {"name": "Alice", "type": "Person"},
                {"name": "Bob", "type": "Person"},
            ])
        ]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await _run_enrich(worker_ctx, session_id, episodes[0], user_id, project_id)
        await compute_observations(
            worker_ctx,
            episode_id=str(episodes[0]),
            user_id=str(user_id),
            project_id=str(project_id),
        )
        async with factory() as db:
            backend = await resolve_graph_backend(worker_ctx, user_id, db)
            assert backend is not None
            observations = await backend.get_observations(user_id, project_id)
        assert len(observations) >= 1, observations
        row = await episode_row(factory, episodes[0])
        assert row.enrichment_status & ENRICHMENT_OBSERVATIONS

    @pytest.mark.asyncio
    async def test_unknown_episode_raises(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Unknown episode id raises instead of writing phantom rows."""
        from workers.tasks.compute_observations import compute_observations

        with pytest.raises(Exception):
            await compute_observations(
                worker_ctx,
                episode_id="00000000-0000-0000-0000-000000000000",
                user_id=str(isolated_org_and_key["user_id"]),
                project_id=str(isolated_org_and_key["project_id"]),
            )


class TestReconcileTemporal:
    """Temporal-consistency cron scan."""

    @pytest.mark.asyncio
    async def test_scan_summary(
        self, worker_ctx: Any, isolated_org_and_key: dict,  # noqa: ARG002
    ) -> None:
        """Scan over a clean project reports zero warnings."""
        from workers.tasks.reconcile_temporal import reconcile_temporal

        result = await reconcile_temporal(worker_ctx)
        assert result.startswith("Temporal scan:")
        assert "no warnings" in result

    @pytest.mark.asyncio
    async def test_missing_factory_skips(self) -> None:
        """No session factory → skip string, never a crash."""
        from workers.tasks.reconcile_temporal import reconcile_temporal

        assert await reconcile_temporal({}) == (
            "Skipped: no db_session_factory in ARQ ctx"
        )


class TestReconcileEnrichment:
    """Stale-episode healing via re-enqueue."""

    async def _seed_stale_episode(
        self, factory: Any, user_id: UUID, project_id: UUID,
    ) -> UUID:
        from models.episode import Episode

        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        async with factory() as db:
            await db.execute(
                update(Episode)
                .where(Episode.id == episodes[0])
                .values(
                    enrichment_status=0,
                    updated_at=datetime.now(UTC) - timedelta(hours=2),
                )
            )
            await db.commit()
        return episodes[0]

    @pytest.mark.asyncio
    async def test_heals_one_conflict(
        self, worker_ctx: Any, isolated_org_and_key: dict,  # noqa: ARG002
    ) -> None:
        """A stale episode is re-enqueued for its missing enrichment."""
        from workers.tasks.reconcile_enrichment import reconcile_enrichment

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        await self._seed_stale_episode(factory, user_id, project_id)

        result = await reconcile_enrichment(worker_ctx)
        assert "across 1 episodes" in result, result

    @pytest.mark.asyncio
    async def test_missing_factory_skips(self) -> None:
        """No session factory → skip string, never a crash."""
        from workers.tasks.reconcile_enrichment import reconcile_enrichment

        assert await reconcile_enrichment({}) == (
            "Skipped: no db_session_factory in ARQ ctx"
        )
