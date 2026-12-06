"""Worker integration tests — extraction pass (real DB, stubbed LLM).

Covers the extraction workers with real Postgres + FalkorDB; only the
LLM backend is stubbed (``fake_llm``) and S3 is stubbed where noted:

- ``extract_entities`` (via ``enrich_episode``): 1 entity in Falkor.
- ``extract_facts`` (via ``enrich_episode``): 1 fact row + supersession.
- ``extract_structured`` (direct helper): 1 row for a known schema.
- ``extract_blob_text`` (ARQ task): text stored + bit set; >100-page
  PDF takes the no-text path; download failure raises.

Each section has a happy path and an LLM-throws (or backend-throws)
error path.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from sqlalchemy import func, select

from tests.integration.conftest_workers import (  # noqa: F401
    canned_llm_payload,
    count_facts,
    episode_row,
    fake_arq_ctx,  # noqa: F401
    worker_ctx,
    fake_embed,
    fake_llm,
    seed_session_with_episodes,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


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


async def _graph_entities(ctx: Any, factory: Any, user_id: UUID,
                          project_id: UUID) -> list[dict]:
    from workers.backend import resolve_graph_backend

    async with factory() as db:
        backend = await resolve_graph_backend(ctx, user_id, db)
        assert backend is not None
        return await backend.get_all_entities(user_id, project_id)


class TestExtractEntities:
    """Entity extraction via the combined enrich pass."""

    @pytest.mark.asyncio
    async def test_extracts_one_entity(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Enrich stores the 1 canned entity (Alice) in the graph backend."""
        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await _run_enrich(worker_ctx, session_id, episodes[0], user_id, project_id)

        entities = await _graph_entities(worker_ctx, factory, user_id, project_id)
        assert any(e.get("name") == "alice" for e in entities), entities

    @pytest.mark.asyncio
    async def test_llm_throws_raises(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """LLM failure propagates (never a silent empty graph)."""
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


class TestExtractFacts:
    """Fact extraction + supersession via the combined enrich pass."""

    @pytest.mark.asyncio
    async def test_extracts_one_fact(
        self, worker_ctx: Any, fake_llm: Any,  # noqa: ARG002
        isolated_org_and_key: dict,
    ) -> None:
        """Enrich stores the 1 canned fact (Alice likes Tea)."""
        from models.fact import Fact

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        await _run_enrich(worker_ctx, session_id, episodes[0], user_id, project_id)

        assert await count_facts(factory, user_id) == 1
        from core.rls import rls_bypass

        async with factory() as db:
            async with rls_bypass(db):
                fact = (
                    await db.execute(select(Fact).where(Fact.user_id == user_id))
                ).scalar_one()
        assert (fact.subject, fact.predicate, fact.object) == (
            "Alice", "likes", "Tea",
        )

    @pytest.mark.asyncio
    async def test_supersession_closes_old_fact(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """Same SPO asserted with new content supersedes the old row.

        The extraction worker delegates persistence to
        ``FactInvalidationService.ingest_with_supersession`` — identical
        content is an idempotent skip, changed content closes the old
        fact via ``superseded_by_fact_id`` + a lineage row.
        """
        from core.rls import rls_bypass
        from models.fact import Fact
        from repositories.fact_repository import FactRepository
        from services.fact_invalidation_service import FactInvalidationService

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]

        async with factory() as db:
            async with rls_bypass(db):
                svc = FactInvalidationService(
                    db=db, fact_repo=FactRepository(db)
                )
                await svc.ingest_with_supersession(
                    user_id=user_id,
                    project_id=project_id,
                    facts=[{
                        "subject": "Alice", "predicate": "likes",
                        "object": "Tea", "content": "Alice likes Tea hot",
                    }],
                )
                await svc.ingest_with_supersession(
                    user_id=user_id,
                    project_id=project_id,
                    facts=[{
                        "subject": "Alice", "predicate": "likes",
                        "object": "Tea", "content": "Alice likes Tea iced",
                    }],
                )
                await db.commit()
                rows = (
                    await db.execute(
                        select(Fact).where(
                            Fact.user_id == user_id,
                            Fact.subject == "Alice",
                            Fact.predicate == "likes",
                            Fact.object == "Tea",
                        )
                    )
                ).scalars().all()
        assert len(rows) == 2
        current = [r for r in rows if r.superseded_by_fact_id is None]
        closed = [r for r in rows if r.superseded_by_fact_id is not None]
        assert len(current) == 1
        assert current[0].content == "Alice likes Tea iced"
        assert len(closed) == 1
        assert closed[0].content == "Alice likes Tea hot"

    @pytest.mark.asyncio
    async def test_llm_throws_raises(
        self, worker_ctx: Any, fake_llm: Any,
        isolated_org_and_key: dict,
    ) -> None:
        """LLM failure propagates; no fact row is written."""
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
        assert await count_facts(factory, user_id) == 0


class TestExtractStructured:
    """Structured extraction rows for a known schema."""

    @pytest.mark.asyncio
    async def test_extracts_one_row(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """Known schema + valid data → 1 structured_extractions row."""
        from core.rls import rls_bypass
        from models.structured_extraction import StructuredExtraction
        from repositories.extraction_schema_repository import (
            ExtractionSchemaRepository,
        )
        from workers.tasks.extract_structured import process_structured_output

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        json_schema = {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        }
        async with factory() as db:
            async with rls_bypass(db):
                schema = await ExtractionSchemaRepository(db).create(
                    user_id=user_id, name="profile", json_schema=json_schema,
                )
                await db.commit()
                schema_id = schema.id
        schemas = [{
            "id": str(schema_id), "name": "profile", "json_schema": json_schema,
        }]
        async with factory() as db:
            async with rls_bypass(db):
                await process_structured_output(
                    db,
                    str(user_id),
                    str(episodes[0]),
                    str(project_id),
                    str(session_id),
                    parsed={"profile": {"name": "Alice", "age": 30}},
                    schemas=schemas,
                )
                await db.commit()
        async with factory() as db:
            async with rls_bypass(db):
                total = await db.scalar(
                    select(func.count(StructuredExtraction.id)).where(
                        StructuredExtraction.episode_id == episodes[0]
                    )
                )
        assert total == 1

    @pytest.mark.asyncio
    async def test_unknown_schema_writes_zero_rows(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """Parsed data for an unknown schema is skipped loudly, 0 rows."""
        from core.rls import rls_bypass
        from models.structured_extraction import StructuredExtraction
        from workers.tasks.extract_structured import process_structured_output

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        async with factory() as db:
            async with rls_bypass(db):
                await process_structured_output(
                    db,
                    str(user_id),
                    str(episodes[0]),
                    str(project_id),
                    str(session_id),
                    parsed={"nope": {"name": "Alice"}},
                    schemas=[{
                        "id": "22222222-2222-2222-2222-222222222222",
                        "name": "profile",
                        "json_schema": {"type": "object"},
                    }],
                )
                await db.commit()
        async with factory() as xml_db:
            async with rls_bypass(xml_db):
                total = await xml_db.scalar(
                    select(func.count(StructuredExtraction.id)).where(
                        StructuredExtraction.episode_id == episodes[0]
                    )
                )
        assert total == 0


class TestExtractBlobText:
    """Blob text extraction: store, page-limit no-text, download failure."""

    async def _seed_blob(
        self, factory: Any, user_id: UUID, project_id: UUID,
        session_id: UUID, episode_id: UUID,
    ) -> UUID:
        from repositories.episode_blob_repository import EpisodeBlobRepository

        async with factory() as db:
            rows = await EpisodeBlobRepository(db).batch_create(
                episode_id=episode_id,
                blobs=[{
                    "storage_key": "test/note.txt",
                    "file_name": "note.txt",
                    "mime_type": "text/plain",
                    "file_size": 11,
                    "content_hash": "abc",
                    "blob_index": 0,
                }],
            )
            await db.commit()
            return rows[0].id

    @pytest.mark.asyncio
    async def test_extracts_one_page(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """text/plain blob → extracted_text stored + blob-text bit set."""
        from core.rls import rls_bypass
        from models.episode_blob import EpisodeBlob
        from workers.tasks.base import ENRICHMENT_BLOB_TEXT
        from workers.tasks.extract_blob_text import extract_blob_text

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        blob_id = await self._seed_blob(
            factory, user_id, project_id, session_id, episodes[0]
        )
        with patch(
            "core.blob_storage.BlobStorage.download",
            new=AsyncMock(return_value=b"hello world"),
        ):
            await extract_blob_text(
                worker_ctx,
                blob_id=str(blob_id),
                user_id=str(user_id),
                project_id=str(project_id),
                episode_id=str(episodes[0]),
                storage_key="test/note.txt",
                mime_type="text/plain",
                file_name="note.txt",
            )
        async with factory() as db:
            async with rls_bypass(db):
                blob = (
                    await db.execute(
                        select(EpisodeBlob).where(EpisodeBlob.id == blob_id)
                    )
                ).scalar_one()
        assert blob.extracted_text == "hello world"
        row = await episode_row(factory, episodes[0])
        assert row.enrichment_status & ENRICHMENT_BLOB_TEXT

    @pytest.mark.asyncio
    async def test_over_100_pages_no_text(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """PDF with 101 pages → no exception, no text stored, bit unset."""
        from core.rls import rls_bypass
        from models.episode_blob import EpisodeBlob
        from workers.tasks.base import ENRICHMENT_BLOB_TEXT
        from workers.tasks.extract_blob_text import extract_blob_text

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        blob_id = await self._seed_blob(
            factory, user_id, project_id, session_id, episodes[0]
        )
        doc = MagicMock()
        doc.page_count = 101
        fitz = MagicMock()
        fitz.open.return_value = doc
        with (
            patch.dict("sys.modules", {"fitz": fitz}),
            patch(
                "core.blob_storage.BlobStorage.download",
                new=AsyncMock(return_value=b"dummy"),
            ),
        ):
            await extract_blob_text(
                worker_ctx,
                blob_id=str(blob_id),
                user_id=str(user_id),
                project_id=str(project_id),
                episode_id=str(episodes[0]),
                storage_key="test/note.txt",
                mime_type="application/pdf",
                file_name="big.pdf",
            )
        async with factory() as db:
            async with rls_bypass(db):
                blob = (
                    await db.execute(
                        select(EpisodeBlob).where(EpisodeBlob.id == blob_id)
                    )
                ).scalar_one()
        assert blob.extracted_text is None
        row = await episode_row(factory, episodes[0])
        assert not (row.enrichment_status & ENRICHMENT_BLOB_TEXT)

    @pytest.mark.asyncio
    async def test_utf16_text_plain_stores_decoded_text(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """UTF-16 text/plain blob → decoded text stored + blob-text bit set."""
        from core.rls import rls_bypass
        from models.episode_blob import EpisodeBlob
        from workers.tasks.base import ENRICHMENT_BLOB_TEXT
        from workers.tasks.extract_blob_text import extract_blob_text

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        blob_id = await self._seed_blob(
            factory, user_id, project_id, session_id, episodes[0]
        )
        with patch(
            "core.blob_storage.BlobStorage.download",
            new=AsyncMock(return_value="hello utf16".encode("utf-16")),
        ):
            await extract_blob_text(
                worker_ctx,
                blob_id=str(blob_id),
                user_id=str(user_id),
                project_id=str(project_id),
                episode_id=str(episodes[0]),
                storage_key="test/note.txt",
                mime_type="text/plain",
                file_name="note.txt",
            )
        async with factory() as db:
            async with rls_bypass(db):
                blob = (
                    await db.execute(
                        select(EpisodeBlob).where(EpisodeBlob.id == blob_id)
                    )
                ).scalar_one()
        assert blob.extracted_text == "hello utf16"
        row = await episode_row(factory, episodes[0])
        assert row.enrichment_status & ENRICHMENT_BLOB_TEXT

    @pytest.mark.asyncio
    async def test_download_failure_raises(
        self, worker_ctx: Any, isolated_org_and_key: dict,
    ) -> None:
        """S3 download failure propagates after retry exhaustion."""
        from workers.tasks.extract_blob_text import extract_blob_text

        factory = worker_ctx["db_session_factory"]
        user_id = isolated_org_and_key["user_id"]
        project_id = isolated_org_and_key["project_id"]
        session_id, episodes = await seed_session_with_episodes(
            factory, user_id, project_id
        )
        blob_id = await self._seed_blob(
            factory, user_id, project_id, session_id, episodes[0]
        )
        with (
            patch(
                "core.blob_storage.BlobStorage.download",
                new=AsyncMock(side_effect=RuntimeError("s3 down")),
            ),
            pytest.raises(Exception),
        ):
            await extract_blob_text(
                worker_ctx,
                blob_id=str(blob_id),
                user_id=str(user_id),
                project_id=str(project_id),
                episode_id=str(episodes[0]),
                storage_key="test/note.txt",
                mime_type="text/plain",
                file_name="note.txt",
            )
